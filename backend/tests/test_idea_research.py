"""Agent B on research ideas, with the language model replaced by a stub."""
import json

from test_experiments import make_client  # noqa: F401  (fixture)
from test_research import stub

IDEA = dict(status="ok", name="late candles", long="hour >= 17 and body > 0", short=None, exit=None,
            assumptions=["'late' read as hour 17 or later; alternatives: hour 18 or later"], missing=[])


def _tested_idea(c, monkeypatch):
    stub(monkeypatch, [json.dumps(IDEA)])
    i = c.post("/ideas", json=dict(text="buy up candles late in the session")).json()
    c.post(f"/ideas/{i['id']}/confirm", json=dict())
    return i["id"]


def test_needs_a_confirmed_and_tested_idea(make_client, monkeypatch):
    with make_client(planted=True) as c:
        stub(monkeypatch, [json.dumps(IDEA)])
        i = c.post("/ideas", json=dict(text="buy up candles late in the session")).json()
        assert c.post(f"/ideas/{i['id']}/research").status_code == 409        # draft
        c.post(f"/ideas/{i['id']}/confirm", json=dict())
        r = c.post(f"/ideas/{i['id']}/research")
        assert r.status_code == 409 and "first" in r.json()["detail"]           # not tested yet
        assert c.post("/ideas/99/research").status_code == 404


def test_variants_are_checked_tested_and_never_see_the_holdout(make_client, monkeypatch):
    with make_client(planted=True) as c:
        iid = _tested_idea(c, monkeypatch)
        first = c.post(f"/ideas/{iid}/test").json()
        c.post(f"/experiments/{first['id']}/holdout")                           # whatever it says, it stays hidden
        reply = dict(proposals=[
            dict(name="hour 18 on", reading="'late' as hour 18 or later", long="hour >= 18 and body > 0"),
            dict(name="adds rsi", reading="momentum", long="hour >= 17 and body > 0 and rsi(14) > 50"),
            dict(name="adds shorts", reading="symmetry", long="hour >= 17 and body > 0",
                 short="hour >= 17 and body < 0"),
        ], note="")
        seen = stub(monkeypatch, [json.dumps(reply)])
        run = c.post(f"/ideas/{iid}/research").json()
        p = {x["name"]: x for x in run["proposals"]}
        assert p["hour 18 on"]["status"] == "tested" and p["hour 18 on"]["long"] == "hour >= 18 and body > 0"
        assert p["adds rsi"]["status"] == "skipped" and "rsi" in p["adds rsi"]["reason"]
        assert p["adds shorts"]["status"] == "skipped" and "short" in p["adds shorts"]["reason"]
        assert run["budget"] == dict(used=2, limit=6, left=4)

        x = c.get(f"/experiments/{p['hour 18 on']['experiment_id']}").json()
        assert (x["proposer"], x["kind"], x["idea_id"], x["idea_run_id"]) == ("agent_b", "signal", iid, run["id"])
        assert x["spec"]["exit"] == first["spec"]["exit"]

        prompt = seen[0][1]["content"]
        assert "holdout" not in prompt and "held" not in prompt                  # dev results only
        sent = json.loads(prompt)
        assert sent["series_the_idea_uses"] == ["body", "hour"]
        assert sent["translator_assumptions"] == IDEA["assumptions"]
        assert sent["already_tested_for_this_idea"][0]["by"] == "the person"

        # a repeat is skipped without spending budget
        stub(monkeypatch, [json.dumps(dict(proposals=[reply["proposals"][0]]))])
        again = c.post(f"/ideas/{iid}/research").json()
        assert again["proposals"][0]["status"] == "skipped" and again["budget"]["used"] == 2
        assert [r["id"] for r in c.get("/idea-runs", params=dict(idea_id=iid)).json()] == [again["id"], run["id"]]
        assert "idea 1" in c.get("/report").text


def test_budget_and_failures_are_recorded(make_client, monkeypatch):
    with make_client(planted=True) as c:
        iid = _tested_idea(c, monkeypatch)
        c.post(f"/ideas/{iid}/test")
        stub(monkeypatch, ["not json", "still not json"])
        r = c.post(f"/ideas/{iid}/research").json()
        assert r["status"] == "failed" and "could not be used" in r["error"]

        def p(h):
            return dict(name=f"from {h}", reading="later", long=f"hour >= {h} and body > 0")
        stub(monkeypatch, [json.dumps(dict(proposals=[p(15), p(16), p(18)])),
                           json.dumps(dict(proposals=[p(19), p(20), p(21)]))])
        c.post(f"/ideas/{iid}/research")
        r2 = c.post(f"/ideas/{iid}/research").json()
        assert r2["budget"]["left"] == 0 and len(r2["proposals"]) == 2          # 1 + 3 + 2 = 6
        assert c.post(f"/ideas/{iid}/research").status_code == 409
