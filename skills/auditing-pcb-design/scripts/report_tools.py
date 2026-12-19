#!/usr/bin/env python3
"""Query and filter existing kicad-cli DRC/ERC JSON reports without launching KiCad."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path


def _iter_drc_items(data: dict) -> list[dict]:
    items: list[dict] = []
    for bucket in ("violations", "unconnected_items", "schematic_parity"):
        for v in data.get(bucket, []):
            entry = dict(v)
            entry["_bucket"] = bucket
            items.append(entry)
    return items


def _iter_erc_items(data: dict) -> list[dict]:
    items: list[dict] = []
    for sheet in data.get("sheets", []):
        spath = sheet.get("path", "/")
        for v in sheet.get("violations", []):
            entry = dict(v)
            entry["_sheet"] = spath
            items.append(entry)
    return items


def _matches(item: dict, args: argparse.Namespace) -> bool:
    if args.severity and item.get("severity", "").lower() != args.severity.lower():
        return False
    if args.type and args.type.lower() not in item.get("type", "").lower():
        return False
    if args.sheet and args.sheet.lower() not in item.get("_sheet", "").lower():
        return False
    blob = json.dumps(item).lower()
    if args.ref and args.ref.lower() not in blob:
        return False
    if args.net and args.net.lower() not in blob:
        return False
    if args.grep and args.grep.lower() not in blob:
        return False
    return True


def _format_item(item: dict, kind: str) -> str:
    sev = item.get("severity", "info").upper()
    vtype = item.get("type", "unknown")
    desc = item.get("description", "")
    locs = []
    for sub in item.get("items", []):
        pos = sub.get("pos") or {}
        if "x" in pos and "y" in pos:
            locs.append(f"({pos['x']:.2f},{pos['y']:.2f}) {sub.get('description', '')}")
        elif sub.get("description"):
            locs.append(sub["description"])
    prefix = f"[{item.get('_sheet', '/')}] " if kind == "erc" else f"[{item.get('_bucket', 'v')}] "
    loc_str = " | ".join(locs[:3])
    return f"  {sev:7s} {prefix}{vtype}: {desc}" + (f"\n          {loc_str}" if loc_str else "")


def main() -> None:
    parser = argparse.ArgumentParser(description="Filter existing DRC/ERC JSON reports.")
    parser.add_argument("kind", choices=["drc", "erc"])
    parser.add_argument("report", type=Path)
    parser.add_argument("--severity", choices=["error", "warning", "exclusion"], default=None)
    parser.add_argument("--type", default=None, help="Substring match on violation type")
    parser.add_argument("--net", default=None, help="Substring match on net name")
    parser.add_argument("--ref", default=None, help="Substring match on refdes")
    parser.add_argument("--sheet", default=None, help="ERC sheet path substring")
    parser.add_argument("--grep", default=None, help="Case-insensitive substring across full entry")
    parser.add_argument("--summary", action="store_true", help="Print counts by (severity, type) only")
    parser.add_argument("--limit", type=int, default=40, help="Max items to print (default: 40)")
    parser.add_argument("--json", action="store_true", help="Output filtered entries as JSON")
    args = parser.parse_args()

    if not args.report.is_file():
        sys.exit(f"ERROR: Report not found: {args.report}")
    data = json.loads(args.report.read_text(encoding="utf-8"))
    raw = _iter_drc_items(data) if args.kind == "drc" else _iter_erc_items(data)
    filtered = [it for it in raw if _matches(it, args)]

    if args.json:
        print(json.dumps(filtered, indent=2))
        return

    counts = Counter((it.get("severity", "info"), it.get("type", "unknown")) for it in filtered)
    print(f"{args.kind.upper()} {args.report.name}: {len(filtered)} matching (of {len(raw)} total)")
    for (sev, vtype), n in counts.most_common():
        print(f"  {n:4d}  {sev:7s}  {vtype}")
    if args.summary or not filtered:
        return
    print()
    for it in filtered[: args.limit]:
        print(_format_item(it, args.kind))
    if len(filtered) > args.limit:
        print(f"  ... {len(filtered) - args.limit} more (use --limit or narrow filters)")


if __name__ == "__main__":
    main()
