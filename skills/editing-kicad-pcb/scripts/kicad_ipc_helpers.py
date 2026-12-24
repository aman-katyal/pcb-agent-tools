"""Reusable KiCad 10 live IPC helpers (kipy) for safe placement, via-in-pad checks, and DRC-safe track widening."""

import argparse
import fnmatch
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

from kipy import KiCad
from kipy.proto.board.board_types_pb2 import BoardLayer

_LOCAL_APPDATA = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else None
_KICAD_BIN_DIRS = [
    Path(r"C:\Program Files\KiCad\10.0\bin"),
    *([_LOCAL_APPDATA / "Programs" / "KiCad" / "10.0" / "bin"] if _LOCAL_APPDATA else []),
]


def find_kicad_cli() -> str:
    for d in _KICAD_BIN_DIRS:
        c = d / "kicad-cli.exe"
        if c.exists():
            return str(c)
    found = shutil.which("kicad-cli")
    if found:
        return found
    sys.exit("ERROR: kicad-cli not found.")


# Board text is cheaper and more portable than loading pcbnew for a before/after diff.
_SEGMENT_RE = re.compile(
    r"\(segment\s+\(start\s+([-\d.]+)\s+([-\d.]+)\)\s+\(end\s+([-\d.]+)\s+([-\d.]+)\)\s+"
    r"\(width\s+([-\d.]+)\)\s+\(layer\s+\"([^\"]+)\"\)\s+\(net\s+\"([^\"]*)\"\)",
    re.S,
)
_VIA_RE = re.compile(
    r"\(via\s+\(at\s+([-\d.]+)\s+([-\d.]+)\)\s+\(size\s+([-\d.]+)\)\s+\(drill\s+([-\d.]+)\)\s+"
    r"\(layers\s+\"([^\"]+)\"\s+\"([^\"]+)\"\)\s+(?:(?:\((?:capping|filling|tenting|free|locked|remove_unused_layers|keep_end_layers)\b[^)]*\))\s+)*\(net\s+\"([^\"]*)\"\)",
    re.S,
)


def net_copper_stats(pcb_path: Path, nets: list[str]) -> dict[str, dict]:
    """Count segments, length, widths, and vias per net from the on-disk board."""
    wanted = set(nets)
    stats: dict[str, dict] = {
        net: {"segments": 0, "length_mm": 0.0, "widths": set(), "vias": 0} for net in nets
    }
    text = Path(pcb_path).read_text(encoding="utf-8", errors="replace")
    for match in _SEGMENT_RE.finditer(text):
        x1, y1, x2, y2, width, _layer, net = match.groups()
        if net not in wanted:
            continue
        entry = stats[net]
        entry["segments"] += 1
        entry["length_mm"] += math.hypot(float(x2) - float(x1), float(y2) - float(y1))
        entry["widths"].add(float(width))
    for match in _VIA_RE.finditer(text):
        net = match.group(7)
        if net in wanted:
            stats[net]["vias"] += 1
    return stats


def print_net_delta(before: dict[str, dict], after: dict[str, dict]) -> None:
    """Show exactly what a router pass changed, so silent width jumps are visible."""
    if not before:
        return
    print("Net copper before -> after:")
    for net in before:
        b, a = before[net], after.get(net, before[net])
        bw = "/".join(f"{w:g}" for w in sorted(b["widths"])) or "-"
        aw = "/".join(f"{w:g}" for w in sorted(a["widths"])) or "-"
        flags = []
        if a["segments"] != b["segments"]:
            flags.append(f"segs {b['segments']}->{a['segments']}")
        if abs(a["length_mm"] - b["length_mm"]) >= 0.01:
            flags.append(f"len {b['length_mm']:.2f}->{a['length_mm']:.2f}mm")
        if a["widths"] != b["widths"]:
            flags.append(f"width {bw}->{aw}mm")
        if a["vias"] != b["vias"]:
            flags.append(f"vias {b['vias']}->{a['vias']}")
        print(f"  {net}: " + (", ".join(flags) if flags else "unchanged"))


def _refill(pcb_path: Path, island_mode: int) -> None:
    """Run the headless zone filler, honouring the board's own island setting by default."""
    refill_py = Path(__file__).resolve().parents[2] / "auditing-pcb-design" / "scripts" / "refill_zones.py"
    command = [sys.executable, str(refill_py), str(pcb_path), "--check-drc"]
    if island_mode >= 0:
        command.extend(["--island-mode", str(island_mode)])
    result = subprocess.run(command, capture_output=True, text=True)
    print(result.stdout.strip())
    if result.returncode != 0:
        sys.exit(result.stderr.strip() or f"ERROR: refill_zones.py exited {result.returncode}")


def _reload_gui(required: bool = False) -> None:
    try:
        KiCad().get_board().revert()
        print("Reloaded board in KiCad GUI.")
    except Exception as exc:
        if required:
            sys.exit(f"ERROR: KiCad IPC unavailable: {exc}")
        print(f"Note: GUI reload skipped ({exc})")


def cmd_status(_args: argparse.Namespace) -> None:
    b = KiCad().get_board()
    fps = b.get_footprints()
    by_ref = defaultdict(list)
    for f in fps:
        by_ref[f.reference_field.text.value].append(f)
    dups = {r: len(v) for r, v in by_ref.items() if len(v) > 1}
    print(f"Board: {b.name} | footprints={len(fps)} | tracks={len(b.get_tracks())} | vias={len(b.get_vias())} | zones={len(b.get_zones())}")
    if dups:
        print(f"WARNING: Duplicate footprint references: {dups}")
    else:
        print("Duplicate footprint references: NONE")


def cmd_free_grid(args: argparse.Namespace) -> None:
    b = KiCad().get_board()
    exclude = set(args.exclude or [])
    obs: list[tuple[float, float, float, float]] = []
    for f in b.get_footprints():
        if f.reference_field.text.value in exclude:
            continue
        bb = b.get_item_bounding_box(f)
        obs.append((bb.pos.x / 1e6, bb.pos.y / 1e6, (bb.pos.x + bb.size.x) / 1e6, (bb.pos.y + bb.size.y) / 1e6))

    if args.include_fcu_tracks:
        for t in b.get_tracks():
            if t.layer == BoardLayer.BL_F_Cu:
                obs.append((
                    min(t.start.x, t.end.x) / 1e6 - 0.6,
                    min(t.start.y, t.end.y) / 1e6 - 0.6,
                    max(t.start.x, t.end.x) / 1e6 + 0.6,
                    max(t.start.y, t.end.y) / 1e6 + 0.6,
                ))

    hw, hh = args.w / 2.0, args.h / 2.0
    xs = list(range(int(args.x0), int(args.x1) + 1, args.step))
    print(f"Free {args.w}x{args.h}mm grid (x={xs[0]}..{xs[-1]} step {args.step}, fcu_tracks={args.include_fcu_tracks}):")
    for y in range(int(args.y0), int(args.y1) + 1, args.step):
        row = []
        for x in xs:
            hit = any(not (x + hw < x0 or x - hw > x1 or y + hh < y0 or y - hh > y1) for x0, y0, x1, y1 in obs)
            row.append("." if not hit else "#")
        print(f"y={y:3d}: " + "".join(row))


def cmd_check_via_in_pad(args: argparse.Namespace) -> None:
    b = KiCad().get_board()
    smd_pads = []
    for f in b.get_footprints():
        ref = f.reference_field.text.value
        bb = b.get_item_bounding_box(f)
        smd_pads.append((ref, bb.pos.x / 1e6, bb.pos.y / 1e6, (bb.pos.x + bb.size.x) / 1e6, (bb.pos.y + bb.size.y) / 1e6))

    hits = []
    for p in b.get_pads():
        # Check vias near individual pads
        px, py = p.position.x / 1e6, p.position.y / 1e6
        for v in b.get_vias():
            vx, vy = v.position.x / 1e6, v.position.y / 1e6
            d = math.hypot(vx - px, vy - py)
            if d <= args.tol_mm:
                hits.append((v.id.value, v.net.name if v.net else "", vx, vy, p.net.name if p.net else "", d))
    if not hits:
        print("Via-in-pad check: CLEAN (0 vias within tolerance of pads)")
    else:
        print(f"Via-in-pad check: {len(hits)} hit(s):")
        for vid, vnet, vx, vy, pnet, d in hits:
            print(f"  via {vid} net={vnet!r} @ ({vx:.3f},{vy:.3f}) dist={d:.3f}mm from pad net={pnet!r}")


def cmd_widen_nets(args: argparse.Namespace) -> None:
    b = KiCad().get_board()
    target_nm = int(round(args.width_mm * 1e6))
    targets = set(args.nets)
    orig_widths = {}
    to_update = []

    commit = b.begin_commit()
    for t in b.get_tracks():
        nm = t.net.name if t.net else ""
        if nm in targets and t.width < target_nm:
            orig_widths[t.id.value] = t.width
            t.width = target_nm
            to_update.append(t)

    if not to_update:
        b.drop_commit(commit)
        print("No track segments below target width.")
        return

    b.update_items(to_update)
    b.push_commit(commit, f"Widen {sorted(targets)} to {args.width_mm}mm")
    b.save()
    print(f"Widened {len(to_update)} segment(s) to {args.width_mm}mm.")
    if args.reload:
        _reload_gui()

    if not args.safe_drc:
        return

    pcb_path = Path(b.document.project.path) / b.name
    kicad_cli = find_kicad_cli()
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        out_json = Path(tf.name)
    try:
        subprocess.run([kicad_cli, "pcb", "drc", "--format", "json", "--output", str(out_json), str(pcb_path)], capture_output=True, check=False)
        data = json.loads(out_json.read_text(encoding="utf-8"))
        bad_uuids = {
            it["uuid"]
            for v in data.get("violations", [])
            if v.get("severity") == "error"
            for it in v.get("items", [])
            if it.get("uuid")
        }
    finally:
        out_json.unlink(missing_ok=True)

    revert_list = []
    commit2 = b.begin_commit()
    for t in b.get_tracks():
        uid = t.id.value
        if uid in bad_uuids and uid in orig_widths:
            t.width = orig_widths[uid]
            revert_list.append(t)
    if revert_list:
        b.update_items(revert_list)
        b.push_commit(commit2, "Revert colliding pad-entry track widths")
        b.save()
        print(f"Reverted {len(revert_list)} colliding segment(s) to original width.")
    else:
        b.drop_commit(commit2)
        print("Safe DRC check: 0 colliding segments.")


