"""Every number the API serves is computed here, from the database.

This module is the single source of figures for the dashboard and, later,
for the review agent: the agent is given these results and never does its
own arithmetic.

Conventions
  * Points are the symbol's price points (0.1 of a chart unit on US30).
  * Dates filter on a trade's ENTRY time and a decision's time, inclusive.
  * "Miss" on an exit is positive when the fill was worse than planned,
    for stops and targets alike.
"""
from __future__ import annotations

from . import market_calendar
import sqlite3
from statistics import median
from typing import Optional

FAULT_REASONS = ("trading_disabled", "send_failed", "stops_too_close", "unknown")


def _where(source: str, symbol: str, start: Optional[str], end: Optional[str], col: str):
    sql = f"source = ? AND symbol = ?"
    args: list = [source, symbol]
    if start:
        sql += f" AND date({col}) >= ?"; args.append(start)
    if end:
        sql += f" AND date({col}) <= ?"; args.append(end)
    return sql, args


def stats_from_pnl(rows) -> dict:
    """rows: iterable of (pnl_pts, profit, held_secs, entry_day), in exit order."""
    pnl = [r[0] for r in rows]
    n = len(pnl)
    if n == 0:
        return dict(trades=0, days=0, net_pts=0.0, per_trade_pts=None, win_rate=None,
                    profit_factor=None, max_drawdown_pts=None, account_result=0.0,
                    median_hold_secs=None)
    gain = sum(p for p in pnl if p > 0)
    loss = -sum(p for p in pnl if p <= 0)
    eq = peak = dd = 0.0
    for p in pnl:
        eq += p
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    holds = [r[2] for r in rows if r[2] is not None]
    return dict(
        trades=n,
        days=len({r[3] for r in rows}),
        net_pts=round(sum(pnl), 1),
        per_trade_pts=round(sum(pnl) / n, 2),
        win_rate=round(100.0 * sum(1 for p in pnl if p > 0) / n, 1),
        profit_factor=round(gain / loss, 2) if loss > 0 else None,
        max_drawdown_pts=round(dd, 1),
        account_result=round(sum((r[1] or 0.0) for r in rows), 2),
        median_hold_secs=median(holds) if holds else None)


def sources(conn: sqlite3.Connection) -> list[dict]:
    q = """
    SELECT source, symbol, MIN(first) AS first_day, MAX(last) AS last_day,
           SUM(trades) AS trades, SUM(decisions) AS decisions, MAX(last_entry) AS last_entry
    FROM (
      SELECT source, symbol, date(MIN(entry_time)) first, date(MAX(entry_time)) last,
             COUNT(*) trades, 0 decisions, MAX(exit_time) last_entry
      FROM trades GROUP BY source, symbol
      UNION ALL
      SELECT source, symbol, date(MIN(time)), date(MAX(time)), 0, COUNT(*), MAX(time)
      FROM decisions GROUP BY source, symbol
    ) GROUP BY source, symbol ORDER BY symbol, source"""
    return [dict(r) for r in conn.execute(q)]


def summary(conn, source, symbol, start=None, end=None) -> dict:
    w, a = _where(source, symbol, start, end, "entry_time")
    rows = conn.execute(
        f"SELECT pnl_pts, profit, held_secs, date(entry_time) FROM trades WHERE {w} "
        "ORDER BY exit_time, id", a).fetchall()
    return stats_from_pnl([tuple(r) for r in rows])


def equity(conn, source, symbol, start=None, end=None) -> list[dict]:
    w, a = _where(source, symbol, start, end, "entry_time")
    out, eq = [], 0.0
    for r in conn.execute(
            f"SELECT exit_time, pnl_pts FROM trades WHERE {w} ORDER BY exit_time, id", a):
        eq += r["pnl_pts"]
        out.append(dict(exit_time=r["exit_time"], pnl_pts=r["pnl_pts"], equity=round(eq, 1)))
    return out


def daily(conn, source, symbol, start=None, end=None) -> list[dict]:
    w, a = _where(source, symbol, start, end, "entry_time")
    q = f"""SELECT date(entry_time) AS day, COUNT(*) AS trades,
                   ROUND(SUM(pnl_pts), 1) AS net_pts,
                   ROUND(100.0 * SUM(pnl_pts > 0) / COUNT(*), 1) AS win_rate
            FROM trades WHERE {w} GROUP BY day ORDER BY day"""
    return [dict(r, holiday=market_calendar.note(r["day"])) for r in conn.execute(q, a)]


