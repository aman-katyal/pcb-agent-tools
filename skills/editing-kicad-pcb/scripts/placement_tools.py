#!/usr/bin/env python3
"""Headless KiCad 10 placement, ratsnest, rotation-scoring, and ERC-diff CLI tools."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

POWER_NETS = {"GND", "3.3 V", "3V3", "5 V", "5V", "12 V", "12V", "VBAT", ""}


def find_kicad_python() -> str:
    local = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else None
    dirs = [
        Path(r"C:\Program Files\KiCad\10.0\bin"),
        *([local / "Programs" / "KiCad" / "10.0" / "bin"] if local else []),
    ]
    for d in dirs:
        py = d / "python.exe"
        if py.is_file():
            return str(py)
    cli = shutil.which("kicad-cli")
    if cli:
        py = Path(cli).resolve().parent / "python.exe"
        if py.is_file():
            return str(py)
    sys.exit("ERROR: KiCad bundled python.exe not found.")


def _run_kicad_json(script: str) -> Any:
    res = subprocess.run([find_kicad_python(), "-"], input=script, capture_output=True, text=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        sys.exit(f"ERROR: KiCad python failed (exit {res.returncode}):\n{detail}")
    raw = res.stdout.strip()
    if not raw:
        sys.exit("ERROR: KiCad python returned empty output.")
    marker = "__JSON_START__\n"
    idx = raw.rfind(marker)
    payload = raw[idx + len(marker) :] if idx >= 0 else raw
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        obj, end = json.JSONDecoder().raw_decode(payload)
        tail = payload[end:].strip()
        if tail and all(ln.startswith("swig/python detected") for ln in tail.splitlines()):
            return obj
        raise exc


def dump_board_json(pcb_path: Path) -> dict[str, Any]:
    pcb = pcb_path.resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    script = f"""
import json, pcbnew

b = pcbnew.LoadBoard({str(pcb)!r})
eb = b.GetBoardEdgesBoundingBox()
board_bbox = [
    pcbnew.ToMM(eb.GetLeft()),
    pcbnew.ToMM(eb.GetTop()),
    pcbnew.ToMM(eb.GetRight()),
    pcbnew.ToMM(eb.GetBottom()),
]

def _union(boxes):
    return [
        min(r[0] for r in boxes),
        min(r[1] for r in boxes),
        max(r[2] for r in boxes),
        max(r[3] for r in boxes),
    ]

fps = []
for fp in sorted(b.GetFootprints(), key=lambda f: f.GetReference()):
    pos = fp.GetPosition()
    px, py = pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y)
    crt_boxes = []
    for item in fp.GraphicalItems():
        if item.GetLayer() in (pcbnew.F_CrtYd, pcbnew.B_CrtYd):
            bb = item.GetBoundingBox()
            crt_boxes.append((
                pcbnew.ToMM(bb.GetX()),
                pcbnew.ToMM(bb.GetY()),
                pcbnew.ToMM(bb.GetX() + bb.GetWidth()),
                pcbnew.ToMM(bb.GetY() + bb.GetHeight()),
            ))
    pad_boxes = []
    pads = []
    for p in fp.Pads():
        bb = p.GetBoundingBox()
        pad_boxes.append((
            pcbnew.ToMM(bb.GetX()),
            pcbnew.ToMM(bb.GetY()),
            pcbnew.ToMM(bb.GetX() + bb.GetWidth()),
            pcbnew.ToMM(bb.GetY() + bb.GetHeight()),
        ))
        pp = p.GetPosition()
        ds = p.GetDrillSize()
        drill = max(pcbnew.ToMM(ds.x), pcbnew.ToMM(ds.y))
        pads.append([
            p.GetNumber(),
            round(pcbnew.ToMM(pp.x), 4),
            round(pcbnew.ToMM(pp.y), 4),
            p.GetNetname(),
            round(drill, 4),
            p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH,
        ])
    pad_bb = _union(pad_boxes) if pad_boxes else None
    crt = _union(crt_boxes) if crt_boxes else (pad_bb or [px - 0.5, py - 0.5, px + 0.5, py + 0.5])
    fbb = fp.GetBoundingBox(False, False)
    fps.append({{
        "ref": fp.GetReference(),
        "value": fp.GetValue(),
        "fpid": fp.GetFPIDAsString(),
        "layer": fp.GetLayerName(),
        "x": round(px, 4),
        "y": round(py, 4),
        "rot": round(fp.GetOrientationDegrees(), 3),
        "crt": [round(v, 4) for v in crt],
        "pad_bb": [round(v, 4) for v in pad_bb] if pad_bb else None,
        "bb": [
            round(pcbnew.ToMM(fbb.GetX()), 4),
            round(pcbnew.ToMM(fbb.GetY()), 4),
            round(pcbnew.ToMM(fbb.GetWidth()), 4),
            round(pcbnew.ToMM(fbb.GetHeight()), 4),
        ],
        "pads": pads,
    }})

tracks = list(b.GetTracks())
via_count = sum(1 for t in tracks if t.Type() == pcbnew.PCB_VIA_T)
seg_count = len(tracks) - via_count
zones = []
for z in b.Zones():
    ls = z.GetLayerSet()
    layers = [b.GetLayerName(lid) for lid in ls.Seq()]
    ol = z.Outline()
    pts = []
    if ol.OutlineCount() > 0:
        c0 = ol.COutline(0)
        pts = [(c0.CPoint(i).x / 1e6, c0.CPoint(i).y / 1e6) for i in range(c0.PointCount())]
    if pts:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        zbbox = [round(min(xs), 3), round(min(ys), 3), round(max(xs), 3), round(max(ys), 3)]
    else:
        zb = z.GetBoundingBox()
        zbbox = [round(zb.GetLeft() / 1e6, 3), round(zb.GetTop() / 1e6, 3), round(zb.GetRight() / 1e6, 3), round(zb.GetBottom() / 1e6, 3)]
    zones.append({{
        "name": z.GetZoneName(),
        "net": z.GetNetname(),
        "layers": layers,
        "priority": z.GetAssignedPriority(),
        "is_rule_area": bool(z.GetIsRuleArea()),
        "is_filled": bool(z.IsFilled()),
        "bbox": zbbox,
        "vertex_count": len(pts),
    }})
silk_texts = sum(1 for d in b.GetDrawings() if hasattr(d, "GetText") and d.GetLayer() == pcbnew.F_SilkS)

edge_holes = []
for d in b.GetDrawings():
    if d.GetLayer() == pcbnew.Edge_Cuts and d.GetShape() == pcbnew.SHAPE_T_CIRCLE:
        c = d.GetCenter()
        r = pcbnew.ToMM(d.GetRadius())
        if 0.4 <= r <= 10.0:
            edge_holes.append({{
                "x": round(pcbnew.ToMM(c.x), 4),
                "y": round(pcbnew.ToMM(c.y), 4),
                "r": round(r, 4),
            }})
edge_holes.sort(key=lambda h: (h["y"], h["x"]))

