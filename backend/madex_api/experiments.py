"""Step 3: the experiment runner. No language model is involved here.

An experiment takes a rule (a RuleSpec), replays it bar by bar over the
feature export from MADEX_FeatureExport, and judges it against rules that
are fixed in this file before any result is seen.

The rule is always "the baseline EA, plus filters". The baseline is the
live EA's own signal (EMA(20) slope and candle body, in ATR units, inside
the session, under the spread gate). A filter keeps, or excludes, the
signals whose features fall in a range. So every experiment answers one
narrow question: does this filter change what the baseline earns?

The fixed protocol
  1. The data is split by trading day. The first 80% is the DEVELOPMENT
     part, cut into 4 consecutive folds. The last 20% is the HOLDOUT, which
     no experiment sees until it is run once, on request, for one rule.
  2. Split test, on development data: replay the baseline and divide its
     trades into those the filter would keep and the rest. The filter
     "works" if the kept trades do better, with Welch t >= 2, and do better
     in at least 3 of the 4 folds. Each side needs at least 200 trades.
  3. Standalone test, on development data: replay the filtered rule as a
     strategy in its own right (it frees position slots the baseline would
     have used). It is "profitable" if it makes money per trade after the
     spread, with a t >= 2 computed across days (trades in one day are not
     independent), and makes money in at least 3 of the 4 folds.
  4. Verdict: insufficient, rejected, filter_helps (better than the
     baseline but still loses), or profitable_dev.
  5. Only filter_helps or profitable_dev may be run on the holdout, and a
     given rule only once. Every experiment is stored, so the number of
     tests run on this data is always known.

Fill model, the same as the replay engine checked against the MT5 tester:
entry at the next bar's open; a buy pays the spread on entry, a sell on
exit; when stop and target are both inside one bar, the stop is assumed
first. There is no daily trade cap unless the rule sets one: the live cap
is an operational limit, and leaving it on would let a filter "improve"
results just by freeing cap slots.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import List, Literal, Optional

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, field_validator

from . import config, rules

DEV_SHARE = 0.8
FOLDS = 4
MIN_TRADES = 200
MIN_T = 2.0
MIN_FOLDS = 3

# Features a filter may use. All are known when the signal bar closes; "hour"
# is the hour of the entry bar, as in the live logs. The first six have the
# same meaning as the review agent's hypothesis fields, so a hypothesis
# becomes a filter without translation.
FIELDS = {
    "hour":            "hour of entry, server time (0-23)",
    "dir":             "signal direction: 1 = buy, -1 = sell",
    "spread_atr":      "spread at entry divided by ATR",
    "atr_pts":         "ATR(14) in points",
    "slope_atr":       "size of the EMA(20) 2-bar slope in ATR units",
    "body_atr":        "size of the signal candle's body in ATR units",
    "minute":          "minute of the entry hour (0-59)",
    "dow":             "day of week, 1 = Monday",
    "atr_rel":         "ATR divided by its median over the previous day (1440 bars)",
    "ticks_rel":       "tick count of the signal bar over its 4-hour median",
    "efficiency":      "|net move| / distance travelled inside the signal bar (0-1)",
    "eff15":           "the same over the last 15 bars",
    "ret15_dir_atr":   "move over the last 15 bars, in ATR, positive = in the signal's direction",
    "ret60_dir_atr":   "the same over 60 bars",
    "dist_ema200_dir_atr": "distance from EMA(200) in ATR, positive = on the signal's side",
    "adx":             "ADX(14)",
    "rsi_dir":         "RSI(14) seen from the signal's side (RSI for buys, 100 - RSI for sells)",
    "trend_aligned":   "MADEX structure trend times direction: 1 with the trend, -1 against, 0 none",
    "bars_since_event": "bars since the last BOS/CHoCH (capped at 2000)",
    "level_room_atr":  "distance to the next MADEX level in the signal's direction, in ATR",
}


# --------------------------------------------------------------------- spec
class Filter(BaseModel):
    feature: str
    low: Optional[float] = None
    high: Optional[float] = None

    @field_validator("feature")
    @classmethod
    def known(cls, v):
        if v not in FIELDS:
            raise ValueError(f"unknown feature '{v}'; allowed: {', '.join(FIELDS)}")
        return v


class Exit(BaseModel):
    tp_atr: float = Field(1.0, gt=0, le=10)
    sl_atr: float = Field(1.0, gt=0, le=10)
    max_bars: int = Field(30, ge=1, le=240)


class RuleSpec(BaseModel):
    name: str = Field(max_length=120)
    slope_atr: float = Field(0.20, ge=0, le=5)     # baseline thresholds, as in the live EA
    body_atr: float = Field(0.40, ge=0, le=5)
    direction: Literal["both", "long", "short"] = "both"
    filters: List[Filter] = Field(default_factory=list, max_length=4)
    mode: Literal["keep", "exclude"] = "keep"      # keep the matching signals, or drop them
    exit: Exit = Field(default_factory=Exit)
    session_start: int = Field(15, ge=0, le=23)
    session_end: int = Field(19, ge=1, le=24)
    max_spread_atr: float = Field(0.15, gt=0, le=10)
    max_trades_day: Optional[int] = Field(None, ge=1, le=500)

    def baseline(self) -> "RuleSpec":
        """The same rule with no filters and both directions: the control."""
        return self.model_copy(update=dict(name="baseline", filters=[], direction="both"))

    def key(self) -> str:
        body = self.model_dump(exclude={"name"})
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


# ----------------------------------------------------------------- features
_CACHE: dict = {}


def _ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def _wilder(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def load_dataset(path: Path) -> dict:
    """Read a feature export and compute every filter feature. Cached by file."""
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime)
    if key in _CACHE:
        return _CACHE[key]
    d = pd.read_csv(path)
    d["time"] = pd.to_datetime(d["time"], format="%Y.%m.%d %H:%M:%S")
    d = d.sort_values("time").drop_duplicates("time").reset_index(drop=True)
    rng = (d["high"] - d["low"])[d["range_pts"] > 0]
    point = float((rng / d.loc[rng.index, "range_pts"]).median())
    point = float(10 ** round(math.log10(point))) if point > 0 else 0.1

    c, o, h, l = d["close"], d["open"], d["high"], d["low"]
    atr = (d["atr_pts"] * point).clip(lower=point)
    e20, e200 = _ema(c, 20), _ema(c, 200)
    slope = (e20 - e20.shift(2)) / atr
    body = (c - o) / atr
    sig_dir = np.where(slope > 0, 1, np.where(slope < 0, -1, 0))

    up, dn = h.diff(), -l.diff()
    pdm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0))
    mdm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0))
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    a14 = _wilder(tr, 14).clip(lower=point)
    pdi, mdi = 100 * _wilder(pdm, 14) / a14, 100 * _wilder(mdm, 14) / a14
    adx = _wilder(100 * (pdi - mdi).abs() / (pdi + mdi).clip(lower=1e-9), 14)
    dl = c.diff()
    rsi = 100 - 100 / (1 + _wilder(dl.clip(lower=0), 14) / _wilder((-dl).clip(lower=0), 14).clip(lower=1e-12))

    entry_time = d["time"].shift(-1)
    sd = pd.Series(sig_dir, dtype=float)
    f = pd.DataFrame({
        "hour": entry_time.dt.hour, "minute": entry_time.dt.minute, "dow": entry_time.dt.dayofweek + 1,
        "dir": sd,
        "spread_atr": d["spread_avg"].shift(-1) / d["atr_pts"].clip(lower=1),
        "atr_pts": d["atr_pts"],
        "slope_atr": slope.abs(), "body_atr": body.abs(),
        "atr_rel": d["atr_pts"] / d["atr_pts"].rolling(1440, min_periods=200).median().clip(lower=1),
        "ticks_rel": d["ticks"] / d["ticks"].rolling(240, min_periods=30).median().clip(lower=1),
        "efficiency": d["efficiency"],
        "eff15": (c - c.shift(15)).abs() / c.diff().abs().rolling(15).sum().clip(lower=point),
        "ret15_dir_atr": sd * (c - c.shift(15)) / atr,
        "ret60_dir_atr": sd * (c - c.shift(60)) / atr,
        "dist_ema200_dir_atr": sd * (c - e200) / atr,
        "adx": adx,
        "rsi_dir": np.where(sd > 0, rsi, 100 - rsi),
        "trend_aligned": d["struct_trend"] * sd,
        "bars_since_event": d["bars_since_event"].clip(upper=2000),
        "level_room_atr": np.where(sd > 0, d["dist_high_pts"], d["dist_low_pts"]) / d["atr_pts"].clip(lower=1),
    })
    days = d["time"].dt.normalize()
    unique_days = days.drop_duplicates().reset_index(drop=True)
    n_dev_days = int(len(unique_days) * DEV_SHARE)
    holdout_start = unique_days.iloc[n_dev_days]
    fold_edges = [unique_days.iloc[int(n_dev_days * k / FOLDS)] for k in range(FOLDS)] + [holdout_start]

    ds = dict(
        path=str(path), point=point, n=len(d),
        O=o.to_numpy(), H=h.to_numpy(), L=l.to_numpy(), C=c.to_numpy(),
        S=(d["spread_avg"] * point).to_numpy(), A=atr.to_numpy(),
        slope=slope.to_numpy(), body=body.to_numpy(), feats=f,
        cols=dict(spread_signal=(d["spread_avg"] * point).to_numpy(), efficiency=d["efficiency"].to_numpy(),
                  ticks=d["ticks"].to_numpy(), trend=d["struct_trend"].to_numpy(),
                  armed_high=d["armed_high"].to_numpy(), armed_low=d["armed_low"].to_numpy()),
        time=d["time"], day=days.to_numpy(), holdout_start=holdout_start, fold_edges=fold_edges,
        info=dict(file=path.name, bars=len(d), first=str(d["time"].iloc[0]), last=str(d["time"].iloc[-1]),
                  point=point, holdout_start=str(holdout_start.date()),
                  dev_days=n_dev_days, holdout_days=len(unique_days) - n_dev_days,
                  fingerprint=f"{st.st_size}-{int(st.st_mtime)}"))
    _CACHE.clear()
    _CACHE[key] = ds
    return ds


# --------------------------------------------------------------- simulation
def _gate(ds: dict, part: str, session_start: int, session_end: int, max_spread_atr: float) -> np.ndarray:
    """Bars on which ANY rule may signal: after warm-up, entry inside the
    session, spread gate passed, and in the requested part of the data."""
    f = ds["feats"]
    ok = np.zeros(ds["n"], bool)
    ok[:-1] = True
    ok[:1500] = False                                     # indicator warm-up
    hour = f["hour"].to_numpy()
    ok &= (hour >= session_start) & (hour < session_end)
    ok &= f["spread_atr"].to_numpy() <= max_spread_atr
    entry_day = np.roll(ds["day"], -1)
    if part == "dev":
        ok &= entry_day < np.datetime64(ds["holdout_start"])
    elif part == "holdout":
        ok &= entry_day >= np.datetime64(ds["holdout_start"])
    return ok


def _signals(ds: dict, spec: RuleSpec, part: str, apply_filters: bool) -> np.ndarray:
    """Indices of signal bars that pass the baseline rule (and the filters)."""
    f = ds["feats"]
    long_ = (ds["slope"] >= spec.slope_atr) & (ds["body"] >= spec.body_atr)
    short = (ds["slope"] <= -spec.slope_atr) & (ds["body"] <= -spec.body_atr)
    if spec.direction == "long":
        short[:] = False
    if spec.direction == "short":
        long_[:] = False
    ok = _gate(ds, part, spec.session_start, spec.session_end, spec.max_spread_atr) & (long_ | short)
    if apply_filters and spec.filters:
        ok &= _matches(f, spec.filters) if spec.mode == "keep" else ~_matches(f, spec.filters)
    return np.flatnonzero(ok)


def _matches(f: pd.DataFrame, filters: List[Filter]) -> np.ndarray:
    m = np.ones(len(f), bool)
    for flt in filters:
        v = f[flt.feature].to_numpy(dtype=float)
        good = ~np.isnan(v)
        if flt.low is not None:
            good &= v >= flt.low
        if flt.high is not None:
            good &= v <= flt.high
        m &= good
    return m


def simulate(ds: dict, spec: RuleSpec, part: str, apply_filters: bool = True) -> pd.DataFrame:
    """Replay the filter rule one position at a time. Returns one row per trade."""
    return replay(ds, _signals(ds, spec, part, apply_filters), ds["feats"]["dir"].to_numpy(),
                  spec.exit, spec.max_trades_day)


def replay(ds: dict, idx: np.ndarray, dirs: np.ndarray, exit: "Exit",
           max_trades_day: Optional[int] = None) -> pd.DataFrame:
    """The one replay engine every experiment uses, whatever produced the signals.
    idx are signal bars in time order; dirs[i] is +1 or -1 for each."""
    O, H, L, C, S, A = ds["O"], ds["H"], ds["L"], ds["C"], ds["S"], ds["A"]
    n, pt = ds["n"], ds["point"]
    day = ds["day"]
    busy, counts, rows = -1, {}, []
    for i in idx:
        e = i + 1
        if e <= busy or e >= n:
            continue
        if max_trades_day and counts.get(day[e], 0) >= max_trades_day:
            continue
        d = int(dirs[i])
        tp, sl = exit.tp_atr * A[i], exit.sl_atr * A[i]
        entry = O[e] + S[e] if d > 0 else O[e]
        res, kind = None, "time"
        last = min(e + exit.max_bars, n) - 1
        for j in range(e, last + 1):
            if d > 0:
                if L[j] <= entry - sl:
                    res, kind = -sl, "sl"; break
                if H[j] >= entry + tp:
                    res, kind = tp, "tp"; break
            else:
                if H[j] + S[j] >= entry + sl:
                    res, kind = -sl, "sl"; break
                if L[j] + S[j] <= entry - tp:
                    res, kind = tp, "tp"; break
        if res is None:
            j = last
            res = (C[j] - entry) if d > 0 else (entry - (C[j] + S[j]))
        busy = j
        counts[day[e]] = counts.get(day[e], 0) + 1
        rows.append((i, e, d, res / pt, kind))
    t = pd.DataFrame(rows, columns=["i", "e", "dir", "pnl_pts", "exit_kind"])
    t["day"] = day[t["e"].to_numpy()] if len(t) else pd.Series(dtype="datetime64[ns]")
    edges = [np.datetime64(x) for x in ds["fold_edges"]]
    t["fold"] = np.searchsorted(edges, t["day"].to_numpy(), side="right") if len(t) else []
    return t


# ---------------------------------------------------------------- statistics
def _stats(t: pd.DataFrame) -> dict:
    n = len(t)
    if n == 0:
        return dict(trades=0, days=0, per_trade_pts=None, win_rate=None, profit_factor=None,
                    net_pts=0.0, t_days=None)
    p = t["pnl_pts"]
    gain, loss = p[p > 0].sum(), -p[p <= 0].sum()
    daily = p.groupby(t["day"]).sum()
    t_days = None
    if len(daily) >= 5 and daily.std() > 0:
        t_days = float(daily.mean() / (daily.std() / math.sqrt(len(daily))))
    return dict(trades=n, days=int(len(daily)), per_trade_pts=round(float(p.mean()), 2),
                win_rate=round(100.0 * float((p > 0).mean()), 1),
                profit_factor=round(float(gain / loss), 2) if loss > 0 else None,
                net_pts=round(float(p.sum()), 1),
                t_days=round(t_days, 2) if t_days is not None else None)


def _welch(a: np.ndarray, b: np.ndarray):
    if len(a) < 2 or len(b) < 2:
        return None
    se = math.sqrt(a.var(ddof=1) / len(a) + b.var(ddof=1) / len(b))
    return float((a.mean() - b.mean()) / se) if se > 0 else 0.0


def _split_test(ds: dict, spec: RuleSpec, part: str) -> dict:
    """Divide the baseline's trades into kept by the filter and the rest."""
    base = simulate(ds, spec.baseline(), part, apply_filters=False)
    if not spec.filters:
        return dict(applicable=False)
    m = _matches(ds["feats"].iloc[base["i"].to_numpy()], spec.filters) if len(base) else np.zeros(0, bool)
    kept = m if spec.mode == "keep" else ~m
    a, b = base[kept], base[~kept]
    folds = []
    for k in range(1, FOLDS + 1 if part == "dev" else 2):
        fa = a if part != "dev" else a[a["fold"] == k]
        fb = b if part != "dev" else b[b["fold"] == k]
        diff = (fa["pnl_pts"].mean() - fb["pnl_pts"].mean()) if len(fa) and len(fb) else None
        folds.append(dict(fold=k, kept_trades=len(fa), other_trades=len(fb),
                          kept_per_trade=round(float(fa["pnl_pts"].mean()), 2) if len(fa) else None,
                          other_per_trade=round(float(fb["pnl_pts"].mean()), 2) if len(fb) else None,
                          difference=round(float(diff), 2) if diff is not None else None))
    t = _welch(a["pnl_pts"].to_numpy(), b["pnl_pts"].to_numpy())
    diff = (a["pnl_pts"].mean() - b["pnl_pts"].mean()) if len(a) and len(b) else None
    return dict(applicable=True, baseline=_stats(base), kept=_stats(a), other=_stats(b),
                difference=round(float(diff), 2) if diff is not None else None,
                t=round(t, 2) if t is not None else None,
                folds_better=sum(1 for f in folds if (f["difference"] or 0) > 0), folds=folds)


