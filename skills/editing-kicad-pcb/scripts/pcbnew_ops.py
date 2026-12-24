"""Headless KiCad 10 pcbnew operations (run with KiCad's bundled Python 3.11)."""

import argparse
import math
import sys
from pathlib import Path

import pcbnew


def resolve_net_code(board: pcbnew.BOARD, net_name: str) -> int:
    """Resolve a net code safely even when KiCad 10 FindNet() returns a raw SwigPyObject (L-017)."""
    net_obj = board.FindNet(net_name)
    if net_obj is not None and hasattr(net_obj, "GetNetCode"):
        code = int(net_obj.GetNetCode())
        if code > 0:
            return code
    for item in board.GetTracks():
        if item.GetNetname() == net_name:
            return int(item.GetNetCode())
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if pad.GetNetname() == net_name:
                return int(pad.GetNetCode())
    sys.exit(f"ERROR: net not found (or raw SwigPyObject with no copper/pad fallback): {net_name!r}")


def _parse_pad_connect(mode: str | None):
    if mode == "solid":
        return pcbnew.ZONE_CONNECTION_FULL
    if mode == "thermal":
        return pcbnew.ZONE_CONNECTION_THERMAL
    return None


def _chamfer_rect_pts(x0: float, y0: float, x1: float, y1: float, chamfer_mm: float) -> list[tuple[float, float]]:
    ch = min(max(chamfer_mm, 0.0), max((x1 - x0) / 2.0 - 0.05, 0.0), max((y1 - y0) / 2.0 - 0.05, 0.0))
    if ch <= 1e-6:
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return [
        (x0 + ch, y0), (x1 - ch, y0), (x1, y0 + ch), (x1, y1 - ch),
        (x1 - ch, y1), (x0 + ch, y1), (x0, y1 - ch), (x0, y0 + ch),
    ]


def _add_rect_zone(
    board: pcbnew.BOARD,
    net_name: str,
    layer_name: str,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    priority: int,
    clearance_mm: float = 0.2,
    min_thickness_mm: float = 0.2,
    island_mode: int = pcbnew.ISLAND_REMOVAL_MODE_ALWAYS,
    chamfer_mm: float = 0.0,
    pad_connect: str | None = None,
    pts: list[tuple[float, float]] | None = None,
) -> None:
    net_code = resolve_net_code(board, net_name)
    layer_id = board.GetLayerID(layer_name)
    if layer_id == pcbnew.UNDEFINED_LAYER:
        sys.exit(f"ERROR: invalid layer: {layer_name}")
    z = pcbnew.ZONE(board)
    z.SetLayer(layer_id)
    z.SetNetCode(net_code)
    z.SetAssignedPriority(priority)
    z.SetIslandRemovalMode(island_mode)
    z.SetLocalClearance(pcbnew.FromMM(clearance_mm))
    z.SetMinThickness(pcbnew.FromMM(min_thickness_mm))
    conn = _parse_pad_connect(pad_connect)
    if conn is not None:
        z.SetPadConnection(conn)
    poly = z.Outline()
    poly.NewOutline()
    verts = pts if pts is not None else _chamfer_rect_pts(x0, y0, x1, y1, chamfer_mm)
    for px, py in verts:
        poly.Append(pcbnew.FromMM(px), pcbnew.FromMM(py))
    board.Add(z)
    assert z.GetNetname() == net_name, f"Zone net mismatch: expected {net_name!r}, got {z.GetNetname()!r}"


def _parse_pts_arg(raw_pts: list[str] | None) -> list[tuple[float, float]] | None:
    if not raw_pts:
        return None
    pts: list[tuple[float, float]] = []
    for tok in raw_pts:
        parts = tok.split(",")
        if len(parts) != 2:
            sys.exit(f"ERROR: invalid --pts vertex {tok!r} (expected x,y)")
        pts.append((float(parts[0]), float(parts[1])))
    if len(pts) < 3:
        sys.exit("ERROR: --pts requires at least 3 vertices")
    return pts


def cmd_add_zone(args: argparse.Namespace) -> None:
    board = pcbnew.LoadBoard(str(args.pcb))
    pts = _parse_pts_arg(args.pts)
    if pts is None and None in (args.x0, args.y0, args.x1, args.y1):
        sys.exit("ERROR: add-zone requires either --x0/--y0/--x1/--y1 or --pts")
    x0, y0, x1, y1 = (args.x0 or 0.0), (args.y0 or 0.0), (args.x1 or 0.0), (args.y1 or 0.0)
    _add_rect_zone(
        board,
        args.net,
        args.layer,
        x0,
        y0,
        x1,
        y1,
        args.priority,
        clearance_mm=args.clearance,
        min_thickness_mm=args.min_thickness,
        island_mode=args.island_mode,
        chamfer_mm=args.chamfer,
        pad_connect=args.pad_connect,
        pts=pts,
    )
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    desc = f"{len(pts)}-pt poly" if pts else f"[{x0},{y0}]-[{x1},{y1}]"
    print(f"Added {args.layer} zone for {args.net!r} {desc} and refilled.")


def _box_gap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


