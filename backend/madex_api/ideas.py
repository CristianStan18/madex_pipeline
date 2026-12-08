"""Research ideas: a person's idea in words, translated into the rule language.

The flow, and who does what:

  PERSON  types the idea in their own words.
  MODEL   translates it into rules (rules.py), lists every reading it had to
          choose ("assumptions"), and says plainly when the language cannot
          express the idea ("missing") instead of approximating it.
  CODE    parses the rules (one corrective retry with the parser's message),
          and writes them back out in words, so the person checks what will
          actually run rather than the model's summary of it.
  PERSON  confirms, edits, or rejects. Nothing is tested before confirmation.
  CODE    tests a confirmed idea with the experiment runner.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, ValidationError

from . import config, experiments, llm, rules


class ExitIn(BaseModel):
    tp_atr: float = Field(1.0, gt=0, le=10)
    sl_atr: float = Field(1.0, gt=0, le=10)
    max_bars: int = Field(30, ge=1, le=240)


class Translation(BaseModel):
    status: Literal["ok", "not_expressible"]
    name: str = Field(default="idea", max_length=100)
    long: Optional[str] = Field(None, max_length=1000)
    short: Optional[str] = Field(None, max_length=1000)
    exit: Optional[ExitIn] = None
    assumptions: List[str] = Field(default_factory=list, max_length=10)
    missing: List[str] = Field(default_factory=list, max_length=10)


def _grammar() -> str:
    return rules.__doc__.split("Grammar", 1)[1].strip()


SYSTEM = """You translate trading ideas into the MADEX rule language. You do not judge the idea; code will test it.

THE LANGUAGE
{grammar}

SERIES YOU MAY USE (nothing else exists)
{vocab}

The system already applies these to every rule, so do not write them yourself: entries only 15:00-19:00 server time, a spread gate, one position at a time, entry at the next bar's open. A rule is evaluated when each one-minute bar closes, using that bar and earlier bars only.

HOW TO TRANSLATE
1. Translate literally. Do not add conditions the person did not state, and do not drop any they did.
2. Where the wording allows more than one reading (for example "passes below" can mean crossing on this bar, crossing within the last few bars, or simply being below), choose the most literal reading, write the rule that way, and add one line to "assumptions" naming the reading you chose and the alternatives.
3. "price" means close. Distances "in ATR" are written as multiples of atr.
4. If any part of the idea cannot be written with the series above, set "status" to "not_expressible", list each missing piece in "missing", and leave the rules null. Never approximate a piece you cannot express.
5. Write "long" for buy entries and "short" for sell entries; leave one null if the idea is one-sided.
6. Set "exit" only if the idea states a target, stop or holding time (target and stop in ATR multiples, holding time in one-minute bars). Otherwise leave it null and the default (1 ATR, 1 ATR, 30 bars) is used.

EXAMPLES
Idea: "buy when the 20 EMA has risen by at least 0.2 ATR over two bars and the candle body is at least 0.4 ATR"
{{"status": "ok", "name": "EMA slope and strong body", "long": "ema(20) - ema(20)[2] >= 0.2 * atr and close - open >= 0.4 * atr", "short": null, "exit": null, "assumptions": [], "missing": []}}

Idea: "sell when RSI is overbought and the order book shows heavy selling"
{{"status": "not_expressible", "name": "RSI and order book", "long": null, "short": null, "exit": null, "assumptions": ["overbought read as rsi(14) > 70"], "missing": ["order book data: the system has no depth-of-market history"]}}