def cmd_grid_route(args: argparse.Namespace) -> None:
    """Route a point-to-point octilinear 45-deg trace using grid_router.py (pcbnew)."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    grid_py = Path(__file__).resolve().parent / "grid_router.py"
    kicad_py = str(Path(find_kicad_cli()).parent / "python.exe")
    out_pcb = Path(args.out).resolve() if args.out else pcb
    before = net_copper_stats(pcb, [args.net])
    cmd = [
        kicad_py, str(grid_py), str(pcb),
        "--net", args.net,
        "--from", str(args.src[0]), str(args.src[1]),
        "--to", str(args.dst[0]), str(args.dst[1]),
        "--start-layers", *args.start_layers,
        "--goal-layers", *args.goal_layers,
        "--grid", str(args.grid),
        "--margin", str(args.margin),
        "--bcu-penalty", str(args.bcu_penalty),
        "--out", str(out_pcb),
    ]
    if args.bbox is not None:
        cmd.extend(["--bbox", *[str(v) for v in args.bbox]])
    if args.width is not None:
        cmd.extend(["--width", str(args.width)])
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.returncode != 0:
        if res.stderr.strip():
            print(res.stderr.strip(), file=sys.stderr)
        sys.exit(res.returncode)
    print_net_delta(before, net_copper_stats(out_pcb, [args.net]))
    if args.reload and out_pcb == pcb:
        _reload_gui()


def cmd_clean_dangling(args: argparse.Namespace) -> None:
    b = KiCad().get_board()
    pcb_path = Path(b.document.project.path) / b.name
    kicad_cli = find_kicad_cli()
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        out_json = Path(tf.name)
    try:
        subprocess.run([kicad_cli, "pcb", "drc", "--format", "json", "--output", str(out_json), str(pcb_path)], capture_output=True, check=False)
        data = json.loads(out_json.read_text(encoding="utf-8"))
        uuids = {
            it["uuid"]
            for v in data.get("violations", [])
            if v.get("type") in ("track_dangling", "via_dangling")
            for it in v.get("items", [])
            if it.get("uuid")
        }
    finally:
        out_json.unlink(missing_ok=True)

    if not uuids:
        print("Dangling copper: NONE")
        return
    items = [x for x in (*b.get_tracks(), *b.get_vias()) if x.id.value in uuids]
    if not items:
        print("Dangling copper: NONE matching live IDs")
        return
    c = b.begin_commit()
    b.remove_items(items)
    b.push_commit(c, f"Remove {len(items)} dangling track/via item(s)")
    b.save()
    print(f"Removed {len(items)} dangling track/via item(s).")
    if args.reload:
        _reload_gui()


def _is_power_or_gnd_net(name: str) -> bool:
    if not name or name == "GND" or name.startswith("unconnected-"):
        return True
    return bool(re.search(
        r"(?:^|/|\b)(?:GND|AGND|PGND|VBUS|VBAT|VIN\d*|SW\d*|\+?\d+(?:\.\d+)?\s*V)(?:$|/|\b)",
        name,
        re.IGNORECASE,
    ))


def _manhattan_mst_len(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 2:
        return 0.0
    used = {0}
    total = 0.0
    while len(used) < len(pts):
        best = float("inf")
        best_j = -1
        for i in used:
            xi, yi = pts[i]
            for j in range(len(pts)):
                if j in used:
                    continue
                d = abs(xi - pts[j][0]) + abs(yi - pts[j][1])
                if d < best:
                    best = d
                    best_j = j
        used.add(best_j)
        total += best
    return total


def _parse_pad_positions(pcb_text: str) -> dict[str, list[tuple[float, float]]]:
    """Extract absolute (x, y) pad positions per net directly from .kicad_pcb text."""
    by_net: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for m in re.finditer(
        r'\(footprint\s+"[^"]+"(.*?)(?=\n\t\(footprint\s+|\n\t\(gr_|\n\t\(segment|\n\t\(via|\n\t\(zone|\Z)',
        pcb_text,
        re.S,
    ):
        body = m.group(1)
        header = body.split("(pad ", 1)[0]
        at_m = re.search(r'\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)', header)
        if not at_m:
            continue
        fx, fy = float(at_m.group(1)), float(at_m.group(2))
        frot = float(at_m.group(3)) if at_m.group(3) else 0.0
        ang = math.radians(-frot)
        ca, sa = math.cos(ang), math.sin(ang)
        for pad_blk in body.split("(pad ")[1:]:
            nm = re.search(r'\(net\s+(?:"([^"]*)"|(\d+)\s+"([^"]*)")\)', pad_blk)
            net = (nm.group(1) if nm.group(1) is not None else nm.group(3)) if nm else ""
            if not net or net.startswith("unconnected-"):
                continue
            pm = re.search(r'\(at\s+([-\d.]+)\s+([-\d.]+)', pad_blk)
            if not pm:
                continue
            dx, dy = float(pm.group(1)), float(pm.group(2))
            by_net[net].append((fx + dx * ca - dy * sa, fy + dx * sa + dy * ca))
    return by_net


def _classify_zone_drc_error(item: dict) -> bool:
    if item.get("type") not in ("clearance", "hole_clearance"):
        return False
    return any("zone" in (it.get("description") or "").lower() for it in item.get("items", []))


def compute_route_scorecard(
    pcb_path: Path,
    *,
    top_n: int = 10,
    drc_data: dict | None = None,
) -> dict:
    """Compute a route-to-placement scorecard (detour ratios, B.Cu%, vias, DRC summary)."""
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    pad_pts = _parse_pad_positions(text)

    segs_geom: list[tuple[str, str, float, float, float, float]] = []
    per_net: dict[str, dict] = {}
    for m in _SEGMENT_RE.finditer(text):
        x1, y1, x2, y2 = float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4))
        w, layer, net = float(m.group(5)), m.group(6), m.group(7)
        if not net:
            continue
        length = math.hypot(x2 - x1, y2 - y1)
        segs_geom.append((net, layer, x1, y1, x2, y2))
        st = per_net.setdefault(net, {"f_mm": 0.0, "b_mm": 0.0, "segs": 0, "vias": 0, "widths": set()})
        if layer == "F.Cu":
            st["f_mm"] += length
        elif layer == "B.Cu":
            st["b_mm"] += length
        st["segs"] += 1
        st["widths"].add(round(w, 3))

    vias: list[tuple[str, float, float, float, float]] = []
    for m in _VIA_RE.finditer(text):
        vx, vy, sz, dr, _, _, net = (
            float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4)),
            m.group(5), m.group(6), m.group(7),
        )
        vias.append((net, vx, vy, sz, dr))
        st = per_net.setdefault(net, {"f_mm": 0.0, "b_mm": 0.0, "segs": 0, "vias": 0, "widths": set()})
        st["vias"] += 1

    detours = []
    sig_f = sig_b = 0.0
    sig_vias = pwr_vias = 0
    for net, st in per_net.items():
        actual = st["f_mm"] + st["b_mm"]
        is_pwr = _is_power_or_gnd_net(net)
        if is_pwr:
            pwr_vias += st["vias"]
            continue
        sig_f += st["f_mm"]
        sig_b += st["b_mm"]
        sig_vias += st["vias"]
        mst = _manhattan_mst_len(pad_pts.get(net, []))
        ratio = (actual / mst) if mst > 0.5 else 1.0
        if actual >= 2.0:
            detours.append({
                "net": net,
                "ratio": round(ratio, 2),
                "actual_mm": round(actual, 2),
                "mst_mm": round(mst, 2),
                "b_pct": round(100.0 * st["b_mm"] / actual, 1) if actual > 0 else 0.0,
                "vias": st["vias"],
                "widths": sorted(st["widths"]),
            })
    detours.sort(key=lambda r: (-r["ratio"], -r["actual_mm"]))

    sig_total = sig_f + sig_b
    via_in_pad = 0
    for _, vx, vy, _, _ in vias:
        for pts in pad_pts.values():
            if any(abs(vx - px) <= 0.35 and abs(vy - py) <= 0.35 for px, py in pts):
                via_in_pad += 1
                break

    pair_groups: dict[str, dict[str, str]] = defaultdict(dict)
    for name in sorted(per_net):
        pm = re.match(r"^(.*?)(DP|DN|D\+|D-|_P|_N)(\d*\)?)$", name)
        if not pm:
            continue
        stem = f"{pm.group(1)}*{pm.group(3)}"
        pol = "P" if pm.group(2) in ("DP", "D+", "_P") else "N"
        pair_groups[stem][pol] = name
    diff_pairs = []
    for stem, sides in sorted(pair_groups.items()):
        if "P" in sides and "N" in sides:
            sp, sn = per_net[sides["P"]], per_net[sides["N"]]
            pl = sp["f_mm"] + sp["b_mm"]
            nl = sn["f_mm"] + sn["b_mm"]
            diff_pairs.append({
                "stem": stem,
                "p_net": sides["P"],
                "n_net": sides["N"],
                "p_mm": round(pl, 2),
                "n_mm": round(nl, 2),
                "p_vias": sp["vias"],
                "n_vias": sn["vias"],
                "skew_mm": round(abs(pl - nl), 2),
            })

    sc: dict = {
        "pcb": pcb_path.name,
        "signal_f_mm": round(sig_f, 2),
        "signal_b_mm": round(sig_b, 2),
        "signal_total_mm": round(sig_total, 2),
        "signal_b_pct": round(100.0 * sig_b / sig_total, 1) if sig_total > 0 else 0.0,
        "total_vias": len(vias),
        "signal_vias": sig_vias,
        "power_vias": pwr_vias,
        "via_in_pad_sites": via_in_pad,
        "diff_pairs": diff_pairs,
        "top_detours": detours[:top_n],
        "power_width_issues": _find_power_width_issues(pcb_path, per_net),
    }

    if drc_data is not None:
        violations = drc_data.get("violations", [])
        errors = [v for v in violations if v.get("severity") == "error"]
        zone_errors = sum(1 for v in errors if _classify_zone_drc_error(v))
        annular = sum(1 for v in errors if v.get("type") == "annular_width")
        unconn_all = drc_data.get("unconnected_items", [])
        non_gnd_unconn = []
        for u in unconn_all:
            desc = u.get("description") or ""
            items = u.get("items", [])
            if any("net gnd" in ((it.get("description") or "").lower()) or "[gnd]" in ((it.get("description") or "").lower()) for it in items):
                continue
            blocker = None
            if items and segs_geom:
                pos = items[0].get("pos") or {}
                if "x" in pos and "y" in pos:
                    ux, uy = float(pos["x"]), float(pos["y"])
                    best_d = 999.0
                    for snet, slayer, x1, y1, x2, y2 in segs_geom:
                        dx, dy = x2 - x1, y2 - y1
                        denom = dx * dx + dy * dy
                        t = max(0.0, min(1.0, ((ux - x1) * dx + (uy - y1) * dy) / denom)) if denom > 1e-9 else 0.0
                        d = math.hypot(ux - (x1 + t * dx), uy - (y1 + t * dy))
                        if d < best_d:
                            best_d = d
                            blocker = f"{snet} ({slayer}, {d:.2f}mm)"
            non_gnd_unconn.append({
                "description": desc,
                "items": [it.get("description", "") for it in items[:2]],
                "nearest_track": blocker,
            })
        sc["drc"] = {
            "errors_total": len(errors),
            "errors_non_zone": len(errors) - zone_errors,
            "errors_zone": zone_errors,
            "annular_width_errors": annular,
            "unconnected_total": len(unconn_all),
            "unconnected_non_gnd": len(non_gnd_unconn),
            "unconnected_details": non_gnd_unconn[:top_n],
        }
    return sc


def format_route_scorecard(sc: dict) -> str:
    lines = [
        f"Scorecard ({sc['pcb']}): sig={sc['signal_total_mm']:.1f}mm "
        f"(F={sc['signal_f_mm']:.1f}, B={sc['signal_b_mm']:.1f} [{sc['signal_b_pct']:.1f}%]) | "
        f"vias={sc['total_vias']} (sig={sc['signal_vias']}, pwr={sc['power_vias']}) | "
        f"via_in_pad={sc['via_in_pad_sites']}",
    ]
    for dp in sc.get("diff_pairs", []):
        lines.append(
            f"  DiffPair {dp['stem']}: P={dp['p_mm']:.2f}mm ({dp['p_vias']}v) | "
            f"N={dp['n_mm']:.2f}mm ({dp['n_vias']}v) | skew={dp['skew_mm']:.2f}mm"
        )
    if sc.get("drc"):
        d = sc["drc"]
        lines.append(
            f"  DRC: {d['errors_non_zone']} non-zone err, {d['errors_zone']} zone err, "
            f"{d['annular_width_errors']} annular | "
            f"unconn: {d['unconnected_non_gnd']} non-GND / {d['unconnected_total']} total"
        )
        for u in d["unconnected_details"][:10]:
            hint = f" [near: {u['nearest_track']}]" if u.get("nearest_track") else ""
            pair = " <-> ".join(u["items"]) if u["items"] else u["description"]
            lines.append(f"    UNCONN {pair}{hint}")
    if sc.get("power_width_issues"):
        lines.append("  Thin power rails:")
        for pw in sc["power_width_issues"][:10]:
            lines.append(f"    {pw['net']:20s}: min={pw['min_w']:.2f}mm max={pw['max_w']:.2f}mm (expected >= {pw['expected_w']:.2f}mm, {pw['source']})")
    if sc.get("top_detours"):
        lines.append("  Top detours (act / MST):")
        for row in sc["top_detours"][:10]:
            lines.append(
                f"    {row['ratio']:5.2f}x  {row['actual_mm']:6.2f}/{row['mst_mm']:5.2f}mm  "
                f"B={row['b_pct']:4.0f}%  {row['vias']:2d}v  {row['net']}"
            )
    return "\n".join(lines)


def _load_drc_for_pcb(pcb_path: Path, run_drc: bool, drc_json: Path | None) -> dict | None:
    if drc_json is not None:
        return json.loads(Path(drc_json).read_text(encoding="utf-8", errors="replace"))
    if not run_drc:
        return None
    kicad_cli = find_kicad_cli()
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        out_json = Path(tf.name)
    try:
        res = subprocess.run(
            [kicad_cli, "pcb", "drc", "--format", "json", "--units", "mm", "--output", str(out_json), str(pcb_path)],
            capture_output=True,
            text=True,
        )
        if not out_json.exists():
            sys.exit(res.stderr.strip() or f"ERROR: kicad-cli drc exited {res.returncode}")
        return json.loads(out_json.read_text(encoding="utf-8", errors="replace"))
    finally:
        out_json.unlink(missing_ok=True)


def cmd_layout_check(args: argparse.Namespace) -> None:
    pcb_arg = getattr(args, "pcb", None)
    if pcb_arg is not None:
        pcb_path = Path(pcb_arg).resolve()
        if not pcb_path.is_file():
            sys.exit(f"ERROR: PCB file not found: {pcb_path}")
        drc_data = _load_drc_for_pcb(pcb_path, getattr(args, "drc", False), getattr(args, "drc_json", None))
        sc = compute_route_scorecard(pcb_path, top_n=getattr(args, "top", 10), drc_data=drc_data)
        if getattr(args, "json", False):
            print(json.dumps(sc, indent=2))
            return
        print(format_route_scorecard(sc))
        audit_scripts = Path(__file__).resolve().parents[2] / "auditing-pcb-design" / "scripts"
        if audit_scripts.is_dir():
            if str(audit_scripts) not in sys.path:
                sys.path.insert(0, str(audit_scripts))
            import layout_checks  # noqa: E402

            lq = layout_checks.audit_layout_quality(pcb_path)
            lq.pop("_geom", None)
            print(f"Geometry ({pcb_path.name}): {layout_checks.format_geometry_summary(lq)}")
            trace_only = (lq.get("power_polygons") or {}).get("trace_only") or []
            if trace_only:
                print(f"  Trace-only power nets ({len(trace_only)}): {', '.join(trace_only[:8])}")
            for w in (lq.get("copper_balance") or {}).get("warnings") or []:
                print(f"  CuBal WARN: {w}")
        return

    b = KiCad().get_board()
    tracks = b.get_tracks()
    vias = b.get_vias()
    fps = b.get_footprints()

    net_segs: dict[str, list] = defaultdict(list)
    for t in tracks:
        if t.net and t.net.name:
            net_segs[t.net.name].append(t)

    def net_stats(net_name: str) -> tuple[float, list[float], int]:
        segs = net_segs.get(net_name, [])
        tot = sum(math.hypot(t.end.x - t.start.x, t.end.y - t.start.y) / 1e6 for t in segs)
        ws = sorted({round(t.width / 1e6, 3) for t in segs})
        vc = sum(1 for v in vias if v.net and v.net.name == net_name)
        return tot, ws, vc

    # Auto-detect differential pairs (e.g. DP/DN, D+/D-, _P/_N).
    pair_groups: dict[str, dict[str, str]] = defaultdict(dict)
    for name in sorted(net_segs):
        m = re.match(r"^(.*?)(DP|DN|D\+|D-|_P|_N)(\d*\)?)$", name)
        if not m:
            continue
        stem = f"{m.group(1)}*{m.group(3)}"
        pol = "P" if m.group(2) in ("DP", "D+", "_P") else "N"
        pair_groups[stem][pol] = name
    for stem, sides in sorted(pair_groups.items()):
        if "P" in sides and "N" in sides:
            pl, pw, pv = net_stats(sides["P"])
            nl, nw, nv = net_stats(sides["N"])
            print(
                f"DiffPair {stem}: P={sides['P']} ({pl:.2f}mm, vias={pv}, w={pw}) | "
                f"N={sides['N']} ({nl:.2f}mm, vias={nv}, w={nw}) | skew={abs(pl - nl):.2f}mm"
            )

    # Auto-detect power / high-width rails from live track geometry.
    power_pat = re.compile(r"(?:^|/|\b)(?:VBUS|VBAT|\+?\d+(?:\.\d+)?\s*V|VIN\d*|SW\d*|.*(?:\b12\s*V|\b5\s*V|\b3\.3\s*V|PWR\s*BUS).*)(?:$|/|\b)", re.IGNORECASE)
    pwr_rows = []
    for nm in sorted(net_segs):
        if nm == "GND":
            continue
        length, ws, vc = net_stats(nm)
        if ws and (max(ws) >= 0.4 or power_pat.search(nm)):
            pwr_rows.append((length, nm, min(ws), max(ws), vc))
    for length, nm, min_w, max_w, vc in sorted(pwr_rows, reverse=True)[:10]:
        print(f"Power {nm:20s}: len={length:6.1f}mm w=[{min_w:.2f}..{max_w:.2f}]mm vias={vc}")

    # Run deterministic layout & decoupling summary when the on-disk PCB is resolved.
    pcb_path: Path | None = None
    try:
        cand = Path(b.document.project.path) / b.name
        if cand.is_file():
            pcb_path = cand
    except Exception:
        pass
    if pcb_path is None and b.name:
        matches = list(Path.cwd().glob(f"*/{Path(b.name).name}"))
        if matches:
            pcb_path = matches[0]
    audit_scripts = Path(__file__).resolve().parents[2] / "auditing-pcb-design" / "scripts"
    if pcb_path is not None and audit_scripts.is_dir():
        if str(audit_scripts) not in sys.path:
            sys.path.insert(0, str(audit_scripts))
        import dfm_checks  # noqa: E402
        import kicad_parse  # noqa: E402
        import layout_checks  # noqa: E402

        lq = layout_checks.audit_layout_quality(pcb_path)
        geom = lq.pop("_geom", None)
        print(f"Geometry ({pcb_path.name}): {layout_checks.format_geometry_summary(lq)}")
        if geom:
            parsed_fps = kicad_parse.parse_pcb_footprints(pcb_path)
            far = dfm_checks.check_decoupling_proximity(parsed_fps)
            edge_caps = dfm_checks.check_mlcc_edge_clearance(pcb_path.read_text(encoding="utf-8", errors="ignore"), parsed_fps)
            far_xtals = dfm_checks.check_crystal_proximity(parsed_fps)
            print(f"Footprints={len(fps)} | Far decoupling (>6.5mm): {len(far)} | Edge MLCC (<1.2mm): {len(edge_caps)} | Far crystals (>10mm): {len(far_xtals)}")

    if pcb_path is not None:
        ref_script = Path.home() / "Documents" / "KiCad" / "10.0" / "3rdparty" / "plugins" / "KiCadRoutingTools" / "py_tools" / "check_reference_plane.py"
        if ref_script.is_file():
            kicad_py = str(Path(find_kicad_cli()).parent / "python.exe")
            res = subprocess.run([kicad_py, str(ref_script), str(pcb_path)], capture_output=True, text=True)
            for line in res.stdout.splitlines():
                if line.startswith("Reference planes:"):
                    print(line)
                    break

    cmd_check_via_in_pad(argparse.Namespace(tol_mm=0.35))


def _match_project_netclass(pro: dict, net_name: str) -> dict | None:
    classes = {c.get("name"): c for c in pro.get("net_settings", {}).get("classes", []) if c.get("name")}
    patterns = pro.get("net_settings", {}).get("netclass_patterns") or []
    best: dict | None = None
    best_prio = 10**9
    for pat in patterns:
        if fnmatch.fnmatch(net_name, pat.get("pattern", "")):
            cls = classes.get(pat.get("netclass"))
            if cls is not None:
                prio = int(cls.get("priority", 10**8))
                if prio < best_prio:
                    best_prio = prio
                    best = cls
    return best


def load_project_power_widths(pcb_path: Path, power_nets: list[str]) -> tuple[list[float], list[str]] | None:
    """Resolve per-net power widths from .kicad_pro netclasses, flagging nets stuck on Default."""
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if not pro_path.is_file() or not power_nets:
        return None
    try:
        pro = json.loads(pro_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    widths: list[float] = []
    unmatched: list[str] = []
    for net in power_nets:
        cls = _match_project_netclass(pro, net)
        if cls is not None and cls.get("name") != "Default":
            widths.append(round(float(cls.get("track_width") or 0.4), 4))
        else:
            unmatched.append(net)
            widths.append(0.4)
    return widths, unmatched


def _find_power_width_issues(pcb_path: Path, per_net: dict[str, dict]) -> list[dict]:
    pro_path = pcb_path.with_suffix(".kicad_pro")
    pro: dict | None = None
    if pro_path.is_file():
        try:
            pro = json.loads(pro_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            pro = None
    issues: list[dict] = []
    for net, st in sorted(per_net.items()):
        if not _is_power_or_gnd_net(net) or net == "GND" or not st["widths"]:
            continue
        cls = _match_project_netclass(pro, net) if pro else None
        if cls is not None and cls.get("name", "").startswith("Power_"):
            expected = float(cls.get("track_width") or 0.4)
            source = cls["name"]
        else:
            expected = 0.4
            source = "default-unclassified"
        mn, mx = min(st["widths"]), max(st["widths"])
        if mx + 1e-6 < expected or mn + 1e-6 < min(0.25, expected):
            issues.append({
                "net": net,
                "min_w": mn,
                "max_w": mx,
                "expected_w": expected,
                "source": source,
            })
    return issues


def load_project_via_defaults(pcb_path: Path) -> tuple[float, float] | None:
    """Derive safe (via_size_mm, via_drill_mm) from the companion .kicad_pro file."""
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if not pro_path.is_file():
        return None
    try:
        pro = json.loads(pro_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    rules = pro.get("board", {}).get("design_settings", {}).get("rules", {})
    min_ann = float(rules.get("min_via_annular_width") or 0.0)
    min_dia = float(rules.get("min_via_diameter") or 0.0)
    classes = pro.get("net_settings", {}).get("classes", [])
    default_cls = next((c for c in classes if c.get("name") == "Default"), classes[0] if classes else {})
    drill = float(default_cls.get("via_drill") or 0.3)
    dia = max(float(default_cls.get("via_diameter") or 0.0), min_dia, drill + 2.0 * min_ann)
    if dia <= 0 or drill <= 0:
        return None
    return round(dia, 4), round(drill, 4)


def _apply_project_via_defaults(args: argparse.Namespace, in_pcb: Path, cmd: list[str]) -> None:
    via_size = args.via_size
    via_drill = args.via_drill
    if via_size is None and via_drill is None:
        pro_via = load_project_via_defaults(in_pcb)
        if pro_via is not None:
            via_size, via_drill = pro_via
    if via_size is not None:
        cmd.extend(["--via-size", str(via_size)])
    if via_drill is not None:
        cmd.extend(["--via-drill", str(via_drill)])


def build_route_command(args: argparse.Namespace, kicad_py: str, route_py: Path, in_pcb: Path, out_pcb: Path) -> list[str]:
    """Assemble the route.py argv from wrapper options.

    Kept pure so the forwarding rules (per-netclass width, pair length matching, via cost) are
    unit-testable without spawning the router.
    """
    layers = getattr(args, "layers", None) or ["F.Cu", "B.Cu"]
    fab_tier = getattr(args, "fab_tier", None) or "standard"
    escalation = getattr(args, "escalation", None) or "off"
    cmd = [
        kicad_py, str(route_py), str(in_pcb),
        "--output", str(out_pcb),
        "--layers", *layers,
        "--fab-tier", fab_tier,
        "--escalation", escalation,
        "--no-fix-drc-settings",
        "--nets", *args.nets,
    ]
    # Omitting --track-width makes the router route each net at its own netclass
    # width. Only pass it when the caller explicitly wants an override.
    if args.track_width is not None:
        cmd.extend(["--track-width", str(args.track_width)])
    if args.force_reroute:
        cmd.append("--force-reroute")
    if args.power_nets:
        cmd.extend(["--power-nets", *args.power_nets])
        if args.power_nets_widths:
            cmd.extend(["--power-nets-widths", *[str(w) for w in args.power_nets_widths]])
        else:
            auto_pw = load_project_power_widths(in_pcb, args.power_nets)
            if auto_pw is not None:
                widths, _ = auto_pw
                cmd.extend(["--power-nets-widths", *[str(w) for w in widths]])
    elif args.power_nets_widths:
        cmd.extend(["--power-nets-widths", *[str(w) for w in args.power_nets_widths]])
    if args.ordering:
        cmd.extend(["--ordering", args.ordering])
    if getattr(args, "grid_step", None) is not None:
        cmd.extend(["--grid-step", str(args.grid_step)])
    via_cost = 150 if args.via_cost is None else args.via_cost
    cmd.extend(["--via-cost", str(via_cost)])
    _apply_project_via_defaults(args, in_pcb, cmd)
    if args.bus:
        cmd.append("--bus")
    for group in args.length_match_groups:
        cmd.extend(["--length-match-group", *group])
    if args.length_match_tolerance is not None:
        cmd.extend(["--length-match-tolerance", str(args.length_match_tolerance)])
    if getattr(args, "strict_sizes", False):
        cmd.append("--strict-sizes")
    return cmd


def build_route_diff_command(
    args: argparse.Namespace, kicad_py: str, route_diff_py: Path, in_pcb: Path, out_pcb: Path
) -> list[str]:
    """Assemble the route_diff.py argv from wrapper options."""
    layers = getattr(args, "layers", None) or ["F.Cu", "B.Cu"]
    fab_tier = getattr(args, "fab_tier", None) or "standard"
    escalation = getattr(args, "escalation", None) or "off"
    cmd = [
        kicad_py, str(route_diff_py), str(in_pcb),
        "--output", str(out_pcb),
        "--layers", *layers,
        "--fab-tier", fab_tier,
        "--escalation", escalation,
        "--no-fix-drc-settings",
        "--nets", *args.nets,
    ]
    if args.track_width is not None:
        cmd.extend(["--track-width", str(args.track_width)])
    if getattr(args, "diff_pair_gap", None) is not None:
        cmd.extend(["--diff-pair-gap", str(args.diff_pair_gap)])
    if getattr(args, "impedance", None) is not None:
        cmd.extend(["--impedance", str(args.impedance)])
    if args.force_reroute:
        cmd.append("--force-reroute")
    if args.ordering:
        cmd.extend(["--ordering", args.ordering])
    if getattr(args, "grid_step", None) is not None:
        cmd.extend(["--grid-step", str(args.grid_step)])
    via_cost = 150 if args.via_cost is None else args.via_cost
    cmd.extend(["--via-cost", str(via_cost)])
    _apply_project_via_defaults(args, in_pcb, cmd)
    if getattr(args, "strict_sizes", False):
        cmd.append("--strict-sizes")
    return cmd


def check_dru_mixed_groups(pcb_path: Path, nets: list[str]) -> list[str]:
    """Warn if a companion .kicad_dru custom clearance rule binds some but not all nets in a route batch."""
    dru_path = pcb_path.with_suffix(".kicad_dru")
    if not dru_path.is_file() or not nets:
        return []
    text = dru_path.read_text(encoding="utf-8", errors="ignore")
    warnings: list[str] = []
    for m in re.finditer(r'\(rule\s+"([^"]+)"(.*?)\)\s*(?=\(rule\b|\Z)', text, re.S):
        rule_name, body = m.group(1), m.group(2)
        if "clearance" not in body:
            continue
        conds = re.findall(r'\(condition\s+"([^"]+)"\)', body)
        if not conds:
            continue
        cond_text = " ".join(conds)
        net_pats = re.findall(r"A\.NetName\s*==\s*'([^']+)'|B\.NetName\s*==\s*'([^']+)'", cond_text)
        nc_pats = re.findall(r"A\.NetClass\s*==\s*'([^']+)'|B\.NetClass\s*==\s*'([^']+)'", cond_text)
        bound_names = {a or b for a, b in net_pats}
        if not bound_names and not nc_pats:
            continue
        if bound_names:
            hit = [n for n in nets if n in bound_names]
            miss = [n for n in nets if n not in bound_names]
            if hit and miss:
                warnings.append(
                    f"DRU rule {rule_name!r} binds {len(hit)}/{len(nets)} nets in this batch; "
                    f"split bound ({', '.join(hit[:4])}) from unbound nets to avoid over-stamping clearances."
                )
    return warnings


def check_gnd_pour_fanout_clearance(pcb_path: Path) -> list[str]:
    """Warn if inner-layer GND pour clearance exceeds 0.20 mm around fine-pitch (<=0.55 mm) packages."""
    if not pcb_path.is_file():
        return []
    text = pcb_path.read_text(encoding="utf-8", errors="ignore")
    inner_clrs: list[tuple[str, float]] = []
    for zm in re.finditer(r"\n\t\(zone\b(.*?)(?=\n\t\(zone\b|\n\t\(group\b|\Z)", text, re.S):
        blk = zm.group(1)
        if "(keepout" in blk:
            continue
        nm = re.search(r'\(net_name\s+"([^"]*)"\)', blk)
        lm = re.search(r'\(layer\s+"([^"]+)"\)', blk)
        cm = re.search(r'\(clearance\s+([0-9.]+)\)', blk)
        if nm and nm.group(1).upper() == "GND" and lm and lm.group(1) in ("In1.Cu", "In2.Cu") and cm:
            val = float(cm.group(1))
            if val > 0.205:
                inner_clrs.append((lm.group(1), val))
    if not inner_clrs:
        return []
    fine_refs: list[str] = []
    for fm in re.finditer(r'\n\t\(footprint\s+"[^"]+"(.*?)(?=\n\t\(footprint\s+|\n\t\(segment|\n\t\(via|\n\t\(zone|\Z)', text, re.S):
        blk = fm.group(1)
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        if not rm:
            continue
        pts = [(float(x), float(y)) for x, y in re.findall(r'\(pad\s+"[^"]+"\s+smd\b.*?\(at\s+([0-9.-]+)\s+([0-9.-]+)', blk, re.S)]
        if len(pts) < 8:
            continue
        min_d = min(
            (math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]) for i in range(len(pts)) for j in range(i + 1, len(pts))),
            default=99.0,
        )
        if 0.05 < min_d <= 0.55:
            fine_refs.append(f"{rm.group(1)}({min_d:.2f}mm)")
    if not fine_refs:
        return []
    layers = ", ".join(f"{lay}={clr:.2f}mm" for lay, clr in inner_clrs)
    return [f"GND pour clearance ({layers}) exceeds 0.20mm around fine-pitch part(s) {', '.join(fine_refs[:5])}; lower to 0.20mm for cleaner escape."]


def summarize_krt_stdout(stdout: str) -> dict:
    """Extract compact routing outcome and rescue diagnostics from KiCadRoutingTools stdout."""
    rescued: list[str] = []
    failed_single: list[str] = []
    open_single: list[str] = []
    mp_edges_failed = 0
    plane_web_refs: list[str] = []
    off_grid_hints = 0
    routed = 0
    failed = 0
    for line in stdout.splitlines():
        if "JSON_SUMMARY:" in line:
            try:
                data = json.loads(line.split("JSON_SUMMARY:", 1)[1].strip())
                routed += int(data.get("successful", 0) or 0)
                failed += int(data.get("failed", 0) or 0)
                mp_edges_failed += int(data.get("multipoint_edges_failed", 0) or 0)
                rescued.extend((data.get("rescue") or {}).get("recovered") or [])
                failed_single.extend(data.get("failed_single") or [])
                open_single.extend(data.get("open_single") or [])
            except Exception:
                pass
        pw = re.search(r"plane web under ([A-Za-z0-9_]+)", line)
        if pw and pw.group(1) not in plane_web_refs:
            plane_web_refs.append(pw.group(1))
        if "off the 0.1 mm grid" in line:
            off_grid_hints += 1
    return {
        "routed": routed,
        "failed": failed,
        "mp_edges_failed": mp_edges_failed,
        "rescued": list(dict.fromkeys(rescued)),
        "failed_single": list(dict.fromkeys(failed_single)),
        "open_single": list(dict.fromkeys(open_single)),
        "plane_web_refs": plane_web_refs,
        "off_grid_hints": off_grid_hints,
    }


def _run_krt_router(args: argparse.Namespace, script_name: str, cmd_builder) -> None:
    if "*" in args.nets:
        sys.exit("ERROR: --nets '*' is disallowed (matches GND and hangs router); pass explicit non-GND net names in <=15-net batches.")
    kicad_py = str(Path(find_kicad_cli()).parent / "python.exe")
    script_py = Path.home() / "Documents" / "KiCad" / "10.0" / "3rdparty" / "plugins" / "KiCadRoutingTools" / "py_router" / script_name
    if not script_py.exists():
        sys.exit(f"ERROR: KiCadRoutingTools not found at {script_py}")

    in_pcb = Path(args.pcb).resolve()
    out_pcb = Path(args.out).resolve() if args.out else in_pcb
    for w in check_dru_mixed_groups(in_pcb, args.nets):
        print(f"PREFLIGHT WARN: {w}")
    for w in check_gnd_pour_fanout_clearance(in_pcb):
        print(f"PREFLIGHT WARN: {w}")
    before = net_copper_stats(in_pcb, args.nets)
    cmd = cmd_builder(args, kicad_py, script_py, in_pcb, out_pcb)

    if args.via_size is None and args.via_drill is None:
        pro_via = load_project_via_defaults(in_pcb)
        if pro_via is not None:
            print(f"Auto via defaults from .kicad_pro: size={pro_via[0]}mm drill={pro_via[1]}mm")
    if getattr(args, "power_nets", None) and not getattr(args, "power_nets_widths", None):
        auto_pw = load_project_power_widths(in_pcb, args.power_nets)
        if auto_pw is not None:
            widths, unmatched = auto_pw
            pairs = ", ".join(f"{n}={w}mm" for n, w in zip(args.power_nets, widths))
            print(f"Auto power widths from .kicad_pro: {pairs}")
            if unmatched:
                print(f"WARNING: power net(s) missing Power_* netclass pattern in .kicad_pro (defaulted to 0.4mm): {', '.join(unmatched)}")
    timeout_s = args.timeout if args.timeout is not None else (45 if args.out else 300)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        print(f"ERROR: {script_name} timed out after {timeout_s}s; checking partial copper on {out_pcb.name}:")
        if out_pcb.is_file():
            print_net_delta(before, net_copper_stats(out_pcb, args.nets))
        sys.exit(f"ERROR: {script_name} timed out after {timeout_s}s")
    for line in res.stdout.splitlines():
        if line.startswith(("JSON_IMPROVEMENT_GATE:", "JSON_SUMMARY_MIN:", "VIA_IN_PAD_JSON:", "EXIT=")):
            print(line)
        elif re.search(r"(?i)\b(error|warning|failed|unrouted|refused|skipped)\b", line):
            print(f"router: {line.strip()}")
    rs = summarize_krt_stdout(res.stdout)
    if rs["rescued"] or rs["mp_edges_failed"] or rs["plane_web_refs"] or rs["off_grid_hints"]:
        parts = [f"routed={rs['routed']}", f"failed={rs['failed']}", f"mp_fail={rs['mp_edges_failed']}"]
        if rs["rescued"]:
            parts.append(f"rescued={len(rs['rescued'])} ({', '.join(rs['rescued'][:6])})")
        if rs["plane_web_refs"]:
            parts.append(f"plane_web={','.join(rs['plane_web_refs'])}")
        if rs["off_grid_hints"]:
            parts.append(f"off_grid_hints={rs['off_grid_hints']} (try --grid-step 0.05)")
        print("ROUTE_SUMMARY: " + " | ".join(parts))
    if res.stderr.strip():
        print(f"router stderr: {res.stderr.strip()}")
    if res.returncode != 0:
        sys.exit(res.stderr.strip() or f"ERROR: {script_name} exited {res.returncode}")

    print_net_delta(before, net_copper_stats(out_pcb, args.nets))

    if args.refill:
        _refill(out_pcb, args.island_mode)

    if args.reload:
        if out_pcb == in_pcb:
            _reload_gui()
        else:
            print(f"Note: GUI reload skipped (wrote {out_pcb.name}, source board unchanged).")


def cmd_route(args: argparse.Namespace) -> None:
    _run_krt_router(args, "route.py", build_route_command)


def cmd_route_diff(args: argparse.Namespace) -> None:
    _run_krt_router(args, "route_diff.py", build_route_diff_command)


def _run_krt_tool(script_name: str, tool_args: list[str]) -> None:
    kicad_py = str(Path(find_kicad_cli()).parent / "python.exe")
    tool_py = Path.home() / "Documents" / "KiCad" / "10.0" / "3rdparty" / "plugins" / "KiCadRoutingTools" / "py_tools" / script_name
    if not tool_py.exists():
        sys.exit(f"ERROR: KiCadRoutingTools tool not found at {tool_py}")
    res = subprocess.run([kicad_py, str(tool_py), *tool_args], capture_output=True, text=True)
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.stderr.strip():
        print(res.stderr.strip(), file=sys.stderr)
    if res.returncode != 0:
        sys.exit(res.returncode)


def cmd_check_ref_plane(args: argparse.Namespace) -> None:
    tool_args = [str(Path(args.pcb).resolve())]
    if args.nets:
        tool_args.extend(["--nets", *args.nets])
    if args.step is not None:
        tool_args.extend(["--step", str(args.step)])
    if args.json:
        tool_args.extend(["--json", str(Path(args.json).resolve())])
    _run_krt_tool("check_reference_plane.py", tool_args)


def cmd_check_power_drop(args: argparse.Namespace) -> None:
    tool_args = [str(Path(args.pcb).resolve()), "--loads", str(Path(args.loads).resolve())]
    if args.via_plating_um is not None:
        tool_args.extend(["--via-plating-um", str(args.via_plating_um)])
    if args.pour_mesh_mm is not None:
        tool_args.extend(["--pour-mesh-mm", str(args.pour_mesh_mm)])
    if args.temp_rise is not None:
        tool_args.extend(["--temp-rise", str(args.temp_rise)])
    if args.json:
        tool_args.extend(["--json", str(Path(args.json).resolve())])
    _run_krt_tool("check_power_drop.py", tool_args)


def _run_pcbnew_op(subcmd: str, pcb_path: Path, extra_args: list[str], check_drc: bool, reload_gui: bool) -> None:
    kicad_py = str(Path(find_kicad_cli()).parent / "python.exe")
    ops_py = Path(__file__).resolve().parent / "pcbnew_ops.py"
    resolved = str(pcb_path.resolve())
    res = subprocess.run([kicad_py, str(ops_py), subcmd, resolved, *extra_args], capture_output=True, text=True)
    if res.stdout:
        print(res.stdout.strip())
    if res.returncode != 0:
        sys.exit(res.stderr.strip() or f"ERROR: pcbnew_ops {subcmd} exited {res.returncode}")
    if check_drc:
        _refill(Path(resolved), -1)
    if reload_gui:
        _reload_gui()


def cmd_add_zone(args: argparse.Namespace) -> None:
    extra = [
        "--net", args.net, "--layer", args.layer, "--priority", str(args.priority),
        "--clearance", str(args.clearance), "--min-thickness", str(args.min_thickness),
        "--island-mode", str(args.island_mode), "--chamfer", str(args.chamfer),
    ]
    if args.pts:
        extra.extend(["--pts", *args.pts])
    else:
        if None in (args.x0, args.y0, args.x1, args.y1):
            sys.exit("ERROR: add-zone requires either --x0/--y0/--x1/--y1 or --pts")
        extra.extend(["--x0", str(args.x0), "--y0", str(args.y0), "--x1", str(args.x1), "--y1", str(args.y1)])
    if args.pad_connect:
        extra.extend(["--pad-connect", args.pad_connect])
    _run_pcbnew_op("add-zone", args.pcb, extra, args.check_drc, args.reload)


def cmd_add_power_pour(args: argparse.Namespace) -> None:
    extra = [
        "--nets", *args.nets, "--layer", args.layer,
        "--pad-margin-mm", str(args.pad_margin_mm), "--cluster-gap-mm", str(args.cluster_gap_mm),
        "--priority", str(args.priority), "--clearance", str(args.clearance),
        "--min-thickness", str(args.min_thickness), "--chamfer", str(args.chamfer),
        "--pad-connect", args.pad_connect,
    ]
    if args.include_single:
        extra.append("--include-single")
    if args.force:
        extra.append("--force")
    if args.refill:
        extra.append("--refill")
    _run_pcbnew_op("add-power-pour", args.pcb, extra, args.check_drc, args.reload)


def cmd_add_bcu_gnd_pour(args: argparse.Namespace) -> None:
    _run_pcbnew_op("add-bcu-gnd-pour", args.pcb, ["--inset-mm", str(args.inset_mm), "--priority", str(args.priority)], args.check_drc, args.reload)


def cmd_add_gnd_stitch_vias(args: argparse.Namespace) -> None:
    _run_pcbnew_op("add-gnd-stitch-vias", args.pcb, ["--pitch-mm", str(args.pitch_mm), "--inset-mm", str(args.inset_mm), "--clearance-mm", str(args.clearance_mm)], args.check_drc, args.reload)


def cmd_add_ep_vias(args: argparse.Namespace) -> None:
    _run_pcbnew_op(
        "add-ep-vias",
        args.pcb,
        ["--pitch-mm", str(args.pitch_mm), "--edge-margin-mm", str(args.edge_margin_mm), "--min-vias", str(args.min_vias), "--via-size-mm", str(args.via_size_mm), "--via-drill-mm", str(args.via_drill_mm)],
        args.check_drc,
        args.reload,
    )


def cmd_strip_fcu_gnd_pour(args: argparse.Namespace) -> None:
    _run_pcbnew_op(
        "strip-fcu-gnd-pour",
        args.pcb,
        ["--via-size-mm", str(args.via_size_mm), "--via-drill-mm", str(args.via_drill_mm)],
        args.check_drc,
        args.reload,
    )


def cmd_inspect_zones(args: argparse.Namespace) -> None:
    extra = []
    if args.net:
        extra += ["--net", args.net]
    if args.layer:
        extra += ["--layer", args.layer]
    if args.verts:
        extra.append("--verts")
    _run_pcbnew_op("inspect-zones", args.pcb, extra, False, False)


def cmd_edit_zone(args: argparse.Namespace) -> None:
    extra = ["--index", str(args.index)]
    if args.net is not None:
        extra += ["--net", args.net]
    if args.priority is not None:
        extra += ["--priority", str(args.priority)]
    if args.clearance is not None:
        extra += ["--clearance", str(args.clearance)]
    if args.min_thickness is not None:
        extra += ["--min-thickness", str(args.min_thickness)]
    if args.island_mode is not None:
        extra += ["--island-mode", str(args.island_mode)]
    if args.rect is not None:
        extra += ["--rect", *(str(v) for v in args.rect)]
    if args.chamfer:
        extra += ["--chamfer", str(args.chamfer)]
    if args.refill:
        extra.append("--refill")
    _run_pcbnew_op("edit-zone", args.pcb, extra, args.check_drc, args.reload)


def cmd_check_power_pads(args: argparse.Namespace) -> None:
    extra = ["--nets", *args.nets]
    if args.all:
        extra.append("--all")
    _run_pcbnew_op("check-power-pads", args.pcb, extra, False, False)


def cmd_fanout_pads(args: argparse.Namespace) -> None:
    extra = [
        "--nets", *args.nets,
        "--stub-width", str(args.stub_width),
        "--via-size", str(args.via_size),
        "--via-drill", str(args.via_drill),
        "--clearance-mm", str(args.clearance_mm),
    ]
    if args.refs:
        extra += ["--refs", *args.refs]
    if args.refill:
        extra.append("--refill")
    _run_pcbnew_op("fanout-pads", args.pcb, extra, args.check_drc, args.reload)


def cmd_live_drc(args: argparse.Namespace) -> None:
    b = KiCad().get_board()
    kicad_cli = find_kicad_cli()
    board_dir = args.board_dir.resolve()
    pros = sorted(board_dir.glob("*.kicad_pro"))
    if not pros:
        sys.exit(f"ERROR: No *.kicad_pro found in {board_dir}")
    pro = pros[0]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for pat in ("*.kicad_pro", "*.kicad_sch", "*.kicad_dru", "fp-lib-table"):
            for f in board_dir.glob(pat):
                shutil.copy2(f, tmp / f.name)
        tmp_pcb = tmp / pro.with_suffix(".kicad_pcb").name
        tmp_pcb.write_text(b.get_as_string(), encoding="utf-8")
        drc_json = tmp / "live_drc.json"
        env = os.environ.copy()
        env["LANG"] = "en"
        subprocess.run(
            [kicad_cli, "pcb", "drc", "--output", str(drc_json), "--format", "json", "--schematic-parity", "--units", "mm", str(tmp_pcb)],
            capture_output=True, text=True, env=env,
        )
        d = json.loads(drc_json.read_text(encoding="utf-8"))
        errs = [v for v in d.get("violations", []) if v.get("severity") == "error"]
        warns = [v for v in d.get("violations", []) if v.get("severity") == "warning"]
        unconn = d.get("unconnected_items", [])
        print(f"Live DRC ({tmp_pcb.name}): {len(errs)} errors, {len(warns)} warnings, {len(unconn)} unconnected")
        for e in errs[:10]:
            print(f"  * {e.get('type')}: {e.get('description')}")


def cmd_drc(args: argparse.Namespace) -> None:
    """Headless DRC with the same JSON the audit parses, so edits can be verified fast."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    kicad_cli = find_kicad_cli()
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        out_json = Path(tf.name)
    try:
        command = [kicad_cli, "pcb", "drc", "--format", "json", "--units", "mm", "--output", str(out_json)]
        if args.schematic_parity:
            command.append("--schematic-parity")
        result = subprocess.run([*command, str(pcb)], capture_output=True, text=True)
        if not out_json.exists():
            sys.exit(result.stderr.strip() or f"ERROR: kicad-cli drc exited {result.returncode}")
        data = json.loads(out_json.read_text(encoding="utf-8", errors="replace"))
        if args.json_out:
            shutil.copy2(out_json, args.json_out)
    finally:
        out_json.unlink(missing_ok=True)

    violations = data.get("violations", [])
    errors = [v for v in violations if v.get("severity") == "error"]
    zone_errors = [v for v in errors if _classify_zone_drc_error(v)]
    non_zone_errors = [v for v in errors if not _classify_zone_drc_error(v)]
    warnings = [v for v in violations if v.get("severity") == "warning"]
    unconnected = data.get("unconnected_items", [])
    print(f"DRC {pcb.name}: {len(errors)} errors, {len(warnings)} warnings, {len(unconnected)} unconnected")
    if zone_errors:
        print(f"  Error breakdown: {len(non_zone_errors)} non-zone, {len(zone_errors)} zone (clearance/hole_clearance)")
    shown_errors = non_zone_errors if getattr(args, "hide_zone_errors", False) else errors
    for item in shown_errors[: args.max_items]:
        print(f"  E {item.get('type')}: {item.get('description')}")
        for it in item.get("items", [])[:2]:
            pos = it.get("pos", {})
            print(f"      - {it.get('description')} @ ({pos.get('x')}, {pos.get('y')})")
    if len(shown_errors) > args.max_items:
        print(f"  ... {len(shown_errors) - args.max_items} more error(s)")
    for item in unconnected[: args.max_items]:
        print(f"  U {item.get('description')}")
        for it in item.get("items", [])[:3]:
            pos = it.get("pos", {})
            print(f"      - {it.get('description')} @ ({pos.get('x')}, {pos.get('y')})")
    if args.json_out:
        print(f"JSON: {args.json_out}")
    fail_errors = non_zone_errors if getattr(args, "hide_zone_errors", False) else errors
    if args.fail_on_error and (fail_errors or unconnected):
        sys.exit(1)