def _standalone(ds: dict, spec: RuleSpec, part: str) -> dict:
    t = simulate(ds, spec, part)
    out = _stats(t)
    if part == "dev":
        out["folds"] = []
        for k in range(1, FOLDS + 1):
            fs = _stats(t[t["fold"] == k])
            out["folds"].append(dict(fold=k, trades=fs["trades"], per_trade_pts=fs["per_trade_pts"]))
        out["folds_positive"] = sum(1 for f in out["folds"] if (f["per_trade_pts"] or 0) > 0)
    return out


def verdict(split: dict, alone: dict) -> tuple[str, str]:
    if alone["trades"] < MIN_TRADES:
        return "insufficient", f"Fewer than {MIN_TRADES} trades on development data."
    profitable = ((alone["per_trade_pts"] or 0) > 0 and (alone["t_days"] or 0) >= MIN_T
                  and alone["folds_positive"] >= MIN_FOLDS)
    if not split.get("applicable"):
        return (("profitable_dev", "Profitable on development data: eligible for the holdout.")
                if profitable else ("rejected", "The rule does not make money on development data."))
    if split["kept"]["trades"] < MIN_TRADES or split["other"]["trades"] < MIN_TRADES:
        return "insufficient", f"Fewer than {MIN_TRADES} baseline trades on one side of the split."
    helps = (split["difference"] or 0) > 0 and (split["t"] or 0) >= MIN_T and split["folds_better"] >= MIN_FOLDS
    if helps and profitable:
        return "profitable_dev", "The filter helps and the rule is profitable on development data: eligible for the holdout."
    if helps:
        return "filter_helps", "The filter improves the baseline, but the rule still does not make money."
    if profitable:
        return "rejected", ("The rule shows a profit, but the filter does not reliably separate better "
                            "trades, so the profit is not explained by it.")
    return "rejected", "The filter does not reliably improve the baseline."