Reply with one JSON object with exactly the keys: status, name, long, short, exit, assumptions, missing."""


def build_prompt(text: str) -> list[dict]:
    vocab = "\n".join(f"  {k}: {v}" for k, v in rules.vocabulary().items())
    return [{"role": "system", "content": SYSTEM.format(grammar=_grammar(), vocab=vocab)},
            {"role": "user", "content": "Idea: " + text.strip()}]


def _parse_reply(text: str) -> Translation:
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("no JSON object in the reply")
    t = Translation.model_validate(json.loads(text[i:j + 1]))
    if t.status == "ok":
        if not t.long and not t.short:
            raise ValueError("status is ok but both rules are empty")
        for side in ("long", "short"):
            r = getattr(t, side)
            if r:
                try:
                    rules.parse(r)
                except rules.RuleError as e:
                    raise ValueError(f"the {side} rule does not parse: {e}")
    return t


def translate(conn: sqlite3.Connection, symbol: str, text: str) -> dict:
    text = text.strip()
    if len(text) < 5:
        raise ValueError("describe the idea in at least a few words")
    messages = build_prompt(text)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    reply, raw, t, error = None, None, None, None
    try:
        reply = llm.chat(messages)
        raw = reply.text
        try:
            t = _parse_reply(raw)
        except (ValueError, ValidationError) as e:
            retry = messages + [{"role": "assistant", "content": raw},
                                {"role": "user", "content": "That reply was not usable: " + str(e)[:800] +
                                 "\nFix it and send the JSON object only."}]
            reply = llm.chat(retry)
            raw = reply.text
            t = _parse_reply(raw)
    except llm.LLMError as e:
        error = str(e)
    except (ValueError, ValidationError) as e:
        error = "the translation could not be used: " + str(e)[:600]

    status = "failed" if t is None else ("draft" if t.status == "ok" else "not_expressible")
    cur = conn.execute(
        "INSERT INTO ideas (symbol, created_at, text, status, long_rule, short_rule, exit_json, assumptions_json, "
        "missing_json, model, prompt, raw_response, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (symbol, now, text, status,
         t.long if t and t.status == "ok" else None, t.short if t and t.status == "ok" else None,
         t.exit.model_dump_json() if t and t.exit else None,
         json.dumps(t.assumptions if t else []), json.dumps(t.missing if t else []),
         reply.model if reply else (config.llm_model() or None), json.dumps(messages), raw, error))
    conn.commit()
    return get(conn, cur.lastrowid)


def confirm(conn: sqlite3.Connection, idea_id: int, long: Optional[str] = None, short: Optional[str] = None,
            exit: Optional[dict] = None, edit: bool = False) -> dict:
    """Confirm the idea as it stands, or with the person's edited rules."""
    idea = get(conn, idea_id)
    if idea is None:
        raise LookupError("no such idea")
    if idea["status"] not in ("draft", "confirmed", "not_expressible", "failed", "rejected"):
        raise PermissionError(f"cannot confirm an idea that is {idea['status']}")
    new_long, new_short = (long, short) if edit else (idea["long_rule"], idea["short_rule"])
    new_long = " ".join(new_long.split()) if new_long and new_long.strip() else None
    new_short = " ".join(new_short.split()) if new_short and new_short.strip() else None
    if not new_long and not new_short:
        raise ValueError("there is no rule to confirm: write a long rule, a short rule, or both")
    for side, r in (("long", new_long), ("short", new_short)):
        if r:
            try:
                rules.parse(r)
            except rules.RuleError as e:
                raise ValueError(f"the {side} rule does not parse: {e}")
    ex = ExitIn(**exit).model_dump_json() if exit else None
    changed = edit and (new_long != idea["long_rule"] or new_short != idea["short_rule"] or ex is not None)
    conn.execute(
        "UPDATE ideas SET status = 'confirmed', long_rule = ?, short_rule = ?, exit_json = COALESCE(?, exit_json), "
        "edited = edited OR ?, decided_at = ? WHERE id = ?",
        (new_long, new_short, ex, 1 if changed else 0, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), idea_id))
    conn.commit()
    return get(conn, idea_id)


def reject(conn: sqlite3.Connection, idea_id: int) -> dict:
    if get(conn, idea_id) is None:
        raise LookupError("no such idea")
    conn.execute("UPDATE ideas SET status = 'rejected', decided_at = ? WHERE id = ?",
                 (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), idea_id))
    conn.commit()
    return get(conn, idea_id)


def spec_for(idea: dict) -> "experiments.SignalSpec":
    ex = idea["exit"] or {}
    return experiments.SignalSpec(name=f"I{idea['id']}: {idea['text'][:80]}", long=idea["long_rule"],
                                  short=idea["short_rule"], exit=experiments.Exit(**ex) if ex else experiments.Exit())


def test(conn: sqlite3.Connection, idea_id: int) -> dict:
    idea = get(conn, idea_id)
    if idea is None:
        raise LookupError("no such idea")
    if idea["status"] != "confirmed":
        raise PermissionError("confirm the idea's rules before testing them")
    return experiments.run_signal(conn, idea["symbol"], spec_for(idea), idea_id=idea_id)


def get(conn: sqlite3.Connection, idea_id: int) -> Optional[dict]:
    r = conn.execute("SELECT * FROM ideas WHERE id = ?", (idea_id,)).fetchone()
    if r is None:
        return None
    words = experiments.check_rules(r["long_rule"], r["short_rule"])
    tests = [dict(id=x["id"], verdict=x["verdict"], created_at=x["created_at"]) for x in
             conn.execute("SELECT id, verdict, created_at FROM experiments WHERE idea_id = ? ORDER BY id",
                          (idea_id,))]
    return dict(id=r["id"], symbol=r["symbol"], created_at=r["created_at"], text=r["text"], status=r["status"],
                long_rule=r["long_rule"], short_rule=r["short_rule"],
                long_words=(words["long"] or {}).get("words"), short_words=(words["short"] or {}).get("words"),
                exit=json.loads(r["exit_json"]) if r["exit_json"] else None,
                assumptions=json.loads(r["assumptions_json"] or "[]"), missing=json.loads(r["missing_json"] or "[]"),
                model=r["model"], error=r["error"], edited=bool(r["edited"]), decided_at=r["decided_at"],
                experiments=tests)


def listing(conn: sqlite3.Connection, symbol: str) -> list[dict]:
    return [get(conn, r[0]) for r in conn.execute("SELECT id FROM ideas WHERE symbol = ? ORDER BY id DESC", (symbol,))]