def _rect_overlap_frac(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    area_a = max((a[2] - a[0]) * (a[3] - a[1]), 1e-9)
    return ((ix1 - ix0) * (iy1 - iy0)) / area_a


def cmd_add_power_pour(args: argparse.Namespace) -> None:
    """Auto-generate chamfered outer-layer power/SW polygons around clustered same-net pads."""
    board = pcbnew.LoadBoard(str(args.pcb))
    layer_id = board.GetLayerID(args.layer)
    if layer_id == pcbnew.UNDEFINED_LAYER:
        sys.exit(f"ERROR: invalid layer: {args.layer}")
    eb = board.GetBoardEdgesBoundingBox()
    bx0, by0 = pcbnew.ToMM(eb.GetLeft()) + 0.3, pcbnew.ToMM(eb.GetTop()) + 0.3
    bx1, by1 = pcbnew.ToMM(eb.GetRight()) - 0.3, pcbnew.ToMM(eb.GetBottom()) - 0.3

    existing: list[tuple[str, tuple[float, float, float, float]]] = []
    for z in board.Zones():
        if z.GetIsRuleArea() or not z.IsOnLayer(layer_id):
            continue
        bb = z.GetBoundingBox()
        existing.append((z.GetNetname(), (
            pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop()),
            pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom()),
        )))

    pads_by_net: dict[str, list[tuple[float, float, float, float, str]]] = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        for pd in fp.Pads():
            nn = pd.GetNetname()
            if not nn or nn.upper() == "GND" or nn not in args.nets:
                continue
            if not pd.IsOnLayer(layer_id):
                continue
            bb = pd.GetBoundingBox()
            pads_by_net.setdefault(nn, []).append((
                pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop()),
                pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom()),
                f"{ref}.{pd.GetNumber()}",
            ))

    added = 0
    skipped = 0
    for net in args.nets:
        plist = pads_by_net.get(net, [])
        if not plist:
            print(f"  [skip] {net}: no pads on {args.layer}")
            skipped += 1
            continue
        parent = list(range(len(plist)))

        def _find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i in range(len(plist)):
            for j in range(i + 1, len(plist)):
                if _box_gap(plist[i][:4], plist[j][:4]) <= args.cluster_gap_mm:
                    ri, rj = _find(i), _find(j)
                    if ri != rj:
                        parent[ri] = rj

        clusters: dict[int, list[tuple[float, float, float, float, str]]] = {}
        for i, p in enumerate(plist):
            clusters.setdefault(_find(i), []).append(p)

        for members in clusters.values():
            if len(members) < 2 and not args.include_single:
                skipped += 1
                continue
            x0 = max(bx0, min(m[0] for m in members) - args.pad_margin_mm)
            y0 = max(by0, min(m[1] for m in members) - args.pad_margin_mm)
            x1 = min(bx1, max(m[2] for m in members) + args.pad_margin_mm)
            y1 = min(by1, max(m[3] for m in members) + args.pad_margin_mm)
            rect = (x0, y0, x1, y1)
            if not args.force and any(en == net and _rect_overlap_frac(rect, er) >= 0.5 for en, er in existing):
                print(f"  [skip] {net}: existing {args.layer} zone overlaps [{x0:.2f},{y0:.2f}]-[{x1:.2f},{y1:.2f}]")
                skipped += 1
                continue
            _add_rect_zone(
                board,
                net,
                args.layer,
                x0,
                y0,
                x1,
                y1,
                args.priority,
                clearance_mm=args.clearance,
                min_thickness_mm=args.min_thickness,
                island_mode=pcbnew.ISLAND_REMOVAL_MODE_ALWAYS,
                chamfer_mm=args.chamfer,
                pad_connect=args.pad_connect,
            )
            existing.append((net, rect))
            area = (x1 - x0) * (y1 - y0)
            names = ",".join(m[4] for m in members[:6])
            print(f"  [add] {net} {args.layer} [{x0:.2f},{y0:.2f}]-[{x1:.2f},{y1:.2f}] ({area:.1f}mm2) pads={names}")
            added += 1

    if added > 0 and args.refill:
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    print(f"Auto power pour complete: added={added}, skipped={skipped}, refilled={added > 0 and args.refill}")


def cmd_add_bcu_gnd_pour(args: argparse.Namespace) -> None:
    board = pcbnew.LoadBoard(str(args.pcb))
    bbox = board.GetBoardEdgesBoundingBox()
    inset = args.inset_mm
    x0 = pcbnew.ToMM(bbox.GetLeft()) + inset
    y0 = pcbnew.ToMM(bbox.GetTop()) + inset
    x1 = pcbnew.ToMM(bbox.GetRight()) - inset
    y1 = pcbnew.ToMM(bbox.GetBottom()) - inset
    _add_rect_zone(board, "GND", "B.Cu", x0, y0, x1, y1, args.priority)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    print(f"Added B.Cu GND pour [{x0:.2f},{y0:.2f}]-[{x1:.2f},{y1:.2f}] and refilled.")