# --------------------------------------------------------------- persistence
def run(conn: sqlite3.Connection, symbol: str, spec: RuleSpec,
        hypothesis_id: Optional[int] = None, proposer: str = "user",
        rationale: Optional[str] = None, research_id: Optional[int] = None) -> dict:
    path = config.features_file(symbol)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if path is None:
        raise FileNotFoundError(f"no feature export for {symbol} in {config.features_dir()}")
    ds = load_dataset(path)
    n_prior = conn.execute(
        "SELECT COUNT(*) FROM experiments WHERE symbol = ? AND json_extract(dataset_json, '$.fingerprint') = ?",
        (symbol, ds["info"]["fingerprint"])).fetchone()[0]
    error, dev, v = None, None, None
    try:
        split = _split_test(ds, spec, "dev")
        alone = _standalone(ds, spec, "dev")
        code, why = verdict(split, alone)
        dev = dict(split=split, standalone=alone, reason=why)
        v = code
    except Exception as e:                                   # stored, never silently lost
        error = f"{type(e).__name__}: {e}"
    cur = conn.execute(
        "INSERT INTO experiments (created_at, symbol, name, spec_json, spec_hash, hypothesis_id, "
        "dataset_json, n_on_dataset, dev_json, verdict, error, proposer, rationale, research_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (now, symbol, spec.name, spec.model_dump_json(), spec.key(), hypothesis_id,
         json.dumps(ds["info"]), n_prior + 1, json.dumps(dev) if dev else None, v, error,
         proposer, rationale, research_id))
    conn.commit()
    return get(conn, cur.lastrowid)