def hourly(conn, source, symbol, start=None, end=None, skip_us_holidays: bool = False) -> list[dict]:
    """Results by hour of entry. skip_us_holidays leaves out days when the US
    market was closed or closed early, which are thin and unrepresentative."""
    w, a = _where(source, symbol, start, end, "entry_time")
    if skip_us_holidays:
        days = [r[0] for r in conn.execute(f"SELECT DISTINCT date(entry_time) FROM trades WHERE {w}", a)]
        drop = [d for d in days if any(x["kind"] in ("us_closed", "us_early") for x in market_calendar.info(d))]
        if drop:
            w += f" AND date(entry_time) NOT IN ({','.join('?' * len(drop))})"
            a = list(a) + drop
    q = f"""SELECT CAST(strftime('%H', entry_time) AS INTEGER) AS hour, COUNT(*) AS trades,
                   ROUND(SUM(pnl_pts), 1) AS net_pts,
                   ROUND(AVG(pnl_pts), 2) AS per_trade_pts,
                   ROUND(100.0 * SUM(pnl_pts > 0) / COUNT(*), 1) AS win_rate
            FROM trades WHERE {w} GROUP BY hour ORDER BY hour"""
    return [dict(r) for r in conn.execute(q, a)]


def decisions(conn, source, symbol, start=None, end=None) -> dict:
    w, a = _where(source, symbol, start, end, "time")
    by_reason = [dict(r) for r in conn.execute(
        f"SELECT reason, COUNT(*) AS signals FROM decisions WHERE {w} "
        "GROUP BY reason ORDER BY signals DESC", a)]
    by_hour = [dict(r) for r in conn.execute(
        f"""SELECT CAST(strftime('%H', time) AS INTEGER) AS hour,
                   SUM(taken = 1) AS taken, SUM(taken = 0) AS skipped
            FROM decisions WHERE {w} GROUP BY hour ORDER BY hour""", a)]
    marks = ",".join("?" * len(FAULT_REASONS))
    faults = [dict(r) for r in conn.execute(
        f"SELECT time, dir, reason, spread_pts, atr_pts, retcode FROM decisions "
        f"WHERE {w} AND reason IN ({marks}) ORDER BY time DESC LIMIT 200",
        a + list(FAULT_REASONS))]
    in_ses = sum(r["signals"] for r in by_reason if r["reason"] != "out_of_session")
    taken = sum(r["signals"] for r in by_reason if r["reason"] == "taken")
    outside = sum(r["signals"] for r in by_reason if r["reason"] == "out_of_session")
    return dict(signals_in_session=in_ses, taken=taken,
                taken_share=round(100.0 * taken / in_ses, 1) if in_ses else None,
                signals_outside_session=outside,
                by_reason=by_reason, by_hour=by_hour, faults=faults)


# Trades joined to the decision that opened them. The order id alone is not
# unique in tester data (ids restart on every run), so the day must match too.
_JOINED = """
    FROM trades t LEFT JOIN decisions d
      ON d.source = t.source AND d.symbol = t.symbol AND d.taken = 1
     AND d.order_id = t.position_id AND date(d.time) = date(t.entry_time)
"""
# How far an exit filled from its own price level, in points, positive = worse.
# The stop and target are placed relative to the REQUESTED entry price, but
# pnl_pts is measured from the FILL, so entry slippage has to be taken out or
# it would be counted again here as a stop or target miss.
_MISS = """CASE t.exit_kind WHEN 'sl' THEN -t.pnl_pts - d.sl_pts - COALESCE(d.slip_pts, 0)
                             WHEN 'tp' THEN d.tp_pts - t.pnl_pts - COALESCE(d.slip_pts, 0) END"""


def _where_t(source, symbol, start, end):
    w, a = _where(source, symbol, start, end, "t.entry_time")
    return w.replace("source = ?", "t.source = ?").replace("symbol = ?", "t.symbol = ?"), a


def execution(conn, source, symbol, start=None, end=None) -> dict:
    w, a = _where_t(source, symbol, start, end)
    head = conn.execute(
        f"""SELECT ROUND(AVG(d.slip_pts), 2) AS entry_slip_pts,
                   ROUND(AVG(CASE WHEN t.exit_kind = 'sl' THEN {_MISS} END), 2) AS stop_miss_pts,
                   ROUND(AVG(CASE WHEN t.exit_kind = 'tp' THEN {_MISS} END), 2) AS target_miss_pts,
                   COUNT(d.id) AS matched, COUNT(*) AS trades
            {_JOINED} WHERE {w}""", a).fetchone()
    by_exit = [dict(r) for r in conn.execute(
        f"""SELECT t.exit_kind, COUNT(*) AS trades, ROUND(AVG(t.pnl_pts), 1) AS average_pts,
                   MIN(t.pnl_pts) AS worst_pts, MAX(t.pnl_pts) AS best_pts
            FROM trades t WHERE {w} GROUP BY t.exit_kind ORDER BY trades DESC""", a)]
    spread_atr = [r[0] for r in conn.execute(
        f"SELECT d.spread_atr {_JOINED} WHERE {w} AND d.spread_atr IS NOT NULL", a)]
    worst = [dict(r) for r in conn.execute(
        f"""SELECT t.entry_time, t.dir, t.exit_kind, d.sl_pts, d.tp_pts, t.pnl_pts,
                   ROUND({_MISS}, 1) AS exit_miss_pts
            {_JOINED} WHERE {w} AND {_MISS} > 1 ORDER BY exit_miss_pts DESC LIMIT 10""", a)]
    return dict(**dict(head), by_exit=by_exit, spread_atr=spread_atr, largest_exit_misses=worst)