def cmd_add_gnd_stitch_vias(args: argparse.Namespace) -> None:
    board = pcbnew.LoadBoard(str(args.pcb))
    gnd_code = resolve_net_code(board, "GND")
    bbox = board.GetBoardEdgesBoundingBox()
    x0 = pcbnew.ToMM(bbox.GetLeft()) + args.inset_mm
    y0 = pcbnew.ToMM(bbox.GetTop()) + args.inset_mm
    x1 = pcbnew.ToMM(bbox.GetRight()) - args.inset_mm
    y1 = pcbnew.ToMM(bbox.GetBottom()) - args.inset_mm

    pad_boxes: list[tuple[float, float, float, float, bool, float, float, float]] = []
    for fp in board.GetFootprints():
        for p in fp.Pads():
            bb = p.GetBoundingBox()
            pp = p.GetPosition()
            ds = p.GetDrillSize()
            hr = max(pcbnew.ToMM(ds.x), pcbnew.ToMM(ds.y)) / 2.0
            is_th = p.GetAttribute() != pcbnew.PAD_ATTRIB_SMD
            pad_boxes.append((
                pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop()),
                pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom()),
                is_th, pcbnew.ToMM(pp.x), pcbnew.ToMM(pp.y), hr,
            ))
    via_obs: list[tuple[float, float, float, float]] = []
    seg_obs: list[tuple[float, float, float, float, float]] = []
    for tr in board.GetTracks():
        if tr.Type() == pcbnew.PCB_VIA_T:
            pos = tr.GetPosition()
            via_obs.append((
                pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y),
                pcbnew.ToMM(tr.GetWidth(pcbnew.F_Cu)) / 2.0,
                pcbnew.ToMM(tr.GetDrillValue()) / 2.0,
            ))
        else:
            s, e = tr.GetStart(), tr.GetEnd()
            seg_obs.append((
                pcbnew.ToMM(s.x), pcbnew.ToMM(s.y),
                pcbnew.ToMM(e.x), pcbnew.ToMM(e.y),
                pcbnew.ToMM(tr.GetWidth()) / 2.0,
            ))

    candidates: list[tuple[float, float]] = []
    x = x0
    while x <= x1 + 1e-6:
        candidates.extend([(x, y0), (x, y1)])
        x += args.pitch_mm
    y = y0 + args.pitch_mm
    while y < y1 - 1e-6:
        candidates.extend([(x0, y), (x1, y)])
        y += args.pitch_mm

    via_r = 0.3
    drill_r = 0.15
    h2h = 0.25
    clr = max(args.clearance_mm, 0.22)
    added = 0
    for cx, cy in candidates:
        blocked = False
        for px0, py0, px1, py1, is_th, hx, hy, hr in pad_boxes:
            if _pt_box_dist(cx, cy, px0, py0, px1, py1) < via_r + clr:
                blocked = True
                break
            if is_th and hr > 0.0 and math.hypot(cx - hx, cy - hy) < drill_r + hr + h2h:
                blocked = True
                break
        if blocked:
            continue
        for vx, vy, vr, dr in via_obs:
            if math.hypot(cx - vx, cy - vy) < max(via_r + vr + clr, drill_r + dr + h2h):
                blocked = True
                break
        if blocked:
            continue
        for ax, ay, bx, by, sr in seg_obs:
            if _pt_seg_dist(cx, cy, ax, ay, bx, by) < via_r + sr + clr:
                blocked = True
                break
        if blocked:
            continue
        via = pcbnew.PCB_VIA(board)
        via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(cx), pcbnew.FromMM(cy)))
        via.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(0.6))
        via.SetDrill(pcbnew.FromMM(0.3))
        board.Add(via)
        via.SetNetCode(gnd_code)
        assert via.GetNetname() == "GND"
        via_obs.append((cx, cy, via_r, drill_r))
        added += 1

    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    print(f"Added {added} perimeter GND stitching via(s) and refilled zones.")


