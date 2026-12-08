"""Settings, all overridable by environment variables.

  MADEX_DB            path of the SQLite file          (default: backend/madex.db)
  MADEX_LOG_DIR       folder holding the EA's CSV logs (default: MetaTrader's
                      Common\\Files\\MADEX_Live if it exists, else ../data/live)
  MADEX_INGEST_EVERY  seconds between automatic ingests, 0 to disable (default 30)

Experiments (step 3) replay rules over a feature export from MADEX_FeatureExport.

  MADEX_FEATURES_DIR  folder holding <symbol>_M1_features_*.csv (default:
                      MetaTrader's Common\\Files\\MADEX_Pipeline if it exists,
                      else ../data/features). The newest file for the symbol is used.
  MADEX_FEATURES      a specific feature file, overriding the folder

Language model, used only by the review agent. Any server that speaks the
OpenAI chat-completions format works, including Groq and llama.cpp's server.

  MADEX_LLM_BASE_URL  default https://api.groq.com/openai/v1
                      (llama.cpp: http://127.0.0.1:8080/v1)
  MADEX_LLM_API_KEY   the key; GROQ_API_KEY is used if this is not set.
                      A local llama.cpp server needs none.
  MADEX_LLM_MODEL     model name as the server lists it (no default; run
                      `python -m madex_api.llm` to see what is available)
  MADEX_LLM_TIMEOUT   seconds to wait for a reply (default 300)
  MADEX_LLM_MAX_TOKENS  upper limit on the reply, default 6000. Reasoning
                      models spend part of this thinking before they answer,
                      so it must be well above the size of the answer itself.
  MADEX_LLM_EXTRA     optional JSON object merged into every request, for
                      provider-specific options, e.g. {"reasoning_effort": "low"}
"""
from __future__ import annotations

import os
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent


def default_log_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        p = Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files" / "MADEX_Live"
        if p.exists():
            return p
    return BACKEND_DIR.parent / "data" / "live"


def db_path() -> Path:
    return Path(os.environ.get("MADEX_DB", BACKEND_DIR / "madex.db"))


def log_dir() -> Path:
    return Path(os.environ.get("MADEX_LOG_DIR", default_log_dir()))


def ingest_every() -> int:
    return int(os.environ.get("MADEX_INGEST_EVERY", "30"))


def llm_base_url() -> str:
    return os.environ.get("MADEX_LLM_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")


def llm_api_key() -> str:
    return os.environ.get("MADEX_LLM_API_KEY") or os.environ.get("GROQ_API_KEY") or ""


def llm_model() -> str:
    return os.environ.get("MADEX_LLM_MODEL", "")


def llm_timeout() -> int:
    return int(os.environ.get("MADEX_LLM_TIMEOUT", "300"))


def llm_max_tokens() -> int:
    return int(os.environ.get("MADEX_LLM_MAX_TOKENS", "6000"))


def llm_extra() -> dict:
    import json
    raw = os.environ.get("MADEX_LLM_EXTRA", "").strip()
    if not raw:
        return {}
    try:
        extra = json.loads(raw)
    except ValueError:
        raise ValueError("MADEX_LLM_EXTRA is not valid JSON") from None
    if not isinstance(extra, dict):
        raise ValueError("MADEX_LLM_EXTRA must be a JSON object")
    return extra


def features_dir() -> Path:
    if os.environ.get("MADEX_FEATURES_DIR"):
        return Path(os.environ["MADEX_FEATURES_DIR"])
    appdata = os.environ.get("APPDATA")
    if appdata:
        p = Path(appdata) / "MetaQuotes" / "Terminal" / "Common" / "Files" / "MADEX_Pipeline"
        if p.exists():
            return p
    return BACKEND_DIR.parent / "data" / "features"


def features_file(symbol: str):
    """The feature export to test against, or None if there is none."""
    if os.environ.get("MADEX_FEATURES"):
        p = Path(os.environ["MADEX_FEATURES"])
        return p if p.exists() else None
    folder = features_dir()
    if not folder.exists():
        return None
    files = sorted(folder.glob(f"{symbol}_M1_features_*.csv"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None
