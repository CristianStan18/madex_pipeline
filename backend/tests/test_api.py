"""Backend tests. Run from the backend folder:  python -m pytest -q

Each test builds a small log folder from scratch, so nothing here depends on
real trading data.
"""
import importlib

import pytest
from fastapi.testclient import TestClient

DEC_HEAD = ("time,dir,taken,reason,slope_atr,body_atr,atr_pts,spread_pts,spread_atr,"
            "bid,ask,req_price,fill_price,slip_pts,sl_pts,tp_pts,lots,retcode,order")
TRD_HEAD = ("position_id,dir,entry_time,entry_price,exit_time,exit_price,exit_kind,"
            "pnl_pts,profit,commission,swap,held_secs,lots")
HB_HEAD = "time,connected,algo_on,in_session,in_position,spread_pts"


def dec(t, d, taken, reason, order, sl=100.0, slip=0.0):
    return (f"{t},{d},{taken},{reason},0.3000,0.5000,100.0,20.0,0.1000,50000.0,50002.0,"
            f"50002.0,50002.0,{slip},{sl},{sl},0.10,{10009 if taken else 0},{order}")


def trd(pid, d, t_in, t_out, kind, pnl):
    return f"{pid},{d},{t_in},50002.0,{t_out},50012.0,{kind},{pnl},{pnl / 100:.2f},0.00,0.00,60,0.10"


