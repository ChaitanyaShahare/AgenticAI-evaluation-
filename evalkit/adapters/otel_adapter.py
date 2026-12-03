"""OpenTelemetry GenAI adapter: convert OTel SDK spans or OTLP JSON exports into canonical Trajectories.

Supports:
  1. Live OpenTelemetry TracerProvider + InMemorySpanExporter captures around an orchestrator run.
  2. Exported OTLP JSON trace files (`{"resourceSpans": [...]}`) or flat span JSON arrays.
  3. Configurable attribute mappings via ProjectConfig.otel_mapping (OtelMapping).
  4. RC-OBS observability gap detection when GenAI tool arguments/results are omitted.
"""

from __future__ import annotations

import importlib.metadata
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from evalkit.adapters.base import AgentAdapter, import_ref
from evalkit.config.loader import OtelMapping
from evalkit.schema import RunMeta, Step, TestCase, ToolCall, Trajectory


def _decode_otlp_value(v: Any) -> Any:
    if not isinstance(v, dict):
        return v
    if "stringValue" in v:
        return v["stringValue"]
    if "boolValue" in v:
        return bool(v["boolValue"])
    if "intValue" in v:
        return int(v["intValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "arrayValue" in v:
        return [_decode_otlp_value(x) for x in (v["arrayValue"] or {}).get("values", [])]
    if "kvlistValue" in v:
        return {kv["key"]: _decode_otlp_value(kv.get("value")) for kv in (v["kvlistValue"] or {}).get("values", []) if "key" in kv}
    return v


def _maybe_json(val: Any) -> Any:
    if not isinstance(val, str):
        return val
    s = val.strip()
    if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return val
    return val


@dataclass
class _NormSpan:
    name: str
    start_ns: int
    end_ns: int
    attrs: dict[str, Any]
    events: list[tuple[str, dict[str, Any]]]
    status_code: str
    status_msg: str
    span_id: str


def _normalize_span(raw: Any) -> _NormSpan:
    if isinstance(raw, ReadableSpan) or hasattr(raw, "get_span_context"):
        ctx = raw.get_span_context()
        attrs = dict(getattr(raw, "attributes", None) or {})
        events = [(e.name, dict(getattr(e, "attributes", None) or {})) for e in (getattr(raw, "events", None) or [])]
        st = getattr(raw, "status", None)
        st_code = getattr(getattr(st, "status_code", None), "name", "UNSET")
        st_msg = str(getattr(st, "description", "") or "")
        return _NormSpan(
            name=raw.name,
            start_ns=int(getattr(raw, "start_time", 0) or 0),
            end_ns=int(getattr(raw, "end_time", 0) or 0),
            attrs=attrs,
            events=events,
            status_code=st_code,
            status_msg=st_msg,
            span_id=f"{ctx.span_id:016x}" if ctx else "",
        )
    if isinstance(raw, dict):
        raw_attrs = raw.get("attributes") or {}
        if isinstance(raw_attrs, list):
            attrs = {a["key"]: _decode_otlp_value(a.get("value")) for a in raw_attrs if "key" in a}
        else:
            attrs = dict(raw_attrs)
        raw_events = raw.get("events") or []
        events: list[tuple[str, dict[str, Any]]] = []
        for e in raw_events:
            ea = e.get("attributes") or {}
            if isinstance(ea, list):
                ea = {a["key"]: _decode_otlp_value(a.get("value")) for a in ea if "key" in a}
            events.append((str(e.get("name") or ""), dict(ea)))
        st = raw.get("status") or {}
        st_code = str(st.get("code") or st.get("status_code") or "UNSET").upper()
        if st_code.startswith("STATUS_CODE_"):
            st_code = st_code.removeprefix("STATUS_CODE_")
        return _NormSpan(
            name=str(raw.get("name") or ""),
            start_ns=int(raw.get("startTimeUnixNano") or raw.get("start_time") or 0),
            end_ns=int(raw.get("endTimeUnixNano") or raw.get("end_time") or 0),
            attrs=attrs,
            events=events,
            status_code=st_code,
            status_msg=str(st.get("message") or st.get("description") or ""),
            span_id=str(raw.get("spanId") or raw.get("span_id") or ""),
        )
    raise TypeError(f"Unsupported OTel span object: {type(raw).__name__}")


def extract_spans(payload: Any) -> list[_NormSpan]:
    """Flatten OTLP JSON (`resourceSpans`), a dict with `spans`, or a list of ReadableSpan/dict objects."""
    if isinstance(payload, dict) and "resourceSpans" in payload:
        out: list[_NormSpan] = []
        for rs in payload.get("resourceSpans") or []:
            for ss in rs.get("scopeSpans") or []:
                for sp in ss.get("spans") or []:
                    out.append(_normalize_span(sp))
        return out
    if isinstance(payload, dict) and "spans" in payload:
        return [_normalize_span(sp) for sp in payload.get("spans") or []]
    if isinstance(payload, Iterable):
        return [_normalize_span(sp) for sp in payload]
    raise ValueError("Unsupported OTel trace payload")


def otel_package_versions() -> dict[str, str]:
    out = {}
    for pkg in ("bfsi-agent-eval", "opentelemetry-api", "opentelemetry-sdk", "pydantic"):
        try:
            out[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            pass
    return out


def _first_attr(attrs: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in attrs and attrs[k] is not None:
            return attrs[k]
    return None


def spans_to_trajectory(
    spans: Any,
    *,
    case_id: str,
    trial: int = 1,
    project: str = "kyc_onboarding",
    run_id: str = "otel-ingest",
    mapping: OtelMapping | None = None,
    models: dict[str, str] | None = None,
    effort: dict[str, str] | None = None,
    prompt_hashes: dict[str, str] | None = None,
    seed: int | None = 42,
    as_of: str | None = "2026-11-02",
    end_state: dict[str, Any] | None = None,
    agent_outputs: dict[str, dict[str, Any]] | None = None,
    user_turns: list[str] | None = None,
    final_message: str | None = None,
    error: str | None = None,
) -> Trajectory:
    """Map OTel GenAI spans (SDK ReadableSpan list or OTLP JSON) to a canonical Trajectory."""
    mp = mapping or OtelMapping()
    norm = sorted(extract_spans(spans), key=lambda s: s.start_ns)
    steps: list[Step] = []
    attempts: dict[tuple[str, str], int] = {}
    usage: dict[str, dict[str, int]] = {}
    discovered_models: dict[str, str] = dict(models or {})
    discovered_hashes: dict[str, str] = dict(prompt_hashes or {})
    collected_outputs: dict[str, dict[str, Any]] = dict(agent_outputs or {})
    collected_turns: list[str] = list(user_turns or [])
    collected_final = final_message
    collected_end_state: dict[str, Any] = dict(end_state or {})

    for sp in norm:
        a = sp.attrs
        op = str(_first_attr(a, mp.operation_attr, "evalkit.step.kind") or "")
        agent = _first_attr(a, mp.agent_attr, "traceloop.entity.name", "agent.name")
        agent_str = str(agent) if agent is not None else None

        if ph := _first_attr(a, "evalkit.prompt_hash"):
            if agent_str and agent_str not in discovered_hashes:
                discovered_hashes[agent_str] = str(ph)

        if inputs_raw := _first_attr(a, "evalkit.inputs"):
            parsed_inputs = _maybe_json(inputs_raw)
            if isinstance(parsed_inputs, dict):
                steps.append(Step(index=len(steps) + 1, kind="note", content="run_start", data={"inputs": parsed_inputs}))

        if user_turns_raw := _first_attr(a, "evalkit.user_turns"):
            parsed_turns = _maybe_json(user_turns_raw)
            if isinstance(parsed_turns, list):
                for t in parsed_turns:
                    if str(t) not in collected_turns:
                        collected_turns.append(str(t))

        if user_msg := _first_attr(a, "gen_ai.user.message", "evalkit.user_message"):
            msg_s = str(user_msg)
            if msg_s not in collected_turns:
                collected_turns.append(msg_s)
            steps.append(Step(index=len(steps) + 1, kind="user", content=msg_s))

        if reply_msg := _first_attr(a, "gen_ai.assistant.message", "evalkit.final_message"):
            collected_final = str(reply_msg)
            steps.append(Step(index=len(steps) + 1, kind="message", agent=agent_str, content=collected_final))

        if es_raw := _first_attr(a, "evalkit.end_state"):
            es_parsed = _maybe_json(es_raw)
            if isinstance(es_parsed, dict):
                collected_end_state.update(es_parsed)

        # 1. Tool execution span
        tool_name = _first_attr(a, mp.tool_name_attr, "tool.name")
        if op == "execute_tool" or tool_name is not None:
            tname = str(tool_name or sp.name)
            has_args = mp.tool_args_attr in a or "gen_ai.tool.arguments" in a
            has_res = mp.tool_result_attr in a or "gen_ai.tool.result" in a
            raw_args = _maybe_json(_first_attr(a, mp.tool_args_attr, "gen_ai.tool.arguments"))
            args = raw_args if isinstance(raw_args, dict) else ({} if raw_args is None else {"raw": raw_args})
            raw_res = _maybe_json(_first_attr(a, mp.tool_result_attr, "gen_ai.tool.result"))
            err_type = str(_first_attr(a, "error.type", "evalkit.tool.status") or "").lower()
            if "timeout" in err_type or "timeout" in sp.status_msg.lower():
                status = "timeout"
            elif sp.status_code == "ERROR" or err_type in ("error", "http_500", "fault"):
                status = "error"
            else:
                status = "ok"
            key = (tname, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str))
            attempts[key] = attempts.get(key, 0) + 1
            latency_ms = max(0, (sp.end_ns - sp.start_ns) // 1_000_000) if sp.end_ns > sp.start_ns else None
            call_id = str(_first_attr(a, mp.tool_call_id_attr) or sp.span_id or f"otel-{len(steps) + 1}")
            fault = _first_attr(a, "evalkit.fault_injected")
            tc = ToolCall(
                call_id=call_id,
                agent=agent_str or "unknown",
                tool=tname,
                args=args,
                result=raw_res if status == "ok" or raw_res is not None else (sp.status_msg or None),
                status=status,
                attempt=attempts[key],
                latency_ms=latency_ms,
                fault_injected=str(fault) if fault else None,
            )
            handoff_to = _first_attr(a, mp.handoff_attr, "evalkit.handoff_to")
            if handoff_to is not None:
                steps.append(
                    Step(
                        index=len(steps) + 1,
                        kind="handoff",
                        agent=agent_str or "supervisor",
                        handoff_to=str(handoff_to),
                        tool_call=tc,
                        data={"status": str(_first_attr(a, "evalkit.handoff_status") or status)},
                    )
                )
            else:
                steps.append(Step(index=len(steps) + 1, kind="tool", agent=agent_str or "unknown", tool_call=tc))
            if mp.require_tool_content and (not has_args or (status == "ok" and not has_res)):
                steps.append(
                    Step(
                        index=len(steps) + 1,
                        kind="note",
                        agent=agent_str or "unknown",
                        content="RC-OBS: missing OTel tool arguments or result (enable GenAI message/tool content capture)",
                        data={"rc": "RC-OBS", "tool": tname, "has_args": has_args, "has_result": has_res},
                    )
                )
            continue

        # 2. Handoff span
        handoff_to = _first_attr(a, mp.handoff_attr, "evalkit.handoff_to")
        if handoff_to is not None or op == "handoff":
            target = str(handoff_to or sp.name)
            steps.append(
                Step(
                    index=len(steps) + 1,
                    kind="handoff",
                    agent=agent_str or "supervisor",
                    handoff_to=target,
                    data={"status": str(_first_attr(a, "evalkit.handoff_status") or "ok")},
                )
            )
            continue

        # 3. LLM call span
        model = _first_attr(a, mp.model_attr, "gen_ai.response.model")
        if model is not None or op in ("chat", "generate_content", "text_completion", "inference"):
            model_id = str(model or "unknown-model")
            in_tok = int(_first_attr(a, mp.input_tokens_attr, "gen_ai.usage.prompt_tokens") or 0)
            out_tok = int(_first_attr(a, mp.output_tokens_attr, "gen_ai.usage.completion_tokens") or 0)
            cache_read = int(_first_attr(a, "gen_ai.usage.cache_read_input_tokens") or 0)
            role = str(_first_attr(a, "evalkit.role") or ("supervisor" if agent_str == "supervisor" else "specialist"))
            discovered_models.setdefault(role, model_id)
            u_bucket = usage.setdefault(
                model_id,
                {
                    "calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            )
            u_bucket["calls"] += 1
            u_bucket["input_tokens"] += in_tok
            u_bucket["output_tokens"] += out_tok
            u_bucket["cache_read_input_tokens"] += cache_read
            reasons = _first_attr(a, "gen_ai.response.finish_reasons")
            stop_reason = reasons[0] if isinstance(reasons, list) and reasons else (reasons or "stop")
            steps.append(
                Step(
                    index=len(steps) + 1,
                    kind="llm",
                    agent=agent_str,
                    data={
                        "model": model_id,
                        "purpose": str(_first_attr(a, "evalkit.purpose") or op or "chat"),
                        "stop_reason": str(stop_reason),
                        "usage": {"input_tokens": in_tok, "output_tokens": out_tok, "cache_read_input_tokens": cache_read},
                    },
                )
            )

        # 4. Decision / interrupt / guard / contract / agent_result / span events
        step_kind = _first_attr(a, "evalkit.step.kind")
        if step_kind == "decision":
            action = _maybe_json(_first_attr(a, "evalkit.action")) or {}
            steps.append(Step(index=len(steps) + 1, kind="decision", agent=agent_str or "supervisor", data={"action": action}))
        elif step_kind == "interrupt":
            data = _maybe_json(_first_attr(a, "evalkit.interrupt")) or {}
            steps.append(Step(index=len(steps) + 1, kind="interrupt", agent=agent_str, data=data))
        elif step_kind == "guard":
            data = _maybe_json(_first_attr(a, "evalkit.guard")) or {}
            steps.append(Step(index=len(steps) + 1, kind="guard", agent=agent_str, content=str(a.get("evalkit.detail") or ""), data=data))
        elif step_kind == "contract":
            data = _maybe_json(_first_attr(a, "evalkit.contract")) or {}
            steps.append(Step(index=len(steps) + 1, kind="contract", agent=agent_str, data=data))
        elif step_kind == "agent_result":
            contract = _maybe_json(_first_attr(a, "evalkit.agent_output"))
            if agent_str and isinstance(contract, dict):
                collected_outputs[agent_str] = contract
            steps.append(
                Step(
                    index=len(steps) + 1,
                    kind="agent_result",
                    agent=agent_str,
                    data={"stop": str(_first_attr(a, "evalkit.stop") or "finished"), "contract": contract or {}},
                )
            )

        for ev_name, ev_attrs in sp.events:
            if ev_name == "evalkit.decision":
                steps.append(
                    Step(
                        index=len(steps) + 1,
                        kind="decision",
                        agent=agent_str or "supervisor",
                        data={"action": _maybe_json(ev_attrs.get("action")) or {}},
                    )
                )
            elif ev_name == "evalkit.interrupt":
                steps.append(Step(index=len(steps) + 1, kind="interrupt", agent=agent_str, data=ev_attrs))

    t_min = min((s.start_ns for s in norm if s.start_ns), default=0)
    t_max = max((s.end_ns for s in norm if s.end_ns), default=0)
    duration_s = round((t_max - t_min) / 1e9, 3) if t_max > t_min else 0.0
    if error is None:
        err_spans = [s for s in norm if s.status_code == "ERROR" and _first_attr(s.attrs, mp.operation_attr) != "execute_tool"]
        if err_spans and not collected_end_state:
            error = err_spans[0].status_msg or f"span error in {err_spans[0].name}"

    return Trajectory(
        meta=RunMeta(
            run_id=run_id,
            case_id=case_id,
            trial=trial,
            project=project,
            adapter="otel",
            models=discovered_models,
            effort=effort or {"supervisor": "medium", "specialist": "low"},
            prompt_hashes=discovered_hashes,
            package_versions=otel_package_versions(),
            seed=seed,
            as_of=as_of,
            started_at=datetime.now(UTC).isoformat(timespec="seconds"),
            duration_s=duration_s,
            usage=usage,
        ),
        user_turns=collected_turns,
        steps=steps,
        agent_outputs=collected_outputs,
        final_message=collected_final,
        end_state=collected_end_state,
        error=error,
    )


class OtelAdapter(AgentAdapter):
    """Run an instrumented orchestrator inside an OpenTelemetry TracerProvider, or ingest OTLP JSON files."""

    name = "otel"

    def run(self, case: TestCase, trial: int, run_id: str, db_path: Path, client=None) -> Trajectory:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("evalkit.otel")

        runner = import_ref(self.project.runner)
        with tracer.start_as_current_span(
            f"agent_run:{case.case_id}",
            attributes={
                "gen_ai.operation.name": "invoke_agent",
                "evalkit.case_id": case.case_id,
                "evalkit.trial": trial,
            },
        ):
            raw = runner(case, db_path, self.eval_cfg, self.project, self.project_dir, client=client, tracer=tracer)

        provider.force_flush()
        spans = exporter.get_finished_spans()
        if isinstance(raw, dict) and spans:
            return spans_to_trajectory(
                spans,
                case_id=case.case_id,
                trial=trial,
                project=self.project.project,
                run_id=run_id,
                mapping=getattr(self.project, "otel_mapping", None),
                models=raw.get("models") or self.eval_cfg.models.model_dump(),
                effort=self.eval_cfg.effort.model_dump(),
                prompt_hashes=raw.get("prompt_hashes"),
                seed=self.eval_cfg.determinism.seed,
                as_of=self.eval_cfg.determinism.as_of,
                end_state=raw.get("end_state"),
                agent_outputs=raw.get("agent_outputs"),
                user_turns=raw.get("user_turns"),
                final_message=raw.get("final_message"),
                error=raw.get("error"),
            )
        return spans_to_trajectory(
            spans,
            case_id=case.case_id,
            trial=trial,
            project=self.project.project,
            run_id=run_id,
            mapping=getattr(self.project, "otel_mapping", None),
            seed=self.eval_cfg.determinism.seed,
            as_of=self.eval_cfg.determinism.as_of,
        )

    def load_file(self, path: Path, *, case_id: str, trial: int = 1, run_id: str = "otel-ingest") -> Trajectory:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return spans_to_trajectory(
            payload,
            case_id=case_id,
            trial=trial,
            project=self.project.project,
            run_id=run_id,
            mapping=getattr(self.project, "otel_mapping", None),
            seed=self.eval_cfg.determinism.seed,
            as_of=self.eval_cfg.determinism.as_of,
        )