def uptime(conn, source, symbol, start=None, end=None, session_minutes: int = 240) -> dict:
    w, a = _where(source, symbol, start, end, "time")
    days = []
    for r in conn.execute(
            f"""SELECT date(time) AS day, COUNT(*) AS alive,
                       SUM(algo_on = 1 AND connected = 1) AS able
                FROM heartbeat WHERE {w} AND in_session = 1 GROUP BY day ORDER BY day""", a):
        days.append(dict(day=r["day"],
                         running_pct=round(min(100.0, 100.0 * r["alive"] / session_minutes), 1),
                         able_pct=round(min(100.0, 100.0 * r["able"] / session_minutes), 1)))
    n = len(days)
    return dict(has_heartbeat=n > 0, session_minutes=session_minutes,
                running_pct=round(sum(d["running_pct"] for d in days) / n, 1) if n else None,
                able_pct=round(sum(d["able_pct"] for d in days) / n, 1) if n else None,
                days=days)


def trades(conn, source, symbol, start=None, end=None, limit=500, offset=0) -> list[dict]:
    w, a = _where_t(source, symbol, start, end)
    q = f"""SELECT t.position_id, t.entry_time, t.exit_time, t.dir, t.entry_price, t.exit_price,
                   t.exit_kind, t.pnl_pts, t.profit, t.held_secs, t.lots,
                   d.slip_pts, d.spread_atr, d.sl_pts, d.tp_pts, d.atr_pts,
                   ROUND({_MISS}, 1) AS exit_miss_pts
            {_JOINED} WHERE {w} ORDER BY t.entry_time DESC, t.id DESC LIMIT ? OFFSET ?"""
    return [dict(r) for r in conn.execute(q, a + [limit, offset])]


def compare(conn, symbol, a: str = "live", b: str = "tester") -> dict:
    """Run a against run b (by default live against tester): overall, on the
    days both cover, and trade by trade. Keys say live/tester for run a/b."""
    live_days = [r[0] for r in conn.execute(
        "SELECT DISTINCT date(entry_time) FROM trades WHERE source=? AND symbol=?", (a, symbol))]
    out = dict(live=summary(conn, a, symbol), tester_all=summary(conn, b, symbol),
               tester_same_days=None, tester_last_day=None, matched=[], live_only=0, tester_only=0)
    last = conn.execute("SELECT date(MAX(entry_time)) FROM trades WHERE source=? AND symbol=?",
                        (b, symbol)).fetchone()[0]
    out["tester_last_day"] = last
    if not live_days or last is None:
        return out
    marks = ",".join("?" * len(live_days))
    rows = conn.execute(
        f"SELECT pnl_pts, profit, held_secs, date(entry_time) FROM trades "
        f"WHERE source=? AND symbol=? AND date(entry_time) IN ({marks}) "
        "ORDER BY exit_time, id", [b, symbol] + live_days).fetchall()
    if not rows:
        return out
    out["tester_same_days"] = stats_from_pnl([tuple(r) for r in rows])

    def keyed(source):
        q = (f"SELECT strftime('%Y-%m-%d %H:%M', entry_time) AS minute, dir, entry_price, "
             f"exit_kind, pnl_pts FROM trades WHERE source=? AND symbol=? "
             f"AND date(entry_time) IN ({marks})")
        return {(r["minute"], r["dir"]): dict(r)
                for r in conn.execute(q, [source, symbol] + live_days)}

    lv, ts_ = keyed(a), keyed(b)
    for k in sorted(lv.keys() & ts_.keys()):
        a_, b_ = lv[k], ts_[k]
        out["matched"].append(dict(
            minute=k[0], dir=k[1],
            entry_price_live=a_["entry_price"], entry_price_tester=b_["entry_price"],
            exit_kind_live=a_["exit_kind"], exit_kind_tester=b_["exit_kind"],
            pnl_pts_live=a_["pnl_pts"], pnl_pts_tester=b_["pnl_pts"]))
    out["live_only"] = len(lv.keys() - ts_.keys())
    out["tester_only"] = len(ts_.keys() - lv.keys())
    return out
