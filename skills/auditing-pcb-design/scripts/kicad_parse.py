#!/usr/bin/env python3
"""Shared KiCad 8/9/10 report and S-expression (.kicad_pcb / BOM) parsers."""

from __future__ import annotations

import csv
import json
import math
import re
from collections import Counter
from pathlib import Path

HIGH_CURRENT_NET_KEYWORDS = (
    "12V", "5V", "VBUS", "SYS", "BAT", "SW1", "SW2", "PMID",
    "VM", "MOT", "VBAT",
)


def parse_erc(erc_path: Path) -> dict:
    """Parse KiCad ERC JSON report into summary counts and violation lines."""
    data = json.loads(erc_path.read_text(encoding="utf-8"))
    by_sev: Counter = Counter()
    by_type: Counter = Counter()
    errors: list[str] = []
    warnings: list[str] = []

    for sheet in data.get("sheets", []):
        spath = sheet.get("path", "/")
        for v in sheet.get("violations", []):
            sev = v.get("severity", "unknown")
            vtype = v.get("type", "unknown")
            by_sev[sev] += 1
            by_type[(sev, vtype)] += 1
            items = " | ".join(
                f"{i.get('description', '')} @ ({i.get('pos', {}).get('x', 0):.2f},{i.get('pos', {}).get('y', 0):.2f})"
                for i in v.get("items", [])
            )
            line = f"{vtype} ({spath}): {v.get('description', '')} -> {items}"
            if sev == "error":
                errors.append(line)
            else:
                warnings.append(line)

    return {
        "date": data.get("date"),
        "kicad_version": data.get("kicad_version"),
        "errors": by_sev["error"],
        "warnings": by_sev["warning"],
        "by_type": {f"{k[0]}:{k[1]}": c for k, c in by_type.most_common()},
        "error_details": errors,
        "warning_details": warnings,
    }


def parse_drc(drc_path: Path) -> dict:
    """Parse KiCad DRC JSON report into summary counts, non-silk warnings, and unrouted nets."""
    data = json.loads(drc_path.read_text(encoding="utf-8"))
    viols = data.get("violations", [])
    unconn = data.get("unconnected_items", [])
    parity = data.get("schematic_parity", [])

    by_sev = Counter(v.get("severity", "unknown") for v in viols)
    by_type = Counter((v.get("severity", "unknown"), v.get("type", "unknown")) for v in viols)

    error_details = []
    non_silk_warnings = []
    for v in viols:
        items = " | ".join(
            f"{i.get('description', '')} @ ({i.get('pos', {}).get('x', 0):.2f},{i.get('pos', {}).get('y', 0):.2f})"
            for i in v.get("items", [])
        )
        line = f"{v.get('type')}: {v.get('description')} -> {items}"
        if v.get("severity") == "error":
            error_details.append(line)
        elif v.get("severity") == "warning" and not v.get("type", "").startswith("silk_"):
            non_silk_warnings.append(line)

    unconn_by_net: Counter = Counter()
    non_gnd_unconn: list[str] = []
    for u in unconn:
        nets = set()
        parts = []
        for i in u.get("items", []):
            desc = i.get("description", "")
            pos = i.get("pos", {})
            parts.append(f"{desc} @ ({pos.get('x', 0):.2f},{pos.get('y', 0):.2f})")
            m = re.search(r"\[([^\]]+)\]", desc)
            if m:
                nets.add(m.group(1))
        net_key = ", ".join(sorted(nets)) or "unknown"
        unconn_by_net[net_key] += 1
        if nets != {"GND"}:
            non_gnd_unconn.append(" | ".join(parts))

    return {
        "date": data.get("date"),
        "errors": by_sev["error"],
        "warnings": by_sev["warning"],
        "unconnected": len(unconn),
        "schematic_parity_drc": len(parity),
        "by_type": {f"{k[0]}:{k[1]}": c for k, c in by_type.most_common()},
        "error_details": error_details,
        "non_silk_warnings": non_silk_warnings,
        "unconnected_by_net": dict(unconn_by_net.most_common()),
        "non_gnd_unconnected": non_gnd_unconn,
    }


