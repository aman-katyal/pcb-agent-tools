#!/usr/bin/env python3
"""Antigravity PostToolUse hook: track edited files and enforce audit-report hygiene."""

from __future__ import annotations

import json
import sys
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent
REPO_ROOT = HOOKS_DIR.parents[1]
STATE_DIR = REPO_ROOT / ".agents" / "state"
EDITS_FILE = STATE_DIR / "session_edits.json"
PENDING_LINT_FILE = STATE_DIR / "pending_lint.json"
METRICS_FILE = STATE_DIR / "session_metrics.json"


def _normalize_rel(raw_path: str) -> str | None:
    if not raw_path:
        return None
    p = Path(raw_path)
    if not p.is_absolute():
        p = REPO_ROOT / p
    try:
        return p.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return None


def _load_json(path: Path, default: dict) -> dict:
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else default
    except Exception:
        return default


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        tool_call = payload.get("toolCall") or {}
        args = tool_call.get("args") or {}
        target = args.get("Path") or args.get("path") or ""
        rel = _normalize_rel(str(target))
        conv_id = str(payload.get("conversationId") or "default")

        if rel and not rel.startswith(("scratch/", "tmp/")):
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            edits = _load_json(EDITS_FILE, {})
            conv_files = edits.get(conv_id, [])
            if rel not in conv_files:
                conv_files.append(rel)
            edits[conv_id] = conv_files
            EDITS_FILE.write_text(json.dumps(edits, indent=2), encoding="utf-8")

            sys.path.insert(0, str(HOOKS_DIR))
            from audit_hygiene import check_audit_file

            violations = check_audit_file(REPO_ROOT, rel)
            if violations:
                pending = _load_json(PENDING_LINT_FILE, {})
                if "violations" in pending and "conversationId" in pending:
                    pending = {str(pending["conversationId"]): pending["violations"]}
                pending[conv_id] = violations
                PENDING_LINT_FILE.write_text(json.dumps(pending, indent=2), encoding="utf-8")
                metrics = _load_json(METRICS_FILE, {})
                conv_m = metrics.get(conv_id) or {}
                conv_m["lintCatches"] = int(conv_m.get("lintCatches", 0)) + len(violations)
                metrics[conv_id] = conv_m
                METRICS_FILE.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[post_edit] warning: {exc}", file=sys.stderr)
    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
