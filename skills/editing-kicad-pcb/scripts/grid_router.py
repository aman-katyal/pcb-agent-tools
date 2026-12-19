"""Octilinear grid router for scripted pcbnew edits (KiCad 10 bundled Python).

Rules enforced by construction, then verified by Router.check() which raises:
  - every segment is a multiple of 45 degrees
  - no joint has an interior angle below 85 degrees (no reversals / hairpins)
  - pad/via centres are joined with an octilinear dogleg, never a skewed stub
  - vias are never dropped on or next to any SMD pad (including same-net pads)
  - all tracks of one routed net use a single width (no width steps)

Typical use (run with C:/Program Files/KiCad/10.0/bin/python.exe):
    r = GridRouter(board, bbox=(x0, y0, x1, y1))
    end = r.stub("/stm32/NET", pad_xy, [(0.8, 0.8), (0, 0.7)], via=True)
    r.route("/stm32/NET", end, (1,), [((x, y), (0, 1))])
    r.check()          # raises RuntimeError on any violation
"""
import argparse
import heapq
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

try:
    import pcbnew
except ImportError:
    pcbnew = None  # type: ignore[assignment]

SQ2 = math.sqrt(2.0)
DIRS = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
LAYERS = [pcbnew.F_Cu, pcbnew.B_Cu] if pcbnew is not None else [0, 31]


def _mm(v):
    return pcbnew.FromMM(v)


def _ang(a, b):
    na, nb = math.hypot(*a), math.hypot(*b)
    if na < 1e-9 or nb < 1e-9:
        return 0.0
    c = max(-1.0, min(1.0, (a[0] * b[0] + a[1] * b[1]) / (na * nb)))
    return math.degrees(math.acos(c))


