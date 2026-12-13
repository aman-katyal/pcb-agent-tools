#!/usr/bin/env python3
"""STEP assembly bounding-box & radial clearance inspector via trimesh + cascadio (OpenCASCADE).

Requires 64-bit Python with trimesh + cascadio installed (e.g., KiCad 10's bundled Python:
`%LOCALAPPDATA%\\Programs\\KiCad\\10.0\\bin\\python.exe`).
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import trimesh


def to_mm_scale(scene: trimesh.Scene) -> float:
    units = (scene.units or "").lower()
    if units in ("m", "meter", "meters", "metre", "metres"):
        return 1000.0
    if units in ("cm", "centimeter", "centimeters"):
        return 10.0
    if units in ("in", "inch", "inches"):
        return 25.4
    if units in ("mm", "millimeter", "millimeters"):
        return 1.0
    return 1000.0 if float(np.max(scene.extents)) < 5.0 else 1.0


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect STEP assembly via trimesh + cascadio.")
    parser.add_argument("step_file", type=Path, help="Path to .step / .stp file")
    parser.add_argument("--tube-id", type=float, default=120.65, help="Hull inner diameter in mm")
    parser.add_argument("--flange-bore", type=float, default=107.95, help="Flange bore diameter in mm")
    parser.add_argument("--center", default=None, help="Optional hull centerline 'x,y' in mm")
    parser.add_argument(
        "--filter",
        default="X19-Float-Board,RFM95,board1,436500200,flange,endcap,antenna,feet",
        help="Comma-separated node name substrings to print radial clearances for",
    )
    args = parser.parse_args()

    scene = trimesh.load(str(args.step_file))
    if not isinstance(scene, trimesh.Scene):
        scene = trimesh.Scene(scene)

    scale = to_mm_scale(scene)
    bmin, bmax = scene.bounds * scale
    ext = scene.extents * scale
    print(f"=== FULL ASSEMBLY BBOX ({args.step_file.name}, units={scene.units}, scale={scale:g}) ===")
    for ax, i in (("X", 0), ("Y", 1), ("Z", 2)):
        print(f"  {ax}: [{bmin[i]:7.2f}, {bmax[i]:7.2f}] span={ext[i]:7.2f} mm ({ext[i]/10:6.2f} cm)")

    # Collect per-node world bounds
    node_bounds: list[tuple[str, np.ndarray, np.ndarray, float]] = []
    if args.center:
        xc, yc = (float(v) for v in args.center.split(","))
    else:
        flanges = [n for n in scene.graph.nodes_geometry if "flange" in n.lower()]
        if flanges:
            pts = np.vstack([
                trimesh.transform_points(scene.geometry[scene.graph[n][1]].vertices, scene.graph[n][0])
                for n in flanges
            ]) * scale
            xc = float((pts[:, 0].min() + pts[:, 0].max()) / 2.0)
            yc = float((pts[:, 1].min() + pts[:, 1].max()) / 2.0)
        else:
            xc, yc = float((bmin[0] + bmax[0]) / 2.0), float((bmin[1] + bmax[1]) / 2.0)

    r_tube, r_bore = args.tube_id / 2.0, args.flange_bore / 2.0
    print(f"\nHull centerline: ({xc:.2f}, {yc:.2f}) mm | Tube R={r_tube:.3f} mm | Bore R={r_bore:.3f} mm")

    filters = [f.strip().lower() for f in args.filter.split(",") if f.strip()]
    for node in sorted(scene.graph.nodes_geometry):
        if filters and not any(f in node.lower() for f in filters):
            continue
        xform, geom_name = scene.graph[node]
        geom = scene.geometry[geom_name]
        verts = trimesh.transform_points(geom.vertices, xform) * scale
        vmin, vmax = verts.min(axis=0), verts.max(axis=0)
        rmax = float(np.hypot(verts[:, 0] - xc, verts[:, 1] - yc).max())
        node_bounds.append((node, vmin, vmax, rmax))

    print(f"\n=== MATCHED NODES ({len(node_bounds)}) ===")
    for node, vmin, vmax, rmax in node_bounds:
        print(
            f"  {node:42s} | Z:[{vmin[2]:7.2f},{vmax[2]:7.2f}] | R_max={rmax:6.2f} "
            f"| tube_clr={r_tube - rmax:+6.2f} | bore_clr={r_bore - rmax:+6.2f}"
        )


if __name__ == "__main__":
    main()
