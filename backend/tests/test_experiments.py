"""Experiment runner tests on synthetic feature exports.

One export has no edge at all; another has a planted one (signals entered
in hour 17 always reach their target). The runner must find the planted
edge, reject the null one, and enforce the holdout and approval rules.
"""
import importlib
import json

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from test_api import DEC_HEAD, TRD_HEAD, dec, trd

COLS = ["time", "open", "high", "low", "close", "ticks", "spread_avg", "spread_min", "spread_max",
        "atr_pts", "rvol_pts", "path_pts", "range_pts", "net_pts", "efficiency", "hour", "dow",
        "armed_high", "armed_low", "dist_high_pts", "dist_low_pts", "alive_high", "alive_low",
        "break_up", "break_dn", "struct_trend", "struct_event", "bars_since_event"]


def make_export(path, planted: bool, days: int = 150, seed: int = 1):
    """Synthetic US30-like bars, 15:00-19:00 each weekday, point = 0.1.

    Every 4th bar is a strong move that triggers the baseline signal, in a
    random direction. With planted=True, a signal entered in hour 17 is
    followed by a run in its direction, so its target is always hit first.
    """
    rng = np.random.default_rng(seed)
    rows, price, t = [], 40000.0, pd.Timestamp("2026-01-05 13:00")
    d = 0
    while d < days:
        if t.dayofweek >= 5:
            t += pd.Timedelta(days=1); continue
        day_bars = pd.date_range(t, periods=360, freq="min")      # 13:00-18:59
        push = 0
        for k, ts in enumerate(day_bars):
            o = price
            if push:
                step = push * 6.0; push_left -= 1
                if push_left == 0:
                    push = 0
            elif k % 4 == 3:
                step = rng.choice([-1, 1]) * 8.0                 # a signal bar
                if planted and (ts + pd.Timedelta(minutes=1)).hour == 17:
                    push, push_left = int(np.sign(step)), 6
            else:
                step = rng.normal(0, 1.5)
            c = o + step
            h, l = max(o, c) + 0.5, min(o, c) - 0.5
            rows.append([ts.strftime("%Y.%m.%d %H:%M:%S"), round(o, 1), round(h, 1), round(l, 1), round(c, 1),
                         100, 2.0, 2.0, 2.0, 100.0, 30.0, abs(step) * 10, (h - l) * 10, step * 10, 0.5,
                         ts.hour, ts.dayofweek + 1, 0, 0, 500.0, 500.0, 3, 3, 0, 0, 0, 0, 50])
            price = c
        t = t.normalize() + pd.Timedelta(days=1, hours=13)
        d += 1
    pd.DataFrame(rows, columns=COLS).to_csv(path, index=False)


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    def _make(planted):
        f = tmp_path / ("planted.csv" if planted else "null.csv")
        if not f.exists():
            make_export(f, planted)
        logs = tmp_path / "logs"
        logs.mkdir(exist_ok=True)
        (logs / "US30_decisions.csv").write_text(DEC_HEAD + "\n" + dec("2026.11.16 15:10:00", 1, 1, "", 11) + "\n")
        (logs / "US30_trades.csv").write_text(TRD_HEAD + "\n" + trd(11, 1, "2026.11.16 15:10:00",
                                                                    "2026.11.16 15:11:00", "tp", 100.0) + "\n")
        monkeypatch.setenv("MADEX_DB", str(tmp_path / ("p.db" if planted else "n.db")))
        monkeypatch.setenv("MADEX_LOG_DIR", str(logs))
        monkeypatch.setenv("MADEX_INGEST_EVERY", "0")
        monkeypatch.setenv("MADEX_FEATURES", str(f))
        import madex_api.main as main
        importlib.reload(main)
        return TestClient(main.app)
    return _make


SPEC17 = dict(name="hour 17", filters=[dict(feature="hour", low=17, high=17)],
              session_start=15, session_end=19, max_spread_atr=1.0)


def test_planted_edge_is_found_and_holdout_runs_once(make_client):
    with make_client(planted=True) as c:
        info = c.get("/experiments/dataset").json()
        assert info["available"] and info["info"]["point"] == 0.1
        x = c.post("/experiments", json=SPEC17).json()
        assert x["verdict"] == "profitable_dev", x["dev"]["reason"]
        sp, al = x["dev"]["split"], x["dev"]["standalone"]
        assert sp["kept"]["per_trade_pts"] > sp["other"]["per_trade_pts"] + 30
        assert sp["folds_better"] == 4 and al["folds_positive"] == 4
        assert x["n_on_dataset"] == 1

        h = c.post(f"/experiments/{x['id']}/holdout").json()
        assert h["holdout"]["held"] is True and h["holdout_at"]
        again = c.post(f"/experiments/{x['id']}/holdout")
        assert again.status_code == 409 and "already used" in again.json()["detail"]
        # rerunning the same rule gives a new experiment, but the holdout stays spent
        y = c.post("/experiments", json=dict(SPEC17, name="same rule, new name")).json()
        assert y["n_on_dataset"] == 2 and y["spec_hash"] == x["spec_hash"]
        assert c.post(f"/experiments/{y['id']}/holdout").status_code == 409


def test_no_edge_is_rejected_and_cannot_use_the_holdout(make_client):
    with make_client(planted=False) as c:
        x = c.post("/experiments", json=SPEC17).json()
        assert x["verdict"] == "rejected"
        assert c.post(f"/experiments/{x['id']}/holdout").status_code == 409
        base = c.post("/experiments", json=dict(SPEC17, name="baseline", filters=[])).json()
        assert base["verdict"] == "rejected" and base["dev"]["split"]["applicable"] is False
        assert [e["id"] for e in c.get("/experiments").json()] == [base["id"], x["id"]]


def test_spec_validation(make_client):
    with make_client(planted=False) as c:
        bad = c.post("/experiments", json=dict(SPEC17, filters=[dict(feature="moon_phase", low=1)]))
        assert bad.status_code == 422 and "unknown feature" in bad.text
        assert c.post("/experiments", json=dict(SPEC17, exit=dict(tp_atr=0))).status_code == 422


def test_only_approved_hypotheses_are_tested(make_client):
    with make_client(planted=True) as c:
        from madex_api import config, db
        conn = db.connect(config.db_path())
        conn.execute("INSERT INTO reviews (symbol, day, created_at, status, facts_json, flags_json) "
                     "VALUES ('US30','2026-11-16','now','ok','{}','[]')")
        spec = dict(conditions=[dict(field="hour", low=17, high=17)], expected="better")
        conn.execute("INSERT INTO hypotheses (review_id, symbol, day, title, statement, spec_json) "
                     "VALUES (1,'US30','2026-11-16','hour 17','h17 better',?)", (json.dumps(spec),))
        conn.commit(); conn.close()
        assert c.post("/hypotheses/1/experiment").status_code == 409
        c.post("/hypotheses/1/decision", json=dict(decision="approved"))
        x = c.post("/hypotheses/1/experiment").json()
        assert x["hypothesis_id"] == 1 and x["spec"]["mode"] == "keep"
        assert x["spec"]["filters"] == [dict(feature="hour", low=17.0, high=17.0)]
        assert x["spec"]["max_spread_atr"] == 0.15                    # the live EA's gate, by default
        assert c.post("/hypotheses/99/experiment").status_code == 404