def _run_kicad_py(script: str) -> None:
    """Execute a pcbnew script under KiCad's bundled Python 3.11 interpreter."""
    kicad_py = str(Path(find_kicad_cli()).parent / "python.exe")
    res = subprocess.run([kicad_py, "-"], input=script, capture_output=True, text=True)
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.returncode != 0:
        if res.stderr.strip():
            print(res.stderr.strip(), file=sys.stderr)
        sys.exit(res.returncode)


def cmd_swap_footprint(args: argparse.Namespace) -> None:
    """Headlessly swap a component footprint while preserving placement and pad nets."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    fp_base = str(Path(find_kicad_cli()).resolve().parent.parent / "share" / "kicad" / "footprints")
    script = f"""
from pathlib import Path
import pcbnew

pcb_path = {str(pcb)!r}
fp_base = Path({fp_base!r})
b = pcbnew.LoadBoard(pcb_path)
fps = {{f.GetReference(): f for f in b.GetFootprints()}}
if {args.ref!r} not in fps:
    raise SystemExit(f"ERROR: Footprint {{{args.ref!r}}} not found")
old = fps[{args.ref!r}]
new = pcbnew.FootprintLoad(str(fp_base / {args.lib!r}), {args.fp!r})
if new is None:
    raise SystemExit(f"ERROR: FootprintLoad failed for {{{args.lib!r}}}/{{{args.fp!r}}}")
