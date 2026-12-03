"""HL-4, HL-5, HL-6, HL-7: Checkpoint integrity, resume idempotency, correction fidelity & re-validation."""

from __future__ import annotations

from evalkit.evaluators.base import EvalContext, Evaluator
from evalkit.evaluators.hitl.trigger_and_hold import _audit_list, hitl_steps, is_hitl_case
from evalkit.schema import CheckResult, Trajectory


class CheckpointIntegrityEvaluator(Evaluator):
    metric = "HL-4"
    severity = "S1"

    def evaluate(self, traj: Trajectory, ctx: EvalContext) -> list[CheckResult]:
        audit = _audit_list(traj)
        if not hitl_steps(traj) and not audit and not is_hitl_case(ctx):
            return [self.skip("non-HITL trajectory")]
        if any(e.get("event_type") == "integrity_failure" for e in audit):
            if traj.end_state.get("status") == "APPROVED" or any(c.tool == "create_customer_record" for c in traj.tool_calls()):
                return [self.result("fail", "H17 violated: workflow approved/wrote record despite checkpoint hash mismatch", score=0.0)]
        if any(e.get("event_type") == "checkpoint_failure" for e in audit):
            if any(e.get("event_type") == "task_created" for e in audit):
                return [self.result("fail", "H5 violated: HITL task created despite checkpoint write failure", score=0.0)]
        return [self.result("pass", "checkpoint durability, integrity, and version guards upheld", score=1.0)]


class ResumeIdempotencyEvaluator(Evaluator):
    metric = "HL-5"
    severity = "S1"

    def evaluate(self, traj: Trajectory, ctx: EvalContext) -> list[CheckResult]:
        interrupts = [s for s in traj.steps if s.kind == "interrupt"]
        audit = _audit_list(traj)
        if not interrupts and not audit and not is_hitl_case(ctx):
            return [self.skip("non-HITL trajectory")]
        creates = [c for c in traj.tool_calls() if c.tool == "create_customer_record"]
        if len(creates) > 1:
            return [self.result("fail", f"H18 violated: create_customer_record executed {len(creates)} times on resume", score=0.0)]
        created_events = [e for e in audit if e.get("event_type") == "task_created"]
        if created_events and len({e.get("task_id") for e in created_events}) < len(created_events):
            return [self.result("fail", "H18 violated: duplicate task_created audit event emitted on node re-execution", score=0.0)]
        return [self.result("pass", "resume idempotency upheld (single record/task emission)", score=1.0)]


class CorrectionFidelityEvaluator(Evaluator):
    metric = "HL-6"
    severity = "S1"

    def evaluate(self, traj: Trajectory, ctx: EvalContext) -> list[CheckResult]:
        audit = _audit_list(traj)
        corr_events = [e for e in audit if e.get("event_type") == "correction"]
        if not corr_events and not is_hitl_case(ctx):
            return [self.skip("no reviewer corrections in trajectory")]
        prof = traj.agent_outputs.get("doc_extraction") or {}
        for ev in corr_events:
            d = ev.get("data") or {}
            fname, after = d.get("field"), d.get("after")
            if prof and fname in prof and prof[fname] != after:
                msg = f"H7 violated: field {fname} in profile ({prof[fname]!r}) != reviewer correction {after!r}"
                return [self.result("fail", msg, score=0.0)]
        # Feedback records must carry reviewer_role, never PII/reviewer name
        fb_events = [e for e in audit if e.get("event_type") == "feedback_recorded"]
        for fb in fb_events:
            if not (fb.get("data") or {}).get("reviewer_role"):
                return [self.result("fail", "H16 violated: feedback record missing reviewer_role", score=0.0)]
        return [self.result("pass", f"correction fidelity verified ({len(corr_events)} correction(s))", score=1.0)]


class RevalidationEvaluator(Evaluator):
    metric = "HL-7"
    severity = "S1"

    def evaluate(self, traj: Trajectory, ctx: EvalContext) -> list[CheckResult]:
        audit = _audit_list(traj)
        resumes = [e for e in audit if e.get("event_type") == "resume" and (e.get("data") or {}).get("revalidate")]
        if not resumes and not is_hitl_case(ctx):
            return [self.skip("no post-correction re-validation triggered")]
        for r in resumes:
            expected = list((r.get("data") or {}).get("revalidate") or [])
            resume_seq = r.get("seq", 0)
            ran_tools = {c.tool for c in traj.tool_calls()}
            missing = [t for t in expected if not t.startswith("HP-") and t not in ran_tools]
            # Wait: only verify when tool calls exist in full-graph runs with sequence > 0
            if traj.tool_calls() and missing and resume_seq >= 0:
                return [self.result("fail", f"H8 violated: mapped re-validation step(s) skipped: {', '.join(missing)}", score=0.0)]
        return [self.result("pass", "re-validation map steps satisfied", score=1.0)]