def cmd_add_ep_vias(args: argparse.Namespace) -> None:
    board = pcbnew.LoadBoard(str(args.pcb))
    gnd_code = resolve_net_code(board, "GND")
    existing_vias = [
        (pcbnew.ToMM(tr.GetPosition().x), pcbnew.ToMM(tr.GetPosition().y))
        for tr in board.GetTracks()
        if tr.Type() == pcbnew.PCB_VIA_T and tr.GetNetname() == "GND"
    ]
    existing_vias.extend(
        (pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y))
        for fp in board.GetFootprints()
        for p in fp.Pads()
        if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH and p.GetNetname() == "GND"
    )
    added = 0
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if not ref.startswith("U"):
            continue
        for pad in fp.Pads():
            if pad.GetAttribute() != pcbnew.PAD_ATTRIB_SMD or pad.GetNetname() != "GND":
                continue
            sx, sy = pcbnew.ToMM(pad.GetSize().x), pcbnew.ToMM(pad.GetSize().y)
            if sx < 2.0 or sy < 2.0:
                continue
            cx, cy = pcbnew.ToMM(pad.GetPosition().x), pcbnew.ToMM(pad.GetPosition().y)
            ang = math.radians(pad.GetOrientationDegrees())
            # Effective axis-aligned box in footprint coordinates rotated by ang
            w_eff = abs(sx * math.cos(ang)) + abs(sy * math.sin(ang))
            h_eff = abs(sx * math.sin(ang)) + abs(sy * math.cos(ang))
            inside = [
                (vx, vy)
                for vx, vy in existing_vias
                if abs(vx - cx) <= w_eff / 2.0 and abs(vy - cy) <= h_eff / 2.0
            ]
            if len(inside) >= args.min_vias:
                continue
            usable_w = max(0.0, sx - 2.0 * args.edge_margin_mm)
            usable_h = max(0.0, sy - 2.0 * args.edge_margin_mm)
            nx = max(1, int(usable_w // args.pitch_mm) + 1) if usable_w > 0 else 1
            ny = max(1, int(usable_h // args.pitch_mm) + 1) if usable_h > 0 else 1
            xs = [0.0] if nx == 1 else [(-usable_w / 2.0 + i * usable_w / (nx - 1)) for i in range(nx)]
            ys = [0.0] if ny == 1 else [(-usable_h / 2.0 + j * usable_h / (ny - 1)) for j in range(ny)]
            ca, sa = math.cos(ang), math.sin(ang)
            for lx in xs:
                for ly in ys:
                    vx = cx + lx * ca + ly * sa
                    vy = cy - lx * sa + ly * ca
                    if any(math.hypot(vx - ox, vy - oy) < args.pitch_mm * 0.7 for ox, oy in existing_vias):
                        continue
                    via = pcbnew.PCB_VIA(board)
                    via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(vy)))
                    via.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(args.via_size_mm))
                    via.SetDrill(pcbnew.FromMM(args.via_drill_mm))
                    board.Add(via)
                    via.SetNetCode(gnd_code)
                    assert via.GetNetname() == "GND"
                    existing_vias.append((vx, vy))
                    added += 1
    if added:
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    print(f"Added {added} exposed-pad thermal GND via(s).")


def cmd_strip_fcu_gnd_pour(args: argparse.Namespace) -> None:
    board = pcbnew.LoadBoard(str(args.pcb))
    gnd_code = resolve_net_code(board, "GND")

    fcu_id = board.GetLayerID("F.Cu")
    gnd_vias = [
        (pcbnew.ToMM(tr.GetPosition().x), pcbnew.ToMM(tr.GetPosition().y))
        for tr in board.GetTracks()
        if tr.Type() == pcbnew.PCB_VIA_T and tr.GetNetname() == "GND"
    ]
    gnd_tht = [
        (pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y))
        for fp in board.GetFootprints()
        for p in fp.Pads()
        if p.GetNetname() == "GND" and p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
    ]
    # Build connected GND anchor graph on F.Cu (tracks + vias + THT pads)
    fcu_gnd_segs = [
        (
            (pcbnew.ToMM(tr.GetStart().x), pcbnew.ToMM(tr.GetStart().y)),
            (pcbnew.ToMM(tr.GetEnd().x), pcbnew.ToMM(tr.GetEnd().y)),
        )
        for tr in board.GetTracks()
        if tr.GetClass() == "PCB_TRACK" and tr.GetNetname() == "GND" and tr.GetLayer() == fcu_id
    ]
    anchors = set((round(x, 2), round(y, 2)) for x, y in (gnd_vias + gnd_tht))
    # Propagate anchored status across F.Cu GND segments
    changed = True
    while changed:
        changed = False
        for (x1, y1), (x2, y2) in fcu_gnd_segs:
            k1 = (round(x1, 2), round(y1, 2))
            k2 = (round(x2, 2), round(y2, 2))
            h1 = any(math.hypot(x1 - ax, y1 - ay) <= 0.25 for ax, ay in anchors)
            h2 = any(math.hypot(x2 - ax, y2 - ay) <= 0.25 for ax, ay in anchors)
            if h1 and not h2:
                anchors.add(k2)
                changed = True
            elif h2 and not h1:
                anchors.add(k1)
                changed = True

    # Collect other-net obstacles on F.Cu/B.Cu for safe via drop
    other_pts: list[tuple[float, float, float]] = []
    for fp in board.GetFootprints():
        for p in fp.Pads():
            if p.GetNetname() == "GND":
                continue
            r = max(pcbnew.ToMM(p.GetSize().x), pcbnew.ToMM(p.GetSize().y)) / 2.0
            other_pts.append((pcbnew.ToMM(p.GetPosition().x), pcbnew.ToMM(p.GetPosition().y), r))
    other_segs: list[tuple[float, float, float, float, float]] = []
    for tr in board.GetTracks():
        if tr.GetNetname() == "GND":
            continue
        if tr.Type() == pcbnew.PCB_VIA_T:
            other_pts.append((pcbnew.ToMM(tr.GetPosition().x), pcbnew.ToMM(tr.GetPosition().y), pcbnew.ToMM(tr.GetWidth(fcu_id)) / 2.0))
        elif tr.GetClass() == "PCB_TRACK":
            other_segs.append((
                pcbnew.ToMM(tr.GetStart().x), pcbnew.ToMM(tr.GetStart().y),
                pcbnew.ToMM(tr.GetEnd().x), pcbnew.ToMM(tr.GetEnd().y),
                pcbnew.ToMM(tr.GetWidth()) / 2.0,
            ))

    def _clear(vx: float, vy: float, px: float, py: float) -> bool:
        via_r = args.via_size_mm / 2.0 + 0.22
        for ox, oy, r in other_pts:
            if math.hypot(vx - ox, vy - oy) < via_r + r:
                return False
        for x1, y1, x2, y2, hw in other_segs:
            dx, dy = x2 - x1, y2 - y1
            l2 = dx * dx + dy * dy
            t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((vx - x1) * dx + (vy - y1) * dy) / l2))
            if math.hypot(vx - (x1 + t * dx), vy - (y1 + t * dy)) < via_r + hw:
                return False
        for (gx1, gy1), (gx2, gy2) in fcu_gnd_segs:
            dx, dy = gx2 - gx1, gy2 - gy1
            l2 = dx * dx + dy * dy
            t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((vx - gx1) * dx + (vy - gy1) * dy) / l2))
            if math.hypot(vx - (gx1 + t * dx), vy - (gy1 + t * dy)) < 0.45 and math.hypot(vx - px, vy - py) > 0.3:
                return False
        return True

    vias_added = 0
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if pad.GetAttribute() != pcbnew.PAD_ATTRIB_SMD or pad.GetNetname() != "GND":
                continue
            if not pad.IsOnLayer(fcu_id):
                continue
            px, py = pcbnew.ToMM(pad.GetPosition().x), pcbnew.ToMM(pad.GetPosition().y)
            sx, sy = pcbnew.ToMM(pad.GetSize().x), pcbnew.ToMM(pad.GetSize().y)
            reach = max(sx, sy) / 2.0 + 0.35
            if any(math.hypot(px - ax, py - ay) <= reach for ax, ay in anchors):
                continue
            # Also check if pad overlaps any F.Cu GND segment endpoint
            if any(
                math.hypot(px - qx, py - qy) <= reach
                for p1, p2 in fcu_gnd_segs
                for qx, qy in (p1, p2)
                if any(math.hypot(qx - ax, qy - ay) <= 0.35 for ax, ay in anchors)
            ):
                continue
            # Try placing a tight GND via + F.Cu bridge around the pad
            placed = False
            for rad in (0.75, 0.95, 1.2, 1.5, 1.8):
                for deg in range(0, 360, 45):
                    vx = px + rad * math.cos(math.radians(deg))
                    vy = py + rad * math.sin(math.radians(deg))
                    if _clear(vx, vy, px, py):
                        via = pcbnew.PCB_VIA(board)
                        via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(vy)))
                        via.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(args.via_size_mm))
                        via.SetDrill(pcbnew.FromMM(args.via_drill_mm))
                        board.Add(via)
                        via.SetNetCode(gnd_code)
                        assert via.GetNetname() == "GND"
                        trk = pcbnew.PCB_TRACK(board)
                        trk.SetLayer(fcu_id)
                        trk.SetWidth(pcbnew.FromMM(0.35))
                        trk.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(py)))
                        trk.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(vy)))
                        board.Add(trk)
                        trk.SetNetCode(gnd_code)
                        assert trk.GetNetname() == "GND"
                        anchors.add((round(vx, 2), round(vy, 2)))
                        anchors.add((round(px, 2), round(py, 2)))
                        vias_added += 1
                        placed = True
                        break
                if placed:
                    break

    removed_zones = 0
    for z in list(board.Zones()):
        if z.GetNetname() == "GND" and z.IsOnLayer(fcu_id):
            board.Remove(z)
            removed_zones += 1
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    print(f"Dropped {vias_added} GND via fanout(s), removed {removed_zones} F.Cu GND zone(s), and refilled.")