new.SetFPID(pcbnew.LIB_ID(Path({args.lib!r}).stem, {args.fp!r}))

pos = old.GetPosition()
if {args.x is not None} and {args.y is not None}:
    pos = pcbnew.VECTOR2I(pcbnew.FromMM({args.x!r}), pcbnew.FromMM({args.y!r}))
new.SetPosition(pos)
new.SetOrientationDegrees({args.rot!r} if {args.rot is not None} else old.GetOrientationDegrees())
new.SetLayer(old.GetLayer())
new.SetPath(old.GetPath())
new.SetReference(old.GetReference())
new.SetValue({args.value!r} if {args.value is not None} else old.GetValue())

for get_txt in (lambda x: x.Reference(), lambda x: x.Value()):
    ot, nt = get_txt(old), get_txt(new)
    nt.SetVisible(ot.IsVisible())
    nt.SetPosition(ot.GetPosition())
    nt.SetTextAngle(ot.GetTextAngle())
    nt.SetLayer(ot.GetLayer())

old_nets = {{p.GetNumber(): p.GetNet() for p in old.Pads()}}
for npad in new.Pads():
    num = npad.GetNumber()
    if num in old_nets:
        npad.SetNet(old_nets[num])

b.Add(new)
b.Remove(old)
b.Save(pcb_path)
print(f"Swapped {args.ref} -> {args.lib}:{args.fp}")
"""
    _run_kicad_py(script)


def cmd_remove_component(args: argparse.Namespace) -> None:
    """Headlessly remove footprints, clear pad nets, and delete orphaned net copper."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    script = f"""
import pcbnew

pcb_path = {str(pcb)!r}
b = pcbnew.LoadBoard(pcb_path)
fps = {{f.GetReference(): f for f in b.GetFootprints()}}

for item in {list(args.clear_pads)!r}:
    ref, pad_num = item.split(":", 1)
    if ref in fps:
        for pad in fps[ref].Pads():
            if pad.GetNumber() == pad_num:
                pad.SetNetCode(0)

removed_fps = []
for ref in {list(args.refs)!r}:
    if ref in fps:
        b.Remove(fps[ref])
        removed_fps.append(ref)

target_nets = set({list(args.nets)!r})
removed_tr = 0
if target_nets:
    for tr in [t for t in b.GetTracks() if t.GetNetname() in target_nets]:
        b.Remove(tr)
        removed_tr += 1

b.Save(pcb_path)
print(f"Removed footprints={{removed_fps}}, tracks/vias={{removed_tr}}")
"""
    _run_kicad_py(script)


def cmd_add_silk(args: argparse.Namespace) -> None:
    """Headlessly add or reposition silkscreen text on the PCB."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    near = args.near
    script = f"""
import math
import pcbnew

pcb_path = {str(pcb)!r}
b = pcbnew.LoadBoard(pcb_path)
layer = pcbnew.B_SilkS if {args.layer!r} == "B.SilkS" else pcbnew.F_SilkS
pos = pcbnew.VECTOR2I(pcbnew.FromMM({args.x!r}), pcbnew.FromMM({args.y!r}))
horiz = {{"left": pcbnew.GR_TEXT_H_ALIGN_LEFT, "center": pcbnew.GR_TEXT_H_ALIGN_CENTER, "right": pcbnew.GR_TEXT_H_ALIGN_RIGHT}}
near = {near!r}
radius = {args.radius!r}

moved = 0
if {args.move_existing!r}:
    matches = []
    for d in b.GetDrawings():
        if type(d).__name__ == "PCB_TEXT" and d.GetText() == {args.move_existing!r} and d.GetLayer() == layer:
            dist = 0.0
            if near is not None:
                dx = pcbnew.ToMM(d.GetPosition().x) - near[0]
                dy = pcbnew.ToMM(d.GetPosition().y) - near[1]
                dist = math.hypot(dx, dy)
                if dist > radius:
                    continue
            matches.append((dist, d))
    if not matches:
        raise SystemExit(f"ERROR: Existing silkscreen text {{{args.move_existing!r}}} not found on {{{args.layer!r}}}")
    if near is not None and not {args.all!r}:
        matches.sort(key=lambda item: item[0])
        matches = matches[:1]
    for _dist, d in matches:
        d.SetPosition(pos)
        if {args.size is not None}:
            d.SetTextSize(pcbnew.VECTOR2I(pcbnew.FromMM({args.size!r}), pcbnew.FromMM({args.size!r})))
        if {args.thickness is not None}:
            d.SetTextThickness(pcbnew.FromMM({args.thickness!r}))
        if {args.justify!r} is not None:
            d.SetHorizJustify(horiz[{args.justify!r}])
        if {args.mirrored!r}:
            d.SetMirrored(True)
        moved += 1
    print(f"Moved {{moved}} silkscreen label(s) {{{args.move_existing!r}}} to ({args.x}, {args.y})")
else:
    if not {args.text!r}:
        raise SystemExit("ERROR: --text is required when --move-existing is not given")
    txt = pcbnew.PCB_TEXT(b)
    txt.SetText({args.text!r})
    txt.SetLayer(layer)
    txt.SetPosition(pos)
    txt.SetTextSize(pcbnew.VECTOR2I(pcbnew.FromMM({args.size if args.size is not None else 1.3!r}), pcbnew.FromMM({args.size if args.size is not None else 1.3!r})))
    txt.SetTextThickness(pcbnew.FromMM({args.thickness if args.thickness is not None else 0.20!r}))
    if {args.justify!r} is not None:
        txt.SetHorizJustify(horiz[{args.justify!r}])
    if {args.mirrored!r} or layer == pcbnew.B_SilkS:
        txt.SetMirrored(True)
    b.Add(txt)
    print(f"Added silkscreen {{{args.text!r}}} at ({args.x}, {args.y}) on {args.layer}")

b.Save(pcb_path)
"""
    _run_kicad_py(script)


def cmd_edit_refdes(args: argparse.Namespace) -> None:
    """Reposition/rotate a footprint Reference text or strip stray footprint user text."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    script = f"""
import pcbnew

pcb_path = {str(pcb)!r}
b = pcbnew.LoadBoard(pcb_path)
fps = {{f.GetReference(): f for f in b.GetFootprints()}}
if {args.ref!r} not in fps:
    raise SystemExit(f"ERROR: Footprint {{{args.ref!r}}} not found")
fp = fps[{args.ref!r}]
ref = fp.Reference()
if {args.x is not None} and {args.y is not None}:
    ref.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM({args.x!r}), pcbnew.FromMM({args.y!r})))
if {args.rot is not None}:
    ref.SetTextAngle(pcbnew.EDA_ANGLE({args.rot!r}, pcbnew.DEGREES_T))
if {args.hide!r}:
    ref.SetVisible(False)
elif {args.show!r}:
    ref.SetVisible(True)
removed = 0
if {args.strip_user_stars!r}:
    for g in fp.GraphicalItems():
        g = g.Cast() if hasattr(g, "Cast") else g
        if hasattr(g, "GetText") and g.GetText().strip() == "*":
            g.SetVisible(False)
            removed += 1
rp = ref.GetPosition()
rx, ry = pcbnew.ToMM(rp[0]), pcbnew.ToMM(rp[1])
b.Save(pcb_path)
print(f"Updated {args.ref} refdes -> ({{rx:.2f}}, {{ry:.2f}}) hidden_stars={{removed}}")
"""
    _run_kicad_py(script)


def cmd_prune_dangling(args: argparse.Namespace) -> None:
    """Headlessly delete dangling track segments and vias reported by kicad-cli DRC."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    kicad_cli = find_kicad_cli()
    total_deleted = 0
    for _pass in range(8):
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            out_json = Path(tf.name)
        try:
            subprocess.run(
                [kicad_cli, "pcb", "drc", "--format", "json", "--output", str(out_json), str(pcb)],
                capture_output=True,
                check=False,
            )
            data = json.loads(out_json.read_text(encoding="utf-8"))
        finally:
            out_json.unlink(missing_ok=True)
        uuids = sorted({
            it["uuid"]
            for v in data.get("violations", [])
            if v.get("type") in ("track_dangling", "via_dangling")
            for it in v.get("items", [])
            if it.get("uuid")
        })
        if not uuids:
            break
        script = f"""
import pcbnew

pcb_path = {str(pcb)!r}
targets = set({uuids!r})
b = pcbnew.LoadBoard(pcb_path)
to_del = [t for t in b.GetTracks() if t.m_Uuid.AsString() in targets]
for t in to_del:
    b.Delete(t)
b.Save(pcb_path)
print(f"Pruned {{len(to_del)}} dangling track/via item(s).")
"""
        _run_kicad_py(script)
        total_deleted += len(uuids)
    if total_deleted == 0:
        print("Dangling copper: NONE")
    if getattr(args, "padless", False):
        cmd_prune_padless(args)
    else:
        audit_scripts = Path(__file__).resolve().parents[2] / "auditing-pcb-design" / "scripts"
        if str(audit_scripts) not in sys.path:
            sys.path.insert(0, str(audit_scripts))
        import layout_checks
        padless = layout_checks.find_padless_pour_items(pcb)
        if padless:
            print(f"Padless pour artifacts remaining: {len(padless)} (pass --padless or run prune-padless)")


def cmd_prune_padless(args: argparse.Namespace) -> None:
    """Headlessly delete outer-layer padless trace+via pour artifacts and refill zones."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    audit_scripts = Path(__file__).resolve().parents[2] / "auditing-pcb-design" / "scripts"
    if str(audit_scripts) not in sys.path:
        sys.path.insert(0, str(audit_scripts))
    import layout_checks

    items = layout_checks.find_padless_pour_items(pcb)
    if not items:
        print("Padless pour artifacts: NONE")
        return

    seg_targets = [
        (round(s["x1"], 3), round(s["y1"], 3), round(s["x2"], 3), round(s["y2"], 3), s["layer"], s["net"])
        for it in items
        for s in it.get("raw_segments", [])
    ]
    via_targets = [
        (round(v["x"], 3), round(v["y"], 3), v["net"])
        for it in items
        for v in it.get("raw_vias", [])
    ]
    script = f"""
