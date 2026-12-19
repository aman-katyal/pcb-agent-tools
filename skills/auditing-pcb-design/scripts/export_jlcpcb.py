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
GERBER_LAYERS_4L = "Edge.Cuts,F.Cu,In1.Cu,In2.Cu,B.Cu,F.Mask,B.Mask,F.SilkS,B.SilkS,F.Paste"


def detect_gerber_layers(pcb_path: Path) -> str:
    """Build Gerber layer list matching the PCB copper stackup and populated paste sides."""
    import re

    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    copper = ["F.Cu"]
    layers_blk = re.search(r"\(layers\s+.*?\n\t\)", text, re.S)
    layer_src = layers_blk.group(0) if layers_blk else text[:8000]
    for inner in ("In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu"):
        if re.search(rf'\(\d+\s+"{re.escape(inner)}"', layer_src):
            copper.append(inner)
    copper.append("B.Cu")
    layers = ["Edge.Cuts", *copper, "F.Mask", "B.Mask", "F.SilkS", "B.SilkS", "F.Paste"]
    if re.search(r'\(pad\s+[^\n]*\bsmd\b[^\n]*"B\.Paste"', text):
        layers.append("B.Paste")
    return ",".join(layers)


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


def verify_cpl_with_jlcfootprint(
    pcb_path: Path,
    cpl_path: Path,
    fixtures_dir: Path | None = None,
    cache_db: Path | None = None,
) -> dict:
    """Cross-check emitted CPL.csv rotations against EasyEDA/jlcfootprint data when LCSC fields + records exist."""
    from jlcfootprint.boardfile import footprint_pads, parse_kicad_pcb
    from jlcfootprint.cache import Cache, FILENAME as CACHE_FILENAME
    from jlcfootprint.geometry import mirror_box, mirror_y
    from jlcfootprint.resolving import resolve_record
    from jlcfootprint.validate_board import expected_cpl_rotation, load_record

    footprints = [fp for fp in parse_kicad_pcb(str(pcb_path)) if fp.lcsc]
    if not footprints:
        return {"checked": 0, "skipped_no_data": 0, "mismatches": []}

    cpl_rot: dict[str, float] = {}
    with cpl_path.open(encoding="utf-8", errors="replace", newline="") as f:
        for row in csv.DictReader(f):
            ref = (row.get("Designator") or "").strip()
            if ref:
                cpl_rot[ref] = float(row.get("Rotation") or 0.0) % 360.0

    default_cache = cache_db or (Path.home() / ".cache" / "jlcfootprint" / CACHE_FILENAME)
    cache = Cache(default_cache) if default_cache.is_file() else None
    default_fixtures = fixtures_dir or (Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "jlcfootprint" / "easyeda")

    checked = 0
    skipped = 0
    mismatches: list[dict] = []
    for fp in footprints:
        record = None
        if default_fixtures.is_dir():
            record = load_record(default_fixtures, fp.lcsc)
        if record is None and cache is not None:
            cached = cache.part(fp.lcsc)
            record = cached.record if cached is not None else None
        if record is None or record.status != "ok" or not record.pads:
            skipped += 1
            continue
        pads = mirror_y(footprint_pads(fp)) if fp.is_bottom else footprint_pads(fp)
        courtyard = mirror_box(fp.courtyard) if (fp.is_bottom and fp.courtyard) else fp.courtyard
        verdict = resolve_record(pads, fp.footprint_name, record, kicad_courtyard=courtyard)
        if verdict.rotation is None:
            skipped += 1
            continue
        checked += 1
        expected = expected_cpl_rotation(fp.placed_rotation, fp.is_bottom, verdict.rotation)
        actual = cpl_rot.get(fp.reference)
        if actual is None:
            continue
        modulus = 180.0 if verdict.non_polar and verdict.method != "shape" else 360.0
        apart = (expected - actual) % modulus
        if min(apart, modulus - apart) > 0.5:
            mismatches.append({
                "ref": fp.reference,
                "lcsc": fp.lcsc,
                "cpl_rot": actual,
                "jlc_rot": expected,
                "fit": verdict.fit,
            })
    return {"checked": checked, "skipped_no_data": skipped, "mismatches": mismatches}


def export_jlcpcb_package(
    board_dir: Path,
    out_dir: Path,
    jlc_fixtures: Path | None = None,
    jlc_cache: Path | None = None,
) -> dict:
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
        "--layers", detect_gerber_layers(pcb),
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
    jlc_check = verify_cpl_with_jlcfootprint(pcb, cpl_path, fixtures_dir=jlc_fixtures, cache_db=jlc_cache)
    return {"zip": zip_path, "bom": bom_path, "cpl": cpl_path, "rotations_adjusted": corrected, "jlc_check": jlc_check}


def main() -> None:
    ap = argparse.ArgumentParser(description="Export JLCPCB Gerber zip, BOM.csv, and rotation-corrected CPL.csv")
    ap.add_argument("board_dir", type=Path)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--jlc-fixtures", type=Path, default=None, help="Optional EasyEDA fixture JSON directory")
    ap.add_argument("--jlc-cache", type=Path, default=None, help="Optional jlcfootprint SQLite cache path")
    args = ap.parse_args()
    res = export_jlcpcb_package(args.board_dir.resolve(), args.out_dir.resolve(), args.jlc_fixtures, args.jlc_cache)
    print(f"JLCPCB package ready -> {args.out_dir}")
    print(f"  Gerbers: {res['zip'].name}")
    print(f"  BOM:     {res['bom'].name}")
    print(f"  CPL:     {res['cpl'].name} ({res['rotations_adjusted']} footprints rotation-corrected)")
    jc = res["jlc_check"]
    if jc["checked"] == 0 and jc["skipped_no_data"] == 0:
        print("  JLC XChk: skipped (0 LCSC fields in PCB)")
    else:
        print(f"  JLC XChk: {jc['checked']} checked, {jc['skipped_no_data']} missing data, {len(jc['mismatches'])} mismatch(es)")
        for mm in jc["mismatches"][:10]:
            print(f"    ! WARNING: {mm['ref']} ({mm['lcsc']}): CPL={mm['cpl_rot']} deg vs JLC={mm['jlc_rot']} deg (fit={mm['fit']})")


if __name__ == "__main__":
    main()
