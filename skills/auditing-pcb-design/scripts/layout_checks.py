"""Modular KiCad 10 PCB copper layout, SI/PI, & trace-shape quality checks."""

from __future__ import annotations

import fnmatch
import json
import math
import re
from collections import defaultdict
from pathlib import Path

try:
    from shapely.geometry import LineString, MultiPoint, Point, Polygon
    from shapely.ops import unary_union
    from shapely.validation import make_valid
    _HAS_SHAPELY = True
except ImportError:
    _HAS_SHAPELY = False

_POWER_POLY_PATTERNS = ("12 V", "12V", "VBAT", "SYS_LOAD", "5 V", "5V", "-SW)", "J5-Pin_1", "OUT1", "OUT2")
_HIGH_SPEED_TOKENS = ("DP", "DN", "D+", "D-", "SCK", "MISO", "MOSI", "SWCLK", "SWDIO", "CLK")


def extract_sexpr_blocks(text: str, tag: str) -> list[str]:
    """Extract balanced S-expression blocks starting with `(tag `."""
    blocks: list[str] = []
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
                        blocks.append(text[idx : j + 1])
                        break
            j += 1
        i = j + 1
    return blocks


def _pad_abs_xy(fp_x: float, fp_y: float, fp_rot_deg: float, px: float, py: float) -> tuple[float, float]:
    rad = math.radians(-fp_rot_deg)
    rx = px * math.cos(rad) - py * math.sin(rad)
    ry = px * math.sin(rad) + py * math.cos(rad)
    return fp_x + rx, fp_y + ry


def _shoelace_area(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    area = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


def _edge_cuts_area(text: str) -> float:
    xs: list[float] = []
    ys: list[float] = []
    for tag in ("gr_rect", "gr_line", "gr_arc"):
        for blk in extract_sexpr_blocks(text, tag):
            if '"Edge.Cuts"' not in blk:
                continue
            for m in re.finditer(r"\((?:start|end|mid)\s+([-\d.]+)\s+([-\d.]+)\)", blk):
                xs.append(float(m.group(1)))
                ys.append(float(m.group(2)))
    if not xs or not ys:
        return 0.0
    return max(0.0, (max(xs) - min(xs)) * (max(ys) - min(ys)))


def parse_pcb_geometry(pcb_path: Path) -> dict:
    """Parse segments, vias, SMD pads, zones (with filled area), outline area, and teardrops."""
    text = pcb_path.read_text(encoding="utf-8", errors="ignore")
    segments: list[dict] = []
    for blk in extract_sexpr_blocks(text, "segment"):
        s = re.search(r"\(start\s+([-\d.]+)\s+([-\d.]+)\)", blk)
        e = re.search(r"\(end\s+([-\d.]+)\s+([-\d.]+)\)", blk)
        w = re.search(r"\(width\s+([-\d.]+)\)", blk)
        lay = re.search(r'\(layer\s+"([^"]+)"\)', blk)
        net = re.search(r'\(net\s+(?:\d+\s+)?"([^"]*)"\)', blk)
        if s and e and w and lay:
            segments.append({
                "x1": float(s.group(1)), "y1": float(s.group(2)),
                "x2": float(e.group(1)), "y2": float(e.group(2)),
                "width": float(w.group(1)),
                "layer": lay.group(1),
                "net": net.group(1) if net else "",
            })

    vias: list[dict] = []
    for blk in extract_sexpr_blocks(text, "via"):
        at = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)\)", blk)
        sz = re.search(r"\(size\s+([-\d.]+)\)", blk)
        dr = re.search(r"\(drill\s+([-\d.]+)\)", blk)
        net = re.search(r'\(net\s+(?:\d+\s+)?"([^"]*)"\)', blk)
        if at:
            vias.append({
                "x": float(at.group(1)), "y": float(at.group(2)),
                "size": float(sz.group(1)) if sz else 0.0,
                "drill": float(dr.group(1)) if dr else 0.0,
                "net": net.group(1) if net else "",
            })

    smd_pads: list[dict] = []
    all_pads: list[dict] = []
    for fp_blk in extract_sexpr_blocks(text, "footprint"):
        at_m = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)", fp_blk)
        ref_m = re.search(r'\(property\s+"Reference"\s+"([^"]*)"', fp_blk)
        val_m = re.search(r'\(property\s+"Value"\s+"([^"]*)"', fp_blk)
        if not at_m:
            continue
        fx, fy = float(at_m.group(1)), float(at_m.group(2))
        frot = float(at_m.group(3) or 0.0)
        ref = ref_m.group(1) if ref_m else ""
        fp_val = val_m.group(1) if val_m else ""
        for pad_blk in extract_sexpr_blocks(fp_blk, "pad"):
            kind_m = re.match(r'\(pad\s+"([^"]*)"\s+(smd|thru_hole|connect)\b', pad_blk)
            if not kind_m:
                continue
            p_at = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)", pad_blk)
            p_sz = re.search(r"\(size\s+([-\d.]+)\s+([-\d.]+)\)", pad_blk)
            p_net = re.search(r'\(net\s+(?:\d+\s+)?"([^"]*)"\)', pad_blk)
            if p_at:
                ax, ay = _pad_abs_xy(fx, fy, frot, float(p_at.group(1)), float(p_at.group(2)))
                pad_rec = {
                    "ref": ref,
                    "value": fp_val,
                    "pad": kind_m.group(1),
                    "kind": kind_m.group(2),
                    "x": ax, "y": ay,
                    "w": float(p_sz.group(1)) if p_sz else 0.0,
                    "h": float(p_sz.group(2)) if p_sz else 0.0,
                    "rot": float(p_at.group(3) or frot),
                    "net": p_net.group(1) if p_net else "",
                }
                all_pads.append(pad_rec)
                if kind_m.group(2) == "smd":
                    smd_pads.append(pad_rec)

    zones: list[dict] = []
    for z_blk in extract_sexpr_blocks(text, "zone"):
        if "(teardrop" in z_blk[:250] or "(keepout" in z_blk[:450]:
            continue
        net_m = re.search(r'\((?:net_name|net)\s+(?:\d+\s+)?"([^"]*)"\)', z_blk)
        lay_m = re.search(r'\(layer\s+"([^"]*)"\)', z_blk)
        lays_m = re.search(r'\(layers\s+([^)]+)\)', z_blk)
        layers = [lay_m.group(1)] if lay_m else (re.findall(r'"([^"]+)"', lays_m.group(1)) if lays_m else [])
        filled_area: dict[str, float] = defaultdict(float)
        filled_polys: dict[str, list[list[tuple[float, float]]]] = defaultdict(list)
        for fp_blk in extract_sexpr_blocks(z_blk, "filled_polygon"):
            fp_lay = re.search(r'\(layer\s+"([^"]*)"\)', fp_blk)
            pts_blk = extract_sexpr_blocks(fp_blk, "pts")
            if fp_lay and pts_blk:
                pts = [(float(m.group(1)), float(m.group(2))) for m in re.finditer(r"\(xy\s+([-\d.]+)\s+([-\d.]+)\)", pts_blk[0])]
                filled_area[fp_lay.group(1)] += _shoelace_area(pts)
                if len(pts) >= 3:
                    filled_polys[fp_lay.group(1)].append(pts)
        zones.append({
            "net": net_m.group(1) if net_m else "",
            "layers": layers,
            "filled_area_mm2": dict(filled_area),
            "filled_polys": dict(filled_polys),
        })

    return {
        "segments": segments,
        "vias": vias,
        "smd_pads": smd_pads,
        "all_pads": all_pads,
        "zones": zones,
        "teardrop_count": check_teardrops(text),
        "outline_area_mm2": _edge_cuts_area(text),
    }


def _at_pad_or_via(x: float, y: float, vias: list[dict] | None, pads: list[dict] | None, tol_mm: float) -> bool:
    """True when a copper joint sits on a via or pad, where the round/flat pad merges the wedge."""
    for via in vias or []:
        if math.hypot(via["x"] - x, via["y"] - y) <= tol_mm + float(via.get("size", 0.0)) / 2.0:
            return True
    for pad in pads or []:
        if math.hypot(pad["x"] - x, pad["y"] - y) <= tol_mm:
            return True
    return False


def _joints(segments: list[dict], min_len_mm: float = 0.05) -> dict[tuple[str, str, int, int], list[tuple[float, float, float]]]:
    """Map each same-net/same-layer vertex to the outgoing vectors and widths that meet there."""
    adj: dict[tuple[str, str, int, int], list[tuple[float, float, float]]] = defaultdict(list)
    for s in segments:
        dx, dy = s["x2"] - s["x1"], s["y2"] - s["y1"]
        if math.hypot(dx, dy) < min_len_mm:
            continue
        k1 = (s["net"], s["layer"], round(s["x1"] * 1000), round(s["y1"] * 1000))
        k2 = (s["net"], s["layer"], round(s["x2"] * 1000), round(s["y2"] * 1000))
        adj[k1].append((dx, dy, s["width"]))
        adj[k2].append((-dx, -dy, s["width"]))
    return adj


def _find_joint_angle_hits(
    segments: list[dict],
    vias: list[dict] | None,
    pads: list[dict] | None,
    min_deg: float,
    max_deg: float,
    min_width_mm: float = 0.0,
    exclude_pad_via_mm: float = 0.35,
    dedupe: bool = False,
    exempt_t_junctions: bool = False,
) -> list[dict]:
    """Shared joint-angle detector used by both acute-angle and right-angle checks."""
    adj = _joints(segments)
    hits_list: list[dict] = []
    hits_map: dict[tuple[str, str, int, int], dict] = {}
    for (net, layer, kx, ky), vecs in adj.items():
        if len(vecs) < 2:
            continue
        if exempt_t_junctions and len(vecs) >= 3:
            is_branch = False
            for a in range(len(vecs)):
                for b in range(a + 1, len(vecs)):
                    la, lb = math.hypot(vecs[a][0], vecs[a][1]), math.hypot(vecs[b][0], vecs[b][1])
                    if la > 0 and lb > 0:
                        c = (vecs[a][0] * vecs[b][0] + vecs[a][1] * vecs[b][1]) / (la * lb)
                        if math.degrees(math.acos(max(-1.0, min(1.0, c)))) >= 175.0:
                            is_branch = True
                            break
                if is_branch:
                    break
            if not is_branch and len(vecs) == 3:
                angles = sorted(math.degrees(math.atan2(v[1], v[0])) % 360.0 for v in vecs)
                gaps = [
                    angles[1] - angles[0],
                    angles[2] - angles[1],
                    360.0 - (angles[2] - angles[0]),
                ]
                if min(gaps) >= 85.0:
                    is_branch = True
            if is_branch:
                continue
        for i in range(len(vecs)):
            for j in range(i + 1, len(vecs)):
                ux, uy, uw = vecs[i]
                vx, vy, vw = vecs[j]
                lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
                if lu == 0 or lv == 0:
                    continue
                deg = math.degrees(math.acos(max(-1.0, min(1.0, (ux * vx + uy * vy) / (lu * lv)))))
                if not (min_deg <= deg < max_deg) or max(uw, vw) < min_width_mm:
                    continue
                if (vias or pads) and _at_pad_or_via(kx / 1000.0, ky / 1000.0, vias, pads, exclude_pad_via_mm):
                    continue
                rec = {"net": net, "layer": layer, "x": kx / 1000.0, "y": ky / 1000.0, "angle_deg": round(deg, 1)}
                if dedupe:
                    key = (net, layer, kx, ky)
                    if key not in hits_map:
                        rec["widths_mm"] = sorted({round(uw, 3), round(vw, 3)})
                        hits_map[key] = rec
                else:
                    hits_list.append(rec)
    return list(hits_map.values()) if dedupe else hits_list


