"""Step 4: agent B, the research agent.

Given one APPROVED hypothesis, the model drafts a few rules that test it,
and the experiment runner judges each one under the fixed protocol. The
model's job is only to turn an idea into well-chosen, testable rules.

What the model is allowed to do, and what it is not:

  * It sees the hypothesis, the features it may filter on (with their
    spread over the development data, computed by code), the protocol, and
    the development results of the rules already tried for this hypothesis.
  * It never sees holdout results, cannot run the holdout, and cannot
    change the protocol, the exits or the session. Exits are fixed to the
    live EA's, so every variant asks "which trades?", not "which exit?".
  * Each hypothesis has a budget of experiments. Searching harder on the
    same data finds more things that pass by chance, so the budget, the
    stored count of every test, and the single holdout look are what keep a
    pass meaningful.
  * Rules already tested on this data are skipped, not re-run.

Every call is stored with its prompt, raw reply and outcome.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import List, Literal, Optional

import numpy as np
from pydantic import BaseModel, Field, ValidationError

from . import config, experiments, llm, review

MAX_PER_HYPOTHESIS = 6     # experiments, counting ones you ran by hand
MAX_PER_CALL = 3


class Proposal(BaseModel):
    name: str = Field(max_length=100)
    rationale: str = Field(default="", max_length=600)
    direction: Literal["both", "long", "short"] = "both"
    mode: Literal["keep", "exclude"] = "keep"
    filters: List[experiments.Filter] = Field(min_length=1, max_length=3)


class Reply(BaseModel):
    proposals: List[Proposal] = Field(default_factory=list, max_length=MAX_PER_CALL)
    note: str = Field(default="", max_length=600)


SYSTEM = """You are the research agent of MADEX, an automated trading research system.
You design rules that test ONE hypothesis a person has approved. Code then replays each rule over a year of US30 one-minute data and judges it by a fixed protocol you cannot change. A held-back part of the data, which you never see, decides whether a pass is real.

Every rule is the live EA's baseline signal plus filters you choose. The baseline loses about one spread per trade, so a useful filter must separate better trades from worse ones.

How "mode" is judged: "keep" means the rule trades only the matching signals, and passes if they do BETTER than the rest. "exclude" means the rule drops the matching signals, and passes if the dropped ones do WORSE than the rest. So for a hypothesis that some trades do worse, use "exclude" on those trades, or "keep" on the trades you expect to be better; never "keep" on the trades you expect to be worse. "keep X" and "exclude X" are the same split seen from opposite sides, so only one of them is ever tested.

Rules you must follow:
1. Every rule must be a fair test of the given hypothesis. Do not test unrelated ideas.
2. Use only the listed features. Choose bounds from the distributions given, so each side of the split keeps enough trades (the protocol needs at least 200 a side).
3. Prefer one filter. Use two only when the hypothesis is about two things. Simple rules are more likely to hold on unseen data.
4. Do not repeat a rule already tested; the results of earlier rules are shown. Learn from them, but do not chase a result by narrowing ranges until something passes: every extra test makes a chance pass more likely, and the holdout will expose it.
5. If the earlier results already answer the hypothesis, propose nothing and say so in "note".
6. Each rationale says in one or two sentences why the rule tests the hypothesis.