def cmd_inspect_zones(args: argparse.Namespace) -> None:
    board = pcbnew.LoadBoard(str(args.pcb))
    zones = list(board.Zones())
    print(f"Zones ({len(zones)}):")
    for idx, z in enumerate(zones):
        layers = [board.GetLayerName(lid) for lid in z.GetLayerSet().Seq()]
        if args.layer and args.layer not in layers:
            continue
        net = z.GetNetname()
        if args.net and args.net != net:
            continue
        bb = z.GetBoundingBox()
        x0, y0 = pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop())
        x1, y1 = pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom())
        out = z.Outline()
        nverts = sum(out.Outline(i).PointCount() for i in range(out.OutlineCount()))
        print(
            f"  [{idx}] net={net!r} layers={','.join(layers)} prio={z.GetAssignedPriority()} "
            f"clr={pcbnew.ToMM(z.GetLocalClearance()):.3f} min_t={pcbnew.ToMM(z.GetMinThickness()):.3f} "
            f"island={z.GetIslandRemovalMode()} verts={nverts} bbox=[{x0:.2f},{y0:.2f},{x1:.2f},{y1:.2f}]"
        )
        if args.verts and out.OutlineCount():
            c = out.Outline(0)
            pts = [(pcbnew.ToMM(c.CPoint(k).x), pcbnew.ToMM(c.CPoint(k).y)) for k in range(c.PointCount())]
            print("       pts=" + " ".join(f"({px:.2f},{py:.2f})" for px, py in pts))


def cmd_edit_zone(args: argparse.Namespace) -> None:
    board = pcbnew.LoadBoard(str(args.pcb))
    zones = list(board.Zones())
    if args.index < 0 or args.index >= len(zones):
        sys.exit(f"ERROR: zone index {args.index} out of range (0..{len(zones)-1})")
    z = zones[args.index]
    if args.net is not None:
        nc = resolve_net_code(board, args.net)
        z.SetNetCode(nc)
        assert z.GetNetname() == args.net
    if args.priority is not None:
        z.SetAssignedPriority(args.priority)
    if args.clearance is not None:
        z.SetLocalClearance(pcbnew.FromMM(args.clearance))
    if args.min_thickness is not None:
        z.SetMinThickness(pcbnew.FromMM(args.min_thickness))
    if args.island_mode is not None:
        z.SetIslandRemovalMode(args.island_mode)
    if args.rect is not None:
        x0, y0, x1, y1 = args.rect
        ch = args.chamfer
        out = z.Outline()
        out.RemoveAllContours()
        out.NewOutline()
        if ch > 0:
            pts = [
                (x0 + ch, y0), (x1 - ch, y0), (x1, y0 + ch), (x1, y1 - ch),
                (x1 - ch, y1), (x0 + ch, y1), (x0, y1 - ch), (x0, y0 + ch),
            ]
        else:
            pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        for px, py in pts:
            out.Append(pcbnew.FromMM(px), pcbnew.FromMM(py))
    if args.refill:
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    print(f"Updated zone [{args.index}] net={z.GetNetname()!r} prio={z.GetAssignedPriority()} refilled={args.refill}")