def check_acute_angles(
    segments: list[dict],
    min_deg: float = 85.0,
    min_nonzero_deg: float = 1.0,
    vias: list[dict] | None = None,
    pads: list[dict] | None = None,
    exclude_pad_via_mm: float = 0.35,
) -> list[dict]:
    """Flag same-net, same-layer connected segments forming true acute acid-trap angles (1 <= deg < min_deg).

    Joints that land on a via or pad are skipped: the pad annulus merges the copper, so there is
    no free-standing wedge for etchant to trap. Pass ``vias=[]``/``pads=[]`` to disable the filter.
    """
    return _find_joint_angle_hits(segments, vias, pads, min_nonzero_deg, min_deg, 0.0, exclude_pad_via_mm, dedupe=False)


def check_right_angles(
    segments: list[dict],
    vias: list[dict] | None = None,
    pads: list[dict] | None = None,
    min_width_mm: float = 0.0,
    tol_deg: float = 5.0,
    exclude_pad_via_mm: float = 0.35,
) -> list[dict]:
    """Flag ~90 deg joints on bare-copper traces (>= min_width_mm).

    90 deg is manufacturable (unlike an acute wedge) so this is a style/SI/current-crowding finding,
    not a DRC error. Pad/via joints are skipped because fanout corners there are unavoidable.
    """
    return _find_joint_angle_hits(
        segments,
        vias,
        pads,
        90.0 - tol_deg,
        90.0 + tol_deg + 1e-9,
        min_width_mm,
        exclude_pad_via_mm,
        dedupe=True,
        exempt_t_junctions=True,
    )


def check_non_octilinear(segments: list[dict], tol_deg: float = 2.5, min_len_mm: float = 0.5) -> list[dict]:
    """Flag segments longer than min_len_mm that deviate from 0/45/90/135 deg by > tol_deg."""
    hits: list[dict] = []
    for s in segments:
        dx, dy = s["x2"] - s["x1"], s["y2"] - s["y1"]
        length = math.hypot(dx, dy)
        if length < min_len_mm:
            continue
        ang = abs(math.degrees(math.atan2(dy, dx))) % 45.0
        dev = min(ang, 45.0 - ang)
        if dev > tol_deg:
            hits.append({"net": s["net"], "layer": s["layer"], "x": s["x1"], "y": s["y1"], "len_mm": round(length, 2), "dev_deg": round(dev, 1)})
    return hits


def _outer_dielectric_mm(pcb_text: str) -> float | None:
    """Extract outer prepreg/dielectric thickness (dielectric 1) in mm from a KiCad stackup block."""
    m = re.search(r'\(layer\s+"dielectric\s+1".*?\(thickness\s+([-\d.]+)\)', pcb_text, re.S)
    if not m:
        return None
    val = float(m.group(1))
    return val if val > 0 else None


