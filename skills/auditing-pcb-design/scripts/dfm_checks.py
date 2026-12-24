"""Modular JLCPCB 4-layer DFM, DFA (tombstoning, ESD order, test points) checks."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from pathlib import Path

from kicad_parse import parse_pcb_footprints
from layout_checks import _pad_abs_xy, extract_sexpr_blocks, parse_pcb_geometry

# JLCPCB 4-layer manufacturing thresholds (mm)
JLCPCB_HARD_MIN_TRACE_MM = 0.10
JLCPCB_SAFE_MIN_TRACE_MM = 0.127
JLCPCB_HARD_MIN_DRILL_MM = 0.20
JLCPCB_MIN_ANNULAR_MM = 0.15
JLCPCB_MIN_SILK_H_MM = 0.80
JLCPCB_MIN_SILK_T_MM = 0.10
# NASA High-Speed PCB Design Guide Checklist 8.1 #6: 25/4 mil min (30/6 mil nom)
NASA_MIN_SILK_H_MM = 0.635
NASA_MIN_SILK_T_MM = 0.10


def check_jlcpcb_dfm(segments: list[dict], vias: list[dict], pcb_text: str) -> dict:
    """Check trace widths, via drills/annular rings, and silkscreen text sizes against JLCPCB 4L limits."""
    thin_hard = [s for s in segments if s["width"] < JLCPCB_HARD_MIN_TRACE_MM]
    thin_warn = [s for s in segments if JLCPCB_HARD_MIN_TRACE_MM <= s["width"] < JLCPCB_SAFE_MIN_TRACE_MM]
    bad_drill = [v for v in vias if 0 < v["drill"] < JLCPCB_HARD_MIN_DRILL_MM]
    bad_annular = [v for v in vias if v["size"] > 0 and v["drill"] > 0 and (v["size"] - v["drill"]) / 2.0 < JLCPCB_MIN_ANNULAR_MM - 1e-6]

    small_silk = 0
    for tag in ("gr_text", "fp_text"):
        for blk in extract_sexpr_blocks(pcb_text, tag):
            if '"F.SilkS"' not in blk and '"B.SilkS"' not in blk:
                continue
            if "(hide yes)" in blk:
                continue
            sz = re.search(r"\(size\s+([-\d.]+)\s+([-\d.]+)\)", blk)
            th = re.search(r"\(thickness\s+([-\d.]+)\)", blk)
            h = float(sz.group(2)) if sz else 1.0
            t = float(th.group(1)) if th else 0.15
            if h < JLCPCB_MIN_SILK_H_MM or t < JLCPCB_MIN_SILK_T_MM:
                small_silk += 1

    return {
        "traces_below_0_10mm": len(thin_hard),
        "traces_below_0_127mm": len(thin_warn),
        "vias_drill_below_0_20mm": len(bad_drill),
        "vias_annular_below_0_15mm": len(bad_annular),
        "silk_below_jlcpcb_floor": small_silk,
    }


def check_tombstoning_risk(pcb_path: Path, segments: list[dict] | None = None) -> list[dict]:
    """Flag 0402/0603 2-pin passives with large trace-width asymmetry (>= 3x) across Pad 1 vs Pad 2."""
    text = pcb_path.read_text(encoding="utf-8", errors="ignore")
    if segments is None:
        segments = parse_pcb_geometry(pcb_path)["segments"]

    # Map endpoint (rounded mm) -> max segment width
    ep_max_w: dict[tuple[int, int], float] = defaultdict(float)
    for s in segments:
        for x, y in ((s["x1"], s["y1"]), (s["x2"], s["y2"])):
            k = (round(x * 10), round(y * 10))
            ep_max_w[k] = max(ep_max_w[k], s["width"])

    # Detect nets with solid-connect copper zones (no thermal relief) on F.Cu/B.Cu
    solid_zone_nets: set[str] = set()
    for zblk in extract_sexpr_blocks(text, "zone"):
        if re.search(r"\(connect_pads\s+yes\b", zblk):
            nm = re.search(r'\(net_name\s+"([^"]+)"\)', zblk)
            if nm:
                solid_zone_nets.add(nm.group(1))

    risks: list[dict] = []
    for fp_blk in extract_sexpr_blocks(text, "footprint"):
        ref_m = re.search(r'\(property\s+"Reference"\s+"([^"]*)"', fp_blk)
        fp_m = re.match(r'\(footprint\s+"([^"]*)"', fp_blk)
        at_m = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)", fp_blk)
        if not (ref_m and fp_m and at_m):
            continue
        ref, fpid = ref_m.group(1), fp_m.group(1)
        if not (ref.startswith(("R", "C")) and any(sz in fpid for sz in ("0402", "0603"))):
            continue
        fx, fy, frot = float(at_m.group(1)), float(at_m.group(2)), float(at_m.group(3) or 0.0)
        rad = math.radians(-frot)
        pad_ws: list[float] = []
        pad_solid: list[bool] = []
        for pad_blk in extract_sexpr_blocks(fp_blk, "pad"):
            p_at = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)", pad_blk)
            if not p_at:
                continue
            px, py = float(p_at.group(1)), float(p_at.group(2))
            ax = fx + px * math.cos(rad) - py * math.sin(rad)
            ay = fy + px * math.sin(rad) + py * math.cos(rad)
            w = max(
                (ep_max_w.get((round(ax * 10) + dx, round(ay * 10) + dy), 0.0) for dx in (-1, 0, 1) for dy in (-1, 0, 1)),
                default=0.0,
            )
            pad_ws.append(w)
            pnet_m = re.search(r'\(net\s+(?:\d+\s+)?"([^"]*)"\)', pad_blk)
            pad_solid.append(bool(pnet_m and pnet_m.group(1) in solid_zone_nets))
        if len(pad_ws) == 2:
            if min(pad_ws) > 0 and max(pad_ws) >= 0.6 and max(pad_ws) / min(pad_ws) >= 3.0:
                risks.append({"ref": ref, "pad_widths_mm": [round(w, 2) for w in pad_ws]})
            elif min(pad_ws) == 0.0 and 0.0 < max(pad_ws) <= 0.25 and any(pad_solid) and not all(pad_solid):
                risks.append({"ref": ref, "pad_widths_mm": [round(w, 2) for w in pad_ws], "solid_pour_asymmetry": True})
    return risks


def check_esd_placement(footprints: list[dict]) -> dict:
    """Verify USB ESD protection IC sits closer to USB connector than the MCU."""
    usb_tokens = ("DP", "DN", "D+", "D-", "CC1", "CC2")
    usb_conn = next(
        (f for f in footprints if f["ref"].startswith("J") and any(any(t in n.upper() for t in usb_tokens) for n in f.get("nets", {}).values())),
        None,
    )
    if not usb_conn:
        return {"checked": False, "ok": True}
    usb_sig_nets = {n for n in usb_conn.get("nets", {}).values() if any(t in n.upper() for t in usb_tokens)}
    esd_all = [
        f for f in footprints
        if any(k in f.get("value", "").upper() or k in f.get("fpid", "").upper() for k in ("ESD122", "USBLC6", "TPD1E", "PESD", "PRTR"))
    ]
    esd_cands = [f for f in esd_all if set(f.get("nets", {}).values()) & usb_sig_nets]
    if not esd_cands:
        esd_cands = [f for f in esd_all if not f.get("nets")]
    esd = min(esd_cands, key=lambda f: math.hypot(usb_conn["x"] - f["x"], usb_conn["y"] - f["y"]), default=None)
    mcu = next((f for f in footprints if "STM32" in f.get("value", "").upper() or "LQFP" in f.get("fpid", "").upper()), None)
    if not (esd and mcu):
        return {"checked": False, "ok": True}
    d_esd = math.hypot(usb_conn["x"] - esd["x"], usb_conn["y"] - esd["y"])
    d_mcu = math.hypot(usb_conn["x"] - mcu["x"], usb_conn["y"] - mcu["y"])
    return {
        "checked": True,
        "ok": d_esd < d_mcu,
        "usb_ref": usb_conn["ref"],
        "esd_ref": esd["ref"],
        "mcu_ref": mcu["ref"],
        "dist_esd_mm": round(d_esd, 1),
        "dist_mcu_mm": round(d_mcu, 1),
    }


def check_esd_vias(all_pads: list[dict], footprints: list[dict], vias: list[dict], corridor_mm: float = 1.5) -> list[dict]:
    """Flag vias placed in the direct clamp path between an external connector (J*) and its ESD/TVS device."""
    esd_tokens = ("ESD122", "USBLC6", "TPD1E", "SMAJ", "PESD", "PRTR", "TVS")
    ignore_nets = {"", "GND", "AGND", "DGND"}
    esd_refs = {
        f["ref"] for f in footprints
        if any(k in f.get("value", "").upper() or k in f.get("fpid", "").upper() for k in esd_tokens)
    }
    if not esd_refs:
        return []
    pads_by_ref: dict[str, list[dict]] = {}
    for p in all_pads:
        pads_by_ref.setdefault(p["ref"], []).append(p)

    vias_by_net: dict[str, list[dict]] = {}
    for v in vias:
        if v.get("net"):
            vias_by_net.setdefault(v["net"], []).append(v)

    findings: list[dict] = []
    seen: set[tuple[str, str, str, float, float]] = set()
    for er in sorted(esd_refs):
        epads = [p for p in pads_by_ref.get(er, []) if p.get("net") not in ignore_nets]
        for ep in epads:
            net = ep["net"]
            nvias = vias_by_net.get(net, [])
            if not nvias:
                continue
            for jr, jpads in sorted(pads_by_ref.items()):
                if not jr.startswith("J"):
                    continue
                matching = [p for p in jpads if p.get("net") == net]
                if not matching:
                    continue
                jp = min(matching, key=lambda p: math.hypot(p["x"] - ep["x"], p["y"] - ep["y"]))
                dx, dy = ep["x"] - jp["x"], ep["y"] - jp["y"]
                seg_len = math.hypot(dx, dy)
                if seg_len < 0.2:
                    continue
                ux, uy = dx / seg_len, dy / seg_len
                for v in nvias:
                    proj = (v["x"] - jp["x"]) * ux + (v["y"] - jp["y"]) * uy
                    perp = abs((v["x"] - jp["x"]) * (-uy) + (v["y"] - jp["y"]) * ux)
                    if 0.0 < proj < seg_len and perp <= corridor_mm:
                        key = (jr, er, net, round(v["x"], 2), round(v["y"], 2))
                        if key in seen:
                            continue
                        seen.add(key)
                        findings.append({
                            "conn": jr,
                            "esd": er,
                            "net": net,
                            "x": round(v["x"], 2),
                            "y": round(v["y"], 2),
                            "perp_mm": round(perp, 2),
                        })
    return findings


def check_test_points(footprints: list[dict]) -> dict:
    """Count dedicated test points (TP*) on the board."""
    tps = sorted(f["ref"] for f in footprints if re.match(r"^TP\d+$", f["ref"]))
    return {"count": len(tps), "refs": tps}


def check_mounting_hole_keepout(
    text: str,
    segments: list[dict],
    vias: list[dict],
    smd_pads: list[dict],
    keepout_r_mm: float = 3.2,
) -> list[dict]:
    """Flag non-GND copper tracks, vias, or pads within M3 standoff/head keepout radius."""
    holes: list[tuple[float, float]] = []
    for blk in extract_sexpr_blocks(text, "gr_circle"):
        if '"Edge.Cuts"' not in blk:
            continue
        cm = re.search(r"\(center\s+([-\d.]+)\s+([-\d.]+)\)", blk)
        em = re.search(r"\(end\s+([-\d.]+)\s+([-\d.]+)\)", blk)
        if cm and em:
            cx, cy = float(cm.group(1)), float(cm.group(2))
            if 2.0 * math.hypot(float(em.group(1)) - cx, float(em.group(2)) - cy) >= 2.5:
                holes.append((cx, cy))
    for blk in extract_sexpr_blocks(text, "footprint"):
        head = blk[:400].lower()
        ref_m = re.search(r'\(property\s+"Reference"\s+"([^"]*)"', blk[:800])
        is_mh = "mountinghole" in head or (ref_m is not None and ref_m.group(1).upper().startswith("H"))
        if not is_mh:
            continue
        am = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)", blk)
        if not am:
            continue
        fx, fy = float(am.group(1)), float(am.group(2))
        rot = math.radians(float(am.group(3) or 0.0))
        cr, sr = math.cos(rot), math.sin(rot)
        for pblk in extract_sexpr_blocks(blk, "pad"):
            if "np_thru_hole" not in pblk:
                continue
            dm = re.search(r"\(drill\s+([-\d.]+)", pblk)
            pam = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)", pblk)
            if dm and float(dm.group(1)) >= 2.5 and pam:
                px, py = float(pam.group(1)), float(pam.group(2))
                holes.append((round(fx + px * cr + py * sr, 3), round(fy - px * sr + py * cr, 3)))

    if not holes:
        return []
    hits: list[dict] = []
    for hx, hy in holes:
        for v in vias:
            if v.get("net") == "GND":
                continue
            d = math.hypot(v["x"] - hx, v["y"] - hy)
            if d < keepout_r_mm:
                hits.append({"kind": "via", "net": v.get("net", ""), "x": round(v["x"], 2), "y": round(v["y"], 2), "dist_mm": round(d, 2)})
        for p in smd_pads:
            if p.get("net") == "GND":
                continue
            d = math.hypot(p["x"] - hx, p["y"] - hy)
            if d < keepout_r_mm:
                hits.append({"kind": f"pad:{p['ref']}.{p['pad']}", "net": p.get("net", ""), "x": round(p["x"], 2), "y": round(p["y"], 2), "dist_mm": round(d, 2)})
        for s in segments:
            if s.get("net") == "GND":
                continue
            dx, dy = s["x2"] - s["x1"], s["y2"] - s["y1"]
            l2 = dx * dx + dy * dy
            t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((hx - s["x1"]) * dx + (hy - s["y1"]) * dy) / l2))
            d = math.hypot(hx - (s["x1"] + t * dx), hy - (s["y1"] + t * dy))
            if d < keepout_r_mm:
                hits.append({"kind": "trace", "net": s.get("net", ""), "x": round(s["x1"] + t * dx, 2), "y": round(s["y1"] + t * dy, 2), "dist_mm": round(d, 2)})
    return hits


def check_decoupling_proximity(footprints: list[dict], max_dist_mm: float = 6.5) -> list[dict]:
    """Flag ICs (U*) whose nearest decoupling cap (C*) on a shared logic power rail exceeds max_dist_mm."""
    rails = ("3.3 V", "+3.3V", "5 V", "+5V", "VDD", "VCC")
    caps = [f for f in footprints if re.match(r"^C\d+$", f["ref"])]
    far: list[dict] = []
    for ic in footprints:
        if not re.match(r"^U\d+$", ic["ref"]):
            continue
        ic_rails = sorted({n for n in ic["nets"].values() if n in rails})
        for rail in ic_rails:
            matching_caps = [c for c in caps if rail in c["nets"].values()]
            if not matching_caps:
                continue
            nearest = min(matching_caps, key=lambda c: math.hypot(c["x"] - ic["x"], ic["y"] - c["y"]) if None not in (c["x"], c["y"], ic["x"], ic["y"]) else float("inf"))
            if None in (nearest["x"], nearest["y"], ic["x"], ic["y"]):
                raise ValueError(f"Missing footprint coordinates for {ic['ref']} or {nearest['ref']}")
            dist = math.hypot(nearest["x"] - ic["x"], nearest["y"] - ic["y"])
            if dist > max_dist_mm:
                far.append({"ic": ic["ref"], "rail": rail, "nearest_cap": nearest["ref"], "dist_mm": round(dist, 2)})
    return far


def check_decoupling_loops(
    all_pads: list[dict],
    footprints: list[dict],
    vias: list[dict],
    max_pin_to_cap_mm: float = 5.0,
    max_cap_to_gnd_via_mm: float = 3.5,
) -> list[dict]:
    """Measure actual pad-to-pad IC power-pin -> cap distance and cap GND pad -> GND via distance."""
    pwr_rails = {"3.3 V", "+3.3V", "3V3", "5 V", "+5V", "12 V", "+12V", "VDD", "VCC", "VBAT", "SYS_LOAD", "PMID", "REGN"}
    gnd_nets = {"GND", "AGND", "DGND", "GNDA"}
    gnd_vias = [v for v in vias if (v.get("net") or "").upper() in gnd_nets]

    pads_by_ref: dict[str, list[dict]] = defaultdict(list)
    for p in all_pads:
        pads_by_ref[p["ref"]].append(p)

    cap_refs = {f["ref"] for f in footprints if re.match(r"^C\d+$", f["ref"])}
    ic_refs = sorted(
        f["ref"]
        for f in footprints
        if re.match(r"^(?:U|LDO)\d+$", f["ref"]) or f["ref"].lower().startswith("microcontroller")
    )

    # Pre-index capacitor pads by power net and GND net
    caps_by_rail: dict[str, list[dict]] = defaultdict(list)
    cap_gnd_pad: dict[str, list[dict]] = defaultdict(list)
    for cref in cap_refs:
        for p in pads_by_ref.get(cref, []):
            net = p.get("net", "")
            if net.upper() in gnd_nets:
                cap_gnd_pad[cref].append(p)
            elif net in pwr_rails:
                caps_by_rail[net].append(p)

    findings: list[dict] = []
    for iref in ic_refs:
        for ip in pads_by_ref.get(iref, []):
            net = ip.get("net", "")
            if net not in pwr_rails:
                continue
            cand_caps = caps_by_rail.get(net, [])
            if not cand_caps:
                continue
            best_cp = min(cand_caps, key=lambda c: math.hypot(c["x"] - ip["x"], c["y"] - ip["y"]))
            pin_dist = math.hypot(best_cp["x"] - ip["x"], best_cp["y"] - ip["y"])
            via_dist: float | None = None
            g_pads = cap_gnd_pad.get(best_cp["ref"], [])
            if g_pads and gnd_vias:
                via_dist = min(
                    math.hypot(v["x"] - gp["x"], v["y"] - gp["y"])
                    for gp in g_pads
                    for v in gnd_vias
                )
            if pin_dist > max_pin_to_cap_mm or (via_dist is not None and via_dist > max_cap_to_gnd_via_mm):
                findings.append(
                    {
                        "ic": iref,
                        "pin": ip.get("pad", ""),
                        "rail": net,
                        "cap": best_cp["ref"],
                        "pin_to_cap_mm": round(pin_dist, 2),
                        "cap_to_gnd_via_mm": round(via_dist, 2) if via_dist is not None else None,
                    }
                )
    return findings


def check_land_pattern_specs(
    pcb_text: str,
    digikey_rows: list[dict] | None,
    specs: dict | None = None,
) -> list[dict]:
    """Cross-check matched DigiKey BOM MPNs against datasheet_specs.json land patterns."""
    if not digikey_rows or not specs:
        return []
    parts = specs.get("parts", {})
    lp_specs = {name: s for name, s in parts.items() if s.get("land_pattern")}
    if not lp_specs:
        return []

    # Build ref -> MPN from DigiKey rows (strictly matching explicit ref tokens)
    ref_to_mpn: dict[str, str] = {}
    for row in digikey_rows:
        mpn = (row.get("Manufacturer Part Number") or "").strip()
        if not mpn:
            continue
        raw_refs = " ".join(
            (row.get(k) or "") for k in ("Customer Reference", "Reference Designator", "Original Part numbers")
        )
        for tok in re.split(r"[,;\s]+", raw_refs.upper()):
            if re.match(r"^[A-Z]+\d+$", tok):
                ref_to_mpn[tok] = mpn

    findings: list[dict] = []
    for blk in extract_sexpr_blocks(pcb_text, "footprint"):
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        fm = re.match(r'\(footprint\s+"([^"]+)"', blk)
        if not rm:
            continue
        ref = rm.group(1)
        fpid = fm.group(1) if fm else ""
        mpn = ref_to_mpn.get(ref.upper(), "")
        if not mpn:
            continue
        mpn_up = mpn.upper()
        matched_spec = next(
            (
                (name, s)
                for name, s in lp_specs.items()
                if any(tok.upper() in mpn_up for tok in s.get("match_mpn_tokens", [name]))
            ),
            None,
        )
        if not matched_spec:
            continue
        spec_name, s = matched_spec
        lp = s["land_pattern"]
        tol = float(lp.get("tol_mm", 0.25))
        pads = []
        for p in extract_sexpr_blocks(blk, "pad"):
            at = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)", p)
            sz = re.search(r"\(size\s+([-\d.]+)\s+([-\d.]+)", p)
            if at and sz:
                pads.append((float(at.group(1)), float(at.group(2)), float(sz.group(1)), float(sz.group(2))))
        if len(pads) != 2:
            continue
        (x1, y1, w1, h1), (x2, y2, w2, h2) = pads
        # Normalize along pad-separation axis
        if abs(x2 - x1) >= abs(y2 - y1):
            pw, ph = (w1 + w2) * 0.5, (h1 + h2) * 0.5
            cc = abs(x2 - x1)
        else:
            pw, ph = (h1 + h2) * 0.5, (w1 + w2) * 0.5
            cc = abs(y2 - y1)
        gap = cc - pw
        span = cc + pw
        diffs = []
        for key, actual, exp in (
            ("pad_w_mm", pw, float(lp["pad_w_mm"])),
            ("pad_h_mm", ph, float(lp["pad_h_mm"])),
            ("gap_mm", gap, float(lp["gap_mm"])),
            ("span_mm", span, float(lp["span_mm"])),
        ):
            if abs(actual - exp) > tol:
                diffs.append(f"{key}: fp={actual:.2f} vs ds={exp:.2f}")
        if diffs:
            findings.append(
                {
                    "ref": ref,
                    "mpn": mpn,
                    "spec": spec_name,
                    "footprint": fpid,
                    "diffs": diffs,
                    "source": lp.get("spec_source", s.get("source", "")),
                }
            )
    return findings


def check_mlcc_edge_clearance(text: str, footprints: list[dict], min_edge_mm: float = 1.2) -> list[dict]:
    """Flag capacitors (C*) placed closer than min_edge_mm (50 mil) to the Edge.Cuts board outline."""
    xs: list[float] = []
    ys: list[float] = []
    for tag in ("gr_rect", "gr_line"):
        for m in re.finditer(rf'\({tag}\b((?:(?!\({tag}\b).)*?)\(layer\s+"Edge\.Cuts"\)', text, re.S):
            body = m.group(1)
            s = re.search(r'\(start\s+([-\d.]+)\s+([-\d.]+)\)', body)
            e = re.search(r'\(end\s+([-\d.]+)\s+([-\d.]+)\)', body)
            if s and e:
                xs.extend((float(s.group(1)), float(e.group(1))))
                ys.extend((float(s.group(2)), float(e.group(2))))
    if not xs or not ys:
        return []
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    findings: list[dict] = []
    for fp in footprints:
        if not re.match(r"^C\d+$", fp["ref"]):
            continue
        x, y = fp["x"], fp["y"]
        if x is None or y is None:
            raise ValueError(f"Missing footprint coordinates for {fp['ref']}")
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            continue
        edge_dist = min(x - x0, x1 - x, y - y0, y1 - y)
        if edge_dist < min_edge_mm:
            findings.append({"ref": fp["ref"], "edge_dist_mm": round(edge_dist, 2), "min_mm": min_edge_mm})
    return findings


def check_crystal_proximity(footprints: list[dict], max_dist_mm: float = 10.0) -> list[dict]:
    """Flag crystals/oscillators (Y*) farther than max_dist_mm from their target IC (U*)."""
    ignore_nets = {"", "GND", "AGND", "DGND", "3.3 V", "+3.3V", "5 V", "+5V", "VDD", "VCC", "VBUS", "VBAT"}
    ics = [f for f in footprints if re.match(r"^U\d+$", f["ref"])]
    far: list[dict] = []
    for xtal in footprints:
        if not re.match(r"^Y\d+$", xtal["ref"]):
            continue
        x_nets = {n for n in xtal["nets"].values() if n not in ignore_nets}
        if not x_nets:
            continue
        targets = [ic for ic in ics if x_nets & set(ic["nets"].values())]
        if not targets:
            continue
        nearest = min(targets, key=lambda ic: math.hypot(ic["x"] - xtal["x"], ic["y"] - xtal["y"]) if None not in (ic["x"], ic["y"], xtal["x"], xtal["y"]) else float("inf"))
        if None in (nearest["x"], nearest["y"], xtal["x"], xtal["y"]):
            raise ValueError(f"Missing footprint coordinates for {xtal['ref']} or {nearest['ref']}")
        dist = math.hypot(nearest["x"] - xtal["x"], nearest["y"] - xtal["y"])
        if dist > max_dist_mm:
            far.append({"crystal": xtal["ref"], "ic": nearest["ref"], "dist_mm": round(dist, 2)})
    return far


def check_exposed_pad_paste(text: str) -> list[dict]:
    """Flag U* ICs with large SMD exposed thermal pads (>=2x2mm) that lack segmented paste apertures."""
    findings: list[dict] = []
    for blk in extract_sexpr_blocks(text, "footprint"):
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        if not rm or not re.match(r"^U\d+$", rm.group(1)):
            continue
        ref = rm.group(1)
        pads = extract_sexpr_blocks(blk, "pad")
        has_paste_only_segments = any(
            re.search(r'\(pad\s+""\s+smd', p) and ("F.Paste" in p or "B.Paste" in p) and "F.Cu" not in p and "B.Cu" not in p
            for p in pads
        )
        if has_paste_only_segments:
            continue
        for p in pads:
            if " smd " not in p or ("F.Paste" not in p and "B.Paste" not in p):
                continue
            sm = re.search(r"\(size\s+([-\d.]+)\s+([-\d.]+)\)", p)
            if sm and float(sm.group(1)) >= 2.0 and float(sm.group(2)) >= 2.0:
                findings.append({"ref": ref, "size_mm": [float(sm.group(1)), float(sm.group(2))]})
                break
    return findings


def check_ep_thermal_vias(text: str, vias: list[dict], min_vias: int = 2) -> list[dict]:
    """Flag U* ICs with large GND exposed thermal pads (>=2x2mm) that lack thermal vias inside the pad."""
    gnd_vias = [v for v in vias if v.get("net") == "GND"]
    findings: list[dict] = []
    for blk in extract_sexpr_blocks(text, "footprint"):
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        am = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)", blk)
        if not (rm and am) or not re.match(r"^U\d+$", rm.group(1)):
            continue
        ref = rm.group(1)
        fx, fy, frot = float(am.group(1)), float(am.group(2)), float(am.group(3) or 0.0)
        pads = extract_sexpr_blocks(blk, "pad")
        pth_gnd_count = sum(
            1
            for p in pads
            if "thru_hole" in p
            and (m := re.search(r'\(net\s+(?:\d+\s+)?"([^"]*)"\)', p)) is not None
            and m.group(1) == "GND"
        )
        for p in pads:
            if " smd " not in p or '(net ' not in p:
                continue
            nm = re.search(r'\(net\s+(?:\d+\s+)?"([^"]*)"\)', p)
            if not nm or nm.group(1) != "GND":
                continue
            sm = re.search(r"\(size\s+([-\d.]+)\s+([-\d.]+)\)", p)
            pam = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)", p)
            if not (sm and pam):
                continue
            sx, sy = float(sm.group(1)), float(sm.group(2))
            if sx < 2.0 or sy < 2.0:
                continue
            px, py = float(pam.group(1)), float(pam.group(2))
            prot = float(pam.group(3) or frot)
            cx, cy = _pad_abs_xy(fx, fy, frot, px, py)
            rad = math.radians(prot)
            w_eff = abs(sx * math.cos(rad)) + abs(sy * math.sin(rad))
            h_eff = abs(sx * math.sin(rad)) + abs(sy * math.cos(rad))
            cnt = pth_gnd_count + sum(1 for v in gnd_vias if abs(v["x"] - cx) <= w_eff / 2.0 and abs(v["y"] - cy) <= h_eff / 2.0)
            if cnt < min_vias:
                findings.append({"ref": ref, "size_mm": [sx, sy], "via_count": cnt})
                break
    return findings


def find_kicad_3dmodel_dirs() -> dict[str, Path]:
    """Resolve KiCad 3D model root directories from env vars and standard Windows/Linux/macOS paths."""
    import os

    dirs: dict[str, Path] = {}
    local_app = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else None
    generic_fallbacks = [
        Path("/usr/share/kicad/3dmodels"),
        Path("/usr/local/share/kicad/3dmodels"),
        Path("/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels"),
    ]
    for ver in (10, 9, 8, 7, 6):
        var = f"KICAD{ver}_3DMODEL_DIR"
        candidates: list[Path] = []
        if os.environ.get(var):
            candidates.append(Path(os.environ[var]))
        if os.environ.get("KICAD_3DMODEL_DIR"):
            candidates.append(Path(os.environ["KICAD_3DMODEL_DIR"]))
        candidates.append(Path(rf"C:\Program Files\KiCad\{ver}.0\share\kicad\3dmodels"))
        if local_app is not None:
            candidates.append(local_app / "Programs" / "KiCad" / f"{ver}.0" / "share" / "kicad" / "3dmodels")
        candidates.extend(generic_fallbacks)
        for cand in candidates:
            if cand.is_dir():
                dirs[var] = cand
                break
    return dirs


def _parse_model_scale(model_blk: str) -> list[float] | None:
    sm = re.search(r'\(scale\s+\(xyz\s+([-\d.E+]+)\s+([-\d.E+]+)\s+([-\d.E+]+)\s*\)\s*\)', model_blk)
    if not sm:
        return None
    return [float(sm.group(1)), float(sm.group(2)), float(sm.group(3))]


def check_3d_models(pcb_path: Path, text: str) -> dict:
    """Verify every footprint has a 3D model, paths resolve on disk, and scales are unity (1,1,1)."""
    model_dirs = find_kicad_3dmodel_dirs()
    fallback_dir = next(iter(model_dirs.values()), None)
    proj_dir = pcb_path.parent.resolve()
    ok = 0
    unverified = 0
    missing: list[str] = []
    broken: list[dict] = []
    scaled: list[dict] = []
    for blk in extract_sexpr_blocks(text, "footprint"):
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        ref = rm.group(1) if rm else "?"
        if ref.startswith(("FID", "TP")):
            continue
        model_blocks = extract_sexpr_blocks(blk, "model")
        if not model_blocks:
            missing.append(ref)
            continue
        for mblk in model_blocks:
            mm = re.match(r'\(model\s+"([^"]+)"', mblk)
            if not mm:
                continue
            m = mm.group(1)
            sc = _parse_model_scale(mblk)
            if sc is not None and any(abs(v - 1.0) > 1e-4 for v in sc):
                scaled.append({"ref": ref, "model": m, "scale": sc})
            var_m = re.search(r"\$\{(KICAD\d+_3DMODEL_DIR|KICAD_3DMODEL_DIR)\}", m)
            if var_m:
                target_dir = model_dirs.get(var_m.group(1)) or fallback_dir
                if target_dir is None:
                    unverified += 1
                    continue
                resolved = m.replace(f"${{{var_m.group(1)}}}", str(target_dir))
            else:
                resolved = m
            resolved = resolved.replace("${KIPRJMOD}", str(proj_dir))
            if Path(resolved).exists():
                ok += 1
            else:
                broken.append({"ref": ref, "model": m})
    return {"ok": ok, "missing": sorted(missing), "broken": broken, "unverified": unverified, "scaled": scaled}


def check_refdes_and_silk_hygiene(text: str) -> list[dict]:
    """Flag connector refdes prefix mismatches, hidden/body-occluded refdes, and crowded refdes."""
    conn_tokens = ("Connector_", "JST_", "Molex_", "PinHeader_", "PinSocket_", "USB_", "BarrelJack")
    mech_prefixes = ("FID", "TP", "H", "MH")
    findings: list[dict] = []
    ref_boxes: list[tuple[str, str, float, float, float, float]] = []

    for blk in extract_sexpr_blocks(text, "footprint"):
        fm = re.match(r'\(footprint\s+"([^"]+)"', blk)
        fp_name = fm.group(1) if fm else ""
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        ref = rm.group(1) if rm else ""
        if not ref:
            continue

        at_fp = re.search(r'\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)', blk)
        fx = float(at_fp.group(1)) if at_fp else 0.0
        fy = float(at_fp.group(2)) if at_fp else 0.0
        frot = float(at_fp.group(3) or 0.0) if at_fp else 0.0

        # 1. Connector footprint with non-connector refdes prefix
        if any(tok in fp_name for tok in conn_tokens) and not ref.upper().startswith(("J", "P", "X", "CON")):
            findings.append({"kind": "connector_refdes_mismatch", "ref": ref, "fp": fp_name, "message": f"{ref} uses connector footprint {fp_name}"})

        # Extract Reference property block
        ref_idx = blk.find('(property "Reference"')
        ref_blk = ""
        if ref_idx != -1:
            ref_blks = extract_sexpr_blocks(blk[ref_idx:], "property")
            ref_blk = ref_blks[0] if ref_blks else ""
        is_hidden = "(hide yes)" in ref_blk
        is_mech = any(ref.upper().startswith(p) for p in mech_prefixes)

        # Pad span to detect large-body parts (e.g. inductors, connectors, ICs)
        pad_pts: list[tuple[float, float]] = []
        for pb in extract_sexpr_blocks(blk, "pad"):
            pm = re.search(r'\(at\s+([-\d.]+)\s+([-\d.]+)', pb)
            if pm:
                pad_pts.append((float(pm.group(1)), float(pm.group(2))))
        span = max((math.hypot(a[0] - b[0], a[1] - b[1]) for a in pad_pts for b in pad_pts), default=0.0)

        if ref_blk:
            am = re.search(r'\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)', ref_blk)
            rx_rel = float(am.group(1)) if am else 0.0
            ry_rel = float(am.group(2)) if am else 0.0
            rrot = float(am.group(3) or 0.0) if am else 0.0
            rad = math.radians(-frot)
            rx = fx + rx_rel * math.cos(rad) - ry_rel * math.sin(rad)
            ry = fy + rx_rel * math.sin(rad) + ry_rel * math.cos(rad)

            if not is_mech and (is_hidden or (span >= 4.0 and math.hypot(rx - fx, ry - fy) <= 0.8)):
                findings.append({"kind": "hidden_or_occluded_refdes", "ref": ref, "fp": fp_name, "message": f"{ref} refdes is hidden or occluded inside body ({round(rx, 2)}, {round(ry, 2)})"})
            elif ref.upper().startswith("TP") and is_hidden:
                findings.append({"kind": "hidden_tp_refdes", "ref": ref, "fp": fp_name, "message": f"Test point {ref} refdes is hidden at ({round(rx, 2)}, {round(ry, 2)})"})

            if not is_hidden:
                lm = re.search(r'\(layer\s+"([^"]+)"\)', ref_blk)
                layer = lm.group(1) if lm else "F.SilkS"
                sz = re.search(r'\(size\s+([-\d.]+)\s+([-\d.]+)\)', ref_blk)
                cw = float(sz.group(1)) if sz else 1.0
                ch = float(sz.group(2)) if sz else 1.0
                tw = max(0.8, len(ref) * cw * 0.72)
                th = max(0.8, ch * 1.05)
                if int(round(abs(rrot))) % 180 == 90:
                    tw, th = th, tw
                ref_boxes.append((ref, layer, rx - tw * 0.5, ry - th * 0.5, rx + tw * 0.5, ry + th * 0.5))

    for i in range(len(ref_boxes)):
        r1, l1, x0, y0, x1, y1 = ref_boxes[i]
        for j in range(i + 1, len(ref_boxes)):
            r2, l2, a0, b0, a1, b1 = ref_boxes[j]
            if l1 != l2:
                continue
            gap_x = max(a0 - x1, x0 - a1, 0.0)
            gap_y = max(b0 - y1, y0 - b1, 0.0)
            if math.hypot(gap_x, gap_y) < 0.20:
                findings.append({"kind": "crowded_refdes", "ref": f"{r1}/{r2}", "fp": l1, "message": f"Refdes {r1} and {r2} on {l1} are crowded (<0.20mm gap)"})

    return findings


def check_silk_orientations(text: str) -> dict:
    """Check visible silkscreen legend text uses at most 2 orthogonal orientations (Checklist 8.1 #6)."""
    from collections import Counter

    counts: Counter[int] = Counter()
    for blk in extract_sexpr_blocks(text, "gr_text"):
        if "(hide yes)" in blk:
            continue
        lm = re.search(r'\(layer\s+"([^"]+)"\)', blk)
        if not lm or lm.group(1) not in ("F.SilkS", "B.SilkS"):
            continue
        am = re.search(r"\(at\s+[-\d.]+\s+[-\d.]+(?:\s+([-\d.]+))?\)", blk)
        rot = int(round(float(am.group(1) or 0.0))) % 180 if am else 0
        counts[rot] += 1

    for blk in extract_sexpr_blocks(text, "footprint"):
        ref_idx = blk.find('(property "Reference"')
        if ref_idx == -1:
            continue
        ref_blks = extract_sexpr_blocks(blk[ref_idx:], "property")
        if not ref_blks or "(hide yes)" in ref_blks[0]:
            continue
        ref_blk = ref_blks[0]
        lm = re.search(r'\(layer\s+"([^"]+)"\)', ref_blk)
        if not lm or lm.group(1) not in ("F.SilkS", "B.SilkS"):
            continue
        am = re.search(r"\(at\s+[-\d.]+\s+[-\d.]+(?:\s+([-\d.]+))?\)", ref_blk)
        rot = int(round(float(am.group(1) or 0.0))) % 180 if am else 0
        counts[rot] += 1

    dirs = sorted(counts)
    return {
        "directions_mod180": dirs,
        "counts": {str(k): counts[k] for k in dirs},
        "ok": len(dirs) <= 2,
    }


def check_silk_legend_sizes(
    text: str,
    min_h_mm: float = NASA_MIN_SILK_H_MM,
    min_t_mm: float = NASA_MIN_SILK_T_MM,
) -> list[dict]:
    """Flag visible F.SilkS/B.SilkS text smaller than Checklist 8.1 #6 min (25/4 mil = 0.635/0.10 mm)."""
    findings: list[dict] = []

    def inspect_block(blk: str, label: str, kind: str) -> None:
        if "(hide yes)" in blk:
            return
        lm = re.search(r'\(layer\s+"([^"]+)"\)', blk)
        if not lm or lm.group(1) not in ("F.SilkS", "B.SilkS"):
            return
        sz = re.search(r"\(size\s+([-\d.]+)\s+([-\d.]+)\)", blk)
        th = re.search(r"\(thickness\s+([-\d.]+)\)", blk)
        h = float(sz.group(2)) if sz else 1.0
        t = float(th.group(1)) if th else 0.15
        if h < min_h_mm - 1e-6 or t < min_t_mm - 1e-6:
            findings.append({
                "kind": kind,
                "label": label,
                "layer": lm.group(1),
                "height_mm": round(h, 3),
                "thickness_mm": round(t, 3),
            })

    for tag in ("gr_text", "fp_text"):
        for blk in extract_sexpr_blocks(text, tag):
            tm = re.match(rf'\({tag}\s+(?:\S+\s+)?"([^"]*)"', blk)
            inspect_block(blk, tm.group(1) if tm else tag, tag)

    for blk in extract_sexpr_blocks(text, "footprint"):
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        ref = rm.group(1) if rm else ""
        ref_idx = blk.find('(property "Reference"')
        if ref_idx == -1:
            continue
        ref_blks = extract_sexpr_blocks(blk[ref_idx:], "property")
        if ref_blks:
            inspect_block(ref_blks[0], ref, "refdes")

    return findings


def audit_dfm_and_dfa(
    pcb_path: Path,
    geom: dict | None = None,
    text: str | None = None,
    digikey_rows: list[dict] | None = None,
    datasheet_specs: dict | None = None,
) -> dict:
    """Run all JLCPCB 4L DFM & DFA checks on a .kicad_pcb file (reusing parsed geom if provided)."""
    raw = text if text is not None else pcb_path.read_text(encoding="utf-8", errors="ignore")
    g = geom if geom is not None else parse_pcb_geometry(pcb_path)
    fps = parse_pcb_footprints(pcb_path)
    if datasheet_specs is None and digikey_rows:
        from electrical_checks import load_datasheet_specs

        datasheet_specs = load_datasheet_specs()
    return {
        "jlcpcb_dfm": check_jlcpcb_dfm(g["segments"], g["vias"], raw),
        "tombstoning_risk": check_tombstoning_risk(pcb_path, g["segments"]),
        "esd_placement": check_esd_placement(fps),
        "esd_vias": check_esd_vias(g["all_pads"], fps, g["vias"]),
        "test_points": check_test_points(fps),
        "mounting_keepout": check_mounting_hole_keepout(raw, g["segments"], g["vias"], g["smd_pads"]),
        "decoupling_proximity": check_decoupling_proximity(fps),
        "decoupling_loops": check_decoupling_loops(g["all_pads"], fps, g["vias"]),
        "land_pattern_mismatches": check_land_pattern_specs(raw, digikey_rows, datasheet_specs),
        "mlcc_edge_clearance": check_mlcc_edge_clearance(raw, fps),
        "crystal_proximity": check_crystal_proximity(fps),
        "exposed_pad_paste": check_exposed_pad_paste(raw),
        "ep_thermal_vias": check_ep_thermal_vias(raw, g["vias"]),
        "models_3d": check_3d_models(pcb_path, raw),
        "refdes_silk_hygiene": check_refdes_and_silk_hygiene(raw),
        "silk_orientations": check_silk_orientations(raw),
        "silk_legend_sizes": check_silk_legend_sizes(raw),
    }