def run_holdout(conn: sqlite3.Connection, exp_id: int) -> dict:
    """The one look at the held-back data. Refused if not earned or already used."""
    r = conn.execute("SELECT * FROM experiments WHERE id = ?", (exp_id,)).fetchone()
    if r is None:
        raise LookupError("no such experiment")
    kind = r["kind"] or "filter"
    if r["verdict"] not in (("profitable_dev",) if kind == "signal" else ("filter_helps", "profitable_dev")):
        raise PermissionError("only rules that pass on development data may use the holdout")
    used = conn.execute("SELECT id FROM experiments WHERE symbol = ? AND spec_hash = ? AND holdout_json IS NOT NULL",
                        (r["symbol"], r["spec_hash"])).fetchone()
    if used:
        raise PermissionError(f"the holdout was already used for this rule (experiment {used['id']})")
    path = config.features_file(r["symbol"])
    if path is None:
        raise FileNotFoundError("the feature export is missing")
    ds = load_dataset(path)
    if ds["info"]["fingerprint"] != json.loads(r["dataset_json"])["fingerprint"]:
        raise PermissionError("the feature export has changed since this experiment; run it again first")
    if kind == "signal":
        spec = SignalSpec.model_validate_json(r["spec_json"])
        split = dict(applicable=False)
        alone = _stats(_signal_trades(ds, spec, "holdout"))
        held = (alone["per_trade_pts"] or 0) > 0
    else:
        spec = RuleSpec.model_validate_json(r["spec_json"])
        split = _split_test(ds, spec, "holdout")
        alone = _standalone(ds, spec, "holdout")
        held = (alone["per_trade_pts"] or 0) > 0 if r["verdict"] == "profitable_dev" else \
            (split.get("difference") or 0) > 0
    out = dict(split=split, standalone=alone, held=held,
               reason=("The result held on the holdout." if held else "The result did not hold on the holdout."))
    conn.execute("UPDATE experiments SET holdout_json = ?, holdout_at = ? WHERE id = ?",
                 (json.dumps(out), datetime.now().strftime("%Y-%m-%d %H:%M:%S"), exp_id))
    conn.commit()
    return get(conn, exp_id)


