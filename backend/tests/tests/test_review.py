"""Tests for the review agent. The language model is replaced by a stub, and
one test runs the real HTTP client against a tiny local stand-in server."""
import importlib
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from test_api import DEC_HEAD, TRD_HEAD, dec, trd

GOOD = {
    "headline": "The system ran for part of the session and 3 trades tell us nothing.",
    "operations": ["3 trades were closed for a net of 70 points.",
                   "1 signal was lost to a fault."],
    "anomalies": [{"what": "A signal was skipped because trading was disabled.",
                   "severity": "high", "evidence": ["decisions.faults", "not.a.real.key"]}],
    "hypotheses": [{
        "title": "Buys do better", "statement": "Trades where dir is 1 do better than the rest.",
        "rationale": "Both winners were buys.", "evidence": ["day.trades"],
        "conditions": [{"field": "dir", "low": 1, "high": 1}],
        "expected": "better", "refuted_if": "Buys do no better in the tester run."}],
}


def reply(text):
    from madex_api import llm
    return llm.Reply(text=text, model="stub-model", prompt_tokens=100, completion_tokens=50,
                     duration_ms=5)


@pytest.fixture
def client(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "US30_decisions.csv").write_text("\n".join([
        DEC_HEAD,
        dec("2026.11.16 15:10:00", 1, 1, "", 11),
        dec("2026.11.16 15:20:00", -1, 1, "", 12),
        dec("2026.11.16 15:30:00", -1, 0, "trading_disabled", 0),
        dec("2026.11.16 15:40:00", 1, 1, "", 13),
    ]) + "\n")
    (logs / "US30_trades.csv").write_text("\n".join([
        TRD_HEAD,
        trd(11, 1, "2026.11.16 15:10:00", "2026.11.16 15:11:00", "tp", 100.0),
        trd(12, -1, "2026.11.16 15:20:00", "2026.11.16 15:21:00", "sl", -130.0),
        trd(13, 1, "2026.11.16 15:40:00", "2026.11.16 15:41:00", "tp", 100.0),
    ]) + "\n")
    # A tester history in which buys really are better: +50 against -50, 150 of each.
    d_rows, t_rows = [DEC_HEAD], [TRD_HEAD]
    for i in range(300):
        day = f"2026.{1 + i // 28:02d}.{1 + i % 28:02d}"
        d = 1 if i % 2 == 0 else -1
        pnl = (50.0 if d == 1 else -50.0) + (10.0 if i % 4 < 2 else -10.0)
        d_rows.append(dec(f"{day} 15:10:00", d, 1, "", 2 + 2 * i))
        t_rows.append(trd(2 + 2 * i, d, f"{day} 15:10:00", f"{day} 15:11:00",
                          "tp" if pnl > 0 else "sl", pnl))
    (logs / "tester_US30_decisions.csv").write_text("\n".join(d_rows) + "\n")
    (logs / "tester_US30_trades.csv").write_text("\n".join(t_rows) + "\n")

    monkeypatch.setenv("MADEX_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("MADEX_LOG_DIR", str(logs))
    monkeypatch.setenv("MADEX_INGEST_EVERY", "0")
    monkeypatch.setenv("MADEX_LLM_MODEL", "stub-model")
    import madex_api.main as main
    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c


def test_facts_and_flags_need_no_model(client):
    f = client.get("/facts").json()
    assert f["day"] == "2026-11-16"
    assert f["facts"]["day.trades"] == 3 and f["facts"]["day.net_pts"] == 70.0
    assert f["facts"]["tester.trades"] == 300
    codes = {x["code"] for x in f["flags"]}
    assert {"no_heartbeat", "faults", "small_sample"} <= codes


def test_review_stores_everything_and_checks_the_hypothesis(client, monkeypatch):
    from madex_api import llm
    seen = {}
    def fake(messages, **kw):
        seen["messages"] = messages
        return reply(json.dumps(GOOD))
    monkeypatch.setattr(llm, "chat", fake)

    r = client.post("/reviews").json()
    assert r["status"] == "ok" and r["model"] == "stub-model"
    assert r["headline"].startswith("The system ran")
    assert r["anomalies"][0]["evidence"] == ["decisions.faults"]      # the invented key is dropped
    assert r["ungrounded_numbers"] == []                              # 3, 70 and 1 are all in the facts
    assert '"day.trades": 3' in seen["messages"][1]["content"]        # the model was given the facts

    h = r["hypotheses"][0]
    assert h["status"] == "proposed" and h["conditions"] == [{"field": "dir", "low": 1.0, "high": 1.0}]
    assert h["history"]["verdict"] == "supported"
    assert (h["history"]["trades_matching"], h["history"]["trades_other"]) == (150, 150)
    assert h["history"]["per_trade_matching"] == 50.0 and h["history"]["difference"] == 100.0

    assert client.get(f"/reviews/{r['id']}").json()["hypotheses"][0]["id"] == h["id"]
    assert client.get("/reviews").json()[0]["hypotheses"] == 1


def test_invented_numbers_are_reported(client, monkeypatch):
    from madex_api import llm
    bad = dict(GOOD, headline="Win rate was 91.5% over 3 trades.", hypotheses=[])
    monkeypatch.setattr(llm, "chat", lambda m, **k: reply(json.dumps(bad)))
    r = client.post("/reviews").json()
    assert r["ungrounded_numbers"] == ["91.5"]


def test_bad_reply_gets_one_retry_then_fails_cleanly(client, monkeypatch):
    from madex_api import llm
    calls = []
    def flaky(messages, **kw):
        calls.append(len(messages))
        return reply("Sure! Here you go: not json" if len(calls) == 1
                     else "```json\n" + json.dumps(dict(GOOD, hypotheses=[])) + "\n```")
    monkeypatch.setattr(llm, "chat", flaky)
    r = client.post("/reviews").json()
    assert r["status"] == "ok" and calls == [2, 4]                    # retry carried the error back

    monkeypatch.setattr(llm, "chat", lambda m, **k: reply("still not json"))
    r = client.post("/reviews").json()
    assert r["status"] == "failed" and "could not be used" in r["error"]
    assert r["flags"] and r["headline"] is None                       # facts and flags survive

    def down(m, **k):
        raise llm.LLMError("cannot reach the server")
    monkeypatch.setattr(llm, "chat", down)
    r = client.post("/reviews").json()
    assert r["status"] == "failed" and "cannot reach" in r["error"]


def test_wrong_direction_is_not_supported_and_decisions_are_recorded(client, monkeypatch):
    from madex_api import llm
    wrong = json.loads(json.dumps(GOOD))
    wrong["hypotheses"][0]["conditions"] = [{"field": "dir", "low": -1, "high": -1}]
    monkeypatch.setattr(llm, "chat", lambda m, **k: reply(json.dumps(wrong)))
    h = client.post("/reviews").json()["hypotheses"][0]
    assert h["history"]["verdict"] == "not_supported"

    d = client.post(f"/hypotheses/{h['id']}/decision", json=dict(decision="rejected", note="noise")).json()
    assert d["status"] == "rejected" and d["note"] == "noise" and d["decided_at"]
    assert [x["id"] for x in client.get("/hypotheses", params=dict(status="rejected")).json()] == [h["id"]]
    assert client.get("/hypotheses", params=dict(status="approved")).json() == []
    assert client.post(f"/hypotheses/{h['id']}/decision", json=dict(decision="maybe")).status_code == 422
    assert client.post("/hypotheses/9999/decision", json=dict(decision="approved")).status_code == 404


def test_no_model_run_and_missing_data(client):
    r = client.post("/reviews", params=dict(use_model=False)).json()
    assert r["status"] == "ok" and r["model"] is None and r["headline"] is None and r["flags"]
    assert client.post("/reviews", params=dict(symbol="NOPE")).status_code == 404
    st = client.get("/llm").json()
    assert st["model"] == "stub-model" and "key" not in json.dumps(st).replace("key_set", "")


def test_http_client_against_a_stand_in_server(monkeypatch):
    """The real urllib client, talking to a local server that mimics the API,
    including a provider that rejects response_format on the first call."""
    from madex_api import llm
    got = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            self._send(200, {"data": [{"id": "model-b"}, {"id": "model-a"}]})
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append((self.headers.get("Authorization"), self.headers.get("User-Agent"), req))
            if "response_format" in req:
                return self._send(400, {"error": {"message": "response_format is not supported"}})
            self._send(200, {"model": "model-a", "usage": {"prompt_tokens": 7, "completion_tokens": 3},
                             "choices": [{"message": {"content": '{"ok": true}'}}]})

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("MADEX_LLM_BASE_URL", f"http://127.0.0.1:{srv.server_port}/v1/")
        monkeypatch.setenv("MADEX_LLM_API_KEY", "secret-key")
        monkeypatch.setenv("MADEX_LLM_MODEL", "model-a")
        assert llm.list_models() == ["model-a", "model-b"]
        r = llm.chat([{"role": "user", "content": "hi"}])
        assert r.text == '{"ok": true}' and (r.prompt_tokens, r.completion_tokens) == (7, 3)
        assert len(got) == 2 and "response_format" not in got[1][2]        # retried without it
        assert got[0][0] == "Bearer secret-key" and got[0][1].startswith("madex-backend")
        assert "secret-key" not in json.dumps(llm.status())
        monkeypatch.setenv("MADEX_LLM_MODEL", "")
        with pytest.raises(llm.LLMError, match="no model chosen"):
            llm.chat([{"role": "user", "content": "hi"}])
    finally:
        srv.shutdown()


def test_reasoning_model_cases(monkeypatch):
    """Groq's JSON check failing, an empty answer at the token limit, and
    provider-specific options passed through."""
    from madex_api import llm
    got, mode = [], {"v": "validate"}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append(req)
            if mode["v"] == "validate" and "response_format" in req:
                return self._send(400, {"error": {"message": "Failed to validate JSON.",
                                                  "code": "json_validate_failed",
                                                  "failed_generation": ""}})
            if mode["v"] == "empty":
                return self._send(200, {"choices": [{"finish_reason": "length",
                                                     "message": {"content": "", "reasoning": "hmm"}}]})
            self._send(200, {"choices": [{"finish_reason": "stop",
                                          "message": {"content": '{"ok": true}'}}]})

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("MADEX_LLM_BASE_URL", f"http://127.0.0.1:{srv.server_port}/v1")
        monkeypatch.setenv("MADEX_LLM_MODEL", "reasoner")
        monkeypatch.setenv("MADEX_LLM_EXTRA", '{"reasoning_effort": "low"}')
        r = llm.chat([{"role": "user", "content": "hi"}])
        assert r.text == '{"ok": true}' and len(got) == 2 and "response_format" not in got[1]
        assert got[0]["reasoning_effort"] == "low" and got[0]["max_tokens"] == 6000

        mode["v"] = "empty"
        with pytest.raises(llm.LLMError, match="MADEX_LLM_MAX_TOKENS"):
            llm.chat([{"role": "user", "content": "hi"}])

        monkeypatch.setenv("MADEX_LLM_EXTRA", "not json")
        with pytest.raises(llm.LLMError, match="not valid JSON"):
            llm.chat([{"role": "user", "content": "hi"}])
    finally:
        srv.shutdown()


def test_repeated_splits_are_shown_to_the_model_and_dropped(client, monkeypatch):
    """Agent A sees earlier hypotheses and their verdicts; a proposal that splits
    trades the same way as an earlier one (any direction, overlapping range) or
    as another proposal in the same reply is dropped by code, not stored."""
    from madex_api import llm
    import copy
    h0 = GOOD["hypotheses"][0]
    seen = []
    def fake(messages, **kw):
        seen.append(messages)
        return reply(json.dumps(replies.pop(0)))
    monkeypatch.setattr(llm, "chat", fake)

    first = copy.deepcopy(GOOD)
    first["hypotheses"] = [h0, dict(h0, title="same split again", expected="worse")]
    replies = [first]
    r1 = client.post("/reviews").json()
    assert [h["title"] for h in r1["hypotheses"]] == [h0["title"]]
    assert r1["skipped_repeats"][0]["title"] == "same split again"
    assert r1["skipped_repeats"][0]["repeats"]["status"] == "proposed in this review"
    hid = r1["hypotheses"][0]["id"]
    client.post(f"/hypotheses/{hid}/decision", json=dict(decision="rejected", note="seen it"))

    second = copy.deepcopy(GOOD)
    hour16 = dict(h0, title="hour 16", conditions=[dict(field="hour", low=16, high=16)])
    second["hypotheses"] = [dict(h0, title="longs again"), hour16]
    replies = [second]
    r2 = client.post("/reviews").json()
    assert [h["title"] for h in r2["hypotheses"]] == ["hour 16"]          # a different split is kept
    rep = r2["skipped_repeats"][0]
    assert rep["title"] == "longs again" and rep["repeats"] == dict(id=hid, title=h0["title"], status="rejected")
    prompt = seen[-1][1]["content"]
    assert "PREVIOUS HYPOTHESES" in prompt and '"note": "seen it"' in prompt and '"status": "rejected"' in prompt

    from madex_api.review import same_split
    assert same_split([dict(field="hour", low=15, high=16)], [dict(field="hour", low=16, high=16)])
    assert not same_split([dict(field="hour", low=15, high=15)], [dict(field="hour", low=16, high=16)])
    assert not same_split([dict(field="hour", low=16, high=16)],
                          [dict(field="hour", low=16, high=16), dict(field="dir", low=1, high=1)])
    assert same_split([dict(field="spread_atr", low=None, high=0.1)], [dict(field="spread_atr", low=0.05, high=None)])