print("__JSON_START__")
print(json.dumps({{
    "board_bbox": [round(v, 4) for v in board_bbox],
    "track_count": seg_count,
    "via_count": via_count,
    "silk_text_count": silk_texts,
    "zones": zones,
    "edge_holes": edge_holes,
    "fps": fps,
    "footprints": fps,
}}))
"""
    return _run_kicad_json(script)


# --------------------------------------------------------------------------
# Pure geometry & analysis helpers
# --------------------------------------------------------------------------


def rect_gap(a: tuple[float, float, float, float] | list[float], b: tuple[float, float, float, float] | list[float]) -> float:
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    if dx == 0.0 and dy == 0.0:
        ox = min(a[2], b[2]) - max(a[0], b[0])
        oy = min(a[3], b[3]) - max(a[1], b[1])
        return -min(ox, oy)
    return math.hypot(dx, dy)


def radial_max(bbox: list[float] | tuple[float, float, float, float], cx: float, cy: float) -> float:
    return max(math.hypot(x - cx, y - cy) for x in (bbox[0], bbox[2]) for y in (bbox[1], bbox[3]))


def parse_override_bboxes(specs: list[str] | None) -> dict[str, tuple[float, float, float, float]]:
    out: dict[str, tuple[float, float, float, float]] = {}
    for spec in specs or []:
        if "=" not in spec:
            sys.exit(f"ERROR: invalid --override-bbox '{spec}' (expected REF=dx0,dy0,dx1,dy1)")
        ref, vals = spec.split("=", 1)
        parts = [p.strip() for p in vals.split(",")]
        if len(parts) != 4:
            sys.exit(f"ERROR: invalid --override-bbox '{spec}' (expected 4 comma-separated offsets)")
        out[ref.strip()] = tuple(float(p) for p in parts)  # type: ignore[assignment]
    return out


def _effective_crt(fp: dict[str, Any], overrides: dict[str, tuple[float, float, float, float]]) -> list[float]:
    ref = fp["ref"]
    if ref in overrides:
        dx0, dy0, dx1, dy1 = overrides[ref]
        px, py = fp["x"], fp["y"]
        return [px + dx0, py + dy0, px + dx1, py + dy1]
    if "crt" in fp:
        return list(fp["crt"])
    x0, y0, w, h = fp["bb"]
    return [x0, y0, x0 + w, y0 + h]


def _effective_pad_bb(fp: dict[str, Any]) -> list[float] | None:
    if fp.get("pad_bb"):
        return list(fp["pad_bb"])
    pads = fp.get("pads") or []
    if not pads:
        return None
    xs = [p[1] for p in pads]
    ys = [p[2] for p in pads]
    return [min(xs), min(ys), max(xs), max(ys)]


def parse_holes(
    specs: list[str] | None,
    fps: list[dict[str, Any]],
    edge_holes: list[dict[str, float]] | None = None,
) -> list[tuple[str, float, float, float]]:
    if specs:
        holes = []
        for i, spec in enumerate(specs, 1):
            parts = [p.strip() for p in spec.split(",")]
            if len(parts) == 2:
                holes.append((f"H{i}", float(parts[0]), float(parts[1]), 1.6))
            elif len(parts) == 3:
                holes.append((f"H{i}", float(parts[0]), float(parts[1]), float(parts[2])))
            elif len(parts) == 4:
                holes.append((parts[0], float(parts[1]), float(parts[2]), float(parts[3])))
            else:
                sys.exit(f"ERROR: invalid --hole '{spec}' (expected [TAG,]x,y[,r])")
        return holes
    detected = []
    for fp in fps:
        ref = fp["ref"]
        fpid = fp.get("fpid", "")
        if "MountingHole" in fpid or ref.startswith(("H", "MH")):
            pads = fp.get("pads") or []
            r = max((p[4] for p in pads), default=3.2) / 2.0
            detected.append((ref, fp["x"], fp["y"], r))
    if not detected and edge_holes:
        for i, eh in enumerate(edge_holes, 1):
            detected.append((f"EH{i}", float(eh["x"]), float(eh["y"]), float(eh["r"])))
    return detected


def _is_power_or_unconn(net: str, extra_ignore: set[str] | None = None) -> bool:
    if net in POWER_NETS or net.startswith("unconnected"):
        return True
    return bool(extra_ignore and net in extra_ignore)


def _compute_hpwl(fps: list[dict[str, Any]], ignore_nets: set[str] | None = None) -> tuple[float, int]:
    nets: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for fp in fps:
        for pad in fp.get("pads") or []:
            net = pad[3]
            if not _is_power_or_unconn(net, ignore_nets):
                nets[net].append((pad[1], pad[2]))
    total = 0.0
    count = 0
    for pts in nets.values():
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
        count += 1
    return total, count


_SWITCHING_NET_RE = re.compile(r"(?:^|[-_/\s(])(?:SW|LX|VBST|BST|BOOT|PH)(?:$|[-_/\s)])", re.I)


def _is_smd_fp(fp: dict[str, Any]) -> bool:
    pads = fp.get("pads") or []
    return bool(pads) and all(not bool(p[5]) for p in pads if len(p) >= 6)


def _is_switching_net(net: str) -> bool:
    return bool(net) and bool(_SWITCHING_NET_RE.search(net))


def _net_mst_edges(pts: list[tuple[float, float, str]]) -> list[tuple[tuple[float, float, str], tuple[float, float, str]]]:
    if len(pts) < 2:
        return []
    used = {0}
    edges = []
    while len(used) < len(pts):
        best = None
        for i in used:
            ax, ay, _ = pts[i]
            for j in range(len(pts)):
                if j in used:
                    continue
                bx, by, _ = pts[j]
                d = math.hypot(ax - bx, ay - by)
                if best is None or d < best[0]:
                    best = (d, i, j)
        assert best is not None
        used.add(best[2])
        edges.append((pts[best[1]], pts[best[2]]))
    return edges


def _segs_intersect(
    a: tuple[float, float, str],
    b: tuple[float, float, str],
    c: tuple[float, float, str],
    d: tuple[float, float, str],
) -> bool:
    def _ccw(p: tuple[float, float, str], q: tuple[float, float, str], r: tuple[float, float, str]) -> bool:
        return (r[1] - p[1]) * (q[0] - p[0]) > (q[1] - p[1]) * (r[0] - p[0])

    return _ccw(a, c, d) != _ccw(b, c, d) and _ccw(a, b, c) != _ccw(a, b, d)


def _compute_mst_crossings(fps: list[dict[str, Any]]) -> dict[str, Any]:
    nets: dict[str, dict[tuple[float, float], tuple[float, float, str]]] = defaultdict(dict)
    for fp in fps:
        ref = fp["ref"]
        for p in fp.get("pads") or []:
            net = p[3]
            if _is_power_or_unconn(net):
                continue
            nets[net][(round(p[1], 2), round(p[2], 2))] = (p[1], p[2], ref)
    all_edges: list[tuple[str, tuple[float, float, str], tuple[float, float, str]]] = []
    for net, pt_map in nets.items():
        pts = list(pt_map.values())
        if len(pts) < 2:
            continue
        for a, b in _net_mst_edges(pts):
            all_edges.append((net, a, b))
    total = 0
    per_net: Counter[str] = Counter()
    for i in range(len(all_edges)):
        n1, a, b = all_edges[i]
        for j in range(i + 1, len(all_edges)):
            n2, c, d = all_edges[j]
            if n1 == n2 or ({a[2], b[2]} & {c[2], d[2]}):
                continue
            if _segs_intersect(a, b, c, d):
                total += 1
                per_net[n1] += 1
                per_net[n2] += 1
    top_nets = [{"net": n, "crossings": c} for n, c in per_net.most_common(8)]
    return {"total": total, "top_nets": top_nets}


def _check_reset_caps(fps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    checks = []
    caps = [fp for fp in fps if fp["ref"].startswith("C")]
    ics = [fp for fp in fps if fp["ref"].startswith("U")]
    for cap in caps:
        for cp in cap.get("pads") or []:
            cnet = cp[3]
            if not cnet:
                continue
            up = cnet.upper()
            if "NRST" in up:
                kind, max_mm = "NRST", 6.0
            elif "BOOT0" in up:
                kind, max_mm = "BOOT0", 10.0
            else:
                continue
            best = (1e9, None, None)
            for ic in ics:
                for ip in ic.get("pads") or []:
                    if ip[3] == cnet:
                        d = math.hypot(cp[1] - ip[1], cp[2] - ip[2])
                        if d < best[0]:
                            best = (d, ic["ref"], str(ip[0]))
            if best[1] is not None and best[0] > max_mm:
                checks.append({
                    "kind": kind,
                    "cap": cap["ref"],
                    "ic": best[1],
                    "ic_pad": best[2],
                    "net": cnet,
                    "pad_dist_mm": round(best[0], 2),
                    "max_mm": max_mm,
                })
    checks.sort(key=lambda e: -e["pad_dist_mm"])
    return checks


def analyze_placement(
    data: dict[str, Any],
    *,
    overrides: dict[str, tuple[float, float, float, float]] | None = None,
    holes: list[tuple[str, float, float, float]] | None = None,
    min_gap: float = 1.0,
    edge_margin: float = 0.5,
    hole_margin: float = 5.0,
    smd_edge_mm: float = 5.0,
    fid_edge_mm: float = 5.0,
    conn_stress_mm: float = 3.0,
    switcher_clear_mm: float = 8.0,
    tall_refs: set[str] | None = None,
    ic_refs: list[str] | None = None,
    decap_ic: str | None = None,
    decap_caps: list[str] | None = None,
) -> dict[str, Any]:
    overrides = overrides or {}
    fps = data["fps"]
    bx0, by0, bx1, by1 = data["board_bbox"]
    cx, cy = (bx0 + bx1) / 2.0, (by0 + by1) / 2.0

    crts = {fp["ref"]: _effective_crt(fp, overrides) for fp in fps}
    padbbs = {fp["ref"]: _effective_pad_bb(fp) for fp in fps}
    fp_by_ref = {fp["ref"]: fp for fp in fps}
    refs = sorted(crts)

    hole_list = holes if holes is not None else parse_holes(None, fps, data.get("edge_holes"))
    hole_refs = {h[0] for h in hole_list}

    bounds_warns = []
    for ref in refs:
        b = crts[ref]
        if b[0] < bx0 + edge_margin or b[1] < by0 + edge_margin or b[2] > bx1 - edge_margin or b[3] > by1 - edge_margin:
            bounds_warns.append({"ref": ref, "crt": [round(v, 2) for v in b]})

    overlaps = []
    tight = []
    for i in range(len(refs)):
        for j in range(i + 1, len(refs)):
            a, b = refs[i], refs[j]
            if a in hole_refs or b in hole_refs:
                continue
            g = rect_gap(crts[a], crts[b])
            if g < min_gap:
                pg = rect_gap(padbbs[a], padbbs[b]) if (padbbs[a] and padbbs[b]) else 99.0
                entry = {"a": a, "b": b, "crt_gap": round(g, 3), "pad_gap": round(pg, 3)}
                if g < 0.0:
                    overlaps.append(entry)
                tight.append(entry)
    overlaps.sort(key=lambda e: e["crt_gap"])
    tight.sort(key=lambda e: e["crt_gap"])

    hole_clearances = {}
    for tag, hx, hy, hr in hole_list:
        near = []
        for ref in refs:
            if ref == tag:
                continue
            b = crts[ref]
            dx = max(b[0] - hx, 0.0, hx - b[2])
            dy = max(b[1] - hy, 0.0, hy - b[3])
            d = math.hypot(dx, dy)
            if d < hole_margin:
                near.append({"ref": ref, "dist_mm": round(d, 2), "edge_dist_mm": round(d - hr, 2)})
        near.sort(key=lambda e: e["dist_mm"])
        hole_clearances[tag] = near

    tall_set = tall_refs if tall_refs is not None else {
        ref for ref in refs if ref.startswith(("J", "L", "SW")) or ref == "U1"
    }
    tall_neighbors = {}
    for t in sorted(tall_set):
        if t not in crts:
            continue
        hits = []
        for ref in refs:
            if ref == t or ref in tall_set or ref in hole_refs:
                continue
            g = rect_gap(crts[t], crts[ref])
            if g < 2.2:
                pg = rect_gap(padbbs[t], padbbs[ref]) if (padbbs[t] and padbbs[ref]) else 99.0
                hits.append({"ref": ref, "crt_gap": round(g, 2), "pad_gap": round(pg, 2)})
        hits.sort(key=lambda e: e["crt_gap"])
        if hits:
            tall_neighbors[t] = hits

    ic_neighbors = {}
    check_ics = ic_refs if ic_refs else [ref for ref in refs if ref.startswith("U") and ref != "U1"]
    for ic in check_ics:
        if ic not in padbbs or not padbbs[ic]:
            continue
        hits = []
        for ref in refs:
            if ref == ic or ref in hole_refs or not padbbs[ref]:
                continue
            pg = rect_gap(padbbs[ic], padbbs[ref])
            if pg < 2.0:
                hits.append({"ref": ref, "pad_gap": round(pg, 2)})
        hits.sort(key=lambda e: e["pad_gap"])
        if hits:
            ic_neighbors[ic] = hits

    decap_distances = {}
    if decap_ic and decap_caps:
        ic_fp = fp_by_ref.get(decap_ic)
        if not ic_fp:
            sys.exit(f"ERROR: --ic footprint not found: {decap_ic}")
        for cap_ref in decap_caps:
            cap_fp = fp_by_ref.get(cap_ref)
            if not cap_fp:
                decap_distances[cap_ref] = None
                continue
            best = 999.0
            for cp in cap_fp.get("pads") or []:
                cnet = cp[3]
                if not cnet or cnet == "GND":
                    continue
                for ip in ic_fp.get("pads") or []:
                    if ip[3] == cnet:
                        d = math.hypot(cp[1] - ip[1], cp[2] - ip[2])
                        if d < best:
                            best = d
            decap_distances[cap_ref] = round(best, 2) if best < 999.0 else None

    rmax = [{"ref": ref, "r_max_mm": round(radial_max(crts[ref], cx, cy), 2)} for ref in refs]
    rmax.sort(key=lambda e: e["r_max_mm"], reverse=True)
    hpwl, net_count = _compute_hpwl(fps)

    # ProtoExpress/Cadence DFM placement checks:
    # 1. Global fiducials: count (if present), edge margin >= 5 mm, non-collinear spread.
    fid_fps = [fp_by_ref[r] for r in refs if r.startswith("FID")]
    fid_edge_warns = []
    for fp in fid_fps:
        ed = min(fp["x"] - bx0, bx1 - fp["x"], fp["y"] - by0, by1 - fp["y"])
        if ed < fid_edge_mm:
            fid_edge_warns.append({"ref": fp["ref"], "edge_dist_mm": round(ed, 2), "min_mm": fid_edge_mm})
    fid_spread_warns = []
    if 0 < len(fid_fps) < 3:
        fid_spread_warns.append(f"Only {len(fid_fps)} fiducial(s) (recommend >= 3 in L/triangle pattern)")
    elif len(fid_fps) >= 3:
        pts = [(f["x"], f["y"]) for f in fid_fps]
        max_span = max(math.hypot(a[0] - b[0], a[1] - b[1]) for i, a in enumerate(pts) for b in pts[i + 1 :])
        max_area = 0.0
        for i in range(len(pts)):
            for j in range(i + 1, len(pts)):
                for k in range(j + 1, len(pts)):
                    x1, y1 = pts[i]
                    x2, y2 = pts[j]
                    x3, y3 = pts[k]
                    area = abs((x2 - x1) * (y3 - y1) - (x3 - x1) * (y2 - y1)) / 2.0
                    max_area = max(max_area, area)
        if max_span < 20.0:
            fid_spread_warns.append(f"Fiducial max span {max_span:.1f} mm < 20.0 mm")
        if max_area < 50.0:
            fid_spread_warns.append(f"Fiducials nearly collinear (area {max_area:.1f} mm^2 < 50.0 mm^2)")
    fid_shadow_warns = []
    for ffp in fid_fps:
        fcrt = crts[ffp["ref"]]
        for t in sorted(tall_set):
            if t not in crts or t == ffp["ref"]:
                continue
            g = rect_gap(fcrt, crts[t])
            if g < 2.5:
                fid_shadow_warns.append({"fid": ffp["ref"], "tall": t, "crt_gap_mm": round(g, 2)})
    fid_shadow_warns.sort(key=lambda e: e["crt_gap_mm"])
    fiducial_check = {
        "count": len(fid_fps),
        "edge_warnings": fid_edge_warns,
        "spread_warnings": fid_spread_warns,
        "shadow_warnings": fid_shadow_warns,
    }

    # 2. Non-connector SMD courtyard clearance to board edge (5 mm general rule / <3 mm flex-tight).
    smd_edge_warns = []
    for ref in refs:
        if ref.startswith(("J", "H", "FID", "TP")):
            continue
        fp = fp_by_ref[ref]
        if not _is_smd_fp(fp):
            continue
        b = crts[ref]
        ed = min(b[0] - bx0, bx1 - b[2], b[1] - by0, by1 - b[3])
        if ed < smd_edge_mm:
            smd_edge_warns.append({
                "ref": ref,
                "value": fp.get("value", ""),
                "edge_dist_mm": round(ed, 2),
                "severity": "edge-tight" if ed < 3.0 else "edge-margin",
            })
    smd_edge_warns.sort(key=lambda e: e["edge_dist_mm"])

    # 3. Pluggable connector stress zone (non-connector SMDs < 3.0 mm pad-to-pad).
    conn_stress_warns = []
    conn_fps = [fp_by_ref[r] for r in refs if r.startswith("J") and (fp_by_ref[r].get("pads") or [])]
    for cfp in conn_fps:
        cpads = cfp["pads"]
        for ref in refs:
            if ref.startswith(("J", "H", "FID", "TP")):
                continue
            fp = fp_by_ref[ref]
            if not _is_smd_fp(fp):
                continue
            md = min(math.hypot(a[1] - b[1], a[2] - b[2]) for a in cpads for b in fp["pads"])
            if md < conn_stress_mm:
                conn_stress_warns.append({
                    "conn": cfp["ref"],
                    "ref": ref,
                    "pad_dist_mm": round(md, 2),
                })
    conn_stress_warns.sort(key=lambda e: e["pad_dist_mm"])

    # 4. Diode/LED orientation uniformity (flag minority rotations when >= 3 diodes share a clear mode).
    diode_fps = [fp_by_ref[r] for r in refs if r.startswith("D")]
    diode_orientation: dict[str, Any] = {"mode_deg": None, "counts": {}, "outliers": []}
    if len(diode_fps) >= 3:
        dcounts = Counter(round(float(fp.get("rot", 0.0))) % 360 for fp in diode_fps)
        mode_deg, mode_cnt = dcounts.most_common(1)[0]
        diode_orientation["counts"] = {str(k): v for k, v in sorted(dcounts.items())}
        if mode_cnt >= 2:
            diode_orientation["mode_deg"] = mode_deg
            diode_orientation["outliers"] = [
                {"ref": fp["ref"], "rot": round(float(fp.get("rot", 0.0))) % 360}
                for fp in diode_fps
                if round(float(fp.get("rot", 0.0))) % 360 != mode_deg
            ]

    # 5. Switching-node / power-inductor proximity to other ICs (< switcher_clear_mm pad-to-pad).
    sw_pads: list[tuple[str, str, float, float, str]] = []
    sw_ics: set[str] = set()
    for ref in refs:
        if not ref.startswith(("U", "L")):
            continue
        for p in fp_by_ref[ref].get("pads") or []:
            if _is_switching_net(p[3]):
                sw_pads.append((ref, str(p[0]), p[1], p[2], p[3]))
                if ref.startswith("U"):
                    sw_ics.add(ref)
    switcher_proximity = []
    if sw_pads:
        for ref in refs:
            if not ref.startswith("U") or ref in sw_ics:
                continue
            upads = fp_by_ref[ref].get("pads") or []
            if not upads:
                continue
            best = (1e9, None, None)
            for sref, snum, sx, sy, snet in sw_pads:
                for up in upads:
                    d = math.hypot(sx - up[1], sy - up[2])
                    if d < best[0]:
                        best = (d, f"{sref}.{snum}({snet})", f"{ref}.{up[0]}({up[3]})")
            if best[0] < switcher_clear_mm:
                switcher_proximity.append({
                    "sw_pad": best[1],
                    "ic": ref,
                    "ic_pad": best[2],
                    "pad_dist_mm": round(best[0], 2),
                })
        switcher_proximity.sort(key=lambda e: e["pad_dist_mm"])

    mst_crossings = _compute_mst_crossings(fps)
    reset_cap_checks = _check_reset_caps(fps)

    return {
        "board_bbox": [round(v, 2) for v in (bx0, by0, bx1, by1)],
        "board_center": [round(cx, 2), round(cy, 2)],
        "footprint_count": len(fps),
        "hpwl_mm": round(hpwl, 2),
        "signal_net_count": net_count,
        "overlaps": overlaps,
        "bounds_warnings": bounds_warns,
        "tight_gaps": tight,
        "hole_clearances": hole_clearances,
        "tall_neighbors": tall_neighbors,
        "ic_neighbors": ic_neighbors,
        "decap_distances": decap_distances,
        "fiducial_check": fiducial_check,
        "smd_edge_warnings": smd_edge_warns,
        "connector_stress_warnings": conn_stress_warns,
        "diode_orientation": diode_orientation,
        "switcher_proximity": switcher_proximity,
        "mst_crossings": mst_crossings,
        "reset_cap_checks": reset_cap_checks,
        "radial_top10": rmax[:10],
        "corner_radius_mm": round(math.hypot((bx1 - bx0) / 2.0, (by1 - by0) / 2.0), 2),
    }


def _rot_pt(x: float, y: float, deg: float) -> tuple[float, float]:
    # KiCad Y-down coordinate convention: positive rotation is CCW on screen.
    r = math.radians(deg)
    return (x * math.cos(r) + y * math.sin(r), -x * math.sin(r) + y * math.cos(r))


def seg_cross(
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
    d: tuple[float, float],
) -> bool:
    def orient(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    o1, o2 = orient(a, b, c), orient(a, b, d)
    o3, o4 = orient(c, d, a), orient(c, d, b)
    return (o1 * o2 < 0.0) and (o3 * o4 < 0.0)


def _default_bus(net: str, rules: list[tuple[str, str]]) -> str:
    for prefix, bus in rules:
        if prefix in net:
            return bus
    return net


def score_rotations(
    data: dict[str, Any],
    ref: str,
    *,
    angles: list[int] | None = None,
    net_override: dict[str, str] | None = None,
    bus_rules: list[tuple[str, str]] | None = None,
    pair_cross: tuple[str, str] | None = None,
    ignore_nets: set[str] | None = None,
) -> dict[str, Any]:
    fps = {fp["ref"]: fp for fp in data["fps"]}
    if ref not in fps:
        sys.exit(f"ERROR: footprint not found: {ref}")
    ic = fps[ref]
    icx, icy, cur_rot = ic["x"], ic["y"], ic["rot"]

    local_pads: list[tuple[str, float, float, str]] = []
    for pad in ic.get("pads") or []:
        pnum, px, py, net = str(pad[0]), pad[1], pad[2], pad[3]
        lx, ly = _rot_pt(px - icx, py - icy, -cur_rot)
        local_pads.append((pnum, lx, ly, net))

    targets: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for other_ref, fp in fps.items():
        if other_ref == ref:
            continue
        for pad in fp.get("pads") or []:
            net = pad[3]
            if _is_power_or_unconn(net, ignore_nets):
                continue
            targets[net].append((pad[1], pad[2]))

    rules = bus_rules or [("/rf/", "RF"), ("DP", "USB"), ("DN", "USB"), ("EXP_", "EXP"), ("Depth", "I2C"), ("PWM", "PWM")]
    eval_angles = angles if angles is not None else [0, 45, 90, 135, 180, 225, 270, 315]
    results = []
    for ang in eval_angles:
        lines = []
        tot_len = 0.0
        opp_side = 0
        for pnum, lx, ly, orig_net in local_pads:
            net = net_override.get(pnum, orig_net) if net_override else orig_net
            if _is_power_or_unconn(net, ignore_nets) or net not in targets:
                continue
            rx, ry = _rot_pt(lx, ly, ang)
            start = (icx + rx, icy + ry)
            end = min(targets[net], key=lambda t: math.hypot(t[0] - start[0], t[1] - start[1]))
            lines.append((net, start, end))
            tot_len += math.hypot(end[0] - start[0], end[1] - start[1])
            vx, vy = end[0] - icx, end[1] - icy
            nlen, vlen = math.hypot(rx, ry), math.hypot(vx, vy)
            if nlen > 0 and vlen > 0 and (rx * vx + ry * vy) / (nlen * vlen) < 0.0:
                opp_side += 1

        cross_all = 0
        cross_inter = 0
        cross_pair = 0
        for i in range(len(lines)):
            n1, a, b = lines[i]
            b1 = _default_bus(n1, rules)
            for j in range(i + 1, len(lines)):
                n2, c, d = lines[j]
                if seg_cross(a, b, c, d):
                    cross_all += 1
                    b2 = _default_bus(n2, rules)
                    if b1 != b2:
                        cross_inter += 1
                        if pair_cross and {b1, b2} == {pair_cross[0], pair_cross[1]}:
                            cross_pair += 1
        results.append({
            "rot_deg": ang,
            "current": abs((ang - cur_rot) % 360) < 1.0,
            "sum_dist_mm": round(tot_len, 2),
            "opposite_side_pins": opp_side,
            "cross_all": cross_all,
            "cross_interbus": cross_inter,
            "cross_pair": cross_pair if pair_cross else None,
        })
    return {
        "ref": ref,
        "pos": [icx, icy],
        "current_rot_deg": cur_rot,
        "pair_cross": list(pair_cross) if pair_cross else None,
        "scores": results,
    }


def load_erc_violations(path: Path) -> list[tuple[str, str, str]]:
    if not path.is_file():
        sys.exit(f"ERROR: ERC report not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    items: list[tuple[str, str, str]] = []
    for sh in data.get("sheets", []):
        for v in sh.get("violations", []):
            items.append((str(v.get("severity", "")), str(v.get("type", "")), str(v.get("description", ""))))
    return items


def diff_erc_reports(base_path: Path, new_path: Path) -> dict[str, Any]:
    base = load_erc_violations(base_path)
    new = load_erc_violations(new_path)
    bc, nc = Counter(base), Counter(new)
    added = [{"severity": s, "type": t, "description": d} for s, t, d in (nc - bc).elements()]
    removed = [{"severity": s, "type": t, "description": d} for s, t, d in (bc - nc).elements()]
    return {
        "baseline_total": len(base),
        "baseline_by_severity": dict(Counter(x[0] for x in base)),
        "new_total": len(new),
        "new_by_severity": dict(Counter(x[0] for x in new)),
        "added": added,
        "removed": removed,
    }


# --------------------------------------------------------------------------
# PIL MST ratsnest renderer
# --------------------------------------------------------------------------


def _default_net_style(net: str, skip_power: bool = True) -> tuple[tuple[int, int, int, int] | None, int]:
    if net.startswith("unconnected"):
        return None, 0
    if skip_power and net in POWER_NETS:
        return None, 0
    if net.startswith("/rf/"):
        return (244, 114, 182, 235), 3
    if "DP" in net or "DN" in net:
        return (34, 211, 238, 245), 4
    if "VBUS" in net or "CC1" in net or "CC2" in net:
        return (103, 232, 249, 195), 2
    if "Depth" in net or "I2C" in net:
        return (132, 204, 22, 230), 3
    if "EXP_" in net:
        return (251, 146, 60, 205), 2
    if "PWM" in net:
        return (239, 68, 68, 235), 3
    if "SWDIO" in net or "SWCLK" in net or "NRST" in net:
        return (250, 204, 21, 215), 2
    if "Light" in net:
        return (229, 231, 235, 235), 3
    if "ALERT" in net:
        return (167, 139, 250, 225), 3
    if "VBAT" in net or "12 V" in net:
        return (245, 158, 11, 115), 2
    return (148, 163, 184, 120), 1


def _load_font(size: int, bold: bool = False):
    from PIL import ImageFont

    names = ["C:/Windows/Fonts/consolab.ttf", "DejaVuSansMono-Bold.ttf"] if bold else ["C:/Windows/Fonts/consola.ttf", "DejaVuSansMono.ttf"]
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_ratsnest_png(
    data: dict[str, Any],
    out_path: Path,
    *,
    title: str = "PCB Placement Ratsnest",
    scale: float = 18.0,
    overrides: dict[str, tuple[float, float, float, float]] | None = None,
    notes: list[str] | None = None,
    skip_power: bool = True,
) -> dict[str, Any]:
    from PIL import Image, ImageDraw

    overrides = overrides or {}
    bx0, by0, bx1, by1 = data["board_bbox"]
    pad_l, pad_r, pad_t, pad_b = 40, 340, 68, 40
    w_px = int((bx1 - bx0) * scale) + pad_l + pad_r
    h_px = int((by1 - by0) * scale) + pad_t + pad_b

    def tx(x: float) -> int:
        return int(pad_l + (x - bx0) * scale)

    def ty(y: float) -> int:
        return int(pad_t + (y - by0) * scale)

    img = Image.new("RGB", (w_px, h_px), (17, 22, 29))
    draw = ImageDraw.Draw(img, "RGBA")
    font_lg = _load_font(18, bold=True)
    font_md = _load_font(14, bold=True)
    font_sm = _load_font(11, bold=False)

    draw.text((pad_l, 20), title, fill=(248, 250, 252), font=font_lg)
    draw.rectangle([tx(bx0), ty(by0), tx(bx1), ty(by1)], fill=(22, 33, 44), outline=(110, 231, 183), width=3)

    gx = math.ceil(bx0 / 5.0) * 5
    while gx < bx1:
        draw.line([(tx(gx), ty(by0)), (tx(gx), ty(by1))], fill=(30, 41, 59), width=1)
        gx += 5
    gy = math.ceil(by0 / 5.0) * 5
    while gy < by1:
        draw.line([(tx(bx0), ty(gy)), (tx(bx1), ty(gy))], fill=(30, 41, 59), width=1)
        gy += 5

    for _tag, hx, hy, hr in parse_holes(None, data["fps"]):
        r = max(3, int(hr * scale))
        draw.ellipse([tx(hx) - r, ty(hy) - r, tx(hx) + r, ty(hy) + r], fill=(11, 14, 18), outline=(110, 231, 183), width=2)

    net_pads: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for fp in data["fps"]:
        ref = fp["ref"]
        crt = _effective_crt(fp, overrides)
        if ref in overrides:
            fill, outline, lw = (60, 28, 82, 130), (244, 114, 182), 2
        elif ref.startswith("U"):
            fill, outline, lw = (31, 58, 82, 190), (96, 165, 250), 2
        elif ref.startswith("J"):
            fill, outline, lw = (59, 47, 30, 190), (251, 191, 36), 2
        elif ref.startswith("L"):
            fill, outline, lw = (59, 29, 29, 175), (248, 113, 113), 2
        elif ref.startswith("SW"):
            fill, outline, lw = (31, 59, 44, 190), (52, 211, 153), 2
        elif ref.startswith(("TP", "FID")):
            r = max(3, int((1.0 if ref.startswith("TP") else 0.55) * scale))
            draw.ellipse([tx(fp["x"]) - r, ty(fp["y"]) - r, tx(fp["x"]) + r, ty(fp["y"]) + r], fill=(51, 65, 85), outline=(148, 163, 184), width=1)
            fill = None
        else:
            fill, outline, lw = (36, 48, 62, 175), (100, 116, 139), 1

        if fill is not None:
            draw.rectangle([tx(crt[0]), ty(crt[1]), tx(crt[2]), ty(crt[3])], fill=fill, outline=outline, width=lw)

        pads = fp.get("pads") or []
        pr = 3 if len(pads) > 8 else 4
        for pad in pads:
            px, py, net = pad[1], pad[2], pad[3]
            col = (100, 116, 139) if net == "GND" else (203, 213, 225)
            draw.ellipse([tx(px) - pr, ty(py) - pr, tx(px) + pr, ty(py) + pr], fill=col)
            if net:
                net_pads[net].append((px, py))

    edge_count = 0
    for net, pts in net_pads.items():
        col, lw = _default_net_style(net, skip_power=skip_power)
        if not col or len(pts) < 2:
            continue
        used = {0}
        while len(used) < len(pts):
            best = (1e18, -1, -1)
            for i in used:
                for j in range(len(pts)):
                    if j in used:
                        continue
                    d = math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1])
                    if d < best[0]:
                        best = (d, i, j)
            _, i, j = best
            draw.line([(tx(pts[i][0]), ty(pts[i][1])), (tx(pts[j][0]), ty(pts[j][1]))], fill=col, width=lw)
            used.add(j)
            edge_count += 1

    for fp in data["fps"]:
        ref = fp["ref"]
        crt = _effective_crt(fp, overrides)
        cx, cy = (crt[0] + crt[2]) / 2.0, (crt[1] + crt[3]) / 2.0
        big = ref.startswith(("U", "J", "L", "SW")) and not ref.startswith(("TP", "FID"))
        draw.text((tx(cx), ty(cy)), ref, fill=(255, 255, 255), font=font_md if big else font_sm, anchor="mm")

    lx, ly = tx(bx1) + 22, ty(by0) + 8
    legend = [
        ((244, 114, 182), "RF (/rf/*)"),
        ((34, 211, 238), "USB DP/DN"),
        ((103, 232, 249), "USB CC / VBUS"),
        ((132, 204, 22), "I2C / Depth"),
        ((251, 146, 60), "EXP breakouts"),
        ((239, 68, 68), "PWM"),
        ((250, 204, 21), "SWD / NRST"),
        ((229, 231, 235), "Light sense"),
        ((167, 139, 250), "ALERT"),
        ((245, 158, 11), "12V / VBAT"),
    ]
    for col, lbl in legend:
        draw.line([(lx, ly + 8), (lx + 26, ly + 8)], fill=col, width=4)
        draw.text((lx + 34, ly), lbl, fill=(241, 245, 249), font=font_md)
        ly += 24

    hpwl, net_cnt = _compute_hpwl(data["fps"])
    ly += 16
    status_lines = [
        "PLACEMENT SUMMARY",
        "-----------------",
        f"Footprints: {len(data['fps'])}",
        f"Tracks/Vias: {data.get('track_count', 0)}/{data.get('via_count', 0)}",
        f"Signal nets: {net_cnt}",
        f"HPWL: {hpwl:.1f} mm",
        f"MST edges: {edge_count}",
    ]
    if notes:
        status_lines.append("")
        status_lines.extend(notes)
    for line in status_lines:
        draw.text((lx, ly), line, fill=(148, 163, 184), font=font_sm)
        ly += 19

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return {"out": str(out_path), "size": [w_px, h_px], "mst_edges": edge_count, "hpwl_mm": round(hpwl, 2)}


# --------------------------------------------------------------------------
# CLI subcommands
# --------------------------------------------------------------------------


def cmd_inspect_board(args: argparse.Namespace) -> None:
    data = dump_board_json(Path(args.pcb))
    if args.json:
        print(json.dumps(data, indent=2))
        return
    bx0, by0, bx1, by1 = data["board_bbox"]
    print(f"Board: {Path(args.pcb).name}")
    print(f"  Edge.Cuts : ({bx0:.2f}, {by0:.2f}) -> ({bx1:.2f}, {by1:.2f})  [{bx1 - bx0:.2f} x {by1 - by0:.2f} mm]")
    print(f"  Footprints: {len(data['fps'])}")
    print(f"  Tracks    : {data['track_count']} segments, {data['via_count']} vias")
    print(f"  F.SilkS   : {data['silk_text_count']} board-level text(s)")
    by_prefix = Counter("".join(ch for ch in fp["ref"] if ch.isalpha()) or "?" for fp in data["fps"])
    print("  By prefix : " + ", ".join(f"{k}:{v}" for k, v in sorted(by_prefix.items())))
    holes = parse_holes(None, data["fps"])
    if holes:
        print("  Holes     : " + ", ".join(f"{t}@({x:.2f},{y:.2f},r={r:.2f})" for t, x, y, r in holes))
    print(f"  Zones ({len(data['zones'])}):")
    for z in data["zones"]:
        kind = "RULE" if z["is_rule_area"] else "COPPER"
        filled = "filled" if z["is_filled"] else "unfilled"
        bb = z.get("bbox")
        vc = z.get("vertex_count", 0)
        extra = ""
        if bb:
            extra = f" bb=({bb[0]:.2f},{bb[1]:.2f},{bb[2]:.2f},{bb[3]:.2f}) pts={vc}"
            flags = []
            if not z["is_rule_area"] and (bb[0] < bx0 - 1.0 or bb[1] < by0 - 1.0 or bb[2] > bx1 + 1.0 or bb[3] > by1 + 1.0):
                flags.append("OVERSIZED")
            if not z["is_rule_area"] and any(l in ("In1.Cu", "In2.Cu") for l in z["layers"]) and vc != 4:
                flags.append(f"NON-RECT({vc}pts)")
            if flags:
                extra += " [" + ",".join(flags) + "]"
        print(f"    [{kind}] net={z['net']!r} layers={','.join(z['layers'])} prio={z['priority']} {filled} name={z['name']!r}{extra}")


def apply_moves_to_board_data(
    data: dict[str, Any],
    moves: dict[str, list[float] | tuple[float, float, float]],
) -> dict[str, Any]:
    """Return a copy of a board dump dict with REF -> [x, y, rot] transforms applied."""
    import copy

    out = copy.deepcopy(data)
    by_ref = {fp["ref"]: fp for fp in out.get("fps", [])}
    missing = sorted(r for r in moves if r not in by_ref)
    if missing:
        raise ValueError(f"Unknown footprint ref(s) in moves file: {', '.join(missing)}")

    def _xform_pt(x: float, y: float, ox: float, oy: float, nx: float, ny: float, ca: float, sa: float) -> tuple[float, float]:
        dx, dy = x - ox, y - oy
        return nx + dx * ca - dy * sa, ny + dx * sa + dy * ca

    def _xform_box(box: list[float], ox: float, oy: float, nx: float, ny: float, ca: float, sa: float) -> list[float]:
        corners = (
            (box[0], box[1]),
            (box[2], box[1]),
            (box[2], box[3]),
            (box[0], box[3]),
        )
        pts = [_xform_pt(cx, cy, ox, oy, nx, ny, ca, sa) for cx, cy in corners]
        return [
            round(min(p[0] for p in pts), 4),
            round(min(p[1] for p in pts), 4),
            round(max(p[0] for p in pts), 4),
            round(max(p[1] for p in pts), 4),
        ]

    for ref, pose in moves.items():
        if not isinstance(pose, (list, tuple)) or len(pose) < 2:
            raise ValueError(f"Invalid move entry for {ref}: expected [x, y, rot]")
        fp = by_ref[ref]
        ox, oy, orot = float(fp["x"]), float(fp["y"]), float(fp["rot"])
        nx, ny = float(pose[0]), float(pose[1])
        nrot = float(pose[2]) if len(pose) >= 3 else orot
        ang = math.radians(-(nrot - orot))
        ca, sa = math.cos(ang), math.sin(ang)

        fp["x"] = round(nx, 4)
        fp["y"] = round(ny, 4)
        fp["rot"] = round(nrot, 3)
        if fp.get("crt"):
            fp["crt"] = _xform_box(fp["crt"], ox, oy, nx, ny, ca, sa)
        if fp.get("pad_bb"):
            fp["pad_bb"] = _xform_box(fp["pad_bb"], ox, oy, nx, ny, ca, sa)
        if fp.get("bb") and len(fp["bb"]) == 4:
            bx, by, bw, bh = fp["bb"]
            nb = _xform_box([bx, by, bx + bw, by + bh], ox, oy, nx, ny, ca, sa)
            fp["bb"] = [nb[0], nb[1], round(nb[2] - nb[0], 4), round(nb[3] - nb[1], 4)]
        new_pads = []
        for p in fp.get("pads", []):
            px, py = _xform_pt(float(p[1]), float(p[2]), ox, oy, nx, ny, ca, sa)
            new_pads.append([p[0], round(px, 4), round(py, 4), *p[3:]])
        fp["pads"] = new_pads
    return out


def _per_net_mst_lengths(fps: list[dict[str, Any]], ignore_nets: set[str] | None = None) -> dict[str, float]:
    by_net: dict[str, list[tuple[float, float, str]]] = {}
    for fp in fps:
        for p in fp.get("pads", []):
            net = p[3]
            if _is_power_or_unconn(net, ignore_nets):
                continue
            by_net.setdefault(net, []).append((float(p[1]), float(p[2]), f"{fp['ref']}.{p[0]}"))
    out: dict[str, float] = {}
    for net, pts in by_net.items():
        edges = _net_mst_edges(pts)
        out[net] = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in edges)
    return out


def diff_placement_reports(
    base_data: dict[str, Any],
    cand_data: dict[str, Any],
    base_rep: dict[str, Any],
    cand_rep: dict[str, Any],
    *,
    top_n: int = 10,
) -> dict[str, Any]:
    """Compare baseline and candidate placement metrics and per-net signal MST deltas."""
    b_mst = _per_net_mst_lengths(base_data.get("fps", []))
    c_mst = _per_net_mst_lengths(cand_data.get("fps", []))
    nets = sorted(set(b_mst) | set(c_mst))
    net_deltas = []
    for net in nets:
        bm = b_mst.get(net, 0.0)
        cm = c_mst.get(net, 0.0)
        dm = cm - bm
        if abs(dm) >= 0.05:
            net_deltas.append({
                "net": net,
                "before_mm": round(bm, 2),
                "after_mm": round(cm, 2),
                "delta_mm": round(dm, 2),
            })
    net_deltas.sort(key=lambda r: -abs(r["delta_mm"]))

    mst_b = sum(b_mst.values())
    mst_c = sum(c_mst.values())
    cr_b = (base_rep.get("mst_crossings") or {}).get("total", 0)
    cr_c = (cand_rep.get("mst_crossings") or {}).get("total", 0)
    return {
        "hpwl_before_mm": round(base_rep["hpwl_mm"], 2),
        "hpwl_after_mm": round(cand_rep["hpwl_mm"], 2),
        "hpwl_delta_mm": round(cand_rep["hpwl_mm"] - base_rep["hpwl_mm"], 2),
        "signal_mst_before_mm": round(mst_b, 2),
        "signal_mst_after_mm": round(mst_c, 2),
        "signal_mst_delta_mm": round(mst_c - mst_b, 2),
        "crossings_before": cr_b,
        "crossings_after": cr_c,
        "crossings_delta": cr_c - cr_b,
        "overlaps_before": len(base_rep["overlaps"]),
        "overlaps_after": len(cand_rep["overlaps"]),
        "top_net_deltas": net_deltas[:top_n],
    }


def cmd_check_placement(args: argparse.Namespace) -> None:
    if getattr(args, "from_json", None):
        data = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
    else:
        data = dump_board_json(Path(args.pcb))
    overrides = parse_override_bboxes(args.override_bbox)
    holes = parse_holes(args.hole, data["fps"]) if args.hole else None
    decap_caps = [c.strip() for c in args.caps.split(",") if c.strip()] if args.caps else None
    tall_refs = {t.strip() for t in args.tall.split(",") if t.strip()} if args.tall else None
    ic_refs = [c.strip() for c in args.ics.split(",") if c.strip()] if args.ics else None

    analyze_kwargs = dict(
        overrides=overrides,
        holes=holes,
        min_gap=args.min_gap,
        edge_margin=args.edge_margin,
        hole_margin=args.hole_margin,
        smd_edge_mm=args.smd_edge_mm,
        fid_edge_mm=args.fid_edge_mm,
        conn_stress_mm=args.conn_stress_mm,
        switcher_clear_mm=args.switcher_clear_mm,
        tall_refs=tall_refs,
        ic_refs=ic_refs,
        decap_ic=args.ic,
        decap_caps=decap_caps,
    )
    delta: dict[str, Any] | None = None
    move_count = 0
    if getattr(args, "moves", None):
        moves = json.loads(Path(args.moves).read_text(encoding="utf-8"))
        if not isinstance(moves, dict):
            sys.exit("ERROR: --moves JSON must map REF -> [x, y, rot]")
        move_count = len(moves)
        base_rep = analyze_placement(data, **analyze_kwargs)
        cand_data = apply_moves_to_board_data(data, moves)
        rep = analyze_placement(cand_data, **analyze_kwargs)
        delta = diff_placement_reports(data, cand_data, base_rep, rep)
    else:
        rep = analyze_placement(data, **analyze_kwargs)
    if args.json:
        if delta is not None:
            rep["delta"] = delta
        print(json.dumps(rep, indent=2))
    else:
        tag = f" [dry-run {move_count} moves]" if delta is not None else ""
        print(f"Placement check: {Path(args.pcb).name}{tag} ({rep['footprint_count']} fps, {rep['signal_net_count']} nets, HPWL={rep['hpwl_mm']:.1f} mm)")
        if delta is not None:
            print(
                f"  Delta vs base : HPWL {delta['hpwl_before_mm']:.1f}->{delta['hpwl_after_mm']:.1f} ({delta['hpwl_delta_mm']:+.1f} mm) | "
                f"MST {delta['signal_mst_before_mm']:.1f}->{delta['signal_mst_after_mm']:.1f} ({delta['signal_mst_delta_mm']:+.1f} mm) | "
                f"crossings {delta['crossings_before']}->{delta['crossings_after']} ({delta['crossings_delta']:+d}) | "
                f"overlaps {delta['overlaps_before']}->{delta['overlaps_after']}"
            )
            for row in delta["top_net_deltas"][:10]:
                print(f"    MST {row['net']:28s}: {row['before_mm']:6.2f} -> {row['after_mm']:6.2f} ({row['delta_mm']:+6.2f} mm)")
        print(f"  Overlaps      : {len(rep['overlaps'])}")
        for e in rep["overlaps"][:15]:
            print(f"    OVERLAP {e['a']:5s} <-> {e['b']:5s}  crt={e['crt_gap']:.2f}mm  pad={e['pad_gap']:.2f}mm")
        print(f"  Bounds warns  : {len(rep['bounds_warnings'])}")
        for b in rep["bounds_warnings"][:10]:
            print(f"    EDGE {b['ref']:5s} crt={b['crt']}")
        print(f"  Tight (<{args.min_gap:.2f}mm): {len(rep['tight_gaps'])}")
        for e in rep["tight_gaps"][:20]:
            print(f"    {e['a']:5s} <-> {e['b']:5s}  crt={e['crt_gap']:.2f}mm  pad={e['pad_gap']:.2f}mm")
        if rep["hole_clearances"]:
            print("  Hole clearances:")
            for tag, hits in rep["hole_clearances"].items():
                summary = ", ".join(f"{h['ref']}:{h['dist_mm']:.2f}mm" for h in hits[:5]) or "clear"
                print(f"    {tag}: {summary}")
        if rep["tall_neighbors"]:
            print("  Tall-body neighbors (crt < 2.2mm):")
            for t, hits in rep["tall_neighbors"].items():
                print(f"    {t:4s}: " + ", ".join(f"{h['ref']}(crt={h['crt_gap']:.2f}/pad={h['pad_gap']:.2f})" for h in hits[:6]))
        if rep["ic_neighbors"]:
            print("  Fine-pitch IC neighbors (pad < 2.0mm):")
            for ic, hits in rep["ic_neighbors"].items():
                print(f"    {ic:4s}: " + ", ".join(f"{h['ref']}:{h['pad_gap']:.2f}mm" for h in hits[:6]))
        if rep["decap_distances"]:
            print(f"  Decoupling distance to {args.ic}:")
            for cap, d in rep["decap_distances"].items():
                print(f"    {cap:5s}: {f'{d:.2f} mm' if d is not None else 'no shared net'}")
        fc = rep["fiducial_check"]
        if fc["edge_warnings"] or fc["spread_warnings"] or fc.get("shadow_warnings"):
            print(f"  Fiducial checks (count={fc['count']}, min edge={args.fid_edge_mm:.1f}mm):")
            for w in fc["edge_warnings"]:
                print(f"    {w['ref']:5s}: edge={w['edge_dist_mm']:.2f}mm")
            for w in fc.get("shadow_warnings", []):
                print(f"    {w['fid']:5s}: near tall {w['tall']} crt={w['crt_gap_mm']:.2f}mm")
            for msg in fc["spread_warnings"]:
                print(f"    WARN : {msg}")
        if rep["smd_edge_warnings"]:
            print(f"  SMD edge clearance (<{args.smd_edge_mm:.1f}mm courtyard):")
            for w in rep["smd_edge_warnings"][:12]:
                print(f"    {w['ref']:5s} ({w['value'][:14]:14s}): edge={w['edge_dist_mm']:.2f}mm [{w['severity']}]")
        if rep["connector_stress_warnings"]:
            print(f"  Connector stress zone (<{args.conn_stress_mm:.1f}mm pad-to-pad):")
            for w in rep["connector_stress_warnings"][:10]:
                print(f"    {w['conn']:4s} <-> {w['ref']:5s}: pad={w['pad_dist_mm']:.2f}mm")
        do = rep["diode_orientation"]
        if do["outliers"]:
            out_s = ", ".join(f"{o['ref']}={o['rot']}deg" for o in do["outliers"])
            print(f"  Diode orientation outliers (mode={do['mode_deg']}deg): {out_s}")
        if rep["switcher_proximity"]:
            print(f"  Switcher-to-IC proximity (<{args.switcher_clear_mm:.1f}mm pad-to-pad):")
            for w in rep["switcher_proximity"][:10]:
                print(f"    {w['sw_pad']} <-> {w['ic_pad']}: {w['pad_dist_mm']:.2f}mm")
        if rep.get("reset_cap_checks"):
            print("  Reset/boot cap distance warnings:")
            for w in rep["reset_cap_checks"]:
                print(f"    {w['cap']:4s} -> {w['ic']}.p{w['ic_pad']} ({w['kind']}): {w['pad_dist_mm']:.2f}mm > {w['max_mm']:.1f}mm")
        mc = rep.get("mst_crossings")
        if mc:
            top = ", ".join(f"{e['net']}({e['crossings']})" for e in mc["top_nets"][:5])
            print(f"  Signal MST crossings: {mc['total']}" + (f" [{top}]" if top else ""))
        print(f"  Radial envelope (center={rep['board_center']}, corner R={rep['corner_radius_mm']:.2f}mm):")
        for e in rep["radial_top10"][:6]:
            print(f"    {e['ref']:5s}: R_max={e['r_max_mm']:.2f}mm")

    if args.fail_on_overlap and rep["overlaps"]:
        sys.exit(1)


def cmd_render_ratsnest(args: argparse.Namespace) -> None:
    if args.from_json:
        data = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
    else:
        data = dump_board_json(Path(args.pcb))
        if args.json_out:
            jout = Path(args.json_out)
            jout.parent.mkdir(parents=True, exist_ok=True)
            jout.write_text(json.dumps(data, indent=2), encoding="utf-8")
    overrides = parse_override_bboxes(args.override_bbox)
    title = args.title or f"{Path(args.pcb).stem} - Placement Ratsnest"
    res = render_ratsnest_png(
        data,
        Path(args.out),
        title=title,
        scale=args.scale,
        overrides=overrides,
        notes=args.note or [],
        skip_power=not args.include_power,
    )
    print(f"Rendered {res['out']} ({res['size'][0]}x{res['size'][1]}, {res['mst_edges']} edges, HPWL={res['hpwl_mm']:.1f} mm)")


def cmd_score_rotation(args: argparse.Namespace) -> None:
    data = dump_board_json(Path(args.pcb))
    net_override = None
    if args.swap_json:
        raw = json.loads(Path(args.swap_json).read_text(encoding="utf-8"))
        net_override = {str(k): str(v) for k, v in raw.items()}
    pair = None
    if args.pair_cross:
        parts = [p.strip() for p in args.pair_cross.split(",")]
        if len(parts) != 2:
            sys.exit("ERROR: --pair-cross must be BUS_A,BUS_B")
        pair = (parts[0], parts[1])
    bus_rules = None
    if args.bus_rule:
        bus_rules = []
        for spec in args.bus_rule:
            if "=" not in spec:
                sys.exit(f"ERROR: invalid --bus-rule '{spec}' (expected SUBSTR=BUS)")
            sub, bus = spec.split("=", 1)
            bus_rules.append((sub, bus))
    angles = [int(a.strip()) for a in args.angles.split(",")] if args.angles else None
    rep = score_rotations(
        data,
        args.ref,
        angles=angles,
        net_override=net_override,
        bus_rules=bus_rules,
        pair_cross=pair,
    )
    if args.json:
        print(json.dumps(rep, indent=2))
        return
    print(f"Rotation score for {rep['ref']} @ ({rep['pos'][0]:.2f}, {rep['pos'][1]:.2f}), current={rep['current_rot_deg']:.0f} deg")
    for row in rep["scores"]:
        pair_s = f"  {pair[0]}x{pair[1]}={row['cross_pair']:2d}" if pair else ""
        mark = "  <-- CURRENT" if row["current"] else ""
        print(
            f"  rot={row['rot_deg']:3d} deg : sum_dist={row['sum_dist_mm']:6.1f}mm  "
            f"opp_pins={row['opposite_side_pins']:2d}  cross_all={row['cross_all']:2d}  "
            f"inter_bus={row['cross_interbus']:2d}{pair_s}{mark}"
        )


def cmd_apply_placement(args: argparse.Namespace) -> None:
    pcb = Path(args.pcb).resolve()
    if not pcb.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb}")
    plan_path = Path(args.file).resolve()
    if not plan_path.is_file():
        sys.exit(f"ERROR: placement JSON not found: {plan_path}")
    raw = json.loads(plan_path.read_text(encoding="utf-8"))
    placements = raw.get("placements", raw) if isinstance(raw, dict) else None
    if not isinstance(placements, dict) or not placements:
        sys.exit("ERROR: placement JSON must map ref -> [x, y, rot]")

    net_swaps = None
    if args.net_swap_json:
        ns_path = Path(args.net_swap_json).resolve()
        if not ns_path.is_file():
            sys.exit(f"ERROR: net-swap JSON not found: {ns_path}")
        net_swaps = json.loads(ns_path.read_text(encoding="utf-8"))

    move_ra = None
    if args.move_rule_areas:
        parts = [p.strip() for p in args.move_rule_areas.split(",")]
        if len(parts) != 2:
            sys.exit("ERROR: --move-rule-areas must be dx,dy")
        move_ra = (float(parts[0]), float(parts[1]))

    keep_silk = [s.strip() for s in args.prune_silk_keep.split(",") if s.strip()] if args.prune_silk_keep is not None else None
    out_path = str(Path(args.out).resolve()) if args.out else str(pcb)

    script = f"""
