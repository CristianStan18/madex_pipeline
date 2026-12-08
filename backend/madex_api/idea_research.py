"""Agent B on research ideas: other readings of one idea you confirmed.

An idea in words almost always leaves things open: "EMA 10 and EMA 20 pass
below EMA 50" can mean both crossing on the same bar, both within a few bars,
or simply both being below. The translator picks the most literal reading and
lists the others; you test that one first. Agent B then proposes the other
readings, and the experiment runner judges each one.

What keeps this from turning into a search for something that passes by luck:

  * It runs only on a confirmed idea that has already been tested once as you
    wrote it, so the literal reading always comes first.
  * CODE rejects a variant that reads any indicator your idea does not use, or
    that trades a side your idea does not trade. Periods and thresholds you
    left open may vary; new concepts may not. A different idea is yours to
    type, not the agent's to slip in.
  * The exit, session and spread gate stay those of your idea.
  * Each idea has a budget of experiments, yours included. Repeated rules are
    skipped without spending it.
  * It sees development results only, never the holdout, and cannot run it.

Every call is stored with its prompt, raw reply and what happened to each
proposal.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field, ValidationError

from . import config, experiments, ideas, llm, rules

MAX_PER_IDEA = 6        # experiments on one idea, yours included
MAX_PER_CALL = 3


class Proposal(BaseModel):
    name: str = Field(max_length=100)
    reading: str = Field(default="", max_length=600)
    long: Optional[str] = Field(None, max_length=1000)
    short: Optional[str] = Field(None, max_length=1000)


class Reply(BaseModel):
    proposals: List[Proposal] = Field(default_factory=list, max_length=MAX_PER_CALL)
    note: str = Field(default="", max_length=600)


SYSTEM = """You are the research agent of MADEX, an automated trading research system.
A person described a trading idea in words. It was translated into the rule language below, the person confirmed the translation, and it was tested. Your job is to propose OTHER READINGS OF THE SAME IDEA, which code then replays over a year of US30 one-minute data and judges by a fixed protocol you cannot change. A held-back part of the data, which you never see, decides later whether a pass is real.

THE LANGUAGE
{grammar}

SERIES (nothing else exists)
{vocab}

The system applies these to every rule, so never write them: entries only in the session hours, a spread gate, one position at a time, entry at the next bar's open, the idea's exit. A rule is evaluated when each one-minute bar closes, from that bar and earlier bars only.

WHAT A VARIANT IS
- Another reading of a word or phrase the idea leaves open. The translator's "assumptions" name the reading it chose and the alternatives; those alternatives are the first candidates. Example: "passes below" read as crossing on the signal bar, crossing within the last few bars, or simply being below.
- Or another value for a number the person did NOT state. Numbers the person stated (for example "EMA 10") stay exactly as stated.

WHAT A VARIANT IS NOT
- New indicators or series the idea does not use. Code rejects any variant that reads a series the confirmed rule does not read.
- New conditions the person did not describe, or dropping ones they did.
- A side the idea does not trade. Keep long and short exactly as in the confirmed rule (null stays null).

HOW TO CHOOSE
1. Read the earlier results. If the rule had too few trades to judge, a looser reading is a fair test. If it lost money over enough trades, test a genuinely different reading only; do not tweak numbers until something passes. Every extra test makes a chance pass more likely, and the holdout will expose it.
2. If the earlier results already answer the idea (for example every reasonable reading loses), propose nothing and say so in "note".
3. Each proposal's "reading" says in one sentence which open point of the idea it reads differently, and how.