def cmd_check_power_pads(args: argparse.Namespace) -> None:
    board = pcbnew.LoadBoard(str(args.pcb))
    wanted = set(args.nets)
    tol_nm = pcbnew.FromMM(0.05)
    vias_by_net: dict[str, list[tuple[int, int]]] = {}
    segs_by_net: dict[str, list[tuple[int, int, int, int]]] = {}
    for tr in board.GetTracks():
        nn = tr.GetNetname()
        if wanted and nn not in wanted:
            continue
        if tr.Type() == pcbnew.PCB_VIA_T:
            p = tr.GetPosition()
            vias_by_net.setdefault(nn, []).append((p.x, p.y))
        elif tr.GetClass() == "PCB_TRACK":
            s, e = tr.GetStart(), tr.GetEnd()
            segs_by_net.setdefault(nn, []).append((s.x, s.y, e.x, e.y))

    unconnected_plane = 0
    for fp in sorted(board.GetFootprints(), key=lambda f: f.GetReference()):
        ref = fp.GetReference()
        for pd in fp.Pads():
            nn = pd.GetNetname()
            if not nn or (wanted and nn not in wanted):
                continue
            p = pd.GetPosition()
            is_pth = pd.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
            has_via = any(math.hypot(p.x - vx, p.y - vy) <= tol_nm + max(pd.GetSize().x, pd.GetSize().y) / 2 for vx, vy in vias_by_net.get(nn, []))
            has_seg = any(
                math.hypot(p.x - sx, p.y - sy) <= tol_nm or math.hypot(p.x - ex, p.y - ey) <= tol_nm
                for sx, sy, ex, ey in segs_by_net.get(nn, [])
            )
            if not is_pth and not has_via and not has_seg:
                unconnected_plane += 1
                print(f"  NO-FANOUT {ref}.{pd.GetNumber()} [{nn}] @ ({pcbnew.ToMM(p.x):.2f}, {pcbnew.ToMM(p.y):.2f})")
            elif args.all:
                tag = "PTH" if is_pth else ("VIA" if has_via else "SEG")
                print(f"  OK({tag:3s})   {ref}.{pd.GetNumber()} [{nn}] @ ({pcbnew.ToMM(p.x):.2f}, {pcbnew.ToMM(p.y):.2f})")
    print(f"Power pads lacking local fanout/via/PTH: {unconnected_plane}")


def _pt_seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    len2 = dx * dx + dy * dy
    if len2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _segs_intersect(ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float) -> bool:
    o1 = _orient(ax, ay, bx, by, cx, cy)
    o2 = _orient(ax, ay, bx, by, dx, dy)
    o3 = _orient(cx, cy, dx, dy, ax, ay)
    o4 = _orient(cx, cy, dx, dy, bx, by)
    return (o1 * o2 < 0.0 and o3 * o4 < 0.0)


def _seg_seg_dist(ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float) -> float:
    if _segs_intersect(ax, ay, bx, by, cx, cy, dx, dy):
        return 0.0
    return min(
        _pt_seg_dist(ax, ay, cx, cy, dx, dy),
        _pt_seg_dist(bx, by, cx, cy, dx, dy),
        _pt_seg_dist(cx, cy, ax, ay, bx, by),
        _pt_seg_dist(dx, dy, ax, ay, bx, by),
    )


def _pt_box_dist(px: float, py: float, x0: float, y0: float, x1: float, y1: float) -> float:
    dx = max(x0 - px, 0.0, px - x1)
    dy = max(y0 - py, 0.0, py - y1)
    return math.hypot(dx, dy)


def _seg_box_dist(ax: float, ay: float, bx: float, by: float, x0: float, y0: float, x1: float, y1: float) -> float:
    if (x0 <= ax <= x1 and y0 <= ay <= y1) or (x0 <= bx <= x1 and y0 <= by <= y1):
        return 0.0
    edges = (
        (x0, y0, x1, y0),
        (x1, y0, x1, y1),
        (x1, y1, x0, y1),
        (x0, y1, x0, y0),
    )
    return min(_seg_seg_dist(ax, ay, bx, by, ex0, ey0, ex1, ey1) for ex0, ey0, ex1, ey1 in edges)