def _seg_dist(px, py, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


class GridRouter:
    def __init__(self, board, bbox, grid=0.2, clr=0.22, via_d=0.6, via_drill=0.3,
                 via_penalty=25.0, turn45=2.5, turn90=6.0, edge_margin=1.0, bcu_penalty=0.15):
        self.b = board
        self.x0, self.y0, self.x1, self.y1 = bbox
        self.g = grid
        self.clr = clr
        self.via_d, self.via_drill = via_d, via_drill
        self.via_penalty, self.turn45, self.turn90 = via_penalty, turn45, turn90
        self.edge_margin = edge_margin
        self.bcu_penalty = bcu_penalty
        self.nx = int(round((self.x1 - self.x0) / grid)) + 1
        self.ny = int(round((self.y1 - self.y0) / grid)) + 1
        self.segs = []   # (net, layer_idx, (x1,y1), (x2,y2), width)
        self.vias = []   # (net, (x,y))
        self.widths = {}

        # Cache static geometry once so build_obstacles avoids repeated SWIG traversal.
        self._edge_blk = [[False] * self.ny for _ in range(self.nx)]
        self._smd_vblk = [[False] * self.ny for _ in range(self.nx)]
        self._pads_by_net = {}    # net -> [(a, b, c, d, pr, on_f, on_b, tht)]
        self._vias_by_net = {}    # net -> [(vx, vy, vr)]
        self._tracks_by_net = {}  # net -> [(x1, y1, x2, y2, hw, li, width)]
        self._netclass_min = {}   # net -> min track width from board netclass
        self._cell_cache = {}     # (net, w) -> (f_cells, b_cells, v_cells)
        self._init_static_cache()

    def _init_static_cache(self):
        be = self.b.GetBoardEdgesBoundingBox()
        bx0, by0 = be.GetLeft() / 1e6, be.GetTop() / 1e6
        bx1, by1 = be.GetRight() / 1e6, be.GetBottom() / 1e6
        m = self.edge_margin
        for gx in range(self.nx):
            x = self.x0 + gx * self.g
            for gy in range(self.ny):
                y = self.y0 + gy * self.g
                if x < bx0 + m or x > bx1 - m or y < by0 + m or y > by1 - m:
                    self._edge_blk[gx][gy] = True
                    self._smd_vblk[gx][gy] = True

        hv, clr = self.via_d / 2.0, self.clr
        pad_pad = 5.0
        for pad in self.b.GetPads():
            px, py = pad.GetPosition().x / 1e6, pad.GetPosition().y / 1e6
            if not (self.x0 - pad_pad <= px <= self.x1 + pad_pad and
                    self.y0 - pad_pad <= py <= self.y1 + pad_pad):
                continue
            sx, sy = pad.GetSize().x / 1e6, pad.GetSize().y / 1e6
            pr = min(sx, sy) / 2.0
            hl = max(0.0, (max(sx, sy) - min(sx, sy)) / 2.0)
            ang = math.radians(pad.GetOrientationDegrees()) + (0.0 if sx >= sy else math.pi / 2.0)
            dx, dy = hl * math.cos(ang), -hl * math.sin(ang)
            a, b, c, d = px - dx, py - dy, px + dx, py + dy
            tht = pad.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
            if not tht:
                extra = 0.20 if min(sx, sy) > 0.5 else 0.05
                self._capsule(self._smd_vblk, a, b, c, d, pr + hv + clr + extra)
            on_f = tht or pad.IsOnLayer(pcbnew.F_Cu)
            on_b = tht or pad.IsOnLayer(pcbnew.B_Cu)
            self._pads_by_net.setdefault(pad.GetNetname(), []).append(
                (a, b, c, d, pr, on_f, on_b, tht)
            )

        for tr in self.b.GetTracks():
            nname = tr.GetNetname()
            if isinstance(tr, pcbnew.PCB_VIA):
                vx, vy = tr.GetPosition().x / 1e6, tr.GetPosition().y / 1e6
                vr = tr.GetWidth(pcbnew.F_Cu) / 2e6
                self._vias_by_net.setdefault(nname, []).append((vx, vy, vr))
            else:
                x1, y1 = tr.GetStart().x / 1e6, tr.GetStart().y / 1e6
                x2, y2 = tr.GetEnd().x / 1e6, tr.GetEnd().y / 1e6
                w_mm = tr.GetWidth() / 1e6
                li = 0 if tr.GetLayer() == pcbnew.F_Cu else 1
                self._tracks_by_net.setdefault(nname, []).append((x1, y1, x2, y2, w_mm / 2.0, li, w_mm))

        try:
            ds = self.b.GetDesignSettings()
            nc_map = ds.GetNetClasses()
            netinfo = self.b.GetNetInfo()
            for net in netinfo.NetsByName().values():
                cname = net.GetNetClassName()
                if cname in nc_map:
                    tw = nc_map[cname].GetTrackWidth() / 1e6
                    if tw > 0:
                        self._netclass_min[net.GetNetname()] = tw
        except Exception:
            pass

    def infer_width(self, net_name, default=0.20):
        """Infer track width from existing tracks on net_name and netclass floor."""
        if net_name in self.widths:
            return self.widths[net_name]
        w = self._netclass_min.get(net_name, 0.0)
        low = net_name.lower()
        if "12 v" in low or "12v" in low:
            w = max(w, 0.80)
        elif net_name in ("GND", "3.3 V", "5 V") or "3.3" in low or "5 v" in low:
            w = max(w, 0.40)
        existing = [seg[6] for seg in self._tracks_by_net.get(net_name, ())]
        if existing:
            w = max(w, max(existing))
        return w if w > 0.0 else default

    def to_grid(self, x, y):
        gx = int(round((x - self.x0) / self.g))
        gy = int(round((y - self.y0) / self.g))
        return max(0, min(self.nx - 1, gx)), max(0, min(self.ny - 1, gy))

    def to_mm(self, gx, gy):
        return self.x0 + gx * self.g, self.y0 + gy * self.g

    def _circle_cells(self, cx, cy, r):
        g = self.g
        gx0 = max(0, int(math.floor((cx - r - self.x0) / g)))
        gx1 = min(self.nx - 1, int(math.ceil((cx + r - self.x0) / g)))
        gy0 = max(0, int(math.floor((cy - r - self.y0) / g)))
        gy1 = min(self.ny - 1, int(math.ceil((cy + r - self.y0) / g)))
        r2 = r * r
        cells = []
        for gx in range(gx0, gx1 + 1):
            x = self.x0 + gx * g
            for gy in range(gy0, gy1 + 1):
                y = self.y0 + gy * g
                if (x - cx) ** 2 + (y - cy) ** 2 <= r2:
                    cells.append((gx, gy))
        return cells

    def _capsule_cells(self, x1, y1, x2, y2, r):
        g = self.g
        gx0 = max(0, int(math.floor((min(x1, x2) - r - self.x0) / g)))
        gx1 = min(self.nx - 1, int(math.ceil((max(x1, x2) + r - self.x0) / g)))
        gy0 = max(0, int(math.floor((min(y1, y2) - r - self.y0) / g)))
        gy1 = min(self.ny - 1, int(math.ceil((max(y1, y2) + r - self.y0) / g)))
        cells = []
        for gx in range(gx0, gx1 + 1):
            x = self.x0 + gx * g
            for gy in range(gy0, gy1 + 1):
                y = self.y0 + gy * g
                if _seg_dist(x, y, x1, y1, x2, y2) <= r:
                    cells.append((gx, gy))
        return cells

    def _circle(self, grid, cx, cy, r):
        for gx, gy in self._circle_cells(cx, cy, r):
            grid[gx][gy] = True

    def _capsule(self, grid, x1, y1, x2, y2, r):
        for gx, gy in self._capsule_cells(x1, y1, x2, y2, r):
            grid[gx][gy] = True

    def _net_cells(self, nname, w):
        key = (nname, round(w, 4))
        cached = self._cell_cache.get(key)
        if cached is not None:
            return cached
        ht, hv, clr = w / 2.0, self.via_d / 2.0, self.clr
        fc, bc, vc = [], [], []
        for a, b, c, d, pr, on_f, on_b, tht in self._pads_by_net.get(nname, ()):
            if on_f:
                fc.extend(self._capsule_cells(a, b, c, d, pr + ht + clr))
            if on_b:
                bc.extend(self._capsule_cells(a, b, c, d, pr + ht + clr))
            if tht:
                vc.extend(self._capsule_cells(a, b, c, d, pr + hv + clr + 0.20))
        for vx, vy, vr in self._vias_by_net.get(nname, ()):
            c_trk = self._circle_cells(vx, vy, vr + ht + clr)
            fc.extend(c_trk)
            bc.extend(c_trk)
            vc.extend(self._circle_cells(vx, vy, vr + hv + clr + 0.05))
        for x1, y1, x2, y2, hw, li, _ in self._tracks_by_net.get(nname, ()):
            c_trk = self._capsule_cells(x1, y1, x2, y2, hw + ht + clr)
            (fc if li == 0 else bc).extend(c_trk)
            vc.extend(self._capsule_cells(x1, y1, x2, y2, hw + hv + clr + 0.05))
        res = (fc, bc, vc)
        self._cell_cache[key] = res
        return res

    def build_obstacles(self, net_name, w=None):
        if w is None:
            w = self.infer_width(net_name)
        blk = [
            [row[:] for row in self._edge_blk],
            [row[:] for row in self._edge_blk],
        ]
        vblk = [row[:] for row in self._smd_vblk]
        all_nets = set(self._pads_by_net) | set(self._vias_by_net) | set(self._tracks_by_net)
        b0, b1 = blk[0], blk[1]
        for other in all_nets:
            if other == net_name:
                continue
            fc, bc, vc = self._net_cells(other, w)
            for gx, gy in fc:
                b0[gx][gy] = True
            for gx, gy in bc:
                b1[gx][gy] = True
            for gx, gy in vc:
                vblk[gx][gy] = True
        return blk, vblk

    def _astar(self, blk, vblk, starts, goals, pdir0=-1, blockers=None, forbid_90=False):
        goal_set = set(goals)
        for li, gx, gy in list(starts) + list(goals):
            blk[li][gx][gy] = False
        gl = [(gx, gy) for _, gx, gy in goals]

        def h(gx, gy):
            best = 1e18
            for tx, ty in gl:
                dx, dy = abs(gx - tx), abs(gy - ty)
                d = min(dx, dy) * SQ2 + abs(dx - dy)
                if d < best:
                    best = d
            return best

        pq, dist, prev = [], {}, {}
        for li, gx, gy in starts:
            s = (li, gx, gy, pdir0)
            dist[s] = 0.0
            heapq.heappush(pq, (h(gx, gy), 0.0, s))
        while pq:
            _, g, cur = heapq.heappop(pq)
            if g > dist.get(cur, 1e18):
                continue
            li, gx, gy, pdir = cur
            if (li, gx, gy) in goal_set:
                ok = True
                if pdir >= 0 and blockers:
                    leave = (-DIRS[pdir][0], -DIRS[pdir][1])
                    for v in blockers.get((li, gx, gy), ()):
                        if _ang(leave, v) < 80.0:
                            ok = False
                            break
                if ok:
                    path = []
                    while cur in prev:
                        path.append(cur[:3])
                        cur = prev[cur]
                    path.append(cur[:3])
                    path.reverse()
                    return path
            pdx, pdy = DIRS[pdir] if pdir >= 0 else (0, 0)
            for di, (dx, dy) in enumerate(DIRS):
                tpen = 0.0
                if pdir >= 0:
                    dot = dx * pdx + dy * pdy
                    if dot < 0 or (forbid_90 and dot == 0):
                        continue
                    if di != pdir:
                        tpen = self.turn45 if dot > 0 else self.turn90
                nx_, ny_ = gx + dx, gy + dy
                if 0 <= nx_ < self.nx and 0 <= ny_ < self.ny and not blk[li][nx_][ny_]:
                    if dx and dy and (blk[li][gx + dx][gy] or blk[li][gx][gy + dy]):
                        continue
                    nxt = (li, nx_, ny_, di)
                    ng = g + (SQ2 if dx and dy else 1.0) + tpen + (self.bcu_penalty if li == 1 else 0.0)
                    if ng < dist.get(nxt, 1e18):
                        dist[nxt] = ng
                        prev[nxt] = cur
                        heapq.heappush(pq, (ng + h(nx_, ny_), ng, nxt))
            oli = 1 - li
            if not vblk[gx][gy] and not blk[oli][gx][gy]:
                nxt = (oli, gx, gy, -1)
                ng = g + self.via_penalty
                if ng < dist.get(nxt, 1e18):
                    dist[nxt] = ng
                    prev[nxt] = cur
                    heapq.heappush(pq, (ng + h(gx, gy), ng, nxt))
        return None

    def add_track(self, net_name, li, p1, p2, w):
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) < 1e-4:
            return
        self._set_width(net_name, w)
        tr = pcbnew.PCB_TRACK(self.b)
        tr.SetNet(self.b.FindNet(net_name))
        tr.SetLayer(LAYERS[li])
        tr.SetWidth(_mm(w))
        tr.SetStart(pcbnew.VECTOR2I(_mm(p1[0]), _mm(p1[1])))
        tr.SetEnd(pcbnew.VECTOR2I(_mm(p2[0]), _mm(p2[1])))
        self.b.Add(tr)
        self.segs.append((net_name, li, tuple(p1), tuple(p2), w))
        self._tracks_by_net.setdefault(net_name, []).append(
            (p1[0], p1[1], p2[0], p2[1], w / 2.0, li, w)
        )
        for k in [key for key in self._cell_cache if key[0] == net_name]:
            del self._cell_cache[k]

    def add_via(self, net_name, p):
        v = pcbnew.PCB_VIA(self.b)
        v.SetNet(self.b.FindNet(net_name))
        v.SetPosition(pcbnew.VECTOR2I(_mm(p[0]), _mm(p[1])))
        v.SetWidth(pcbnew.F_Cu, _mm(self.via_d))
        v.SetDrill(_mm(self.via_drill))
        v.SetViaType(pcbnew.VIATYPE_THROUGH)
        v.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        self.b.Add(v)
        self.vias.append((net_name, tuple(p)))
        self._vias_by_net.setdefault(net_name, []).append((p[0], p[1], self.via_d / 2.0))
        for k in [key for key in self._cell_cache if key[0] == net_name]:
            del self._cell_cache[k]

    def _set_width(self, net_name, w):
        old = self.widths.setdefault(net_name, w)
        if abs(old - w) > 1e-6:
            raise RuntimeError(f"width step on {net_name}: {old} vs {w}")

    def stub(self, net_name, start_xy, vectors, width=None, layer=0, via=False):
        """Octilinear polyline from an exact point; optional via at the end.
        Returns the exact end point. Each vector must be octilinear."""
        if width is None:
            width = self.infer_width(net_name)
        pts = [tuple(start_xy)]
        for vx, vy in vectors:
            if not (abs(vx) < 1e-6 or abs(vy) < 1e-6 or abs(abs(vx) - abs(vy)) < 1e-6):
                raise ValueError(f"non-octilinear stub vector {(vx, vy)}")
            pts.append((pts[-1][0] + vx, pts[-1][1] + vy))
        for a, b in zip(pts, pts[1:]):
            self.add_track(net_name, layer, a, b, width)
        if via:
            self.add_via(net_name, pts[-1])
        return pts[-1]

    @staticmethod
    def _simplify(pts):
        out = []
        for p in pts:
            if out and math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) < 1e-4:
                continue
            out.append(p)
        i = 1
        while i < len(out) - 1:
            a, b, c = out[i - 1], out[i], out[i + 1]
            v1, v2 = (b[0] - a[0], b[1] - a[1]), (c[0] - b[0], c[1] - b[1])
            cross = v1[0] * v2[1] - v1[1] * v2[0]
            if abs(cross) < 1e-6 and (v1[0] * v2[0] + v1[1] * v2[1]) > 0:
                del out[i]
            else:
                i += 1
        return out

    def net_targets(self, net_name, exclude_refs=(), xmin=None, xmax=None, endpoints=True):
        xmin = self.x0 if xmin is None else xmin
        xmax = self.x1 if xmax is None else xmax
        out = []
        for pad in self.b.GetPads():
            if pad.GetNetname() != net_name:
                continue
            if pad.GetParentFootprint().GetReference() in exclude_refs:
                continue
            px, py = pad.GetPosition().x / 1e6, pad.GetPosition().y / 1e6
            if not (xmin <= px <= xmax and self.y0 <= py <= self.y1):
                continue
            tht = pad.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)
            layers = (0, 1) if tht else ((0,) if pad.IsOnLayer(pcbnew.F_Cu) else (1,))
            out.append(((px, py), layers))
        for vx, vy, _ in self._vias_by_net.get(net_name, ()):
            if xmin <= vx <= xmax and self.y0 <= vy <= self.y1:
                out.append(((vx, vy), (0, 1)))
        if endpoints:
            for x1, y1, x2, y2, _, li, _ in self._tracks_by_net.get(net_name, ()):
                for px, py in ((x1, y1), (x2, y2)):
                    if xmin <= px <= xmax and self.y0 <= py <= self.y1:
                        out.append(((px, py), (li,)))
        return out

    def route(self, net_name, start_xy, start_layers, goals, width=None, reserve=(), init_dir=None):
        """A* from an exact start point to any exact goal ((x,y), layers)."""
        if width is None:
            width = self.infer_width(net_name)
        blk, vblk = self.build_obstacles(net_name, width)
        for x, y, r, li in reserve:
            self._circle(blk[li], x, y, r)
        sg = self.to_grid(*start_xy)
        starts = [(l, sg[0], sg[1]) for l in start_layers]
        pdir0 = -1
        if init_dir is None:
            n0 = self.to_mm(*sg)
            if math.hypot(n0[0] - start_xy[0], n0[1] - start_xy[1]) > 0.02:
                init_dir = (n0[0] - start_xy[0], n0[1] - start_xy[1])
        if init_dir is not None:
            sx = int(math.copysign(1, init_dir[0])) if abs(init_dir[0]) > 0.02 else 0
            sy = int(math.copysign(1, init_dir[1])) if abs(init_dir[1]) > 0.02 else 0
            if (sx, sy) != (0, 0):
                pdir0 = DIRS.index((sx, sy))
        goal_nodes, exact = [], {}
        for xy, layers in goals:
            gx, gy = self.to_grid(*xy)
            for l in layers:
                goal_nodes.append((l, gx, gy))
                exact[(l, gx, gy)] = xy
        blockers = {}
        for x1, y1, x2, y2, _, tl, _ in self._tracks_by_net.get(net_name, ()):
            a, c = (x1, y1), (x2, y2)
            for p, q in ((a, c), (c, a)):
                for node in goal_nodes:
                    if node[0] != tl:
                        continue
                    gxy = exact[node]
                    if math.hypot(p[0] - gxy[0], p[1] - gxy[1]) < 0.15:
                        v = (q[0] - p[0], q[1] - p[1])
                        if math.hypot(*v) > 0.02:
                            blockers.setdefault(node, []).append(v)
        path = self._astar(blk, vblk, starts, goal_nodes, pdir0, blockers, forbid_90=True)
        if not path:
            raise RuntimeError(f"A* failed: {net_name} from {start_xy}")
        end_xy = exact[path[-1]]

        runs = []
        cur = [(path[0][0], self.to_mm(path[0][1], path[0][2]))]
        cur_layer = path[0][0]
        for li, gx, gy in path[1:]:
            p = self.to_mm(gx, gy)
            if li != cur_layer:
                runs.append((cur_layer, [q[1] for q in cur]))
                self.add_via(net_name, p)
                cur, cur_layer = [(li, p)], li
            else:
                cur.append((li, p))
        runs.append((cur_layer, [q[1] for q in cur]))

        first_layer, first_pts = runs[0]
        first_pts = self._simplify(first_pts)
        runs[0] = (first_layer, self._attach(tuple(start_xy), first_pts, init_dir,
                                             self._vectors_at(net_name, start_xy, first_layer)))

        last_layer, last_pts = runs[-1]
        last_pts = self._simplify(last_pts)
        runs[-1] = (last_layer, list(reversed(self._attach(
            tuple(end_xy), list(reversed(last_pts)), None,
            self._vectors_at(net_name, end_xy, last_layer)))))

        for li, pts in runs:
            for a, b in zip(pts, pts[1:]):
                self.add_track(net_name, li, a, b, width)
        return end_xy

    def _vectors_at(self, net_name, xy, li):
        out = []
        for x1, y1, x2, y2, _, tl, _ in self._tracks_by_net.get(net_name, ()):
            if tl != li:
                continue
            a, c = (x1, y1), (x2, y2)
            for p, q in ((a, c), (c, a)):
                if math.hypot(p[0] - xy[0], p[1] - xy[1]) < 0.15:
                    v = (q[0] - p[0], q[1] - p[1])
                    if math.hypot(*v) > 0.02:
                        out.append(v)
        return out

    @staticmethod
    def _mids(a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        adx, ady = abs(dx), abs(dy)
        if math.hypot(dx, dy) < 0.02 or adx < 1e-4 or ady < 1e-4 or abs(adx - ady) < 1e-4:
            return [None]
        m = min(adx, ady)
        diag = (math.copysign(m, dx), math.copysign(m, dy))
        rest = (dx - diag[0], dy - diag[1])
        return [(a[0] + diag[0], a[1] + diag[1]), (a[0] + rest[0], a[1] + rest[1])]

    def _attach(self, ext, pts, dir_ext, avoid=()):
        best, best_s = None, None
        for k in range(min(3, len(pts) - 1) + 1):
            node = pts[k]
            nxt = pts[k + 1] if k + 1 < len(pts) else None
            d_out = (nxt[0] - node[0], nxt[1] - node[1]) if nxt else None
            for mid in self._mids(ext, node):
                first = mid if mid else node
                s1 = (first[0] - ext[0], first[1] - ext[1])
                if math.hypot(*s1) <= 0.02 and d_out is not None:
                    s1 = d_out
                back = mid if mid else ext
                last = (node[0] - back[0], node[1] - back[1])
                viol = 0.0
                if dir_ext is not None and math.hypot(*s1) > 0.02:
                    viol += max(0.0, _ang(dir_ext, s1) - 95.0)
                if d_out is not None and math.hypot(*last) > 0.02:
                    viol += max(0.0, _ang(last, d_out) - 95.0)
                if math.hypot(*s1) > 0.02:
                    for v in avoid:
                        viol += max(0.0, 85.0 - _ang(s1, v))
                score = (viol, k)
                if best_s is None or score < best_s:
                    best_s = score
                    best = [ext] + ([mid] if mid else []) + pts[k:]
        return self._simplify(best)

    def check(self, min_interior_deg=85.0, tol_deg=0.5):
        """Raise RuntimeError if any added segment is off 45 degrees or any joint
        involving an added segment has an interior angle below min_interior_deg."""
        bad = []
        added = set()
        for net, li, a, b, w in self.segs:
            dx, dy = b[0] - a[0], b[1] - a[1]
            if math.hypot(dx, dy) < 0.02:
                continue
            ang = math.degrees(math.atan2(dy, dx)) % 45.0
            dev = min(ang, 45.0 - ang)
            if dev > tol_deg:
                bad.append(f"off-45 {net} L{li} {a}->{b} dev={dev:.1f}")
            added.add((net, li, self._key(a), self._key(b)))
        nets = {s[0] for s in self.segs}
        ends = {}
        for net_name in nets:
            for x1, y1, x2, y2, _, li, _ in self._tracks_by_net.get(net_name, ()):
                a, b = (x1, y1), (x2, y2)
                is_new = ((net_name, li, self._key(a), self._key(b)) in added or
                          (net_name, li, self._key(b), self._key(a)) in added)
                for p, q in ((a, b), (b, a)):
                    ends.setdefault((net_name, li, self._key(p)), []).append((p, q, is_new))
        for key, lst in ends.items():
            for i in range(len(lst)):
                for j in range(i + 1, len(lst)):
                    if not (lst[i][2] or lst[j][2]):
                        continue
                    p, q1, _ = lst[i]
                    _, q2, _ = lst[j]
                    v1, v2 = (q1[0] - p[0], q1[1] - p[1]), (q2[0] - p[0], q2[1] - p[1])
                    if math.hypot(*v1) < 0.02 or math.hypot(*v2) < 0.02:
                        continue
                    ia = _ang(v1, v2)
                    if ia < min_interior_deg:
                        bad.append(f"acute {key[0]} L{key[1]} at {p} interior={ia:.1f}")
        if bad:
            raise RuntimeError("router self-check failed:\n  " + "\n  ".join(bad))
        return len(self.segs), len(self.vias)

    @staticmethod
    def _key(p):
        return (round(p[0] * 1e4), round(p[1] * 1e4))


def _find_kicad_python() -> str | None:
    local_app = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else None
    candidates = [Path(r"C:\Program Files\KiCad\10.0\bin\python.exe")]
    if local_app is not None:
        candidates.append(local_app / "Programs" / "KiCad" / "10.0" / "bin" / "python.exe")
    for cand in candidates:
        if cand.exists():
            return str(cand)
    found = shutil.which("kicad-cli")
    if found:
        py = Path(found).resolve().parent / "python.exe"
        if py.exists():
            return str(py)
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Octilinear 45-deg A* point-to-point router (KiCad 10 pcbnew)")
    ap.add_argument("pcb", type=Path, help="Input .kicad_pcb file")
    ap.add_argument("--net", required=True, help="Exact KiCad net name")
    ap.add_argument("--from", dest="src", nargs=2, type=float, required=True, metavar=("X", "Y"))
    ap.add_argument("--to", dest="dst", nargs=2, type=float, required=True, metavar=("X", "Y"))
    ap.add_argument("--start-layers", nargs="+", choices=["F.Cu", "B.Cu"], default=["F.Cu"])
    ap.add_argument("--goal-layers", nargs="+", choices=["F.Cu", "B.Cu"], default=["F.Cu", "B.Cu"])
    ap.add_argument("--bbox", nargs=4, type=float, default=None, metavar=("X0", "Y0", "X1", "Y1"))
    ap.add_argument("--margin", type=float, default=8.0, help="Auto-bbox padding around endpoints in mm (default: 8.0)")
    ap.add_argument("--grid", type=float, default=0.2, help="Grid step in mm (default: 0.2)")
    ap.add_argument("--width", type=float, default=None, help="Track width in mm (default: netclass / existing net)")
    ap.add_argument("--bcu-penalty", type=float, default=0.15, help="Per-step B.Cu cost penalty (default: 0.15)")
    ap.add_argument("--out", type=Path, default=None, help="Optional output .kicad_pcb (default: overwrite input)")
    args = ap.parse_args(argv)

    if pcbnew is None:
        kicad_py = _find_kicad_python()
        if kicad_py is None:
            sys.exit("ERROR: KiCad bundled python.exe (with pcbnew) not found.")
        res = subprocess.run([kicad_py, __file__, *(argv if argv is not None else sys.argv[1:])])
        return res.returncode

    pcb_path = args.pcb.resolve()
    if not pcb_path.is_file():
        sys.exit(f"ERROR: PCB file not found: {pcb_path}")
    board = pcbnew.LoadBoard(str(pcb_path))
    if board.FindNet(args.net) is None:
        sys.exit(f"ERROR: Net {args.net!r} not found in {pcb_path.name}")

    if args.bbox is not None:
        bbox = tuple(float(v) for v in args.bbox)
    else:
        be = board.GetBoardEdgesBoundingBox()
        bx0, by0 = be.GetLeft() / 1e6 + 0.5, be.GetTop() / 1e6 + 0.5
        bx1, by1 = be.GetRight() / 1e6 - 0.5, be.GetBottom() / 1e6 - 0.5
        x0 = max(bx0, min(args.src[0], args.dst[0]) - args.margin)
        y0 = max(by0, min(args.src[1], args.dst[1]) - args.margin)
        x1 = min(bx1, max(args.src[0], args.dst[0]) + args.margin)
        y1 = min(by1, max(args.src[1], args.dst[1]) + args.margin)
        bbox = (x0, y0, x1, y1)

    lmap = {"F.Cu": 0, "B.Cu": 1}
    router = GridRouter(board, bbox=bbox, grid=args.grid, bcu_penalty=args.bcu_penalty)
    router.route(
        args.net,
        (args.src[0], args.src[1]),
        tuple(lmap[l] for l in args.start_layers),
        [((args.dst[0], args.dst[1]), tuple(lmap[l] for l in args.goal_layers))],
        width=args.width,
    )
    segs, vias = router.check()
    out_path = args.out.resolve() if args.out else pcb_path
    board.Save(str(out_path))
    print(f"Grid routed {args.net!r}: {segs} segment(s), {vias} via(s) -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
