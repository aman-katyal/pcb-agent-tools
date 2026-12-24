#!/usr/bin/env python3
"""
Local KiCad 10 PCB Audit Runner for Purdue ROV Boards.

Orchestrates kicad-cli ERC, DRC, BOM export, optional 3D renders,
shared KiCad parsing (`kicad_parse.py`), electrical/cross-board checks
(`electrical_checks.py`), and optional DigiKey BOM verification
(`verify_digikey_bom.py`).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dfm_checks import audit_dfm_and_dfa
from electrical_checks import audit_cross_board, audit_electrical_design, audit_schematics_and_bom
from kicad_parse import analyze_pcb, parse_bom, parse_drc, parse_erc
from layout_checks import LAYOUT_GEOMETRY_KEYS, audit_layout_quality, collect_layout_findings, format_geometry_summary
from verify_digikey_bom import _parse_digikey_csv, audit_digikey_bom

_LOCAL_APPDATA = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else None

DEFAULT_KICAD_PATHS = [
    Path(r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe"),
    *(
        [
            _LOCAL_APPDATA / "Programs" / "KiCad" / "10.0" / "bin" / "kicad-cli.exe",
            _LOCAL_APPDATA / "Programs" / "KiCad" / "9.0" / "bin" / "kicad-cli.exe",
            _LOCAL_APPDATA / "Programs" / "KiCad" / "8.0" / "bin" / "kicad-cli.exe",
        ]
        if _LOCAL_APPDATA
        else []
    ),
    Path(r"C:\Program Files\KiCad\9.0\bin\kicad-cli.exe"),
    Path(r"C:\Program Files\KiCad\8.0\bin\kicad-cli.exe"),
]


def find_kicad_cli() -> str:
    for candidate in DEFAULT_KICAD_PATHS:
        if candidate.exists():
            return str(candidate)
    found = shutil.which("kicad-cli")
    if found:
        return found
    sys.exit("ERROR: kicad-cli not found. Install KiCad 10 or add kicad-cli to PATH.")


def run_cmd(cmd: list[str], cwd: Path | None = None, check: bool = False) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["LANG"] = "en"
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=check,
    )


def discover_project(board_dir: Path) -> tuple[Path, Path, Path]:
    pros = sorted(board_dir.glob("*.kicad_pro"))
    if not pros:
        sys.exit(f"ERROR: No top-level *.kicad_pro found in {board_dir}")
    pro = pros[0]
    sch = pro.with_suffix(".kicad_sch")
    pcb = pro.with_suffix(".kicad_pcb")
    if not sch.exists() or not pcb.exists():
        sys.exit(f"ERROR: Expected matching {sch.name} and {pcb.name} in {board_dir}")
    return pro, sch, pcb


def default_report_names(board_dir: Path, out_dir: Path, suffix: str | None) -> tuple[Path, Path, Path]:
    if suffix is None:
        name_lower = board_dir.name.lower()
        suffix = "-charger" if "charg" in name_lower else ""
    return (
        out_dir / f"erc{suffix}-report.json",
        out_dir / f"drc{suffix}-report.json",
        out_dir / f"bom{suffix}.csv",
    )


def git_info(board_dir: Path, do_pull: bool) -> dict:
    info: dict = {"is_git": (board_dir / ".git").exists()}
    if not info["is_git"]:
        return info
    before = run_cmd(["git", "-C", str(board_dir), "rev-parse", "--short", "HEAD"]).stdout.strip()
    if do_pull:
        pull_res = run_cmd(["git", "-C", str(board_dir), "pull"])
        info["pull_rc"] = pull_res.returncode
        info["pull_summary"] = (pull_res.stdout.strip().splitlines() or [""])[-1]
    info["branch"] = run_cmd(["git", "-C", str(board_dir), "rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    info["head"] = run_cmd(["git", "-C", str(board_dir), "log", "-1", "--format=%h %s (%cs)"]).stdout.strip()
    after = run_cmd(["git", "-C", str(board_dir), "rev-parse", "--short", "HEAD"]).stdout.strip()
    info["updated"] = do_pull and before != after
    if info["updated"]:
        info["diff_stat"] = run_cmd(["git", "-C", str(board_dir), "diff", "--stat", f"{before}..{after}"]).stdout.strip()
    return info


def check_stale_csv_exports(board_dir: Path, sch_path: Path, fresh_bom_path: Path) -> list[str]:
    """Flag stale board-local *.csv exports older than *.kicad_sch or differing from freshly exported BOM."""
    warnings: list[str] = []
    sch_mtime = max((p.stat().st_mtime for p in board_dir.glob("*.kicad_sch")), default=sch_path.stat().st_mtime)
    fresh_bytes = fresh_bom_path.read_bytes() if fresh_bom_path.is_file() else b""
    for csv_path in sorted(board_dir.glob("*.csv")):
        if csv_path.resolve() == fresh_bom_path.resolve():
            continue
        reasons: list[str] = []
        if csv_path.stat().st_mtime + 1 < sch_mtime:
            reasons.append("older than *.kicad_sch")
        if fresh_bytes and csv_path.read_bytes() != fresh_bytes:
            reasons.append("differs from freshly exported BOM")
        if reasons:
            warnings.append(f"Stale board-local CSV '{csv_path.name}' ({', '.join(reasons)})")
    return warnings


def check_repo_hygiene(board_dir: Path) -> list[str]:
    warnings = []
    for d in sorted(board_dir.glob("*backups*")):
        warnings.append(f"Backup folder in repo: {d.name}")
    for f in sorted(board_dir.glob("untitled*")):
        warnings.append(f"Untitled file in repo: {f.name}")
    for f in sorted(board_dir.glob("*.dsn")) + sorted(board_dir.glob("*.ses")):
        warnings.append(f"Freerouting temp file: {f.name}")
    for f in sorted(board_dir.glob("fp-info-cache")):
        warnings.append(f"KiCad cache file: {f.name}")
    return warnings


def render_board(kicad_cli: str, pcb_path: Path, render_dir: Path, width: int, height: int) -> list[Path]:
    render_dir.mkdir(parents=True, exist_ok=True)
    outputs = []
    for side in ("top", "bottom"):
        out_png = render_dir / f"{pcb_path.stem}-{side}.png"
        res = run_cmd([
            kicad_cli, "pcb", "render",
            "--output", str(out_png),
            "--side", side,
            "--width", str(width),
            "--height", str(height),
            "--background", "opaque",
            "--quality", "basic",
            str(pcb_path),
        ])
        if res.returncode == 0 and out_png.exists():
            outputs.append(out_png)
        else:
            print(f"WARNING: Failed to render {side} view: {res.stderr.strip()}", file=sys.stderr)
    return outputs


def _tp_count(dfm_q: dict) -> int:
    tp = dfm_q.get("test_points")
    if isinstance(tp, dict):
        return int(tp.get("count", 0))
    return len(tp or [])


def print_report(
    board_dir: Path,
    kicad_ver: str,
    mode: str,
    git: dict,
    erc: dict,
    drc: dict,
    pcb: dict,
    sch_bom: dict,
    elec: dict,
    cross: list[str],
    hygiene: list[str],
    renders: list[Path],
    power_min_mm: float,
    digikey_bom: dict | None = None,
    show_filtered: bool = False,
    layout_q: dict | None = None,
    dfm_q: dict | None = None,
) -> None:
    print("=" * 64)
    print(f"BOARD AUDIT ({mode.upper()}): {board_dir.name}  (KiCad {kicad_ver})")
    if git.get("is_git"):
        print(f"Git: {git['branch']} @ {git['head']}")
        if git.get("updated"):
            print(f"Pulled updates:\n{git['diff_stat']}")
    print("=" * 64)

    print(f"\n[1] ERC: {erc['errors']} Errors, {erc['warnings']} Warnings")
    for k, c in erc["by_type"].items():
        print(f"    - {k}: {c}")
    for e in erc["error_details"][:10]:
        print(f"    ! ERROR: {e}")

    par = pcb["parity"]
    print(f"\n[2] Schematic <-> PCB Parity: {'IN SYNC' if par['in_sync'] else 'OUT OF SYNC'}")
    if not par["in_sync"]:
        for label, key in (
            ("Only in SCH", "only_in_sch"),
            ("Only in PCB", "only_in_pcb"),
            ("Value mismatches", "value_mismatches"),
            ("Footprint mismatches", "footprint_mismatches"),
        ):
            if par[key]:
                print(f"    - {label}: {par[key]}")

    print(f"\n[2.5] Schematic & BOM Sanity ({len(sch_bom['sheets'])} sheets, {sch_bom['bom_count']} BOM parts)")
    print(f"    - Sheets: {', '.join(sch_bom['sheets'])}")
    if sch_bom["placeholder_values"]:
        print(f"    - WARNING: Placeholder/generic BOM values ({len(sch_bom['placeholder_values'])}):")
        for ref, val, fp in sch_bom["placeholder_values"]:
            print(f"      * {ref}: value={val!r}, fp={fp}")
    else:
        print("    - Placeholder/generic BOM values: NONE")
    if sch_bom["missing_footprints"]:
        print(f"    - WARNING: Missing footprints ({len(sch_bom['missing_footprints'])}): {sch_bom['missing_footprints']}")

    if digikey_bom:
        print(f"\n[2.6] DigiKey BOM Cross-Check ({digikey_bom['matched_count']}/{digikey_bom['total_kicad_refs']} refs matched)")
        for label, key in (("CRITICAL", "critical"), ("OUT OF STOCK / LEAD TIME", "out_of_stock"), ("WARNINGS", "warnings")):
            if digikey_bom[key]:
                print(f"    - {label} ({len(digikey_bom[key])}):")
                for item in digikey_bom[key]:
                    print(f"      * {item}")
        if digikey_bom["missing_refs"]:
            print(f"    - UNMATCHED KICAD REFS: {digikey_bom['missing_refs']}")

    print(f"\n[3] DRC: {drc['errors']} Errors, {drc['warnings']} Warnings, {drc['unconnected']} Unconnected")
    for k, c in drc["by_type"].items():
        print(f"    - {k}: {c}")
    if drc["error_details"]:
        print(f"    Detailed Errors (showing up to 15 of {len(drc['error_details'])}):")
        for e in drc["error_details"][:15]:
            print(f"      * {e}")
    if drc["non_silk_warnings"]:
        print("    Non-Silk Warnings:")
        for w in drc["non_silk_warnings"][:10]:
            print(f"      * {w}")
    if drc["unconnected"]:
        print(f"    Unconnected by net: {drc['unconnected_by_net']}")
        for u in drc["non_gnd_unconnected"][:10]:
            print(f"      * Non-GND unrouted: {u}")

    outline = pcb["outline_mm"]
    out_str = f"{outline[0]:.2f} x {outline[1]:.2f} mm ({outline[0]/25.4:.2f}\" x {outline[1]/25.4:.2f}\")" if outline else "MISSING"
    print("\n[4] Layout, Power & Mechanical Checks")
    print(f"    - Layers: {pcb['copper_layers']} | Segments: {pcb['segments']} ({pcb['segments_by_layer']}) | Vias: {pcb['vias']}")
    filt = pcb.get("filtered", {})
    td_skipped = filt.get("teardrop_zones", 0)
    print(f"    - Pour Zones: {len(pcb['zones'])} (skipped {td_skipped} teardrops) {pcb['zones']} | GND Zone: {'YES' if pcb['has_gnd_zone'] else 'MISSING!'}")
    if pcb.get("island_mode_keep_zones"):
        imz = pcb["island_mode_keep_zones"]
        print(f"    - WARNING: {len(imz)} copper pour zones keep isolated islands (island_removal_mode 1); change to 0 unless deliberate: {imz}")
    print(f"    - Outline: {out_str} | Mounting Holes: {len(pcb['mounting_holes'])} {pcb['mounting_holes']}")
    stubs = filt.get("short_power_stubs", [])
    supp_note = (
        f"skipped {len(stubs)} <2.5mm stubs, "
        f"{filt.get('low_current_rails', 0)} 3.3V segs, "
        f"{filt.get('sense_bias_nets', 0)} BATP/REGN segs"
    )
    if pcb["thin_power_nets"]:
        print(f"    - WARNING: High-current nets with traces < {power_min_mm} mm (length >= 2.5 mm; {supp_note}):")
        for net, info in pcb["thin_power_nets"].items():
            print(f"      * {net}: min={info['min_mm']} mm ({info['thin_segments']} segs) | all={info['all_widths']}")
            for ex in info.get("examples", []):
                print(f"          - {ex}")
    else:
        print(f"    - High-current trace widths: OK (>= {power_min_mm} mm; {supp_note})")
    if show_filtered and stubs:
        print(f"    - Filtered <2.5mm high-current stubs ({len(stubs)}):")
        for s in stubs:
            print(f"        ~ {s}")

    if layout_q:
        print("\n[4.2] Layout & Trace-Shape Quality")
        aa = layout_q["acute_angles"]
        ra = layout_q.get("right_angles", [])
        no = layout_q["non_octilinear"]
        vp = layout_q["via_in_pad"]
        pp = layout_q["power_polygons"]
        cb = layout_q.get("copper_balance", {})
        sws = layout_q.get("signal_width_steps", [])
        ncw = layout_q.get("netclass_widths", [])
        rpc = layout_q.get("return_path_continuity", [])
        swl = layout_q.get("switching_loops", [])
        sz = layout_q.get("stale_zones", [])
        rft = layout_q.get("redundant_fat_traces", [])
        ppa = layout_q.get("padless_pour_artifacts", [])
        obt = layout_q.get("overlapping_blob_traces", [])
        mrv = layout_q.get("missing_return_vias", [])
        print(f"    - Acute angles (<85 deg): {len(aa)} | Non-octilinear (>2.5 deg off 45): {len(no)} | Via-in-pad (<=0.25mm): {len(vp)}")
        print(f"    - Right angles (non-T ~90 deg bare-copper): {len(ra)} (style/current-crowding, not DRC)")
        for d in layout_q["diff_pairs"]:
            flags = []
            if d.get("signal_class") == "bc12_detect":
                flags.append("BC1.2-ONLY")
            if d.get("layer_mismatch"):
                flags.append("LAYER-MISMATCH")
            if d.get("via_mismatch"):
                flags.append("VIA-MISMATCH")
            if d.get("intruders"):
                flags.append(f"{len(d['intruders'])} INTRUDER(S)")
            if d.get("gap_exceeds_2w"):
                flags.append(f"GAP>2W({d['max_gap_mm']}mm)")
            if d.get("width_exceeds_2h"):
                flags.append(f"W>2H({d['max_width_mm']}mm)")
            suffix = f" [{' '.join(flags)}]" if flags else ""
            print(f"    - Diff Pair {d['pos_net']} / {d['neg_net']}: {d['pos_len_mm']} vs {d['neg_len_mm']} mm (skew {d['skew_mm']} mm, vias {d['pos_vias']}/{d['neg_vias']}){suffix}")
        print(f"    - Outer Cu Power Polygons: {pp['with_outer_polygon'] or 'NONE'} | Trace-only power nets: {len(pp['trace_only'])} {pp['trace_only'][:8]}")
        ts = layout_q.get("tee_stubs", [])
        print(f"    - Teardrops: {layout_q.get('teardrop_count', 0)} | Missing HS Return Vias (>3mm): {len(mrv)} | Tee stubs (>2mm): {len(ts)} | Signal width steps: {len(sws)} | Cu Density: {cb.get('by_layer_pct', {})}")
        if cb.get("pour_nets_by_layer"):
            print(f"    - Pour Nets by Layer: {cb['pour_nets_by_layer']}")
        print(f"    - Netclass violations: {len(ncw)} | Unreferenced HS trace runs (>2mm): {len(rpc)} | Oversized SW loops (>80mm2): {len(swl)} | Stale zones: {len(sz)}")
        print(f"    - Redundant fat traces: {len(rft)} | Padless pour artifacts: {len(ppa)} | Stacked/blob traces: {len(obt)}")
        findings = layout_q.get("findings") or collect_layout_findings(layout_q)
        by_check: dict[str, list[dict]] = {}
        for f in findings:
            if f["kind"] == "trace_only_power":
                continue
            by_check.setdefault(f["check"], []).append(f)
        for check, items in by_check.items():
            sev = "NOTE" if all(i["severity"] == "info" for i in items) else "WARNING"
            print(f"      * {sev}: {check} ({len(items)}):")
            for item in items[:15]:
                loc = f" @ ({item['x']},{item['y']})" if item["x"] is not None else ""
                lay = f" on {item['layer']}" if item["layer"] else ""
                net = item["net"] or "(board)"
                print(f"          - [{item['kind']}] {net}{lay}{loc}: {item['message']}")
            if len(items) > 15:
                print(f"          - ... and {len(items) - 15} more")

    if dfm_q:
        print("\n[4.3] DFM, DFA & Fab Readiness (JLCPCB 4L)")
        j = dfm_q["jlcpcb_dfm"]
        print(f"    - JLCPCB 4L Floors: <0.10mm traces={j['traces_below_0_10mm']}, <0.20mm drills={j['vias_drill_below_0_20mm']}, <0.15mm annular={j['vias_annular_below_0_15mm']}, small silk={j['silk_below_jlcpcb_floor']}")
        esd = dfm_q["esd_placement"]
        esd_str = f"OK ({esd['esd_ref']} {esd['dist_esd_mm']}mm < {esd['mcu_ref']} {esd['dist_mcu_mm']}mm)" if esd.get("checked") and esd["ok"] else ("FAIL" if esd.get("checked") else "N/A")
        tp = dfm_q["test_points"]
        print(f"    - USB ESD Order: {esd_str} | Tombstoning risks (0402/0603): {len(dfm_q['tombstoning_risk'])} | Test Points: {tp['count']}")
        m3 = dfm_q.get("mounting_keepout", [])
        dp = dfm_q.get("decoupling_proximity", [])
        dl = dfm_q.get("decoupling_loops", [])
        lp = dfm_q.get("land_pattern_mismatches", [])
        ep = dfm_q.get("exposed_pad_paste", [])
        m3d = dfm_q.get("models_3d", {})
        print(f"    - 3D Models: {m3d.get('ok', 0)} OK, {len(m3d.get('missing', []))} missing, {len(m3d.get('broken', []))} broken, {len(m3d.get('scaled', []))} scaled | M3 Keepout hits: {len(m3)} | Far decoupling: {len(dp)} | Bad decoup loops: {len(dl)} | Land-pattern mismatches: {len(lp)} | Solid EP paste: {len(ep)}")
        for hit in m3[:10]:
            print(f"      * WARNING: M3 keepout (<3.2mm): {hit['kind']} [{hit['net']}] @ ({hit['x']},{hit['y']}) dist={hit['dist_mm']}mm")
        for d in dp[:10]:
            print(f"      * WARNING: Far decoupling (>6.5mm): {d['ic']} ({d['rail']}) nearest {d['nearest_cap']} = {d['dist_mm']}mm")
        for d in dl[:10]:
            vd = f"{d['cap_to_gnd_via_mm']}mm" if d["cap_to_gnd_via_mm"] is not None else "n/a"
            print(f"      * WARNING: Decoupling loop: {d['ic']}.{d['pin']} ({d['rail']}) -> {d['cap']} = {d['pin_to_cap_mm']}mm, GND via = {vd}")
        for m in lp[:10]:
            print(f"      * CRITICAL: Land-pattern mismatch on {m['ref']} ({m['mpn']} vs {m['footprint']}): {', '.join(m['diffs'])} ({m['source']})")
        for rh in dfm_q.get("refdes_silk_hygiene", [])[:10]:
            print(f"      * WARNING: Refdes/silk hygiene [{rh['kind']}]: {rh['message']}")
        for e in ep[:10]:
            print(f"      * WARNING: Unsegmented exposed-pad paste: {e['ref']} ({e['size_mm'][0]}x{e['size_mm'][1]}mm)")
        for ev in dfm_q.get("ep_thermal_vias", [])[:10]:
            print(f"      * WARNING: Sparse thermal vias in GND EP: {ev['ref']} ({ev['size_mm'][0]}x{ev['size_mm'][1]}mm, {ev['via_count']} vias)")
        for ev in dfm_q.get("esd_vias", [])[:10]:
            print(f"      * WARNING: Via in ESD clamp path ({ev['conn']}->{ev['esd']} [{ev['net']}]) @ ({ev['x']},{ev['y']})")
        so = dfm_q.get("silk_orientations", {})
        if so and not so.get("ok", True):
            print(f"      * WARNING: Silkscreen uses >2 orientations (mod 180): {so.get('counts', {})}")
        for sl in dfm_q.get("silk_legend_sizes", [])[:10]:
            print(f"      * WARNING: Undersized silk [{sl['kind']}] '{sl['label']}' on {sl['layer']}: h={sl['height_mm']}mm t={sl['thickness_mm']}mm (<0.635/0.10mm)")
        if m3d.get("missing") or m3d.get("broken"):
            print(f"      * WARNING: 3D model gaps: missing={m3d.get('missing', [])[:10]} broken={m3d.get('broken', [])[:10]}")
        for sm in m3d.get("scaled", [])[:10]:
            print(f"      * WARNING: Non-unity 3D model scale: {sm['ref']} {sm['model']} scale={sm['scale']}")

    print("\n[4.5] Electrical & Cross-Board Deterministic Checks")
    if elec["findings"]:
        print(f"    - Electrical Design Findings ({len(elec['findings'])}):")
        for f in elec["findings"]:
            print(f"      * {f}")
    else:
        print("    - Electrical Design Findings: NONE")
    if elec.get("rule_findings"):
        print(f"    - Rule / Netclass / Project Settings Findings ({len(elec['rule_findings'])}):")
        for f in elec["rule_findings"]:
            print(f"      * {f}")
    if elec.get("config_findings"):
        print(f"    - IC Config & USB-C Checks ({len(elec['config_findings'])}):")
        for f in elec["config_findings"]:
            print(f"      * {f}")
    if cross:
        print(f"    - Cross-Board Issues ({len(cross)}):")
        for c in cross:
            print(f"      * {c}")

    if hygiene:
        print(f"\n[5] Repo Hygiene Warnings ({len(hygiene)})")
        for h in hygiene:
            print(f"    - {h}")

    if renders:
        print("\n[6] 3D Renders Generated")
        for r in renders:
            print(f"    - {r}")

    m3d = (dfm_q or {}).get("models_3d", {})
    par = pcb.get("parity", {})
    parity_status = "IN SYNC" if par.get("in_sync", True) else "OUT OF SYNC"
    lq = layout_q or {}
    dq = dfm_q or {}
    print("\n[SUMMARY]")
    print(f"  Board      : {board_dir.name} ({git.get('head', git.get('commit', '?'))})")
    print(f"  ERC / DRC  : {erc['errors']}E/{erc['warnings']}W | {drc['errors']}E/{drc['warnings']}W | Unconnected: {drc['unconnected']} | Parity: {parity_status}")
    print(f"  Geometry   : {format_geometry_summary(lq)}")
    print(f"  DFM / Mech : TestPoints={_tp_count(dq)} | 3D_OK={m3d.get('ok', 0)} | 3D_Unverified={m3d.get('unverified', 0)} | 3D_Missing={len(m3d.get('missing', []))} | 3D_Broken={len(m3d.get('broken', []))} | 3D_Scaled={len(m3d.get('scaled', []))}")
    print(f"  Elec / Peer: Electrical={len(elec['findings'])} | CrossBoard={len(cross)} | Hygiene={len(hygiene)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Local KiCad 10 PCB Audit Runner")
    parser.add_argument("board_dir", type=Path, help="Path to KiCad board directory")
    parser.add_argument("--pull", action="store_true", help="Run git pull before auditing")
    parser.add_argument("--out-dir", type=Path, default=Path("docs"), help="Output directory for JSON/BOM reports")
    parser.add_argument("--suffix", type=str, default=None, help="Report filename suffix (e.g. '-charger')")
    parser.add_argument("--render", action="store_true", help="Render top/bottom 3D PNGs via kicad-cli")
    parser.add_argument("--render-size", type=str, default="1200x1200", help="Render WxH (default: 1200x1200)")
    parser.add_argument("--power-min-mm", type=float, default=0.5, help="Min power-rail trace width in mm")
    parser.add_argument("--mode", choices=["full", "diff"], default="full", help="Audit mode: 'full' or 'diff'")
    parser.add_argument("--peer", type=Path, default=None, help="Peer board directory for cross-board checks")
    parser.add_argument("--digikey-bom", type=Path, default=None, help="Optional DigiKey Cart/BOM CSV to cross-check")
    parser.add_argument("--show-filtered", action="store_true", help="Print suppressed <2.5mm high-current stubs")
    parser.add_argument("--json-summary", action="store_true", help="Print JSON summary to stdout instead of text")
    parser.add_argument("--fail-on-drc", action="store_true", help="Exit 1 if DRC errors > 0 or unconnected > 0")
    parser.add_argument("--fail-on-quality", action="store_true", help="Exit 1 if bare-minimum quality bar has violations")
    args = parser.parse_args()

    board_dir = args.board_dir.resolve()
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    kicad_cli = find_kicad_cli()
    kicad_ver = run_cmd([kicad_cli, "--version"]).stdout.strip()

    git = git_info(board_dir, args.pull)
    _, sch_path, pcb_path = discover_project(board_dir)
    erc_path, drc_path, bom_path = default_report_names(board_dir, out_dir, args.suffix)

    r_erc = run_cmd([kicad_cli, "sch", "erc", "--output", str(erc_path), "--format", "json", str(sch_path)])
    drc_cmd = [kicad_cli, "pcb", "drc", "--output", str(drc_path), "--format", "json"]
    if sch_path and sch_path.is_file():
        drc_cmd.append("--schematic-parity")
    drc_cmd.append(str(pcb_path))
    r_drc = run_cmd(drc_cmd)
    r_bom = run_cmd([kicad_cli, "sch", "export", "bom", "--output", str(bom_path), str(sch_path)])

    incomplete_layers: list[str] = []
    if r_erc.returncode != 0 or not erc_path.exists():
        incomplete_layers.append("ERC")
    if r_drc.returncode not in (0, 5) or not drc_path.exists():
        incomplete_layers.append("DRC")
    if r_bom.returncode != 0 or not bom_path.exists():
        incomplete_layers.append("BOM")

    sfx = args.suffix if args.suffix is not None else ("-charger" if "charg" in board_dir.name.lower() else "")
    dk_path = args.digikey_bom.resolve() if args.digikey_bom else None
    if dk_path is None:
        auto_dk = out_dir / f"digikey-bom{sfx}.csv"
        if auto_dk.is_file():
            dk_path = auto_dk

    digikey_bom = audit_digikey_bom(dk_path, bom_path, pcb_path) if dk_path and bom_path.exists() else None
    dk_rows = _parse_digikey_csv(dk_path) if dk_path and dk_path.is_file() else None

    erc = parse_erc(erc_path) if erc_path.exists() else {"errors": 0, "warnings": 0, "by_type": {}, "error_details": [], "warning_details": []}
    drc = parse_drc(drc_path) if drc_path.exists() else {"errors": 0, "warnings": 0, "unconnected": 0, "by_type": {}, "error_details": [], "non_silk_warnings": [], "unconnected_by_net": {}, "non_gnd_unconnected": []}
    bom = parse_bom(bom_path) if bom_path.exists() else {}
    sch_bom = audit_schematics_and_bom(board_dir, bom)
    pcb = analyze_pcb(pcb_path, bom, args.power_min_mm)
    layout_q = audit_layout_quality(pcb_path)
    geom_cache = layout_q.pop("_geom", None)
    dfm_q = audit_dfm_and_dfa(pcb_path, geom=geom_cache, digikey_rows=dk_rows)
    elec = audit_electrical_design(pcb_path, bom)
    cross = audit_cross_board(board_dir.name, pcb, elec, args.peer, discover_project) if args.peer else []
    stale_csvs = check_stale_csv_exports(board_dir, sch_path, bom_path)
    hygiene = check_repo_hygiene(board_dir) + stale_csvs

    renders: list[Path] = []
    if args.render:
        w, h = map(int, args.render_size.lower().split("x"))
        renders = render_board(kicad_cli, pcb_path, out_dir / "renders" / board_dir.name, w, h)

    summary_payload = {
        "board": board_dir.name,
        "mode": args.mode,
        "kicad_version": kicad_ver,
        "git": git,
        "erc": {"errors": erc["errors"], "warnings": erc["warnings"]},
        "drc": {"errors": drc["errors"], "warnings": drc["warnings"], "unconnected": drc["unconnected"]},
        "parity_in_sync": bool(pcb.get("parity", {}).get("in_sync", True)),
        "geometry": {key: len(layout_q.get(key, [])) for _label, key in LAYOUT_GEOMETRY_KEYS},
        "layout_finding_count": len(layout_q.get("findings", [])),
        "dfm": {
            "test_points": _tp_count(dfm_q),
            "models_3d_ok": dfm_q.get("models_3d", {}).get("ok", 0),
            "models_3d_unverified": dfm_q.get("models_3d", {}).get("unverified", 0),
            "models_3d_missing": len(dfm_q.get("models_3d", {}).get("missing", [])),
            "models_3d_broken": len(dfm_q.get("models_3d", {}).get("broken", [])),
            "models_3d_scaled": len(dfm_q.get("models_3d", {}).get("scaled", [])),
            "decoupling_loops": len(dfm_q.get("decoupling_loops", [])),
            "land_pattern_mismatches": len(dfm_q.get("land_pattern_mismatches", [])),
        },
        "digikey_critical": len(digikey_bom["critical"]) if digikey_bom else None,
        "incomplete_layers": incomplete_layers,
        "stale_csv": stale_csvs,
        "electrical_findings": len(elec["findings"]),
        "rule_findings": len(elec.get("rule_findings", [])),
        "config_findings": len(elec.get("config_findings", [])),
        "cross_board_issues": len(cross),
        "hygiene_warnings": len(hygiene),
    }
    (out_dir / f"audit-summary{sfx}.json").write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")

    if args.json_summary:
        print(json.dumps({
            "board": board_dir.name,
            "mode": args.mode,
            "kicad_version": kicad_ver,
            "git": git,
            "erc": erc,
            "drc": drc,
            "sch_bom": sch_bom,
            "pcb": pcb,
            "layout_quality": layout_q,
            "dfm_dfa": dfm_q,
            "electrical": elec,
            "cross_board": cross,
            "digikey_bom": digikey_bom,
            "hygiene": hygiene,
            "renders": [str(r) for r in renders],
        }, indent=2))
    else:
        print_report(board_dir, kicad_ver, args.mode, git, erc, drc, pcb, sch_bom, elec, cross, hygiene, renders, args.power_min_mm, digikey_bom, args.show_filtered, layout_q, dfm_q)
        if incomplete_layers:
            print(f"\n[!] AUDIT INCOMPLETE: failed layers = {incomplete_layers}")

    if incomplete_layers:
        print(f"\n[!] AUDIT INCOMPLETE: failed layers = {incomplete_layers}", file=sys.stderr)
        sys.exit(2)
    if args.fail_on_drc and (drc["errors"] > 0 or drc["unconnected"] > 0):
        sys.exit(1)
    if args.fail_on_quality:
        quality_hits: list[str] = []
        if drc["errors"] > 0 or drc["unconnected"] > 0:
            quality_hits.append(f"drc={drc['errors']}E/{drc['unconnected']}unconn")
        for vtype in ("track_dangling", "via_dangling", "hole_to_hole"):
            if drc["by_type"].get(vtype, 0) > 0:
                quality_hits.append(f"{vtype}={drc['by_type'][vtype]}")
        for key in ("acute_angles", "right_angles", "non_octilinear", "padless_pour_artifacts", "overlapping_blob_traces"):
            if layout_q.get(key):
                quality_hits.append(f"{key}={len(layout_q[key])}")
        crowded = [h for h in dfm_q.get("refdes_silk_hygiene", []) if h.get("kind") == "crowded_refdes"]
        if crowded:
            quality_hits.append(f"crowded_refdes={len(crowded)}")
        if quality_hits:
            print(f"\n[!] QUALITY GATE FAILED: {', '.join(quality_hits)}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