import math, pcbnew

pcb_path = {str(pcb)!r}
seg_targets = {seg_targets!r}
via_targets = {via_targets!r}
b = pcbnew.LoadBoard(pcb_path)
to_del = []
seg_count = 0
via_count = 0
for t in list(b.GetTracks()):
    net = t.GetNetname()
    if isinstance(t, pcbnew.PCB_VIA):
        pos = t.GetPosition()
        vx, vy = pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y)
        if any(net == tn and math.hypot(vx - tx, vy - ty) <= 0.03 for tx, ty, tn in via_targets):
            to_del.append(t)
            via_count += 1
    else:
        st, en = t.GetStart(), t.GetEnd()
        x1, y1 = pcbnew.ToMM(st.x), pcbnew.ToMM(st.y)
        x2, y2 = pcbnew.ToMM(en.x), pcbnew.ToMM(en.y)
        lay = b.GetLayerName(t.GetLayer())
        hit = any(
            lay == tl and net == tn and (
                (math.hypot(x1 - sx1, y1 - sy1) <= 0.03 and math.hypot(x2 - sx2, y2 - sy2) <= 0.03)
                or (math.hypot(x1 - sx2, y1 - sy2) <= 0.03 and math.hypot(x2 - sx1, y2 - sy1) <= 0.03)
            )
            for sx1, sy1, sx2, sy2, tl, tn in seg_targets
        )
        if hit:
            to_del.append(t)
            seg_count += 1
for t in to_del:
    b.Delete(t)
if to_del and list(b.Zones()):
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
b.Save(pcb_path)
print(f"Pruned {{seg_count}} padless segment(s) and {{via_count}} via(s) across {{len({items!r})}} artifact(s); zones refilled.")
"""
    _run_kicad_py(script)


def cmd_add_teardrops(args: argparse.Namespace) -> None:
    """Enable KiCad 10 teardrops on pads/vias headlessly and rebuild zones."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    script = f"""
import pcbnew

pcb_path = {str(pcb)!r}
b = pcbnew.LoadBoard(pcb_path)
pad_count = 0
via_count = 0
for fp in b.GetFootprints():
    for pad in fp.Pads():
        if {args.tht_only!r} and pad.GetAttribute() != pcbnew.PAD_ATTRIB_PTH:
            continue
        pad.SetTeardropsEnabled(True)
        pad_count += 1
if not {args.pads_only!r}:
    for t in b.GetTracks():
        if type(t).__name__ == "PCB_VIA":
            t.SetTeardropsEnabled(True)
            via_count += 1
pcbnew.ZONE_FILLER(b).Fill(b.Zones())
b.Save(pcb_path)
print(f"Enabled teardrops on {{pad_count}} pad(s) and {{via_count}} via(s), refilled zones.")
"""
    _run_kicad_py(script)


def cmd_set_track_width(args: argparse.Namespace) -> None:
    """Headlessly change track segment widths on a net (optionally filtered by old width/length)."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    script = f"""
import math
import pcbnew

pcb_path = {str(pcb)!r}
b = pcbnew.LoadBoard(pcb_path)
to_nm = pcbnew.FromMM({args.to_width!r})
updated = 0
for t in b.GetTracks():
    if type(t).__name__ != "PCB_TRACK":
        continue
    if t.GetNetname() != {args.net!r}:
        continue
    w = pcbnew.ToMM(t.GetWidth())
    if {args.from_width is not None} and abs(w - ({args.from_width!r} or 0.0)) > {args.tol!r}:
        continue
    sp, ep = t.GetStart(), t.GetEnd()
    seg_len = math.hypot(pcbnew.ToMM(ep[0] - sp[0]), pcbnew.ToMM(ep[1] - sp[1]))
    if seg_len < {args.min_len!r}:
        continue
    t.SetWidth(to_nm)
    updated += 1
if updated == 0:
    raise SystemExit(f"ERROR: No matching track segments found on net {{{args.net!r}}}")
b.Save(pcb_path)
print(f"Updated {{updated}} track segment(s) on {{{args.net!r}}} -> {args.to_width} mm")
"""
    _run_kicad_py(script)


_PCBNEW_MATCH_SRC = """
def _match(sp, ep, x1, y1, x2, y2, tol=0.05):
    tol = min(tol, max(0.005, math.hypot(x2 - x1, y2 - y1) * 0.4))
    sx, sy = pcbnew.ToMM(sp[0]), pcbnew.ToMM(sp[1])
    ex, ey = pcbnew.ToMM(ep[0]), pcbnew.ToMM(ep[1])
    fwd = math.hypot(sx - x1, sy - y1) <= tol and math.hypot(ex - x2, ey - y2) <= tol
    rev = math.hypot(sx - x2, sy - y2) <= tol and math.hypot(ex - x1, ey - y1) <= tol
    return fwd or rev
""".strip()


def cmd_edit_track(args: argparse.Namespace) -> None:
    """Headlessly remove and/or add straight copper segments and vias on a target net."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    removes = [tuple(float(v) for v in item) for item in args.remove]
    remove_vias = [tuple(float(v) for v in item) for item in args.remove_via]
    adds = [(float(item[0]), float(item[1]), float(item[2]), float(item[3]), float(item[4]), item[5]) for item in args.add]
    add_vias = [tuple(float(v) for v in item) for item in args.add_via]
    via_size = float(args.via_size)
    via_drill = float(args.via_drill)
    move_vias = [tuple(float(v) for v in item) for item in args.move_via]
    resize_vias = [tuple(float(v) for v in item) for item in args.resize_via]
    re_net_vias = [(float(item[0]), float(item[1]), str(item[2])) for item in args.set_via_net]
    script = f"""
import math
import pcbnew

pcb_path = {str(pcb)!r}
b = pcbnew.LoadBoard(pcb_path)
net_name = {args.net!r}
net_obj = b.FindNet(net_name)
net_code = None
if net_obj is not None and hasattr(net_obj, "GetNetCode"):
    net_code = net_obj.GetNetCode()
else:
    for _t in b.GetTracks():
        if _t.GetNetname() == net_name:
            net_code = _t.GetNetCode()
            break
if net_code is None or net_code <= 0:
    raise SystemExit(f"ERROR: Net {{net_name!r}} not found (or FindNet returned raw SwigPyObject with no existing track/via)")
layer_map = {{"F.Cu": pcbnew.F_Cu, "B.Cu": pcbnew.B_Cu, "In1.Cu": pcbnew.In1_Cu, "In2.Cu": pcbnew.In2_Cu}}

{_PCBNEW_MATCH_SRC}

removed = 0
removed_vias = 0
if {bool(args.clear)!r}:
    for t in list(b.GetTracks()):
        if t.GetNetname() == {args.net!r}:
            if type(t).__name__ == "PCB_VIA":
                b.Delete(t)
                removed_vias += 1
            elif type(t).__name__ == "PCB_TRACK":
                b.Delete(t)
                removed += 1

for rx1, ry1, rx2, ry2 in {removes!r}:
    hits = [
        t for t in list(b.GetTracks())
        if type(t).__name__ == "PCB_TRACK" and t.GetNetname() == {args.net!r} and _match(t.GetStart(), t.GetEnd(), rx1, ry1, rx2, ry2)
    ]
    if not hits:
        raise SystemExit(f"ERROR: Segment ({{rx1}},{{ry1}})->({{rx2}},{{ry2}}) not found on {{{args.net!r}}}")
    for h in hits:
        b.Delete(h)
        removed += 1

for vx, vy in {remove_vias!r}:
    hits = [
        t for t in list(b.GetTracks())
        if type(t).__name__ == "PCB_VIA" and t.GetNetname() == {args.net!r}
        and math.hypot(pcbnew.ToMM(t.GetPosition().x) - vx, pcbnew.ToMM(t.GetPosition().y) - vy) <= 0.05
    ]
    if not hits:
        raise SystemExit(f"ERROR: Via ({{vx}},{{vy}}) not found on {{{args.net!r}}}")
    for h in hits:
        b.Delete(h)
        removed_vias += 1

added = 0
for ax1, ay1, ax2, ay2, width_mm, lay in {adds!r}:
    seg = pcbnew.PCB_TRACK(b)
    seg.SetLayer(layer_map[lay])
    seg.SetWidth(pcbnew.FromMM(width_mm))
    seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(ax1), pcbnew.FromMM(ay1)))
    seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(ax2), pcbnew.FromMM(ay2)))
    b.Add(seg)
    seg.SetNetCode(net_code)
    assert seg.GetNetname() == net_name, f"Segment net mismatch: expected {{net_name!r}}, got {{seg.GetNetname()!r}}"
    added += 1

added_vias = 0
for vx, vy in {add_vias!r}:
    via = pcbnew.PCB_VIA(b)
    via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(vy)))
    via.SetWidth(pcbnew.FromMM({via_size!r}))
    via.SetDrill(pcbnew.FromMM({via_drill!r}))
    via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
    via.SetTeardropsEnabled(True)
    b.Add(via)
    via.SetNetCode(net_code)
    assert via.GetNetname() == net_name, f"Via net mismatch: expected {{net_name!r}}, got {{via.GetNetname()!r}}"
    added_vias += 1

def _resolve_nc(name):
    obj = b.FindNet(name)
    if obj is not None and hasattr(obj, "GetNetCode"):
        c = int(obj.GetNetCode())
        if c > 0:
            return c
    for _t in b.GetTracks():
        if _t.GetNetname() == name:
            return int(_t.GetNetCode())
    for _fp in b.GetFootprints():
        for _p in _fp.Pads():
            if _p.GetNetname() == name:
                return int(_p.GetNetCode())
    raise SystemExit(f"ERROR: Net {{name!r}} not found")

modified_vias = 0
for ox, oy, nx, ny in {move_vias!r}:
    hits = [
        t for t in b.GetTracks()
        if type(t).__name__ == "PCB_VIA" and t.GetNetname() == net_name
        and math.hypot(pcbnew.ToMM(t.GetPosition().x) - ox, pcbnew.ToMM(t.GetPosition().y) - oy) <= 0.05
    ]
    if not hits:
        raise SystemExit(f"ERROR: Via ({{ox}},{{oy}}) not found on {{net_name!r}} for --move-via")
    for h in hits:
        h.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(nx), pcbnew.FromMM(ny)))
        assert h.GetNetname() == net_name
        modified_vias += 1

for vx, vy, sz, dr in {resize_vias!r}:
    hits = [
        t for t in b.GetTracks()
        if type(t).__name__ == "PCB_VIA" and t.GetNetname() == net_name
        and math.hypot(pcbnew.ToMM(t.GetPosition().x) - vx, pcbnew.ToMM(t.GetPosition().y) - vy) <= 0.05
    ]
    if not hits:
        raise SystemExit(f"ERROR: Via ({{vx}},{{vy}}) not found on {{net_name!r}} for --resize-via")
    for h in hits:
        h.SetWidth(pcbnew.FromMM(sz))
        h.SetDrill(pcbnew.FromMM(dr))
        modified_vias += 1

for vx, vy, new_net in {re_net_vias!r}:
    hits = [
        t for t in b.GetTracks()
        if type(t).__name__ == "PCB_VIA" and t.GetNetname() == net_name
        and math.hypot(pcbnew.ToMM(t.GetPosition().x) - vx, pcbnew.ToMM(t.GetPosition().y) - vy) <= 0.05
    ]
    if not hits:
        raise SystemExit(f"ERROR: Via ({{vx}},{{vy}}) not found on {{net_name!r}} for --set-via-net")
    target_nc = _resolve_nc(new_net)
    for h in hits:
        h.SetNetCode(target_nc)
        assert h.GetNetname() == new_net, f"Via re-net failed: expected {{new_net!r}}, got {{h.GetNetname()!r}}"
        modified_vias += 1

b.Save(pcb_path)
print(f"Edited {{{args.net!r}}}: removed {{removed}} seg(s)/{{removed_vias}} via(s), added {{added}} seg(s)/{{added_vias}} via(s), modified {{modified_vias}} via(s)")
"""
    _run_kicad_py(script)


def cmd_move_fp(args: argparse.Namespace) -> None:
    """Headlessly move or rotate a footprint on the PCB."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    clean_stubs = bool(getattr(args, "clean_stubs", False))
    script = f"""
import math
import pcbnew

pcb_path = {str(pcb)!r}
b = pcbnew.LoadBoard(pcb_path)
fps = {{f.GetReference(): f for f in b.GetFootprints()}}
if {args.ref!r} not in fps:
    raise SystemExit(f"ERROR: Footprint {{{args.ref!r}}} not found")
fp = fps[{args.ref!r}]
old_pads = [
    (pcbnew.ToMM(pad.GetPosition().x), pcbnew.ToMM(pad.GetPosition().y), pad.GetNetname())
    for pad in fp.Pads() if pad.GetNetname()
]
if {args.x is not None} and {args.y is not None}:
    fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM({args.x!r}), pcbnew.FromMM({args.y!r})))
if {args.rot is not None}:
    fp.SetOrientationDegrees({args.rot!r})

removed_stubs = 0
orphaned_stubs = []
all_tracks = [t for t in b.GetTracks() if type(t).__name__ == "PCB_TRACK"]
vias_by_pos = [
    (t, pcbnew.ToMM(t.GetPosition().x), pcbnew.ToMM(t.GetPosition().y), t.GetNetname())
    for t in b.GetTracks() if type(t).__name__ == "PCB_VIA"
]
for tr in all_tracks:
    net = tr.GetNetname()
    sx, sy = pcbnew.ToMM(tr.GetStart().x), pcbnew.ToMM(tr.GetStart().y)
    ex, ey = pcbnew.ToMM(tr.GetEnd().x), pcbnew.ToMM(tr.GetEnd().y)
    hit_start = any(math.hypot(sx - px, sy - py) <= 0.05 and net == pn for px, py, pn in old_pads)
    hit_end = any(math.hypot(ex - px, ey - py) <= 0.05 and net == pn for px, py, pn in old_pads)
    if not (hit_start or hit_end):
        continue
    length = math.hypot(ex - sx, ey - sy)
    if {clean_stubs!r} and length <= 3.5:
        b.Remove(tr)
        removed_stubs += 1
        ox, oy = (ex, ey) if hit_start else (sx, sy)
        for v, vx, vy, vn in vias_by_pos:
            if vn == net and math.hypot(vx - ox, vy - oy) <= 0.05:
                still_used = any(
                    t2 is not tr and t2.GetNetname() == net and (
                        math.hypot(pcbnew.ToMM(t2.GetStart().x) - vx, pcbnew.ToMM(t2.GetStart().y) - vy) <= 0.05
                        or math.hypot(pcbnew.ToMM(t2.GetEnd().x) - vx, pcbnew.ToMM(t2.GetEnd().y) - vy) <= 0.05
                    )
                    for t2 in b.GetTracks() if type(t2).__name__ == "PCB_TRACK"
                )
                if not still_used:
                    b.Remove(v)
    else:
        orphaned_stubs.append(f"  [old-pad-stub] {{net}} ({{sx:.2f}},{{sy:.2f}})->({{ex:.2f}},{{ey:.2f}})")

b.Save(pcb_path)
p = fp.GetPosition()
print(f"Moved {args.ref} -> ({{pcbnew.ToMM(p.x):.2f}}, {{pcbnew.ToMM(p.y):.2f}}) rot={{fp.GetOrientationDegrees()}} removed_stubs={{removed_stubs}}")
for line in orphaned_stubs[:12]:
    print(line)
for pad in fp.Pads():
    if pad.GetNetname():
        pp = pad.GetPosition()
        print(f"  pad {{pad.GetNumber():<4}} [{{pad.GetNetname()}}] @ ({{pcbnew.ToMM(pp.x):.2f}}, {{pcbnew.ToMM(pp.y):.2f}})")
"""
    _run_kicad_py(script)


def cmd_add_footprint(args: argparse.Namespace) -> None:
    """Headlessly place a library footprint (e.g. fiducial, mounting hole) on the PCB."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    fp_base = str(Path(find_kicad_cli()).resolve().parent.parent / "share" / "kicad" / "footprints")
    script = f"""
from pathlib import Path
import pcbnew

pcb_path = {str(pcb)!r}
fp_base = Path({fp_base!r})
b = pcbnew.LoadBoard(pcb_path)
if {args.ref!r} in {{f.GetReference() for f in b.GetFootprints()}}:
    raise SystemExit(f"ERROR: Footprint reference {{{args.ref!r}}} already exists")
fp = pcbnew.FootprintLoad(str(fp_base / {args.lib!r}), {args.fp!r})
if fp is None:
    raise SystemExit(f"ERROR: FootprintLoad failed for {{{args.lib!r}}}/{{{args.fp!r}}}")

fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM({args.x!r}), pcbnew.FromMM({args.y!r})))
fp.SetOrientationDegrees({args.rot!r})
fp.SetLayer(pcbnew.B_Cu if {args.layer!r} == "B.Cu" else pcbnew.F_Cu)
fp.SetReference({args.ref!r})
if {args.value!r} is not None:
    fp.SetValue({args.value!r})
fp.Value().SetVisible(False)
if {args.hide_ref}:
    fp.Reference().SetVisible(False)
if {args.exclude_from_bom}:
    fp.SetAttributes(fp.GetAttributes() | pcbnew.FP_EXCLUDE_FROM_BOM)

b.Add(fp)
b.Save(pcb_path)
print(f"Added {args.ref} ({args.lib}:{args.fp}) at ({args.x}, {args.y}) on {args.layer}")
"""
    _run_kicad_py(script)


def cmd_reload(_args: argparse.Namespace) -> None:
    _reload_gui(required=True)