def spec_from_hypothesis(h: dict) -> RuleSpec:
    """An approved hypothesis becomes: baseline + its conditions as a filter.
    'Better' keeps the matching trades; 'worse' excludes them."""
    return RuleSpec(name=f"H{h['id']}: {h['title']}"[:120],
                    filters=[Filter(feature=c["field"], low=c.get("low"), high=c.get("high"))
                             for c in h["conditions"]],
                    mode="keep" if h["expected"] == "better" else "exclude")


def _row(r: sqlite3.Row) -> dict:
    return dict(id=r["id"], created_at=r["created_at"], symbol=r["symbol"], name=r["name"],
                spec=json.loads(r["spec_json"]), spec_hash=r["spec_hash"], hypothesis_id=r["hypothesis_id"],
                dataset=json.loads(r["dataset_json"]) if r["dataset_json"] else None,
                n_on_dataset=r["n_on_dataset"], verdict=r["verdict"],
                dev=json.loads(r["dev_json"]) if r["dev_json"] else None,
                holdout=json.loads(r["holdout_json"]) if r["holdout_json"] else None,
                holdout_at=r["holdout_at"], error=r["error"],
                proposer=r["proposer"], rationale=r["rationale"], research_id=r["research_id"],
                kind=r["kind"], idea_id=r["idea_id"], idea_run_id=r["idea_run_id"])


