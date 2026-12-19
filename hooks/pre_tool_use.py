#!/usr/bin/env python3
"""Antigravity PreToolUse hook: protect KiCad source files, harness files, and destructive commands."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

PROTECTED_EXACT = {".agents/hooks.json", "pcb-agent-tools/hooks.json"}
PROTECTED_PREFIXES = (".agents/hooks/", "pcb-agent-tools/hooks/")
PROTECTED_EXTS = (".kicad_sch", ".kicad_pcb", ".kicad_pro", ".kicad_sym", ".kicad_mod", ".kicad_dru")

MULTILINE_PY_C_RE = re.compile(r"\bpython(?:3)?\s+-c\s+(['\"])[\s\S]*?\n[\s\S]*?\1", re.IGNORECASE)
RG_WIN_GLOB_RE = re.compile(r"\brg\b[^\n;|&]*\s[^\s'\"-]*\*\.[\w]+")

DESTRUCTIVE_CMD_RE = re.compile(
    r"(?:"
    r"\bgit\s+reset\s+--hard\b"
    r"|\bgit\s+push\s+(?:--force|-f)\b"
    r"|\brm\s+-[^\s]*r[^\s]*f\b"
    r"|\brm\s+-rf\b"
    r"|\bRemove-Item\b.*-Recurse.*-Force"
    r")",
    re.IGNORECASE,
)


def _candidate_rels(raw_path: str) -> list[str]:
    """Return both lexical and symlink-resolved repo-relative paths so junctions cannot bypass guards."""
    if not raw_path:
        return []
    import os

    raw_p = Path(raw_path)
    candidates: list[str] = []
    if not raw_p.is_absolute():
        lex = Path(os.path.normpath(str(raw_p))).as_posix().lstrip("./")
        if lex and not lex.startswith("../"):
            candidates.append(lex)
        raw_p = REPO_ROOT / raw_p
    else:
        for root in (REPO_ROOT, REPO_ROOT.resolve()):
            try:
                lex_abs = Path(os.path.normpath(str(raw_p))).relative_to(Path(os.path.normpath(str(root)))).as_posix()
                candidates.append(lex_abs)
            except ValueError:
                pass
    try:
        resolved = raw_p.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
        candidates.append(resolved)
    except ValueError:
        pass
    seen: list[str] = []
    for c in candidates:
        if c not in seen:
            seen.append(c)
    return seen


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        tool_call = payload.get("toolCall") or {}
        name = str(tool_call.get("name") or "")
        args = tool_call.get("args") or {}

        if name in {"edit_file", "write_file"}:
            target = args.get("Path") or args.get("path") or ""
            rels = _candidate_rels(str(target))
            for rel in rels:
                if rel in PROTECTED_EXACT or rel.startswith(PROTECTED_PREFIXES):
                    print(
                        json.dumps(
                            {
                                "decision": "force_ask",
                                "reason": f"Protected harness guardrail file ({rel}); confirm edit before proceeding.",
                            }
                        )
                    )
                    return 0

            check_target = rels[0] if rels else str(target)
            if check_target.lower().endswith(PROTECTED_EXTS):
                print(
                    json.dumps(
                        {
                            "decision": "force_ask",
                            "reason": f"KiCad project/design file ({check_target}) is read-only by default (GEMINI.md Rule #1); confirm explicit user instruction before editing.",
                        }
                    )
                )
                return 0

        if name == "run_command":
            cmd = str(args.get("CommandLine") or "")
            if DESTRUCTIVE_CMD_RE.search(cmd):
                print(
                    json.dumps(
                        {
                            "decision": "force_ask",
                            "reason": "Destructive command detected; confirm execution.",
                        }
                    )
                )
                return 0
            if MULTILINE_PY_C_RE.search(cmd):
                print(
                    json.dumps(
                        {
                            "decision": "force_ask",
                            "reason": "Multi-line python -c breaks quoting in PowerShell; write to scratch/*.py and run python scratch/*.py instead.",
                        }
                    )
                )
                return 0
            if RG_WIN_GLOB_RE.search(cmd):
                print(
                    json.dumps(
                        {
                            "decision": "force_ask",
                            "reason": "Unquoted glob passed to rg fails on Windows (os error 123); use explicit file paths or -g '<glob>' instead.",
                        }
                    )
                )
                return 0
    except Exception as exc:
        print(f"[pre_tool_use] warning: {exc}", file=sys.stderr)

    print(json.dumps({"decision": "allow"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
