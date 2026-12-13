"""Headless KiCad 10 pcbnew operations (run with KiCad's bundled Python 3.11)."""

import argparse
import math
import sys
from pathlib import Path

import pcbnew


def _add_rect_zone(board: pcbnew.BOARD, net_name: str, layer_name: str, x0: float, y0: float, x1: float, y1: float, priority: int) -> None:
    net = board.FindNet(net_name)
    if not net:
        sys.exit(f"ERROR: net not found: {net_name}")
    layer_id = board.GetLayerID(layer_name)
    if layer_id == pcbnew.UNDEFINED_LAYER:
        sys.exit(f"ERROR: invalid layer: {layer_name}")
    z = pcbnew.ZONE(board)
    z.SetLayer(layer_id)
    z.SetNet(net)
    z.SetAssignedPriority(priority)
    z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_ALWAYS)
    z.SetLocalClearance(pcbnew.FromMM(0.2))
    z.SetMinThickness(pcbnew.FromMM(0.2))
    poly = z.Outline()
    poly.NewOutline()
    for px, py in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        poly.Append(pcbnew.FromMM(px), pcbnew.FromMM(py))
    board.Add(z)


def cmd_add_zone(args: argparse.Namespace) -> None:
    board = pcbnew.LoadBoard(str(args.pcb))
    _add_rect_zone(board, args.net, args.layer, args.x0, args.y0, args.x1, args.y1, args.priority)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    print(f"Added {args.layer} zone for {args.net!r} [{args.x0},{args.y0}]-[{args.x1},{args.y1}] and refilled.")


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
    gnd = board.FindNet("GND")
    if not gnd:
        sys.exit("ERROR: GND net not found")
    bbox = board.GetBoardEdgesBoundingBox()
    x0 = pcbnew.ToMM(bbox.GetLeft()) + args.inset_mm
    y0 = pcbnew.ToMM(bbox.GetTop()) + args.inset_mm
    x1 = pcbnew.ToMM(bbox.GetRight()) - args.inset_mm
    y1 = pcbnew.ToMM(bbox.GetBottom()) - args.inset_mm

    obstacles: list[tuple[float, float]] = []
    for fp in board.GetFootprints():
        for p in fp.Pads():
            pos = p.GetPosition()
            obstacles.append((pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y)))
    for tr in board.GetTracks():
        if tr.Type() == pcbnew.PCB_VIA_T:
            pos = tr.GetPosition()
            obstacles.append((pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y)))
        else:
            s, e = tr.GetStart(), tr.GetEnd()
            obstacles.append((pcbnew.ToMM(s.x), pcbnew.ToMM(s.y)))
            obstacles.append((pcbnew.ToMM(e.x), pcbnew.ToMM(e.y)))
            obstacles.append(((pcbnew.ToMM(s.x) + pcbnew.ToMM(e.x)) / 2, (pcbnew.ToMM(s.y) + pcbnew.ToMM(e.y)) / 2))

    candidates: list[tuple[float, float]] = []
    x = x0
    while x <= x1 + 1e-6:
        candidates.extend([(x, y0), (x, y1)])
        x += args.pitch_mm
    y = y0 + args.pitch_mm
    while y < y1 - 1e-6:
        candidates.extend([(x0, y), (x1, y)])
        y += args.pitch_mm

    added = 0
    for cx, cy in candidates:
        if any(math.hypot(cx - ox, cy - oy) < args.clearance_mm for ox, oy in obstacles):
            continue
        via = pcbnew.PCB_VIA(board)
        via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(cx), pcbnew.FromMM(cy)))
        via.SetWidth(pcbnew.FromMM(0.6))
        via.SetDrill(pcbnew.FromMM(0.3))
        via.SetNet(gnd)
        board.Add(via)
        obstacles.append((cx, cy))
        added += 1

    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    board.Save(str(args.out or args.pcb))
    print(f"Added {added} perimeter GND stitching via(s) and refilled zones.")


def main() -> None:
    parser = argparse.ArgumentParser(description="KiCad 10 pcbnew zone & stitching operations.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    az = sub.add_parser("add-zone")
    az.add_argument("pcb", type=Path)
    az.add_argument("--net", required=True)
    az.add_argument("--layer", default="F.Cu")
    az.add_argument("--x0", type=float, required=True)
    az.add_argument("--y0", type=float, required=True)
    az.add_argument("--x1", type=float, required=True)
    az.add_argument("--y1", type=float, required=True)
    az.add_argument("--priority", type=int, default=1)
    az.add_argument("--out", type=Path, default=None)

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

    args = parser.parse_args()
    {"add-zone": cmd_add_zone, "add-bcu-gnd-pour": cmd_add_bcu_gnd_pour, "add-gnd-stitch-vias": cmd_add_gnd_stitch_vias}[args.cmd](args)


if __name__ == "__main__":
    main()
