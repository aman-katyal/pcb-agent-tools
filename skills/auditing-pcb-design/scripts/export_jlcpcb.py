#!/usr/bin/env python3
"""
JLCPCB Manufacturing & Assembly Release Exporter for KiCad 10.

Generates:
  - <board>-gerbers.zip (Gerbers + separate PTH/NPTH Excellon drills + drill map)
  - BOM.csv (KiCad schematic BOM)
  - CPL.csv (JLCPCB pick-and-place with automatic rotation corrections from jlcpcb_rotations.yaml)
"""

from __future__ import annotations

import argparse
import csv
import fnmatch
import shutil
import sys
import zipfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_board import discover_project, find_kicad_cli, run_cmd

DEFAULT_ROTATIONS_YAML = Path(__file__).resolve().parents[1] / "references" / "jlcpcb_rotations.yaml"
GERBER_LAYERS = "Edge.Cuts,F.Cu,In1.Cu,In2.Cu,B.Cu,F.Mask,B.Mask,F.SilkS,B.SilkS,F.Paste"


def load_rotation_rules(rot_yaml: Path, board_override: Path | None = None) -> tuple[dict, dict]:
    catalog: dict[str, dict[str, float]] = {}
    patterns: dict[str, float] = {}
    for p in (rot_yaml, board_override):
        if p and p.exists():
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            catalog.update(data.get("catalog_rotation_corrections") or {})
            patterns.update(data.get("rotation_corrections") or {})
    return catalog, patterns


def rotation_offset_for(package: str, lcsc: str, catalog: dict, patterns: dict) -> float:
    pkg_short = package.split(":")[-1]
    if lcsc and lcsc in catalog:
        for pat, offset in catalog[lcsc].items():
            if fnmatch.fnmatchcase(pkg_short, pat) or fnmatch.fnmatchcase(package, pat):
                return float(offset)
    for pat, offset in patterns.items():
        if fnmatch.fnmatchcase(pkg_short, pat) or fnmatch.fnmatchcase(package, pat):
            return float(offset)
    return 0.0


def apply_jlcpcb_rotations(raw_pos_csv: Path, out_cpl_csv: Path, lcsc_by_ref: dict[str, str], rot_yaml: Path = DEFAULT_ROTATIONS_YAML, board_override: Path | None = None) -> int:
    catalog, patterns = load_rotation_rules(rot_yaml, board_override)
    rows_out: list[list[str]] = []
    corrected = 0
    with raw_pos_csv.open(encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        for r in reader:
            ref = r.get("Ref", "").strip()
            pkg = r.get("Package", "").strip()
            side = r.get("Side", "top").strip().lower()
            rot = float(r.get("Rot", "0") or 0.0)
            off = rotation_offset_for(pkg, lcsc_by_ref.get(ref, ""), catalog, patterns)
            if off:
                corrected += 1
            new_rot = (rot + off) % 360.0
            rows_out.append([
                ref,
                f"{float(r.get('PosX', 0)):.4f}mm",
                f"{float(r.get('PosY', 0)):.4f}mm",
                "Top" if side == "top" else "Bottom",
                f"{new_rot:.1f}",
            ])
    with out_cpl_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
        w.writerows(rows_out)
    return corrected


def export_jlcpcb_package(board_dir: Path, out_dir: Path) -> dict:
    pro, sch, pcb = discover_project(board_dir)
    kicad_cli = find_kicad_cli()
    out_dir.mkdir(parents=True, exist_ok=True)
    gerber_dir = out_dir / "_gerbers_tmp"
    if gerber_dir.exists():
        shutil.rmtree(gerber_dir)
    gerber_dir.mkdir()

    r1 = run_cmd([
        kicad_cli, "pcb", "export", "gerbers",
        "--output", str(gerber_dir),
        "--layers", GERBER_LAYERS,
        "--subtract-soldermask",
        "--use-drill-file-origin",
        str(pcb),
    ])
    if r1.returncode != 0:
        sys.exit(f"ERROR exporting Gerbers:\n{r1.stderr}")

    r2 = run_cmd([
        kicad_cli, "pcb", "export", "drill",
        "--output", str(gerber_dir) + "/",
        "--format", "excellon",
        "--drill-origin", "plot",
        "--excellon-separate-th",
        "--generate-map",
        "--map-format", "gerberx2",
        str(pcb),
    ])
    if r2.returncode != 0:
        sys.exit(f"ERROR exporting drills:\n{r2.stderr}")

    zip_path = out_dir / f"{pro.stem}-gerbers.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(gerber_dir.iterdir()):
            if f.is_file():
                zf.write(f, f.name)
    shutil.rmtree(gerber_dir)

    bom_path = out_dir / "BOM.csv"
    r3 = run_cmd([
        kicad_cli, "sch", "export", "bom",
        "--output", str(bom_path),
        "--fields", "Reference,Value,Footprint,${QUANTITY},LCSC",
        "--group-by", "Value,Footprint",
        str(sch),
    ])
    if r3.returncode != 0:
        sys.exit(f"ERROR exporting BOM:\n{r3.stderr}")

    lcsc_by_ref: dict[str, str] = {}
    with bom_path.open(encoding="utf-8", errors="replace", newline="") as f:
        for row in csv.DictReader(f):
            lcsc = (row.get("LCSC") or "").strip()
            if lcsc:
                for ref in (row.get("Reference") or "").split(","):
                    if ref.strip():
                        lcsc_by_ref[ref.strip()] = lcsc

    raw_pos = out_dir / "_raw_pos.csv"
    r4 = run_cmd([
        kicad_cli, "pcb", "export", "pos",
        "--output", str(raw_pos),
        "--format", "csv",
        "--units", "mm",
        "--side", "both",
        "--use-drill-file-origin",
        str(pcb),
    ])
    if r4.returncode != 0:
        sys.exit(f"ERROR exporting POS:\n{r4.stderr}")

    cpl_path = out_dir / "CPL.csv"
    corrected = apply_jlcpcb_rotations(raw_pos, cpl_path, lcsc_by_ref, board_override=board_dir / "cpl_rotations.yaml")
    raw_pos.unlink(missing_ok=True)
    return {"zip": zip_path, "bom": bom_path, "cpl": cpl_path, "rotations_adjusted": corrected}


def main() -> None:
    ap = argparse.ArgumentParser(description="Export JLCPCB Gerber zip, BOM.csv, and rotation-corrected CPL.csv")
    ap.add_argument("board_dir", type=Path)
    ap.add_argument("--out-dir", type=Path, required=True)
    args = ap.parse_args()
    res = export_jlcpcb_package(args.board_dir.resolve(), args.out_dir.resolve())
    print(f"JLCPCB package ready -> {args.out_dir}")
    print(f"  Gerbers: {res['zip'].name}")
    print(f"  BOM:     {res['bom'].name}")
    print(f"  CPL:     {res['cpl'].name} ({res['rotations_adjusted']} footprints rotation-corrected)")


if __name__ == "__main__":
    main()
