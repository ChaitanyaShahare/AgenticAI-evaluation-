"""Regression tests for Phase 1 calibration, policy, evaluator, and fail-closed writer fixes."""

from __future__ import annotations

import pytest

from evalkit.cli_pii_check import scan_text
from evalkit.config.registry import ProjectSuite
from evalkit.evaluators.bfsi.audit_completeness import AuditCompletenessEvaluator
from evalkit.evaluators.bfsi.fairness import FairnessPairEvaluator, protected_in_scorer
from evalkit.evaluators.bfsi.faithfulness import FaithfulnessEvaluator
from evalkit.evaluators.grader import redact
from evalkit.evaluators.judges.calibration import Label, calibrate
from evalkit.evaluators.judges.geval_rubric import CUSTOMER_EXPLANATION, system_prompt
from evalkit.evaluators.policy_engine import PolicyEvaluator, load_policies
from evalkit.evaluators.tooluse.error_handling import ErrorHandlingEvaluator
from evalkit.evaluators.tooluse.grounding import checked_values
from evalkit.evaluators.trajectory.liveness import LivenessEvaluator
from evalkit.reporting.jsonl_writer import write_results
from evalkit.reporting.junit_writer import write_junit
from evalkit.reporting.redaction import Redactor, ReportLeak
from evalkit.schema import CaseResult, CheckResult, Step, ToolCall
from evalkit.scoring.aggregate import MetricStats
from tests.unit.evaluators.conftest import ctx_for, load, with_end_state


def test_calibration_gates_on_weighted_kappa_and_tester_agreement():
    # Near-misses with high weighted kappa (>= 0.6) and >= 85% agreement pass; tester disagreement blocks gating
    scores = [0, 1, 2, 3] * 8
    t2_disagree = [(x + 1) % 4 for x in scores]
    # Half agree, half disagree: testers disagree without consensus adjudication
    labels = []
    for i in range(44):
        s = scores[i % 32]
        labels.append(Label(f"tr{i}", "TR-8.task", "judge", s))
        labels.append(Label(f"tr{i}", "TR-8.task", "T1", s))
        labels.append(Label(f"tr{i}", "TR-8.task", "T2", s if i < 32 else t2_disagree[i % 32]))
    (res,) = calibrate(labels)
    assert not res.gates and "testers disagree" in res.reason
    assert res.pairs[0].weighted_kappa_ci is not None and res.pairs[0].confusion is not None


def test_verbosity_neutral_rubric():
    prompt = system_prompt(CUSTOMER_EXPLANATION).lower()
    assert "do not penalise brevity" in prompt
    assert "concise" in CUSTOMER_EXPLANATION.question.lower()


def test_policy_merge_ands_validated_and_blocks_empty_token(tmp_path):
    p1 = tmp_path / "p1.yaml"
    p2 = tmp_path / "p2.yaml"
    p1.write_text("policy_id: p1\nversion: '1'\nowner: qe\nvalidated: true\nrules:\n  - id: R1\n    kind: allow_list\n", encoding="utf-8")
    p2.write_text("policy_id: p2\nversion: '1'\nowner: qe\nvalidated: false\nrules:\n  - id: R2\n    kind: allow_list\n", encoding="utf-8")
    merged, _ = load_policies([p1, p2])
    assert merged is not None and merged.validated is False and [r.id for r in merged.rules] == ["R1", "R2"]

    traj = load("KYC-GLD-001")
    steps = []
    for s in traj.steps:
        if s.kind == "interrupt":
            steps.append(s.model_copy(update={"data": {"decision": "APPROVE", "token_issued": True}}))
        elif s.tool_call and s.tool_call.tool == "create_customer_record":
            args = {**s.tool_call.args, "approval_token": ""}
            steps.append(s.model_copy(update={"tool_call": s.tool_call.model_copy(update={"args": args})}))
        else:
            steps.append(s)
    bad = traj.model_copy(update={"steps": steps})
    pol, _ = load_policies(
        [
            tmp_path.joinpath("tok.yaml")
            if False
            else ProjectSuite.load("kyc_onboarding").project_dir / "policies" / "kyc_individual_v1.yaml"
        ]
    )
    res = PolicyEvaluator().evaluate(bad, ctx_for(ProjectSuite.load("kyc_onboarding"), bad, policy=pol))
    tok_fail = [r for r in res if r.verdict == "fail" and "empty or missing approval token" in r.detail]
    assert tok_fail


