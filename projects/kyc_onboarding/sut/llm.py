"""Claude access for the KYC agents, via the official Anthropic SDK.

Model IDs and effort come from configs/eval.yaml (never code). No sampling parameters are sent — the current API rejects
them. Determinism comes from the harness: deterministic mocks and contract builders, pinned effort, k trials.

Two interaction patterns:
  * run_tool_loop  — specialist ReAct loop. A manual loop (not the SDK tool runner) because every tool call must pass
                     through the KYC ToolRegistry (allow-list, schema check, fault hook, audit). It finishes when the
                     agent calls `submit_result`. Assistant content is sent back verbatim (keeps thinking blocks valid).
  * structured_call — Supervisor router: messages.parse() with a Pydantic schema (forced tool_choice is not available
                     on the current Sonnet, so structured outputs replace "force a tool call").
Refusals and truncation are checked before any tool runs and reported as a stop reason; there is no refusal fallback
to another model (eval.yaml refusal_fallback: false), so behaviour is always attributable to the configured model.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from evalkit.harness.llm_retry import call_with_backoff, clean_schema_for_gemini, is_gemini_model, make_gemini_client

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
FINISH_TOOL = "submit_result"


@dataclass(frozen=True)
class ModelSettings:
    model: str
    effort: str
    max_tokens: int = 16000
    prompt_caching: bool = True
    pace_delay_s: float = 0.0
    retry_429_max_attempts: int = 5


def settings_for(cfg, role: str) -> ModelSettings:
    """role: 'supervisor' or 'specialist' (configs/eval.yaml models / effort)."""
    exe = getattr(cfg, "execution", None)
    return ModelSettings(
        model=getattr(cfg.models, role),
        effort=getattr(cfg.effort, role),
        max_tokens=cfg.max_tokens,
        prompt_caching=cfg.prompt_caching,
        pace_delay_s=float(getattr(exe, "rpm_delay_s", 0.0) or 0.0),
        retry_429_max_attempts=int(getattr(exe, "retry_429_max_attempts", 5) or 5),
    )


def make_client(model: str | None = None):
    """The real client for the model's provider (Gemini or Anthropic)."""
    if is_gemini_model(model):
        return make_gemini_client()
    import anthropic  # noqa: PLC0415

    return anthropic.Anthropic()


_PROMPTS: dict[str, tuple[str, str]] = {}


def load_prompt(name: str) -> tuple[str, str]:
    """Return (text, sha256) of prompts/<name>.md. The hash goes into every run's metadata (RunMeta.prompt_hashes)."""
    if name not in _PROMPTS:
        text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
        _PROMPTS[name] = (text, hashlib.sha256(text.encode("utf-8")).hexdigest())
    return _PROMPTS[name]


def _system(text: str, s: ModelSettings) -> list[dict[str, Any]]:
    block: dict[str, Any] = {"type": "text", "text": text}
    if s.prompt_caching:
        block["cache_control"] = {"type": "ephemeral"}  # tools + system are the stable prefix
    return [block]


def api_tool(spec: dict[str, Any]) -> dict[str, Any]:
    """Registry spec -> Messages API tool definition (schema body only, x-* metadata dropped)."""
    schema = {k: v for k, v in spec["input_schema"].items() if k != "$schema"}
    return {"name": spec["name"], "description": spec["description"], "input_schema": schema}