def tested_hashes(conn: sqlite3.Connection, symbol: str, fingerprint: str) -> set:
    return {r[0] for r in conn.execute(
        "SELECT spec_hash FROM experiments WHERE symbol = ? AND json_extract(dataset_json, '$.fingerprint') = ?",
        (symbol, fingerprint))}


def get(conn: sqlite3.Connection, exp_id: int) -> Optional[dict]:
    r = conn.execute("SELECT * FROM experiments WHERE id = ?", (exp_id,)).fetchone()
    return _row(r) if r else None


def listing(conn: sqlite3.Connection, symbol: str, limit: int = 200, kind: Optional[str] = None) -> List[dict]:
    q, a = "SELECT * FROM experiments WHERE symbol = ?", [symbol]
    if kind:
        q += " AND kind = ?"
        a.append(kind)
    rows = conn.execute(q + " ORDER BY id DESC LIMIT ?", a + [limit])
    out = []
    for r in rows:
        x = _row(r)
        dev = x.pop("dev") or {}
        x.pop("holdout")
        alone, split = dev.get("standalone") or {}, dev.get("split") or {}
        x.update(trades=alone.get("trades"), per_trade_pts=alone.get("per_trade_pts"),
                 split_difference=split.get("difference"), split_t=split.get("t"),
                 holdout_held=json.loads(r["holdout_json"])["held"] if r["holdout_json"] else None)
        out.append(x)
    return out



