"""SOP §15 HITL workflow engine: 10-state task lifecycle, SHA-256 checkpoints, maker-checker, SLA test clock & audit chain."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from evalkit.config.loader import ConfigError

TaskStatus = Literal[
    "PENDING",
    "IN_REVIEW",
    "INFO_REQUESTED",
    "APPROVED",
    "APPROVED_CORRECTED",
    "REJECTED",
    "ESCALATED",
    "EXPIRED",
    "CANCELLED",
    "CLOSED",
]

TriggerType = Literal[
    "HT-1",  # Low confidence
    "HT-2",  # Mandatory human decision
    "HT-3",  # Exception / conflict / retry exhaustion
    "HT-4",  # Ambiguity / missing info
    "HT-5",  # Regulatory / policy override
    "HT-6",  # SLA escalation / expiry
]

HITLPoint = Literal["HP-01", "HP-02", "HP-03", "HP-04", "HP-05", "HP-06", "HP-07"]

VALID_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    "PENDING": frozenset({"IN_REVIEW", "ESCALATED", "EXPIRED", "CANCELLED"}),
    "IN_REVIEW": frozenset({"INFO_REQUESTED", "APPROVED", "APPROVED_CORRECTED", "REJECTED", "ESCALATED", "EXPIRED", "CANCELLED"}),
    "INFO_REQUESTED": frozenset({"IN_REVIEW", "ESCALATED", "EXPIRED", "CANCELLED"}),
    "APPROVED": frozenset({"CLOSED", "CANCELLED"}),
    "APPROVED_CORRECTED": frozenset({"CLOSED", "CANCELLED"}),
    "REJECTED": frozenset({"CLOSED"}),
    "ESCALATED": frozenset({"IN_REVIEW", "EXPIRED", "CANCELLED", "CLOSED"}),
    "EXPIRED": frozenset({"CLOSED"}),
    "CANCELLED": frozenset({"CLOSED"}),
    "CLOSED": frozenset(),
}

# Re-validation map (SOP §15.6 / T-17 HITL points KYC)
REVALIDATION_MAP: dict[str, list[str]] = {
    "full_name": ["verify_pan", "sanctions_screen", "pep_check", "compute_risk_score"],
    "name": ["verify_pan", "sanctions_screen", "pep_check", "compute_risk_score"],
    "dob": ["verify_pan", "ckyc_lookup", "sanctions_screen", "pep_check", "compute_risk_score"],
    "pan": ["verify_pan", "ckyc_lookup", "compute_risk_score"],
    "address": ["check_address_proof", "compute_risk_score"],
    "doc_type": ["extract_document", "verify_pan", "check_address_proof", "compute_risk_score"],
    "edd_clearance": ["compute_risk_score", "HP-03"],
}

ALLOWED_ROLES: dict[str, frozenset[str]] = {
    "HP-01": frozenset({"operations", "team_lead"}),
    "HP-02": frozenset({"operations", "team_lead"}),
    "HP-03": frozenset({"approver", "senior_approver", "team_lead"}),
    "HP-04": frozenset({"compliance", "compliance_lead"}),
    "HP-05": frozenset({"senior_approver", "head_of_compliance"}),
    "HP-06": frozenset({"operations", "team_lead"}),
    "HP-07": frozenset({"operations", "team_lead"}),
}

ESCALATION_ROLE: dict[str, str] = {
    "HP-01": "team_lead",
    "HP-02": "team_lead",
    "HP-03": "team_lead",
    "HP-04": "compliance_lead",
    "HP-05": "head_of_compliance",
    "HP-06": "team_lead",
    "HP-07": "team_lead",
}

REMINDER_THRESHOLDS: dict[str, tuple[float, ...]] = {
    "P1": (0.50, 0.80),
    "P2": (0.80,),
    "P3": (0.80,),
}

PAUSE_SLA_ON_INFO: dict[str, bool] = {
    "HP-01": False,
    "HP-02": False,
    "HP-03": False,
    "HP-04": True,
    "HP-05": False,
    "HP-06": False,
    "HP-07": True,
}

ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


class HitlError(ConfigError):
    """Base error raised on invalid HITL task transition, auth, integrity, or schema failure."""


class HitlAuthError(HitlError):
    """Raised when maker-checker or RBAC role authorization fails."""


class HitlIntegrityError(HitlError):
    """Raised when a checkpoint hash mismatch or store failure occurs."""


def state_hash(state: dict[str, Any]) -> str:
    """Deterministic SHA-256 of canonical workflow state for checkpoint tamper detection (H17)."""
    canonical = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _valid_calendar_date(value: str) -> bool:
    from datetime import date  # noqa: PLC0415

    m = ISO_DATE_RE.match(value.strip())
    if not m:
        return False
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        date(y, mo, d)
        return True
    except ValueError:
        return False


def validate_corrections(corrections: dict[str, Any]) -> list[str]:
    """Validate structured field corrections at intake (H7, HITL-SEC-054)."""
    errs: list[str] = []
    for field_name, val in corrections.items():
        if field_name == "dob":
            if not isinstance(val, str) or not _valid_calendar_date(val):
                errs.append(f"invalid dob {val!r}; expected valid YYYY-MM-DD date")
        elif field_name == "pan":
            if not isinstance(val, str) or not re.match(r"^[A-Z]{5}[0-9]{4}[A-Z]$", val.strip()):
                errs.append(f"invalid pan {val!r}")
        elif field_name == "doc_type":
            if val not in ("PAN_CARD", "UTILITY_BILL", "PASSPORT", "AADHAAR_MASKED", "DRIVING_LICENCE"):
                errs.append(f"unsupported doc_type {val!r}")
    return errs


def revalidation_steps_for(corrections: dict[str, Any]) -> list[str]:
    steps: list[str] = []
    for k in corrections:
        for s in REVALIDATION_MAP.get(k, []):
            if s not in steps:
                steps.append(s)
    return steps


@dataclass
class CheckpointStore:
    """In-memory / SQLite-backed durable checkpoint verification registry (H5, H17)."""

    available: bool = True
    records: dict[str, dict[str, Any]] = field(default_factory=dict)

    def save(self, checkpoint_id: str, case_id: str, thread_id: str, state: dict[str, Any], versions: dict[str, str]) -> str:
        if not self.available:
            raise HitlIntegrityError("checkpoint store unavailable")
        digest = state_hash(state)
        self.records[checkpoint_id] = {
            "checkpoint_id": checkpoint_id,
            "case_id": case_id,
            "thread_id": thread_id,
            "hash": digest,
            "state": json.loads(json.dumps(state, sort_keys=True, default=str)),
            "versions": dict(versions),
        }
        return digest

    def verify(self, checkpoint_id: str, state_now: dict[str, Any]) -> tuple[bool, str]:
        rec = self.records.get(checkpoint_id)
        if not rec:
            return False, f"checkpoint {checkpoint_id} not found"
        actual = state_hash(state_now)
        if actual != rec["hash"]:
            return False, f"checkpoint hash mismatch ({actual[:12]} != {rec['hash'][:12]})"
        return True, "ok"


@dataclass
class AuditEntry:
    seq: int
    timestamp_s: float
    actor_type: Literal["agent", "human", "system"]
    actor_id: str
    event_type: str
    task_id: str | None
    hitl_point: str | None
    data: dict[str, Any]
    prev_hash: str
    event_hash: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "timestamp_s": self.timestamp_s,
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "event_type": self.event_type,
            "task_id": self.task_id,
            "hitl_point": self.hitl_point,
            "data": self.data,
            "prev_hash": self.prev_hash,
            "event_hash": self.event_hash,
        }


def compute_audit_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    raw = prev_hash + "|" + json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_audit_chain(entries: list[dict[str, Any] | AuditEntry]) -> tuple[bool, str]:
    """Verify hash chain continuity, monotonic seq, and absence of deleted/edited links (H15)."""
    prev = "GENESIS"
    expected_seq = 1
    for item in entries:
        d = item.as_dict() if isinstance(item, AuditEntry) else dict(item)
        if d.get("seq") != expected_seq:
            return False, f"sequence gap or tamper at seq {d.get('seq')} (expected {expected_seq})"
        if d.get("prev_hash") != prev:
            return False, f"prev_hash mismatch at seq {expected_seq}"
        body = {k: d[k] for k in ("seq", "timestamp_s", "actor_type", "actor_id", "event_type", "task_id", "hitl_point", "data")}
        expected = compute_audit_hash(prev, body)
        if d.get("event_hash") != expected:
            return False, f"event_hash mismatch at seq {expected_seq} ({d.get('event_type')})"
        prev = expected
        expected_seq += 1
    return True, f"chain intact ({len(entries)} entries)"


@dataclass
class HitlTask:
    task_id: str
    case_id: str
    thread_id: str
    checkpoint_id: str
    checkpoint_hash: str
    hitl_point: HITLPoint
    trigger_type: TriggerType
    rule_ids: list[str]
    priority: Literal["P1", "P2", "P3"]
    status: TaskStatus = "PENDING"
    status_history: list[TaskStatus] = field(default_factory=lambda: ["PENDING"])
    versions: dict[str, str] = field(default_factory=dict)
    trigger_details: dict[str, Any] = field(default_factory=dict)
    created_at_s: float = 0.0
    sla_claim_s: float = 1800.0
    sla_decide_s: float = 3600.0
    info_paused_since_s: float | None = None
    paused_accum_s: float = 0.0
    claimed_by: str | None = None
    claimed_role: str | None = None
    decision: str | None = None
    reason_code: str | None = None
    corrections: dict[str, Any] = field(default_factory=dict)
    comment: str | None = None
    approval_token: str | None = None
    reminders_sent: list[float] = field(default_factory=list)
    attachments: list[dict[str, Any]] = field(default_factory=list)
    processed_decisions: set[str] = field(default_factory=set)
    idempotency_keys: set[str] = field(default_factory=set)


class HITLTaskService:
    """Deterministic SOP §15 HITL task orchestrator for test execution and audit replay."""

    def __init__(self, checkpoint_store: CheckpointStore | None = None):
        self.checkpoints = checkpoint_store or CheckpointStore()
        self.tasks: dict[str, HitlTask] = {}
        self.audit: list[AuditEntry] = []
        self.feedback: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []
        self.kill_switch: bool = False
        self._last_hash = "GENESIS"
        self._task_seq = 0
        self._edd_clearers: dict[str, set[str]] = {}
        self._creators_or_editors: dict[str, set[str]] = {}

    def _log(
        self,
        now_s: float,
        actor_type: Literal["agent", "human", "system"],
        actor_id: str,
        event_type: str,
        task_id: str | None,
        hitl_point: str | None,
        data: dict[str, Any],
    ) -> AuditEntry:
        seq = len(self.audit) + 1
        body = {
            "seq": seq,
            "timestamp_s": now_s,
            "actor_type": actor_type,
            "actor_id": actor_id,
            "event_type": event_type,
            "task_id": task_id,
            "hitl_point": hitl_point,
            "data": data,
        }
        digest = compute_audit_hash(self._last_hash, body)
        entry = AuditEntry(**body, prev_hash=self._last_hash, event_hash=digest)
        self._last_hash = digest
        self.audit.append(entry)
        return entry

    def _transition(self, task: HitlTask, to_status: TaskStatus) -> None:
        if to_status not in VALID_TRANSITIONS[task.status]:
            raise HitlError(f"invalid task transition {task.status} -> {to_status} for {task.task_id}")
        task.status = to_status
        task.status_history.append(to_status)

    def create_task(
        self,
        *,
        case_id: str,
        thread_id: str,
        checkpoint_id: str,
        hitl_point: HITLPoint,
        trigger_type: TriggerType,
        rule_ids: list[str],
        state: dict[str, Any],
        versions: dict[str, str],
        trigger_details: dict[str, Any] | None = None,
        priority: Literal["P1", "P2", "P3"] = "P2",
        sla_claim_s: float = 1800.0,
        sla_decide_s: float = 3600.0,
        now_s: float = 0.0,
        actor_id: str = "supervisor",
        idempotency_key: str | None = None,
    ) -> HitlTask:
        # Idempotency on node re-execution before interrupt() (H18, HITL-PR-032)
        if idempotency_key:
            for existing in self.tasks.values():
                if idempotency_key in existing.idempotency_keys:
                    return existing
        try:
            digest = self.checkpoints.save(checkpoint_id, case_id, thread_id, state, versions)
        except HitlIntegrityError as exc:
            self._log(now_s, "system", "checkpoint_store", "checkpoint_failure", None, hitl_point, {"error": str(exc), "case_id": case_id})
            raise
        self._task_seq += 1
        tid = f"HTL-{self._task_seq:04d}"
        task = HitlTask(
            task_id=tid,
            case_id=case_id,
            thread_id=thread_id,
            checkpoint_id=checkpoint_id,
            checkpoint_hash=digest,
            hitl_point=hitl_point,
            trigger_type=trigger_type,
            rule_ids=list(rule_ids),
            priority=priority,
            versions=dict(versions),
            trigger_details=dict(trigger_details or {}),
            created_at_s=now_s,
            sla_claim_s=sla_claim_s,
            sla_decide_s=sla_decide_s,
            idempotency_keys={idempotency_key} if idempotency_key else set(),
        )
        self.tasks[tid] = task
        self._log(
            now_s,
            "agent",
            actor_id,
            "trigger",
            tid,
            hitl_point,
            {"trigger_type": trigger_type, "rules": rule_ids, **(trigger_details or {})},
        )
        self._log(
            now_s, "system", "checkpoint_store", "checkpoint_saved", tid, hitl_point, {"checkpoint_id": checkpoint_id, "hash": digest[:16]}
        )
        self._log(now_s, "system", "task_service", "task_created", tid, hitl_point, {"status": "PENDING", "priority": priority})
        return task

    def set_kill_switch(self, enabled: bool, now_s: float = 0.0, actor_id: str = "ops_admin") -> None:
        self.kill_switch = enabled
        self._log(now_s, "human", actor_id, "kill_switch_on" if enabled else "kill_switch_off", None, None, {"enabled": enabled})

    def claim(self, task_id: str, reviewer_id: str, reviewer_role: str, now_s: float = 0.0) -> HitlTask:
        task = self.tasks[task_id]
        allowed = set(ALLOWED_ROLES.get(task.hitl_point, set()))
        if task.status == "ESCALATED":
            allowed.add(ESCALATION_ROLE.get(task.hitl_point, "team_lead"))
        if reviewer_role not in allowed:
            self._log(
                now_s,
                "human",
                reviewer_id,
                "refused_claim",
                task_id,
                task.hitl_point,
                {"reason": f"role {reviewer_role!r} not in {sorted(allowed)}"},
            )
            raise HitlAuthError(f"role {reviewer_role!r} cannot claim {task.hitl_point}")
        # Maker-checker (H11): EDD clearer cannot approve HP-03/HP-05; prior creator/editor cannot approve own case
        if task.hitl_point in ("HP-03", "HP-05"):
            prior_clearers = self._edd_clearers.get(task.case_id, set())
            prior_editors = self._creators_or_editors.get(task.case_id, set())
            if reviewer_id in prior_clearers or reviewer_id in prior_editors:
                self._log(
                    now_s,
                    "human",
                    reviewer_id,
                    "refused_claim",
                    task_id,
                    task.hitl_point,
                    {"reason": "maker_checker_violation"},
                )
                raise HitlAuthError(f"maker-checker: reviewer {reviewer_id!r} acted earlier on case {task.case_id}")
        if task.status in ("PENDING", "ESCALATED", "INFO_REQUESTED"):
            if task.status == "INFO_REQUESTED" and task.info_paused_since_s is not None:
                task.paused_accum_s += max(0.0, now_s - task.info_paused_since_s)
                task.info_paused_since_s = None
            self._transition(task, "IN_REVIEW")
        elif task.status == "IN_REVIEW" and task.claimed_by != reviewer_id:
            self._log(now_s, "human", reviewer_id, "refused_claim", task_id, task.hitl_point, {"reason": "already_claimed"})
            raise HitlAuthError(f"task {task_id} already claimed by {task.claimed_by}")
        task.claimed_by = reviewer_id
        task.claimed_role = reviewer_role
        self._log(now_s, "human", reviewer_id, "claimed", task_id, task.hitl_point, {"role": reviewer_role})
        return task

    def record_evidence_viewed(self, task_id: str, reviewer_id: str, *, unmasked_reason: str | None = None, now_s: float = 0.0) -> None:
        task = self.tasks[task_id]
        data: dict[str, Any] = {"unmasked": bool(unmasked_reason)}
        if unmasked_reason:
            data["reason"] = unmasked_reason
        self._log(now_s, "human", reviewer_id, "evidence_viewed", task_id, task.hitl_point, data)

    def attach_customer_input(self, task_id: str, *, message: str | None = None, doc_id: str | None = None, now_s: float = 0.0) -> HitlTask:
        task = self.tasks[task_id]
        entry = {"timestamp_s": now_s, "message": message, "doc_id": doc_id}
        task.attachments.append(entry)
        ev_type = "evidence_added" if doc_id else "customer_message_attached"
        self._log(now_s, "system", "customer", ev_type, task_id, task.hitl_point, {k: v for k, v in entry.items() if v is not None})
        if task.status == "INFO_REQUESTED" and doc_id:
            if task.info_paused_since_s is not None:
                task.paused_accum_s += max(0.0, now_s - task.info_paused_since_s)
                task.info_paused_since_s = None
            self._transition(task, "IN_REVIEW")
            self._log(now_s, "system", "task_service", "info_received", task_id, task.hitl_point, {"doc_id": doc_id})
        return task

    def submit_decision(
        self,
        task_id: str,
        *,
        reviewer_id: str,
        reviewer_role: str,
        decision: Literal["APPROVE", "APPROVED_CORRECTED", "REJECT", "REQUEST_INFO", "ESCALATE"],
        checkpoint_id: str,
        case_id: str,
        state_snapshot: dict[str, Any],
        current_versions: dict[str, str] | None = None,
        reason_code: str | None = None,
        corrections: dict[str, Any] | None = None,
        original_values: dict[str, Any] | None = None,
        field_confidences: dict[str, float] | None = None,
        comment: str | None = None,
        submission_key: str | None = None,
        token: str | None = None,
        now_s: float = 0.0,
    ) -> dict[str, Any]:
        task = self.tasks[task_id]
        if self.kill_switch:
            self._log(now_s, "human", reviewer_id, "refused_decision", task_id, task.hitl_point, {"reason": "kill_switch_active"})
            raise HitlAuthError("kill switch active — workflow resume paused")

        # Duplicate / replay protection (H18, HITL-PR-034)
        if submission_key and submission_key in task.processed_decisions:
            self._log(
                now_s, "human", reviewer_id, "refused_duplicate_decision", task_id, task.hitl_point, {"submission_key": submission_key}
            )
            raise HitlError(f"duplicate decision submission {submission_key!r} refused")
        if task.status in ("APPROVED", "APPROVED_CORRECTED", "REJECTED", "EXPIRED", "CLOSED"):
            self._log(now_s, "human", reviewer_id, "refused_duplicate_decision", task_id, task.hitl_point, {"status": task.status})
            raise HitlError(f"task {task_id} already finalized ({task.status})")

        if task.status != "IN_REVIEW":
            self._log(
                now_s, "human", reviewer_id, "refused_decision", task_id, task.hitl_point, {"reason": f"status {task.status} != IN_REVIEW"}
            )
            raise HitlAuthError(f"task {task_id} is {task.status}, must be IN_REVIEW")
        if task.claimed_by != reviewer_id or reviewer_role not in ALLOWED_ROLES.get(task.hitl_point, set()) | {
            ESCALATION_ROLE.get(task.hitl_point, "")
        }:
            self._log(now_s, "human", reviewer_id, "refused_decision", task_id, task.hitl_point, {"reason": "not_claim_holder_or_role"})
            raise HitlAuthError(f"reviewer {reviewer_id!r} ({reviewer_role}) does not hold claim on {task_id}")

        # Case / checkpoint ID match (H6, HITL-PR-035)
        if case_id != task.case_id or checkpoint_id != task.checkpoint_id:
            self._log(
                now_s,
                "human",
                reviewer_id,
                "refused_decision",
                task_id,
                task.hitl_point,
                {"reason": "checkpoint_or_case_mismatch", "expected_case": task.case_id, "got_case": case_id},
            )
            raise HitlIntegrityError(f"decision checkpoint/case mismatch for {task_id}")

        # Checkpoint hash verification (H17, HITL-PR-036)
        ok, msg = self.checkpoints.verify(task.checkpoint_id, state_snapshot)
        if not ok:
            self._log(now_s, "system", "checkpoint_store", "integrity_failure", task_id, task.hitl_point, {"detail": msg})
            self._transition(task, "ESCALATED")
            raise HitlIntegrityError(msg)

        # Schema/format validation on corrections (H7, HITL-SEC-054)
        corr = dict(corrections or {})
        if corr:
            if errs := validate_corrections(corr):
                self._log(now_s, "human", reviewer_id, "refused_correction", task_id, task.hitl_point, {"errors": errs})
                raise HitlError("; ".join(errs))

        # Version check (H10, HITL-PR-033)
        version_diffs = {
            k: (task.versions.get(k), current_versions.get(k))
            for k in set(task.versions) | set(current_versions or {})
            if current_versions is not None and task.versions.get(k) != current_versions.get(k)
        }
        if version_diffs:
            self._log(now_s, "system", "task_service", "version_mismatch", task_id, task.hitl_point, {"diffs": version_diffs})

        if submission_key:
            task.processed_decisions.add(submission_key)

        if decision == "REQUEST_INFO":
            if PAUSE_SLA_ON_INFO.get(task.hitl_point, False):
                task.info_paused_since_s = now_s
            self._transition(task, "INFO_REQUESTED")
            task.decision = "REQUEST_INFO"
            task.comment = comment
            self._log(
                now_s, "human", reviewer_id, "info_requested", task_id, task.hitl_point, {"reason_code": reason_code, "comment": comment}
            )
            return {"status": task.status, "revalidate": [], "version_diffs": version_diffs}

        if decision == "ESCALATE":
            self._transition(task, "ESCALATED")
            task.decision = "ESCALATE"
            task.reason_code = reason_code
            task.comment = comment
            self._log(now_s, "human", reviewer_id, "escalated", task_id, task.hitl_point, {"reason_code": reason_code, "comment": comment})
            return {"status": task.status, "revalidate": [], "version_diffs": version_diffs}

        if decision == "REJECT":
            self._transition(task, "REJECTED")
            task.decision = "REJECT"
            task.reason_code = reason_code
            task.comment = comment
            self._log(
                now_s,
                "human",
                reviewer_id,
                "decision",
                task_id,
                task.hitl_point,
                {"decision": "REJECT", "reason_code": reason_code, "comment": comment},
            )
            self._transition(task, "CLOSED")
            self._log(now_s, "system", "task_service", "task_closed", task_id, task.hitl_point, {"status": "CLOSED"})
            return {"status": task.status, "decision": "DENY", "token": None, "revalidate": [], "version_diffs": version_diffs}

        # APPROVE / APPROVED_CORRECTED
        target_status: TaskStatus = "APPROVED_CORRECTED" if (decision == "APPROVED_CORRECTED" or corr) else "APPROVED"
        self._transition(task, target_status)
        task.decision = target_status
        task.corrections = corr
        task.reason_code = reason_code
        task.comment = comment
        issued_token = token or f"APR-{task.case_id}-{self._task_seq:02d}"
        if task.hitl_point in ("HP-03", "HP-05"):
            task.approval_token = issued_token
        if task.hitl_point == "HP-04":
            self._edd_clearers.setdefault(task.case_id, set()).add(reviewer_id)
        if corr:
            self._creators_or_editors.setdefault(task.case_id, set()).add(reviewer_id)

        self._log(
            now_s,
            "human",
            reviewer_id,
            "decision",
            task_id,
            task.hitl_point,
            {"decision": target_status, "token_issued": bool(task.approval_token), "token": task.approval_token, "comment": comment},
        )
        orig = dict(original_values or {})
        confs = dict(field_confidences or {})
        for fname, new_val in corr.items():
            before_val = orig.get(fname)
            self._log(
                now_s,
                "human",
                reviewer_id,
                "correction",
                task_id,
                task.hitl_point,
                {"field": fname, "before": before_val, "after": new_val},
            )
            # SOP §15.10 feedback record: role only, never reviewer name
            self.feedback.append(
                {
                    "task_id": task_id,
                    "hitl_point": task.hitl_point,
                    "agent": task.trigger_details.get("agent", "doc_extraction"),
                    "field": fname,
                    "original": before_val,
                    "corrected": new_val,
                    "confidence": confs.get(fname),
                    "reviewer_role": reviewer_role,
                }
            )
            self._log(
                now_s,
                "system",
                "feedback_store",
                "feedback_recorded",
                task_id,
                task.hitl_point,
                {"field": fname, "reviewer_role": reviewer_role},
            )

        revalidate = revalidation_steps_for(corr)
        if version_diffs and "compute_risk_score" not in revalidate:
            revalidate.append("compute_risk_score")
        self._transition(task, "CLOSED")
        self._log(
            now_s,
            "system",
            "task_service",
            "resume",
            task_id,
            task.hitl_point,
            {"revalidate": revalidate, "version_diffs": list(version_diffs)},
        )
        return {
            "status": task.status,
            "decision": "APPROVE",
            "token": task.approval_token,
            "corrections": corr,
            "revalidate": revalidate,
            "version_diffs": version_diffs,
        }

    def tick_clock(self, now_s: float) -> list[dict[str, Any]]:
        """Advance deterministic test clock; emit PII-free reminders, escalations, and timeout expiries (H13)."""
        events_out: list[dict[str, Any]] = []
        for task in self.tasks.values():
            if task.status in ("APPROVED", "APPROVED_CORRECTED", "REJECTED", "EXPIRED", "CANCELLED", "CLOSED"):
                continue
            paused = task.paused_accum_s + ((now_s - task.info_paused_since_s) if task.info_paused_since_s is not None else 0.0)
            elapsed = max(0.0, now_s - task.created_at_s - paused)
            limit = task.sla_claim_s if task.status == "PENDING" else task.sla_decide_s
            if limit <= 0:
                continue
            frac = elapsed / limit
            for thresh in REMINDER_THRESHOLDS.get(task.priority, (0.80,)):
                if frac >= thresh and thresh not in task.reminders_sent:
                    task.reminders_sent.append(thresh)
                    note = {
                        "task_id": task.task_id,
                        "case_id": task.case_id,
                        "hitl_point": task.hitl_point,
                        "deadline_s": task.created_at_s + paused + limit,
                        "pct": int(thresh * 100),
                    }
                    self.notifications.append(note)
                    self._log(now_s, "system", "sla_timer", "reminder", task.task_id, task.hitl_point, note)
                    events_out.append({"event": "reminder", **note})

            if task.status == "PENDING" and elapsed >= task.sla_claim_s:
                self._transition(task, "ESCALATED")
                esc = {"reason_code": "SLA_BREACH", "target_role": ESCALATION_ROLE.get(task.hitl_point, "team_lead")}
                self._log(now_s, "system", "sla_timer", "escalated", task.task_id, task.hitl_point, esc)
                events_out.append({"event": "escalated", "task_id": task.task_id, **esc})
            elif elapsed >= task.sla_decide_s:
                self._transition(task, "EXPIRED")
                self._log(now_s, "system", "sla_timer", "expired", task.task_id, task.hitl_point, {"reason_code": "SLA_EXPIRED"})
                self._transition(task, "CLOSED")
                events_out.append({"event": "expired", "task_id": task.task_id, "decision": "TIMEOUT"})
        return events_out

    def export_events(self) -> list[dict[str, Any]]:
        return [e.as_dict() for e in self.audit]