import json, pcbnew

board = pcbnew.LoadBoard({str(pcb)!r})
placements = {placements!r}
net_swaps = {net_swaps!r}
strict_all = {bool(args.strict_all)!r}
strip_tracks = {bool(args.strip_tracks)!r}
strip_outer_zones = {bool(args.strip_outer_zones)!r}
move_ra = {move_ra!r}
keep_silk = {keep_silk!r}
out_path = {out_path!r}

fps = {{fp.GetReference(): fp for fp in board.GetFootprints()}}
unknown = sorted(set(placements) - set(fps))
if unknown:
    raise SystemExit(f"ERROR: unknown footprint(s) in placement JSON: {{unknown}}")
if strict_all:
    missing = sorted(set(fps) - set(placements))
    if missing:
        raise SystemExit(f"ERROR: missing footprint(s) from placement JSON: {{missing}}")

removed_tracks = 0
if strip_tracks:
    tracks = list(board.GetTracks())
    for t in tracks:
        board.Remove(t)
    removed_tracks = len(tracks)

removed_zones = 0
kept_zones = 0
moved_ra = 0
for z in list(board.Zones()):
    if z.GetIsRuleArea():
        if move_ra is not None:
            z.Move(pcbnew.VECTOR2I(pcbnew.FromMM(move_ra[0]), pcbnew.FromMM(move_ra[1])))
            moved_ra += 1
        kept_zones += 1
        continue
    ls = z.GetLayerSet()
    if strip_outer_zones and not (ls.Contains(pcbnew.In1_Cu) or ls.Contains(pcbnew.In2_Cu)):
        board.Remove(z)
        removed_zones += 1
    else:
        kept_zones += 1

