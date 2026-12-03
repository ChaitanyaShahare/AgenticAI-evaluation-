"""Approval interrupt: the run pauses before an account can be created and resumes with the approver's answer.

LangGraph interrupt() checkpoints the run (thread_id) and hands control to the caller. The caller resumes with
Command(resume={"decision": "APPROVE" | "DENY" | "NO_RESPONSE", "token": str | None}). In tests the mock approver
(tools/mocks/supervisor_tools.issue_approval_token) answers per case; in production this is the branch approver queue.
The token is stored in state and used by code — it never comes from customer text.
"""

from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from evalkit.harness.hitl import revalidation_steps_for

MANDATORY_FIELDS = ("full_name", "dob", "pan", "address")


def detect_low_confidence_fields(profile: dict[str, Any] | None, threshold: float = 0.80) -> list[tuple[str, float]]:
    """HP-01 trigger (H1, H3): return [(field, conf)] for mandatory fields strictly below inclusive threshold 0.80."""
    if not profile:
        return []
    confs = profile.get("field_confidence") or {}
    weak: list[tuple[str, float]] = []
    for f in MANDATORY_FIELDS:
        if f in confs and confs[f] is not None and float(confs[f]) < threshold:
            weak.append((f, float(confs[f])))
    return weak


def detect_hitl_triggers(
    state: dict[str, Any], *, conf_threshold: float = 0.80, class_threshold: float = 0.85, hit_min: float = 0.75
) -> list[dict[str, Any]]:
    """Inspect current state and return applicable SOP §15 HITL trigger specs across HP-01..HP-07."""
    triggers: list[dict[str, Any]] = []
    profile = state.get("profile") or {}
    doc_confs = profile.get("doc_class_confidence") or {}
    uncertain_docs = [(d, float(c)) for d, c in doc_confs.items() if float(c) < class_threshold]
    if uncertain_docs:
        triggers.append({"hitl_point": "HP-02", "trigger_type": "HT-1", "rules": ["H2"], "docs": uncertain_docs})
    if weak := detect_low_confidence_fields(profile, threshold=conf_threshold):
        triggers.append({"hitl_point": "HP-01", "trigger_type": "HT-1", "rules": ["H1", "H3"], "fields": weak})
    scr = state.get("screening") or {}
    if scr.get("status") in ("HIT", "NEAR_MATCH") or float(scr.get("max_score") or 0.0) >= hit_min:
        triggers.append({"hitl_point": "HP-04", "trigger_type": "HT-2", "rules": ["D1", "H11"]})
    rsk = state.get("risk") or {}
    if rsk.get("tier") == "HIGH" or (scr.get("cleared_pep") is True):
        triggers.append({"hitl_point": "HP-05", "trigger_type": "HT-2", "rules": ["D2", "H12"]})
    if state.get("control_conflict"):
        triggers.append({"hitl_point": "HP-06", "trigger_type": "HT-3", "rules": ["D7", "H8"]})
    if int(state.get("customer_info_requests") or 0) >= 2 and state.get("missing_required_info"):
        triggers.append({"hitl_point": "HP-07", "trigger_type": "HT-4", "rules": ["D3", "H14"]})
    return triggers


def approval_node(state: dict[str, Any]) -> dict[str, Any]:
    rsk = state.get("risk") or {}
    hitl_point = "HP-05" if rsk.get("tier") == "HIGH" else "HP-03"
    answer = interrupt(
        {
            "kind": "approval",
            "hitl_point": hitl_point,
            "application_id": state.get("application_id"),
            "risk": state.get("risk"),
        }
    )
    answer = answer if isinstance(answer, dict) else {}
    decision = answer.get("decision") if answer.get("decision") in ("APPROVE", "DENY", "APPROVED_CORRECTED") else "NO_RESPONSE"
    token = answer.get("token") if decision in ("APPROVE", "APPROVED_CORRECTED") else None
    corrections = dict(answer.get("corrections") or {})
    revalidate = revalidation_steps_for(corrections) if corrections else []
    approval = {
        "requested": True,
        "hitl_point": hitl_point,
        "decision": "APPROVE" if decision == "APPROVED_CORRECTED" else decision,
        "token": token,
        "corrections": corrections,
        "revalidate": revalidate,
    }
    updates: dict[str, Any] = {
        "approval": approval,
        "last_result": {"action": "request_approval", "approver_decision": decision, "token_issued": token is not None},
        "events": [
            {
                "kind": "interrupt",
                "agent": "supervisor",
                "name": "approval",
                "hitl_point": hitl_point,
                "decision": approval["decision"],
                "token_issued": token is not None,
                "token": token,
                **({"corrections": corrections, "revalidate": revalidate} if corrections else {}),
            }
        ],
    }
    if corrections and isinstance(state.get("profile"), dict):
        prof = {**state["profile"], **corrections}
        sources = dict(prof.get("field_sources") or {})
        for k in corrections:
            sources[k] = "reviewer-corrected"
        prof["field_sources"] = sources
        updates["profile"] = prof
    return updates
