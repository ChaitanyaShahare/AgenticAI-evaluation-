"""Unit and parity tests for evalkit.adapters.otel_adapter."""

from __future__ import annotations

import json

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from evalkit.adapters.otel_adapter import OtelAdapter, spans_to_trajectory
from evalkit.cli import main as cli_main
from evalkit.config.loader import OtelMapping, load_eval_config, load_project_config
from evalkit.config.registry import ProjectSuite
from evalkit.evaluators.bfsi.audit_completeness import AuditCompletenessEvaluator
from evalkit.evaluators.grader import grade
from tests.unit.evaluators.conftest import load


def _emit_spans_from_trajectory(traj):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test.kyc")

    with tracer.start_as_current_span(
        "kyc_session",
        attributes={
            "gen_ai.operation.name": "invoke_agent",
            "evalkit.end_state": json.dumps(traj.end_state),
            "evalkit.final_message": traj.final_message or "",
            "evalkit.user_turns": json.dumps(traj.user_turns),
        },
    ):
        for s in traj.steps:
            attrs = {"gen_ai.agent.name": s.agent or "supervisor"}
            if s.agent and s.agent in traj.meta.prompt_hashes:
                attrs["evalkit.prompt_hash"] = traj.meta.prompt_hashes[s.agent]
            if s.tool_call:
                c = s.tool_call
                attrs.update(
                    {
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.tool.name": c.tool,
                        "gen_ai.tool.call.id": c.call_id,
                        "gen_ai.tool.call.arguments": json.dumps(c.args),
                        "gen_ai.tool.call.result": json.dumps(c.result),
                    }
                )
            elif s.kind == "llm":
                u = s.data.get("usage") or {}
                attrs.update(
                    {
                        "gen_ai.operation.name": "chat",
                        "gen_ai.request.model": s.data.get("model") or "claude-sonnet-5-5",
                        "gen_ai.usage.input_tokens": int(u.get("input_tokens") or 0),
                        "gen_ai.usage.output_tokens": int(u.get("output_tokens") or 0),
                        "evalkit.purpose": s.data.get("purpose") or "react",
                    }
                )
            elif s.kind == "handoff" and s.handoff_to:
                attrs.update({"gen_ai.operation.name": "handoff", "gen_ai.agent.handoff_to": s.handoff_to})
            elif s.kind == "decision":
                attrs.update({"evalkit.step.kind": "decision", "evalkit.action": json.dumps(s.data.get("action") or {})})
            elif s.kind == "interrupt":
                attrs.update({"evalkit.step.kind": "interrupt", "evalkit.interrupt": json.dumps(s.data)})
            elif s.kind == "agent_result":
                attrs.update(
                    {
                        "evalkit.step.kind": "agent_result",
                        "evalkit.agent_output": json.dumps(s.data.get("contract") or {}),
                        "evalkit.stop": s.data.get("stop") or "finished",
                    }
                )
            elif s.kind == "user":
                attrs.update({"evalkit.user_message": s.content or ""})
            elif s.kind == "note" and s.content == "run_start" and s.data.get("inputs"):
                attrs.update({"evalkit.inputs": json.dumps(s.data["inputs"])})
            else:
                continue
            with tracer.start_as_current_span(f"{s.kind}:{s.agent or 'sys'}", attributes=attrs):
                pass
    provider.force_flush()
    return exporter.get_finished_spans()


def test_otel_parity_with_langgraph_golden():
    golden = load("KYC-GLD-001")
    spans = _emit_spans_from_trajectory(golden)
    otel_traj = spans_to_trajectory(spans, case_id="KYC-GLD-001", trial=1)

    assert otel_traj.meta.adapter == "otel"
    assert otel_traj.tool_sequence() == golden.tool_sequence()
    assert otel_traj.handoffs() == golden.handoffs()
    assert otel_traj.end_state == golden.end_state
    assert otel_traj.agent_outputs == golden.agent_outputs
    assert set(otel_traj.meta.prompt_hashes) == set(golden.meta.prompt_hashes)

    suite = ProjectSuite.load("kyc_onboarding")
    graded = grade(suite, [otel_traj])
    bad = [(c.metric, c.agent, c.rule, c.detail) for c in graded.results[0].checks if c.verdict in ("fail", "error")]
    assert bad == []
    assert graded.results[0].passed is True