swapped_pads = 0
if net_swaps:
    existing_nets = {{}}
    for fp in fps.values():
        for p in fp.Pads():
            nm = p.GetNetname()
            if nm:
                existing_nets[nm] = p.GetNet()
    def _net_obj(name):
        if name in existing_nets:
            return existing_nets[name]
        ni = pcbnew.NETINFO_ITEM(board, name)
        board.Add(ni)
        existing_nets[name] = ni
        return ni
    val_map = net_swaps.get("__value__", {{}})
    for ref, val in val_map.items():
        if ref not in fps:
            raise SystemExit(f"ERROR: unknown ref in __value__: {{ref}}")
        fps[ref].SetValue(str(val))
    for ref, pmap in net_swaps.items():
        if ref == "__value__":
            continue
        if ref not in fps:
            raise SystemExit(f"ERROR: unknown ref in net-swap JSON: {{ref}}")
        for p in fps[ref].Pads():
            pn = p.GetNumber()
            if pn in pmap:
                target = str(pmap[pn])
                p.SetNet(_net_obj(target))
                if p.GetNetname() != target:
                    raise SystemExit(f"ERROR: {{ref}}.{{pn}} net mismatch: {{p.GetNetname()}} != {{target}}")
                swapped_pads += 1

moved = 0
for ref, spec in placements.items():
    x, y, rot = spec
    fp = fps[ref]
    fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(float(x)), pcbnew.FromMM(float(y))))
    fp.SetOrientationDegrees(float(rot))
    moved += 1