Reply with one JSON object and nothing else, shaped as:
{{"proposals": [{{"name": "short name", "reading": "which open point, read how", "long": "rule or null", "short": "rule or null"}}], "note": "optional"}}"""


def build_prompt(idea: dict, prior: list[dict], allowed: int) -> list[dict]:
    vocab = "\n".join(f"  {k}: {v}" for k, v in rules.vocabulary().items())
    user = {
        "idea_in_the_persons_words": idea["text"],
        "confirmed_rule": dict(long=idea["long_rule"], short=idea["short_rule"]),
        "confirmed_rule_in_words": dict(long=idea["long_words"], short=idea["short_words"]),
        "translator_assumptions": idea["assumptions"],
        "series_the_idea_uses": sorted(_names(idea["long_rule"], idea["short_rule"])),
        "protocol": dict(min_trades=experiments.MIN_TRADES, min_t_across_days=experiments.MIN_T,
                         folds=experiments.FOLDS, min_folds_profitable=experiments.MIN_FOLDS,
                         note="a rule passes if it makes money per trade after the spread"),
        "already_tested_for_this_idea": prior,
        "you_may_propose": allowed,
    }
    return [{"role": "system", "content": SYSTEM.format(grammar=ideas._grammar(), vocab=vocab)},
            {"role": "user", "content": json.dumps(user, indent=1)}]


def _names(long: Optional[str], short: Optional[str]) -> set:
    out = set()
    for r in (long, short):
        if r:
            out |= rules.series_names(rules.parse(r))
    return out


def _prior(conn: sqlite3.Connection, idea_id: int) -> list[dict]:
    """Development results of every test of this idea. No holdout data."""
    out = []
    for r in conn.execute("SELECT * FROM experiments WHERE idea_id = ? ORDER BY id", (idea_id,)):
        spec = json.loads(r["spec_json"])
        dev = json.loads(r["dev_json"]) if r["dev_json"] else {}
        al, ref = dev.get("standalone") or {}, dev.get("reference") or {}
        out.append(dict(rule=dict(long=spec.get("long"), short=spec.get("short")),
                        by="agent B" if r["proposer"] == "agent_b" else "the person",
                        verdict=r["verdict"], signals=dev.get("signals"), trades=al.get("trades"),
                        per_trade_pts=al.get("per_trade_pts"), t_across_days=al.get("t_days"),
                        folds_profitable=sum(1 for f in al.get("folds", []) if (f["per_trade_pts"] or 0) > 0),
                        baseline_per_trade_pts=ref.get("per_trade_pts")))
    return out


def _parse(text: str) -> Reply:
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("no JSON object in the reply")
    return Reply.model_validate(json.loads(text[i:j + 1]))


def budget(conn: sqlite3.Connection, idea_id: int) -> dict:
    used = conn.execute("SELECT COUNT(*) FROM experiments WHERE idea_id = ?", (idea_id,)).fetchone()[0]
    return dict(used=used, limit=MAX_PER_IDEA, left=max(0, MAX_PER_IDEA - used))


def check_variant(idea: dict, long: Optional[str], short: Optional[str]) -> Optional[str]:
    """Why a variant is not a reading of this idea, or None if it is."""
    long = " ".join(long.split()) if long and long.strip() else None
    short = " ".join(short.split()) if short and short.strip() else None
    for side, mine, theirs in (("long", long, idea["long_rule"]), ("short", short, idea["short_rule"])):
        if bool(mine) != bool(theirs):
            return (f"it adds a {side} rule, and the idea does not trade {side}" if mine
                    else f"it drops the {side} rule the idea has")
    try:
        names = _names(long, short)
    except rules.RuleError as e:
        return f"the rule does not parse: {e}"
    extra = sorted(names - _names(idea["long_rule"], idea["short_rule"]))
    if extra:
        return f"it reads {', '.join(extra)}, which the idea does not use"
    return None


def run(conn: sqlite3.Connection, idea_id: int) -> dict:
    idea = ideas.get(conn, idea_id)
    if idea is None:
        raise LookupError("no such idea")
    if idea["status"] != "confirmed":
        raise PermissionError("agent B works only on a confirmed idea")
    if not idea["experiments"]:
        raise PermissionError("test the idea as you confirmed it first; agent B then tries the other readings")
    b = budget(conn, idea_id)
    if b["left"] == 0:
        raise PermissionError(f"this idea has used its budget of {MAX_PER_IDEA} experiments")
    path = config.features_file(idea["symbol"])
    if path is None:
        raise FileNotFoundError(f"no feature export for {idea['symbol']} in {config.features_dir()}")
    ds = experiments.load_dataset(path)

    allowed = min(MAX_PER_CALL, b["left"])
    messages = build_prompt(idea, _prior(conn, idea_id), allowed)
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
        "INSERT INTO idea_runs (idea_id, symbol, created_at, status, model, base_url, prompt, raw_response, "
        "error, duration_ms, prompt_tokens, completion_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (idea_id, idea["symbol"], now, "ok" if parsed else "failed",
         reply.model if reply else config.llm_model() or None, config.llm_base_url(), json.dumps(messages),
         raw, error, reply.duration_ms if reply else None, reply.prompt_tokens if reply else None,
         reply.completion_tokens if reply else None))
    run_id = cur.lastrowid
    conn.commit()

    outcomes = []
    if parsed:
        seen = experiments.tested_hashes(conn, idea["symbol"], ds["info"]["fingerprint"])
        exit_ = experiments.Exit(**idea["exit"]) if idea["exit"] else experiments.Exit()
        for p in parsed.proposals[:allowed]:
            out = dict(name=p.name, rationale=p.reading)
            why = check_variant(idea, p.long, p.short)
            if why:
                outcomes.append(dict(out, status="skipped", reason=why))
                continue
            spec = experiments.SignalSpec(name=f"I{idea_id} B: {p.name}"[:120], long=p.long, short=p.short,
                                          exit=exit_)
            if spec.key() in seen:
                outcomes.append(dict(out, status="skipped", reason="this rule was already tested on this data"))
                continue
            x = experiments.run_signal(conn, idea["symbol"], spec, idea_id=idea_id, proposer="agent_b",
                                       rationale=p.reading, idea_run_id=run_id)
            seen.add(spec.key())
            outcomes.append(dict(out, status="tested", experiment_id=x["id"], verdict=x["verdict"],
                                 long=spec.long, short=spec.short))
        conn.execute("UPDATE idea_runs SET proposals_json = ? WHERE id = ?",
                     (json.dumps(dict(proposals=outcomes, note=parsed.note)), run_id))
        conn.commit()
    return get(conn, run_id)


def get(conn: sqlite3.Connection, run_id: int) -> Optional[dict]:
    r = conn.execute("SELECT * FROM idea_runs WHERE id = ?", (run_id,)).fetchone()
    if r is None:
        return None
    pj = json.loads(r["proposals_json"]) if r["proposals_json"] else {}
    return dict(id=r["id"], idea_id=r["idea_id"], symbol=r["symbol"], created_at=r["created_at"],
                status=r["status"], model=r["model"], error=r["error"], duration_ms=r["duration_ms"],
                prompt_tokens=r["prompt_tokens"], completion_tokens=r["completion_tokens"],
                proposals=pj.get("proposals", []), note=pj.get("note", ""), budget=budget(conn, r["idea_id"]))


def listing(conn: sqlite3.Connection, symbol: str, idea_id: Optional[int] = None) -> list[dict]:
    q, a = "SELECT id FROM idea_runs WHERE symbol = ?", [symbol]
    if idea_id is not None:
        q += " AND idea_id = ?"
        a.append(idea_id)
    return [get(conn, r[0]) for r in conn.execute(q + " ORDER BY id DESC", a)]
