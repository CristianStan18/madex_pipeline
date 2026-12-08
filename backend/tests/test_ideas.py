"""Research ideas: translation, confirmation, testing, and the shared registry."""
import json

from test_experiments import make_client  # noqa: F401  (fixture)
from test_research import stub

GOOD = dict(status="ok", name="late momentum", long="close - close[15] > 2 * atr and hour >= 17", short=None,
            exit=None, assumptions=["momentum read as a 15-bar move above 2 ATR"], missing=[])


def test_translate_confirm_test(make_client, monkeypatch):
    with make_client(planted=True) as c:
        seen = stub(monkeypatch, [json.dumps(GOOD)])
        i = c.post("/ideas", json=dict(text="buy strong momentum late in the session")).json()
        assert i["status"] == "draft" and i["long_rule"] == GOOD["long"]
        assert i["long_words"] == "close − close 15 bars ago is above 2 × ATR and hour is at or above 17"
        assert i["assumptions"] == GOOD["assumptions"]
        assert "cross_above" in seen[0][0]["content"] and "rsi" in seen[0][0]["content"]  # grammar + vocabulary sent
        assert c.post(f"/ideas/{i['id']}/test").status_code == 409          # not confirmed yet

        assert c.post(f"/ideas/{i['id']}/confirm", json=dict(edit=True, long="close >")).status_code == 422
        conf = c.post(f"/ideas/{i['id']}/confirm",
                      json=dict(edit=True, long="hour >= 17 and hour <= 17 and body > 0")).json()
        assert conf["status"] == "confirmed" and conf["edited"] and conf["long_rule"].startswith("hour >= 17")

        x = c.post(f"/ideas/{i['id']}/test").json()
        assert x["kind"] == "signal" and x["idea_id"] == i["id"]
        assert x["dev"]["words"]["long"].startswith("hour is at or above 17")
        assert x["dev"]["reference"]["trades"] > 0 and x["dev"]["split"] == dict(applicable=False)
        assert c.get(f"/ideas/{i['id']}").json()["experiments"][0]["id"] == x["id"]


def test_shared_registry_and_holdout(make_client, monkeypatch):
    with make_client(planted=True) as c:
        f = c.post("/experiments", json=dict(name="filter", filters=[dict(feature="hour", low=17, high=17)],
                                             max_spread_atr=1.0)).json()
        sig = dict(name="planted", long="hour >= 17 and hour <= 17 and body > 0",
                   short="hour >= 17 and hour <= 17 and body < 0", max_spread_atr=1.0)
        s = c.post("/signals", json=sig).json()
        assert (f["n_on_dataset"], s["n_on_dataset"]) == (1, 2)            # one count across both sections
        assert s["verdict"] == "profitable_dev", s["dev"]["reason"]
        assert [e["kind"] for e in c.get("/experiments", params=dict(kind="signal")).json()] == ["signal"]
        assert len(c.get("/experiments").json()) == 2
        h = c.post(f"/experiments/{s['id']}/holdout").json()
        assert h["holdout"]["held"] is True
        again = c.post("/signals", json=dict(sig, name="same rule"))
        assert again.json()["id"] == s["id"] and len(c.get("/experiments").json()) == 2   # no second test
        assert c.post(f"/experiments/{again.json()['id']}/holdout").status_code == 409
        assert "## Experiments" in c.get("/report").text and "research" in c.get("/report").text


def test_not_expressible_failures_and_reject(make_client, monkeypatch):
    with make_client(planted=False) as c:
        ne = dict(GOOD, status="not_expressible", long=None, missing=["bars since the MACD zero-cross"])
        stub(monkeypatch, [json.dumps(ne)])
        i = c.post("/ideas", json=dict(text="MACD crossed zero and reached 2 within 5 bars")).json()
        assert i["status"] == "not_expressible" and i["missing"] == ["bars since the MACD zero-cross"]
        assert i["long_rule"] is None
        # the person can still write the rule themselves and confirm it
        ok = c.post(f"/ideas/{i['id']}/confirm", json=dict(edit=True, short="macd(12, 26) < -2")).json()
        assert ok["status"] == "confirmed"

        bad = dict(GOOD, long="ema(10) crosses ema(50)")
        seen = stub(monkeypatch, [json.dumps(bad), json.dumps(GOOD)])
        i2 = c.post("/ideas", json=dict(text="something")).json()
        assert i2["status"] == "draft" and len(seen) == 2                  # one retry with the parser's message
        assert "does not parse" in seen[1][-1]["content"]

        stub(monkeypatch, ["nope", "nope again"])
        i3 = c.post("/ideas", json=dict(text="anything at all")).json()
        assert i3["status"] == "failed" and i3["error"]
        assert c.post(f"/ideas/{i2['id']}/reject").json()["status"] == "rejected"
        assert c.post("/ideas", json=dict(text="hi")).status_code == 422
        chk = c.post("/rules/check", json=dict(long="ema(10) > ema(20)", short="ema(10) >")).json()
        assert chk["long"]["ok"] and not chk["short"]["ok"] and "position" in chk["short"]["error"]
        assert "cross_above" in c.get("/rules/vocabulary").json()["grammar"]

