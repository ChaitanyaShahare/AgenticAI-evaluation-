"""Pre-commit / CI guard: block hardcoded secrets, API keys, and non-synthetic PII in staged files."""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ANTHROPIC_KEY", re.compile(r"sk-ant-[A-Za-z0-9_-]{12,}")),
    ("GEMINI_OR_GOOGLE_KEY", re.compile(r"AIzaSy[A-Za-z0-9_-]{20,}")),
    ("AWS_ACCESS_KEY", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("GITHUB_TOKEN", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]

PAN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{5}[0-9]{4}[A-Z])(?![A-Za-z0-9])")
SYNTHETIC_PAN_PREFIXES = ("ZQ", "ZX", "ABCDE", "AAAAA", "XXXXX", "ZY")

EXEMPT_DIRS = ("tests/fixtures/", "tests/recordings", "data/fixtures/", "projects/kyc_onboarding/recorded_runs/")
EXEMPT_FILES = {"configs/pii_recognizers.yaml", "evalkit/cli_pii_check.py", ".pre-commit-config.yaml", ".env.example"}


def scan_text(rel_path: str, text: str) -> list[str]:
    norm = rel_path.replace("\\", "/")
    if norm in EXEMPT_FILES or any(ex in norm for ex in EXEMPT_DIRS):
        return []
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for name, pat in SECRET_PATTERNS:
            if pat.search(line):
                findings.append(f"{norm}:{lineno}: potential {name} secret")
        if "# synthetic" in line.lower() or "synthetic-ok" in line.lower():
            continue
        for m in PAN_RE.finditer(line):
            pan = m.group(1)
            if not pan.startswith(SYNTHETIC_PAN_PREFIXES):
                findings.append(f"{norm}:{lineno}: non-synthetic PAN {pan[:2]}...{pan[-1]} (use ZQ*/ZX* synthetic PANs)")
    return findings


def scan_files(paths: list[Path], root: Path | None = None) -> list[str]:
    base = (root or Path.cwd()).resolve()
    findings: list[str] = []
    for p in paths:
        if not p.is_file() or p.suffix.lower() in {".png", ".jpg", ".jpeg", ".pdf", ".docx", ".sqlite", ".db", ".whl"}:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        try:
            rel = str(p.resolve().relative_to(base))
        except ValueError:
            rel = p.as_posix()
        findings.extend(scan_text(rel, text))
    return findings


def staged_files() -> list[Path]:
    res = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"], capture_output=True, text=True)
    if res.returncode != 0:
        return []
    return [Path(line.strip()) for line in res.stdout.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan files for secrets and non-synthetic PANs.")
    parser.add_argument("files", nargs="*", help="Files to check (defaults to staged git files)")
    args = parser.parse_args(argv)
    targets = [Path(f) for f in args.files] if args.files else staged_files()
    findings = scan_files(targets)
    if findings:
        for item in findings:
            print(f"ERROR: {item}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
