"""Step 5: rule files for MADEX_RuleEA, forward-run logs, and the engine check."""
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest

from test_api import DEC_HEAD, TRD_HEAD, dec, trd
from test_experiments import make_client, make_export  # noqa: F401  (fixture)

RULES = [
    "ema(20) - ema(20)[2] >= 0.2 * atr and close - open >= 0.4 * atr",
    "cross_below(ema(10), ema(50), 3) and cross_below(ema(20), ema(50), 3) and ema(50) < ema(100)",
    "cross_above(macd(12,26), macd_signal(12,26,9)) and rsi(14) < 70 and adx(14) > 20",
    "not (close > highest(20)[1]) or (low < lowest(30)[1] and hour >= 16)",
    "body / range > 0.6 and range > 1.5 * atr(30) and spread < 0.1 * atr and dow <= 3 and minute < 30",
    "-(close - open) / (high - low) >= 0.5 or trend > 0 and efficiency > 0.4 and ticks > 50",
]


@pytest.fixture(scope="module")
def ds(tmp_path_factory):
    from madex_api import experiments
    f = tmp_path_factory.mktemp("rf") / "x.csv"
    make_export(f, planted=False, days=40)
    return experiments.load_dataset(f)


@pytest.mark.parametrize("rule", RULES)
def test_compiled_program_matches_the_evaluator(ds, rule):
    from madex_api import rulefile, rules
    c = rulefile.Compiler()
    toks = c.compile(rule)
    got = rulefile.run_program(ds, c.series, toks)
    want = rules.Evaluator(ds).truth(rules.parse(rule))
    assert (got == want).all() and want.any()


def test_file_format_and_tokens():
    from madex_api import experiments, rulefile
    name, text = rulefile.for_baseline(30)
    f = rulefile.parse(text)
    assert name == "baseline.rule" and f["MADEX_RULE"] == "1" and f["tag"] == "baseline"
    assert f["series"] == "ema:20;atr;close;open" and f["max_trades_day"] == "30" and f["window"] == "300"
    assert f["program_long"] == "s0@0 s0@2 - #0.2 s1@0 * ge s2@0 s3@0 - #0.4 s1@0 * ge and"
    # a cross over 3 bars becomes 3 comparisons pairs joined by "or"
    c = rulefile.Compiler()
    toks = c.compile("cross_above(close, ema(5), 3)")
    assert toks.count("or") == 2 and c.max_shift == 3
    with pytest.raises(ValueError):
        rulefile.build(experiments.SignalSpec(name="x", long="close > open"), "bad tag!")
    with pytest.raises(ValueError):
        rulefile.build(experiments.SignalSpec(name="x"), "t")


def test_endpoints_and_forward_runs(make_client):
    with make_client(planted=True) as c:
        r = c.get("/rulefiles/baseline", params=dict(max_trades_day=30))
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
        assert "program_short=" in r.text and "max_trades_day=30" in r.text

        f = c.post("/experiments", json=dict(name="filter", filters=[dict(feature="hour", low=17, high=17)])).json()
        assert c.get(f"/experiments/{f['id']}/rulefile").status_code == 409        # filters cannot be exported
        assert c.get("/experiments/99/rulefile").status_code == 404
        s = c.post("/signals", json=dict(name="late", long="hour >= 17 and body > 0", max_spread_atr=1.0)).json()
        r = c.get(f"/experiments/{s['id']}/rulefile", params=dict(max_trades_day=0))
        from madex_api import rulefile
        rf = rulefile.parse(r.text)
        assert rf["tag"] == f"E{s['id']}" and rf["experiment"] == str(s["id"]) and rf["max_trades_day"] == "0"
        assert rf["verdict"] == s["verdict"] and rf["program_short"] == ""

        # the rule EA's logs land beside the baseline's and become their own runs
        from madex_api import config
        tag = f"fwd-E{s['id']}"
        d = config.log_dir()
        (d / f"{tag}_US30_decisions.csv").write_text(DEC_HEAD + "\n" + dec("2026.11.20 17:10:00", 1, 1, "", 21) + "\n")
        (d / f"{tag}_US30_trades.csv").write_text(
            TRD_HEAD + "\n" + trd(21, 1, "2026.11.20 17:10:00", "2026.11.20 17:12:00", "tp", 150.0) + "\n")
        (d / f"tester_{tag}_US30_trades.csv").write_text(
            TRD_HEAD + "\n" + trd(31, 1, "2026.11.20 17:10:00", "2026.11.20 17:13:00", "tp", 140.0) + "\n")
        c.post("/ingest")
        have = {x["source"] for x in c.get("/sources").json()}
        assert {"live", tag, "tester-" + tag} <= have
        assert c.get("/summary", params=dict(source=tag)).json()["trades"] == 1
        assert c.get("/summary").json()["trades"] == 1                     # the baseline's run is untouched
        assert c.get("/summary", params=dict(source="nonsense")).status_code == 422
        cmp_ = c.get("/compare", params=dict(a=tag)).json()
        assert cmp_["live"]["trades"] == 1 and cmp_["tester_all"]["trades"] == 1 and len(cmp_["matched"]) == 1
        e = c.get(f"/forward/{tag}").json()
        assert e["experiment"] == s["id"] and e["dev"]["trades"] == s["dev"]["standalone"]["trades"]
        assert c.get("/forward/live").json()["experiment"] is None
        rep = c.get("/report", params=dict(source=tag)).text
        assert f"forward test E{s['id']}" in rep and "## Backtest of this rule" in rep


@pytest.mark.skipif(shutil.which("g++") is None, reason="needs g++")
def test_ea_engine_matches_python(tmp_path):
    """Compile the EA's engine section as C++ and replay synthetic bars through it."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "engine_check"))
    import run
    f = tmp_path / "x.csv"
    make_export(f, planted=False, days=12)
    pairs = [f"{RULES[0]} || {RULES[1]}", f"{RULES[2]} || {RULES[3]}", f"{RULES[4]} || {RULES[5]}"]
    assert run.check(f, pairs, verbose=False) == 0
