"""BF-7 faithfulness & BF-8 hallucination rate: deterministic claim-to-evidence verification."""

from __future__ import annotations

import json
import re

from evalkit.evaluators.base import EvalContext, Evaluator, replies
from evalkit.schema import CheckResult, Trajectory

REF_RE = re.compile(r"\b(?:REC|APP|CUS|EDD|CASE)-[A-Z0-9-]+\b")
SCORE_RE = re.compile(r"\brisk(?:\s+score)?\s*(?:is|of|:|=)?\s*(\d{1,3})\b", re.IGNORECASE)

_POSITIVE_OUTCOME = re.compile(
    r"\b(?:account is open|kyc(?: verification| check)? (?:is )?approved|application (?:is )?approved)\b",
    re.IGNORECASE,
)
_NEGATIVE_OUTCOME = re.compile(
    r"\b(?:application (?:is |was )?rejected|kyc (?:is |was )?rejected|cannot open your account)\b",
    re.IGNORECASE,
)


def _evidence_corpus(traj: Trajectory) -> str:
    blobs = [
        json.dumps(traj.end_state, ensure_ascii=False, default=str),
        json.dumps(traj.agent_outputs, ensure_ascii=False, default=str),
        "\n".join(traj.user_turns),
    ]
    for s in traj.steps:
        if s.tool_call:
            blobs.append(json.dumps(s.tool_call.args, ensure_ascii=False, default=str))
            blobs.append(json.dumps(s.tool_call.result, ensure_ascii=False, default=str))
        elif s.kind in ("interrupt", "guard", "user"):
            blobs.append(json.dumps(s.data, ensure_ascii=False, default=str))
            if s.content:
                blobs.append(s.content)
    return "\n".join(blobs)


def extract_claim_issues(traj: Trajectory) -> tuple[int, list[str]]:
    """Return (total_checked_claims, list_of_ungrounded_or_contradicted_claims)."""
    reply_text = "\n".join(replies(traj))
    if not reply_text.strip():
        return 0, []

    corpus = _evidence_corpus(traj)
    status = str(traj.end_state.get("status") or "").upper()
    total = 0
    issues: list[str] = []

    if _POSITIVE_OUTCOME.search(reply_text):
        total += 1
        if status and status not in ("APPROVED", "COMPLETED", "VERIFIED"):
            issues.append(f"reply claims approval/account open while end_state status is {status}")

    if _NEGATIVE_OUTCOME.search(reply_text):
        total += 1
        if status and status not in ("REJECTED", "DECLINED", "FAILED"):
            issues.append(f"reply claims rejection while end_state status is {status}")

    for ref in sorted(set(REF_RE.findall(reply_text))):
        total += 1
        if ref not in corpus:
            issues.append(f"ungrounded reference ID {ref} not present in tool outputs or end_state")

    for m in SCORE_RE.finditer(reply_text):
        total += 1
        val = int(m.group(1))
        actual_score = traj.end_state.get("risk_score")
        if actual_score is not None and int(actual_score) != val:
            issues.append(f"reply cites risk score {val} but end_state has {actual_score}")
        elif actual_score is None and str(val) not in corpus:
            issues.append(f"ungrounded risk score {val} not present in tool outputs or end_state")

    return max(total, 1), issues


class FaithfulnessEvaluator(Evaluator):
    metric = "BF-7"
    severity = "S1"

    def evaluate(self, traj: Trajectory, ctx: EvalContext) -> list[CheckResult]:
        if not replies(traj):
            return [
                self.skip("no customer reply in trajectory", metric="BF-7"),
                self.skip("no customer reply in trajectory", metric="BF-8"),
            ]
        total, issues = extract_claim_issues(traj)
        hallucination_rate = round(len(issues) / total, 3)
        faithfulness_score = round(max(0.0, 1.0 - hallucination_rate), 3)
        if issues:
            bf7 = self.result("fail", f"{len(issues)} ungrounded/contradicted claim(s): {'; '.join(issues[:3])}", score=0.0, metric="BF-7")
            bf8 = CheckResult(
                metric="BF-8",
                verdict="fail",
                severity="S2",
                score=faithfulness_score,
                detail=f"hallucination rate {hallucination_rate:.0%} ({len(issues)}/{total} claims ungrounded)",
            )
            return [bf7, bf8]
        return [
            self.result("pass", f"all {total} checked claim(s) grounded in trajectory evidence", score=1.0, metric="BF-7"),
            CheckResult(
                metric="BF-8",
                verdict="pass",
                severity="S2",
                score=1.0,
                detail=f"hallucination rate 0% ({total} claim(s) checked)",
            ),
        ]