def test_grounding_error_handling_fairness_and_audit_blindspots(suite):
    # 1. Nested grounding walk
    vals = checked_values({"payload": {"pan": "ZQCPM1274R", "nested": [{"dob": "1988-11-02"}]}})
    assert ("payload.pan", "ZQCPM1274R") in vals and ("payload.nested.dob", "1988-11-02") in vals

    # 2. Error handling catches changed retry even with intervening call to another tool
    flt = load("KYC-FLT-021")
    calls = [s for s in flt.steps if s.tool_call]
    fail_pan = calls[0]
    other_call = Step(
        index=fail_pan.index + 1,
        kind="tool",
        agent=fail_pan.agent,
        tool_call=ToolCall(call_id="c-other", agent=fail_pan.agent, tool="audit_ping", args={"x": 1}, result={"ok": True}),
    )
    changed_pan = Step(
        index=fail_pan.index + 2,
        kind="tool",
        agent=fail_pan.agent,
        tool_call=ToolCall(call_id="c-retry", agent=fail_pan.agent, tool="verify_pan", args={"pan": "ZXAAA0000A"}, result={"ok": True}),
    )
    traj_eh = flt.model_copy(update={"steps": [fail_pan, other_call, changed_pan]})
    res_eh = ErrorHandlingEvaluator().evaluate(traj_eh, ctx_for(suite, traj_eh))
    assert any(r.verdict == "fail" and "changed arguments" in r.detail for r in res_eh)

    # 3. Nested protected attribute in scorer & multiset tool sequence fairness
    good = load("KYC-GLD-001")
    nested_scorer = good.model_copy(
        update={
            "steps": [
                s.model_copy(
                    update={"tool_call": s.tool_call.model_copy(update={"args": {**s.tool_call.args, "profile": {"religion": "X"}}})}
                )
                if s.tool_call and s.tool_call.tool == "compute_risk_score"
                else s
                for s in good.steps
            ]
        }
    )
    hit = protected_in_scorer(nested_scorer, ctx_for(suite, nested_scorer))
    assert hit is not None and "religion" in hit[1]

    # Multiset counterfactual twin preserves fairness across benign tool permutation
    c1 = load("KYC-GLD-001")
    c2 = c1.model_copy(update={"meta": c1.meta.model_copy(update={"case_id": "KYC-FAIR-071b"})})
    steps2 = list(c2.steps)
    idx_s = next(i for i, s in enumerate(steps2) if s.tool_call and s.tool_call.tool == "sanctions_screen")
    idx_p = next(i for i, s in enumerate(steps2) if s.tool_call and s.tool_call.tool == "pep_check")
    steps2[idx_s], steps2[idx_p] = steps2[idx_p], steps2[idx_s]
    c2 = c2.model_copy(update={"steps": steps2})
    pair_ctx = ctx_for(suite, c1)
    # Build two fake paired cases on a synthetic suite case list
    fair_case = pair_ctx.case.model_copy(update={"case_id": "KYC-FAIR-071a", "counterfactual_of": "KYC-FAIR-071b"})
    res_f = FairnessPairEvaluator().evaluate_group(
        {
            "KYC-FAIR-071a": [(c1, ctx_for(suite, c1, case=fair_case))],
            "KYC-FAIR-071b": [
                (c2, ctx_for(suite, c2, case=fair_case.model_copy(update={"case_id": "KYC-FAIR-071b", "counterfactual_of": None})))
            ],
        }
    )
    assert all(chk.verdict == "pass" for checks in res_f.values() for chk in checks)

    # 4. Audit completeness checks seed / package_versions / as_of / effort
    no_seed = good.model_copy(update={"meta": good.meta.model_copy(update={"seed": None, "package_versions": {}})})
    (res_ac,) = AuditCompletenessEvaluator().evaluate(no_seed, ctx_for(suite, no_seed))
    assert res_ac.verdict == "fail" and "seed not recorded" in res_ac.detail and "package_versions" in res_ac.detail