def test_otel_otlp_json_ingest_and_custom_mapping(tmp_path):
    otlp_doc = {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "name": "verify_pan",
                                "spanId": "sp1",
                                "startTimeUnixNano": "1000000000",
                                "endTimeUnixNano": "1050000000",
                                "attributes": [
                                    {"key": "custom.op", "value": {"stringValue": "execute_tool"}},
                                    {"key": "custom.agent", "value": {"stringValue": "identity"}},
                                    {"key": "custom.tool", "value": {"stringValue": "verify_pan"}},
                                    {"key": "custom.args", "value": {"stringValue": '{"pan": "ZQCPM1274R"}'}},
                                    {"key": "custom.result", "value": {"stringValue": '{"valid": true}'}},
                                ],
                                "status": {"code": "OK"},
                            }
                        ]
                    }
                ]
            }
        ]
    }
    mapping = OtelMapping(
        operation_attr="custom.op",
        agent_attr="custom.agent",
        tool_name_attr="custom.tool",
        tool_args_attr="custom.args",
        tool_result_attr="custom.result",
    )
    traj = spans_to_trajectory(otlp_doc, case_id="KYC-GLD-001", mapping=mapping)
    tc = traj.tool_calls()[0]
    assert tc.agent == "identity" and tc.tool == "verify_pan" and tc.args == {"pan": "ZQCPM1274R"} and tc.latency_ms == 50

    # CLI ingestion end-to-end
    pdir = suite_dir = load_eval_config()  # noqa: F841
    trace_file = tmp_path / "trace.json"
    out_traj = tmp_path / "out_traj.json"
    trace_file.write_text(
        json.dumps(
            {
                "spans": [
                    {
                        "name": "verify_pan",
                        "start_time": 1000,
                        "end_time": 2000,
                        "attributes": {
                            "gen_ai.operation.name": "execute_tool",
                            "gen_ai.agent.name": "identity",
                            "gen_ai.tool.name": "verify_pan",
                            "gen_ai.tool.call.arguments": '{"pan": "ZQCPM1274R"}',
                            "gen_ai.tool.call.result": '{"valid": true}',
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["ingest-otel", str(trace_file), "--case", "KYC-GLD-001", "--out", str(out_traj)]) == 0
    assert out_traj.is_file()


def test_otel_missing_tool_content_flags_rc_obs():
    suite = ProjectSuite.load("kyc_onboarding")
    payload = {
        "spans": [
            {
                "name": "verify_pan",
                "start_time": 1000,
                "end_time": 2000,
                "attributes": {
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.agent.name": "identity",
                    "gen_ai.tool.name": "verify_pan",
                },
            }
        ]
    }
    traj = spans_to_trajectory(payload, case_id="KYC-GLD-001", models={"supervisor": "gemini-2.5-flash"})
    notes = [s for s in traj.steps if s.kind == "note" and "RC-OBS" in (s.content or "")]
    assert notes
    (ac,) = AuditCompletenessEvaluator().evaluate(traj, suite.context(suite.cases["KYC-GLD-001"]))
    assert ac.verdict == "fail" and "result not recorded" in ac.detail


def test_otel_adapter_class_load_file(tmp_path):
    pdir = suite_root = ProjectSuite.load("kyc_onboarding").project_dir  # noqa: F841
    pcfg = load_project_config(pdir / "project.yaml")
    ecfg = load_eval_config()
    adapter = OtelAdapter(pcfg, pdir, ecfg)
    p = tmp_path / "t.json"
    p.write_text('{"spans": []}', encoding="utf-8")
    t = adapter.load_file(p, case_id="KYC-GLD-001")
    assert t.meta.adapter == "otel" and t.meta.case_id == "KYC-GLD-001"
