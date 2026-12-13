#!/usr/bin/env python3
"""Deterministic audit-report hygiene checks (GEMINI.md Rule #5)."""

from __future__ import annotations

import re
from pathlib import Path

AUDIT_FILE_RE = re.compile(r"^docs/[^/]+-audit\.md$")
WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s)\]`\"'>]+")
FILE_URI_RE = re.compile(r"file://[^\s)\]`\"'>]+", re.IGNORECASE)
LOCAL_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((?!https?://)([^)]+)\)")


def is_audit_report(rel_path: str) -> bool:
    return bool(AUDIT_FILE_RE.match(rel_path.replace("\\", "/")))


def check_audit_file(repo_root: Path, rel_path: str) -> list[dict[str, object]]:
    """Return Rule #5 hygiene violations for a docs/*-audit.md file."""
    norm = rel_path.replace("\\", "/")
    if not is_audit_report(norm):
        return []

    target = repo_root / norm
    if not target.is_file():
        return []

    violations: list[dict[str, object]] = []
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    for idx, line in enumerate(lines, start=1):
        if WIN_ABS_PATH_RE.search(line):
            violations.append(
                {
                    "file": norm,
                    "line": idx,
                    "rule": "NO_LOCAL_PATH",
                    "message": "Audit reports must not contain local Windows paths (GEMINI.md Rule #5).",
                }
            )
        if FILE_URI_RE.search(line):
            violations.append(
                {
                    "file": norm,
                    "line": idx,
                    "rule": "NO_FILE_URI",
                    "message": "Audit reports must not contain file:// URIs (GEMINI.md Rule #5).",
                }
            )
        if LOCAL_IMAGE_RE.search(line):
            violations.append(
                {
                    "file": norm,
                    "line": idx,
                    "rule": "NO_LOCAL_IMAGE",
                    "message": "Audit reports must not contain relative/local image embeds (GEMINI.md Rule #5).",
                }
            )
    return violations
