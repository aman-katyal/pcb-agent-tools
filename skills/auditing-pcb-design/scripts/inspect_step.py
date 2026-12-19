#!/usr/bin/env python3
"""STEP assembly bounding-box & radial clearance inspector via trimesh + cascadio (OpenCASCADE).

Requires 64-bit Python with trimesh + cascadio installed (e.g., KiCad 10's bundled Python:
`%LOCALAPPDATA%\\Programs\\KiCad\\10.0\\bin\\python.exe`).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import io
import math
import os
from pathlib import Path
import re
import sys

try:
    import cascadio
except ImportError:
    cascadio = None  # type: ignore[assignment]

try:
    import numpy as np
    import trimesh
except ImportError as exc:
    np = None  # type: ignore[assignment]
    trimesh = None  # type: ignore[assignment]
    _IMPORT_ERR = exc
else:
    _IMPORT_ERR = None


def _norm3(v: tuple[float, float, float]) -> tuple[float, float, float]:
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if n < 1e-12:
        return (0.0, 0.0, 1.0)
    return (v[0] / n, v[1] / n, v[2] / n)


def _cross3(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _dot3(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _mat4_mul(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
    return [
        [sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)]
        for i in range(4)
    ]


def _mat4_inv_rigid(m: list[list[float]]) -> list[list[float]]:
    r = [[m[j][i] for j in range(3)] for i in range(3)]
    t = (m[0][3], m[1][3], m[2][3])
    it = [-(r[i][0] * t[0] + r[i][1] * t[1] + r[i][2] * t[2]) for i in range(3)]
    return [
        [r[0][0], r[0][1], r[0][2], it[0]],
        [r[1][0], r[1][1], r[1][2], it[1]],
        [r[2][0], r[2][1], r[2][2], it[2]],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _axis2_to_mat4(
    orig: tuple[float, float, float],
    z_raw: tuple[float, float, float] | None,
    x_raw: tuple[float, float, float] | None,
) -> list[list[float]]:
    z = _norm3(z_raw) if z_raw else (0.0, 0.0, 1.0)
    if x_raw:
        d = _dot3(x_raw, z)
        xp = (x_raw[0] - d * z[0], x_raw[1] - d * z[1], x_raw[2] - d * z[2])
        x = _norm3(xp)
    else:
        ref = (1.0, 0.0, 0.0) if abs(z[0]) < 0.9 else (0.0, 1.0, 0.0)
        x = _norm3(_cross3(ref, z))
    y = _norm3(_cross3(z, x))
    return [
        [x[0], y[0], z[0], orig[0]],
        [x[1], y[1], z[1], orig[1]],
        [x[2], y[2], z[2], orig[2]],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _apply_mat4(m: list[list[float]], p: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        m[0][0] * p[0] + m[0][1] * p[1] + m[0][2] * p[2] + m[0][3],
        m[1][0] * p[0] + m[1][1] * p[1] + m[1][2] * p[2] + m[1][3],
        m[2][0] * p[0] + m[2][1] * p[1] + m[2][2] * p[2] + m[2][3],
    )


def _ident4() -> list[list[float]]:
    return [[1.0 if i == j else 0.0 for j in range(4)] for i in range(4)]


def fast_step_bbox_report(args: argparse.Namespace) -> None:
    """Parse STEP BREP vertex bounds directly in pure Python (no OpenCASCADE meshing)."""
    text = args.step_file.read_text(encoding="utf-8", errors="ignore")
    pts: dict[int, tuple[float, float, float]] = {}
    dirs: dict[int, tuple[float, float, float]] = {}
    axes: dict[int, tuple[int, int | None, int | None]] = {}
    verts: dict[int, int] = {}
    idts: dict[int, tuple[int, int]] = {}
    rep_rels: dict[int, tuple[int, int, int]] = {}
    pdef_to_pd: dict[int, int] = {}
    pd_to_rep: dict[int, int] = {}
    nauo_map: dict[int, tuple[str, int, int]] = {}
    cdsrs: list[tuple[int, int]] = []
    brep_names: dict[int, str] = {}
    absr_list: list[tuple[int, str, list[int]]] = []
    sr_to_absr: dict[int, int] = {}
    sr_names: dict[int, str] = {}
    refs_adj: dict[int, list[int]] = {}
    is_solid_start: list[tuple[int, int, str]] = []

    re_pt = re.compile(r"^#(\d+)=CARTESIAN_POINT\('[^']*',\(([-\d.E+]+),([-\d.E+]+),([-\d.E+]+)\)\);", re.M)
    re_dir = re.compile(r"^#(\d+)=DIRECTION\('[^']*',\(([-\d.E+]+),([-\d.E+]+),([-\d.E+]+)\)\);", re.M)
    re_ax = re.compile(r"^#(\d+)=AXIS2_PLACEMENT_3D\('[^']*',#(\d+)(?:,(#?\d+|\$))?(?:,(#?\d+|\$))?\);", re.M)
    re_vp = re.compile(r"^#(\d+)=VERTEX_POINT\('[^']*',#(\d+)\);", re.M)
    re_idt = re.compile(r"^#(\d+)=ITEM_DEFINED_TRANSFORMATION\('[^']*','[^']*',#(\d+),#(\d+)\);", re.M)
    re_rr = re.compile(
        r"^#(\d+)=\(REPRESENTATION_RELATIONSHIP\('[^']*','[^']*',#(\d+),#(\d+)\)"
        r"REPRESENTATION_RELATIONSHIP_WITH_TRANSFORMATION\(#(\d+)\)",
        re.M,
    )
    re_cdsr = re.compile(r"^#(\d+)=CONTEXT_DEPENDENT_SHAPE_REPRESENTATION\(#(\d+),#(\d+)\);", re.M)
    re_pds = re.compile(r"^#(\d+)=PRODUCT_DEFINITION_SHAPE\('[^']*','[^']*',#(\d+)\);", re.M)
    re_sdr = re.compile(r"^#(\d+)=SHAPE_DEFINITION_REPRESENTATION\(#(\d+),#(\d+)\);", re.M)
    re_nauo = re.compile(r"^#(\d+)=NEXT_ASSEMBLY_USAGE_OCCURRENCE\('([^']*)','[^']*','[^']*',#(\d+),#(\d+),", re.M)
    re_msb = re.compile(r"^#(\d+)=MANIFOLD_SOLID_BREP\('([^']*)',#(\d+)\);", re.M)
    re_sr = re.compile(r"^#(\d+)=SHAPE_REPRESENTATION\('([^']*)',", re.M)
    re_absr = re.compile(r"^#(\d+)=ADVANCED_BREP_SHAPE_REPRESENTATION\('([^']*)',\(([^)]*)\),", re.M)
    re_unit_m = re.search(r"SI_UNIT\(\$,\.METRE\.\)", text)
    re_unit_mm = re.search(r"SI_UNIT\(\.MILLI\.,\.METRE\.\)", text)
    scale = 1.0 if re_unit_mm else (1000.0 if re_unit_m else 1.0)

    for m in re_pt.finditer(text):
        pts[int(m.group(1))] = (float(m.group(2)), float(m.group(3)), float(m.group(4)))
    for m in re_dir.finditer(text):
        dirs[int(m.group(1))] = (float(m.group(2)), float(m.group(3)), float(m.group(4)))
    for m in re_ax.finditer(text):
        z = int(m.group(3)[1:]) if m.group(3) and m.group(3).startswith("#") else None
        x = int(m.group(4)[1:]) if m.group(4) and m.group(4).startswith("#") else None
        axes[int(m.group(1))] = (int(m.group(2)), z, x)
    for m in re_vp.finditer(text):
        verts[int(m.group(1))] = int(m.group(2))
    for m in re_idt.finditer(text):
        idts[int(m.group(1))] = (int(m.group(2)), int(m.group(3)))
    for m in re_rr.finditer(text):
        rep_rels[int(m.group(1))] = (int(m.group(2)), int(m.group(3)), int(m.group(4)))
    for m in re_cdsr.finditer(text):
        cdsrs.append((int(m.group(2)), int(m.group(3))))
    for m in re_pds.finditer(text):
        pdef_to_pd[int(m.group(1))] = int(m.group(2))
    for m in re_sdr.finditer(text):
        pds_id, rep_id = int(m.group(2)), int(m.group(3))
        if pds_id in pdef_to_pd:
            pd_to_rep[pdef_to_pd[pds_id]] = rep_id
    for m in re_nauo.finditer(text):
        nauo_map[int(m.group(1))] = (m.group(2), int(m.group(3)), int(m.group(4)))
    for m in re_sr.finditer(text):
        sr_names[int(m.group(1))] = m.group(2)
    for m in re_msb.finditer(text):
        eid = int(m.group(1))
        brep_names[eid] = m.group(2)
        is_solid_start.append((eid, int(m.group(3)), m.group(2)))
    for m in re_absr.finditer(text):
        aid = int(m.group(1))
        items = [int(tok[1:]) for tok in re.findall(r"#\d+", m.group(3))]
        absr_list.append((aid, m.group(2), items))
        for sr_id, name in sr_names.items():
            if name == m.group(2):
                sr_to_absr[sr_id] = aid

    # Map each ABSR solid to its vertex points by walking STEP entity refs in a single fast pass
    absr_name_by_sr: dict[int, str] = dict(sr_names)
    # Build generic ref table only for topology entities needed to walk from MANIFOLD_SOLID_BREP -> VERTEX_POINT
    topo_re = re.compile(
        r"^#(\d+)=(?:CLOSED_SHELL|OPEN_SHELL|ADVANCED_FACE|FACE_BOUND|FACE_OUTER_BOUND|EDGE_LOOP|ORIENTED_EDGE|EDGE_CURVE)\([^;]*;",
        re.M,
    )
    ref_re = re.compile(r"#(\d+)")
    for m in topo_re.finditer(text):
        eid = int(m.group(1))
        refs_adj[eid] = [int(r) for r in ref_re.findall(m.group(0)[m.start(0) - m.start(0) + len(m.group(1)) + 2 :])]

    msb_to_shell = {eid: shell for eid, shell, _ in is_solid_start}
    solid_pts_cache: dict[int, list[tuple[float, float, float]]] = {}

    def collect_solid_pts(msb_id: int) -> list[tuple[float, float, float]]:
        if msb_id in solid_pts_cache:
            return solid_pts_cache[msb_id]
        shell = msb_to_shell.get(msb_id)
        if shell is None:
            return []
        seen: set[int] = set()
        stack = [shell]
        out: list[tuple[float, float, float]] = []
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if cur in verts:
                pid = verts[cur]
                if pid in pts:
                    out.append(pts[pid])
                continue
            nxt = refs_adj.get(cur)
            if nxt:
                stack.extend(nxt)
        solid_pts_cache[msb_id] = out
        return out

    def ax_mat(ax_id: int) -> list[list[float]]:
        info = axes.get(ax_id)
        if not info:
            return _ident4()
        oid, zid, xid = info
        orig = pts.get(oid, (0.0, 0.0, 0.0))
        return _axis2_to_mat4(orig, dirs.get(zid) if zid else None, dirs.get(xid) if xid else None)

    children: dict[int, list[tuple[str, int, list[list[float]]]]] = defaultdict(list)
    child_ids: set[int] = set()
    for rr_id, pds_id in cdsrs:
        rr = rep_rels.get(rr_id)
        if not rr:
            continue
        rep_child, rep_parent, idt_id = rr
        idt = idts.get(idt_id)
        if not idt:
            continue
        m_rel = _mat4_mul(ax_mat(idt[0]), _mat4_inv_rigid(ax_mat(idt[1])))
        nauo_id = pdef_to_pd.get(pds_id)
        name = nauo_map[nauo_id][0] if nauo_id in nauo_map else absr_name_by_sr.get(rep_child, f"sr_{rep_child}")
        children[rep_parent].append((name, rep_child, m_rel))
        child_ids.add(rep_child)

    absr_by_name: dict[str, list[int]] = defaultdict(list)
    for aid, name, items in absr_list:
        absr_by_name[name].extend(items)

    # Compute world-space occurrences by walking from root SRs
    roots = [sr_id for sr_id in sr_names if sr_id in children and sr_id not in child_ids]
    entries: list[tuple[str, list[tuple[float, float, float]]]] = []

    def walk(rep_id: int, label: str, mat: list[list[float]]) -> None:
        sr_nm = sr_names.get(rep_id, "")
        for msb_id in absr_by_name.get(sr_nm, []):
            raw_pts = collect_solid_pts(msb_id)
            if not raw_pts:
                continue
            wpts = [_apply_mat4(mat, p) for p in raw_pts]
            if scale != 1.0:
                wpts = [(p[0] * scale, p[1] * scale, p[2] * scale) for p in wpts]
            nm = brep_names.get(msb_id, sr_nm)
            full_label = f"{label}::{nm}" if label and label != nm else (label or nm)
            entries.append((full_label, wpts))
        for cname, cid, m_rel in children.get(rep_id, []):
            walk(cid, f"{label}/{cname}" if label else cname, _mat4_mul(mat, m_rel))

    for r in roots:
        walk(r, "", _ident4())

    if not entries:
        sys.exit("ERROR: no BREP solids resolved from STEP assembly.")

    all_x = [p[0] for _, w in entries for p in w]
    all_y = [p[1] for _, w in entries for p in w]
    all_z = [p[2] for _, w in entries for p in w]
    bmin = (min(all_x), min(all_y), min(all_z))
    bmax = (max(all_x), max(all_y), max(all_z))
    ext = (bmax[0] - bmin[0], bmax[1] - bmin[1], bmax[2] - bmin[2])
    print(f"=== FAST STEP BBOX ({args.step_file.name}, scale={scale:g}, solids={len(entries)}) ===")
    for ax, i in (("X", 0), ("Y", 1), ("Z", 2)):
        print(f"  {ax}: [{bmin[i]:7.2f}, {bmax[i]:7.2f}] span={ext[i]:7.2f} mm ({ext[i]/10:6.2f} cm)")

    if args.center:
        xc, yc = (float(v) for v in args.center.split(","))
    else:
        fl_pts = [p for nm, w in entries if "flange" in nm.lower() for p in w]
        if fl_pts:
            xc = (min(p[0] for p in fl_pts) + max(p[0] for p in fl_pts)) / 2.0
            yc = (min(p[1] for p in fl_pts) + max(p[1] for p in fl_pts)) / 2.0
        else:
            xc, yc = (bmin[0] + bmax[0]) / 2.0, (bmin[1] + bmax[1]) / 2.0

    r_tube, r_bore = args.tube_id / 2.0, args.flange_bore / 2.0
    print(f"\nHull centerline: ({xc:.2f}, {yc:.2f}) mm | Tube R={r_tube:.3f} mm | Bore R={r_bore:.3f} mm")

    filters = [f.strip().lower() for f in args.filter.split(",") if f.strip()]
    matched = [
        (nm, w) for nm, w in entries
        if not filters or any(f in nm.lower() for f in filters)
    ]
    print(f"\n=== MATCHED SOLIDS ({len(matched)}) ===")
    for nm, w in sorted(matched, key=lambda kv: kv[0]):
        xs = [p[0] for p in w]
        ys = [p[1] for p in w]
        zs = [p[2] for p in w]
        rmax = max(math.hypot(p[0] - xc, p[1] - yc) for p in w)
        print(
            f"  {nm:58s} | X:[{min(xs):7.2f},{max(xs):7.2f}] Y:[{min(ys):7.2f},{max(ys):7.2f}] Z:[{min(zs):7.2f},{max(zs):7.2f}] "
            f"| R_max={rmax:6.2f} | tube={r_tube - rmax:+6.2f} | bore={r_bore - rmax:+6.2f}"
        )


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
    parser.add_argument("--tol-linear", type=float, default=0.5, help="Linear mesh deflection for cascadio STEP loading (default: 0.5)")
    parser.add_argument("--tol-angular", type=float, default=0.8, help="Angular mesh deflection in radians for cascadio (default: 0.8)")
    parser.add_argument("--tol-relative", action="store_true", help="Use relative deflection (much faster on mixed big/tiny assemblies)")
    parser.add_argument("--fast-bbox", action="store_true", help="Pure-Python BREP vertex bbox mode (seconds on 80+ MB Onshape STEPs)")
    parser.add_argument(
        "--filter",
        default="X19-Float-Board,RFM95,board1,436500200,flange,endcap,antenna,feet",
        help="Comma-separated node name substrings to print radial clearances for",
    )
    args = parser.parse_args()
    if args.fast_bbox:
        fast_step_bbox_report(args)
        return
    if trimesh is None or np is None:
        sys.exit(
            f"ERROR: Missing optional 3D dependencies ({_IMPORT_ERR}). "
            "Install them in a dedicated venv: pip install trimesh cascadio numpy"
        )

    ext_low = args.step_file.suffix.lower()
    if cascadio is not None and ext_low in (".step", ".stp"):
        glb = cascadio.load(
            args.step_file.read_bytes(),
            file_type="step",
            tol_linear=args.tol_linear,
            tol_angular=args.tol_angular,
            tol_relative=args.tol_relative,
            use_parallel=True,
        )
        scene = trimesh.load(io.BytesIO(glb), file_type="glb")
    else:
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