def parse_bom(bom_path: Path) -> dict[str, tuple[str, str]]:
    """Parse KiCad BOM CSV into {ref: (value, footprint)}."""
    parts: dict[str, tuple[str, str]] = {}
    with open(bom_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        ref_col = next((c for c in fields if "Ref" in c), fields[0])
        val_col = next((c for c in fields if "Val" in c), fields[1])
        fp_col = next((c for c in fields if "Foot" in c), fields[2])
        for row in reader:
            for ref in (r.strip() for r in row[ref_col].split(",") if r.strip()):
                parts[ref] = (row[val_col].strip(), row[fp_col].strip())
    return parts


def parse_pcb_footprints(pcb_path: Path) -> list[dict]:
    """Extract footprints and their pad nets/functions from a .kicad_pcb file."""
    txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    footprints: list[dict] = []

    for m in re.finditer(
        r'\(footprint\s+"([^"]+)"(.*?)(?=\n\t\(footprint\s+|\n\t\(gr_|\n\t\(segment|\n\t\(via|\n\t\(zone|\Z)',
        txt,
        re.S,
    ):
        fp_name, body = m.group(1).strip(), m.group(2)
        ref_m = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', body)
        val_m = re.search(r'\(property\s+"Value"\s+"([^"]+)"', body)
        at_m = re.search(r'\(at\s+([-\d.]+)\s+([-\d.]+)', body.split("(pad ")[0])
        ref = ref_m.group(1).strip() if ref_m else ""
        val = val_m.group(1).strip() if val_m else ""
        fx = float(at_m.group(1)) if at_m else None
        fy = float(at_m.group(2)) if at_m else None

        pad_nets: dict[str, str] = {}
        pad_funcs: dict[str, str] = {}
        for pad_blk in body.split("(pad ")[1:]:
            pm = re.match(r'"([^"]*)"', pad_blk)
            pnum = pm.group(1) if pm else ""
            if not pnum:
                continue
            nm = re.search(r'\(net\s+(?:"([^"]*)"|(\d+)\s+"([^"]*)")\)', pad_blk)
            nname = (nm.group(1) if nm.group(1) is not None else nm.group(3)) if nm else "UNCONNECTED"
            pf = re.search(r'\(pinfunction\s+"([^"]*)"\)', pad_blk)
            pad_nets[pnum] = nname
            pad_funcs[pnum] = pf.group(1) if pf else ""

        footprints.append({
            "ref": ref,
            "footprint": fp_name,
            "value": val,
            "x": fx,
            "y": fy,
            "nets": pad_nets,
            "pad_nets": pad_nets,
            "pad_funcs": pad_funcs,
        })

    return footprints


def parse_pcb_nets(pcb_path: Path | None) -> dict[str, set[str]]:
    """Map uppercase Ref -> set of connected net names from a .kicad_pcb file."""
    if not pcb_path or not pcb_path.exists():
        return {}
    ref_nets: dict[str, set[str]] = {}
    for fp in parse_pcb_footprints(pcb_path):
        if fp["ref"]:
            nets = {n for n in fp["pad_nets"].values() if n and n != "UNCONNECTED"}
            if nets:
                ref_nets[fp["ref"].upper()] = nets
    return ref_nets


def analyze_pcb(pcb_path: Path, bom_parts: dict[str, tuple[str, str]], power_min_mm: float) -> dict:
    """Analyze PCB layers, trace widths, copper pour zones, outline, mounting holes, and parity."""
    txt = pcb_path.read_text(encoding="utf-8", errors="replace")

    # Copper layers
    cu_layers = []
    layers_m = re.search(r"\(layers\s*(.*?)\n\t\)", txt, re.S)
    if layers_m:
        cu_layers = [m.group(1) for m in re.finditer(r'\(\d+\s+"([^"]+)"\s+(?:signal|power|mixed)', layers_m.group(1))]

    # Net ID -> name map (for KiCad 8/9 compatibility)
    net_id_map = {m.group(1): m.group(2) for m in re.finditer(r'\(net\s+(\d+)\s+"([^"]*)"\)', txt)}

    # Segments (supports KiCad 10 `(net "NAME")` and KiCad 8/9 `(net 12)`)
    segs = re.findall(
        r'\(segment\s+\(start\s+([-\d.]+)\s+([-\d.]+)\)\s+\(end\s+([-\d.]+)\s+([-\d.]+)\)\s+\(width\s+([-\d.]+)\)\s+\(layer\s+"([^"]+)"\)\s+\(net\s+(?:"([^"]*)"|(\d+))\)',
        txt,
        re.S,
    )
    layer_counts: Counter = Counter()
    width_counts: Counter = Counter()
    power_widths: dict[str, Counter] = {}
    thin_candidates: dict[tuple[str, str], list[tuple[float, float, str, float, float, float, float]]] = {}
    thin_power_nets: dict[str, list[tuple[float, float, str, float, float, float, float]]] = {}
    short_power_stubs: list[str] = []
    low_current_rails = 0
    sense_bias_nets = 0
    teardrop_zones = 0

    from layout_checks import _load_netclass_lookup

    req_netclass = _load_netclass_lookup(pcb_path)
    for x1_s, y1_s, x2_s, y2_s, w_str, layer, net_str, net_num in segs:
        net_name = net_str if net_str != "" or not net_num else net_id_map.get(net_num, net_num)
        layer_counts[layer] += 1
        width_counts[w_str] += 1
        upper = net_name.upper()
        w_val = float(w_str)
        x1, y1, x2, y2 = float(x1_s), float(y1_s), float(x2_s), float(y2_s)
        seg_len = math.hypot(x2 - x1, y2 - y1)
        is_hi_pwr_nc = bool(req_netclass and req_netclass(net_name)[1] >= 0.80)
        if upper == "GND" or is_hi_pwr_nc or any(k in upper for k in HIGH_CURRENT_NET_KEYWORDS):
            power_widths.setdefault(net_name, Counter())[w_str] += 1
            if upper != "GND" and w_val < power_min_mm:
                if "REGN" in upper or "BATP" in upper:
                    sense_bias_nets += 1
                else:
                    thin_candidates.setdefault((net_name, layer), []).append(
                        (w_val, seg_len, layer, x1, y1, x2, y2)
                    )
        elif ("3.3" in upper or "3V3" in upper) and w_val < power_min_mm:
            low_current_rails += 1

    # Group connected thin segments on the same (net, layer) so chained <2.5mm runs >= 2.5mm are caught
    for (net_name, layer), cand_list in thin_candidates.items():
        adj: dict[tuple[float, float], list[int]] = {}
        for idx, (_, _, _, x1, y1, x2, y2) in enumerate(cand_list):
            adj.setdefault((round(x1, 2), round(y1, 2)), []).append(idx)
            adj.setdefault((round(x2, 2), round(y2, 2)), []).append(idx)
        visited = [False] * len(cand_list)
        for i in range(len(cand_list)):
            if visited[i]:
                continue
            comp: list[int] = []
            stack = [i]
            visited[i] = True
            while stack:
                cur = stack.pop()
                comp.append(cur)
                _, _, _, x1, y1, x2, y2 = cand_list[cur]
                for pt in ((round(x1, 2), round(y1, 2)), (round(x2, 2), round(y2, 2))):
                    for nxt in adj.get(pt, ()):
                        if not visited[nxt]:
                            visited[nxt] = True
                            stack.append(nxt)
            total_len = sum(cand_list[k][1] for k in comp)
            if total_len >= 2.5:
                for k in comp:
                    thin_power_nets.setdefault(net_name, []).append(cand_list[k])
            else:
                for k in comp:
                    w_val, seg_len, lay, x1, y1, x2, y2 = cand_list[k]
                    short_power_stubs.append(
                        f"[{net_name}] {w_val:.3f}mm x {seg_len:.2f}mm on {lay} ({x1:.2f},{y1:.2f})->({x2:.2f},{y2:.2f})"
                    )

    vias = re.findall(r"\(via\s+", txt)
    zones = []
    island_mode_keep_zones: list[tuple[str, str]] = []
    for zm in re.finditer(r'\n\t\(zone\b(.*?)(?=\n\t\(zone\b|\n\)$|\Z)', txt, re.S):
        zhead = zm.group(1)[:1200]
        if "(teardrop" in zhead:
            teardrop_zones += 1
            continue  # KiCad 10 stores pad teardrops as (zone ...) blocks; skip non-pour teardrops
        net_m = re.search(r'\(net_name\s+"([^"]*)"\)|\(net\s+"([^"]*)"\)', zhead)
        lay_m = re.search(r'\(layers?\s+([^\)]+)\)', zhead)
        if net_m and lay_m:
            znet = net_m.group(1) if net_m.group(1) is not None else net_m.group(2)
            zlay = lay_m.group(1).strip().replace('"', "")
            zones.append((znet, zlay))
            # Mode 1 keeps floating islands, which DRC reports as isolated_copper.
            # Mode 0 (always remove) is KiCad's default and the clean setting.
            if "(island_removal_mode 1)" in zhead:
                island_mode_keep_zones.append((znet, zlay))

    # Board outline (Edge.Cuts)
    outline_mm = None
    ec_rects = []
    for rm in re.finditer(r'\n\t\(gr_rect\b(.*?)\n\t\)', txt, re.S):
        body = rm.group(1)
        if '(layer "Edge.Cuts")' in body:
            s = re.search(r'\(start\s+([-\d.]+)\s+([-\d.]+)\)', body)
            e = re.search(r'\(end\s+([-\d.]+)\s+([-\d.]+)\)', body)
            if s and e:
                ec_rects.append((float(s.group(1)), float(s.group(2)), float(e.group(1)), float(e.group(2))))
    ec_lines = []
    for lm in re.finditer(r'\n\t\(gr_line\b(.*?)\n\t\)', txt, re.S):
        body = lm.group(1)
        if '(layer "Edge.Cuts")' in body:
            s = re.search(r'\(start\s+([-\d.]+)\s+([-\d.]+)\)', body)
            e = re.search(r'\(end\s+([-\d.]+)\s+([-\d.]+)\)', body)
            if s and e:
                ec_lines.append((float(s.group(1)), float(s.group(2)), float(e.group(1)), float(e.group(2))))
    if ec_rects:
        best = max(ec_rects, key=lambda r: abs(r[2] - r[0]) * abs(r[3] - r[1]))
        outline_mm = (abs(best[2] - best[0]), abs(best[3] - best[1]))
    elif ec_lines:
        xs = [x for l in ec_lines for x in (l[0], l[2])]
        ys = [y for l in ec_lines for y in (l[1], l[3])]
        outline_mm = (max(xs) - min(xs), max(ys) - min(ys))

    # Footprints, Mounting Holes & Parity
    pcb_fps: dict[str, tuple[str, str]] = {}
    mounting_holes: list[str] = []
    for fp in parse_pcb_footprints(pcb_path):
        if "mountinghole" in fp["footprint"].lower():
            mounting_holes.append(fp["ref"] or fp["footprint"])
        if fp["ref"]:
            pcb_fps[fp["ref"]] = (fp["value"], fp["footprint"])

    for cm in re.finditer(r'\(gr_circle\b.*?\n\t\)', txt, re.S):
        blk = cm.group(0)
        if '"Edge.Cuts"' not in blk:
            continue
        c_xy = re.search(r'\(center\s+([-\d.]+)\s+([-\d.]+)\)', blk)
        e_xy = re.search(r'\(end\s+([-\d.]+)\s+([-\d.]+)\)', blk)
        if c_xy and e_xy:
            cx, cy = float(c_xy.group(1)), float(c_xy.group(2))
            ex, ey = float(e_xy.group(1)), float(e_xy.group(2))
            dia = 2.0 * ((ex - cx) ** 2 + (ey - cy) ** 2) ** 0.5
            mounting_holes.append(f"Edge.Cuts@({cx:.2f},{cy:.2f},Ø{dia:.2f}mm)")

    sch_set = set(bom_parts)
    pcb_set = {
        r for r, (_, fp) in pcb_fps.items()
        if "mountinghole" not in fp.lower()
        and "fiducial" not in fp.lower()
        and not r.startswith("LOGO")
        and not r.startswith("G***")
    }
    only_sch = sorted(sch_set - pcb_set)
    only_pcb = sorted(pcb_set - sch_set)
    val_diff = [
        (r, bom_parts[r][0], pcb_fps[r][0])
        for r in sorted(sch_set & pcb_set)
        if bom_parts[r][0] != pcb_fps[r][0]
    ]

    def _fp_match(sch_fp: str, pcb_fp: str) -> bool:
        if sch_fp == pcb_fp:
            return True
        if ":" in sch_fp and ":" not in pcb_fp:
            return sch_fp.split(":", 1)[1] == pcb_fp
        if ":" in pcb_fp and ":" not in sch_fp:
            return pcb_fp.split(":", 1)[1] == sch_fp
        return False

    fp_diff = [
        (r, bom_parts[r][1], pcb_fps[r][1])
        for r in sorted(sch_set & pcb_set)
        if not _fp_match(bom_parts[r][1], pcb_fps[r][1])
    ]

    return {
        "copper_layers": cu_layers,
        "segments": len(segs),
        "segments_by_layer": dict(layer_counts),
        "track_widths_mm": dict(width_counts.most_common(10)),
        "vias": len(vias),
        "zones": zones,
        "island_mode_keep_zones": island_mode_keep_zones,
        "has_gnd_zone": any(z[0] == "GND" for z in zones),
        "outline_mm": outline_mm,
        "mounting_holes": mounting_holes,
        "thin_power_nets": {
            n: {
                "min_mm": min(s[0] for s in seg_list),
                "thin_segments": len(seg_list),
                "all_widths": dict(power_widths[n]),
                "examples": [
                    f"{w:.3f}mm x {ln:.2f}mm on {lay} ({x1:.2f},{y1:.2f})->({x2:.2f},{y2:.2f})"
                    for w, ln, lay, x1, y1, x2, y2 in sorted(seg_list, key=lambda x: -x[1])[:5]
                ],
            }
            for n, seg_list in sorted(thin_power_nets.items())
        },
        "filtered": {
            "teardrop_zones": teardrop_zones,
            "short_power_stubs": short_power_stubs,
            "low_current_rails": low_current_rails,
            "sense_bias_nets": sense_bias_nets,
        },
        "parity": {
            "in_sync": not (only_sch or only_pcb or val_diff or fp_diff),
            "only_in_sch": only_sch,
            "only_in_pcb": only_pcb,
            "value_mismatches": val_diff,
            "footprint_mismatches": fp_diff,
        },
    }