def check_diff_pairs(
    segments: list[dict],
    vias: list[dict],
    pads: list[dict] | None = None,
    non_hs_nets: set[str] | None = None,
    dielectric_h_mm: float | None = None,
) -> list[dict]:
    """Pair *DP*/*DN* and *D+*/*D-* nets and report skew, symmetry, intruders, and 2W/2H geometry (Sec. 3.5.7)."""
    nets = {s["net"] for s in segments if s["net"]}
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for n in sorted(nets):
        if n in seen:
            continue
        cand = n.replace("DP", "DN") if "DP" in n else (n.replace("D+", "D-") if "D+" in n else None)
        if cand and cand != n and cand in nets:
            pairs.append((n, cand))
            seen.update((n, cand))

    def stats(net: str) -> tuple[float, int, list[str], list[dict]]:
        segs = [s for s in segments if s["net"] == net]
        length = sum(math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"]) for s in segs)
        vc = sum(1 for v in vias if v["net"] == net)
        lays = sorted({s["layer"] for s in segs})
        return round(length, 2), vc, lays, segs

    def scan_parallel(
        pos_net: str, neg_net: str, psegs: list[dict], nsegs: list[dict]
    ) -> tuple[list[dict], float | None, bool]:
        cands: list[dict] = []
        for v in vias:
            if v.get("net") not in (pos_net, neg_net):
                cands.append({"kind": "via", "net": v.get("net", ""), "x": v["x"], "y": v["y"]})
        for pd in pads or []:
            if pd.get("net") not in (pos_net, neg_net):
                cands.append({"kind": f"pad:{pd.get('ref', '')}.{pd.get('pad', '')}", "net": pd.get("net", ""), "x": pd["x"], "y": pd["y"]})
        hits: list[dict] = []
        seen_hit: set[tuple[str, float, float]] = set()
        max_gap: float | None = None
        gap_exceeds = False
        for sp in psegs:
            dxp, dyp = sp["x2"] - sp["x1"], sp["y2"] - sp["y1"]
            lp = math.hypot(dxp, dyp)
            if lp < 0.2:
                continue
            ux, uy = dxp / lp, dyp / lp
            wp = float(sp.get("width", 0.0))
            for sn in nsegs:
                if sn["layer"] != sp["layer"]:
                    continue
                dxn, dyn = sn["x2"] - sn["x1"], sn["y2"] - sn["y1"]
                ln = math.hypot(dxn, dyn)
                if ln < 0.2:
                    continue
                if abs((dxp * dxn + dyp * dyn) / (lp * ln)) < 0.95:
                    continue
                d_n = (sn["x1"] - sp["x1"]) * (-uy) + (sn["y1"] - sp["y1"]) * ux
                if not (0.2 <= abs(d_n) <= 2.5):
                    continue
                t0_n = (sn["x1"] - sp["x1"]) * ux + (sn["y1"] - sp["y1"]) * uy
                t1_n = (sn["x2"] - sp["x1"]) * ux + (sn["y2"] - sp["y1"]) * uy
                ov0, ov1 = max(0.0, min(t0_n, t1_n)), min(lp, max(t0_n, t1_n))
                if ov1 - ov0 < 0.2:
                    continue
                wn = float(sn.get("width", 0.0))
                edge_gap = max(0.0, abs(d_n) - 0.5 * (wp + wn))
                avg_w = 0.5 * (wp + wn)
                if max_gap is None or edge_gap > max_gap:
                    max_gap = edge_gap
                if avg_w > 0 and edge_gap > 2.0 * avg_w + 1e-6:
                    gap_exceeds = True
                if not cands:
                    continue
                lo_d, hi_d = (0.0, d_n) if d_n > 0 else (d_n, 0.0)
                for c in cands:
                    tc = (c["x"] - sp["x1"]) * ux + (c["y"] - sp["y1"]) * uy
                    dc = (c["x"] - sp["x1"]) * (-uy) + (c["y"] - sp["y1"]) * ux
                    if ov0 <= tc <= ov1 and lo_d < dc < hi_d:
                        key = (c["kind"], round(c["x"], 2), round(c["y"], 2))
                        if key in seen_hit:
                            continue
                        seen_hit.add(key)
                        hits.append({**c, "x": round(c["x"], 2), "y": round(c["y"], 2)})
        return hits, (round(max_gap, 3) if max_gap is not None else None), gap_exceeds

    out: list[dict] = []
    bc12_nets = non_hs_nets or set()
    for p, n in pairs:
        lp, vp, lay_p, psegs = stats(p)
        ln, vn, lay_n, nsegs = stats(n)
        sig_class = "bc12_detect" if (p in bc12_nets or n in bc12_nets) else "high_speed"
        intruders, max_gap_mm, gap_exceeds_2w = scan_parallel(p, n, psegs, nsegs)
        max_w = max((float(s.get("width", 0.0)) for s in psegs + nsegs), default=0.0)
        width_exceeds_2h = bool(
            dielectric_h_mm is not None and dielectric_h_mm > 0 and max_w > 2.0 * dielectric_h_mm + 1e-6
        )
        out.append({
            "pos_net": p, "neg_net": n,
            "pos_len_mm": lp, "neg_len_mm": ln,
            "skew_mm": round(abs(lp - ln), 2),
            "pos_vias": vp, "neg_vias": vn,
            "pos_layers": lay_p, "neg_layers": lay_n,
            "layer_mismatch": lay_p != lay_n,
            "via_mismatch": vp != vn,
            "intruders": intruders,
            "max_gap_mm": max_gap_mm,
            "max_width_mm": round(max_w, 3),
            "gap_exceeds_2w": gap_exceeds_2w,
            "width_exceeds_2h": width_exceeds_2h,
            "signal_class": sig_class,
        })
    return out


def check_tee_stubs(
    segments: list[dict],
    pads: list[dict] | None = None,
    high_speed_nets: set[str] | None = None,
    max_stub_mm: float = 2.0,
) -> list[dict]:
    """Flag tee-branch stubs > max_stub_mm on high-speed nets (Sec. 7.2.3 & 7.3.1.4)."""
    def snap(x: float, y: float) -> tuple[int, int]:
        return (round(x * 1000), round(y * 1000))

    pad_map: dict[tuple[str, int, int], str] = {}
    for pd in pads or []:
        net = pd.get("net", "")
        if net:
            pad_map[(net, *snap(pd["x"], pd["y"]))] = f"{pd.get('ref', '')}.{pd.get('pad', '')}"

    by_net: dict[str, list[dict]] = defaultdict(list)
    for s in segments:
        net = s.get("net", "")
        if not net:
            continue
        if high_speed_nets is not None and net not in high_speed_nets:
            continue
        by_net[net].append(s)

    hits: list[dict] = []
    for net, segs in sorted(by_net.items()):
        adj: dict[tuple[str, int, int], list[tuple[tuple[str, int, int], float]]] = defaultdict(list)
        for s in segs:
            u = (s["layer"], *snap(s["x1"], s["y1"]))
            v = (s["layer"], *snap(s["x2"], s["y2"]))
            if u == v:
                continue
            length = math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"])
            adj[u].append((v, length))
            adj[v].append((u, length))

        for jnode, nbrs in adj.items():
            if len(nbrs) < 3:
                continue
            branches: list[tuple[float, tuple[str, int, int], bool]] = []
            for nxt, first_len in nbrs:
                prev = jnode
                cur = nxt
                total = first_len
                visited = {jnode, cur}
                while len(adj[cur]) == 2:
                    opts = [(nn, sl) for nn, sl in adj[cur] if nn != prev]
                    if not opts:
                        break
                    nn, sl = opts[0]
                    if nn in visited:
                        break
                    visited.add(nn)
                    total += sl
                    prev, cur = cur, nn
                is_leaf = len(adj[cur]) == 1
                branches.append((total, cur, is_leaf))

            # Top 2 longest branches form the main trunk; remaining leaf branches are tee stubs.
            branches.sort(key=lambda b: b[0], reverse=True)
            for blen, end_node, is_leaf in branches[2:]:
                if is_leaf and blen > max_stub_mm:
                    end_label = pad_map.get((net, end_node[1], end_node[2]), "dangling")
                    hits.append({
                        "net": net,
                        "layer": jnode[0],
                        "x": round(jnode[1] / 1000.0, 2),
                        "y": round(jnode[2] / 1000.0, 2),
                        "stub_len_mm": round(blen, 2),
                        "end": end_label,
                    })
    return hits


def check_via_in_pad(smd_pads: list[dict], vias: list[dict], tol_mm: float = 0.25) -> list[dict]:
    """Flag vias located within tol_mm of an SMD pad center."""
    hits: list[dict] = []
    for v in vias:
        for p in smd_pads:
            d = math.hypot(v["x"] - p["x"], v["y"] - p["y"])
            if d <= tol_mm:
                hits.append({"ref": p["ref"], "pad": p["pad"], "net": v["net"], "x": v["x"], "y": v["y"], "dist_mm": round(d, 3)})
    return hits


def check_power_polygons(zones: list[dict], segments: list[dict], high_power_nets: set[str] | None = None) -> dict:
    """Compare high-current/SW nets that have F.Cu/B.Cu copper polygons vs. trace-only routing."""
    outer_poly_nets = {z["net"] for z in zones if z["net"] and any(l in ("F.Cu", "B.Cu") for l in z["layers"])}
    all_nets = {s["net"] for s in segments if s["net"]} | {z["net"] for z in zones if z["net"]}
    hi_pwr = high_power_nets or set()
    pwr_nets = sorted(n for n in all_nets if any(p in n for p in _POWER_POLY_PATTERNS) or n in hi_pwr)
    return {
        "with_outer_polygon": [n for n in pwr_nets if n in outer_poly_nets],
        "trace_only": [n for n in pwr_nets if n not in outer_poly_nets],
    }


def check_power_pour_bridges(
    zones: list[dict],
    segments: list[dict],
    high_power_nets: set[str] | None = None,
    min_bridge_mm: float = 8.0,
) -> list[dict]:
    """Flag high-power nets with outer copper polygons that still rely on long trace bridges outside any same-net pour."""
    if not _HAS_SHAPELY:
        return []
    unions = _outer_pour_unions(zones)
    hi_pwr = {n for n in (high_power_nets or set()) if n and n.upper() != "GND"}
    if not hi_pwr:
        return []
    hits: list[dict] = []
    for net in sorted(hi_pwr):
        net_layers = [lay for (zn, lay) in unions if zn == net]
        if not net_layers:
            continue
        for lay in ("F.Cu", "B.Cu"):
            poly = unions.get((net, lay))
            outside = []
            for s in segments:
                if s["net"] != net or s["layer"] != lay:
                    continue
                mx, my = (s["x1"] + s["x2"]) / 2.0, (s["y1"] + s["y2"]) / 2.0
                if poly is not None and poly.buffer(0.05).contains(Point(mx, my)):
                    continue
                outside.append(s)
            if not outside:
                continue
            total_len = sum(math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"]) for s in outside)
            if total_len >= min_bridge_mm:
                hits.append({
                    "net": net,
                    "layer": lay,
                    "x": round(outside[0]["x1"], 2),
                    "y": round(outside[0]["y1"], 2),
                    "len_mm": round(total_len, 2),
                    "segments": len(outside),
                })
    return hits


def check_teardrops(pcb_text: str) -> int:
    """Return count of legacy teardrop zones plus KiCad 10 enabled pad/via teardrops."""
    zone_tds = sum(1 for z in extract_sexpr_blocks(pcb_text, "zone") if "(teardrop" in z[:250])
    native_tds = sum(
        1 for td in extract_sexpr_blocks(pcb_text, "teardrops") if re.search(r"\(enabled\s+yes\)", td)
    )
    return zone_tds + native_tds


def check_return_vias(
    segments: list[dict],
    vias: list[dict],
    max_dist_mm: float = 3.0,
    high_speed_nets: set[str] | None = None,
) -> list[dict]:
    """Flag high-speed signal vias (F.Cu <-> B.Cu) lacking a nearby GND return via."""
    hs_set = high_speed_nets or set()

    def _is_hs(net: str) -> bool:
        return bool(net) and net != "GND" and (net in hs_set or any(tok in net.upper() for tok in _HIGH_SPEED_TOKENS))

    gnd_vias = [(v["x"], v["y"]) for v in vias if v["net"] == "GND"]
    hs_layers: dict[str, set[str]] = defaultdict(set)
    for s in segments:
        if _is_hs(s["net"]):
            hs_layers[s["net"]].add(s["layer"])

    missing: list[dict] = []
    for v in vias:
        net = v["net"]
        if not _is_hs(net):
            continue
        if "F.Cu" in hs_layers[net] and "B.Cu" in hs_layers[net]:
            nearest = min((math.hypot(v["x"] - gx, v["y"] - gy) for gx, gy in gnd_vias), default=999.0)
            if nearest > max_dist_mm:
                missing.append({"net": net, "x": v["x"], "y": v["y"], "nearest_gnd_via_mm": round(nearest, 2)})
    return missing


def check_copper_balance(zones: list[dict], segments: list[dict], outline_area_mm2: float) -> dict:
    """Estimate copper % per layer from filled zones + trace areas and flag outer-layer imbalance."""
    if outline_area_mm2 <= 0:
        return {"by_layer_pct": {}, "pour_nets_by_layer": {}, "outer_imbalance_pct": 0.0, "warnings": []}
    area_by_layer: dict[str, float] = defaultdict(float)
    pour_nets: dict[str, set[str]] = defaultdict(set)
    for z in zones:
        znet = z.get("net", "")
        for lay, area in z.get("filled_area_mm2", {}).items():
            area_by_layer[lay] += area
            if znet and area > 0:
                pour_nets[lay].add(znet)
    for s in segments:
        area_by_layer[s["layer"]] += math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"]) * s["width"]

    pct = {lay: round(min(100.0, 100.0 * a / outline_area_mm2), 1) for lay, a in sorted(area_by_layer.items())}
    f_pct = pct.get("F.Cu", 0.0)
    b_pct = pct.get("B.Cu", 0.0)
    imbalance = round(abs(f_pct - b_pct), 1)
    warnings: list[str] = []
    if b_pct < 5.0:
        warnings.append(f"B.Cu copper density is very low ({b_pct}% vs F.Cu {f_pct}%) — consider a stitched B.Cu GND pour for bow/twist & EMI")
    elif imbalance > 25.0:
        warnings.append(f"Outer-layer copper imbalance {imbalance}% (F.Cu {f_pct}% vs B.Cu {b_pct}%)")
    return {
        "by_layer_pct": pct,
        "pour_nets_by_layer": {lay: sorted(ns) for lay, ns in sorted(pour_nets.items())},
        "outer_imbalance_pct": imbalance,
        "warnings": warnings,
    }


def check_fcu_gnd_pour(zones: list[dict], outline_area_mm2: float, min_pct: float = 30.0) -> list[dict]:
    """Flag large F.Cu GND pours on 4-layer boards that already have inner GND planes."""
    if outline_area_mm2 <= 0:
        return []
    has_inner_gnd = any(
        z.get("net") == "GND" and any(lay in ("In1.Cu", "In2.Cu") for lay in z.get("layers", []))
        for z in zones
    )
    if not has_inner_gnd:
        return []
    fcu_gnd_mm2 = sum(
        z.get("filled_area_mm2", {}).get("F.Cu", 0.0)
        for z in zones
        if z.get("net") == "GND" and "F.Cu" in z.get("layers", [])
    )
    pct = round(100.0 * fcu_gnd_mm2 / outline_area_mm2, 1)
    if pct < min_pct:
        return []
    return [{"net": "GND", "layer": "F.Cu", "area_pct": pct}]


def check_bcu_signal_share(segments: list[dict], power_nets: set[str] | None = None, max_bcu_pct: float = 25.0) -> list[dict]:
    """Flag boards where non-power signal traces rely heavily on B.Cu instead of staying cleanly on F.Cu."""
    pwr = power_nets or set()
    f_len = 0.0
    b_len = 0.0
    for s in segments:
        net = s.get("net", "")
        if not net or net in pwr or any(tok in net for tok in _POWER_WIDTH_EXEMPT_TOKENS):
            continue
        seg_len = math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"])
        if s["layer"] == "F.Cu":
            f_len += seg_len
        elif s["layer"] == "B.Cu":
            b_len += seg_len
    total = f_len + b_len
    if total < 50.0:
        return []
    bcu_pct = round(100.0 * b_len / total, 1)
    if bcu_pct <= max_bcu_pct:
        return []
    return [{"bcu_pct": bcu_pct, "bcu_mm": round(b_len, 1), "total_mm": round(total, 1)}]


def check_non_orthogonal_passives(pcb_text: str) -> list[dict]:
    """Flag R*/C*/L* passives rotated off orthogonal 0/90 (or 45 deg when a 45-deg IC exists)."""
    has_45_ic = False
    passives: list[tuple[str, float, float, float]] = []
    for blk in extract_sexpr_blocks(pcb_text, "footprint"):
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        am = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)", blk)
        if not (rm and am):
            continue
        ref = rm.group(1)
        raw_rot = float(am.group(3) or 0.0)
        if re.match(r"^U\d+$", ref):
            r45 = raw_rot % 45.0
            r90 = raw_rot % 90.0
            if min(r45, 45.0 - r45) <= 0.5 and min(r90, 90.0 - r90) > 0.5:
                has_45_ic = True
        elif re.match(r"^[RCL]\d+$", ref):
            passives.append((ref, raw_rot, float(am.group(1)), float(am.group(2))))

    step = 45.0 if has_45_ic else 90.0
    hits: list[dict] = []
    for ref, raw_rot, x, y in passives:
        rem = raw_rot % step
        if min(rem, step - rem) > 0.5:
            hits.append({"ref": ref, "rot_deg": round(raw_rot, 1), "x": round(x, 2), "y": round(y, 2)})
    return hits


_POWER_WIDTH_EXEMPT_TOKENS = ("GND", "3.3 V", "5 V", "12 V", "SYS_LOAD", "VBUS", "VBAT", "-SW)", "VIN", "J5-Pin_1", "OUT1", "OUT2")


def check_signal_width_steps(segments: list[dict], power_nets: set[str] | None = None) -> list[dict]:
    """Flag digital/analog signal nets with mixed trace widths (max - min >= 0.03 mm)."""
    pwr = power_nets or set()
    widths_by_net: dict[str, set[float]] = defaultdict(set)
    for s in segments:
        net = s.get("net", "")
        if not net or net in pwr or any(tok in net for tok in _POWER_WIDTH_EXEMPT_TOKENS):
            continue
        widths_by_net[net].add(round(s["width"], 3))
    findings = []
    for net, ws in sorted(widths_by_net.items()):
        if len(ws) >= 2 and (max(ws) - min(ws)) >= 0.03:
            findings.append({"net": net, "widths_mm": sorted(ws)})
    return findings


def _load_netclass_lookup(pcb_path: Path):
    """Load .kicad_pro netclass track_width definitions and return a net -> (class_name, width_mm) resolver."""
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if not pro_path.exists():
        return None
    try:
        pro = json.loads(pro_path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return None
    ns = pro.get("net_settings", {})
    classes = {c["name"]: float(c["track_width"]) for c in ns.get("classes", []) if c.get("name") and c.get("track_width")}
    if not classes:
        return None
    patterns = [(p.get("pattern", ""), p.get("netclass", "")) for p in ns.get("netclass_patterns", []) if p.get("pattern") and p.get("netclass")]
    assignments = ns.get("netclass_assignments") or {}
    default_w = classes.get("Default", 0.0)

    def _req_class(net: str) -> tuple[str, float]:
        if net in assignments and assignments[net] in classes:
            nc = assignments[net]
            return nc, classes[nc]
        for pat, nc in patterns:
            if fnmatch.fnmatchcase(net, pat) and nc in classes:
                return nc, classes[nc]
        return ("Default", default_w) if default_w > 0 else ("", 0.0)

    return _req_class


def classify_board_nets(geom: dict, pcb_path: Path | None = None) -> dict[str, set[str]]:
    """Derive net roles (power, high_power, high_speed, switching) from .kicad_pro netclasses and board topology."""
    segments = geom.get("segments", [])
    zones = geom.get("zones", [])
    pads = geom.get("all_pads") or geom.get("smd_pads") or []
    all_nets = {s["net"] for s in segments if s.get("net")} | {z["net"] for z in zones if z.get("net")} | {p["net"] for p in pads if p.get("net")}
    req_class = _load_netclass_lookup(pcb_path) if pcb_path is not None else None

    power: set[str] = set()
    high_power: set[str] = set()
    high_speed: set[str] = set()
    switching: set[str] = set()

    hs_nc_re = re.compile(r"(?:USB|DIFF|HIGH.?SPEED|\bHS\b|SPI|I2C|CLK|CLOCK|\bRF\b|UART|\bCAN\b)", re.I)
    pwr_nc_re = re.compile(r"(?:POWER|PWR|RAIL|VBAT|MAIN|MOTOR)", re.I)
    sw_re = re.compile(r"(?:^|[^A-Za-z0-9])(SW\d*|LX\d*|PH\d*)(?:$|[^A-Za-z0-9])")

    for net in all_nets:
        upper = net.upper()
        is_gnd = upper in ("GND", "GNDA", "AGND", "DGND")
        if is_gnd or any(tok in net for tok in _POWER_WIDTH_EXEMPT_TOKENS):
            power.add(net)
        if not is_gnd and any(p in net for p in _POWER_POLY_PATTERNS):
            power.add(net)
            high_power.add(net)
        if any(tok in upper for tok in _HIGH_SPEED_TOKENS):
            high_speed.add(net)
        if sw_re.search(upper):
            switching.add(net)
        if req_class is not None:
            nc, width = req_class(net)
            if width >= 0.40 or pwr_nc_re.search(nc):
                power.add(net)
            if not is_gnd and width >= 0.80:
                high_power.add(net)
            if not (is_gnd or net in power or width >= 0.40) and hs_nc_re.search(nc):
                high_speed.add(net)

    # Diff pairs imply high_speed even without HS naming tokens
    for pair in check_diff_pairs(segments, geom.get("vias", [])):
        high_speed.add(pair["pos_net"])
        high_speed.add(pair["neg_net"])

    # Heavy copper segments imply high-power routing; power inductors imply switching nodes
    for s in segments:
        net = s.get("net", "")
        if not net:
            continue
        if s["width"] >= 1.0:
            power.add(net)
        if net.upper() not in ("GND", "GNDA", "AGND", "DGND") and s["width"] >= 1.20:
            high_power.add(net)

    for p in pads:
        ref = p.get("ref", "")
        net = p.get("net", "")
        if not net or not re.match(r"^L\d+$", ref):
            continue
        is_power_l = max(float(p.get("w", 0.0)), float(p.get("h", 0.0))) >= 1.2 or bool(re.search(r"(?:UH|µH|NH|IND)", p.get("value", ""), re.I))
        if is_power_l and net not in power and net.upper() not in ("GND", "GNDA", "AGND", "DGND"):
            switching.add(net)

    return {"power": power, "high_power": high_power, "high_speed": high_speed, "switching": switching}


def check_netclass_widths(pcb_path: Path, segments: list[dict]) -> list[dict]:
    """Flag traces narrower than their .kicad_pro net_settings netclass track_width."""
    _req_class = _load_netclass_lookup(pcb_path)
    if _req_class is None:
        return []

    grouped: dict[tuple[str, str, str, float], float] = {}
    for s in segments:
        net = s.get("net", "")
        if not net:
            continue
        nc, req = _req_class(net)
        if req > 0 and s["width"] < req - 1e-4:
            k = (net, s["layer"], nc, req)
            grouped[k] = min(grouped.get(k, s["width"]), s["width"])
    return [
        {"net": net, "layer": lay, "netclass": nc, "required_mm": round(req, 3), "min_width_mm": round(mw, 3)}
        for (net, lay, nc, req), mw in sorted(grouped.items())
    ]


def check_return_path_continuity(
    zones: list[dict],
    segments: list[dict],
    max_unreferenced_mm: float = 2.0,
    high_speed_nets: set[str] | None = None,
) -> list[dict]:
    """Check high-speed F.Cu/B.Cu traces against adjacent In1.Cu/In2.Cu GND planes."""
    if not _HAS_SHAPELY:
        return []
    adj_gnd: dict[str, object] = {}
    for sig_lay, ref_lay in (("F.Cu", "In1.Cu"), ("B.Cu", "In2.Cu")):
        polys = []
        for z in zones:
            if z.get("net") != "GND":
                continue
            for pts in z.get("filled_polys", {}).get(ref_lay, []):
                p = make_valid(Polygon(pts))
                if not p.is_empty:
                    polys.append(p)
        if polys:
            adj_gnd[sig_lay] = unary_union(polys)
    if not adj_gnd:
        return []

    hs_set = high_speed_nets or set()
    unref_by_net: dict[tuple[str, str], float] = defaultdict(float)
    for s in segments:
        lay = s.get("layer", "")
        net = s.get("net", "")
        if lay not in adj_gnd or not (net in hs_set or any(tok in net.upper() for tok in _HIGH_SPEED_TOKENS)):
            continue
        line = LineString([(s["x1"], s["y1"]), (s["x2"], s["y2"])])
        if line.length < 0.05:
            continue
        diff_len = line.difference(adj_gnd[lay]).length
        if diff_len > 0.05:
            unref_by_net[(net, lay)] += diff_len
    return [
        {"net": net, "layer": lay, "unreferenced_mm": round(length, 2)}
        for (net, lay), length in sorted(unref_by_net.items())
        if length > max_unreferenced_mm
    ]


def check_switching_loops(
    segments: list[dict],
    zones: list[dict],
    max_area_mm2: float = 80.0,
    switching_nets: set[str] | None = None,
) -> list[dict]:
    """Flag oversized DC/DC switch-node copper loops (SW/LX/PH or inductor-driven) by convex hull area."""
    if not _HAS_SHAPELY:
        return []
    sw_re = re.compile(r"(?:^|[^A-Za-z0-9])(SW\d*|LX\d*|PH\d*)(?:$|[^A-Za-z0-9])")
    sw_set = switching_nets or set()
    pts_by_net: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for s in segments:
        net = s.get("net", "")
        if net and (net in sw_set or sw_re.search(net.upper())):
            pts_by_net[net].extend([(s["x1"], s["y1"]), (s["x2"], s["y2"])])
    for z in zones:
        net = z.get("net", "")
        if net and (net in sw_set or sw_re.search(net.upper())):
            for plist in z.get("filled_polys", {}).values():
                for pts in plist:
                    pts_by_net[net].extend(pts)
    findings = []
    for net, pts in sorted(pts_by_net.items()):
        if len(pts) < 3:
            continue
        area = MultiPoint(pts).convex_hull.area
        if area > max_area_mm2:
            findings.append({"net": net, "hull_area_mm2": round(area, 1), "max_area_mm2": max_area_mm2})
    return findings


def check_stale_zones(zones: list[dict]) -> list[dict]:
    """Flag non-teardrop copper pour zones with 0.0 mm^2 filled area (unfilled/stale on disk)."""
    stale = []
    for z in zones:
        total = sum(z.get("filled_area_mm2", {}).values())
        if total <= 0.0:
            stale.append({"net": z.get("net", ""), "layers": z.get("layers", [])})
    return stale


def _outer_pour_unions(zones: list[dict]) -> dict[tuple[str, str], object]:
    """Return Shapely polygon unions for F.Cu/B.Cu filled zones keyed by (net, layer)."""
    same_net_polys: dict[tuple[str, str], object] = {}
    if not _HAS_SHAPELY:
        return same_net_polys
    by_key: dict[tuple[str, str], list] = defaultdict(list)
    for z in zones:
        net = z.get("net", "")
        if not net:
            continue
        for lay, poly_list in z.get("filled_polys", {}).items():
            if lay not in ("F.Cu", "B.Cu"):
                continue
            for pts in poly_list:
                p = make_valid(Polygon(pts))
                if not p.is_empty:
                    by_key[(net, lay)].append(p)
    for k, plist in by_key.items():
        same_net_polys[k] = unary_union(plist)
    return same_net_polys


def _point_hits_pad(x: float, y: float, pad: dict, tol_mm: float = 0.12) -> bool:
    """Return True if (x, y) lands on or just inside pad copper."""
    w = float(pad.get("w", 0.0))
    h = float(pad.get("h", 0.0))
    if w <= 0.0 or h <= 0.0:
        return math.hypot(x - pad["x"], y - pad["y"]) <= max(0.35, tol_mm)
    dx = x - pad["x"]
    dy = y - pad["y"]
    rad = math.radians(float(pad.get("rot", 0.0)))
    lx = dx * math.cos(rad) - dy * math.sin(rad)
    ly = dx * math.sin(rad) + dy * math.cos(rad)
    return abs(lx) <= w * 0.5 + tol_mm and abs(ly) <= h * 0.5 + tol_mm


def _point_to_seg_dist(px: float, py: float, s: dict) -> float:
    vx, vy = s["x2"] - s["x1"], s["y2"] - s["y1"]
    l2 = vx * vx + vy * vy
    if l2 <= 1e-12:
        return math.hypot(px - s["x1"], py - s["y1"])
    t = max(0.0, min(1.0, ((px - s["x1"]) * vx + (py - s["y1"]) * vy) / l2))
    return math.hypot(px - (s["x1"] + t * vx), py - (s["y1"] + t * vy))


class CopperGraph:
    """Shared outer-layer copper connectivity, via bridging, pour unions, and pad contact cache."""

    def __init__(self, zones: list[dict], segments: list[dict], vias: list[dict], pads: list[dict]):
        self.inner_plane_nets: set[str] = {
            z["net"] for z in zones
            if z.get("net") and (
                z.get("filled_area_mm2", {}).get("In1.Cu", 0.0) > 0.0
                or z.get("filled_area_mm2", {}).get("In2.Cu", 0.0) > 0.0
            )
        }
        self.outer_pours = _outer_pour_unions(zones)
        self.outer_segs_by_net: dict[str, list[dict]] = defaultdict(list)
        for s in segments:
            if s.get("layer") in ("F.Cu", "B.Cu") and s.get("net"):
                self.outer_segs_by_net[s["net"]].append(s)
        self.vias_by_net: dict[str, list[dict]] = defaultdict(list)
        for v in vias:
            if v.get("net"):
                self.vias_by_net[v["net"]].append(v)
        self.pads_by_net: dict[str, list[dict]] = defaultdict(list)
        for p in pads:
            if p.get("net"):
                self.pads_by_net[p["net"]].append(p)
        self._components_cache: dict[str, list[dict]] = {}

    def outer_components(self, net: str) -> list[dict]:
        """Return connected outer-layer segment+via clusters for a net with pad/pour contact metadata."""
        if net in self._components_cache:
            return self._components_cache[net]
        nsegs = self.outer_segs_by_net.get(net, [])
        if not nsegs:
            self._components_cache[net] = []
            return []
        n = len(nsegs)
        parent = list(range(n))

        def find(a: int) -> int:
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        for i in range(n):
            si = nsegs[i]
            for j in range(i + 1, n):
                sj = nsegs[j]
                if si["layer"] != sj["layer"]:
                    continue
                if any(
                    _point_to_seg_dist(pt[0], pt[1], sj) <= 0.06
                    for pt in ((si["x1"], si["y1"]), (si["x2"], si["y2"]))
                ) or any(
                    _point_to_seg_dist(pt[0], pt[1], si) <= 0.06
                    for pt in ((sj["x1"], sj["y1"]), (sj["x2"], sj["y2"]))
                ):
                    union(i, j)

        nvias = self.vias_by_net.get(net, [])
        via_touch: dict[int, int] = {}
        for vi, v in enumerate(nvias):
            vr = float(v.get("size", 0.6)) * 0.5 + 0.06
            matched = [i for i, s in enumerate(nsegs) if _point_to_seg_dist(v["x"], v["y"], s) <= vr + s["width"] * 0.5]
            if matched:
                via_touch[vi] = find(matched[0])
                for m in matched[1:]:
                    union(matched[0], m)

        comp_segs: dict[int, list[dict]] = defaultdict(list)
        for i, s in enumerate(nsegs):
            comp_segs[find(i)].append(s)
        comp_vias: dict[int, list[dict]] = defaultdict(list)
        for vi, rep in via_touch.items():
            comp_vias[find(rep)].append(nvias[vi])

        npads = self.pads_by_net.get(net, [])
        out: list[dict] = []
        for root, csegs in comp_segs.items():
            touches_pad = any(
                _point_hits_pad(pt[0], pt[1], pad)
                or _point_to_seg_dist(pad["x"], pad["y"], s) <= max(pad.get("w", 0.0), pad.get("h", 0.0)) * 0.5 + s["width"] * 0.5 + 0.05
                for s in csegs
                for pt in ((s["x1"], s["y1"]), (s["x2"], s["y2"]))
                for pad in npads
            )
            in_pour = False
            if _HAS_SHAPELY and self.outer_pours:
                from shapely.geometry import Point
                in_pour = all(
                    (net, s["layer"]) in self.outer_pours
                    and self.outer_pours[(net, s["layer"])].contains(Point((s["x1"] + s["x2"]) * 0.5, (s["y1"] + s["y2"]) * 0.5))
                    for s in csegs
                )
            cvias = comp_vias.get(root, [])
            total_len = sum(math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"]) for s in csegs)
            out.append({
                "net": net,
                "segments": csegs,
                "vias": cvias,
                "touches_pad": touches_pad,
                "in_pour": in_pour,
                "layers": sorted({s["layer"] for s in csegs}),
                "total_len_mm": total_len,
            })
        self._components_cache[net] = out
        return out


def build_copper_graph(zones: list[dict], segments: list[dict], vias: list[dict], pads: list[dict]) -> CopperGraph:
    """Construct a shared CopperGraph cache for multi-check topological queries."""
    return CopperGraph(zones, segments, vias, pads)


def check_padless_pour_artifacts(
    zones: list[dict],
    segments: list[dict],
    vias: list[dict],
    pads: list[dict],
    graph: CopperGraph | None = None,
    include_items: bool = False,
) -> list[dict]:
    """Flag outer-layer trace+via clusters that attach to zero same-net pads while sitting inside a pour or plane."""
    g = graph or build_copper_graph(zones, segments, vias, pads)
    findings: list[dict] = []
    for net in sorted(g.outer_segs_by_net):
        for comp in g.outer_components(net):
            if comp["touches_pad"]:
                continue
            vc = len(comp["vias"])
            if comp["in_pour"] or (vc > 0 and net in g.inner_plane_nets):
                csegs = comp["segments"]
                item = {
                    "net": net,
                    "layers": comp["layers"],
                    "x": round(csegs[0]["x1"], 2),
                    "y": round(csegs[0]["y1"], 2),
                    "segments": len(csegs),
                    "vias": vc,
                    "total_len_mm": round(comp["total_len_mm"], 2),
                }
                if include_items:
                    item["raw_segments"] = csegs
                    item["raw_vias"] = comp["vias"]
                findings.append(item)
    return findings


def find_padless_pour_items(pcb_path: Path) -> list[dict]:
    """Return raw segment and via geometries for every padless outer-layer pour artifact on a board."""
    geom = parse_pcb_geometry(pcb_path)
    return check_padless_pour_artifacts(
        geom["zones"],
        geom["segments"],
        geom["vias"],
        geom["all_pads"],
        include_items=True,
    )


def check_overlapping_or_blob_traces(
    segments: list[dict],
    min_blob_width_mm: float = 1.20,
    min_len_mm: float = 1.50,
) -> list[dict]:
    """Flag stacked parallel outer-layer tracks and oversized (>1.2mm) non-GND outer traces."""
    outer_by_net_layer: dict[tuple[str, str], list[dict]] = defaultdict(list)
    hits: list[dict] = []
    for s in segments:
        lay = s.get("layer", "")
        net = s.get("net", "")
        if lay not in ("F.Cu", "B.Cu") or not net:
            continue
        length = math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"])
        if length < 0.30:
            continue
        outer_by_net_layer[(net, lay)].append(s)
        if net.upper() != "GND" and s["width"] >= min_blob_width_mm and length >= min_len_mm:
            hits.append({
                "kind": "oversized_outer_trace",
                "net": net,
                "layer": lay,
                "x": round((s["x1"] + s["x2"]) * 0.5, 2),
                "y": round((s["y1"] + s["y2"]) * 0.5, 2),
                "width_mm": round(s["width"], 2),
                "len_mm": round(length, 2),
            })

    cos_tol = math.cos(math.radians(10.0))
    for (net, lay), nsegs in sorted(outer_by_net_layer.items()):
        for i in range(len(nsegs)):
            s1 = nsegs[i]
            l1 = math.hypot(s1["x2"] - s1["x1"], s1["y2"] - s1["y1"])
            ux, uy = (s1["x2"] - s1["x1"]) / l1, (s1["y2"] - s1["y1"]) / l1
            nx, ny = -uy, ux
            for j in range(i + 1, len(nsegs)):
                s2 = nsegs[j]
                l2 = math.hypot(s2["x2"] - s2["x1"], s2["y2"] - s2["y1"])
                vx, vy = (s2["x2"] - s2["x1"]) / l2, (s2["y2"] - s2["y1"]) / l2
                if abs(ux * vx + uy * vy) < cos_tol:
                    continue
                d1 = (s2["x1"] - s1["x1"]) * nx + (s2["y1"] - s1["y1"]) * ny
                d2 = (s2["x2"] - s1["x1"]) * nx + (s2["y2"] - s1["y1"]) * ny
                perp = abs(d1 + d2) * 0.5
                if perp >= (s1["width"] + s2["width"]) * 0.5 - 0.01:
                    continue
                p1 = (s2["x1"] - s1["x1"]) * ux + (s2["y1"] - s1["y1"]) * uy
                p2 = (s2["x2"] - s1["x1"]) * ux + (s2["y2"] - s1["y1"]) * uy
                overlap = min(l1, max(p1, p2)) - max(0.0, min(p1, p2))
                if overlap >= 0.50:
                    hits.append({
                        "kind": "stacked_parallel_traces",
                        "net": net,
                        "layer": lay,
                        "x": round((s1["x1"] + s1["x2"]) * 0.5, 2),
                        "y": round((s1["y1"] + s1["y2"]) * 0.5, 2),
                        "widths_mm": [round(s1["width"], 2), round(s2["width"], 2)],
                        "perp_mm": round(perp, 2),
                        "overlap_mm": round(overlap, 2),
                    })
    return hits


def check_split_power_zones(zones: list[dict], graph: CopperGraph | None = None) -> list[dict]:
    """Flag non-GND outer-layer power zones sliced into >= 2 disconnected polygon islands."""
    outer_pours = graph.outer_pours if graph is not None else _outer_pour_unions(zones)
    hits: list[dict] = []
    for (net, lay), poly in sorted(outer_pours.items()):
        if net.upper() in ("GND", "GNDA", "AGND", "DGND"):
            continue
        geoms = getattr(poly, "geoms", None)
        if geoms and len(geoms) >= 2:
            hits.append({
                "net": net,
                "layer": lay,
                "parts": len(geoms),
                "areas_mm2": sorted(round(gp.area, 1) for gp in geoms),
            })
    return hits


def check_redundant_fat_traces(
    zones: list[dict],
    segments: list[dict],
    graph: CopperGraph | None = None,
) -> list[dict]:
    """Flag outer-layer GND straps (>=1.0mm) on 4L boards, wide traces (>=0.5mm), and chained staircases (>=0.35mm, len>=3mm) buried inside a same-net pour."""
    has_inner_gnd = (
        "GND" in graph.inner_plane_nets
        if graph is not None
        else any(
            z.get("net") == "GND" and (z.get("filled_area_mm2", {}).get("In1.Cu", 0) > 0 or z.get("filled_area_mm2", {}).get("In2.Cu", 0) > 0)
            for z in zones
        )
    )
    same_net_polys = graph.outer_pours if graph is not None else _outer_pour_unions(zones)

    hits: list[dict] = []
    buried_candidates: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for s in segments:
        lay = s.get("layer", "")
        net = s.get("net", "")
        w = s.get("width", 0.0)
        if lay not in ("F.Cu", "B.Cu") or not net:
            continue
        length = math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"])
        if has_inner_gnd and net == "GND" and w >= 1.0 and length >= 3.0:
            hits.append({"kind": "outer_gnd_strap", "net": net, "layer": lay, "x": s["x1"], "y": s["y1"], "width_mm": round(w, 2), "len_mm": round(length, 2)})
            continue
        if (net, lay) in same_net_polys:
            from shapely.geometry import Point
            mx, my = (s["x1"] + s["x2"]) / 2.0, (s["y1"] + s["y2"]) / 2.0
            if same_net_polys[(net, lay)].contains(Point(mx, my)):
                if w >= 0.50 and length >= 1.5:
                    hits.append({"kind": "trace_in_same_net_pour", "net": net, "layer": lay, "x": s["x1"], "y": s["y1"], "width_mm": round(w, 2), "len_mm": round(length, 2)})
                elif w >= 0.35 and length >= 0.05:
                    buried_candidates[(net, lay)].append(s)

    # Catch router-chopped micro-segment chains (>= 2 segs, total >= 3.0mm) completely inside a same-net pour
    for (net, lay), cands in sorted(buried_candidates.items()):
        m = len(cands)
        if m < 2:
            continue
        parent = list(range(m))

        def find(a: int) -> int:
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        for i in range(m):
            si = cands[i]
            for j in range(i + 1, m):
                sj = cands[j]
                if min(
                    math.hypot(a[0] - b[0], a[1] - b[1])
                    for a in ((si["x1"], si["y1"]), (si["x2"], si["y2"]))
                    for b in ((sj["x1"], sj["y1"]), (sj["x2"], sj["y2"]))
                ) <= 0.06:
                    ra, rb = find(i), find(j)
                    if ra != rb:
                        parent[rb] = ra
        groups: dict[int, list[dict]] = defaultdict(list)
        for i, s in enumerate(cands):
            groups[find(i)].append(s)
        for gsegs in groups.values():
            if len(gsegs) < 2:
                continue
            total_len = sum(math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"]) for s in gsegs)
            if total_len >= 3.0:
                hits.append({
                    "kind": "pour_chain_in_same_net_pour",
                    "net": net,
                    "layer": lay,
                    "x": round(gsegs[0]["x1"], 2),
                    "y": round(gsegs[0]["y1"], 2),
                    "width_mm": round(max(s["width"] for s in gsegs), 2),
                    "len_mm": round(total_len, 2),
                })
    return hits


LAYOUT_GEOMETRY_KEYS: tuple[tuple[str, str], ...] = (
    ("Acute", "acute_angles"),
    ("RightAngles", "right_angles"),
    ("Off45", "non_octilinear"),
    ("WidthSteps", "signal_width_steps"),
    ("Netclass", "netclass_widths"),
    ("StaleZones", "stale_zones"),
    ("SplitZones", "split_power_zones"),
    ("RedundantFat", "redundant_fat_traces"),
    ("PadlessStubs", "padless_pour_artifacts"),
    ("FatBlobs", "overlapping_blob_traces"),
    ("PourBridges", "power_pour_bridges"),
    ("ExcessVias", "excessive_vias"),
)


def format_geometry_summary(lq: dict) -> str:
    """Format canonical single-line geometry counters for CLI summaries and verify gates."""
    parts = [f"{label}={len(lq.get(key, []))}" for label, key in LAYOUT_GEOMETRY_KEYS]
    pp = lq.get("power_polygons")
    if isinstance(pp, dict) and "trace_only" in pp:
        parts.append(f"TraceOnlyPwr={len(pp.get('trace_only', []))}")
    cb = lq.get("copper_balance")
    if isinstance(cb, dict):
        bl = cb.get("by_layer_pct") or {}
        if "F.Cu" in bl and "B.Cu" in bl:
            parts.append(f"Cu(F/B)={bl['F.Cu']:.1f}/{bl['B.Cu']:.1f}%")
    return " | ".join(parts)


def check_excessive_vias(
    vias: list[dict],
    pads: list[dict],
    power_nets: set[str] | None = None,
) -> list[dict]:
    """Flag signal nets with unnecessary layer-hopping vias (e.g. >2 vias on a 2-pad net)."""
    p_nets = power_nets or {"GND"}
    vias_by_net: dict[str, int] = defaultdict(int)
    for v in vias:
        if v.get("net"):
            vias_by_net[v["net"]] += 1
    pads_by_net: dict[str, int] = defaultdict(int)
    for p in pads:
        if p.get("net"):
            pads_by_net[p["net"]] += 1

    hits: list[dict] = []
    for net, vc in sorted(vias_by_net.items()):
        if net in p_nets or net.upper() == "GND":
            continue
        pc = pads_by_net.get(net, 0)
        if pc == 2 and vc > 2:
            hits.append({"net": net, "vias": vc, "pads": pc})
        elif pc >= 3 and vc > pc and vc >= 4:
            hits.append({"net": net, "vias": vc, "pads": pc})
    return hits


def check_route_detours(
    segments: list[dict],
    pads: list[dict],
    power_nets: set[str] | None = None,
    min_len_mm: float = 20.0,
    max_ratio: float = 1.65,
) -> list[dict]:
    """Flag signal nets whose routed copper length far exceeds their pad-to-pad MST distance."""
    p_nets = power_nets or {"GND"}
    segs_by_net: dict[str, list[dict]] = defaultdict(list)
    for s in segments:
        if s.get("net"):
            segs_by_net[s["net"]].append(s)
    pads_by_net: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for p in pads:
        if p.get("net"):
            pads_by_net[p["net"]].append((p["x"], p["y"]))

    hits: list[dict] = []
    for net, nsegs in sorted(segs_by_net.items()):
        if net in p_nets or net.upper() == "GND":
            continue
        pts = pads_by_net.get(net, [])
        if len(pts) < 2:
            continue
        tot_len = sum(math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"]) for s in nsegs)
        if tot_len < min_len_mm:
            continue
        used = {0}
        mst = 0.0
        while len(used) < len(pts):
            best, bi = 1e9, -1
            for i in used:
                for j in range(len(pts)):
                    if j not in used:
                        d = math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1])
                        if d < best:
                            best, bi = d, j
            used.add(bi)
            mst += best
        ratio = tot_len / max(mst, 0.1)
        if ratio >= max_ratio:
            hits.append({"net": net, "len_mm": round(tot_len, 1), "mst_mm": round(mst, 1), "ratio": round(ratio, 2)})
    return hits


def check_fragmented_traces(
    segments: list[dict],
    power_nets: set[str] | None = None,
    min_segs: int = 20,
    max_avg_len_mm: float = 2.0,
) -> list[dict]:
    """Flag signal nets composed of many tiny micro-segments (autorouter stair-stepping)."""
    p_nets = power_nets or {"GND"}
    segs_by_net: dict[str, list[dict]] = defaultdict(list)
    for s in segments:
        if s.get("net"):
            segs_by_net[s["net"]].append(s)

    hits: list[dict] = []
    for net, nsegs in sorted(segs_by_net.items()):
        if net in p_nets or net.upper() == "GND":
            continue
        if len(nsegs) < min_segs:
            continue
        tot_len = sum(math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"]) for s in nsegs)
        avg = tot_len / len(nsegs)
        if avg < max_avg_len_mm:
            hits.append({"net": net, "segments": len(nsegs), "len_mm": round(tot_len, 1), "avg_mm": round(avg, 2)})
    return hits


def check_collinear_chains(segments: list[dict], tol_mm: float = 0.01) -> list[dict]:
    """Flag consecutive collinear same-width segments on the same net/layer that should be one segment."""
    by_nl: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for s in segments:
        if s.get("net") and s.get("layer"):
            by_nl[(s["net"], s["layer"])].append(s)

    hits: list[dict] = []
    for (net, lay), nsegs in sorted(by_nl.items()):
        count = 0
        sample: tuple[float, float] | None = None
        for i in range(len(nsegs)):
            s1 = nsegs[i]
            l1 = math.hypot(s1["x2"] - s1["x1"], s1["y2"] - s1["y1"])
            if l1 < 1e-4:
                continue
            for j in range(i + 1, len(nsegs)):
                s2 = nsegs[j]
                if abs(s1["width"] - s2["width"]) > 0.01:
                    continue
                l2 = math.hypot(s2["x2"] - s2["x1"], s2["y2"] - s2["y1"])
                if l2 < 1e-4:
                    continue
                pts1 = ((s1["x1"], s1["y1"]), (s1["x2"], s1["y2"]))
                pts2 = ((s2["x1"], s2["y1"]), (s2["x2"], s2["y2"]))
                shared = next((a for a in pts1 for b in pts2 if math.hypot(a[0] - b[0], a[1] - b[1]) <= tol_mm), None)
                if shared is None:
                    continue
                dot = abs(((s1["x2"] - s1["x1"]) * (s2["x2"] - s2["x1"]) + (s1["y2"] - s1["y1"]) * (s2["y2"] - s2["y1"])) / (l1 * l2))
                if dot >= 0.999:
                    count += 1
                    if sample is None:
                        sample = (round(shared[0], 2), round(shared[1], 2))
        if count > 0 and sample is not None:
            hits.append({"net": net, "layer": lay, "pairs": count, "x": sample[0], "y": sample[1]})
    return hits


def check_close_via_pairs(
    vias: list[dict],
    power_nets: set[str] | None = None,
    max_dist_mm: float = 4.0,
) -> list[dict]:
    """Flag same-net signal via pairs closer than max_dist_mm (short layer ping-pong hops)."""
    p_nets = power_nets or {"GND"}
    by_net: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for v in vias:
        net = v.get("net", "")
        if net and net not in p_nets and net.upper() != "GND":
            by_net[net].append((v["x"], v["y"]))

    hits: list[dict] = []
    for net, pts in sorted(by_net.items()):
        for i in range(len(pts)):
            for j in range(i + 1, len(pts)):
                d = math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1])
                if 0.05 < d < max_dist_mm:
                    hits.append({
                        "net": net,
                        "dist_mm": round(d, 2),
                        "x": round(pts[i][0], 2),
                        "y": round(pts[i][1], 2),
                    })
    return hits


def collect_layout_findings(lq: dict) -> list[dict]:
    """Normalize all layout quality findings into one uniform {check, kind, severity, net, layer, x, y, message} schema."""
    out: list[dict] = []
    for a in lq.get("acute_angles", []):
        out.append({"check": "acute_angles", "kind": "acute_angle", "severity": "warning", "net": a["net"], "layer": a["layer"], "x": a["x"], "y": a["y"], "message": f"Acute trace bend ({a['angle_deg']} deg)"})
    for r in lq.get("right_angles", []):
        widths = "/".join(f"{w:g}" for w in r.get("widths_mm", []))
        out.append({"check": "right_angles", "kind": "right_angle", "severity": "warning", "net": r["net"], "layer": r["layer"], "x": r["x"], "y": r["y"], "message": f"Right-angle bend ({r['angle_deg']} deg, widths {widths}mm)"})
    for n in lq.get("non_octilinear", []):
        out.append({"check": "non_octilinear", "kind": "off_45", "severity": "warning", "net": n["net"], "layer": n["layer"], "x": n["x"], "y": n["y"], "message": f"Non-octilinear segment len={n['len_mm']}mm dev={n['dev_deg']} deg"})
    for v in lq.get("via_in_pad", []):
        out.append({"check": "via_in_pad", "kind": "via_in_pad", "severity": "warning", "net": v["net"], "layer": "", "x": v["x"], "y": v["y"], "message": f"Via on {v['ref']}.{v['pad']} dist={v['dist_mm']}mm"})
    for net in lq.get("power_polygons", {}).get("trace_only", []):
        out.append({"check": "power_polygons", "kind": "trace_only_power", "severity": "info", "net": net, "layer": "F.Cu/B.Cu", "x": None, "y": None, "message": "Power net has no outer copper polygon"})
    for item in lq.get("power_pour_bridges", []):
        out.append({"check": "power_pour_bridges", "kind": "power_pour_bridge", "severity": "warning", "net": item["net"], "layer": item["layer"], "x": item["x"], "y": item["y"], "message": f"{item['len_mm']}mm trace bridge outside outer pour ({item['segments']} segs)"})
    for item in lq.get("missing_return_vias", []):
        out.append({"check": "missing_return_vias", "kind": "missing_return_via", "severity": "warning", "net": item["net"], "layer": "F.Cu/B.Cu", "x": item["x"], "y": item["y"], "message": f"HS layer transition missing GND via (nearest {item['nearest_gnd_via_mm']}mm)"})
    for item in lq.get("signal_width_steps", []):
        out.append({"check": "signal_width_steps", "kind": "width_step", "severity": "warning", "net": item["net"], "layer": "", "x": None, "y": None, "message": f"Signal mixed widths {item['widths_mm']} mm"})
    for item in lq.get("netclass_widths", []):
        out.append({"check": "netclass_widths", "kind": "below_netclass", "severity": "warning", "net": item["net"], "layer": item["layer"], "x": None, "y": None, "message": f"Below netclass '{item['netclass']}' ({item['required_mm']}mm), min={item['min_width_mm']}mm"})
    for item in lq.get("return_path_continuity", []):
        out.append({"check": "return_path_continuity", "kind": "unreferenced_hs", "severity": "warning", "net": item["net"], "layer": item["layer"], "x": None, "y": None, "message": f"Outside adjacent GND plane ({item['unreferenced_mm']}mm)"})
    for item in lq.get("switching_loops", []):
        out.append({"check": "switching_loops", "kind": "oversized_sw_loop", "severity": "warning", "net": item["net"], "layer": "", "x": None, "y": None, "message": f"Hull {item['hull_area_mm2']}mm2 (>{item['max_area_mm2']}mm2)"})
    for z in lq.get("stale_zones", []):
        out.append({"check": "stale_zones", "kind": "stale_zone", "severity": "warning", "net": z.get("net", ""), "layer": ",".join(z.get("layers", [])), "x": None, "y": None, "message": "Stale/unfilled zone (0 mm2)"})
    for z in lq.get("split_power_zones", []):
        out.append({"check": "split_power_zones", "kind": "split_power_zone", "severity": "warning", "net": z["net"], "layer": z["layer"], "x": None, "y": None, "message": f"Power pour split into {z['parts']} islands {z['areas_mm2']} mm2"})
    for item in lq.get("redundant_fat_traces", []):
        out.append({"check": "redundant_fat_traces", "kind": item["kind"], "severity": "warning", "net": item["net"], "layer": item["layer"], "x": item["x"], "y": item["y"], "message": f"w={item['width_mm']}mm len={item['len_mm']}mm"})
    for item in lq.get("padless_pour_artifacts", []):
        out.append({"check": "padless_pour_artifacts", "kind": "padless_pour_artifact", "severity": "warning", "net": item["net"], "layer": ",".join(item["layers"]), "x": item["x"], "y": item["y"], "message": f"segs={item['segments']} vias={item['vias']} len={item['total_len_mm']}mm"})
    for item in lq.get("overlapping_blob_traces", []):
        msg = (
            f"widths={item['widths_mm']}mm sep={item['perp_mm']}mm overlap={item['overlap_mm']}mm"
            if item["kind"] == "stacked_parallel_traces"
            else f"w={item['width_mm']}mm len={item['len_mm']}mm (use polygon)"
        )
        out.append({"check": "overlapping_blob_traces", "kind": item["kind"], "severity": "warning", "net": item["net"], "layer": item["layer"], "x": item["x"], "y": item["y"], "message": msg})
    for w in lq.get("copper_balance", {}).get("warnings", []):
        out.append({"check": "copper_balance", "kind": "copper_balance", "severity": "warning", "net": "", "layer": "F.Cu/B.Cu", "x": None, "y": None, "message": w})
    for item in lq.get("fcu_gnd_pour", []):
        out.append({"check": "fcu_gnd_pour", "kind": "fcu_gnd_pour", "severity": "note", "net": item["net"], "layer": item["layer"], "x": None, "y": None, "message": f"F.Cu GND pour covers {item['area_pct']}% of board despite inner GND plane(s); keep GND on In1.Cu/In2.Cu for cleaner F.Cu routing"})
    for item in lq.get("bcu_signal_share", []):
        out.append({"check": "bcu_signal_share", "kind": "bcu_signal_share", "severity": "note", "net": "", "layer": "B.Cu", "x": None, "y": None, "message": f"B.Cu carries {item['bcu_pct']}% of signal trace length ({item['bcu_mm']}/{item['total_mm']}mm); bias signals to F.Cu"})
    for item in lq.get("non_orthogonal_passives", []):
        out.append({"check": "non_orthogonal_passives", "kind": "non_orthogonal_passive", "severity": "note", "net": item["ref"], "layer": "", "x": item["x"], "y": item["y"], "message": f"Passive {item['ref']} rotated {item['rot_deg']} deg (prefer 0/90/180/270)"})
    for item in lq.get("excessive_vias", []):
        sev = "warning" if item["pads"] == 2 and item["vias"] >= 4 else "note"
        out.append({"check": "excessive_vias", "kind": "excessive_vias", "severity": sev, "net": item["net"], "layer": "F.Cu/B.Cu", "x": None, "y": None, "message": f"{item['vias']} vias across {item['pads']} pads"})
    for item in lq.get("route_detours", []):
        out.append({"check": "route_detours", "kind": "route_detour", "severity": "note", "net": item["net"], "layer": "", "x": None, "y": None, "message": f"{item['len_mm']}mm routed vs {item['mst_mm']}mm MST ({item['ratio']}x)"})
    for item in lq.get("fragmented_traces", []):
        out.append({"check": "fragmented_traces", "kind": "fragmented_trace", "severity": "note", "net": item["net"], "layer": "", "x": None, "y": None, "message": f"{item['segments']} segs for {item['len_mm']}mm (avg {item['avg_mm']}mm)"})
    for item in lq.get("collinear_chains", []):
        out.append({"check": "collinear_chains", "kind": "collinear_chain", "severity": "note", "net": item["net"], "layer": item["layer"], "x": item["x"], "y": item["y"], "message": f"{item['pairs']} collinear chained pair(s)"})
    for item in lq.get("close_via_pairs", []):
        out.append({"check": "close_via_pairs", "kind": "close_via_pair", "severity": "note", "net": item["net"], "layer": "F.Cu/B.Cu", "x": item["x"], "y": item["y"], "message": f"Via pair {item['dist_mm']}mm apart"})
    for item in lq.get("tee_stubs", []):
        out.append({"check": "tee_stubs", "kind": "tee_stub", "severity": "warning", "net": item["net"], "layer": item["layer"], "x": item["x"], "y": item["y"], "message": f"Tee stub {item['stub_len_mm']}mm ending at {item['end']}"})
    return out


def _detect_bc12_only_usb_nets(all_pads: list[dict], pcb_text: str) -> set[str]:
    """Identify USB D+/D- nets wired only to a BC1.2 charger IC (e.g. BQ25798) and not an MCU USB peripheral."""
    bc12_refs: set[str] = set()
    mcu_refs: set[str] = set()
    for blk in extract_sexpr_blocks(pcb_text, "footprint"):
        rm = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', blk)
        vm = re.search(r'\(property\s+"Value"\s+"([^"]+)"', blk)
        fm = re.match(r'\(footprint\s+"([^"]+)"', blk)
        if not rm:
            continue
        ref = rm.group(1)
        val_up = (vm.group(1) if vm else "").upper()
        fp_up = (fm.group(1) if fm else "").upper()
        if "BQ25798" in val_up or "RQM0029A" in fp_up:
            bc12_refs.add(ref)
        if "STM32" in val_up or "LQFP" in fp_up:
            mcu_refs.add(ref)
    if not bc12_refs:
        return set()
    bc12_nets = {p["net"] for p in all_pads if p["ref"] in bc12_refs and p.get("net")}
    mcu_nets = {p["net"] for p in all_pads if p["ref"] in mcu_refs and p.get("net")}
    usb_re = re.compile(r"(?:D\+|D-|DP|DN)$", re.I)
    return {n for n in (bc12_nets - mcu_nets) if usb_re.search(n)}


def audit_layout_quality(pcb_path: Path) -> dict:
    """Run all copper layout, SI/PI, & trace-shape quality checks on a .kicad_pcb file."""
    text = pcb_path.read_text(encoding="utf-8", errors="ignore")
    geom = parse_pcb_geometry(pcb_path)
    roles = classify_board_nets(geom, pcb_path)
    bc12_nets = _detect_bc12_only_usb_nets(geom["all_pads"], text)
    diel_h = _outer_dielectric_mm(text)
    graph = build_copper_graph(geom["zones"], geom["segments"], geom["vias"], geom["all_pads"])
    res = {
        "acute_angles": check_acute_angles(geom["segments"], vias=geom["vias"], pads=geom["all_pads"]),
        "right_angles": check_right_angles(geom["segments"], vias=geom["vias"], pads=geom["all_pads"]),
        "non_octilinear": check_non_octilinear(geom["segments"]),
        "diff_pairs": check_diff_pairs(geom["segments"], geom["vias"], pads=geom["all_pads"], non_hs_nets=bc12_nets, dielectric_h_mm=diel_h),
        "tee_stubs": check_tee_stubs(geom["segments"], pads=geom["all_pads"], high_speed_nets=roles["high_speed"]),
        "via_in_pad": check_via_in_pad(geom["smd_pads"], geom["vias"]),
        "power_polygons": check_power_polygons(geom["zones"], geom["segments"], high_power_nets=roles["high_power"]),
        "power_pour_bridges": check_power_pour_bridges(geom["zones"], geom["segments"], high_power_nets=roles["high_power"]),
        "teardrop_count": geom["teardrop_count"],
        "missing_return_vias": check_return_vias(geom["segments"], geom["vias"], high_speed_nets=roles["high_speed"]),
        "copper_balance": check_copper_balance(geom["zones"], geom["segments"], geom["outline_area_mm2"]),
        "fcu_gnd_pour": check_fcu_gnd_pour(geom["zones"], geom["outline_area_mm2"]),
        "bcu_signal_share": check_bcu_signal_share(geom["segments"], power_nets=roles["power"]),
        "non_orthogonal_passives": check_non_orthogonal_passives(text),
        "signal_width_steps": check_signal_width_steps(geom["segments"], power_nets=roles["power"]),
        "netclass_widths": check_netclass_widths(pcb_path, geom["segments"]),
        "return_path_continuity": check_return_path_continuity(geom["zones"], geom["segments"], high_speed_nets=roles["high_speed"]),
        "switching_loops": check_switching_loops(geom["segments"], geom["zones"], switching_nets=roles["switching"]),
        "stale_zones": check_stale_zones(geom["zones"]),
        "split_power_zones": check_split_power_zones(geom["zones"], graph=graph),
        "redundant_fat_traces": check_redundant_fat_traces(geom["zones"], geom["segments"], graph=graph),
        "padless_pour_artifacts": check_padless_pour_artifacts(geom["zones"], geom["segments"], geom["vias"], geom["all_pads"], graph=graph),
        "overlapping_blob_traces": check_overlapping_or_blob_traces(geom["segments"]),
        "excessive_vias": check_excessive_vias(geom["vias"], geom["all_pads"], power_nets=roles["power"]),
        "route_detours": check_route_detours(geom["segments"], geom["all_pads"], power_nets=roles["power"]),
        "fragmented_traces": check_fragmented_traces(geom["segments"], power_nets=roles["power"]),
        "collinear_chains": check_collinear_chains(geom["segments"]),
        "close_via_pairs": check_close_via_pairs(geom["vias"], power_nets=roles["power"]),
        "_roles": {k: sorted(v) for k, v in roles.items()},
        "_geom": geom,
        "_raw_len": len(text),
    }
    res["findings"] = collect_layout_findings(res)
    return res


def compute_route_struggle(pcb_path: Path, top_n: int = 12) -> dict:
    """Summarize routing struggle: layer split, MST vs routed excess, via count, and 10x10mm congestion hotspots."""
    geom = parse_pcb_geometry(pcb_path)
    net_pads: dict[str, list[tuple[str, float, float]]] = defaultdict(list)
    for p in geom["all_pads"]:
        net = p.get("net") or ""
        if not net or net == "GND" or net.startswith("unconnected-"):
            continue
        net_pads[net].append((p["ref"], p["x"], p["y"]))

    net_segs: dict[str, list[tuple[float, str, float, float, float, float]]] = defaultdict(list)
    layer_len: dict[str, float] = defaultdict(float)
    for s in geom["segments"]:
        net = s.get("net") or ""
        L = math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"])
        net_segs[net].append((L, s["layer"], s["x1"], s["y1"], s["x2"], s["y2"]))
        if net != "GND":
            layer_len[s["layer"]] += L

    net_vias: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for v in geom["vias"]:
        net_vias[v.get("net") or ""].append((v["x"], v["y"]))

    def _mst(pts: list[tuple[float, float]]) -> float:
        n = len(pts)
        if n <= 1:
            return 0.0
        used = [False] * n
        used[0] = True
        total = 0.0
        for _ in range(n - 1):
            best, bj = 1e9, -1
            for i in range(n):
                if not used[i]:
                    continue
                for j in range(n):
                    if used[j]:
                        continue
                    d = math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1])
                    if d < best:
                        best, bj = d, j
            used[bj] = True
            total += best
        return total

    rows: list[dict] = []
    for net, pads in net_pads.items():
        mst = _mst([(x, y) for _, x, y in pads])
        segs = net_segs.get(net, [])
        vias = net_vias.get(net, [])
        rlen = sum(s[0] for s in segs)
        bcu = sum(s[0] for s in segs if s[1] == "B.Cu")
        rows.append({
            "net": net,
            "pads": len(pads),
            "vias": len(vias),
            "segs": len(segs),
            "mst_mm": round(mst, 1),
            "routed_mm": round(rlen, 1),
            "excess_mm": round(rlen - mst, 1),
            "ratio": round(rlen / mst, 2) if mst > 0.5 else 1.0,
            "bcu_mm": round(bcu, 1),
            "refs": sorted({r for r, _, _ in pads}),
        })

    grid_vias: dict[tuple[int, int], int] = defaultdict(int)
    grid_segs: dict[tuple[int, int], int] = defaultdict(int)
    for net, vias in net_vias.items():
        if net == "GND":
            continue
        for x, y in vias:
            grid_vias[(int(x // 10) * 10, int(y // 10) * 10)] += 1
    for net, segs in net_segs.items():
        if net == "GND":
            continue
        for _, _, x1, y1, x2, y2 in segs:
            mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            grid_segs[(int(mx // 10) * 10, int(my // 10) * 10)] += 1

    cells = sorted(
        set(grid_vias) | set(grid_segs),
        key=lambda c: grid_segs[c] + 3 * grid_vias[c],
        reverse=True,
    )[:top_n]

    return {
        "pcb": pcb_path.name,
        "layer_totals_mm": {k: round(v, 1) for k, v in sorted(layer_len.items())},
        "total_non_gnd_mm": round(sum(layer_len.values()), 1),
        "top_excess": sorted(rows, key=lambda r: r["excess_mm"], reverse=True)[:top_n],
        "top_detour": sorted([r for r in rows if r["mst_mm"] >= 5.0 and r["routed_mm"] > 0], key=lambda r: r["ratio"], reverse=True)[:top_n],
        "top_vias": [r for r in sorted(rows, key=lambda r: (r["vias"], r["routed_mm"]), reverse=True) if r["vias"] > 0][:top_n],
        "hotspots": [{"x": [c[0], c[0] + 10], "y": [c[1], c[1] + 10], "segs": grid_segs[c], "vias": grid_vias[c]} for c in cells],
    }


def format_route_struggle(report: dict) -> str:
    tot = report["total_non_gnd_mm"] or 1.0
    lines = [f"Route struggle: {report['pcb']} (non-GND total={report['total_non_gnd_mm']:.1f} mm)"]
    for lay, val in report["layer_totals_mm"].items():
        lines.append(f"  {lay:8s}: {val:7.1f} mm ({100.0 * val / tot:5.1f}%)")
    lines.append("\nTop excess length (routed - MST):")
    for r in report["top_excess"]:
        lines.append(
            f"  {r['net']:28s} pads={r['pads']:2d} vias={r['vias']:2d} mst={r['mst_mm']:5.1f} "
            f"rlen={r['routed_mm']:5.1f} excess={r['excess_mm']:+5.1f} ({r['ratio']:.2f}x) B={r['bcu_mm']:4.1f} "
            f"refs={','.join(r['refs'][:6])}"
        )
    lines.append("\nTop congestion hotspots (10x10mm, non-GND):")
    for h in report["hotspots"][:8]:
        lines.append(f"  x=[{h['x'][0]:3d},{h['x'][1]:3d}] y=[{h['y'][0]:3d},{h['y'][1]:3d}]: segs={h['segs']:3d} vias={h['vias']:2d}")
    return "\n".join(lines)
