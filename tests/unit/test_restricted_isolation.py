"""Isolation & gitignore guard: ensure restricted instructor answer keys stay out of training/ and datasets/."""

from __future__ import annotations

import os

from evalkit.config import repo_root


def test_restricted_folder_gitignored_and_isolated():
    root = repo_root()
    gi = (root / ".gitignore").read_text(encoding="utf-8")
    assert "docs/instructor-restricted/" in gi
    assert "IMPROVEMENT_PLAN.md" in gi

    restricted = root / "docs" / "instructor-restricted" / "answer_key.md"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        assert not restricted.exists(), "gitignored answer_key.md must not be checked into CI"
    elif restricted.parent.exists():
        assert restricted.is_file()

    # Neither training exercises nor case YAML files may embed restricted answer-key sections
    for folder in (root / "training" / "exercises", root / "projects" / "kyc_onboarding" / "datasets"):
        for p in folder.rglob("*"):
            if not p.is_file() or p.suffix not in (".md", ".yaml"):
                continue
            text = p.read_text(encoding="utf-8")
            assert "INSTRUCTOR ONLY" not in text, p.as_posix()
            assert "(Answer Key)" not in text, p.as_posix()
