"""One Markdown document with everything the dashboard shows.

Every figure comes from metrics.py, the same functions behind the API and
the dashboard, so the report and the screen always agree. Useful for keeping
a dated record of a run, pasting into notes or the thesis, or sharing.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Optional

from . import experiments, idea_research, ingest, metrics, research, review, rulefile


def run_name(source: str) -> str:
    """live -> 'live'; tester -> 'Strategy Tester'; fwd-E5 -> 'forward test E5'."""
    if source == "live":
        return "live"
    if source == "tester":
        return "Strategy Tester"
    if source.startswith("tester-fwd-"):
        return f"Strategy Tester, rule {source[len('tester-fwd-'):]}"
    if source.startswith("fwd-"):
        return f"forward test {source[len('fwd-'):]}"
    return source

REASONS = {"taken": "Taken", "in_position": "Already in a trade", "spread_gate": "Spread too wide",
           "max_trades": "Daily cap reached", "out_of_session": "Outside session hours",
           "trading_disabled": "Algo trading off", "stops_too_close": "Stop too close",
           "send_failed": "Order rejected", "unknown": "Unknown"}
VERDICTS = {"profitable_dev": "profitable on development data", "filter_helps": "improves baseline, still loses",
            "rejected": "rejected", "insufficient": "not enough trades", None: "failed"}
EXITS = {"sl": "Stop", "tp": "Target", "time": "Time limit", "other": "Other"}


def _n(x, nd=1, sign=False) -> str:
    if x is None:
        return "–"
    return f"{x:+,.{nd}f}" if sign else f"{x:,.{nd}f}"


def _table(head: list[str], rows: list[list]) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "|".join(" --- " for _ in head) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in r) + " |")
    return out + [""]


def _summary_rows(s: dict) -> list[list]:
    return [["Trades", f"{s['trades']:,}"], ["Days", s["days"]],
            ["Net", f"{_n(s['net_pts'], 0, True)} pts"],
            ["Per trade", f"{_n(s['per_trade_pts'], 2, True)} pts"],
            ["Win rate", f"{_n(s['win_rate'])}%"], ["Profit factor", _n(s["profit_factor"], 2)],
            ["Max drawdown", f"{_n(s['max_drawdown_pts'], 0)} pts"],
            ["Account result", _n(s["account_result"], 2, True)],
            ["Median hold", f"{_n(s['median_hold_secs'], 0)} s"]]


def build(conn: sqlite3.Connection, symbol: str, source: str, start: Optional[str] = None,
          end: Optional[str] = None, session_minutes: int = 240,
          trade_rows: int = 200) -> str:
    sc = (source, symbol, start, end)
    S = metrics.summary(conn, *sc)
    name = run_name(source)
    span = f"{start or 'first day'} to {end or 'last day'}"
    L = [f"# MADEX report: {symbol}, {name} run", "",
         f"Period: {span}. Generated {datetime.now():%Y-%m-%d %H:%M}. "
         "Times are broker server time; points are price points (0.1 of a chart unit on US30).", ""]

    # ---- summary
    L += ["## Summary", ""] + _table(["Measure", "Value"], _summary_rows(S))
    if 0 < S["trades"] < 100:
        L += [f"With {S['trades']} trades the per-trade and win-rate figures are mostly noise; "
              "about 100 or more are needed before they mean anything.", ""]

    if S["trades"]:
        L += ["## By day", ""] + _table(
            ["Day", "Trades", "Net pts", "Win %", "Note"],
            [[d["day"], d["trades"], _n(d["net_pts"], 0, True), _n(d["win_rate"]), d.get("holiday") or ""]
             for d in metrics.daily(conn, *sc)])
        L += ["## By hour of entry", ""] + _table(
            ["Hour", "Trades", "Net pts", "Pts per trade", "Win %"],
            [[h["hour"], h["trades"], _n(h["net_pts"], 0, True), _n(h["per_trade_pts"], 1, True),
              _n(h["win_rate"])] for h in metrics.hourly(conn, *sc)])

    # ---- decisions
    D = metrics.decisions(conn, *sc)
    if D["by_reason"]:
        L += ["## Decisions", "",
              f"{D['signals_in_session']:,} signals in session, {D['taken']:,} taken "
              f"({_n(D['taken_share'])}%). {D['signals_outside_session']:,} signals outside session hours.", ""]
        L += _table(["Outcome", "Signals"], [[REASONS.get(r["reason"], r["reason"]), r["signals"]]
                                              for r in D["by_reason"] if r["reason"] != "out_of_session"])
        L += _table(["Hour", "Taken", "Skipped"], [[h["hour"], h["taken"], h["skipped"]] for h in D["by_hour"]])
        if D["faults"]:
            L += ["Signals lost to a fault rather than a rule:", ""] + _table(
                ["Time", "Dir", "Reason", "Retcode"],
                [[f["time"], f["dir"], REASONS.get(f["reason"], f["reason"]), f["retcode"]] for f in D["faults"]])

    # ---- execution
    E = metrics.execution(conn, *sc)
    if E["trades"]:
        L += ["## Execution", "",
              "Positive means worse than planned. Stop and target misses are measured from "
              "their own price levels, with entry slippage taken out.", ""]
        L += _table(["Measure", "Value"], [
            ["Entry slippage", f"{_n(E['entry_slip_pts'], 2, True)} pts"],
            ["Stop miss", f"{_n(E['stop_miss_pts'], 2, True)} pts"],
            ["Target miss", f"{_n(E['target_miss_pts'], 2, True)} pts"],
            ["Trades matched to their decision", f"{E['matched']} of {E['trades']}"]])
        L += _table(["Exit", "Trades", "Average pts", "Worst", "Best"],
                    [[EXITS.get(k["exit_kind"], k["exit_kind"]), k["trades"], _n(k["average_pts"], 1, True),
                      _n(k["worst_pts"], 0, True), _n(k["best_pts"], 0, True)] for k in E["by_exit"]])
        if E["largest_exit_misses"]:
            L += ["Largest exit misses:", ""] + _table(
                ["Entry", "Dir", "Exit", "Pts", "Miss pts"],
                [[m["entry_time"], m["dir"], EXITS.get(m["exit_kind"], m["exit_kind"]),
                  _n(m["pnl_pts"], 0, True), _n(m["exit_miss_pts"], 1, True)] for m in E["largest_exit_misses"]])

    # ---- uptime
    U = metrics.uptime(conn, *sc, session_minutes=session_minutes)
    L += ["## Uptime", ""]
    if not U["has_heartbeat"]:
        L += ["No heartbeat data, so the time the EA was not running cannot be measured.", ""]
    else:
        L += [f"Running {_n(U['running_pct'])}% of the session on average, able to trade "
              f"{_n(U['able_pct'])}% (session = {session_minutes} minutes).", ""]
        L += _table(["Day", "Running %", "Able to trade %"],
                    [[d["day"], _n(d["running_pct"]), _n(d["able_pct"])] for d in U["days"]])

    # ---- forward test: what the backtest expected
    if source.startswith("fwd-"):
        F = rulefile.expectation(conn, source)
        if F["experiment"]:
            L += ["## Backtest of this rule", "",
                  f"Experiment {F['experiment']}: {F['name']} (verdict: {F['verdict']}). "
                  "The forward test is the rule's first unseen data after the holdout.", ""]
            rows = [["Forward test (this report)", S["trades"], _n(S["per_trade_pts"], 1, True), _n(S["win_rate"])],
                    ["Backtest, development", F["dev"]["trades"], _n(F["dev"]["per_trade_pts"], 1, True),
                     _n(F["dev"]["win_rate"])]]
            if F["holdout"]:
                rows.append(["Backtest, holdout", F["holdout"]["trades"],
                             _n(F["holdout"]["per_trade_pts"], 1, True), _n(F["holdout"]["win_rate"])])
            L += _table(["Run", "Trades", "Pts per trade", "Win %"], rows)

    # ---- live vs tester
    if source == "live" or source.startswith("fwd-"):
        C = metrics.compare(conn, symbol, source, ingest.tester_of(source))
        if C["tester_all"]["trades"]:
            L += ["## Live against Strategy Tester", ""]
            runs = [("Live", C["live"])] + ([("Tester, same days", C["tester_same_days"])]
                                            if C["tester_same_days"] else []) + [("Tester, whole run", C["tester_all"])]
            L += _table(["Run", "Trades", "Pts per trade", "Win %", "Profit factor"],
                        [[n, s["trades"], _n(s["per_trade_pts"], 1, True), _n(s["win_rate"]),
                          _n(s["profit_factor"], 2)] for n, s in runs])
            if not C["tester_same_days"]:
                L += [f"The tester run ends {C['tester_last_day']}, before the live days, so trades "
                      "cannot be matched one by one.", ""]
            else:
                L += [f"Matched trade by trade: {len(C['matched'])} in both, {C['live_only']} live only, "
                      f"{C['tester_only']} tester only.", ""]

    # ---- reviews and hypotheses
    if source == "live":
        revs = [r for r in review.list_reviews(conn, symbol, 500)
                if r["model"] and r["status"] == "ok"
                and (start is None or r["day"] >= start) and (end is None or r["day"] <= end)]
        latest = {}
        for r in revs:                       # list is newest first: keep the latest per day
            latest.setdefault(r["day"], r["id"])
        if latest:
            L += ["## Post-session reviews", "",
                  "Figures and flags are computed by code; the wording is the model's.", ""]
            for day in sorted(latest):
                R = review.get_review(conn, latest[day])
                L += [f"### {day}", "", f"**{R['headline']}**", ""]
                L += [f"- {x}" for x in R["operations"]] + [""]
                if R["flags"]:
                    L += ["Flags: " + "; ".join(f["text"] for f in R["flags"]), ""]
                if R["ungrounded_numbers"]:
                    L += ["Numbers in this text not found in the facts: "
                          + ", ".join(R["ungrounded_numbers"]), ""]
                if R.get("skipped_repeats"):
                    L += ["Dropped as repeats of earlier hypotheses: " + "; ".join(
                        f"{x['title']} (repeats {x['repeats']['title']}, {x['repeats']['status']})"
                        for x in R["skipped_repeats"]), ""]
                L += [f"_Model {R['model']}, {R['created_at']}._", ""]
        hyps = [h for h in review.list_hypotheses(conn, symbol)
                if (start is None or h["day"] >= start) and (end is None or h["day"] <= end)]
        if hyps:
            L += ["## Hypotheses", ""] + _table(
                ["Day", "Title", "Expected", "Tester check", "Tester t", "Status", "Note"],
                [[h["day"], h["title"], h["expected"], (h["history"] or {}).get("verdict"),
                  _n((h["history"] or {}).get("t"), 2, True), h["status"], h["note"] or ""]
                 for h in hyps])

    # ---- experiments and agent B (not tied to the date filter: they run on the feature export)
    exps = experiments.listing(conn, symbol, 2000)
    if exps:
        ds = exps[0]["dataset"] or {}
        L += ["## Experiments", "",
              f"{len(exps)} experiments on record, run on {ds.get('file', 'the feature export')} "
              f"({ds.get('first', '?')[:10]} to {ds.get('last', '?')[:10]}; holdout from "
              f"{ds.get('holdout_start', '?')}). Judged by the fixed protocol: a filter must beat the rest "
              f"of the baseline's trades with t >= {experiments.MIN_T:g} and in {experiments.MIN_FOLDS} of "
              f"{experiments.FOLDS} folds, with at least {experiments.MIN_TRADES} trades a side (optimisation); "
              f"a new signal must make money per trade with t >= {experiments.MIN_T:g} across days and in "
              f"{experiments.MIN_FOLDS} of {experiments.FOLDS} folds, with at least {experiments.MIN_TRADES} "
              "trades (research); the holdout is used at most once per rule. Not limited by the report's dates.", ""]

        def rule(spec):
            if "filters" not in spec:                      # a research signal rule
                return " / ".join(f"{side}: {spec[side]}" for side in ("long", "short") if spec.get(side))
            parts = []
            for f in spec["filters"]:
                lo, hi = f["low"], f["high"]
                parts.append(f"{f['feature']} = {lo:g}" if lo is not None and lo == hi else
                             f"{f['feature']}" + (f" >= {lo:g}" if lo is not None else "")
                             + (f" <= {hi:g}" if hi is not None else ""))
            text = (("keep " if spec["mode"] == "keep" else "exclude ") + " and ".join(parts)) if parts else "baseline"
            return text + ("" if spec["direction"] == "both" else f", {spec['direction']} only")

        L += _table(["#", "Name", "By", "Rule", "Verdict", "Trades", "Pts per trade", "Filter effect", "t",
                     "Holdout", "Test no."],
                    [[e["id"], e["name"],
                      ("agent B" if e.get("proposer") == "agent_b" else "you")
                      + (", research" if e.get("kind") == "signal" else ", optimisation"),
                      rule(e["spec"]), VERDICTS.get(e["verdict"], e["verdict"]), e["trades"] or "–",
                      _n(e["per_trade_pts"], 1, True), _n(e["split_difference"], 1, True),
                      _n(e["split_t"], 2, True),
                      "–" if e["holdout_held"] is None else ("held" if e["holdout_held"] else "failed"),
                      e["n_on_dataset"]] for e in sorted(exps, key=lambda x: x["id"])])
        runs = ([dict(r, what=f"hypothesis {r['hypothesis_id']}", tag="H") for r in research.listing(conn, symbol)] +
                [dict(r, what=f"idea {r['idea_id']}", tag="I") for r in idea_research.listing(conn, symbol)])
        if runs:
            L += ["### Agent B", ""]
            for r in sorted(runs, key=lambda x: x["created_at"]):
                head = f"Run {r['tag']}{r['id']}, {r['what']}, {r['created_at']}, {r['model'] or 'no model'}"
                if r["status"] != "ok":
                    L += [f"- {head}: failed ({r['error']})"]
                    continue
                L += [f"- {head}" + (f". Note: {r['note']}" if r["note"] else "")]
                for p_ in r["proposals"]:
                    res = (f"{VERDICTS.get(p_['verdict'], p_['verdict'])} (experiment {p_['experiment_id']})"
                           if p_["status"] == "tested" else f"skipped, {p_['reason']}")
                    L += [f"  - {p_['name']}: {res}. {p_['rationale']}"]
            L += [""]

    # ---- trades
    if S["trades"]:
        T = metrics.trades(conn, *sc, limit=trade_rows)
        L += ["## Trades", ""]
        if S["trades"] > len(T):
            L += [f"The latest {len(T)} of {S['trades']:,}.", ""]
        L += _table(["Entry", "Exit", "Dir", "Exit kind", "Pts", "Held s", "Entry slip", "Exit miss"],
                    [[t["entry_time"], t["exit_time"], t["dir"], EXITS.get(t["exit_kind"], t["exit_kind"]),
                      _n(t["pnl_pts"], 0, True), t["held_secs"], _n(t["slip_pts"], 1, True),
                      _n(t["exit_miss_pts"], 1, True)] for t in T])
    return "\n".join(L).rstrip() + "\n"