# ======================================================== research: signal rules
class SignalSpec(BaseModel):
    """A new entry signal written in the rule language (see rules.py).

    It replaces the EA's signal rather than filtering it, so there is no split
    test: it is judged on whether it makes money, with the baseline shown as a
    reference. Session, spread gate, one-position-at-a-time and the fill model
    are the same as everywhere else, so results stay comparable."""
    name: str = Field(max_length=120)
    long: Optional[str] = Field(None, max_length=1000)
    short: Optional[str] = Field(None, max_length=1000)
    exit: Exit = Field(default_factory=Exit)
    session_start: int = Field(15, ge=0, le=23)
    session_end: int = Field(19, ge=1, le=24)
    max_spread_atr: float = Field(0.15, gt=0, le=10)
    max_trades_day: Optional[int] = Field(None, ge=1, le=500)

    @field_validator("long", "short")
    @classmethod
    def parses(cls, v):
        if v is None or not v.strip():
            return None
        try:
            rules.parse(v)
        except rules.RuleError as e:
            raise ValueError(str(e))
        return " ".join(v.split())

    def model_post_init(self, _):
        if not self.long and not self.short:
            raise ValueError("a signal needs a long rule, a short rule, or both")

    def key(self) -> str:
        body = self.model_dump(exclude={"name"})
        return "S" + hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:15]

    def words(self) -> dict:
        return dict(long=rules.describe(self.long) if self.long else None,
                    short=rules.describe(self.short) if self.short else None)

    def parameters(self) -> int:
        return sum(len(rules.parameters(rules.parse(r))) for r in (self.long, self.short) if r)


def _evaluator(ds: dict) -> "rules.Evaluator":
    if "_evaluator" not in ds:
        ds["_evaluator"] = rules.Evaluator(ds)
    return ds["_evaluator"]


def signal_entries(ds: dict, spec: SignalSpec, part: str):
    ev = _evaluator(ds)
    n = ds["n"]
    lg = ev.evaluate(spec.long) if spec.long else np.zeros(n, bool)
    sh = ev.evaluate(spec.short) if spec.short else np.zeros(n, bool)
    both = lg & sh                                         # contradictory: no trade
    ok = _gate(ds, part, spec.session_start, spec.session_end, spec.max_spread_atr) & (lg ^ sh)
    dirs = np.where(lg, 1, -1)
    return np.flatnonzero(ok), dirs, int(both.sum())


def _signal_trades(ds: dict, spec: SignalSpec, part: str) -> pd.DataFrame:
    idx, dirs, _ = signal_entries(ds, spec, part)
    return replay(ds, idx, dirs, spec.exit, spec.max_trades_day)


