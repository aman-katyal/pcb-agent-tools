#!/usr/bin/env python3
"""Antigravity SessionStart hook: hydrate sub-repo git status, ground-truth staleness, and recent lessons."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GROUND_TRUTH_PATH = REPO_ROOT / "docs" / "ground-truth-facts.md"
LESSONS_PATH = REPO_ROOT / "docs" / "lessons.md"

BOARD_REPOS = ("X19-Float-Board", "X-19-Float-Battery-Charging-Board")
STATUS_REPOS = ("X19-Float-Board", "X-19-Float-Battery-Charging-Board", "pcb-agent-tools")
RECORDED_SHA_RE = re.compile(r"`([^`]+)`\s*\([^)]*?`([0-9a-fA-F]{7,12})`")
LESSON_ROW_RE = re.compile(r"^\|\s*(L-\d+)\s*\|\s*[^|]+\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|")


def _subrepo_status(repo_dir: Path) -> tuple[str, str | None]:
    if not (repo_dir / ".git").exists():
        return f"{repo_dir.name}: not-a-git-repo", None
    try:
        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout.strip() or "unknown"
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout.strip() or "unknown"
        dirty = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout.strip()
        state = "dirty" if dirty else "clean"
        return f"{repo_dir.name}: {branch}@{sha} ({state})", sha
    except Exception:
        return f"{repo_dir.name}: git=unavailable", None


def _parse_ground_truth() -> tuple[dict[str, str], int]:
    if not GROUND_TRUTH_PATH.is_file():
        return {}, 0
    text = GROUND_TRUTH_PATH.read_text(encoding="utf-8", errors="replace")
    recorded: dict[str, str] = {}
    for m in RECORDED_SHA_RE.finditer(text):
        name, sha = m.group(1), m.group(2)
        if name in BOARD_REPOS:
            recorded[name] = sha

    assumptions = 0
    in_sec2 = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("## 2."):
            in_sec2 = True
            continue
        if in_sec2 and stripped.startswith("## "):
            break
        if in_sec2 and stripped.startswith("|") and not stripped.startswith(("| Domain", "|---", "| :---")):
            assumptions += 1
    return recorded, assumptions


def _recent_lessons(limit: int = 5) -> list[str]:
    if not LESSONS_PATH.is_file():
        return []
    rows: list[str] = []
    for line in LESSONS_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        m = LESSON_ROW_RE.match(line.strip())
        if m:
            rows.append(f"- {m.group(1)} [{m.group(2).strip()}]: {m.group(3).strip()[:100]}")
    return rows[-limit:]


def main() -> int:
    try:
        _ = sys.stdin.read()
        recorded_shas, assumption_count = _parse_ground_truth()
        repo_summaries: list[str] = []
        stale_warnings: list[str] = []

        for name in STATUS_REPOS:
            summary, live_sha = _subrepo_status(REPO_ROOT / name)
            repo_summaries.append(summary)
            if name in BOARD_REPOS:
                rec = recorded_shas.get(name)
                if live_sha and rec and not live_sha.startswith(rec) and not rec.startswith(live_sha):
                    stale_warnings.append(
                        f"[STALE WARNING] {name} HEAD is {live_sha}, but docs/ground-truth-facts.md records {rec}. Re-audit before citing old findings."
                    )

        lines = [
            "[Float Harness Active] " + " | ".join(repo_summaries),
            f"Rules: KiCad files are read-only by default (Rule #1). Consult docs/ground-truth-facts.md ({assumption_count} open assumptions) and never guess unverified specs.",
        ]
        lines.extend(stale_warnings)
        recent = _recent_lessons()
        if recent:
            lines.append("Recent lessons (docs/lessons.md):")
            lines.extend(recent)

        out = {
            "injectSteps": [
                {"systemMessage": {"systemMessage": "\n".join(lines)}}
            ]
        }
        print(json.dumps(out))
    except Exception:
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