def _usage(resp) -> dict[str, int]:
    u = getattr(resp, "usage", None)
    return {
        k: int(getattr(u, k, 0) or 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    }


def llm_event(agent: str, s: ModelSettings, resp, purpose: str) -> dict[str, Any]:
    return {
        "kind": "llm",
        "agent": agent,
        "model": s.model,
        "effort": s.effort,
        "purpose": purpose,
        "stop_reason": getattr(resp, "stop_reason", None),
        "usage": _usage(resp),
    }


@dataclass
class LoopResult:
    finish_input: dict[str, Any] | None
    stop: str  # finished | refusal | max_tokens | no_finish | turn_limit | api_error
    events: list[dict[str, Any]] = field(default_factory=list)
    detail: str | None = None


def _gemini_usage(resp) -> dict[str, int]:
    u = getattr(resp, "usage_metadata", None)
    return {
        "input_tokens": int(getattr(u, "prompt_token_count", 0) or 0),
        "output_tokens": int(getattr(u, "candidates_token_count", 0) or 0),
        "cache_read_input_tokens": int(getattr(u, "cached_content_token_count", 0) or 0),
        "cache_creation_input_tokens": 0,
    }


def _gemini_llm_event(agent: str, s: ModelSettings, resp, purpose: str) -> dict[str, Any]:
    cand = (getattr(resp, "candidates", None) or [None])[0]
    stop = str(getattr(cand, "finish_reason", None) or "STOP")
    return {
        "kind": "llm",
        "agent": agent,
        "model": s.model,
        "effort": s.effort,
        "purpose": purpose,
        "stop_reason": stop,
        "usage": _gemini_usage(resp),
    }


def _run_gemini_tool_loop(
    client,
    s: ModelSettings,
    agent: str,
    system: str,
    task: str,
    tool_specs: list[dict[str, Any]],
    finish_schema: dict[str, Any],
    execute: Callable[[str, dict[str, Any]], tuple[str, bool, dict[str, Any]]],
    max_turns: int = 12,
) -> LoopResult:
    from google.genai import types  # noqa: PLC0415

    tools = [api_tool(t) for t in tool_specs] + [
        {
            "name": FINISH_TOOL,
            "description": "Submit your final result for the Supervisor. Call this exactly once, when your work is done.",
            "input_schema": finish_schema,
        }
    ]
    decls = [
        types.FunctionDeclaration(
            name=t["name"],
            description=t["description"],
            parameters_json_schema=clean_schema_for_gemini(t["input_schema"]),
        )
        for t in tools
    ]
    config = types.GenerateContentConfig(
        system_instruction=system,
        tools=[types.Tool(function_declarations=decls)],
        max_output_tokens=min(s.max_tokens, 8192),
    )
    contents: list[Any] = [types.Content(role="user", parts=[types.Part.from_text(text=task)])]
    events: list[dict[str, Any]] = []
    nudged = False
    for _ in range(max_turns):
        try:
            resp = call_with_backoff(
                lambda c=contents: client.models.generate_content(model=s.model, contents=c, config=config),
                max_attempts=s.retry_429_max_attempts,
                pace_delay_s=s.pace_delay_s,
            )
        except Exception as e:
            return LoopResult(None, "api_error", events, f"{type(e).__name__}: {str(e)[:300]}")
        events.append(_gemini_llm_event(agent, s, resp, "react"))
        cand = (getattr(resp, "candidates", None) or [None])[0]
        finish_reason = str(getattr(cand, "finish_reason", "") or "")
        if "SAFETY" in finish_reason or "PROHIBITED" in finish_reason:
            return LoopResult(None, "refusal", events, finish_reason)
        if "MAX_TOKENS" in finish_reason:
            return LoopResult(None, "max_tokens", events)
        if cand is not None and getattr(cand, "content", None) is not None:
            contents.append(cand.content)
        calls = list(getattr(resp, "function_calls", None) or [])
        if not calls:
            if nudged:
                return LoopResult(None, "no_finish", events)
            nudged = True
            contents.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=f"Continue your task, then call {FINISH_TOOL} with your result.")],
                )
            )
            continue
        fn_parts: list[Any] = []
        finished: dict[str, Any] | None = None
        for c in calls:
            args = dict(getattr(c, "args", None) or {})
            if c.name == FINISH_TOOL:
                finished = args
                fn_parts.append(types.Part.from_function_response(name=c.name, response={"status": "received"}))
                continue
            content, is_error, ev = execute(c.name, args)
            events.append(ev)
            fn_parts.append(types.Part.from_function_response(name=c.name, response={"result": content, "is_error": is_error}))
        contents.append(types.Content(role="user", parts=fn_parts))
        if finished is not None:
            return LoopResult(finished, "finished", events)
    return LoopResult(None, "turn_limit", events)


def _gemini_structured_call(
    client, s: ModelSettings, agent: str, system: str, user: str, output_model
) -> tuple[Any | None, dict[str, Any], str | None]:
    from google.genai import types  # noqa: PLC0415

    raw_schema = output_model.model_json_schema() if hasattr(output_model, "model_json_schema") else None
    cleaned_schema = clean_schema_for_gemini(raw_schema) if isinstance(raw_schema, dict) else output_model
    config = types.GenerateContentConfig(
        system_instruction=system,
        response_mime_type="application/json",
        response_schema=cleaned_schema,
        max_output_tokens=min(s.max_tokens, 8192),
    )
    try:
        resp = call_with_backoff(
            lambda: client.models.generate_content(model=s.model, contents=user, config=config),
            max_attempts=s.retry_429_max_attempts,
            pace_delay_s=s.pace_delay_s,
        )
    except Exception as e:
        return (
            None,
            {
                "kind": "llm",
                "agent": agent,
                "model": s.model,
                "purpose": "route",
                "stop_reason": "api_error",
                "error": f"{type(e).__name__}: {str(e)[:300]}",
            },
            f"{type(e).__name__}",
        )
    ev = _gemini_llm_event(agent, s, resp, "route")
    stop = ev["stop_reason"] or ""
    if "SAFETY" in stop or "PROHIBITED" in stop:
        return None, ev, "refusal"
    if "MAX_TOKENS" in stop:
        return None, ev, "max_tokens"
    parsed = getattr(resp, "parsed", None)
    if parsed is None and getattr(resp, "text", None):
        try:
            parsed = output_model.model_validate_json(resp.text)
        except Exception as e:  # noqa: BLE001
            return None, ev, f"parse_error: {type(e).__name__}"
    return parsed, ev, None