def cmd_inspect_fp(args: argparse.Namespace) -> None:
    """Headlessly dump footprint positions, rotations, and pad coordinates/nets."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    combined_refs = list(dict.fromkeys([*(args.refs or []), *(getattr(args, "pos_refs", None) or [])]))
    script = f"""
import pcbnew

b = pcbnew.LoadBoard({str(pcb)!r})
refs = set({combined_refs!r})
box = {args.box!r}
layer_filter = {args.layer!r}
show_bbox = {bool(args.bbox)!r}
for fp in sorted(b.GetFootprints(), key=lambda f: f.GetReference()):
    ref = fp.GetReference()
    if refs and ref not in refs:
        continue
    if layer_filter and fp.GetLayerName() != layer_filter:
        continue
    p = fp.GetPosition()
    x, y = pcbnew.ToMM(p.x), pcbnew.ToMM(p.y)
    if box and not (box[0] <= x <= box[2] and box[1] <= y <= box[3]):
        continue
    bb_str = ""
    if show_bbox:
        bb = fp.GetBoundingBox(False, False)
        bb_str = f" bb=({{pcbnew.ToMM(bb.GetX()):.2f}},{{pcbnew.ToMM(bb.GetY()):.2f}},{{pcbnew.ToMM(bb.GetRight()):.2f}},{{pcbnew.ToMM(bb.GetBottom()):.2f}})"
    print(f"{{ref:6s}} ({{fp.GetValue():20s}}) @ ({{x:.2f}}, {{y:.2f}}) rot={{fp.GetOrientationDegrees():.0f}} layer={{fp.GetLayerName()}} fp={{fp.GetFPIDAsString()}}{{bb_str}}")
    if refs or box:
        for pad in sorted(fp.Pads(), key=lambda pd: (int(pd.GetNumber()) if pd.GetNumber().isdigit() else 999, pd.GetNumber())):
            pp = pad.GetPosition()
            sz = pad.GetSize()
            print(f"  pad {{pad.GetNumber():2s}} [{{pad.GetNetname()}}] @ ({{pcbnew.ToMM(pp.x):.2f}}, {{pcbnew.ToMM(pp.y):.2f}}) sz=({{pcbnew.ToMM(sz.x):.2f}}x{{pcbnew.ToMM(sz.y):.2f}})")
"""
    _run_kicad_py(script)


def cmd_inspect_silk(args: argparse.Namespace) -> None:
    """Headlessly list refdes positions, visibility, collisions, and free-standing silk texts."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    script = f"""
import pcbnew

b = pcbnew.LoadBoard({str(pcb)!r})
refs = set({list(args.refs)!r})
only_issues = {bool(args.issues_only)!r}

def _bb(item):
    bb = item.GetBoundingBox()
    return (pcbnew.ToMM(bb.GetX()), pcbnew.ToMM(bb.GetY()), pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom()))

def _hit(a, c, pad=0.05):
    return not (a[2] + pad < c[0] or c[2] + pad < a[0] or a[3] + pad < c[1] or c[3] + pad < a[1])

pads = []
for fp in b.GetFootprints():
    for pd in fp.Pads():
        pads.append((fp.GetReference(), pd.GetNumber(), _bb(pd)))

ref_items = []
for fp in sorted(b.GetFootprints(), key=lambda f: f.GetReference()):
    r = fp.Reference()
    ref = fp.GetReference()
    if refs and ref not in refs:
        continue
    if not r.IsVisible():
        if not only_issues:
            print(f"  {{ref:8s}} HIDDEN")
        continue
    pos = r.GetPosition()
    bb = _bb(r)
    ref_items.append((ref, r.GetLayerName(), pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y), r.GetTextAngleDegrees(), bb))

issues = 0
for i, (ref, lay, x, y, rot, bb) in enumerate(ref_items):
    flags = []
    for pr, pn, pbb in pads:
        if _hit(bb, pbb, 0.0):
            flags.append(f"pad:{{pr}}.{{pn}}")
            if len(flags) >= 3:
                break
    for j, (ref2, lay2, _x2, _y2, _r2, bb2) in enumerate(ref_items):
        if j != i and lay == lay2 and _hit(bb, bb2, 0.0):
            flags.append(f"ref:{{ref2}}")
    if flags:
        issues += 1
    if only_issues and not flags:
        continue
    fstr = "  [" + ", ".join(flags[:4]) + "]" if flags else ""
    print(f"  {{ref:8s}} {{lay:7s}} @ ({{x:6.2f}}, {{y:6.2f}}) rot={{rot:5.1f}}{{fstr}}")

if {bool(args.include_texts)!r}:
    print("Standalone silk texts:")
    for d in b.GetDrawings():
        if type(d).__name__ == "PCB_TEXT" and d.GetLayerName() in ("F.SilkS", "B.SilkS"):
            p = d.GetPosition()
            print(f"  {{d.GetLayerName():7s}} @ ({{pcbnew.ToMM(p.x):6.2f}}, {{pcbnew.ToMM(p.y):6.2f}}) sz={{pcbnew.ToMM(d.GetTextHeight()):.2f}} {{d.GetText()!r}}")

print(f"Refdes items checked: {{len(ref_items)}}, collisions: {{issues}}")
"""
    _run_kicad_py(script)


def cmd_simplify_traces(args: argparse.Namespace) -> None:
    """Merge consecutive collinear same-width degree-2 track segments without moving pads/vias."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    script = f"""
import math
from collections import defaultdict
import pcbnew

board = pcbnew.LoadBoard({str(pcb)!r})
tol_nm = pcbnew.FromMM(0.01)

protected = defaultdict(list)
for fp in board.GetFootprints():
    for p in fp.Pads():
        pos = p.GetPosition()
        protected[p.GetNetname()].append((pos.x, pos.y))
for tr in board.GetTracks():
    if tr.Type() == pcbnew.PCB_VIA_T:
        pos = tr.GetPosition()
        protected[tr.GetNetname()].append((pos.x, pos.y))

def is_protected(net, x, y):
    return any(math.hypot(x - px, y - py) <= tol_nm for px, py in protected.get(net, ()))

# Snapshot all PCB_TRACK segments into pure Python dicts to avoid SWIG pointer lifetime issues
segs = []
for tr in board.GetTracks():
    if tr.GetClass() == "PCB_TRACK":
        s, e = tr.GetStart(), tr.GetEnd()
        segs.append({{
            "tr": tr,
            "net": tr.GetNetname(),
            "layer": tr.GetLayerName(),
            "sx": int(s.x), "sy": int(s.y),
            "ex": int(e.x), "ey": int(e.y),
            "w": int(tr.GetWidth()),
            "alive": True,
            "dirty": False,
        }})

merged_total = 0
w_tol = pcbnew.FromMM(0.005)
while True:
    merged_pass = 0
    by_nl = defaultdict(list)
    for seg in segs:
        if seg["alive"]:
            by_nl[(seg["net"], seg["layer"])].append(seg)

    for (net, _lay), nsegs in by_nl.items():
        adj = defaultdict(list)
        for seg in nsegs:
            adj[(round(seg["sx"] / 10000), round(seg["sy"] / 10000))].append((seg, True))
            adj[(round(seg["ex"] / 10000), round(seg["ey"] / 10000))].append((seg, False))

        for _k, links in adj.items():
            if len(links) != 2:
                continue
            (g1, s1), (g2, s2) = links
            if g1 is g2 or not g1["alive"] or not g2["alive"]:
                continue
            jx, jy = (g1["sx"], g1["sy"]) if s1 else (g1["ex"], g1["ey"])
            ox1, oy1 = (g1["ex"], g1["ey"]) if s1 else (g1["sx"], g1["sy"])
            ox2, oy2 = (g2["ex"], g2["ey"]) if s2 else (g2["sx"], g2["sy"])
            l1 = math.hypot(ox1 - jx, oy1 - jy)
            l2 = math.hypot(ox2 - jx, oy2 - jy)
            if l1 < 1 or l2 < 1:
                continue
            dot = ((ox1 - jx) * (ox2 - jx) + (oy1 - jy) * (oy2 - jy)) / (l1 * l2)
            if dot <= -0.999:
                if is_protected(net, jx, jy) or abs(g1["w"] - g2["w"]) > w_tol:
                    continue
                if s1:
                    g1["sx"], g1["sy"] = ox2, oy2
                else:
                    g1["ex"], g1["ey"] = ox2, oy2
                g1["dirty"] = True
                g2["alive"] = False
                merged_pass += 1
            elif dot >= 0.999:
                if l1 >= l2:
                    longer, l_start, short, o_short = g1, s1, g2, (ox2, oy2)
                else:
                    longer, l_start, short, o_short = g2, s2, g1, (ox1, oy1)
                if short["w"] <= longer["w"] + w_tol:
                    short["alive"] = False
                else:
                    if l_start:
                        longer["sx"], longer["sy"] = o_short
                    else:
                        longer["ex"], longer["ey"] = o_short
                    longer["dirty"] = True
                merged_pass += 1

    merged_total += merged_pass
    if merged_pass == 0:
        break

if merged_total:
    for seg in segs:
        if not seg["alive"]:
            board.Remove(seg["tr"])
        elif seg["dirty"]:
            seg["tr"].SetStart(pcbnew.VECTOR2I(seg["sx"], seg["sy"]))
            seg["tr"].SetEnd(pcbnew.VECTOR2I(seg["ex"], seg["ey"]))
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save({str(pcb)!r})
print(f"Merged {{merged_total}} collinear track segment(s).")
"""
    _run_kicad_py(script)


def cmd_render_closeups(args: argparse.Namespace) -> None:
    """Render top/bottom 3D views via kicad-cli and crop overlapping quadrant closeups."""
    from PIL import Image

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    kicad_cli = find_kicad_cli()
    top_png = out_dir / "top.png"
    bot_png = out_dir / "bottom.png"

    if not args.skip_render:
        for side, out_png in (("top", top_png), ("bottom", bot_png)):
            res = subprocess.run(
                [kicad_cli, "pcb", "render", "--side", side, "--width", str(args.size), "--height", str(args.size), "--quality", "high", "-o", str(out_png), str(args.pcb)],
                capture_output=True, text=True,
            )
            if res.returncode != 0:
                sys.exit(f"ERROR: kicad-cli render {side} failed:\n{res.stderr or res.stdout}")

    created: list[Path] = []
    for prefix, src in (("top", top_png), ("bot", bot_png)):
        if not src.exists():
            continue
        im = Image.open(src)
        w, h = im.size
        mx, my = int(w * 0.55), int(h * 0.55)
        sx, sy = int(w * 0.45), int(h * 0.45)
        boxes = {
            "tl": (0, 0, mx, my),
            "tr": (sx, 0, w, my),
            "bl": (0, sy, mx, h),
            "br": (sx, sy, w, h),
        }
        for q, box in boxes.items():
            dst = out_dir / f"{prefix}_{q}.png"
            im.crop(box).save(dst)
            created.append(dst)
    print(f"Rendered closeups ({len(created)} crops) in {out_dir}")


def cmd_inspect_nets(args: argparse.Namespace) -> None:
    """Headlessly dump tracks and vias on target nets (or all nets when --box is given)."""
    if not args.nets and not args.box:
        sys.exit("ERROR: Provide --nets and/or --box")
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    script = f"""
import pcbnew

b = pcbnew.LoadBoard({str(pcb)!r})
nets = set({list(args.nets)!r})
box = {args.box!r}
layer = {args.layer!r}
for tr in b.GetTracks():
    nn = tr.GetNetname()
    if nets and nn not in nets:
        continue
    if type(tr).__name__ == "PCB_TRACK":
        if layer and tr.GetLayerName() != layer:
            continue
        s, e = tr.GetStart(), tr.GetEnd()
        sx, sy, ex, ey = pcbnew.ToMM(s.x), pcbnew.ToMM(s.y), pcbnew.ToMM(e.x), pcbnew.ToMM(e.y)
        if box and not (max(sx, ex) >= box[0] and min(sx, ex) <= box[2] and max(sy, ey) >= box[1] and min(sy, ey) <= box[3]):
            continue
        print(f"  TRK [{{nn}}] {{tr.GetLayerName()}} w={{pcbnew.ToMM(tr.GetWidth()):.2f}} ({{sx:.2f}},{{sy:.2f}})->({{ex:.2f}},{{ey:.2f}})")
    elif type(tr).__name__ == "PCB_VIA":
        vp = tr.GetPosition()
        vx, vy = pcbnew.ToMM(vp.x), pcbnew.ToMM(vp.y)
        if box and not (box[0] <= vx <= box[2] and box[1] <= vy <= box[3]):
            continue
        print(f"  VIA [{{nn}}] ({{vx:.2f}},{{vy:.2f}})")
"""
    _run_kicad_py(script)


def cmd_check_zone_islands(args: argparse.Namespace) -> None:
    """Headlessly list filled zone islands and flag any island with no same-net via/PTH."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    net = args.net
    layer = args.layer
    min_area = float(args.min_area)
    script = f"""
import pcbnew

b = pcbnew.LoadBoard({str(pcb)!r})
target_net = {net!r}
target_layer = {layer!r}
min_area = {min_area!r}

anchors = []
for t in b.GetTracks():
    if type(t).__name__ == "PCB_VIA" and t.GetNetname() == target_net:
        anchors.append((t.GetPosition(), "via"))
for fp in b.GetFootprints():
    for pad in fp.Pads():
        if pad.GetNetname() == target_net and pad.GetAttribute() == pcbnew.PAD_ATTRIB_PTH:
            anchors.append((pad.GetPosition(), f"pad {{fp.GetReference()}}.{{pad.GetName()}}"))

orphans = 0
for z in b.Zones():
    if z.GetNetname() != target_net:
        continue
    lay = b.GetLayerName(z.GetFirstLayer())
    if target_layer and lay != target_layer:
        continue
    poly = z.GetFilledPolysList(z.GetFirstLayer())
    count = poly.OutlineCount()
    print(f"Zone [{{target_net}}] on {{lay}}: {{count}} island(s), island_mode={{z.GetIslandRemovalMode()}}")
    for idx in range(count):
        o = poly.Outline(idx)
        area = o.Area() / 1e12
        if area < min_area:
            continue
        hits = [lbl for pt, lbl in anchors if o.PointInside(pt)]
        bb = o.BBox()
        x0, y0 = pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop())
        x1, y1 = pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom())
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        if not hits:
            orphans += 1
            print(f"  ORPHAN island {{idx}}: center=({{cx:.2f}}, {{cy:.2f}}) x=[{{x0:.2f}}, {{x1:.2f}}] y=[{{y0:.2f}}, {{y1:.2f}}] area={{area:.2f}} mm2")
        elif {bool(args.all)!r}:
            print(f"  OK     island {{idx}}: center=({{cx:.2f}}, {{cy:.2f}}) area={{area:.2f}} mm2 anchors={{len(hits)}}")
print(f"Orphan islands (no via/PTH): {{orphans}}")
"""
    _run_kicad_py(script)


def _normalize_batch_ops(raw: object) -> list[dict]:
    """Normalize batch JSON ops, accepting both list tuples and 'LAYER:x1,y1->x2,y2' strings."""
    ops = raw["ops"] if isinstance(raw, dict) else raw
    if not isinstance(ops, list):
        raise ValueError("Batch JSON must be a list of op dicts or {'ops': [...]}")

    def _parse_seg_str(s: str) -> tuple[str | None, float, float, float, float]:
        lay: str | None = None
        rest = s.strip()
        if ":" in rest:
            lay, rest = rest.split(":", 1)
            lay = lay.strip()
        if "->" not in rest:
            raise ValueError(f"Expected 'x1,y1->x2,y2' segment string, got {s!r}")
        p1, p2 = rest.split("->", 1)
        x1, y1 = (float(v) for v in p1.split(","))
        x2, y2 = (float(v) for v in p2.split(","))
        return lay, x1, y1, x2, y2

    def _parse_via(item: object) -> list[float]:
        if isinstance(item, str):
            s = item.strip().removeprefix("via:")
            vx, vy = (float(v) for v in s.split(","))
            return [vx, vy]
        if isinstance(item, (list, tuple)) and len(item) == 2:
            return [float(item[0]), float(item[1])]
        raise ValueError(f"Expected [vx, vy] or 'via:vx,vy', got {item!r}")

    normalized: list[dict] = []
    for idx, op in enumerate(ops, 1):
        if not isinstance(op, dict):
            raise ValueError(f"Op {idx} must be a dict")
        out = dict(op)
        if out.get("op") == "edit-track":
            default_w = float(out.get("width", 0.25))
            norm_rem = []
            for item in out.get("remove", []):
                if isinstance(item, str):
                    _, x1, y1, x2, y2 = _parse_seg_str(item)
                    norm_rem.append([x1, y1, x2, y2])
                elif isinstance(item, (list, tuple)) and len(item) == 4:
                    norm_rem.append([float(v) for v in item])
                else:
                    raise ValueError(f"Op {idx} remove item must be [x1,y1,x2,y2] or string, got {item!r}")
            out["remove"] = norm_rem

            norm_add = []
            for item in out.get("add", []):
                if isinstance(item, str):
                    lay, x1, y1, x2, y2 = _parse_seg_str(item)
                    if not lay:
                        raise ValueError(f"Op {idx} add string must specify 'LAYER:x1,y1->x2,y2', got {item!r}")
                    norm_add.append([x1, y1, x2, y2, default_w, lay])
                elif isinstance(item, (list, tuple)) and len(item) == 6:
                    norm_add.append([float(item[0]), float(item[1]), float(item[2]), float(item[3]), float(item[4]), str(item[5])])
                else:
                    raise ValueError(f"Op {idx} add item must be [x1,y1,x2,y2,w,layer] or string, got {item!r}")
            out["add"] = norm_add
            out["add_via"] = [_parse_via(v) for v in out.get("add_via", [])]
            out["remove_via"] = [_parse_via(v) for v in out.get("remove_via", [])]
        normalized.append(out)
    return normalized


