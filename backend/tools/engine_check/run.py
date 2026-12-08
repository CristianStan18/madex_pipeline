"""Check MADEX_RuleEA's engine against the Python backtest, bar by bar.

The EA cannot be run outside MetaTrader, but its ENGINE section (every
series and the stack machine) is written in plain functions and arrays. This
script cuts that section out of the .mq5, compiles it as C++ with a small
shim (shim.h), replays a feature export through it exactly as the EA's
Evaluate() fills it, and compares each bar's long and short signal with the
Python rule evaluator.

    python tools/engine_check/run.py --features <export.csv> ["long rule || short rule" ...]

Needs g++. Expect 0 differences, apart from the odd bar where two averages
are exactly equal and the last floating-point bit decides a comparison.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
sys.path.insert(0, str(BACKEND))

from madex_api import experiments, rulefile, rules  # noqa: E402

EA = BACKEND.parent / "mql5" / "MADEX_RuleEA.mq5"
DEFAULT = [rulefile.BASELINE_LONG + " || " + rulefile.BASELINE_SHORT]


def build(work: Path, ea: Path = EA) -> Path:
    shutil.copy(HERE / "shim.h", work / "shim.h")
    shutil.copy(HERE / "harness.cpp", work / "harness.cpp")
    subprocess.run([sys.executable, str(HERE / "translate.py"), str(ea), str(work / "engine.h")], check=True)
    exe = work / "harness"
    subprocess.run(["g++", "-O2", "-std=c++17", "-o", str(exe), str(work / "harness.cpp")], check=True)
    return exe


def check(features: Path, pairs: list[str], ea: Path = EA, verbose: bool = True) -> int:
    ds = experiments.load_dataset(Path(features))
    f, cols = ds["feats"], ds["cols"]
    ev = rules.Evaluator(ds)
    total = 0
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        exe = build(work, ea)
        bars = work / "bars.csv"
        np.savetxt(bars, np.column_stack([
            ds["O"], ds["H"], ds["L"], ds["C"], ds["A"], cols["spread_signal"], cols["ticks"], cols["efficiency"],
            cols["armed_high"], cols["armed_low"], cols["trend"], f["hour"], f["minute"], f["dow"]]),
            delimiter=",", fmt="%.17g")
        for pair in pairs:
            lg, sh = [x.strip() or None for x in (pair.split("||") + [""])[:2]]
            (work / "t.rule").write_text(rulefile.build(experiments.SignalSpec(name="check", long=lg, short=sh), "t"))
            out = subprocess.run([str(exe), str(work / "t.rule"), str(bars)], capture_output=True, text=True,
                                 check=True).stdout.split()
            eng = np.array([[int(ch) for ch in s] for s in out])
            for k, rule in enumerate((lg, sh)):
                if not rule:
                    continue
                py = ev.truth(rules.parse(rule))[:len(eng)].astype(int)
                d = np.flatnonzero(eng[:, k] != py)
                total += len(d)
                if verbose:
                    print(f"{len(d):4d} differences {int(py.sum()):7d} signals  {rule}")
                    for i in d[:3]:
                        print(f"       {ds['time'].iloc[i]}  engine {eng[i, k]}  python {py[i]}")
    return total


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--features", required=True)
    ap.add_argument("--ea", default=str(EA))
    ap.add_argument("rules", nargs="*", default=DEFAULT, help='"long rule || short rule"')
    a = ap.parse_args()
    n = check(Path(a.features), a.rules, Path(a.ea))
    print("TOTAL DIFFERENCES", n)
