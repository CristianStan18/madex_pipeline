"""Copy the EA's CSV logs into SQLite.

Idempotent: every table has a uniqueness key and rows are added with
INSERT OR IGNORE, so a file can be ingested any number of times. A file is
skipped when its size and modification time are unchanged since last time.

File names, as written by MADEX_BaselineEA:
    <symbol>_decisions.csv   <symbol>_trades.csv   <symbol>_heartbeat.csv
    tester_<symbol>_*.csv    (Strategy Tester runs)
and by MADEX_RuleEA, one run per rule file tag:
    fwd-<tag>_<symbol>_*.csv          -> source 'fwd-<tag>'
    tester_fwd-<tag>_<symbol>_*.csv   -> source 'tester-fwd-<tag>'

The EA may be writing while we read, so a last line that is incomplete or
does not parse is counted as bad and picked up on the next pass.

Run by hand:  python -m madex_api.ingest
"""
from __future__ import annotations

import csv
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from . import config, db

KINDS = ("decisions", "trades", "heartbeat")


def parse_name(path: Path):
    """'tester_US30_trades.csv' -> ('tester', 'US30', 'trades');
    'fwd-E5_US30_trades.csv' -> ('fwd-E5', 'US30', 'trades'); None if not ours."""
    stem = path.stem
    for kind in KINDS:
        if stem.endswith("_" + kind):
            rest = stem[: -len(kind) - 1]
            tester = rest.startswith("tester_")
            if tester:
                rest = rest[len("tester_"):]
            run = None
            m = re.fullmatch(r"(fwd-[A-Za-z0-9-]+)_(.+)", rest)
            if m:
                run, rest = m.group(1), m.group(2)
            if run:
                source = ("tester-" + run) if tester else run
            else:
                source = "tester" if tester else "live"
            return (source, rest, kind) if rest else None
    return None


def tester_of(source: str) -> str:
    """The Strategy Tester counterpart of a run: live -> tester, fwd-E5 -> tester-fwd-E5."""
    return "tester" if source == "live" else ("tester-" + source if source.startswith("fwd-") else source)


def ts(s: str) -> str:
    """'2026.11.16 15:11:00' -> '2026-11-16 15:11:00'. Raises on bad input."""
    return datetime.strptime(s.strip(), "%Y.%m.%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")


def _f(v):
    return float(v) if v not in (None, "") else None


def _i(v):
    return int(float(v)) if v not in (None, "") else None


def row_decision(src, sym, r):
    taken = _i(r["taken"])
    reason = (r.get("reason") or "").strip() or ("taken" if taken == 1 else "unknown")
    return (src, sym, ts(r["time"]), _i(r["dir"]), taken, reason,
            _f(r["slope_atr"]), _f(r["body_atr"]), _f(r["atr_pts"]),
            _f(r["spread_pts"]), _f(r["spread_atr"]), _f(r["bid"]), _f(r["ask"]),
            _f(r["req_price"]), _f(r["fill_price"]), _f(r["slip_pts"]),
            _f(r["sl_pts"]), _f(r["tp_pts"]), _f(r["lots"]),
            _i(r["retcode"]), _i(r["order"]))


def row_trade(src, sym, r):
    return (src, sym, _i(r["position_id"]), _i(r["dir"]), ts(r["entry_time"]),
            _f(r["entry_price"]), ts(r["exit_time"]), _f(r["exit_price"]),
            (r.get("exit_kind") or "other").strip(), float(r["pnl_pts"]),
            _f(r["profit"]), _f(r["commission"]), _f(r["swap"]),
            _i(r["held_secs"]), _f(r["lots"]))


def row_heartbeat(src, sym, r):
    return (src, sym, ts(r["time"]), _i(r["connected"]), _i(r["algo_on"]),
            _i(r["in_session"]), _i(r["in_position"]), _f(r["spread_pts"]))


SQL = {
    "decisions": (row_decision,
        "INSERT OR IGNORE INTO decisions (source, symbol, time, dir, taken, reason, "
        "slope_atr, body_atr, atr_pts, spread_pts, spread_atr, bid, ask, req_price, "
        "fill_price, slip_pts, sl_pts, tp_pts, lots, retcode, order_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"),
    "trades": (row_trade,
        "INSERT OR IGNORE INTO trades (source, symbol, position_id, dir, entry_time, "
        "entry_price, exit_time, exit_price, exit_kind, pnl_pts, profit, commission, "
        "swap, held_secs, lots) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"),
    "heartbeat": (row_heartbeat,
        "INSERT OR IGNORE INTO heartbeat (source, symbol, time, connected, algo_on, "
        "in_session, in_position, spread_pts) VALUES (?,?,?,?,?,?,?,?)"),
}


def ingest_file(conn: sqlite3.Connection, path: Path, force: bool = False) -> dict | None:
    """Ingest one file. Returns a small report, or None if skipped."""
    parsed = parse_name(path)
    if parsed is None:
        return None
    source, symbol, kind = parsed
    stat = path.stat()
    if stat.st_size == 0:
        return None
    prev = conn.execute("SELECT size, mtime FROM ingest_state WHERE path = ?",
                        (str(path),)).fetchone()
    if prev and not force and prev["size"] == stat.st_size and prev["mtime"] == stat.st_mtime:
        return None

    make, sql = SQL[kind]
    rows, bad, read = [], 0, 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    lines = text.splitlines()
    if lines and not text.endswith("\n"):
        # The EA is in the middle of writing the last row. Leave it for the
        # next pass: a truncated number could otherwise be stored as if real.
        lines = lines[:-1]
        bad += 1
    for r in csv.DictReader(lines):
        read += 1
        try:
            rows.append(make(source, symbol, r))
        except (KeyError, ValueError, TypeError, AttributeError):
            bad += 1                          # a repeated header or a damaged row

    before = conn.total_changes
    conn.executemany(sql, rows)
    added = conn.total_changes - before
    conn.execute(
        "INSERT INTO ingest_state (path, size, mtime, rows_read, rows_added, rows_bad, ingested_at) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET size=excluded.size, "
        "mtime=excluded.mtime, rows_read=excluded.rows_read, rows_added=excluded.rows_added, "
        "rows_bad=excluded.rows_bad, ingested_at=excluded.ingested_at",
        (str(path), stat.st_size, stat.st_mtime, read, added, bad,
         datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    return dict(file=path.name, source=source, symbol=symbol, kind=kind,
                rows_read=read, rows_added=added, rows_bad=bad)


def ingest_dir(conn: sqlite3.Connection, folder: Path, force: bool = False) -> list[dict]:
    if not folder.exists():
        return []
    out = []
    for path in sorted(folder.glob("*.csv")):
        try:
            rep = ingest_file(conn, path, force)
        except OSError:
            continue                          # locked or vanished: try next pass
        if rep:
            out.append(rep)
    return out


def main() -> None:
    db.init(config.db_path())
    conn = db.connect(config.db_path())
    try:
        reports = ingest_dir(conn, config.log_dir(), force=True)
    finally:
        conn.close()
    print(f"log folder: {config.log_dir()}")
    print(f"database  : {config.db_path()}")
    if not reports:
        print("no log files found")
    for r in reports:
        print(f"  {r['file']:<34} read {r['rows_read']:>7}  added {r['rows_added']:>7}  bad {r['rows_bad']}")


if __name__ == "__main__":
    main()