def cmd_batch(args: argparse.Namespace) -> None:
    """Execute a JSON list of move-fp / edit-track / edit-refdes / refill ops in one KiCad Python pass."""
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    ops_path = Path(args.file).resolve()
    if not ops_path.is_file():
        sys.exit(f"ERROR: Batch ops file not found: {ops_path}")
    raw = json.loads(ops_path.read_text(encoding="utf-8"))
    try:
        ops = _normalize_batch_ops(raw)
    except ValueError as exc:
        sys.exit(f"ERROR: {exc}")

    script = f"""
import math
import pcbnew

pcb_path = {str(pcb)!r}
ops = {ops!r}
b = pcbnew.LoadBoard(pcb_path)
layer_map = {{"F.Cu": pcbnew.F_Cu, "B.Cu": pcbnew.B_Cu, "In1.Cu": pcbnew.In1_Cu, "In2.Cu": pcbnew.In2_Cu}}

{_PCBNEW_MATCH_SRC}

did_refill = False
for idx, op in enumerate(ops, 1):
    kind = op.get("op")
    if kind == "move-fp":
        fp = b.FindFootprintByReference(op["ref"])
        if fp is None:
            raise SystemExit(f"ERROR [op {{idx}}]: Footprint {{op['ref']!r}} not found")
        old_pads = [(pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y)) for p in fp.Pads()]
        fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(float(op["x"])), pcbnew.FromMM(float(op["y"]))))
        if op.get("rot") is not None:
            fp.SetOrientationDegrees(float(op["rot"]))
        removed_stubs = 0
        if op.get("clean_stubs"):
            for tr in list(b.GetTracks()):
                if type(tr).__name__ == "PCB_TRACK":
                    sx, sy = pcbnew.ToMM(tr.GetStart().x), pcbnew.ToMM(tr.GetStart().y)
                    ex, ey = pcbnew.ToMM(tr.GetEnd().x), pcbnew.ToMM(tr.GetEnd().y)
                    if math.hypot(ex - sx, ey - sy) <= 3.5 and any(
                        math.hypot(sx - px, sy - py) <= 0.05 or math.hypot(ex - px, ey - py) <= 0.05
                        for px, py in old_pads
                    ):
                        b.Delete(tr)
                        removed_stubs += 1
        print(f"[batch {{idx}}] move-fp {{op['ref']}} -> ({{op['x']}}, {{op['y']}}) stubs_removed={{removed_stubs}}")
    elif kind == "edit-track":
        net_name = op["net"]
        net_obj = b.FindNet(net_name)
        net_code = int(net_obj.GetNetCode()) if (net_obj is not None and hasattr(net_obj, "GetNetCode")) else None
        if net_code is None or net_code <= 0:
            for _t in b.GetTracks():
                if _t.GetNetname() == net_name:
                    net_code = int(_t.GetNetCode())
                    break
        if net_code is None or net_code <= 0:
            for _fp in b.GetFootprints():
                for _p in _fp.Pads():
                    if _p.GetNetname() == net_name:
                        net_code = int(_p.GetNetCode())
                        break
                if net_code is not None and net_code > 0:
                    break
        if net_code is None or net_code <= 0:
            raise SystemExit(f"ERROR [op {{idx}}]: Net {{net_name!r}} not found")
        removed = removed_vias = added = added_vias = 0
        if op.get("clear"):
            for t in list(b.GetTracks()):
                if t.GetNetname() == net_name:
                    if type(t).__name__ == "PCB_VIA":
                        b.Delete(t); removed_vias += 1
                    elif type(t).__name__ == "PCB_TRACK":
                        b.Delete(t); removed += 1
        for rx1, ry1, rx2, ry2 in op.get("remove", []):
            hits = [t for t in list(b.GetTracks()) if type(t).__name__ == "PCB_TRACK" and t.GetNetname() == net_name and _match(t.GetStart(), t.GetEnd(), rx1, ry1, rx2, ry2)]
            if not hits:
                raise SystemExit(f"ERROR [op {{idx}}]: Segment ({{rx1}},{{ry1}})->({{rx2}},{{ry2}}) not found on {{net_name!r}}")
            for h in hits:
                b.Delete(h); removed += 1
        for vx, vy in op.get("remove_via", []):
            hits = [t for t in list(b.GetTracks()) if type(t).__name__ == "PCB_VIA" and t.GetNetname() == net_name and math.hypot(pcbnew.ToMM(t.GetPosition().x) - vx, pcbnew.ToMM(t.GetPosition().y) - vy) <= 0.05]
            if not hits:
                raise SystemExit(f"ERROR [op {{idx}}]: Via ({{vx}},{{vy}}) not found on {{net_name!r}}")
            for h in hits:
                b.Delete(h); removed_vias += 1
        for ax1, ay1, ax2, ay2, width_mm, lay in op.get("add", []):
            seg = pcbnew.PCB_TRACK(b)
            seg.SetLayer(layer_map[lay]); seg.SetWidth(pcbnew.FromMM(float(width_mm)))
            seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(float(ax1)), pcbnew.FromMM(float(ay1))))
            seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(float(ax2)), pcbnew.FromMM(float(ay2))))
            b.Add(seg); seg.SetNetCode(net_code)
            assert seg.GetNetname() == net_name
            added += 1
        v_sz = float(op.get("via_size", 0.6))
        v_dr = float(op.get("via_drill", 0.3))
        for vx, vy in op.get("add_via", []):
            via = pcbnew.PCB_VIA(b)
            via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(float(vx)), pcbnew.FromMM(float(vy))))
            via.SetWidth(pcbnew.FromMM(v_sz)); via.SetDrill(pcbnew.FromMM(v_dr))
            via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
            b.Add(via); via.SetNetCode(net_code)
            assert via.GetNetname() == net_name
            added_vias += 1
        print(f"[batch {{idx}}] edit-track {{net_name}}: -{{removed}}s/-{{removed_vias}}v +{{added}}s/+{{added_vias}}v")
    elif kind == "edit-refdes":
        fp = b.FindFootprintByReference(op["ref"])
        if fp is None:
            raise SystemExit(f"ERROR [op {{idx}}]: Footprint {{op['ref']!r}} not found")
        ref_txt = fp.Reference()
        pos = ref_txt.GetPosition()
        nx = float(op["x"]) if "x" in op else pcbnew.ToMM(pos.x) + float(op.get("dx", 0.0))
        ny = float(op["y"]) if "y" in op else pcbnew.ToMM(pos.y) + float(op.get("dy", 0.0))
        ref_txt.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(nx), pcbnew.FromMM(ny)))
        if op.get("rot") is not None:
            ref_txt.SetTextAngleDegrees(float(op["rot"]))
        print(f"[batch {{idx}}] edit-refdes {{op['ref']}} -> ({{nx:.2f}}, {{ny:.2f}})")
    elif kind == "add-silk":
        txt = pcbnew.PCB_TEXT(b)
        txt.SetText(str(op["text"]))
        txt.SetLayer(pcbnew.B_SilkS if op.get("layer") == "B.SilkS" else pcbnew.F_SilkS)
        txt.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(float(op["x"])), pcbnew.FromMM(float(op["y"]))))
        sz = float(op.get("size", 1.0))
        th = float(op.get("thickness", 0.15))
        txt.SetTextSize(pcbnew.VECTOR2I(pcbnew.FromMM(sz), pcbnew.FromMM(sz)))
        txt.SetTextThickness(pcbnew.FromMM(th))
        if op.get("rot") is not None:
            txt.SetTextAngleDegrees(float(op["rot"]))
        b.Add(txt)
        print(f"[batch {{idx}}] add-silk {{op['text']!r}} @ ({{op['x']}}, {{op['y']}})")
    elif kind == "refill":
        pcbnew.ZONE_FILLER(b).Fill(b.Zones())
        did_refill = True
        print(f"[batch {{idx}}] refilled {{len(b.Zones())}} zone(s)")
    else:
        raise SystemExit(f"ERROR [op {{idx}}]: Unknown batch op {{kind!r}}")

if {bool(args.refill)!r} and not did_refill:
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    print(f"[batch] refilled {{len(b.Zones())}} zone(s)")

b.Save(pcb_path)
print(f"[batch] Saved -> {{pcb_path}}")
"""
    _run_kicad_py(script)
    if args.drc:
        cmd_drc(argparse.Namespace(pcb=pcb, json_out=None, schematic_parity=False, max_items=10, fail_on_error=False))