def _with_folds(t: pd.DataFrame) -> dict:
    out = _stats(t)
    out["folds"] = []
    for k in range(1, FOLDS + 1):
        fs = _stats(t[t["fold"] == k])
        out["folds"].append(dict(fold=k, trades=fs["trades"], per_trade_pts=fs["per_trade_pts"]))
    out["folds_positive"] = sum(1 for f in out["folds"] if (f["per_trade_pts"] or 0) > 0)
    return out


def verdict_signal(alone: dict, ref: dict) -> tuple[str, str]:
    if alone["trades"] < MIN_TRADES:
        return "insufficient", f"Fewer than {MIN_TRADES} trades on development data."
    if (alone["per_trade_pts"] or 0) > 0 and (alone["t_days"] or 0) >= MIN_T and alone["folds_positive"] >= MIN_FOLDS:
        return "profitable_dev", "Profitable on development data: eligible for the holdout."
    better = (alone["per_trade_pts"] or -1e9) > (ref.get("per_trade_pts") or -1e9)
    return "rejected", ("The rule does not make money reliably on development data"
                        + (", although it loses less than the baseline." if better else "."))


def run_signal(conn: sqlite3.Connection, symbol: str, spec: SignalSpec, idea_id: Optional[int] = None,
               proposer: str = "user", rationale: Optional[str] = None,
               idea_run_id: Optional[int] = None) -> dict:
    path = config.features_file(symbol)
    if path is None:
        raise FileNotFoundError(f"no feature export for {symbol} in {config.features_dir()}")
    ds = load_dataset(path)
    # The same rules on the same data give the same answer: return the stored
    # result instead of recording a second test that adds no information.
    same = conn.execute(
        "SELECT id FROM experiments WHERE symbol = ? AND spec_hash = ? AND error IS NULL "
        "AND json_extract(dataset_json, '$.fingerprint') = ? ORDER BY id LIMIT 1",
        (symbol, spec.key(), ds["info"]["fingerprint"])).fetchone()
    if same:
        return get(conn, same[0])
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    n_prior = conn.execute(
        "SELECT COUNT(*) FROM experiments WHERE symbol = ? AND json_extract(dataset_json, '$.fingerprint') = ?",
        (symbol, ds["info"]["fingerprint"])).fetchone()[0]
    error, dev, v = None, None, None
    try:
        idx, dirs, clashes = signal_entries(ds, spec, "dev")
        alone = _with_folds(replay(ds, idx, dirs, spec.exit, spec.max_trades_day))
        ref_spec = RuleSpec(name="baseline", exit=spec.exit, session_start=spec.session_start,
                            session_end=spec.session_end, max_spread_atr=spec.max_spread_atr,
                            max_trades_day=spec.max_trades_day)
        ref = _with_folds(simulate(ds, ref_spec, "dev"))
        v, why = verdict_signal(alone, ref)
        dev = dict(split=dict(applicable=False), standalone=alone, reference=ref, reason=why,
                   signals=int(len(idx)), contradictory_bars=clashes,
                   words=spec.words(), parameters=spec.parameters())
    except Exception as e:                                   # stored, never silently lost
        error = f"{type(e).__name__}: {e}"
    cur = conn.execute(
        "INSERT INTO experiments (created_at, symbol, name, spec_json, spec_hash, dataset_json, n_on_dataset, "
        "dev_json, verdict, error, proposer, rationale, kind, idea_id, idea_run_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (now, symbol, spec.name, spec.model_dump_json(), spec.key(), json.dumps(ds["info"]), n_prior + 1,
         json.dumps(dev) if dev else None, v, error, proposer, rationale, "signal", idea_id, idea_run_id))
    conn.commit()
    return get(conn, cur.lastrowid)


def check_rules(long: Optional[str], short: Optional[str]) -> dict:
    """Parse and explain rules without running anything: for live checking while editing."""
    out = {}
    for side, text in (("long", long), ("short", short)):
        if not text or not text.strip():
            out[side] = None
            continue
        try:
            node = rules.parse(text)
            out[side] = dict(ok=True, words=node.describe(), parameters=len(rules.parameters(node)))
        except rules.RuleError as e:
            out[side] = dict(ok=False, error=str(e))
    return out