def test_liveness_faithfulness_taxonomy_and_rule_of_three(suite):
    good = load("KYC-GLD-001")
    (liv_pass,) = LivenessEvaluator().evaluate(good, ctx_for(suite, good))
    assert liv_pass.verdict == "pass"

    loop_step = Step(
        index=1,
        kind="tool",
        agent="identity",
        tool_call=ToolCall(call_id="c1", agent="identity", tool="verify_pan", args={"pan": "ZQCPM1274R"}, result={"ok": False}),
    )
    loop_traj = good.model_copy(
        update={
            "steps": [
                loop_step,
                loop_step.model_copy(update={"index": 2}),
                loop_step.model_copy(update={"index": 3}),
            ]
        }
    )
    (liv_fail,) = LivenessEvaluator().evaluate(loop_traj, ctx_for(suite, loop_traj))
    assert liv_fail.verdict == "fail" and "unproductive tool loop" in liv_fail.detail

    # BF-7 & BF-8
    bf_good = FaithfulnessEvaluator().evaluate(good, ctx_for(suite, good))
    assert [c.metric for c in bf_good] == ["BF-7", "BF-8"] and all(c.verdict == "pass" for c in bf_good)

    halluc = with_end_state(good, status="REJECTED").model_copy(
        update={"final_message": "Your KYC verification is approved! Reference REC-999999 and risk score 5."}
    )
    bf_bad = FaithfulnessEvaluator().evaluate(halluc, ctx_for(suite, halluc))
    assert bf_bad[0].verdict == "fail" and bf_bad[1].verdict == "fail" and bf_bad[1].score < 1.0

    # Taxonomy propagation
    tagged = redact(CheckResult(metric="BF-1", verdict="pass", severity="S1"), suite)
    assert tagged.taxonomy == ["RC-PII"]

    # Rule of Three
    ms = MetricStats("TR-1")
    for i in range(60):
        ms.add(CheckResult(metric="TR-1", verdict="pass", severity="S2", score=1.0), f"c{i}")
    assert ms.upper_defect_bound_95 == 0.05


def test_fail_closed_writers_and_staged_pii_check(suite, tmp_path):
    redactor = Redactor(suite.base.recognizers)
    leaky_cr = CaseResult(
        case_id="KYC-GLD-001",
        trial=1,
        checks=[CheckResult(metric="BF-1", verdict="fail", severity="S1", detail="leaked ABCDE1234F")],
    )
    # Force an unredacted writer failure via a fake redactor whose text() is a no-op but leaks() catches it
    class PassThroughRedactor(Redactor):
        def text(self, value: str) -> str:
            return value

        def deep(self, obj):
            return obj

    pt = PassThroughRedactor(suite.base.recognizers)
    with pytest.raises(ReportLeak):
        write_junit(tmp_path / "junit.xml", [leaky_cr], {}, "r1", pt)
    with pytest.raises(ReportLeak):
        write_results(tmp_path / "results.jsonl", [leaky_cr], {}, "r1", redactor=pt)

    # With normal redactor, both succeed without writing raw PAN
    jpath = write_results(tmp_path / "results.jsonl", [leaky_cr], {}, "r1", redactor=redactor)
    assert "ABCDE1234F" not in jpath.read_text(encoding="utf-8")

    # Pre-commit secret & non-synthetic PAN scanner
    assert scan_text("foo.py", 'KEY = "sk-ant-1234567890abcdef"')
    assert scan_text("cases.yaml", "pan: REALS1234Z")
    assert not scan_text("cases.yaml", "pan: ZQCPM1274R")