Reply with one JSON object and nothing else."""


def _distributions(ds: dict, fields: list[str]) -> dict:
    """p10 / median / p90 of each feature over baseline signals in development data."""
    idx = experiments._signals(ds, experiments.RuleSpec(name="baseline"), "dev", apply_filters=False)
    f = ds["feats"].iloc[idx]
    out = {}
    for k in fields:
        v = f[k].to_numpy(dtype=float)
        v = v[~np.isnan(v)]
        if len(v):
            p10, p50, p90 = np.percentile(v, [10, 50, 90])
            out[k] = dict(p10=round(float(p10), 3), median=round(float(p50), 3), p90=round(float(p90), 3))
    return out


def _prior(conn: sqlite3.Connection, hyp_id: int) -> list[dict]:
    """Development results of earlier rules for this hypothesis. No holdout data."""
    out = []
    for r in conn.execute("SELECT * FROM experiments WHERE hypothesis_id = ? ORDER BY id", (hyp_id,)):
        spec = json.loads(r["spec_json"])
        dev = json.loads(r["dev_json"]) if r["dev_json"] else {}
        sp, al = dev.get("split") or {}, dev.get("standalone") or {}
        out.append(dict(rule=dict(direction=spec["direction"], mode=spec["mode"], filters=spec["filters"]),
                        verdict=r["verdict"], trades=al.get("trades"), per_trade_pts=al.get("per_trade_pts"),
                        kept_trades=(sp.get("kept") or {}).get("trades"),
                        kept_per_trade=(sp.get("kept") or {}).get("per_trade_pts"),
                        rest_per_trade=(sp.get("other") or {}).get("per_trade_pts"),
                        filter_effect=sp.get("difference"), t=sp.get("t"),
                        folds_better=sp.get("folds_better")))
    return out


def build_prompt(h: dict, ds: dict, prior: list[dict], allowed: int) -> list[dict]:
    fields = list(experiments.FIELDS)
    user = {
        "hypothesis": dict(title=h["title"], statement=h["statement"], rationale=h["rationale"],
                           conditions=h["conditions"], expected=h["expected"]),
        "baseline": ("EMA(20) 2-bar slope >= 0.20 ATR and candle body >= 0.40 ATR in the same direction; "
                     "entries 15:00-19:00 server time; skipped when spread/ATR > 0.15; one position at a time; "
                     "target and stop 1 ATR, 30-bar time limit."),
        "protocol": dict(min_trades_each_side=experiments.MIN_TRADES, min_t=experiments.MIN_T,
                         folds=experiments.FOLDS, min_folds_better=experiments.MIN_FOLDS),
        "features": experiments.FIELDS,
        "feature_distributions_over_baseline_signals": _distributions(ds, fields),
        "already_tested_for_this_hypothesis": prior,
        "you_may_propose": allowed,
        "reply_shape": {"proposals": [{
            "name": "short name", "rationale": "why this tests the hypothesis",
            "direction": "both | long | short", "mode": "keep | exclude (drop the matching signals)",
            "filters": [{"feature": "one listed feature", "low": "number or null", "high": "number or null"}]}],
            "note": "optional, e.g. why you propose fewer"},
    }
    return [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": json.dumps(user, indent=1)}]


def _parse(text: str) -> Reply:
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("no JSON object in the reply")
    return Reply.model_validate(json.loads(text[i:j + 1]))


def budget(conn: sqlite3.Connection, hyp_id: int) -> dict:
    used = conn.execute("SELECT COUNT(*) FROM experiments WHERE hypothesis_id = ?", (hyp_id,)).fetchone()[0]
    return dict(used=used, limit=MAX_PER_HYPOTHESIS, left=max(0, MAX_PER_HYPOTHESIS - used))


def run(conn: sqlite3.Connection, hyp_id: int) -> dict:
    row = conn.execute("SELECT symbol FROM hypotheses WHERE id = ?", (hyp_id,)).fetchone()
    if row is None:
        raise LookupError("no such hypothesis")
    symbol = row["symbol"]
    h = next(x for x in review.list_hypotheses(conn, symbol) if x["id"] == hyp_id)
    if h["status"] != "approved":
        raise PermissionError("only approved hypotheses are researched")
    b = budget(conn, hyp_id)
    if b["left"] == 0:
        raise PermissionError(f"this hypothesis has used its budget of {MAX_PER_HYPOTHESIS} experiments")
    path = config.features_file(symbol)
    if path is None:
        raise FileNotFoundError(f"no feature export for {symbol} in {config.features_dir()}")
    ds = experiments.load_dataset(path)

    allowed = min(MAX_PER_CALL, b["left"])
    messages = build_prompt(h, ds, _prior(conn, hyp_id), allowed)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    reply, raw, parsed, error = None, None, None, None
    try:
        reply = llm.chat(messages)
        raw = reply.text
        try:
            parsed = _parse(raw)
        except (ValueError, ValidationError) as e:
            retry = messages + [{"role": "assistant", "content": raw},
                                {"role": "user", "content": "That reply was not usable: " + str(e)[:800] +
                                 "\nSend the corrected JSON object only."}]
            reply = llm.chat(retry)
            raw = reply.text
            parsed = _parse(raw)
    except llm.LLMError as e:
        error = str(e)
    except (ValueError, ValidationError) as e:
        error = "the model's reply could not be used: " + str(e)[:600]

    cur = conn.execute(
        "INSERT INTO research_runs (hypothesis_id, symbol, created_at, status, model, base_url, prompt, "
        "raw_response, error, duration_ms, prompt_tokens, completion_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (hyp_id, symbol, now, "ok" if parsed else "failed", reply.model if reply else config.llm_model() or None,
         config.llm_base_url(), json.dumps(messages), raw, error,
         reply.duration_ms if reply else None, reply.prompt_tokens if reply else None,
         reply.completion_tokens if reply else None))
    run_id = cur.lastrowid
    conn.commit()

    outcomes = []
    if parsed:
        seen = experiments.tested_hashes(conn, symbol, ds["info"]["fingerprint"])
        for p in parsed.proposals[:allowed]:
            spec = experiments.RuleSpec(name=f"H{hyp_id} B: {p.name}"[:120], direction=p.direction,
                                        mode=p.mode, filters=p.filters)
            if spec.key() in seen:
                outcomes.append(dict(name=p.name, rationale=p.rationale, status="skipped",
                                     reason="this rule was already tested on this data"))
                continue
            # "keep X" and "exclude X" divide the baseline's trades identically,
            # so the second adds no information and would only spend budget.
            mirror = spec.model_copy(update=dict(mode="exclude" if spec.mode == "keep" else "keep"))
            if mirror.key() in seen:
                outcomes.append(dict(name=p.name, rationale=p.rationale, status="skipped",
                                     reason="the same split was already tested from the other side "
                                            "(keep and exclude of the same filter)"))
                continue
            x = experiments.run(conn, symbol, spec, hyp_id, proposer="agent_b",
                                rationale=p.rationale, research_id=run_id)
            seen.add(spec.key())
            outcomes.append(dict(name=p.name, rationale=p.rationale, status="tested",
                                 experiment_id=x["id"], verdict=x["verdict"]))
        conn.execute("UPDATE research_runs SET proposals_json = ? WHERE id = ?",
                     (json.dumps(dict(proposals=outcomes, note=parsed.note)), run_id))
        conn.commit()
    return get(conn, run_id)


def get(conn: sqlite3.Connection, run_id: int) -> Optional[dict]:
    r = conn.execute("SELECT * FROM research_runs WHERE id = ?", (run_id,)).fetchone()
    if r is None:
        return None
    pj = json.loads(r["proposals_json"]) if r["proposals_json"] else {}
    return dict(id=r["id"], hypothesis_id=r["hypothesis_id"], symbol=r["symbol"], created_at=r["created_at"],
                status=r["status"], model=r["model"], error=r["error"], duration_ms=r["duration_ms"],
                prompt_tokens=r["prompt_tokens"], completion_tokens=r["completion_tokens"],
                proposals=pj.get("proposals", []), note=pj.get("note", ""),
                budget=budget(conn, r["hypothesis_id"]))


def listing(conn: sqlite3.Connection, symbol: str, hypothesis_id: Optional[int] = None) -> list[dict]:
    q, a = "SELECT id FROM research_runs WHERE symbol = ?", [symbol]
    if hypothesis_id is not None:
        q += " AND hypothesis_id = ?"
        a.append(hypothesis_id)
    return [get(conn, r[0]) for r in conn.execute(q + " ORDER BY id DESC", a)]
