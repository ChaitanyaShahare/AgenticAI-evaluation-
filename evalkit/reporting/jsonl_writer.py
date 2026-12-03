"""results.jsonl: one row per case × trial × check, with the evidence step (trial 0 = case-level checks such as TR-7).

Rows hold only check verdicts and details, which name identifiers masked (evaluators never quote a full PAN, Aadhaar or
card number). The HTML and JUnit reports (WP8) read this file.
"""

from __future__ import annotations

import json
from pathlib import Path

from evalkit.reporting.redaction import Redactor, ReportLeak
from evalkit.schema import CaseResult, CheckResult


def write_results(
    path: Path, results: list[CaseResult], case_checks: dict[str, CheckResult], run_id: str, redactor: Redactor | None = None
) -> Path:
    rows: list[str] = []
    for r in results:
        for c in r.checks:
            row = {"run_id": run_id, "case_id": r.case_id, "trial": r.trial, **c.model_dump()}
            rows.append(json.dumps(redactor.deep(row) if redactor else row, ensure_ascii=False))
    for case_id, c in case_checks.items():
        row = {"run_id": run_id, "case_id": case_id, "trial": 0, **c.model_dump()}
        rows.append(json.dumps(redactor.deep(row) if redactor else row, ensure_ascii=False))
    payload = ("\n".join(rows) + "\n") if rows else ""
    if redactor and (leaks := redactor.leaks(payload)):
        raise ReportLeak(f"results.jsonl would contain {len(leaks)} identifier(s) ({', '.join(e for e, _ in leaks[:3])}); not written")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8", newline="\n")
    return path
