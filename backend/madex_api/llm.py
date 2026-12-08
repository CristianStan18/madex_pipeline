"""Minimal client for any OpenAI-compatible chat endpoint (Groq, llama.cpp, ...).

Standard library only. The provider is chosen entirely by settings, so the
same agent code runs against a hosted model or a local one.

Check your settings and see the models on offer:

    python -m madex_api.llm
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from . import config

# Some providers sit behind a filter that rejects Python's default user agent.
HEADERS = {"Content-Type": "application/json", "User-Agent": "madex-backend/0.2"}


class LLMError(RuntimeError):
    pass


@dataclass
class Reply:
    text: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    duration_ms: int


def _request(method: str, path: str, body: dict | None = None) -> dict:
    headers = dict(HEADERS)
    if config.llm_api_key():
        headers["Authorization"] = "Bearer " + config.llm_api_key()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(config.llm_base_url() + path, data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=config.llm_timeout()) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:600]
        raise LLMError(f"{e.code} from {config.llm_base_url()}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise LLMError(f"cannot reach {config.llm_base_url()}: {e}") from None
    except json.JSONDecodeError:
        raise LLMError("the server's reply was not JSON") from None


def status() -> dict:
    """Settings as the agent sees them. The key itself is never returned."""
    return dict(base_url=config.llm_base_url(), model=config.llm_model() or None,
                key_set=bool(config.llm_api_key()),
                ready=bool(config.llm_model()))


def list_models() -> list[str]:
    data = _request("GET", "/models")
    return sorted(m.get("id", "") for m in data.get("data", []))


def _json_mode_refused(e: Exception) -> bool:
    """True when a 400 is about JSON mode itself and not about our request.

    Two cases: the server does not know response_format, or it does but its
    own check of the model's output failed (Groq's json_validate_failed, seen
    when a reasoning model returns nothing inside the token limit).
    """
    msg = str(e)
    return msg.startswith("400") and ("response_format" in msg or "json_validate_failed" in msg
                                      or "Failed to validate JSON" in msg)


def chat(messages: list[dict], json_mode: bool = True, temperature: float = 0.2,
         max_tokens: int | None = None) -> Reply:
    """One chat completion. With json_mode the server is asked to return a
    single JSON object; if the server rejects that mode, the call is repeated
    without it and the caller's own validation takes over."""
    if not config.llm_model():
        raise LLMError("no model chosen: set MADEX_LLM_MODEL "
                       "(run `python -m madex_api.llm` to list models)")
    try:
        extra = config.llm_extra()
    except ValueError as e:
        raise LLMError(str(e)) from None
    body = dict(model=config.llm_model(), messages=messages, temperature=temperature,
                max_tokens=max_tokens or config.llm_max_tokens())
    body.update(extra)
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    t0 = time.monotonic()
    try:
        data = _request("POST", "/chat/completions", body)
    except LLMError as e:
        if json_mode and _json_mode_refused(e):
            body.pop("response_format")
            data = _request("POST", "/chat/completions", body)
        else:
            raise
    try:
        choice = data["choices"][0]
        text = choice["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        raise LLMError("the server's reply had no message in it") from None
    if not text.strip():
        why = choice.get("finish_reason")
        hint = (" The reply hit the token limit before any answer was written; "
                "raise MADEX_LLM_MAX_TOKENS." if why == "length" else "")
        raise LLMError(f"the model returned an empty answer (finish_reason: {why}).{hint}")
    usage = data.get("usage") or {}
    return Reply(text=text, model=data.get("model", config.llm_model()),
                 prompt_tokens=usage.get("prompt_tokens"),
                 completion_tokens=usage.get("completion_tokens"),
                 duration_ms=int((time.monotonic() - t0) * 1000))


def main() -> None:
    st = status()
    print(f"server : {st['base_url']}")
    print(f"key set: {st['key_set']}")
    print(f"model  : {st['model'] or '(not set)'}")
    try:
        models = list_models()
    except LLMError as e:
        print(f"\ncould not list models: {e}")
        return
    print("\nmodels the server offers:")
    for m in models:
        print("  " + m)
    if st["model"]:
        try:
            r = chat([{"role": "user", "content": 'Reply with the JSON object {"ok": true}'}])
            print(f"\ntest call: {r.text.strip()}  ({r.duration_ms} ms, model {r.model})")
        except LLMError as e:
            print(f"\ntest call failed: {e}")
    else:
        print("\nPick one and set MADEX_LLM_MODEL to it.")


if __name__ == "__main__":
    main()
