"""Pure-Python 2D geometry helpers shared across placement, routing, and API modules."""

from __future__ import annotations

import math
from typing import Sequence

Box = tuple[float, float, float, float]
Point = tuple[float, float]


def pt_seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    len2 = dx * dx + dy * dy
    if len2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def segs_intersect(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
    dx: float,
    dy: float,
) -> bool:
    o1 = _orient(ax, ay, bx, by, cx, cy)
    o2 = _orient(ax, ay, bx, by, dx, dy)
    o3 = _orient(cx, cy, dx, dy, ax, ay)
    o4 = _orient(cx, cy, dx, dy, bx, by)
    return o1 * o2 < 0.0 and o3 * o4 < 0.0


def seg_seg_dist(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
    dx: float,
    dy: float,
) -> float:
    if segs_intersect(ax, ay, bx, by, cx, cy, dx, dy):
        return 0.0
    return min(
        pt_seg_dist(ax, ay, cx, cy, dx, dy),
        pt_seg_dist(bx, by, cx, cy, dx, dy),
        pt_seg_dist(cx, cy, ax, ay, bx, by),
        pt_seg_dist(dx, dy, ax, ay, bx, by),
    )


def pt_box_dist(px: float, py: float, x0: float, y0: float, x1: float, y1: float) -> float:
    dx = max(x0 - px, 0.0, px - x1)
    dy = max(y0 - py, 0.0, py - y1)
    return math.hypot(dx, dy)


def seg_box_dist(ax: float, ay: float, bx: float, by: float, x0: float, y0: float, x1: float, y1: float) -> float:
    if (x0 <= ax <= x1 and y0 <= ay <= y1) or (x0 <= bx <= x1 and y0 <= by <= y1):
        return 0.0
    edges = (
        (x0, y0, x1, y0),
        (x1, y0, x1, y1),
        (x1, y1, x0, y1),
        (x0, y1, x0, y0),
    )
    return min(seg_seg_dist(ax, ay, bx, by, ex0, ey0, ex1, ey1) for ex0, ey0, ex1, ey1 in edges)


def box_gap(a: Box, b: Box) -> float:
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


def box_expand(b: Box, margin: float) -> Box:
    return (b[0] - margin, b[1] - margin, b[2] + margin, b[3] + margin)


def box_union(boxes: Sequence[Box]) -> Box:
    if not boxes:
        raise ValueError("box_union requires at least one box")
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def boxes_overlap(a: Box, b: Box) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def rect_overlap_frac(a: Box, b: Box) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max((a[2] - a[0]) * (a[3] - a[1]), 1e-9)
    return inter / area_a


def chamfer_rect_pts(x0: float, y0: float, x1: float, y1: float, chamfer_mm: float = 0.0) -> list[Point]:
    ch = min(max(chamfer_mm, 0.0), max((x1 - x0) / 2.0 - 0.05, 0.0), max((y1 - y0) / 2.0 - 0.05, 0.0))
    if ch <= 1e-6:
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return [
        (x0 + ch, y0),
        (x1 - ch, y0),
        (x1, y0 + ch),
        (x1, y1 - ch),
        (x1 - ch, y1),
        (x0 + ch, y1),
        (x0, y1 - ch),
        (x0, y0 + ch),
    ]


def manhattan_mst_len(pts: Sequence[Point]) -> float:
    n = len(pts)
    if n < 2:
        return 0.0
    visited = [False] * n
    min_d = [float("inf")] * n
    min_d[0] = 0.0
    total = 0.0
    for _ in range(n):
        u = -1
        best = float("inf")
        for i in range(n):
            if not visited[i] and min_d[i] < best:
                best = min_d[i]
                u = i
        if u < 0:
            break
        visited[u] = True
        total += best
        ux, uy = pts[u]
        for v in range(n):
            if not visited[v]:
                d = abs(ux - pts[v][0]) + abs(uy - pts[v][1])
                if d < min_d[v]:
                    min_d[v] = d
    return total