def cmd_fanout_pads(args: argparse.Namespace) -> None:
    """Drop clearance-checked short stub + through-via fanouts for SMD pads on target net(s)."""
    board = pcbnew.LoadBoard(str(args.pcb))
    eb = board.GetBoardEdgesBoundingBox()
    bx0, by0 = pcbnew.ToMM(eb.GetLeft()) + 0.5, pcbnew.ToMM(eb.GetTop()) + 0.5
    bx1, by1 = pcbnew.ToMM(eb.GetRight()) - 0.5, pcbnew.ToMM(eb.GetBottom()) - 0.5

    net_codes = {n: resolve_net_code(board, n) for n in args.nets}
    refs_filter = set(args.refs or [])
    via_r = args.via_size / 2.0
    via_drill_r = args.via_drill / 2.0
    stub_r = args.stub_width / 2.0
    clr = max(args.clearance_mm, 0.22)
    h2h = 0.25

    pad_boxes: list[tuple[float, float, float, float, str, str, bool, float, float, float]] = []
    # (x0, y0, x1, y1, net, key, is_th, hx, hy, hr)
    via_obs: list[tuple[float, float, float, float, str]] = []
    # (x, y, copper_r, drill_r, net)
    seg_obs: list[tuple[float, float, float, float, float, int, str]] = []
    # (ax, ay, bx, by, half_w, layer_id, net)

    for fp in board.GetFootprints():
        ref = fp.GetReference()
        for pd in fp.Pads():
            bb = pd.GetBoundingBox()
            x0, y0 = pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop())
            x1, y1 = pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom())
            pp = pd.GetPosition()
            hx, hy = pcbnew.ToMM(pp.x), pcbnew.ToMM(pp.y)
            ds = pd.GetDrillSize()
            hr = max(pcbnew.ToMM(ds.x), pcbnew.ToMM(ds.y)) / 2.0
            is_th = pd.GetAttribute() != pcbnew.PAD_ATTRIB_SMD
            pad_boxes.append((x0, y0, x1, y1, pd.GetNetname(), f"{ref}.{pd.GetNumber()}:{hx:.3f},{hy:.3f}", is_th, hx, hy, hr))

    for tr in board.GetTracks():
        nn = tr.GetNetname()
        if tr.Type() == pcbnew.PCB_VIA_T:
            p = tr.GetPosition()
            via_obs.append((
                pcbnew.ToMM(p.x),
                pcbnew.ToMM(p.y),
                pcbnew.ToMM(tr.GetWidth(pcbnew.F_Cu)) / 2.0,
                pcbnew.ToMM(tr.GetDrillValue()) / 2.0,
                nn,
            ))
        else:
            a, b = tr.GetStart(), tr.GetEnd()
            seg_obs.append((
                pcbnew.ToMM(a.x),
                pcbnew.ToMM(a.y),
                pcbnew.ToMM(b.x),
                pcbnew.ToMM(b.y),
                pcbnew.ToMM(tr.GetWidth()) / 2.0,
                int(tr.GetLayer()),
                nn,
            ))

    def _pad_connected(x0: float, y0: float, x1: float, y1: float, layer_id: int, nn: str) -> bool:
        for vx, vy, vr, _dr, vn in via_obs:
            if vn == nn and _pt_box_dist(vx, vy, x0, y0, x1, y1) <= vr + 0.05:
                return True
        for ax, ay, bx, by, sr, lid, sn in seg_obs:
            if sn == nn and lid == layer_id and _seg_box_dist(ax, ay, bx, by, x0, y0, x1, y1) <= sr + 0.05:
                return True
        return False

    def _site_clear(px: float, py: float, vx: float, vy: float, pad_layer: int, pad_key: str, nn: str) -> bool:
        if not (bx0 <= vx <= bx1 and by0 <= vy <= by1):
            return False
        for x0, y0, x1, y1, pn, pkey, is_th, hx, hy, hr in pad_boxes:
            if pkey == pad_key:
                continue
            if is_th and hr > 0.0 and math.hypot(vx - hx, vy - hy) < via_drill_r + hr + h2h:
                return False
            if pn == nn and not is_th:
                continue
            if _pt_box_dist(vx, vy, x0, y0, x1, y1) < via_r + clr:
                return False
            if _seg_box_dist(px, py, vx, vy, x0, y0, x1, y1) < stub_r + clr:
                return False
        for ox, oy, orad, odr, _on in via_obs:
            if math.hypot(vx - ox, vy - oy) < max(via_r + orad + clr, via_drill_r + odr + h2h):
                return False
            if _pt_seg_dist(ox, oy, px, py, vx, vy) < stub_r + orad + clr:
                return False
        for ax, ay, bx, by, sr, lid, sn in seg_obs:
            if _pt_seg_dist(vx, vy, ax, ay, bx, by) < via_r + sr + clr:
                return False
            if lid == pad_layer and sn != nn and _seg_seg_dist(px, py, vx, vy, ax, ay, bx, by) < stub_r + sr + clr:
                return False
        return True

    placed = 0
    skipped = 0
    dirs = [(math.cos(math.radians(a)), math.sin(math.radians(a))) for a in range(0, 360, 45)]
    for fp in sorted(board.GetFootprints(), key=lambda f: f.GetReference()):
        ref = fp.GetReference()
        if refs_filter and ref not in refs_filter:
            continue
        for pd in fp.Pads():
            nn = pd.GetNetname()
            if nn not in net_codes or pd.GetAttribute() != pcbnew.PAD_ATTRIB_SMD:
                continue
            pp = pd.GetPosition()
            px, py = pcbnew.ToMM(pp.x), pcbnew.ToMM(pp.y)
            bb = pd.GetBoundingBox()
            x0, y0 = pcbnew.ToMM(bb.GetLeft()), pcbnew.ToMM(bb.GetTop())
            x1, y1 = pcbnew.ToMM(bb.GetRight()), pcbnew.ToMM(bb.GetBottom())
            pad_layer = int(pd.GetLayerSet().Seq()[0])
            pad_key = f"{ref}.{pd.GetNumber()}:{px:.3f},{py:.3f}"
            if _pad_connected(x0, y0, x1, y1, pad_layer, nn):
                continue

            chosen = None
            for dist in (0.65, 0.85, 1.05, 1.30, 1.55, 1.85, 2.20, 2.60, 3.00):
                for dx, dy in dirs:
                    vx, vy = px + dx * dist, py + dy * dist
                    if _site_clear(px, py, vx, vy, pad_layer, pad_key, nn):
                        chosen = (vx, vy)
                        break
                if chosen:
                    break
            if not chosen:
                skipped += 1
                print(f"  SKIP {ref}.{pd.GetNumber()} [{nn}] @ ({px:.2f}, {py:.2f}) (no clear site)")
                continue
            vx, vy = chosen
            seg = pcbnew.PCB_TRACK(board)
            seg.SetLayer(pad_layer)
            seg.SetWidth(pcbnew.FromMM(args.stub_width))
            seg.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(py)))
            seg.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(vy)))
            board.Add(seg)
            seg.SetNetCode(net_codes[nn])
            assert seg.GetNetname() == nn

            via = pcbnew.PCB_VIA(board)
            via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(vx), pcbnew.FromMM(vy)))
            via.SetWidth(pcbnew.F_Cu, pcbnew.FromMM(args.via_size))
            via.SetDrill(pcbnew.FromMM(args.via_drill))
            via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
            board.Add(via)
            via.SetNetCode(net_codes[nn])
            assert via.GetNetname() == nn

            via_obs.append((vx, vy, via_r, via_drill_r, nn))
            seg_obs.append((px, py, vx, vy, stub_r, pad_layer, nn))
            placed += 1
            print(f"  ADD  {ref}.{pd.GetNumber()} [{nn}] -> via ({vx:.2f}, {vy:.2f})")

    if args.refill and placed:
        pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    print(f"Fanout complete: placed={placed}, skipped={skipped}")


