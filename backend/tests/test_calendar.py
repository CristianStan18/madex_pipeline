"""Market and bank holiday labels."""
from datetime import date

from test_api import DEC_HEAD, TRD_HEAD, dec, trd

from madex_api import market_calendar as mc


def kinds(y, kind):
    return sorted(d.isoformat() for d, k, _ in mc.us_market(y) + mc.us_bank(y) + mc.uk_bank(y) if k == kind)


def test_2026_matches_the_official_calendars():
    # NYSE, as published for 2026
    assert kinds(2026, "us_closed") == ["2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
                                        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25"]
    assert kinds(2026, "us_early") == ["2026-11-27", "2026-12-24"]
    assert kinds(2026, "us_bank") == ["2026-10-12", "2026-11-11"]
    # England and Wales; Boxing Day falls on a Saturday and moves to Monday 28th
    assert kinds(2026, "uk_bank") == ["2026-01-01", "2026-04-03", "2026-04-06", "2026-05-04", "2026-05-25",
                                      "2026-08-31", "2026-12-25", "2026-12-28"]


def test_rules_in_awkward_years():
    assert "2021-12-31" not in kinds(2021, "us_closed")      # New Year 2022 on a Saturday: NYSE stays open
    assert "2021-12-24" in kinds(2021, "us_closed")          # Christmas on a Saturday: closed Friday
    assert "2022-06-20" in kinds(2022, "us_closed")          # Juneteenth on a Sunday: Monday
    assert "2021-06-18" not in kinds(2021, "us_closed")      # no Juneteenth closure before 2022
    assert "2023-07-03" in kinds(2023, "us_early")           # 4 July on a Tuesday
    assert kinds(2023, "us_early") == ["2023-07-03", "2023-11-24"]   # Christmas Eve 2023 was a Sunday
    assert mc.easter(2024) == date(2024, 3, 31) and mc.easter(2026) == date(2026, 4, 5)
    assert mc.info("2025-01-09")[0]["kind"] == "us_closed"   # one-off closure
    assert "2022-06-02" in kinds(2022, "uk_bank") and "2022-05-30" not in kinds(2022, "uk_bank")
    assert mc.note("2026-11-26") == "US market closed: Thanksgiving Day"
    assert mc.note("2026-04-03") == "US market closed: Good Friday; UK bank holiday: Good Friday"
    assert mc.note("2026-11-24") is None


def test_overrides_file(tmp_path, monkeypatch):
    f = tmp_path / "h.csv"
    f.write_text("date,kind,name\n2026-03-10,us_closed,Test closure\nbad,us_closed,x\n")
    monkeypatch.setenv("MADEX_HOLIDAYS", str(f))
    assert mc.note("2026-03-10") == "US market closed: Test closure"


def test_holidays_reach_daily_hourly_review_and_report(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    rows_d, rows_t, pid = [], [], 1
    for day, pnl in (("2026.11.25", 100.0), ("2026.11.26", -400.0)):         # an ordinary day, Thanksgiving
        for k in range(3):
            t_in, t_out = f"{day} 16:{10 + k * 5}:00", f"{day} 16:{12 + k * 5}:00"
            rows_d.append(dec(t_in, 1, 1, "", pid))
            rows_t.append(trd(pid, 1, t_in, t_out, "tp" if pnl > 0 else "sl", pnl))
            pid += 1
    (logs / "US30_decisions.csv").write_text(DEC_HEAD + "\n" + "\n".join(rows_d) + "\n")
    (logs / "US30_trades.csv").write_text(TRD_HEAD + "\n" + "\n".join(rows_t) + "\n")
    monkeypatch.setenv("MADEX_DB", str(tmp_path / "x.db"))
    monkeypatch.setenv("MADEX_LOG_DIR", str(logs))
    monkeypatch.setenv("MADEX_INGEST_EVERY", "0")
    monkeypatch.delenv("MADEX_HOLIDAYS", raising=False)
    from fastapi.testclient import TestClient
    from madex_api.main import app
    with TestClient(app) as c:
        c.post("/ingest")
        days = {d["day"]: d["holiday"] for d in c.get("/daily").json()}
        assert days == {"2026-11-25": None, "2026-11-26": "US market closed: Thanksgiving Day"}
        all_h = c.get("/hourly").json()[0]
        ok_h = c.get("/hourly", params=dict(skip_us_holidays=True)).json()[0]
        assert (all_h["trades"], ok_h["trades"]) == (6, 3) and ok_h["per_trade_pts"] == 100.0
        cal = c.get("/calendar", params=dict(start="2026-11-20", end="2026-11-30")).json()
        assert [(x["day"], x["kind"]) for x in cal] == [("2026-11-26", "us_closed"), ("2026-11-27", "us_early")]
        f = c.get("/facts", params=dict(day="2026-11-26")).json()
        assert f["facts"]["day.us_market"] == "closed"
        assert "us_market_closed" in [x["code"] for x in f["flags"]]
        assert "| 2026-11-26 | 3 | -1,200 | 0.0 | US market closed: Thanksgiving Day |" in c.get("/report").text
