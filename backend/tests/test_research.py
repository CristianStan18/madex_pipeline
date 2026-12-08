"""Agent B tests, with the language model replaced by a stub."""
import json

import pytest

from test_experiments import make_client  # noqa: F401  (fixture)


def _approved_hypothesis(c, status="approved"):
    from madex_api import config, db
    conn = db.connect(config.db_path())
    conn.execute("INSERT INTO reviews (symbol, day, created_at, status, facts_json, flags_json) "
                 "VALUES ('US30','2026-11-16','now','ok','{}','[]')")
    spec = dict(conditions=[dict(field="hour", low=17, high=18)], expected="better")
    conn.execute("INSERT INTO hypotheses (review_id, symbol, day, title, statement, spec_json, status) "
                 "VALUES (1,'US30','2026-11-16','late session','late trades do better',?,?)",
                 (json.dumps(spec), status))
    conn.commit(); conn.close()
    return 1


def stub(monkeypatch, replies):
    from madex_api import llm
    seen = []
    def chat(messages, **kw):
        seen.append(messages)
        text = replies.pop(0) if replies else '{"proposals": []}'
        return llm.Reply(text=text, model="stub", prompt_tokens=10, completion_tokens=5, duration_ms=1)
    monkeypatch.setattr(llm, "chat", chat)
    return seen


P17 = dict(name="hour 17 only", rationale="the planted run", filters=[dict(feature="hour", low=17, high=17)])
P18 = dict(name="hour 18 only", rationale="the other late hour", filters=[dict(feature="hour", low=18, high=18)])
PLONG = dict(name="late longs", rationale="direction", direction="long",
             filters=[dict(feature="hour", low=17, high=18)])


def test_agent_b_proposals_are_tested_and_recorded(make_client, monkeypatch):
    with make_client(planted=True) as c:
        hid = _approved_hypothesis(c)
        seen = stub(monkeypatch, [json.dumps(dict(proposals=[P17, P18], note="two hours"))])
        r = c.post(f"/hypotheses/{hid}/research").json()
        assert r["status"] == "ok" and r["note"] == "two hours"
        by = {p["name"]: p for p in r["proposals"]}
        assert by["hour 17 only"]["verdict"] == "profitable_dev"       # finds the planted edge
        assert by["hour 18 only"]["verdict"] != "profitable_dev"
        assert r["budget"] == dict(used=2, limit=6, left=4)
        x = c.get(f"/experiments/{by['hour 17 only']['experiment_id']}").json()
        assert x["proposer"] == "agent_b" and x["rationale"] == "the planted run" and x["hypothesis_id"] == hid
        assert x["spec"]["exit"] == dict(tp_atr=1.0, sl_atr=1.0, max_bars=30)  # exits stay the EA's

        prompt = json.loads(seen[0][1]["content"])
        assert prompt["you_may_propose"] == 3 and prompt["already_tested_for_this_hypothesis"] == []
        assert "hour" in prompt["feature_distributions_over_baseline_signals"]


def test_holdout_results_never_reach_the_model(make_client, monkeypatch):
    with make_client(planted=True) as c:
        hid = _approved_hypothesis(c)
        stub(monkeypatch, [json.dumps(dict(proposals=[P17]))])
        first = c.post(f"/hypotheses/{hid}/research").json()
        eid = first["proposals"][0]["experiment_id"]
        assert c.post(f"/experiments/{eid}/holdout").json()["holdout"]["held"] is True
        seen = stub(monkeypatch, [json.dumps(dict(proposals=[P17, PLONG]))])
        second = c.post(f"/hypotheses/{hid}/research").json()
        text = seen[0][1]["content"]
        assert "holdout" not in text.lower() and "held" not in json.loads(text)["already_tested_for_this_hypothesis"][0]
        assert json.loads(text)["already_tested_for_this_hypothesis"][0]["verdict"] == "profitable_dev"
        # the repeated rule is skipped, not re-run
        assert [p["status"] for p in second["proposals"]] == ["skipped", "tested"]


def test_budget_approval_and_bad_replies(make_client, monkeypatch):
    with make_client(planted=False) as c:
        hid = _approved_hypothesis(c, status="proposed")
        assert c.post(f"/hypotheses/{hid}/research").status_code == 409
        c.post(f"/hypotheses/{hid}/decision", json=dict(decision="approved"))

        bad = dict(name="bad", filters=[dict(feature="moon_phase", low=1)])
        seen = stub(monkeypatch, [json.dumps(dict(proposals=[bad])), json.dumps(dict(proposals=[P17]))])
        r = c.post(f"/hypotheses/{hid}/research").json()
        assert r["status"] == "ok" and len(seen) == 2                 # one corrective retry
        assert r["proposals"][0]["status"] == "tested"

        def gen(i):
            return dict(name=f"h{i}", filters=[dict(feature="minute", low=i, high=i + 20)])
        stub(monkeypatch, [json.dumps(dict(proposals=[gen(1), gen(2), gen(3)])),
                           json.dumps(dict(proposals=[gen(4), gen(5), gen(6)]))])
        assert len(c.post(f"/hypotheses/{hid}/research").json()["proposals"]) == 3
        r = c.post(f"/hypotheses/{hid}/research").json()
        assert len(r["proposals"]) == 2 and r["budget"]["left"] == 0  # capped at the budget
        assert c.post(f"/hypotheses/{hid}/research").status_code == 409

        stub(monkeypatch, ["not json", "still not json"])
        from madex_api import config, db
        conn = db.connect(config.db_path()); conn.execute("DELETE FROM experiments"); conn.commit(); conn.close()
        f = c.post(f"/hypotheses/{hid}/research").json()
        assert f["status"] == "failed" and "could not be used" in f["error"]
        assert [x["id"] for x in c.get("/research").json()][0] == f["id"]


def test_report_includes_experiments_and_agent_b(make_client, monkeypatch):
    with make_client(planted=True) as c:
        hid = _approved_hypothesis(c)
        stub(monkeypatch, [json.dumps(dict(proposals=[P17], note="one rule"))])
        c.post(f"/hypotheses/{hid}/research")
        md = c.get("/report").text
        assert "## Experiments" in md and "### Agent B" in md
        assert "| agent B, optimisation | keep hour = 17 | profitable on development data |" in md
        assert "hour 17 only: profitable on development data (experiment 1). the planted run" in md



def test_keep_and_exclude_of_the_same_filter_count_once(make_client, monkeypatch):
    with make_client(planted=False) as c:
        hid = _approved_hypothesis(c)
        keep = dict(name="keep h15", filters=[dict(feature="hour", low=15, high=15)])
        excl = dict(keep, name="exclude h15", mode="exclude")
        seen = stub(monkeypatch, [json.dumps(dict(proposals=[keep, excl]))])
        r = c.post(f"/hypotheses/{hid}/research").json()
        assert [p["status"] for p in r["proposals"]] == ["tested", "skipped"]
        assert "other side" in r["proposals"][1]["reason"] and r["budget"]["used"] == 1
        assert 'means the rule drops the matching signals' in seen[0][0]["content"]