def main() -> None:
    parser = argparse.ArgumentParser(description="KiCad 10 pcbnew zone & stitching operations.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    az = sub.add_parser("add-zone")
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
    az.add_argument("--out", type=Path, default=None)

    ap = sub.add_parser("add-power-pour")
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
    ap.add_argument("--out", type=Path, default=None)

    bp = sub.add_parser("add-bcu-gnd-pour")
    bp.add_argument("pcb", type=Path)
    bp.add_argument("--inset-mm", type=float, default=0.3)
    bp.add_argument("--priority", type=int, default=0)
    bp.add_argument("--out", type=Path, default=None)

    sv = sub.add_parser("add-gnd-stitch-vias")
    sv.add_argument("pcb", type=Path)
    sv.add_argument("--pitch-mm", type=float, default=6.0)
    sv.add_argument("--inset-mm", type=float, default=2.0)
    sv.add_argument("--clearance-mm", type=float, default=1.5)
    sv.add_argument("--out", type=Path, default=None)

    ep = sub.add_parser("add-ep-vias")
    ep.add_argument("pcb", type=Path)
    ep.add_argument("--pitch-mm", type=float, default=1.0)
    ep.add_argument("--edge-margin-mm", type=float, default=0.45)
    ep.add_argument("--min-vias", type=int, default=4)
    ep.add_argument("--via-size-mm", type=float, default=0.6)
    ep.add_argument("--via-drill-mm", type=float, default=0.3)
    ep.add_argument("--out", type=Path, default=None)

    sf = sub.add_parser("strip-fcu-gnd-pour")
    sf.add_argument("pcb", type=Path)
    sf.add_argument("--via-size-mm", type=float, default=0.6)
    sf.add_argument("--via-drill-mm", type=float, default=0.3)
    sf.add_argument("--out", type=Path, default=None)

    iz = sub.add_parser("inspect-zones")
    iz.add_argument("pcb", type=Path)
    iz.add_argument("--net", default=None)
    iz.add_argument("--layer", default=None)
    iz.add_argument("--verts", action="store_true")

    ez = sub.add_parser("edit-zone")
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
    ez.add_argument("--out", type=Path, default=None)

    cpp = sub.add_parser("check-power-pads")
    cpp.add_argument("pcb", type=Path)
    cpp.add_argument("--nets", nargs="+", required=True)
    cpp.add_argument("--all", action="store_true")

    fp_cmd = sub.add_parser("fanout-pads")
    fp_cmd.add_argument("pcb", type=Path)
    fp_cmd.add_argument("--nets", nargs="+", required=True)
    fp_cmd.add_argument("--refs", nargs="*", default=[])
    fp_cmd.add_argument("--stub-width", type=float, default=0.25)
    fp_cmd.add_argument("--via-size", type=float, default=0.6)
    fp_cmd.add_argument("--via-drill", type=float, default=0.3)
    fp_cmd.add_argument("--clearance-mm", type=float, default=0.2)
    fp_cmd.add_argument("--refill", action="store_true")
    fp_cmd.add_argument("--out", type=Path, default=None)

    args = parser.parse_args()
    {
        "add-zone": cmd_add_zone,
        "add-power-pour": cmd_add_power_pour,
        "add-bcu-gnd-pour": cmd_add_bcu_gnd_pour,
        "add-gnd-stitch-vias": cmd_add_gnd_stitch_vias,
        "add-ep-vias": cmd_add_ep_vias,
        "strip-fcu-gnd-pour": cmd_strip_fcu_gnd_pour,
        "inspect-zones": cmd_inspect_zones,
        "edit-zone": cmd_edit_zone,
        "check-power-pads": cmd_check_power_pads,
        "fanout-pads": cmd_fanout_pads,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
