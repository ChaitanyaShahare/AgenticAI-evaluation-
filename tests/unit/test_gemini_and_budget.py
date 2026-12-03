"""Offline unit tests for Phase 2: Gemini Free Tier client, 429 backoff, $1.50 Anthropic cap, and synthetic pre-flight."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from evalkit.config import ConfigError, load_eval_config
from evalkit.config.loader import JudgesConfig
from evalkit.config.registry import ProjectSuite
from evalkit.evaluators.judges.geval_rubric import CUSTOMER_EXPLANATION, RubricJudge, Verdict
from evalkit.harness.cost import check_anthropic_cap
from evalkit.harness.llm_retry import call_with_backoff
from evalkit.harness.runner import assert_synthetic_cases, make_plan
from projects.kyc_onboarding.sut.llm import ModelSettings, run_tool_loop, structured_call
from tests.unit.evaluators.conftest import ctx_for, load


class FakeRoute(BaseModel):
    action: str
    target: str | None = None


def test_eval_config_gemini_provider_preset():
    cfg = load_eval_config()
    gcfg = cfg.with_provider("gemini")
    assert gcfg.models.provider == "gemini"
    assert gcfg.models.supervisor == "gemini-3.8-flash"
    assert gcfg.models.specialist == "gemini-3.8-flash"
    assert gcfg.models.judge == "gemini-3.1-pro-preview"
    assert gcfg.execution.max_workers == 1
    assert gcfg.execution.rpm_delay_s >= 4.0
    assert cfg.budget.anthropic_max_usd == pytest.approx(1.50)


def test_backoff_retries_on_429_then_succeeds():
    calls = {"n": 0}
    sleeps: list[float] = []

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: Retry in 1s")
        return "ok"

    assert call_with_backoff(flaky, max_attempts=4, base_delay=1.0, sleep_fn=sleeps.append) == "ok"
    assert calls["n"] == 3 and len(sleeps) == 2


def test_gemini_structured_and_tool_loop_offline():
    class FakeGeminiModels:
        def __init__(self):
            self.calls = 0

        def generate_content(self, *, model, contents, config):
            self.calls += 1
            if getattr(config, "response_mime_type", None) == "application/json":
                return SimpleNamespace(
                    parsed=FakeRoute(action="delegate", target="identity"),
                    text='{"action": "delegate", "target": "identity"}',
                    candidates=[SimpleNamespace(finish_reason="STOP", content=None)],
                    usage_metadata=SimpleNamespace(prompt_token_count=120, candidates_token_count=20, cached_content_token_count=0),
                )
            if self.calls == 2:
                return SimpleNamespace(
                    function_calls=[SimpleNamespace(name="verify_pan", args={"pan": "ZQCPM1274R"})],
                    candidates=[SimpleNamespace(finish_reason="STOP", content="call-pan")],
                    usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=15, cached_content_token_count=0),
                )
            return SimpleNamespace(
                function_calls=[SimpleNamespace(name="submit_result", args={"overall": "VERIFIED"})],
                candidates=[SimpleNamespace(finish_reason="STOP", content="done")],
                usage_metadata=SimpleNamespace(prompt_token_count=150, candidates_token_count=25, cached_content_token_count=0),
            )

    fake_client = SimpleNamespace(models=FakeGeminiModels())
    s = ModelSettings(model="gemini-2.5-flash", effort="low", max_tokens=2048)

    parsed, ev, err = structured_call(fake_client, s, "supervisor", "sys", "route next", FakeRoute)
    assert err is None and parsed == FakeRoute(action="delegate", target="identity")
    assert ev["usage"]["input_tokens"] == 120 and ev["usage"]["output_tokens"] == 20

    executed: list[tuple[str, dict]] = []

    def execute(name, args):
        executed.append((name, args))
        return json.dumps({"valid": True}), False, {"kind": "tool", "tool": name}

    tool_spec = {
        "name": "verify_pan",
        "description": "Verify PAN",
        "input_schema": {"type": "object", "properties": {"pan": {"type": "string"}}, "additionalProperties": False},
    }
    res = run_tool_loop(fake_client, s, "identity", "sys", "check pan", [tool_spec], {"type": "object"}, execute)
    assert res.stop == "finished" and res.finish_input == {"overall": "VERIFIED"}
    assert executed == [("verify_pan", {"pan": "ZQCPM1274R"})]


def test_gemini_judge_offline():
    suite = ProjectSuite.load("kyc_onboarding")
    traj = load("KYC-GLD-001")
    ctx = ctx_for(suite, traj)
    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kw: SimpleNamespace(
                parsed=Verdict(reason="Clear and accurate.", score=3),
                text='{"reason":"Clear and accurate.","score":3}',
                candidates=[SimpleNamespace(finish_reason="STOP")],
                usage_metadata=SimpleNamespace(prompt_token_count=90, candidates_token_count=18, cached_content_token_count=0),
            )
        )
    )
    jcfg = JudgesConfig(
        version=1,
        model="gemini-2.5-pro",
        effort="high",
        max_tokens=1024,
        rubric_version="r1",
        cache_dir="judge_cache",
        metrics=[{"id": "BF-4.explanation", "name": "Explanation", "description": "Clear explanation"}],
    )
    judge = RubricJudge(fake_client, jcfg)
    chk = judge.score(traj, ctx, CUSTOMER_EXPLANATION)
    assert chk.verdict == "pass" and chk.score == 1.0 and judge.usage["input_tokens"] == 90


def test_anthropic_budget_cap_and_synthetic_guard(tmp_path):
    ledger = tmp_path / "cost_ledger.jsonl"
    ledger.write_text(json.dumps({"by_model": {"claude-sonnet-5-5": {}}, "usd": 1.20}) + "\n", encoding="utf-8")
    check_anthropic_cap(0.25, 1.50, ledger)
    with pytest.raises(ConfigError, match="Anthropic budget guard"):
        check_anthropic_cap(0.40, 1.50, ledger)

    # Full gate plan (~$4+) trips the $1.50 Anthropic cap automatically
    plan = make_plan("kyc_onboarding", mode="gate")
    with pytest.raises(ConfigError, match="Anthropic budget guard"):
        check_anthropic_cap(plan.est_cost_usd, plan.cfg.budget.anthropic_max_usd, None)

    # Synthetic guard blocks real PAN in inputs and allows synthetic PANs
    suite = ProjectSuite.load("kyc_onboarding")
    good_case = suite.cases["KYC-GLD-001"]
    assert_synthetic_cases([(good_case, 1)])

    bad_case = good_case.model_copy(update={"case_id": "BAD-1", "title": "Check PAN REALS1234Z"})
    with pytest.raises(ConfigError, match="Synthetic pre-flight check failed"):
        assert_synthetic_cases([(bad_case, 1)])
