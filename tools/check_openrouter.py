"""Check the OpenRouter key in .env: its credit limit, and one tiny call per model (issue #31).

    python tools/check_openrouter.py

Reads OPENROUTER_API_KEY from .env and the model names from config/settings.toml
([models] extraction and [jev] model). It sends no shipment data: each call asks for the
word OK, with at most 5 output tokens, so the whole check costs a fraction of a cent.
It prints the key's limit and usage (numbers only, never the key) and OK or the error per
model. Exit status 0 means the key has a credit limit and every call succeeded.
"""

import os
import sys
import tomllib
from pathlib import Path

import httpx  # requirements-extract.txt
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
API = "https://openrouter.ai/api/v1"


def request(path: str, key: str, body: dict | None = None) -> dict:
    """GET, or POST `body` as JSON; raises httpx.HTTPError on a network or HTTP error."""
    headers = {"Authorization": f"Bearer {key}"}
    if body is None:
        resp = httpx.get(f"{API}/{path}", headers=headers, timeout=60)
    else:
        resp = httpx.post(f"{API}/{path}", headers=headers, json=body, timeout=60)
    resp.raise_for_status()
    return resp.json()


def error_text(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}: {e.response.text[:300]}"
    return str(e)


def check_limit(key: str) -> bool:
    try:
        data = request("key", key)["data"]
    except Exception as e:  # noqa: BLE001 - report any failure and go on
        print(f"key: FAILED ({error_text(e)})")
        return False
    limit = data.get("limit")
    print(f"key: limit {limit}, used {data.get('usage')}, remaining {data.get('limit_remaining')}")
    if limit is None:
        print("key: no credit limit set; set one on the key's page on openrouter.ai")
        return False
    return True


def check_model(key: str, model: str) -> bool:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with the word OK."}],
        "max_tokens": 5,
    }
    try:
        reply = request("chat/completions", key, body)
    except Exception as e:  # noqa: BLE001
        print(f"{model}: FAILED ({error_text(e)})")
        if model.startswith("typesafe/"):
            print(f"{model}: Jev is used through the TypeSafe SDK; record this error in #31")
        return False
    text = (reply["choices"][0]["message"].get("content") or "").strip()
    print(f"{model}: OK (answered {text!r}, served by {reply.get('provider', 'unknown')})")
    return True


def main() -> int:
    load_dotenv(PROJECT_ROOT / ".env", override=False)
    key = os.environ.get("OPENROUTER_API_KEY", "")
    if not key:
        print("OPENROUTER_API_KEY is not set: copy .env.example to .env and fill it in.")
        return 1
    with (PROJECT_ROOT / "config" / "settings.toml").open("rb") as f:
        settings = tomllib.load(f)
    extraction = settings["models"]["extraction"].removeprefix("openrouter/")  # LiteLLM prefix
    models = [extraction, settings["jev"]["model"]]
    results = [check_limit(key)] + [check_model(key, m) for m in models]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