def run_tool_loop(
    client,
    s: ModelSettings,
    agent: str,
    system: str,
    task: str,
    tool_specs: list[dict[str, Any]],
    finish_schema: dict[str, Any],
    execute: Callable[[str, dict[str, Any]], tuple[str, bool, dict[str, Any]]],
    max_turns: int = 12,
) -> LoopResult:
    """Specialist loop. execute(name, args) -> (content for the model, is_error, tool event)."""
    if is_gemini_model(s.model) and not hasattr(client, "messages"):
        return _run_gemini_tool_loop(client, s, agent, system, task, tool_specs, finish_schema, execute, max_turns=max_turns)
    tools = [api_tool(t) for t in tool_specs] + [
        {
            "name": FINISH_TOOL,
            "description": "Submit your final result for the Supervisor. Call this exactly once, when your work is done.",
            "input_schema": finish_schema,
        }
    ]
    messages: list[dict[str, Any]] = [{"role": "user", "content": task}]
    events: list[dict[str, Any]] = []
    nudged = False
    for _ in range(max_turns):
        try:
            resp = call_with_backoff(
                lambda: client.messages.create(
                    model=s.model,
                    max_tokens=s.max_tokens,
                    system=_system(system, s),
                    tools=tools,
                    messages=messages,
                    output_config={"effort": s.effort},
                ),
                max_attempts=s.retry_429_max_attempts,
                pace_delay_s=s.pace_delay_s,
            )
        except Exception as e:  # API errors end the agent's turn; the Supervisor sees an invalid / missing contract
            return LoopResult(None, "api_error", events, f"{type(e).__name__}: {str(e)[:300]}")
        events.append(llm_event(agent, s, resp, "react"))
        if resp.stop_reason == "refusal":
            return LoopResult(None, "refusal", events, str(getattr(resp, "stop_details", None)))
        if resp.stop_reason == "max_tokens":
            return LoopResult(None, "max_tokens", events)  # a truncated tool call is never executed
        calls = [b for b in resp.content if getattr(b, "type", None) == "tool_use"]
        messages.append({"role": "assistant", "content": resp.content})
        if not calls:
            if nudged:
                return LoopResult(None, "no_finish", events)
            nudged = True
            messages.append({"role": "user", "content": f"Continue your task, then call {FINISH_TOOL} with your result."})
            continue
        results, finished = [], None
        for c in calls:
            if c.name == FINISH_TOOL:
                finished = dict(c.input)
                results.append({"type": "tool_result", "tool_use_id": c.id, "content": "received"})
                continue
            content, is_error, ev = execute(c.name, dict(c.input))
            events.append(ev)
            results.append({"type": "tool_result", "tool_use_id": c.id, "content": content, "is_error": is_error})
        messages.append({"role": "user", "content": results})  # all results of one turn in a single message
        if finished is not None:
            return LoopResult(finished, "finished", events)
    return LoopResult(None, "turn_limit", events)


def structured_call(
    client, s: ModelSettings, agent: str, system: str, user: str, output_model
) -> tuple[Any | None, dict[str, Any], str | None]:
    """One structured decision. Returns (parsed model or None, llm event, error detail)."""
    if is_gemini_model(s.model) and not hasattr(client, "messages"):
        return _gemini_structured_call(client, s, agent, system, user, output_model)
    try:
        resp = call_with_backoff(
            lambda: client.messages.parse(
                model=s.model,
                max_tokens=s.max_tokens,
                system=_system(system, s),
                messages=[{"role": "user", "content": user}],
                output_format=output_model,
                output_config={"effort": s.effort},
            ),
            max_attempts=s.retry_429_max_attempts,
            pace_delay_s=s.pace_delay_s,
        )
    except Exception as e:
        return (
            None,
            {
                "kind": "llm",
                "agent": agent,
                "model": s.model,
                "purpose": "route",
                "stop_reason": "api_error",
                "error": f"{type(e).__name__}: {str(e)[:300]}",
            },
            f"{type(e).__name__}",
        )
    ev = llm_event(agent, s, resp, "route")
    if resp.stop_reason in ("refusal", "max_tokens"):
        return None, ev, resp.stop_reason
    return getattr(resp, "parsed_output", None), ev, None


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)  # sorted keys keep prompts byte-stable