removed_silk = 0
if keep_silk is not None:
    for d in list(board.GetDrawings()):
        if hasattr(d, "GetText") and d.GetLayer() == pcbnew.F_SilkS:
            if not any(k in d.GetText() for k in keep_silk):
                board.Remove(d)
                removed_silk += 1

pcbnew.SaveBoard(out_path, board)
print("__JSON_START__")
print(json.dumps({{
    "out": out_path,
    "moved": moved,
    "removed_tracks": removed_tracks,
    "removed_zones": removed_zones,
    "kept_zones": kept_zones,
    "moved_rule_areas": moved_ra,
    "swapped_pads": swapped_pads,
    "removed_silk": removed_silk,
}}))
"""
    res = _run_kicad_json(script)
    print(
        f"Applied placement to {res['out']}: moved={res['moved']}, "
        f"tracks_rm={res['removed_tracks']}, zones_rm={res['removed_zones']}/kept={res['kept_zones']}, "
        f"ra_moved={res['moved_rule_areas']}, pads_swapped={res['swapped_pads']}, silk_rm={res['removed_silk']}"
    )


def _find_project_dir(path: Path) -> Path:
    cur = path.resolve().parent
    if path.suffix == ".kicad_pcb":
        return cur
    for anc in (cur, *cur.parents):
        if any(anc.glob("*.kicad_pro")):
            return anc
    return cur


def _load_dfm_checks():
    audit_scripts = Path(__file__).resolve().parents[2] / "auditing-pcb-design" / "scripts"
    if str(audit_scripts) not in sys.path:
        sys.path.insert(0, str(audit_scripts))
    import dfm_checks

    return dfm_checks


def _sexpr_spans(text: str, tag: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    needle = f"({tag}"
    i, n = 0, len(text)
    while i < n:
        idx = text.find(needle, i)
        if idx < 0:
            break
        after = idx + len(needle)
        if after < n and text[after] not in (" ", "\t", "\r", "\n"):
            i = after
            continue
        depth, in_str, esc, j = 0, False, False, idx
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        spans.append((idx, j + 1))
                        break
            j += 1
        i = j + 1
    return spans


def _parse_kv_floats(specs: list[str] | None) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    for raw in specs or []:
        if "=" not in raw:
            sys.exit(f"ERROR: expected SUBSTR=VALUE, got {raw!r}")
        key, val = raw.split("=", 1)
        out.append((key, float(val)))
    return out


def _fmt_num(val: float) -> str:
    txt = f"{val:.4f}".rstrip("0").rstrip(".")
    return "0" if txt in ("", "-0") else txt


def fix_model_scales_text(
    text: str,
    ref_filter: str | None = None,
    z_offsets: list[tuple[str, float]] | None = None,
) -> tuple[str, list[dict[str, Any]], dict[str, int]]:
    import re

    offsets = z_offsets or []
    changes: list[dict[str, Any]] = []
    offset_hits: dict[str, int] = {k: 0 for k, _ in offsets}
    fp_spans = _sexpr_spans(text, "footprint")
    if not fp_spans:
        return text, changes, offset_hits

    scale_re = re.compile(r'(\(scale\s+\(xyz\s+)([-\d.E+]+)(\s+)([-\d.E+]+)(\s+)([-\d.E+]+)(\s*\)\s*\))')
    offset_re = re.compile(r'(\(offset\s+\(xyz\s+[-\d.E+]+\s+[-\d.E+]+\s+)([-\d.E+]+)(\s*\)\s*\))')

    out_parts: list[str] = []
    cursor = 0
    for f0, f1 in fp_spans:
        fp_blk = text[f0:f1]
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', fp_blk)
        ref = rm.group(1) if rm else "?"
        if ref_filter and ref != ref_filter:
            continue
        m_spans = _sexpr_spans(fp_blk, "model")
        if not m_spans:
            continue
        fp_parts: list[str] = []
        fp_cur = 0
        fp_changed = False
        for m0, m1 in m_spans:
            mblk = fp_blk[m0:m1]
            mm = re.match(r'\(model\s+"([^"]+)"', mblk)
            if not mm:
                continue
            model_path = mm.group(1)
            new_mblk = mblk
            rec: dict[str, Any] = {"ref": ref, "model": model_path}

            sm = scale_re.search(new_mblk)
            if sm:
                sc = [float(sm.group(2)), float(sm.group(4)), float(sm.group(6))]
                if any(abs(v - 1.0) > 1e-4 for v in sc):
                    new_mblk = (
                        new_mblk[: sm.start()]
                        + f"{sm.group(1)}1{sm.group(3)}1{sm.group(5)}1{sm.group(7)}"
                        + new_mblk[sm.end() :]
                    )
                    rec["old_scale"] = sc
                    rec["new_scale"] = [1.0, 1.0, 1.0]

            for substr, target_z in offsets:
                if substr in model_path:
                    om = offset_re.search(new_mblk)
                    if not om:
                        raise ValueError(f"Model {model_path!r} in {ref} has no (offset (xyz ...)) block")
                    old_z = float(om.group(2))
                    if abs(old_z - target_z) > 1e-4:
                        new_mblk = (
                            new_mblk[: om.start()]
                            + f"{om.group(1)}{_fmt_num(target_z)}{om.group(3)}"
                            + new_mblk[om.end() :]
                        )
                        rec["old_z"] = old_z
                        rec["new_z"] = target_z
                    offset_hits[substr] += 1

            if new_mblk != mblk:
                fp_parts.append(fp_blk[fp_cur:m0])
                fp_parts.append(new_mblk)
                fp_cur = m1
                fp_changed = True
                changes.append(rec)

        if fp_changed:
            fp_parts.append(fp_blk[fp_cur:])
            out_parts.append(text[cursor:f0])
            out_parts.append("".join(fp_parts))
            cursor = f1

    out_parts.append(text[cursor:])
    return "".join(out_parts), changes, offset_hits


def cmd_check_models(args: argparse.Namespace) -> None:
    target = args.target.resolve()
    if not target.is_file():
        sys.exit(f"ERROR: file not found: {target}")
    dfm = _load_dfm_checks()
    proj_dir = _find_project_dir(target)
    text = target.read_text(encoding="utf-8", errors="ignore")
    rep = dfm.check_3d_models(proj_dir / target.name, text)
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(
            f"3D Models ({target.name}): ok={rep['ok']} unverified={rep['unverified']} "
            f"missing={len(rep['missing'])} broken={len(rep['broken'])} scaled={len(rep['scaled'])}"
        )
        for ref in rep["missing"]:
            print(f"  MISSING: {ref}")
        for item in rep["broken"]:
            print(f"  BROKEN : {item['ref']} {item['model']}")
        for item in rep["scaled"]:
            print(f"  SCALED : {item['ref']} {item['model']} scale={item['scale']}")
    if args.fail_on_scaled and rep["scaled"]:
        sys.exit(1)
    if args.fail_on_issues and (rep["missing"] or rep["broken"] or rep["scaled"]):
        sys.exit(1)


def cmd_fix_model_scales(args: argparse.Namespace) -> None:
    target = args.target.resolve()
    if not target.is_file():
        sys.exit(f"ERROR: file not found: {target}")
    offsets = _parse_kv_floats(args.z_offset)
    text = target.read_text(encoding="utf-8")
    new_text, changes, offset_hits = fix_model_scales_text(text, ref_filter=args.ref, z_offsets=offsets)
    for substr, cnt in offset_hits.items():
        if args.strict_offsets and cnt == 0:
            sys.exit(f"ERROR: --z-offset pattern {substr!r} matched 0 models in {target}")
    if new_text != text:
        out_path = args.out.resolve() if args.out else target
        out_path.write_text(new_text, encoding="utf-8")
    rep = {"file": str(target), "changed": len(changes), "changes": changes, "offset_hits": offset_hits}
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(f"Model Scale Fix ({target.name}): {len(changes)} model(s) updated")
        for c in changes:
            parts = []
            if "old_scale" in c:
                parts.append(f"scale {c['old_scale']} -> [1, 1, 1]")
            if "old_z" in c:
                parts.append(f"z {c['old_z']} -> {c['new_z']}")
            print(f"  {c['ref']} {c['model']}: {', '.join(parts)}")
        for substr, cnt in offset_hits.items():
            print(f"  offset-match {substr!r}: {cnt}")


def cmd_diff_erc(args: argparse.Namespace) -> None:
    rep = diff_erc_reports(Path(args.baseline), Path(args.candidate))
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(f"Baseline ERC : {rep['baseline_total']} {rep['baseline_by_severity']}")
        print(f"Candidate ERC: {rep['new_total']} {rep['new_by_severity']}")
        print(f"Added ({len(rep['added'])}):")
        for v in rep["added"]:
            print(f"  + [{v['severity']}] {v['type']}: {v['description']}")
        print(f"Removed ({len(rep['removed'])}):")
        for v in rep["removed"]:
            print(f"  - [{v['severity']}] {v['type']}: {v['description']}")
    if args.fail_on_added and rep["added"]:
        sys.exit(1)
    if args.fail_on_error and rep["new_by_severity"].get("error", 0) > 0:
        sys.exit(1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Placement, ratsnest, rotation-scoring, and ERC-diff tools.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    ib = sub.add_parser("inspect-board", help="Compact summary of Edge.Cuts, footprints, tracks, zones, and holes")
    ib.add_argument("pcb", type=Path)
    ib.add_argument("--json", action="store_true")

    cp = sub.add_parser("check-placement", help="Check overlaps, bounds, holes, tight gaps, DFM access, R_max, HPWL")
    cp.add_argument("pcb", type=Path)
    cp.add_argument("--min-gap", type=float, default=1.0)
    cp.add_argument("--edge-margin", type=float, default=0.5)
    cp.add_argument("--hole-margin", type=float, default=5.0)
    cp.add_argument("--smd-edge-mm", type=float, default=5.0)
    cp.add_argument("--fid-edge-mm", type=float, default=5.0)
    cp.add_argument("--conn-stress-mm", type=float, default=3.0)
    cp.add_argument("--switcher-clear-mm", type=float, default=8.0)
    cp.add_argument("--hole", action="append", help="Override/add hole as [TAG,]x,y[,r]")
    cp.add_argument("--override-bbox", action="append", help="REF=dx0,dy0,dx1,dy1 offset from footprint origin")
    cp.add_argument("--tall", default=None, help="Comma-separated tall/header refs")
    cp.add_argument("--ics", default=None, help="Comma-separated fine-pitch IC refs")
    cp.add_argument("--ic", default=None, help="Reference IC for decoupling distance check")
    cp.add_argument("--caps", default=None, help="Comma-separated decoupling cap refs for --ic")
    cp.add_argument("--moves", type=Path, default=None, help="Dry-run JSON mapping ref -> [x, y, rot] and print delta vs baseline")
    cp.add_argument("--from-json", type=Path, default=None, help="Reuse a saved board dump JSON instead of loading pcbnew")
    cp.add_argument("--fail-on-overlap", action="store_true")
    cp.add_argument("--json", action="store_true")

    rr = sub.add_parser("render-ratsnest", help="Render color-coded MST ratsnest PNG via PIL (no matplotlib)")
    rr.add_argument("pcb", type=Path)
    rr.add_argument("--out", type=Path, required=True)
    rr.add_argument("--from-json", type=Path, default=None, help="Reuse a saved board dump JSON instead of loading pcbnew")
    rr.add_argument("--json-out", type=Path, default=None, help="Also save the board dump JSON")
    rr.add_argument("--title", default=None)
    rr.add_argument("--scale", type=float, default=18.0)
    rr.add_argument("--override-bbox", action="append", help="REF=dx0,dy0,dx1,dy1 offset from footprint origin")
    rr.add_argument("--note", action="append", help="Extra status line(s) for the right-hand panel")
    rr.add_argument("--include-power", action="store_true")

    sr = sub.add_parser("score-rotation", help="Score 0..315 deg IC rotations by distance and crossings")
    sr.add_argument("pcb", type=Path)
    sr.add_argument("--ref", required=True, help="IC reference designator (e.g. U2)")
    sr.add_argument("--angles", default=None, help="Comma-separated angles (default: 0,45,...,315)")
    sr.add_argument("--swap-json", type=Path, default=None, help="Optional JSON mapping pad_num -> net_name")
    sr.add_argument("--bus-rule", action="append", help="SUBSTR=BUS classification rule (repeatable)")
    sr.add_argument("--pair-cross", default=None, help="BUS_A,BUS_B to report pairwise crossing count")
    sr.add_argument("--json", action="store_true")

    ap = sub.add_parser("apply-placement", help="Bulk move/rotate footprints from JSON via headless pcbnew")
    ap.add_argument("pcb", type=Path)
    ap.add_argument("--file", type=Path, required=True, help="JSON mapping ref -> [x, y, rot]")
    ap.add_argument("--out", type=Path, default=None, help="Write to a preview file instead of overwriting input")
    ap.add_argument("--strict-all", action="store_true", help="Fail if any board footprint is omitted from JSON")
    ap.add_argument("--strip-tracks", action="store_true", help="Remove all existing tracks and vias")
    ap.add_argument("--strip-outer-zones", action="store_true", help="Remove F.Cu/B.Cu zones, keep In1/In2 & rule areas")
    ap.add_argument("--move-rule-areas", default=None, help="Shift rule-area keepouts by dx,dy mm")
    ap.add_argument("--prune-silk-keep", default=None, help="Remove F.SilkS texts not matching comma-separated substrings")
    ap.add_argument("--net-swap-json", type=Path, default=None, help="JSON mapping ref -> {pad_num: net} (plus __value__)")

    de = sub.add_parser("diff-erc", help="Diff two kicad-cli sch erc JSON reports (added/removed violations)")
    de.add_argument("baseline", type=Path)
    de.add_argument("candidate", type=Path)
    de.add_argument("--fail-on-added", action="store_true")
    de.add_argument("--fail-on-error", action="store_true")
    de.add_argument("--json", action="store_true")

    cm = sub.add_parser("check-models", help="Check missing, broken, and non-unity scaled 3D models in .kicad_pcb/.kicad_mod")
    cm.add_argument("target", type=Path)
    cm.add_argument("--fail-on-scaled", action="store_true")
    cm.add_argument("--fail-on-issues", action="store_true")
    cm.add_argument("--json", action="store_true")

    fm = sub.add_parser("fix-model-scales", help="Reset non-unity 3D model scales to 1,1,1 and optionally update Z offsets")
    fm.add_argument("target", type=Path)
    fm.add_argument("--ref", default=None, help="Limit edits to one footprint reference (e.g. U1)")
    fm.add_argument("--z-offset", action="append", help="Set offset Z as MODEL_SUBSTR=Z_MM (repeatable)")
    fm.add_argument("--strict-offsets", action="store_true", help="Fail if any --z-offset pattern matches 0 models")
    fm.add_argument("--out", type=Path, default=None, help="Write to another file instead of editing in place")
    fm.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    {
        "inspect-board": cmd_inspect_board,
        "check-placement": cmd_check_placement,
        "render-ratsnest": cmd_render_ratsnest,
        "score-rotation": cmd_score_rotation,
        "apply-placement": cmd_apply_placement,
        "diff-erc": cmd_diff_erc,
        "check-models": cmd_check_models,
        "fix-model-scales": cmd_fix_model_scales,
    }[args.cmd](args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