@pytest.fixture
def client(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "US30_decisions.csv").write_text("\n".join([
        DEC_HEAD,
        dec("2026.11.16 15:10:00", 1, 1, "", 11, slip=2.0),
        dec("2026.11.16 15:11:00", 1, 0, "in_position", 0),
        dec("2026.11.16 15:20:00", -1, 1, "", 12),
        dec("2026.11.16 15:30:00", -1, 0, "trading_disabled", 0),
        dec("2026.11.16 20:00:00", 1, 0, "out_of_session", 0),
        dec("2026.11.17 15:10:00", 1, 1, "", 13),
    ]) + "\n")
    (logs / "US30_trades.csv").write_text("\n".join([
        TRD_HEAD,
        trd(11, 1, "2026.11.16 15:10:00", "2026.11.16 15:11:00", "tp", 100.0),
        trd(12, -1, "2026.11.16 15:20:00", "2026.11.16 15:21:00", "sl", -130.0),   # stop slipped 30
        trd(13, 1, "2026.11.17 15:10:00", "2026.11.17 15:11:00", "tp", 100.0),
    ]) + "\n")
    (logs / "US30_heartbeat.csv").write_text("\n".join(
        [HB_HEAD] + [f"2026.11.16 15:{m:02d}:00,1,{0 if m >= 30 else 1},1,0,20.0" for m in range(60)]) + "\n")
    # tester run covering 16 Nov only; ids restart at 2, as they do in the tester
    (logs / "tester_US30_trades.csv").write_text("\n".join([
        TRD_HEAD,
        trd(2, 1, "2026.11.16 15:10:03", "2026.11.16 15:11:00", "tp", 100.0),      # same minute as live
        trd(4, 1, "2026.11.16 16:00:00", "2026.11.16 16:01:00", "sl", -100.0),     # tester only
    ]) + "\n")
    (logs / "notes.csv").write_text("not,one,of,ours\n")

    monkeypatch.setenv("MADEX_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("MADEX_LOG_DIR", str(logs))
    monkeypatch.setenv("MADEX_INGEST_EVERY", "0")
    import madex_api.main as main
    importlib.reload(main)
    with TestClient(main.app) as c:
        c.logs = logs
        yield c


def test_summary_and_filters(client):
    s = client.get("/summary").json()
    assert (s["trades"], s["days"], s["net_pts"], s["win_rate"]) == (3, 2, 70.0, 66.7)
    assert s["profit_factor"] == round(200 / 130, 2)
    assert s["max_drawdown_pts"] == 130.0
    one = client.get("/summary", params=dict(start="2026-11-17", end="2026-11-17")).json()
    assert (one["trades"], one["net_pts"]) == (1, 100.0)
    assert client.get("/summary", params=dict(symbol="NOPE")).json()["trades"] == 0
    assert client.get("/summary", params=dict(start="17/11/2026")).status_code == 422


def test_ingest_is_idempotent_and_picks_up_new_rows(client):
    assert client.post("/ingest").json() == []                     # nothing changed
    with open(client.logs / "US30_trades.csv", "a") as fh:
        fh.write(trd(14, 1, "2026.11.17 16:00:00", "2026.11.17 16:01:00", "tp", 50.0) + "\n")
        fh.write("15,1,2026.11.17 16:05:00,500")                   # half-written line
    rep = client.post("/ingest").json()
    assert len(rep) == 1 and rep[0]["rows_added"] == 1 and rep[0]["rows_bad"] == 1
    assert client.get("/summary").json()["trades"] == 4
    assert client.get("/health").json()["trades"] == 6             # 4 live + 2 tester


def test_decisions(client):
    d = client.get("/decisions").json()
    assert (d["signals_in_session"], d["taken"], d["signals_outside_session"]) == (5, 3, 1)
    assert d["taken_share"] == 60.0
    assert [f["reason"] for f in d["faults"]] == ["trading_disabled"]


def test_execution_joins_trades_to_decisions(client):
    e = client.get("/execution").json()
    assert (e["trades"], e["matched"]) == (3, 3)
    assert e["stop_miss_pts"] == 30.0          # stop at 100, filled at 130
    # trade 11 slipped 2 on entry yet still made the full 100, so its target
    # filled 2 better than its level; trade 13 filled exactly: average -1
    assert e["target_miss_pts"] == -1.0
    assert e["entry_slip_pts"] == round(2.0 / 3, 2)
    assert e["largest_exit_misses"][0]["exit_miss_pts"] == 30.0


def test_uptime(client):
    u = client.get("/uptime", params=dict(session_minutes=240)).json()
    assert u["has_heartbeat"] and u["days"][0]["running_pct"] == 25.0   # 60 of 240 minutes
    assert u["days"][0]["able_pct"] == 12.5                             # algo on for 30 of them
    assert client.get("/uptime", params=dict(source="tester")).json()["has_heartbeat"] is False


def test_compare_matches_by_minute_and_direction(client):
    c = client.get("/compare").json()
    assert c["tester_same_days"]["trades"] == 2
    assert [m["minute"] for m in c["matched"]] == ["2026-11-16 15:10"]
    assert (c["live_only"], c["tester_only"]) == (2, 1)


def test_sources_and_series(client):
    src = {(s["source"], s["symbol"]): s for s in client.get("/sources").json()}
    assert src[("live", "US30")]["first_day"] == "2026-11-16"
    assert src[("live", "US30")]["last_day"] == "2026-11-17"
    eq = client.get("/equity").json()
    assert [p["equity"] for p in eq] == [100.0, -30.0, 70.0]
    assert [d["net_pts"] for d in client.get("/daily").json()] == [-30.0, 100.0]
    assert len(client.get("/trades", params=dict(limit=2)).json()) == 2


def test_exit_miss_excludes_entry_slippage(tmp_path, monkeypatch):
    """A buy that slipped 9 points on entry and was stopped exactly at its level
    must show 0 stop miss, not 9."""
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "US30_decisions.csv").write_text(DEC_HEAD + "\n" + dec("2026.11.19 15:06:00", 1, 1, "", 21,
                                                                   sl=158.2, slip=9.0) + "\n")
    (logs / "US30_trades.csv").write_text(TRD_HEAD + "\n" + trd(21, 1, "2026.11.19 15:06:00",
                                                                "2026.11.19 15:11:19", "sl", -167.2) + "\n")
    monkeypatch.setenv("MADEX_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("MADEX_LOG_DIR", str(logs))
    monkeypatch.setenv("MADEX_INGEST_EVERY", "0")
    import madex_api.main as main
    importlib.reload(main)
    with TestClient(main.app) as c:
        e = c.get("/execution").json()
        assert e["entry_slip_pts"] == 9.0 and e["stop_miss_pts"] == 0.0


def test_markdown_report(client):
    md = client.get("/report").text
    for heading in ("# MADEX report: US30, live run", "## Summary", "## By day", "## Decisions",
                    "## Execution", "## Uptime", "## Live against Strategy Tester", "## Trades"):
        assert heading in md, heading
    assert "| Net | +70 pts |" in md and "Algo trading off" in md
    assert "| 2026-11-16 | 2 | -30 | 50.0 |" in md
    one = client.get("/report", params=dict(start="2026-11-17", end="2026-11-17")).text
    assert "| Trades | 1 |" in one
    t = client.get("/report", params=dict(source="tester")).text
    assert "Strategy Tester run" in t and "## Live against" not in t


def test_two_decisions_in_one_second_are_both_kept(tmp_path, monkeypatch):
    """An EA restarted inside a minute can log a skipped and a taken decision
    with the same second and direction; neither may be dropped, and the trade
    still joins to the taken one."""
    import sqlite3
    from madex_api import db
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "US30_decisions.csv").write_text(
        DEC_HEAD + "\n" + dec("2026.11.25 15:00:00", 1, 0, "trading_disabled", 0) + "\n"
        + dec("2026.11.25 15:00:00", 1, 1, "", 41) + "\n")
    (logs / "US30_trades.csv").write_text(
        TRD_HEAD + "\n" + trd(41, 1, "2026.11.25 15:00:00", "2026.11.25 15:00:28", "sl", -221.0) + "\n")
    # a database from before the fix, with the old (time, dir) rule and the row already lost
    dbp = tmp_path / "old.db"
    old = db.SCHEMA.replace("    retcode     INTEGER, order_id INTEGER\n);",
                            "    retcode     INTEGER, order_id INTEGER,\n    UNIQUE (source, symbol, time, dir)\n);")
    old = old.split("-- A row is a duplicate only")[0] + "CREATE TABLE IF NOT EXISTS trades" + \
        old.split("CREATE TABLE IF NOT EXISTS trades", 1)[1]
    c = sqlite3.connect(dbp)
    c.executescript(old)
    c.execute("INSERT INTO decisions (source, symbol, time, dir, taken, reason) "
              "VALUES ('live','US30','2026-11-25 15:00:00',1,0,'trading_disabled')")
    c.execute("INSERT INTO ingest_state (path, size, mtime, rows_read, rows_added, rows_bad, ingested_at) "
              "VALUES (?, 1, 1, 1, 1, 0, 'x')", (str(logs / "US30_decisions.csv"),))
    c.commit()
    c.close()
    monkeypatch.setenv("MADEX_DB", str(dbp))
    monkeypatch.setenv("MADEX_LOG_DIR", str(logs))
    monkeypatch.setenv("MADEX_INGEST_EVERY", "0")
    from fastapi.testclient import TestClient
    from madex_api.main import app
    with TestClient(app) as cl:
        cl.post("/ingest")
        d = cl.get("/decisions").json()
        assert d["signals_in_session"] == 2 and d["taken"] == 1
        assert {r["reason"]: r["signals"] for r in d["by_reason"]} == {"taken": 1, "trading_disabled": 1}
        cl.post("/ingest", params=dict(force=True))                     # re-reading adds nothing
        assert cl.get("/decisions").json()["signals_in_session"] == 2
        ex = cl.get("/execution").json()
        assert ex["matched"] == 1 and ex["trades"] == 1