def main() -> None:
    parser = argparse.ArgumentParser(description="Live KiCad 10 IPC (kipy) helper commands.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show board summary and check for duplicate refdes")

    fg = sub.add_parser("free-grid", help="Find footprint-and-track-free placement pockets")
    fg.add_argument("--w", type=float, required=True)
    fg.add_argument("--h", type=float, required=True)
    fg.add_argument("--x0", type=float, required=True)
    fg.add_argument("--x1", type=float, required=True)
    fg.add_argument("--y0", type=float, required=True)
    fg.add_argument("--y1", type=float, required=True)
    fg.add_argument("--step", type=int, default=2)
    fg.add_argument("--include-fcu-tracks", action="store_true")
    fg.add_argument("--exclude", nargs="*", default=[])

    vp = sub.add_parser("check-via-in-pad", help="Flag vias sitting inside pads")
    vp.add_argument("--tol-mm", type=float, default=0.4)

    wn = sub.add_parser("widen-nets", help="Widen tracks on target nets with optional DRC rollback")
    wn.add_argument("--nets", nargs="+", required=True)
    wn.add_argument("--width-mm", type=float, required=True)
    wn.add_argument("--safe-drc", action="store_true")
    wn.add_argument("--reload", action="store_true")

    rt = sub.add_parser("route", help="Compact KiCadRoutingTools wrapper (--escalation off, optional --refill --reload)")
    rt.add_argument("pcb", type=Path)
    rt.add_argument("--nets", nargs="+", required=True)
    rt.add_argument("--layers", nargs="+", default=["F.Cu", "B.Cu"], help="Copper layers to route on (default: F.Cu B.Cu).")
    rt.add_argument("--out", type=Path, default=None)
    rt.add_argument(
        "--track-width",
        type=float,
        default=None,
        help="Explicit width override. Omit to route each net at its own netclass width.",
    )
    rt.add_argument("--force-reroute", action="store_true")
    rt.add_argument("--power-nets", nargs="*", default=[])
    rt.add_argument("--power-nets-widths", nargs="*", type=float, default=[])
    rt.add_argument(
        "--ordering",
        choices=["inside_out", "mps", "original", "bus"],
        default=None,
        help="Net ordering strategy (default: router's mps). 'original' honours the --nets order, "
             "'bus' groups clustered nets so they share a corridor.",
    )
    rt.add_argument(
        "--via-cost",
        type=int,
        default=None,
        help="Penalty for placing a via, in 0.1 mm grid steps (router default 75 = 7.5 mm of path). "
             "Raise it to bias a reroute toward staying on one layer.",
    )
    rt.add_argument("--via-size", type=float, default=None, help="Via outer diameter in mm (default: board netclass)")
    rt.add_argument("--via-drill", type=float, default=None, help="Via drill in mm (default: board netclass)")
    rt.add_argument("--grid-step", type=float, default=None, help="Routing grid step in mm (e.g. 0.05 or 0.025 for off-grid pads)")
    rt.add_argument("--bus", action="store_true", help="Enable bus-group route planning")
    rt.add_argument(
        "--length-match-group",
        action="append",
        nargs="+",
        default=[],
        dest="length_match_groups",
        help="Net patterns to length-match as one group (repeatable); also pulls a pair to equal length",
    )
    rt.add_argument(
        "--length-match-tolerance",
        type=float,
        default=None,
        help="Acceptable length spread within a match group, mm (router default 0.1)",
    )
    rt.add_argument("--fab-tier", choices=["standard", "advanced", "auto"], default="standard")
    rt.add_argument("--escalation", choices=["off", "board", "fab"], default="off")
    rt.add_argument("--strict-sizes", action="store_true", help="Exit non-zero if any feature was delivered below its requested size")
    rt.add_argument("--refill", action="store_true")
    rt.add_argument(
        "--island-mode",
        type=int,
        choices=[-1, 0, 1, 2],
        default=-1,
        help="Zone island removal for --refill (default -1: respect each zone's saved setting)",
    )
    rt.add_argument("--reload", action="store_true")
    rt.add_argument("--timeout", type=int, default=None, help="Optional timeout in seconds for route.py (defaults to 45s when --out is used)")

    rd = sub.add_parser("route-diff", help="Coupled differential-pair router wrapper (KiCadRoutingTools route_diff.py)")
    rd.add_argument("pcb", type=Path)
    rd.add_argument("--nets", nargs="+", required=True)
    rd.add_argument("--layers", nargs="+", default=["F.Cu", "B.Cu"])
    rd.add_argument("--out", type=Path, default=None)
    rd.add_argument("--track-width", type=float, default=None)
    rd.add_argument("--diff-pair-gap", type=float, default=None)
    rd.add_argument("--impedance", type=float, default=None)
    rd.add_argument("--force-reroute", action="store_true")
    rd.add_argument("--ordering", choices=["inside_out", "mps", "original"], default=None)
    rd.add_argument("--via-cost", type=int, default=None)
    rd.add_argument("--via-size", type=float, default=None)
    rd.add_argument("--via-drill", type=float, default=None)
    rd.add_argument("--fab-tier", choices=["standard", "advanced", "auto"], default="standard")
    rd.add_argument("--escalation", choices=["off", "board", "fab"], default="off")
    rd.add_argument("--strict-sizes", action="store_true")
    rd.add_argument("--refill", action="store_true")
    rd.add_argument("--island-mode", type=int, choices=[-1, 0, 1, 2], default=-1)
    rd.add_argument("--reload", action="store_true")
    rd.add_argument("--timeout", type=int, default=None)

    gr = sub.add_parser("grid-route", help="Route a point-to-point octilinear A* connection via grid_router.py")
    gr.add_argument("pcb", type=Path)
    gr.add_argument("--net", required=True)
    gr.add_argument("--from", dest="src", nargs=2, type=float, required=True, metavar=("X", "Y"))
    gr.add_argument("--to", dest="dst", nargs=2, type=float, required=True, metavar=("X", "Y"))
    gr.add_argument("--start-layers", nargs="+", choices=["F.Cu", "B.Cu"], default=["F.Cu"])
    gr.add_argument("--goal-layers", nargs="+", choices=["F.Cu", "B.Cu"], default=["F.Cu", "B.Cu"])
    gr.add_argument("--bbox", nargs=4, type=float, default=None, metavar=("X0", "Y0", "X1", "Y1"))
    gr.add_argument("--margin", type=float, default=8.0)
    gr.add_argument("--grid", type=float, default=0.2)
    gr.add_argument("--width", type=float, default=None)
    gr.add_argument("--bcu-penalty", type=float, default=0.15)
    gr.add_argument("--out", default=None)
    gr.add_argument("--reload", action="store_true")

    cd = sub.add_parser("clean-dangling", help="Delete track_dangling and via_dangling items via DRC + kipy")
    cd.add_argument("--reload", action="store_true")
    lc = sub.add_parser("layout-check", help="Compact copper layout & route-to-placement scorecard (live GUI or offline PCB)")
    lc.add_argument("pcb", nargs="?", type=Path, default=None, help="Optional .kicad_pcb path for offline route scorecard")
    lc.add_argument("--drc", action="store_true", help="Run headless kicad-cli DRC for unconnected/blocking-net hints")
    lc.add_argument("--drc-json", type=Path, default=None, help="Reuse an existing kicad-cli DRC JSON report")
    lc.add_argument("--top", type=int, default=10, help="Rows to show for top detours / unconnected details")
    lc.add_argument("--json", action="store_true", help="Emit scorecard JSON")

    rp = sub.add_parser("check-ref-plane", help="Report where signal tracks leave their reference plane (KiCadRoutingTools)")
    rp.add_argument("pcb", type=Path)
    rp.add_argument("--nets", nargs="*", default=[])
    rp.add_argument("--step", type=float, default=None)
    rp.add_argument("--json", type=Path, default=None)

    pd_cmd = sub.add_parser("check-power-drop", help="Report voltage drop per load and current per via (KiCadRoutingTools)")
    pd_cmd.add_argument("pcb", type=Path)
    pd_cmd.add_argument("--loads", type=Path, required=True)
    pd_cmd.add_argument("--via-plating-um", type=float, default=None)
    pd_cmd.add_argument("--pour-mesh-mm", type=float, default=None)
    pd_cmd.add_argument("--temp-rise", type=float, default=None)
    pd_cmd.add_argument("--json", type=Path, default=None)

    az = sub.add_parser("add-zone", help="Add a rectangular or custom copper pour zone via pcbnew and refill")
    az.add_argument("pcb", type=Path)
    az.add_argument("--net", required=True)
    az.add_argument("--layer", default="F.Cu")
    az.add_argument("--x0", type=float, default=None)
    az.add_argument("--y0", type=float, default=None)
    az.add_argument("--x1", type=float, default=None)
    az.add_argument("--y1", type=float, default=None)
    az.add_argument("--pts", nargs="+", default=None, help="Custom polygon vertices as x,y pairs")
    az.add_argument("--priority", type=int, default=1)
    az.add_argument("--clearance", type=float, default=0.2)
    az.add_argument("--min-thickness", type=float, default=0.2)
    az.add_argument("--island-mode", type=int, choices=[0, 1, 2], default=0)
    az.add_argument("--chamfer", type=float, default=0.0)
    az.add_argument("--pad-connect", choices=["solid", "thermal"], default=None)
    az.add_argument("--check-drc", action="store_true")
    az.add_argument("--reload", action="store_true")

    ap = sub.add_parser("add-power-pour", help="Auto-generate chamfered outer-layer polygons around clustered power/SW pads")
    ap.add_argument("pcb", type=Path)
    ap.add_argument("--nets", nargs="+", required=True)
    ap.add_argument("--layer", default="F.Cu")
    ap.add_argument("--pad-margin-mm", type=float, default=0.45)
    ap.add_argument("--cluster-gap-mm", type=float, default=8.0)
    ap.add_argument("--priority", type=int, default=2)
    ap.add_argument("--clearance", type=float, default=0.2)
    ap.add_argument("--min-thickness", type=float, default=0.2)
    ap.add_argument("--chamfer", type=float, default=0.3)
    ap.add_argument("--pad-connect", choices=["solid", "thermal"], default="solid")
    ap.add_argument("--include-single", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--refill", action="store_true")
    ap.add_argument("--check-drc", action="store_true")
    ap.add_argument("--reload", action="store_true")

    bp = sub.add_parser("add-bcu-gnd-pour", help="Add a full B.Cu GND copper pour via pcbnew_ops")
    bp.add_argument("pcb", type=Path)
    bp.add_argument("--inset-mm", type=float, default=0.3)
    bp.add_argument("--priority", type=int, default=0)
    bp.add_argument("--check-drc", action="store_true")
    bp.add_argument("--reload", action="store_true")

    sv = sub.add_parser("add-gnd-stitch-vias", help="Add perimeter GND stitching vias via pcbnew_ops")
    sv.add_argument("pcb", type=Path)
    sv.add_argument("--pitch-mm", type=float, default=6.0)
    sv.add_argument("--inset-mm", type=float, default=2.0)
    sv.add_argument("--clearance-mm", type=float, default=1.5)
    sv.add_argument("--check-drc", action="store_true")
    sv.add_argument("--reload", action="store_true")

    ep = sub.add_parser("add-ep-vias", help="Add thermal GND via grid inside U* exposed thermal pads via pcbnew_ops")
    ep.add_argument("pcb", type=Path)
    ep.add_argument("--pitch-mm", type=float, default=1.0)
    ep.add_argument("--edge-margin-mm", type=float, default=0.45)
    ep.add_argument("--min-vias", type=int, default=4)
    ep.add_argument("--via-size-mm", type=float, default=0.6)
    ep.add_argument("--via-drill-mm", type=float, default=0.3)
    ep.add_argument("--check-drc", action="store_true")
    ep.add_argument("--reload", action="store_true")

    sf_pour = sub.add_parser("strip-fcu-gnd-pour", help="Drop safe GND via fanouts for F.Cu SMD pads and remove F.Cu GND zone(s)")
    sf_pour.add_argument("pcb", type=Path)
    sf_pour.add_argument("--via-size-mm", type=float, default=0.6)
    sf_pour.add_argument("--via-drill-mm", type=float, default=0.3)
    sf_pour.add_argument("--check-drc", action="store_true")
    sf_pour.add_argument("--reload", action="store_true")

    ld = sub.add_parser("live-drc", help="Run kicad-cli DRC on unsaved live kipy board snapshot")
    ld.add_argument("board_dir", type=Path)

    dr = sub.add_parser("drc", help="Headless kicad-cli DRC with error/unconnected detail")
    dr.add_argument("pcb", type=Path)
    dr.add_argument("--schematic-parity", action="store_true", help="Also compare the layout against the schematic")
    dr.add_argument("--json-out", type=Path, default=None, help="Keep the raw JSON report at this path")
    dr.add_argument("--max-items", type=int, default=10, help="Detail rows to print per category")
    dr.add_argument("--hide-zone-errors", action="store_true", help="Filter unrefilled-zone clearance/hole_clearance errors in detail output and --fail-on-error")
    dr.add_argument("--fail-on-error", action="store_true", help="Exit 1 if any error or unconnected item remains")

    sub.add_parser("reload", help="Revert the open KiCad GUI board from disk (after a headless edit)")

    sf = sub.add_parser("swap-footprint", help="Headlessly swap a component footprint while preserving placement and pad nets")
    sf.add_argument("pcb", type=Path)
    sf.add_argument("--ref", required=True)
    sf.add_argument("--lib", required=True, help="Library directory name (e.g. Resistor_SMD.pretty)")
    sf.add_argument("--fp", required=True, help="Footprint name inside --lib")
    sf.add_argument("--value", default=None)
    sf.add_argument("--x", type=float, default=None)
    sf.add_argument("--y", type=float, default=None)
    sf.add_argument("--rot", type=float, default=None)

    rc = sub.add_parser("remove-component", help="Headlessly remove footprints, clear pad nets, and delete orphaned net copper")
    rc.add_argument("pcb", type=Path)
    rc.add_argument("--refs", nargs="+", default=[])
    rc.add_argument("--nets", nargs="*", default=[])
    rc.add_argument("--clear-pads", nargs="*", default=[], help="REF:PAD pairs to clear net code on (e.g. U2:41)")

    sk = sub.add_parser("add-silk", help="Headlessly add or reposition silkscreen text")
    sk.add_argument("pcb", type=Path)
    sk.add_argument("--text", default="")
    sk.add_argument("--x", type=float, required=True)
    sk.add_argument("--y", type=float, required=True)
    sk.add_argument("--size", type=float, default=None)
    sk.add_argument("--thickness", type=float, default=None)
    sk.add_argument("--layer", choices=["F.SilkS", "B.SilkS"], default="F.SilkS")
    sk.add_argument("--move-existing", default=None, help="Move an existing PCB_TEXT with this exact string instead of adding")
    sk.add_argument("--near", nargs=2, type=float, default=None, metavar=("X", "Y"), help="Only match --move-existing within --radius mm of (X, Y)")
    sk.add_argument("--radius", type=float, default=2.5, help="Match radius in mm for --near (default: 2.5)")
    sk.add_argument("--all", action="store_true", help="Move all matches within --radius instead of only the closest single match")
    sk.add_argument("--justify", choices=["left", "center", "right"], default=None)
    sk.add_argument("--mirrored", action="store_true")

    er = sub.add_parser("edit-refdes", help="Headlessly reposition/rotate a footprint reference or strip stray '*' user text")
    er.add_argument("pcb", type=Path)
    er.add_argument("--ref", required=True)
    er.add_argument("--x", type=float, default=None)
    er.add_argument("--y", type=float, default=None)
    er.add_argument("--rot", type=float, default=None)
    er.add_argument("--hide", action="store_true")
    er.add_argument("--show", action="store_true")
    er.add_argument("--strip-user-stars", action="store_true")

    mf = sub.add_parser("move-fp", help="Headlessly move or rotate a footprint on the PCB")
    mf.add_argument("pcb", type=Path)
    mf.add_argument("--ref", required=True)
    mf.add_argument("--x", type=float, default=None)
    mf.add_argument("--y", type=float, default=None)
    mf.add_argument("--rot", type=float, default=None)
    mf.add_argument("--clean-stubs", action="store_true", help="Remove <=3.5mm track stubs/vias anchored at old pad coordinates")

    pd = sub.add_parser("prune-dangling", help="Headlessly delete dangling track segments and vias reported by DRC")
    pd.add_argument("pcb", type=Path)
    pd.add_argument("--padless", action="store_true", help="Also prune padless outer-layer pour trace/via loops")

    ppd = sub.add_parser("prune-padless", help="Headlessly delete padless outer-layer pour trace/via loops and refill zones")
    ppd.add_argument("pcb", type=Path)

    at = sub.add_parser("add-teardrops", help="Headlessly enable KiCad 10 teardrops on pads/vias and refill zones")
    at.add_argument("pcb", type=Path)
    at.add_argument("--tht-only", action="store_true", help="Only enable teardrops on PTH pads (default: all pads + vias)")
    at.add_argument("--pads-only", action="store_true", help="Skip vias when enabling teardrops")

    stw = sub.add_parser("set-track-width", help="Headlessly resize track segments on a net")
    stw.add_argument("pcb", type=Path)
    stw.add_argument("--net", required=True)
    stw.add_argument("--to-width", type=float, required=True)
    stw.add_argument("--from-width", type=float, default=None)
    stw.add_argument("--min-len", type=float, default=0.0)
    stw.add_argument("--tol", type=float, default=0.02)

    et = sub.add_parser("edit-track", help="Headlessly remove/add straight segments and vias on a net (e.g. chamfer 90-deg bends)")
    et.add_argument("pcb", type=Path)
    et.add_argument("--net", required=True)
    et.add_argument("--clear", action="store_true", help="Remove all existing tracks and vias on --net before adding")
    et.add_argument("--remove", nargs=4, action="append", default=[], metavar=("X1", "Y1", "X2", "Y2"))
    et.add_argument("--remove-via", nargs=2, action="append", default=[], metavar=("X", "Y"))
    et.add_argument("--add", nargs=6, action="append", default=[], metavar=("X1", "Y1", "X2", "Y2", "WIDTH", "LAYER"))
    et.add_argument("--add-via", nargs=2, action="append", default=[], metavar=("X", "Y"))
    et.add_argument("--via-size", type=float, default=0.6, help="Outer pad diameter in mm for --add-via (default: 0.6)")
    et.add_argument("--via-drill", type=float, default=0.3, help="Drill diameter in mm for --add-via (default: 0.3)")
    et.add_argument("--move-via", nargs=4, action="append", default=[], metavar=("OLD_X", "OLD_Y", "NEW_X", "NEW_Y"))
    et.add_argument("--resize-via", nargs=4, action="append", default=[], metavar=("X", "Y", "SIZE", "DRILL"))
    et.add_argument("--set-via-net", nargs=3, action="append", default=[], metavar=("X", "Y", "NEW_NET"))

    af = sub.add_parser("add-footprint", help="Headlessly place a library footprint (e.g. fiducial) on the PCB")
    af.add_argument("pcb", type=Path)
    af.add_argument("--ref", required=True)
    af.add_argument("--lib", required=True, help="Library directory name (e.g. Fiducial.pretty)")
    af.add_argument("--fp", required=True, help="Footprint name inside --lib")
    af.add_argument("--x", type=float, required=True)
    af.add_argument("--y", type=float, required=True)
    af.add_argument("--rot", type=float, default=0.0)
    af.add_argument("--value", default=None)
    af.add_argument("--layer", choices=["F.Cu", "B.Cu"], default="F.Cu")
    af.add_argument("--hide-ref", action="store_true")
    af.add_argument("--exclude-from-bom", action="store_true")

    ifp = sub.add_parser("inspect-fp", help="Headlessly dump footprint positions, rotations, and pad nets")
    ifp.add_argument("pcb", type=Path)
    ifp.add_argument("pos_refs", nargs="*", default=[], metavar="REF", help="Optional positional footprint ref(s)")
    ifp.add_argument("--refs", nargs="*", default=[])
    ifp.add_argument("--box", nargs=4, type=float, default=None, metavar=("X0", "Y0", "X1", "Y1"))
    ifp.add_argument("--layer", choices=["F.Cu", "B.Cu"], default=None)
    ifp.add_argument("--bbox", action="store_true", help="Include footprint bounding box coordinates")

    ins = sub.add_parser("inspect-nets", help="Headlessly dump tracks and vias on target nets or in a --box")
    ins.add_argument("pcb", type=Path)
    ins.add_argument("--nets", nargs="*", default=[])
    ins.add_argument("--box", nargs=4, type=float, default=None, metavar=("X0", "Y0", "X1", "Y1"))
    ins.add_argument("--layer", choices=["F.Cu", "B.Cu", "In1.Cu", "In2.Cu"], default=None)

    czi = sub.add_parser("check-zone-islands", help="Headlessly list zone islands and flag islands without a same-net via/PTH")
    czi.add_argument("pcb", type=Path)
    czi.add_argument("--net", default="GND", help="Net name to inspect (default: GND)")
    czi.add_argument("--layer", choices=["F.Cu", "B.Cu", "In1.Cu", "In2.Cu"], default=None)
    czi.add_argument("--min-area", type=float, default=0.0, help="Skip islands smaller than this area in mm2")
    czi.add_argument("--all", action="store_true", help="Print anchored islands too, not only orphans")

    rc = sub.add_parser("render-closeups", help="Render top/bottom 3D PNGs and crop quadrant closeups")
    rc.add_argument("pcb", type=Path)
    rc.add_argument("--out-dir", type=Path, default=Path(".agents/state/renders"))
    rc.add_argument("--size", type=int, default=2000)
    rc.add_argument("--skip-render", action="store_true", help="Reuse existing top.png/bottom.png in --out-dir")

    st = sub.add_parser("simplify-traces", help="Merge consecutive collinear same-width degree-2 track segments")
    st.add_argument("pcb", type=Path)

    isk = sub.add_parser("inspect-silk", help="Headlessly inspect refdes positions, overlaps, and standalone silk texts")
    isk.add_argument("pcb", type=Path)
    isk.add_argument("--refs", nargs="*", default=[])
    isk.add_argument("--issues-only", action="store_true")
    isk.add_argument("--include-texts", action="store_true")

    iz = sub.add_parser("inspect-zones", help="Headlessly dump zone nets, layers, priorities, clearances, and outlines")
    iz.add_argument("pcb", type=Path)
    iz.add_argument("--net", default=None)
    iz.add_argument("--layer", choices=["F.Cu", "B.Cu", "In1.Cu", "In2.Cu"], default=None)
    iz.add_argument("--verts", action="store_true")

    ez = sub.add_parser("edit-zone", help="Headlessly update an existing zone's net, priority, clearance, or polygon")
    ez.add_argument("pcb", type=Path)
    ez.add_argument("--index", type=int, required=True)
    ez.add_argument("--net", default=None)
    ez.add_argument("--priority", type=int, default=None)
    ez.add_argument("--clearance", type=float, default=None)
    ez.add_argument("--min-thickness", type=float, default=None)
    ez.add_argument("--island-mode", type=int, choices=[0, 1, 2], default=None)
    ez.add_argument("--rect", nargs=4, type=float, default=None, metavar=("X0", "Y0", "X1", "Y1"))
    ez.add_argument("--chamfer", type=float, default=0.0)
    ez.add_argument("--refill", action="store_true")
    ez.add_argument("--check-drc", action="store_true")
    ez.add_argument("--reload", action="store_true")

    cpp = sub.add_parser("check-power-pads", help="Flag SMD pads on target net(s) lacking a local stub, via, or PTH")
    cpp.add_argument("pcb", type=Path)
    cpp.add_argument("--nets", nargs="+", required=True)
    cpp.add_argument("--all", action="store_true")

    fp_cmd = sub.add_parser("fanout-pads", help="Add clearance-checked short stub + via fanouts for SMD pads on target net(s)")
    fp_cmd.add_argument("pcb", type=Path)
    fp_cmd.add_argument("--nets", nargs="+", required=True)
    fp_cmd.add_argument("--refs", nargs="*", default=[])
    fp_cmd.add_argument("--stub-width", type=float, default=0.25)
    fp_cmd.add_argument("--via-size", type=float, default=0.6)
    fp_cmd.add_argument("--via-drill", type=float, default=0.3)
    fp_cmd.add_argument("--clearance-mm", type=float, default=0.2)
    fp_cmd.add_argument("--refill", action="store_true")
    fp_cmd.add_argument("--check-drc", action="store_true")
    fp_cmd.add_argument("--reload", action="store_true")

    bt = sub.add_parser("batch", help="Run a JSON list of move-fp/edit-track/edit-refdes/add-silk/refill ops in one KiCad pass")
    bt.add_argument("pcb", type=Path)
    bt.add_argument("--file", type=Path, required=True, help="JSON file containing ops list or {'ops': [...]}")
    bt.add_argument("--refill", action="store_true", help="Refill zones after applying ops")
    bt.add_argument("--drc", action="store_true", help="Run kicad-cli DRC after saving")

    args = parser.parse_args()
    {
        "status": cmd_status,
        "free-grid": cmd_free_grid,
        "check-via-in-pad": cmd_check_via_in_pad,
        "widen-nets": cmd_widen_nets,
        "route": cmd_route,
        "route-diff": cmd_route_diff,
        "grid-route": cmd_grid_route,
        "clean-dangling": cmd_clean_dangling,
        "layout-check": cmd_layout_check,
        "check-ref-plane": cmd_check_ref_plane,
        "check-power-drop": cmd_check_power_drop,
        "add-zone": cmd_add_zone,
        "add-power-pour": cmd_add_power_pour,
        "add-bcu-gnd-pour": cmd_add_bcu_gnd_pour,
        "add-gnd-stitch-vias": cmd_add_gnd_stitch_vias,
        "add-ep-vias": cmd_add_ep_vias,
        "strip-fcu-gnd-pour": cmd_strip_fcu_gnd_pour,
        "live-drc": cmd_live_drc,
        "drc": cmd_drc,
        "reload": cmd_reload,
        "swap-footprint": cmd_swap_footprint,
        "remove-component": cmd_remove_component,
        "add-silk": cmd_add_silk,
        "edit-refdes": cmd_edit_refdes,
        "move-fp": cmd_move_fp,
        "prune-dangling": cmd_prune_dangling,
        "prune-padless": cmd_prune_padless,
        "add-teardrops": cmd_add_teardrops,
        "set-track-width": cmd_set_track_width,
        "edit-track": cmd_edit_track,
        "add-footprint": cmd_add_footprint,
        "inspect-fp": cmd_inspect_fp,
        "inspect-silk": cmd_inspect_silk,
        "inspect-zones": cmd_inspect_zones,
        "edit-zone": cmd_edit_zone,
        "check-power-pads": cmd_check_power_pads,
        "fanout-pads": cmd_fanout_pads,
        "inspect-nets": cmd_inspect_nets,
        "check-zone-islands": cmd_check_zone_islands,
        "render-closeups": cmd_render_closeups,
        "simplify-traces": cmd_simplify_traces,
        "batch": cmd_batch,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
