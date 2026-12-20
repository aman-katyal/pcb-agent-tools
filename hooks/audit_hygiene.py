#!/usr/bin/env python3
"""Deterministic audit-report hygiene checks (GEMINI.md Rule #5)."""

from __future__ import annotations

import json
import re
from pathlib import Path

AUDIT_FILE_RE = re.compile(r"^docs/[^/]+-audit\.md$")
WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s)\]`\"'>]+")
FILE_URI_RE = re.compile(r"file://[^\s)\]`\"'>]+", re.IGNORECASE)
LOCAL_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((?!https?://)([^)]+)\)")
INVERTED_ISLAND_MODE_RE = re.compile(
    r"set\s+`?island_removal_mode\s*=\s*1`?", re.IGNORECASE
)
SPECS_PATH = Path(__file__).resolve().parent.parent / "skills" / "auditing-pcb-design" / "references" / "datasheet_specs.json"


def _load_forbidden_aliases() -> dict[str, str]:
    if not SPECS_PATH.is_file():
        return {}
    data = json.loads(SPECS_PATH.read_text(encoding="utf-8"))
    aliases: dict[str, str] = {}
    for part in (data.get("parts") or {}).values():
        for bad, good in (part.get("forbidden_bit_aliases") or {}).items():
            aliases[bad] = good
    return aliases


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

    forbidden_aliases = _load_forbidden_aliases()
    alias_patterns = [
        (bad, good, re.compile(rf"(?<![A-Za-z0-9_]){re.escape(bad)}(?![A-Za-z0-9_])"))
        for bad, good in forbidden_aliases.items()
    ]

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
        if INVERTED_ISLAND_MODE_RE.search(line):
            violations.append(
                {
                    "file": norm,
                    "line": idx,
                    "rule": "INVERTED_ISLAND_MODE",
                    "message": "In KiCad, island_removal_mode 0 = ALWAYS remove islands and 1 = NEVER remove islands.",
                }
            )
        for bad, good, pat in alias_patterns:
            if pat.search(line):
                violations.append(
                    {
                        "file": norm,
                        "line": idx,
                        "rule": "FORBIDDEN_ALIAS",
                        "message": f"Use canonical datasheet symbol '{good}' instead of '{bad}'.",
                    }
                )
    return violations


_ERC_RE = re.compile(r"Schematic ERC.{0,40}?\*\*(\d+)\s+Errors?\*\*,\s*\*\*(\d+)\s+Warnings?\*\*")
_DRC_RE = re.compile(r"Layout DRC.{0,60}?\*\*(\d+)\s+Errors?\*\*,\s*\*\*(\d+)\s+Warnings?\*\*")
_UNCONN_RE = re.compile(r"Layout DRC[^\n]*?\*\*(\d+)\s+Unconnected")


def check_audit_summary_drift(repo_root: Path, rel_path: str) -> list[dict[str, object]]:
    """Compare ERC/DRC/unconnected counts in docs/*-audit.md against docs/audit-summary*.json."""
    norm = rel_path.replace("\\", "/")
    if not is_audit_report(norm):
        return []
    target = repo_root / norm
    if not target.is_file():
        return []
    summary_name = "audit-summary-charger.json" if "charg" in norm.lower() else "audit-summary.json"
    summary_path = repo_root / "docs" / summary_name
    if not summary_path.is_file():
        return []
    data = json.loads(summary_path.read_text(encoding="utf-8", errors="replace"))
    text = target.read_text(encoding="utf-8", errors="replace")
    warnings: list[dict[str, object]] = []

    if m := _ERC_RE.search(text):
        doc_e, doc_w = int(m.group(1)), int(m.group(2))
        sum_e, sum_w = int(data["erc"]["errors"]), int(data["erc"]["warnings"])
        if (doc_e, doc_w) != (sum_e, sum_w):
            warnings.append(
                {
                    "file": norm,
                    "rule": "AUDIT_SUMMARY_DRIFT",
                    "message": f"ERC mismatch: doc says {doc_e}E/{doc_w}W, {summary_name} says {sum_e}E/{sum_w}W.",
                }
            )
    if m := _DRC_RE.search(text):
        doc_e, doc_w = int(m.group(1)), int(m.group(2))
        sum_e, sum_w = int(data["drc"]["errors"]), int(data["drc"]["warnings"])
        if (doc_e, doc_w) != (sum_e, sum_w):
            warnings.append(
                {
                    "file": norm,
                    "rule": "AUDIT_SUMMARY_DRIFT",
                    "message": f"DRC mismatch: doc says {doc_e}E/{doc_w}W, {summary_name} says {sum_e}E/{sum_w}W.",
                }
            )
    if m := _UNCONN_RE.search(text):
        doc_u = int(m.group(1))
        sum_u = int(data["drc"]["unconnected"])
        if doc_u != sum_u:
            warnings.append(
                {
                    "file": norm,
                    "rule": "AUDIT_SUMMARY_DRIFT",
                    "message": f"Unconnected mismatch: doc says {doc_u}, {summary_name} says {sum_u}.",
                }
            )
    return warnings
