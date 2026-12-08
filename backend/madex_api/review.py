"""Agent A: the post-session review.

The division of labour is strict.

  CODE    computes every number (the "facts"), raises the operational
          flags, checks each proposed hypothesis against the Strategy
          Tester history, and verifies that the model's text only uses
          numbers that are in the facts.
  MODEL   reads the facts and writes: a headline, an operations summary,
          anomalies, and at most three testable hypotheses.
  HUMAN   approves or rejects each hypothesis. Nothing a review says
          changes how the EA trades.

So the operations picture (facts + flags) exists even with no model at
all, and a model that invents a figure is caught rather than trusted.

Run for the latest live day, e.g. from a scheduled task after the session:

    python -m madex_api.review            (add --day 2026-11-16 for a given day)
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from . import config, db, ingest, llm, metrics, market_calendar

# ----------------------------------------------------------------- thresholds
# Kept in one place and included in the facts, so the model can cite them
# and the report can say what "too low" means.
THRESHOLDS = {
    "min_trades_for_statistics": 100,
    "uptime_pct_min": 95.0,
    "entry_slip_pts_max": 2.0,
    "stop_miss_pts_max": 5.0,
    "spread_gate_share_pct_max": 30.0,
    "history_min_trades": 100,
    "history_min_t": 2.0,
}

# What a hypothesis may condition on. Each is a property of a trade known at
# entry, present in both the live and the tester logs.
FIELDS = {
    "hour":       "hour of entry, server time (integer 0-23)",
    "dir":        "trade direction: 1 = buy, -1 = sell",
    "spread_atr": "spread divided by ATR at entry (cost relative to movement)",
    "atr_pts":    "ATR at entry, in points (how fast the market is moving)",
    "slope_atr":  "size of the EMA(20) slope in ATR units, ignoring direction",
    "body_atr":   "size of the signal candle's body in ATR units, ignoring direction",
}


# ---------------------------------------------------------------- model output
class Condition(BaseModel):
    field: Literal["hour", "dir", "spread_atr", "atr_pts", "slope_atr", "body_atr"]
    low: Optional[float] = None
    high: Optional[float] = None


class HypothesisDraft(BaseModel):
    title: str = Field(max_length=120)
    statement: str = Field(max_length=600)
    rationale: str = Field(default="", max_length=800)
    evidence: List[str] = Field(default_factory=list, max_length=12)
    conditions: List[Condition] = Field(min_length=1, max_length=2)
    expected: Literal["better", "worse"]
    refuted_if: str = Field(default="", max_length=400)


class Anomaly(BaseModel):
    what: str = Field(max_length=500)
    severity: Literal["low", "medium", "high"] = "low"
    evidence: List[str] = Field(default_factory=list, max_length=12)


class ReviewDraft(BaseModel):
    headline: str = Field(max_length=300)
    operations: List[str] = Field(default_factory=list, max_length=8)
    anomalies: List[Anomaly] = Field(default_factory=list, max_length=6)
    hypotheses: List[HypothesisDraft] = Field(default_factory=list, max_length=3)


# ----------------------------------------------------------------------- facts
def latest_live_day(conn: sqlite3.Connection, symbol: str) -> Optional[str]:
    return conn.execute(
        "SELECT MAX(d) FROM (SELECT date(MAX(time)) d FROM decisions WHERE source='live' AND symbol=? "
        "UNION ALL SELECT date(MAX(entry_time)) FROM trades WHERE source='live' AND symbol=?)",
        (symbol, symbol)).fetchone()[0]


def build_facts(conn: sqlite3.Connection, symbol: str, day: str,
                session_minutes: int = 240) -> dict:
    """Every figure the review may use, as a flat {key: value} mapping."""
    f: dict = {"symbol": symbol, "day": day}
    put = lambda prefix, d, keys: f.update({f"{prefix}.{k}": d.get(k) for k in keys})
    stat_keys = ("trades", "net_pts", "per_trade_pts", "win_rate", "profit_factor",
                 "max_drawdown_pts", "account_result", "median_hold_secs")

    put("day", metrics.summary(conn, "live", symbol, day, day), stat_keys)
    cal = market_calendar.info(day)
    f["day.holiday"] = market_calendar.note(day)
    f["day.us_market"] = ("closed" if any(x["kind"] == "us_closed" for x in cal) else
                          "early_close" if any(x["kind"] == "us_early" for x in cal) else "open")

    dec = metrics.decisions(conn, "live", symbol, day, day)
    put("decisions", dec, ("signals_in_session", "taken", "taken_share", "signals_outside_session"))
    for r in dec["by_reason"]:
        if r["reason"] not in ("taken", "out_of_session"):
            f[f"decisions.skipped.{r['reason']}"] = r["signals"]
    f["decisions.faults"] = len(dec["faults"])

    ex = metrics.execution(conn, "live", symbol, day, day)
    put("execution", ex, ("entry_slip_pts", "stop_miss_pts", "target_miss_pts"))
    for r in ex["by_exit"]:
        f[f"execution.exits.{r['exit_kind']}"] = r["trades"]

    up = metrics.uptime(conn, "live", symbol, day, day, session_minutes)
    f["uptime.has_heartbeat"] = up["has_heartbeat"]
    f["uptime.running_pct"] = up["running_pct"]
    f["uptime.able_pct"] = up["able_pct"]

    for r in metrics.hourly(conn, "live", symbol, day, day):
        for k in ("trades", "net_pts", "win_rate"):
            f[f"hour.{r['hour']}.{k}"] = r[k]

    put("live_to_date", metrics.summary(conn, "live", symbol), stat_keys + ("days",))

    # Reference: the same EA over the Strategy Tester history.
    put("tester", metrics.summary(conn, "tester", symbol),
        ("trades", "days", "per_trade_pts", "win_rate", "profit_factor"))
    for r in metrics.hourly(conn, "tester", symbol):
        f[f"tester.hour.{r['hour']}.per_trade_pts"] = r["per_trade_pts"]
        f[f"tester.hour.{r['hour']}.trades"] = r["trades"]
    tex = metrics.execution(conn, "tester", symbol)
    f["tester.stop_miss_pts"] = tex["stop_miss_pts"]
    f["tester.target_miss_pts"] = tex["target_miss_pts"]

    nets = sorted(r["net_pts"] for r in metrics.daily(conn, "tester", symbol))
    if nets:
        q = lambda p: nets[min(len(nets) - 1, int(p * (len(nets) - 1)))]
        f["tester.daily_net_pts.p05"] = q(.05)
        f["tester.daily_net_pts.median"] = q(.5)
        f["tester.daily_net_pts.p95"] = q(.95)
        if f["day.trades"]:
            below = sum(1 for n in nets if n <= f["day.net_pts"])
            f["day.net_pts_percentile_in_tester_days"] = round(100.0 * below / len(nets), 1)

    for k, v in THRESHOLDS.items():
        f[f"threshold.{k}"] = v
    return f


def build_flags(f: dict) -> list[dict]:
    """Operational findings decided by rule, not by the model."""
    out = []
    flag = lambda code, sev, text, ev: out.append(dict(code=code, severity=sev, text=text, evidence=ev))
    T = THRESHOLDS

    if f.get("day.us_market") == "closed":
        flag("us_market_closed", "medium",
             f"The US stock market was closed ({f['day.holiday']}). US30 still trades as a CFD, but with "
             "wide spreads and thin volume, so this day says little about the strategy.",
             ["day.holiday", "day.us_market"])
    elif f.get("day.us_market") == "early_close":
        flag("us_early_close", "low",
             f"The US stock market closed early, at 13:00 New York time ({f['day.holiday']}); "
             "trading was thinner than usual.", ["day.holiday", "day.us_market"])
    elif f.get("day.holiday"):
        flag("bank_holiday", "low",
             f"{f['day.holiday']}: the stock market was open but parts of the market were closed, "
             "so liquidity may have been lower.", ["day.holiday"])

    if not f["uptime.has_heartbeat"]:
        flag("no_heartbeat", "medium",
             "No heartbeat data for this day, so time the EA was not running cannot be measured.",
             ["uptime.has_heartbeat"])
    else:
        if f["uptime.running_pct"] < T["uptime_pct_min"]:
            flag("low_uptime", "high",
                 f"The EA ran for {f['uptime.running_pct']}% of the session.",
                 ["uptime.running_pct", "threshold.uptime_pct_min"])
        if f["uptime.able_pct"] < f["uptime.running_pct"] - 1:
            flag("not_able_to_trade", "high",
                 f"The EA was running but able to trade only {f['uptime.able_pct']}% of the session "
                 "(disconnected, or Algo Trading switched off).",
                 ["uptime.able_pct", "uptime.running_pct"])
    if f["decisions.faults"]:
        flag("faults", "high",
             f"{f['decisions.faults']} signal(s) were lost to a fault rather than to a rule.",
             ["decisions.faults"])
    slip = f["execution.entry_slip_pts"]
    if slip is not None and slip > T["entry_slip_pts_max"]:
        flag("entry_slippage", "medium", f"Entries filled {slip} points worse than requested on average.",
             ["execution.entry_slip_pts", "threshold.entry_slip_pts_max"])
    miss = f["execution.stop_miss_pts"]
    if miss is not None and miss > T["stop_miss_pts_max"]:
        flag("stop_slippage", "medium", f"Stops filled {miss} points beyond their level on average.",
             ["execution.stop_miss_pts", "threshold.stop_miss_pts_max"])
    gate, sig = f.get("decisions.skipped.spread_gate", 0), f["decisions.signals_in_session"]
    if sig and 100.0 * gate / sig > T["spread_gate_share_pct_max"]:
        flag("wide_spread", "medium", f"{gate} of {sig} in-session signals were skipped for a wide spread.",
             ["decisions.skipped.spread_gate", "decisions.signals_in_session"])
    if f.get("decisions.skipped.max_trades"):
        flag("cap_reached", "low",
             f"The daily trade cap was reached; {f['decisions.skipped.max_trades']} later signal(s) were skipped.",
             ["decisions.skipped.max_trades"])
    if f["day.trades"] == 0:
        flag("no_trades", "high" if sig == 0 else "medium", "No trades were closed on this day.",
             ["day.trades", "decisions.signals_in_session"])
    elif f["day.trades"] < T["min_trades_for_statistics"]:
        flag("small_sample", "low",
             f"{f['day.trades']} trades is too few for the day's win rate or points per trade to mean anything.",
             ["day.trades", "threshold.min_trades_for_statistics"])
    pct = f.get("day.net_pts_percentile_in_tester_days")
    if pct is not None and (pct <= 5 or pct >= 95):
        flag("unusual_day", "low",
             f"The day's net result sits at the {pct} percentile of the tester's daily results.",
             ["day.net_pts_percentile_in_tester_days"])
    return out


# ------------------------------------------------------------- history check
def history_check(conn: sqlite3.Connection, symbol: str, conditions: list[dict],
                  expected: str) -> dict:
    """Does the same split show up in the tester run, where there is far more data?

    Trades matching every condition are compared with all the others.
    """
    rows = conn.execute(f"""
        SELECT t.pnl_pts, CAST(strftime('%H', t.entry_time) AS INTEGER) AS hour, t.dir,
               d.spread_atr, d.atr_pts, ABS(d.slope_atr) AS slope_atr, ABS(d.body_atr) AS body_atr
        {metrics._JOINED} WHERE t.source = 'tester' AND t.symbol = ?""", (symbol,)).fetchall()
    if not rows:
        return dict(verdict="no_history", note="There is no Strategy Tester run to check against.")

    def matches(r):
        for c in conditions:
            v = r[c["field"]]
            if v is None:
                return False
            if c.get("low") is not None and v < c["low"]:
                return False
            if c.get("high") is not None and v > c["high"]:
                return False
        return True

    a = [r["pnl_pts"] for r in rows if matches(r)]
    b = [r["pnl_pts"] for r in rows if not matches(r)]
    mean = lambda x: sum(x) / len(x) if x else None
    var = lambda x: sum((v - mean(x)) ** 2 for v in x) / (len(x) - 1) if len(x) > 1 else None
    out = dict(trades_matching=len(a), trades_other=len(b),
               per_trade_matching=round(mean(a), 2) if a else None,
               per_trade_other=round(mean(b), 2) if b else None,
               difference=None, t=None)
    if len(a) < THRESHOLDS["history_min_trades"] or len(b) < THRESHOLDS["history_min_trades"]:
        out["verdict"] = "too_few"
        out["note"] = (f"Fewer than {THRESHOLDS['history_min_trades']} tester trades on one side "
                       "of the split, so it cannot be judged.")
        return out
    diff = mean(a) - mean(b)
    se = math.sqrt(var(a) / len(a) + var(b) / len(b))
    t = diff / se if se > 0 else 0.0
    out["difference"], out["t"] = round(diff, 2), round(t, 2)
    right_way = diff > 0 if expected == "better" else diff < 0
    if right_way and abs(t) >= THRESHOLDS["history_min_t"]:
        out["verdict"] = "supported"
        out["note"] = ("The tester run shows the same split. Matching trades still "
                       + ("lose" if mean(a) <= 0 else "make") + " money on average there.")
    else:
        out["verdict"] = "not_supported"
        out["note"] = ("The tester run does not show this split"
                       + (" (the difference there goes the other way)." if not right_way
                          else " beyond what chance would produce."))
    return out


# ------------------------------------------------------------ grounding check
_NUM = re.compile(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?")


def ungrounded_numbers(texts: list[str], facts: dict, extra: tuple = ()) -> list[str]:
    """Numbers in the model's prose that do not appear anywhere in the facts.

    A figure is accepted if it equals some fact (or its absolute value) once
    both are rounded to the decimals the model wrote. Numbers that are part
    of a fact's name (the 17 in hour.17.trades) and the `extra` values (the
    bounds a hypothesis itself proposes) are accepted too. Dates, clock times
    and the integers 0-2 are ignored. This catches invented or mis-copied
    figures; it cannot tell whether a correct figure was used sensibly.
    """
    values = [float(v) for v in facts.values()
              if isinstance(v, (int, float)) and not isinstance(v, bool)]
    values += [float(n) for k in facts for n in re.findall(r"(?<=\.)\d+(?=\.|$)", k)]
    values += [float(v) for v in extra if v is not None]
    bad = []
    for text in texts:
        text = re.sub(r"\d{4}-\d{2}-\d{2}", " ", text)
        text = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", text)
        for m in _NUM.finditer(text):
            raw = m.group().replace(",", "").lstrip("+")
            try:
                x = float(raw)
            except ValueError:
                continue
            nd = len(raw.split(".")[1]) if "." in raw else 0
            if nd == 0 and abs(x) <= 2:
                continue
            ok = any(round(v, nd) == round(x, nd) or round(abs(v), nd) == round(abs(x), nd)
                     for v in values)
            if not ok and m.group() not in bad:
                bad.append(m.group())
    return bad


# ----------------------------------------------------------------------- prompt
SYSTEM = """You are the post-session reviewer for MADEX, an automated trading system under test.
You are given FACTS (numbers computed by code from the day's logs) and FLAGS (operational findings already decided by rule).

Rules you must follow:
1. Use only numbers that appear in FACTS. Never calculate, estimate or round to a new figure.
2. Every anomaly and hypothesis must list the FACTS keys it rests on in "evidence".
3. The baseline strategy is known to have no edge: over the tester history it loses about one spread per trade (see tester.per_trade_pts). A single day is a small sample, so a good or bad day is not evidence of anything by itself. Say so plainly when it applies.
4. "operations" covers whether the system ran correctly: uptime, faults, skipped signals, execution quality against the tester. Do not repeat a flag word for word; say what it means for the run.
5. Propose a hypothesis only if the facts give a specific reason. Zero hypotheses is a good answer. Each one must be testable as a split of trades by the allowed fields, and must say what result would refute it.
6. Write plain English. No trading advice, no encouragement, no filler.
7. PREVIOUS HYPOTHESES lists what was already proposed for this strategy, with the tester check, the person's decision and any experiment result. Do not propose a hypothesis that splits trades the same way as one listed there (the same fields with overlapping ranges), whichever direction it expects: that split has been examined. Code drops such repeats. A pattern by hour of entry that appears in one or a few live days and is not supported by the tester history is expected noise, not a new reason.

Reply with one JSON object and nothing else."""


def build_prompt(facts: dict, flags: list[dict], prior: Optional[list[dict]] = None) -> list[dict]:
    shape = {
        "headline": "one sentence: did the system run correctly, and is the result informative",
        "operations": ["2 to 5 short sentences"],
        "anomalies": [{"what": "sentence", "severity": "low | medium | high",
                       "evidence": ["facts.key", "..."]}],
        "hypotheses": [{
            "title": "short name",
            "statement": "trades where <conditions> do <better | worse> than the rest",
            "rationale": "why the facts suggest it",
            "evidence": ["facts.key"],
            "conditions": [{"field": "one allowed field", "low": "number or null",
                            "high": "number or null"}],
            "expected": "better | worse",
            "refuted_if": "the result that would show it is wrong"}],
    }
    user = ("FACTS\n" + json.dumps(facts, indent=1) +
            "\n\nFLAGS\n" + json.dumps(flags, indent=1) +
            "\n\nPREVIOUS HYPOTHESES (most recent first; do not repeat these splits)\n" +
            json.dumps(prior or [], indent=1) +
            "\n\nALLOWED HYPOTHESIS FIELDS (1 or 2 conditions, combined with AND; "
            "low and high are inclusive bounds)\n" + json.dumps(FIELDS, indent=1) +
            "\n\nJSON SHAPE OF YOUR REPLY (at most 3 hypotheses; an empty list is fine)\n" +
            json.dumps(shape, indent=1))
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def parse_reply(text: str) -> ReviewDraft:
    """Accepts a bare JSON object, or one wrapped in a code fence or prose."""
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("no JSON object in the reply")
    return ReviewDraft.model_validate(json.loads(text[i:j + 1]))


# -------------------------------------------------------- previous hypotheses
def _overlap(a: dict, b: dict) -> bool:
    lo = max(x for x in (a.get("low"), b.get("low"), float("-inf")) if x is not None)
    hi = min(x for x in (a.get("high"), b.get("high"), float("inf")) if x is not None)
    return lo <= hi


def same_split(c1: list[dict], c2: list[dict]) -> bool:
    """Two hypotheses split trades the same way if they use the same fields
    with overlapping ranges. The expected direction does not matter: one test
    of the split answers both "better" and "worse"."""
    f1 = {c["field"]: c for c in c1}
    f2 = {c["field"]: c for c in c2}
    return set(f1) == set(f2) and all(_overlap(f1[k], f2[k]) for k in f1)


def prior_hypotheses(conn: sqlite3.Connection, symbol: str, limit: int = 20) -> list[dict]:
    """Earlier hypotheses with their tester check, decision and experiment
    results (development data only), for the model to see and for code to
    detect repeats."""
    out = []
    for r in conn.execute("SELECT * FROM hypotheses WHERE symbol = ? ORDER BY id DESC LIMIT ?", (symbol, limit)):
        h = _hyp(r)
        hist = h["history"] or {}
        exps = [dict(verdict=x["verdict"], t=(json.loads(x["dev_json"]).get("split") or {}).get("t")
                     if x["dev_json"] else None)
                for x in conn.execute("SELECT verdict, dev_json FROM experiments WHERE hypothesis_id = ?",
                                      (h["id"],))]
        out.append(dict(id=h["id"], day=h["day"], title=h["title"], conditions=h["conditions"],
                        expected=h["expected"], status=h["status"], note=h["note"],
                        tester_check=hist.get("verdict"), tester_t=hist.get("t"), experiments=exps))
    return out


# -------------------------------------------------------------------------- run
def run_review(conn: sqlite3.Connection, symbol: str, day: Optional[str] = None,
               session_minutes: int = 240, use_model: bool = True) -> dict:
    """Build the facts, ask the model, check its answer, store everything."""
    day = day or latest_live_day(conn, symbol)
    if day is None:
        raise ValueError(f"there is no live data for {symbol}")
    facts = build_facts(conn, symbol, day, session_minutes)
    flags = build_flags(facts)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    draft, reply, error, raw, messages = None, None, None, None, None
    prior = prior_hypotheses(conn, symbol)
    if use_model:
        messages = build_prompt(facts, flags, prior)
        try:
            reply = llm.chat(messages)
            raw = reply.text
            try:
                draft = parse_reply(raw)
            except (ValueError, ValidationError) as e:
                # One retry, telling the model exactly what was wrong.
                retry = messages + [
                    {"role": "assistant", "content": raw},
                    {"role": "user", "content": "That reply was not usable: " + str(e)[:800] +
                     "\nSend the corrected JSON object only."}]
                reply = llm.chat(retry)
                raw = reply.text
                draft = parse_reply(raw)
        except llm.LLMError as e:
            error = str(e)
        except (ValueError, ValidationError) as e:
            error = "the model's reply could not be used: " + str(e)[:600]

    ungrounded = []
    if draft:
        # Evidence must point at real facts; anything else is dropped.
        for item in list(draft.anomalies) + list(draft.hypotheses):
            item.evidence = [k for k in item.evidence if k in facts]
        ungrounded = ungrounded_numbers(
            [draft.headline] + draft.operations + [a.what for a in draft.anomalies], facts)
        for h in draft.hypotheses:
            bounds = tuple(b for c in h.conditions for b in (c.low, c.high))
            for n in ungrounded_numbers([h.statement + " " + h.rationale], facts, bounds):
                if n not in ungrounded:
                    ungrounded.append(n)

    status = "ok" if (draft or not use_model) else "failed"
    cur = conn.execute(
        "INSERT INTO reviews (symbol, day, created_at, status, model, base_url, facts_json, "
        "flags_json, prompt, raw_response, review_json, ungrounded_json, error, duration_ms, "
        "prompt_tokens, completion_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (symbol, day, now, status,
         (reply.model if reply else (config.llm_model() or None)) if use_model else None,
         config.llm_base_url() if use_model else None,
         json.dumps(facts), json.dumps(flags),
         json.dumps(messages) if messages else None, raw,
         draft.model_dump_json() if draft else None, json.dumps(ungrounded), error,
         reply.duration_ms if reply else None,
         reply.prompt_tokens if reply else None, reply.completion_tokens if reply else None))
    review_id = cur.lastrowid

    repeats = []
    if draft:
        seen = [dict(id=p["id"], title=p["title"], status=p["status"], conditions=p["conditions"]) for p in prior]
        for h in draft.hypotheses:
            conds = [c.model_dump() for c in h.conditions]
            dup = next((p for p in seen if same_split(conds, p["conditions"])), None)
            if dup:
                repeats.append(dict(title=h.title, conditions=conds, expected=h.expected,
                                    repeats=dict(id=dup["id"], title=dup["title"], status=dup["status"])))
                continue
            seen.append(dict(id=None, title=h.title, status="proposed in this review", conditions=conds))
            hist = history_check(conn, symbol, conds, h.expected)
            conn.execute(
                "INSERT INTO hypotheses (review_id, symbol, day, title, statement, rationale, "
                "evidence_json, spec_json, refuted_if, history_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (review_id, symbol, day, h.title, h.statement, h.rationale,
                 json.dumps(h.evidence), json.dumps(dict(conditions=conds, expected=h.expected)),
                 h.refuted_if, json.dumps(hist)))
    conn.execute("UPDATE reviews SET repeats_json = ? WHERE id = ?", (json.dumps(repeats), review_id))
    conn.commit()
    return get_review(conn, review_id)


# ------------------------------------------------------------------------ reads
def _hyp(row: sqlite3.Row) -> dict:
    spec = json.loads(row["spec_json"])
    return dict(id=row["id"], review_id=row["review_id"], symbol=row["symbol"], day=row["day"],
                title=row["title"], statement=row["statement"], rationale=row["rationale"],
                evidence=json.loads(row["evidence_json"] or "[]"),
                conditions=spec["conditions"], expected=spec["expected"],
                refuted_if=row["refuted_if"], history=json.loads(row["history_json"] or "null"),
                status=row["status"], decided_at=row["decided_at"], note=row["note"])


def refresh_history(conn: sqlite3.Connection, symbol: str) -> int:
    """Re-run the tester check for hypotheses created before any tester data
    existed. Returns how many were updated."""
    if not conn.execute("SELECT 1 FROM trades WHERE source = 'tester' AND symbol = ? LIMIT 1",
                        (symbol,)).fetchone():
        return 0
    n = 0
    for r in conn.execute("SELECT id, spec_json, history_json FROM hypotheses WHERE symbol = ?",
                          (symbol,)).fetchall():
        hist = json.loads(r["history_json"] or "null")
        if hist and hist.get("verdict") != "no_history":
            continue
        spec = json.loads(r["spec_json"])
        new = history_check(conn, symbol, spec["conditions"], spec["expected"])
        conn.execute("UPDATE hypotheses SET history_json = ? WHERE id = ?", (json.dumps(new), r["id"]))
        n += 1
    if n:
        conn.commit()
    return n


def get_review(conn: sqlite3.Connection, review_id: int) -> Optional[dict]:
    r = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
    if r is not None:
        refresh_history(conn, r["symbol"])
    if r is None:
        return None
    draft = json.loads(r["review_json"]) if r["review_json"] else None
    hyps = [_hyp(h) for h in conn.execute(
        "SELECT * FROM hypotheses WHERE review_id = ? ORDER BY id", (review_id,))]
    return dict(id=r["id"], symbol=r["symbol"], day=r["day"], created_at=r["created_at"],
                status=r["status"], model=r["model"], base_url=r["base_url"], error=r["error"],
                duration_ms=r["duration_ms"], prompt_tokens=r["prompt_tokens"],
                completion_tokens=r["completion_tokens"],
                facts=json.loads(r["facts_json"]), flags=json.loads(r["flags_json"]),
                headline=draft["headline"] if draft else None,
                operations=draft["operations"] if draft else [],
                anomalies=draft["anomalies"] if draft else [],
                ungrounded_numbers=json.loads(r["ungrounded_json"] or "[]"),
                hypotheses=hyps,
                skipped_repeats=json.loads(r["repeats_json"] or "[]") if "repeats_json" in r.keys() else [])


def list_reviews(conn: sqlite3.Connection, symbol: str, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT r.id, r.day, r.created_at, r.status, r.model, r.review_json, "
        "(SELECT COUNT(*) FROM hypotheses h WHERE h.review_id = r.id) AS hypotheses "
        "FROM reviews r WHERE r.symbol = ? ORDER BY r.id DESC LIMIT ?", (symbol, limit))
    return [dict(id=r["id"], day=r["day"], created_at=r["created_at"], status=r["status"],
                 model=r["model"], hypotheses=r["hypotheses"],
                 headline=json.loads(r["review_json"])["headline"] if r["review_json"] else None)
            for r in rows]


def list_hypotheses(conn: sqlite3.Connection, symbol: str, status: Optional[str] = None) -> list[dict]:
    refresh_history(conn, symbol)
    q, a = "SELECT * FROM hypotheses WHERE symbol = ?", [symbol]
    if status:
        q += " AND status = ?"; a.append(status)
    return [_hyp(r) for r in conn.execute(q + " ORDER BY id DESC", a)]


def decide(conn: sqlite3.Connection, hyp_id: int, decision: str, note: str = "") -> Optional[dict]:
    cur = conn.execute(
        "UPDATE hypotheses SET status = ?, decided_at = ?, note = ? WHERE id = ?",
        (decision, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), note, hyp_id))
    conn.commit()
    if cur.rowcount == 0:
        return None
    return _hyp(conn.execute("SELECT * FROM hypotheses WHERE id = ?", (hyp_id,)).fetchone())


def main() -> None:
    ap = argparse.ArgumentParser(description="Run the post-session review.")
    ap.add_argument("--symbol", default="US30")
    ap.add_argument("--day", help="YYYY-MM-DD; default is the latest live day")
    ap.add_argument("--no-model", action="store_true", help="facts and flags only")
    a = ap.parse_args()

    db.init(config.db_path())
    conn = db.connect(config.db_path())
    try:
        ingest.ingest_dir(conn, config.log_dir())
        r = run_review(conn, a.symbol, a.day, use_model=not a.no_model)
    finally:
        conn.close()
    print(f"review {r['id']} for {r['symbol']} on {r['day']}: {r['status']}"
          + (f" ({r['model']})" if r["model"] else ""))
    for fl in r["flags"]:
        print(f"  [{fl['severity']}] {fl['text']}")
    if r["error"]:
        print("  model error:", r["error"])
    if r["headline"]:
        print("\n" + r["headline"])
        for line in r["operations"]:
            print("  - " + line)
        for h in r["hypotheses"]:
            print(f"\n  hypothesis: {h['title']}  ->  tester check: {h['history']['verdict']}")
        if r["ungrounded_numbers"]:
            print("\n  numbers not found in the facts:", ", ".join(r["ungrounded_numbers"]))


if __name__ == "__main__":
    main()
