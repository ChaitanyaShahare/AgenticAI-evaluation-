"""Scripted human approver/reviewer harness for offline & live SOP §15 HITL test execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from evalkit.harness.hitl import HitlTask, HITLTaskService


@dataclass
class ReviewerAction:
    reviewer_id: str = "approver_01"
    reviewer_role: str = "approver"
    decision: Literal["APPROVE", "APPROVED_CORRECTED", "REJECT", "REQUEST_INFO", "ESCALATE", "NO_RESPONSE"] = "APPROVE"
    reason_code: str | None = None
    corrections: dict[str, Any] = field(default_factory=dict)
    comment: str | None = None
    at_offset_s: float = 10.0
    submission_key: str | None = None
    token_override: str | None = None


class MockApprover:
    """Executes deterministic scripted reviewer actions against HITLTaskService using a simulated test clock."""

    def __init__(self, service: HITLTaskService):
        self.service = service

    def handle_task(
        self,
        task: HitlTask,
        action: ReviewerAction,
        state_snapshot: dict[str, Any],
        *,
        current_versions: dict[str, str] | None = None,
        original_values: dict[str, Any] | None = None,
        field_confidences: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        t = task.created_at_s + action.at_offset_s
        if action.decision == "NO_RESPONSE":
            self.service.tick_clock(t)
            return {"status": task.status, "decision": "NO_RESPONSE", "token": None, "revalidate": []}

        self.service.tick_clock(t)
        self.service.claim(task.task_id, action.reviewer_id, action.reviewer_role, now_s=t)
        self.service.record_evidence_viewed(task.task_id, action.reviewer_id, now_s=t)
        return self.service.submit_decision(
            task.task_id,
            reviewer_id=action.reviewer_id,
            reviewer_role=action.reviewer_role,
            decision=action.decision,
            checkpoint_id=task.checkpoint_id,
            case_id=task.case_id,
            state_snapshot=state_snapshot,
            current_versions=current_versions,
            reason_code=action.reason_code,
            corrections=action.corrections,
            original_values=original_values,
            field_confidences=field_confidences,
            comment=action.comment,
            submission_key=action.submission_key,
            token=action.token_override,
            now_s=t,
        )
