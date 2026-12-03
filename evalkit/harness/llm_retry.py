"""LLM provider resolution, Gemini client helpers, rate-limit pacing, and 429 exponential backoff."""

from __future__ import annotations

import os
import random
import re
import time
from collections.abc import Callable
from typing import Any

GEMINI_DEFAULT_MODELS = {
    "supervisor": "gemini-3.8-flash",
    "specialist": "gemini-3.8-flash",
    "judge": "gemini-3.1-pro-preview",
}

GEMINI_FALLBACK_ORDER = (
    "gemini-3.8-flash",
    "gemini-3.1-pro-preview",
    "gemini-3.7-flash",
    "gemini-3.5-flash",
    "gemini-4-hydrogen",
)

RETRYABLE_RE = re.compile(r"(429|rate[_ ]?limit|resource[_ ]?exhausted|too many requests|quota|overloaded|503)", re.IGNORECASE)
RETRY_AFTER_RE = re.compile(r"retry(?:\s+in|\s+after)?\s*[:=]?\s*(\d+(?:\.\d+)?)\s*s?", re.IGNORECASE)


def is_gemini_model(model: str | None) -> bool:
    return bool(model and model.lower().startswith(("gemini-", "models/gemini-")))


def resolve_provider(cfg: Any, explicit: str | None = None) -> str:
    """Resolve active provider ('gemini' or 'anthropic') from explicit CLI/env or eval.yaml models."""
    choice = explicit or os.environ.get("EVALKIT_PROVIDER") or getattr(getattr(cfg, "models", None), "provider", "auto")
    if choice in ("anthropic", "gemini"):
        return choice
    if cfg and any(is_gemini_model(getattr(cfg.models, r, "")) for r in ("supervisor", "specialist", "judge")):
        return "gemini"
    return "anthropic"


def make_gemini_client(api_key: str | None = None):
    """Build a google-genai Client cleanly from GEMINI_API_KEY."""
    from google import genai  # noqa: PLC0415

    key = api_key or os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    return genai.Client(api_key=key)


def _retry_delay(exc: Exception, attempt: int, base_delay: float) -> float:
    m = RETRY_AFTER_RE.search(str(exc))
    if m:
        return min(60.0, max(base_delay, float(m.group(1))))
    return min(60.0, base_delay * (2**attempt) + random.uniform(0.0, 0.75))


def call_with_backoff[T](
    fn: Callable[[], T],
    *,
    max_attempts: int = 5,
    base_delay: float = 2.0,
    pace_delay_s: float = 0.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Run an API call with optional pre-call pacing and exponential backoff on HTTP 429 / quota errors."""
    if pace_delay_s > 0:
        sleep_fn(pace_delay_s)
    last_exc: Exception | None = None
    for attempt in range(max(1, max_attempts)):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — inspect status / error text for retryability
            last_exc = exc
            status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
            retryable = status in (429, 503) or bool(RETRYABLE_RE.search(f"{type(exc).__name__}: {exc}"))
            if not retryable or attempt >= max_attempts - 1:
                raise
            sleep_fn(_retry_delay(exc, attempt, base_delay))
    assert last_exc is not None
    raise last_exc


def clean_schema_for_gemini(schema: dict[str, Any], root_defs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Inline Pydantic $defs and strip JSON Schema keywords unsupported by Gemini."""
    if not isinstance(schema, dict):
        return schema
    defs = root_defs if root_defs is not None else schema.get("$defs", {})
    if "$ref" in schema:
        ref_name = str(schema["$ref"]).rsplit("/", 1)[-1]
        if ref_name in defs:
            return clean_schema_for_gemini(defs[ref_name], defs)
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in ("$schema", "additionalProperties", "$defs", "title"):
            continue
        if isinstance(v, dict):
            out[k] = clean_schema_for_gemini(v, defs)
        elif isinstance(v, list):
            out[k] = [clean_schema_for_gemini(i, defs) if isinstance(i, dict) else i for i in v]
        else:
            out[k] = v
    return out


def probe_gemini_models(api_key: str, wanted: list[str]) -> tuple[dict[str, bool], list[str]]:
    """Query active Gemini models for doctor diagnostics. Returns (wanted_available, suggestions)."""
    client = make_gemini_client(api_key)
    names: set[str] = set()
    for m in client.models.list():
        raw = getattr(m, "name", "") or ""
        short = raw.removeprefix("models/")
        if short:
            names.add(short)
    available: dict[str, bool] = {}
    for w in wanted:
        if w not in names and f"models/{w}" not in names:
            available[w] = False
            continue
        try:
            client.models.generate_content(model=w, contents="ok")
            available[w] = True
        except Exception as exc:  # noqa: BLE001
            # 404 NOT_FOUND means deprecated for new keys; 429/503 means active but rate-limited/busy
            msg = str(exc)
            available[w] = "404" not in msg and "NOT_FOUND" not in msg
    suggestions = [cand for cand in GEMINI_FALLBACK_ORDER if cand in names]
    if not suggestions:
        suggestions = sorted(n for n in names if n.startswith("gemini-"))[:5]
    return available, suggestions
