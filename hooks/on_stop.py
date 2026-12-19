#!/usr/bin/env python3
"""Antigravity Stop hook: enforce audit-report hygiene, prompt once for knowledge capture, and log session."""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent
REPO_ROOT = HOOKS_DIR.parents[1]
STATE_DIR = REPO_ROOT / ".agents" / "state"
EDITS_FILE = STATE_DIR / "session_edits.json"
CAPTURE_FILE = STATE_DIR / "capture_prompted.json"
METRICS_FILE = STATE_DIR / "session_metrics.json"
SESSION_LOG_FILE = STATE_DIR / "session_log.jsonl"


def _load_json(path: Path, default):
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if payload.get("terminationReason") != "NO_TOOL_CALL" or not payload.get("fullyIdle", True):
            print("{}")
            return 0

        conv_id = str(payload.get("conversationId") or "default")
        continuation_active = bool(payload.get("continuationActive", False))
        edits = _load_json(EDITS_FILE, {})
        edited_files: list[str] = edits.get(conv_id, []) if isinstance(edits, dict) else []

        if not continuation_active and edited_files:
            sys.path.insert(0, str(HOOKS_DIR))
            from audit_hygiene import check_audit_file

            violations: list[dict[str, object]] = []
            for rel in edited_files:
                violations.extend(check_audit_file(REPO_ROOT, rel))
            if violations:
                reasons = [
                    f"{v['file']}:{v['line']}: [{v['rule']}] {v['message']}"
                    for v in violations[:10]
                ]
                print(
                    json.dumps(
                        {
                            "decision": "continue",
                            "reason": "Fix audit report hygiene violations (GEMINI.md Rule #5) before finishing:\n"
                            + "\n".join(reasons),
                        }
                    )
                )
                return 0

        prompted = _load_json(CAPTURE_FILE, [])
        if not isinstance(prompted, list):
            prompted = []
        non_scratch = [f for f in edited_files if not f.startswith(("scratch/", "tmp/"))]
        memory_touched = any(
            p in non_scratch
            for p in ("docs/ground-truth-facts.md", "docs/lessons.md", "docs/decisions.md", "docs/procurement.md")
        )
        needs_capture = (
            not continuation_active
            and conv_id not in prompted
            and not memory_touched
            and len(non_scratch) >= 2
        )
        if needs_capture:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            prompted.append(conv_id)
            CAPTURE_FILE.write_text(json.dumps(prompted[-50:], indent=2), encoding="utf-8")
            print(
                json.dumps(
                    {
                        "decision": "continue",
                        "reason": (
                            "Knowledge Capture Check: Did this session uncover a confirmed hardware/datasheet fact "
                            "or assumption (log in docs/ground-truth-facts.md), or a KiCad/audit/workflow gotcha "
                            "(log in docs/lessons.md)? If yes, record it; if not, briefly state nothing new to capture and conclude."
                        ),
                    }
                )
            )
            return 0

        if edited_files:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            metrics = _load_json(METRICS_FILE, {})
            conv_m = metrics.pop(conv_id, {}) if isinstance(metrics, dict) else {}
            entry = {
                "timestamp": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                "conversationId": conv_id,
                "files": edited_files,
                "fileCount": len(edited_files),
                "lintCatches": int(conv_m.get("lintCatches", 0)),
                "capturePrompted": conv_id in prompted,
            }
            with SESSION_LOG_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")
            if isinstance(metrics, dict):
                METRICS_FILE.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
            if isinstance(edits, dict) and conv_id in edits:
                del edits[conv_id]
                EDITS_FILE.write_text(json.dumps(edits, indent=2), encoding="utf-8")

        print("{}")
    except Exception as exc:
        print(f"[on_stop] warning: {exc}", file=sys.stderr)
        print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
