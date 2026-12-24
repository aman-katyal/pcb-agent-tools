"""Backend-neutral KiCad 10 PCB API with read-only kicad-tools, kipy IPC, and pcbnew backends.

Never import `pcbnew` directly in custom scripts: use `pcb.py run` + `BoardSession`
so scripts stay safe, testable, and ready for KiCad 11 removing SWIG bindings.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from .geometry import Box, Point, chamfer_rect_pts
from .runtime import EDIT_DIR, KRT_DIR, find_kicad_python, has_kipy, has_pcbnew, resolve_board_key

ISLAND_MODES = {
    "always": 0,
    "never": 1,
    "area": 2,
    "unchanged": -1,
}


class ReadOnlyError(RuntimeError):
    """Raised when a mutating operation runs against a read-only backend (missing --apply)."""


@dataclass(frozen=True)
class PadInfo:
    number: str
    net: str
    net_code: int
    x: float
    y: float
    w: float
    h: float
    layers: tuple[str, ...]
    pad_type: str
    shape: str

    @property
    def is_smd(self) -> bool:
        return self.pad_type.lower() == "smd"

    @property
    def is_th(self) -> bool:
        return self.pad_type.lower() in ("thru_hole", "th", "pth")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FootprintInfo:
    ref: str
    value: str
    footprint: str
    x: float
    y: float
    rot: float
    layer: str
    pads: tuple[PadInfo, ...]
    bbox: Box | None = None
    courtyard: Box | None = None

    def pad(self, number: str | int) -> PadInfo:
        key = str(number)
        for p in self.pads:
            if p.number == key:
                return p
        raise KeyError(f"Pad {key!r} not found on {self.ref}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TrackInfo:
    net: str
    net_code: int
    layer: str
    x1: float
    y1: float
    x2: float
    y2: float
    width: float
    uid: str = ""

    @property
    def length(self) -> float:
        return math.hypot(self.x2 - self.x1, self.y2 - self.y1)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["length"] = round(self.length, 4)
        return d


@dataclass(frozen=True)
class ViaInfo:
    net: str
    net_code: int
    x: float
    y: float
    size: float
    drill: float
    layers: tuple[str, ...]
    uid: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ZoneInfo:
    net: str
    layers: tuple[str, ...]
    priority: int
    name: str
    is_filled: bool
    is_rule_area: bool
    clearance: float
    min_thickness: float
    vertex_count: int
    bbox: Box | None = None
    uid: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RouteResult:
    returncode: int
    stdout: str
    stderr: str
    nets: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BoardBackend(Protocol):
    name: str
    read_only: bool
    path: Path

    def board_bbox(self) -> Box: ...
    def footprints(self, refs: set[str] | None = None) -> list[FootprintInfo]: ...
    def tracks(self, *, net: str | None = None, layer: str | None = None, box: Box | None = None) -> list[TrackInfo]: ...
    def vias(self, *, net: str | None = None, box: Box | None = None) -> list[ViaInfo]: ...
    def zones(self, *, net: str | None = None, layer: str | None = None) -> list[ZoneInfo]: ...
    def move_fp(self, ref: str, x: float, y: float, rot: float | None = None) -> None: ...
    def set_refdes(self, ref: str, x: float, y: float, rot: float | None = None, layer: str | None = None, hide: bool | None = None) -> None: ...
    def add_track(self, net: str, layer: str, x1: float, y1: float, x2: float, y2: float, width: float) -> Any: ...
    def add_via(self, net: str, x: float, y: float, size: float = 0.6, drill: float = 0.3, layers: tuple[str, str] = ("F.Cu", "B.Cu")) -> Any: ...
    def add_zone(self, net: str, layer: str, pts: list[Point], *, priority: int = 0, clearance: float = 0.2, min_thickness: float = 0.2, island_mode: str = "always", pad_connect: str | None = None) -> Any: ...
    def remove_tracks(self, predicate: Callable[[TrackInfo], bool]) -> int: ...
    def remove_vias(self, predicate: Callable[[ViaInfo], bool]) -> int: ...
    def refill_zones(self, *, island_mode: str = "unchanged") -> int: ...
    def commit(self, message: str = "pcb_api transaction") -> None: ...
    def rollback(self) -> None: ...


def _in_box(x: float, y: float, box: Box | None) -> bool:
    return box is None or (box[0] <= x <= box[2] and box[1] <= y <= box[3])


def _seg_hits_box(x1: float, y1: float, x2: float, y2: float, box: Box | None) -> bool:
    if box is None:
        return True
    if _in_box(x1, y1, box) or _in_box(x2, y2, box):
        return True
    sx0, sx1 = (x1, x2) if x1 <= x2 else (x2, x1)
    sy0, sy1 = (y1, y2) if y1 <= y2 else (y2, y1)
    return sx0 <= box[2] and sx1 >= box[0] and sy0 <= box[3] and sy1 >= box[1]


def _local_to_board(fx: float, fy: float, rot_deg: float, lx: float, ly: float, *, flip: bool = False) -> Point:
    # KiCad footprint rotation is counter-clockwise in screen-up math, which on Y-down PCB coords rotates via -angle.
    rad = -math.radians(rot_deg)
    rx = -lx if flip else lx
    ry = ly
    ca, sa = math.cos(rad), math.sin(rad)
    return round(fx + rx * ca - ry * sa, 4), round(fy + rx * sa + ry * ca, 4)


def _pad_sort_key(pad: PadInfo) -> tuple[int, str]:
    return (int(pad.number), pad.number) if pad.number.isdigit() else (10**6, pad.number)


class ReadOnlyKToolsBackend:
    """Fast read-only backend powered by `kicad-tools` (runs in system Python 3.14)."""

    name = "read"
    read_only = True

    def __init__(self, pcb_path: Path) -> None:
        self.path = pcb_path.resolve()
        if not self.path.is_file():
            raise FileNotFoundError(f"PCB file not found: {self.path}")
        try:
            from kicad_tools.schema.pcb import PCB
        except ImportError as exc:
            raise ImportError(
                "kicad-tools is required for the fast 'read' backend in system Python. "
                "Install it or run with --backend pcbnew."
            ) from exc
        self._pcb = PCB.load(self.path)
        origin = getattr(self._pcb, "board_origin", None) or (0.0, 0.0)
        self._ox = float(origin[0])
        self._oy = float(origin[1])

    def _deny(self, op: str) -> None:
        raise ReadOnlyError(f"Cannot call {op}() on read-only backend; re-run with --apply (and --backend kipy|pcbnew).")

    def board_bbox(self) -> Box:
        pts: list[Point] = []
        for g in getattr(self._pcb, "graphic_items", []) or []:
            if getattr(g, "layer", "") != "Edge.Cuts":
                continue
            gtype = str(getattr(g, "graphic_type", getattr(g, "type", "")) or "").lower()
            center = getattr(g, "center", None)
            end = getattr(g, "end", None)
            start = getattr(g, "start", None)
            if "circle" in gtype or (center is not None and end is not None and (start is None or (float(start[0]) == 0.0 and float(start[1]) == 0.0))):
                cx, cy = float(center[0]), float(center[1])
                r = math.hypot(float(end[0]) - cx, float(end[1]) - cy)
                pts.append((cx - r, cy - r))
                pts.append((cx + r, cy + r))
                continue
            for val in (start, end, center):
                if val is not None and len(val) >= 2:
                    pts.append((float(val[0]), float(val[1])))
        if pts:
            return (
                round(min(p[0] for p in pts), 4),
                round(min(p[1] for p in pts), 4),
                round(max(p[0] for p in pts), 4),
                round(max(p[1] for p in pts), 4),
            )
        size = getattr(self._pcb, "board_size", None)
        if size is not None:
            return (self._ox, self._oy, self._ox + float(size[0]), self._oy + float(size[1]))
        fps = self.footprints()
        if not fps:
            return (0.0, 0.0, 0.0, 0.0)
        return (
            min(f.x for f in fps),
            min(f.y for f in fps),
            max(f.x for f in fps),
            max(f.y for f in fps),
        )

    def footprints(self, refs: set[str] | None = None) -> list[FootprintInfo]:
        out: list[FootprintInfo] = []
        for fp in self._pcb.footprints:
            ref = str(fp.reference)
            if refs is not None and ref not in refs:
                continue
            fx, fy = float(fp.position[0]) + self._ox, float(fp.position[1]) + self._oy
            rot = float(fp.rotation or 0.0)
            layer = str(fp.layer)
            flip = layer == "B.Cu"
            pads: list[PadInfo] = []
            for p in fp.pads:
                lx, ly = float(p.position[0]), float(p.position[1])
                bx, by = _local_to_board(fx, fy, rot, lx, ly, flip=flip)
                sz = p.size or (0.0, 0.0)
                pads.append(
                    PadInfo(
                        number=str(p.number),
                        net=str(p.net_name or ""),
                        net_code=int(p.net_number or 0),
                        x=bx,
                        y=by,
                        w=round(float(sz[0]), 4),
                        h=round(float(sz[1]), 4),
                        layers=tuple(str(l) for l in (p.layers or ())),
                        pad_type=str(p.type or ""),
                        shape=str(p.shape or ""),
                    )
                )
            pads.sort(key=_pad_sort_key)
            bbox: Box | None = None
            if pads:
                bbox = (
                    round(min(p.x - p.w / 2.0 for p in pads), 4),
                    round(min(p.y - p.h / 2.0 for p in pads), 4),
                    round(max(p.x + p.w / 2.0 for p in pads), 4),
                    round(max(p.y + p.h / 2.0 for p in pads), 4),
                )
            out.append(
                FootprintInfo(
                    ref=ref,
                    value=str(fp.value or ""),
                    footprint=str(fp.name or ""),
                    x=round(fx, 4),
                    y=round(fy, 4),
                    rot=round(rot, 2),
                    layer=layer,
                    pads=tuple(pads),
                    bbox=bbox,
                )
            )
        out.sort(key=lambda f: f.ref)
        return out

    def tracks(self, *, net: str | None = None, layer: str | None = None, box: Box | None = None) -> list[TrackInfo]:
        out: list[TrackInfo] = []
        for s in self._pcb.segments:
            s_net = str(s.net_name or "")
            s_layer = str(s.layer or "")
            if net is not None and s_net != net:
                continue
            if layer is not None and s_layer != layer:
                continue
            x1, y1 = float(s.start[0]) + self._ox, float(s.start[1]) + self._oy
            x2, y2 = float(s.end[0]) + self._ox, float(s.end[1]) + self._oy
            if not _seg_hits_box(x1, y1, x2, y2, box):
                continue
            out.append(
                TrackInfo(
                    net=s_net,
                    net_code=int(s.net_number or 0),
                    layer=s_layer,
                    x1=round(x1, 4),
                    y1=round(y1, 4),
                    x2=round(x2, 4),
                    y2=round(y2, 4),
                    width=round(float(s.width), 4),
                    uid=str(getattr(s, "uuid", "") or ""),
                )
            )
        return out

    def vias(self, *, net: str | None = None, box: Box | None = None) -> list[ViaInfo]:
        out: list[ViaInfo] = []
        for v in self._pcb.vias:
            v_net = str(v.net_name or "")
            if net is not None and v_net != net:
                continue
            vx, vy = float(v.position[0]) + self._ox, float(v.position[1]) + self._oy
            if not _in_box(vx, vy, box):
                continue
            out.append(
                ViaInfo(
                    net=v_net,
                    net_code=int(v.net_number or 0),
                    x=round(vx, 4),
                    y=round(vy, 4),
                    size=round(float(v.size), 4),
                    drill=round(float(v.drill), 4),
                    layers=tuple(str(l) for l in (v.layers or ())),
                    uid=str(getattr(v, "uuid", "") or ""),
                )
            )
        return out

    def zones(self, *, net: str | None = None, layer: str | None = None) -> list[ZoneInfo]:
        out: list[ZoneInfo] = []
        for z in self._pcb.zones:
            z_net = str(z.net_name or "")
            if net is not None and z_net != net:
                continue
            raw_layers = [str(l) for l in (getattr(z, "layers", None) or ())]
            if not raw_layers and getattr(z, "layer", None):
                raw_layers = [str(z.layer)]
            if layer is not None and layer not in raw_layers:
                continue
            poly = list(getattr(z, "polygon", None) or ())
            bbox: Box | None = None
            if poly:
                bbox = (
                    round(min(float(p[0]) + self._ox for p in poly), 4),
                    round(min(float(p[1]) + self._oy for p in poly), 4),
                    round(max(float(p[0]) + self._ox for p in poly), 4),
                    round(max(float(p[1]) + self._oy for p in poly), 4),
                )
            out.append(
                ZoneInfo(
                    net=z_net,
                    layers=tuple(raw_layers),
                    priority=int(getattr(z, "priority", 0) or 0),
                    name=str(getattr(z, "name", "") or ""),
                    is_filled=bool(getattr(z, "filled_polygons", None)),
                    is_rule_area=bool(getattr(z, "keepout", None)),
                    clearance=float(getattr(z, "clearance", 0.0) or 0.0),
                    min_thickness=float(getattr(z, "min_thickness", 0.0) or 0.0),
                    vertex_count=len(poly),
                    bbox=bbox,
                    uid=str(getattr(z, "uuid", "") or ""),
                )
            )
        return out

    def move_fp(self, ref: str, x: float, y: float, rot: float | None = None) -> None:
        self._deny("move_fp")

    def set_refdes(self, ref: str, x: float, y: float, rot: float | None = None, layer: str | None = None, hide: bool | None = None) -> None:
        self._deny("set_refdes")

    def add_track(self, net: str, layer: str, x1: float, y1: float, x2: float, y2: float, width: float) -> Any:
        self._deny("add_track")

    def add_via(self, net: str, x: float, y: float, size: float = 0.6, drill: float = 0.3, layers: tuple[str, str] = ("F.Cu", "B.Cu")) -> Any:
        self._deny("add_via")

    def add_zone(self, net: str, layer: str, pts: list[Point], *, priority: int = 0, clearance: float = 0.2, min_thickness: float = 0.2, island_mode: str = "always", pad_connect: str | None = None) -> Any:
        self._deny("add_zone")

    def remove_tracks(self, predicate: Callable[[TrackInfo], bool]) -> int:
        self._deny("remove_tracks")
        return 0

    def remove_vias(self, predicate: Callable[[ViaInfo], bool]) -> int:
        self._deny("remove_vias")
        return 0

    def refill_zones(self, *, island_mode: str = "unchanged") -> int:
        self._deny("refill_zones")
        return 0

    def commit(self, message: str = "pcb_api transaction") -> None:
        pass

    def rollback(self) -> None:
        pass


class PcbnewBackend:
    """Headless KiCad 10 SWIG backend (runs under KiCad bundled Python 3.11)."""

    name = "pcbnew"

    def __init__(self, pcb_path: Path, *, read_only: bool = False, board: Any | None = None) -> None:
        self.path = pcb_path.resolve()
        self.read_only = read_only
        self._net_code_cache: dict[str, int] = {}
        self._net_name_cache: dict[int, str] = {}
        if board is not None:
            self._pcbnew = None
            self.board = board
        else:
            try:
                import pcbnew
            except ImportError as exc:
                raise ImportError(
                    "pcbnew is only available in KiCad 10's bundled Python 3.11. "
                    "Invoke this script via `python .agents/pcb.py run <script.py>`."
                ) from exc
            self._pcbnew = pcbnew
            self.board = pcbnew.LoadBoard(str(self.path))
        self._prime_net_cache()

    def _prime_net_cache(self) -> None:
        try:
            for item in self.board.GetTracks():
                if hasattr(item, "GetNetCode") and hasattr(item, "GetNetname"):
                    code = int(item.GetNetCode())
                    name = str(item.GetNetname())
                    if code > 0 and name:
                        self._net_code_cache[name] = code
                        self._net_name_cache[code] = name
        except (AttributeError, TypeError):
            pass
        try:
            for fp in self.board.GetFootprints():
                for pad in fp.Pads():
                    if hasattr(pad, "GetNetCode") and hasattr(pad, "GetNetname"):
                        code = int(pad.GetNetCode())
                        name = str(pad.GetNetname())
                        if code > 0 and name:
                            self._net_code_cache[name] = code
                            self._net_name_cache[code] = name
        except (AttributeError, TypeError):
            pass

    def _pn(self):
        if self._pcbnew is None:
            import pcbnew

            self._pcbnew = pcbnew
        return self._pcbnew

    def _check_writable(self, op: str) -> None:
        if self.read_only:
            raise ReadOnlyError(f"Cannot call {op}() without --apply.")

    def safe_net_name(self, obj: Any) -> str:
        """Return net name safely even if KiCad 10 SWIG yields a raw SwigPyObject (L-017)."""
        if obj is None:
            return ""
        if hasattr(obj, "GetNetname"):
            return str(obj.GetNetname())
        if hasattr(obj, "GetNetCode"):
            code = int(obj.GetNetCode())
            if code == 0:
                return ""
            if code in self._net_name_cache:
                return self._net_name_cache[code]
            try:
                for tr in self.board.GetTracks():
                    if hasattr(tr, "GetNetCode") and int(tr.GetNetCode()) == code and hasattr(tr, "GetNetname"):
                        return str(tr.GetNetname())
            except (AttributeError, TypeError):
                pass
        raise RuntimeError(f"Unable to resolve net name from raw object {type(obj).__name__!r} (KiCad 10 SWIG L-017)")

    def resolve_net_code(self, net_name: str, *, required: bool = True) -> int:
        """Resolve a net code safely even when FindNet() or GetNetInfo() returns a raw SwigPyObject (L-017)."""
        if net_name in self._net_code_cache:
            return self._net_code_cache[net_name]
        if hasattr(self.board, "GetNetcodeFromNetname"):
            try:
                code = int(self.board.GetNetcodeFromNetname(net_name))
                if code > 0:
                    self._net_code_cache[net_name] = code
                    self._net_name_cache[code] = net_name
                    return code
            except (AttributeError, TypeError):
                pass
        net_obj = self.board.FindNet(net_name)
        if net_obj is not None and hasattr(net_obj, "GetNetCode"):
            try:
                code = int(net_obj.GetNetCode())
                if code > 0:
                    self._net_code_cache[net_name] = code
                    self._net_name_cache[code] = net_name
                    return code
            except (AttributeError, TypeError):
                pass
        try:
            for item in self.board.GetTracks():
                if hasattr(item, "GetNetname") and item.GetNetname() == net_name:
                    code = int(item.GetNetCode())
                    self._net_code_cache[net_name] = code
                    self._net_name_cache[code] = net_name
                    return code
        except (AttributeError, TypeError):
            pass
        try:
            for fp in self.board.GetFootprints():
                for pad in fp.Pads():
                    if hasattr(pad, "GetNetname") and pad.GetNetname() == net_name:
                        code = int(pad.GetNetCode())
                        self._net_code_cache[net_name] = code
                        self._net_name_cache[code] = net_name
                        return code
        except (AttributeError, TypeError):
            pass
        if required:
            raise KeyError(f"Net not found (or raw SwigPyObject with no copper/pad fallback): {net_name!r}")
        return 0

    def board_bbox(self) -> Box:
        pn = self._pn()
        eb = self.board.GetBoardEdgesBoundingBox()
        return (
            round(pn.ToMM(eb.GetLeft()), 4),
            round(pn.ToMM(eb.GetTop()), 4),
            round(pn.ToMM(eb.GetRight()), 4),
            round(pn.ToMM(eb.GetBottom()), 4),
        )

    def _find_fp(self, ref: str) -> Any:
        for fp in self.board.GetFootprints():
            if fp.GetReference() == ref:
                return fp
        raise KeyError(f"Footprint not found: {ref!r}")

    def footprints(self, refs: set[str] | None = None) -> list[FootprintInfo]:
        pn = self._pn()
        out: list[FootprintInfo] = []
        for fp in self.board.GetFootprints():
            ref = str(fp.GetReference())
            if refs is not None and ref not in refs:
                continue
            pos = fp.GetPosition()
            pads: list[PadInfo] = []
            for p in fp.Pads():
                pp = p.GetPosition()
                sz = p.GetSize()
                ls = p.GetLayerSet()
                lnames = tuple(self.board.GetLayerName(lid) for lid in ls.Seq()) if hasattr(ls, "Seq") else ()
                attr_map = {
                    pn.PAD_ATTRIB_PTH: "thru_hole",
                    pn.PAD_ATTRIB_SMD: "smd",
                    pn.PAD_ATTRIB_NPTH: "np_thru_hole",
                    pn.PAD_ATTRIB_CONN: "connect",
                }
                shape_map = {
                    pn.PAD_SHAPE_CIRCLE: "circle",
                    pn.PAD_SHAPE_RECT: "rect",
                    pn.PAD_SHAPE_OVAL: "oval",
                    pn.PAD_SHAPE_ROUNDRECT: "roundrect",
                    pn.PAD_SHAPE_TRAPEZOID: "trapezoid",
                    pn.PAD_SHAPE_CUSTOM: "custom",
                }
                pads.append(
                    PadInfo(
                        number=str(p.GetNumber()),
                        net=self.safe_net_name(p),
                        net_code=int(p.GetNetCode()),
                        x=round(pn.ToMM(pp.x), 4),
                        y=round(pn.ToMM(pp.y), 4),
                        w=round(pn.ToMM(sz.x), 4),
                        h=round(pn.ToMM(sz.y), 4),
                        layers=lnames,
                        pad_type=attr_map.get(p.GetAttribute(), str(p.GetAttribute())),
                        shape=shape_map.get(p.GetShape(), str(p.GetShape())),
                    )
                )
            pads.sort(key=_pad_sort_key)
            bb = fp.GetBoundingBox(False, False)
            bbox = (
                round(pn.ToMM(bb.GetX()), 4),
                round(pn.ToMM(bb.GetY()), 4),
                round(pn.ToMM(bb.GetRight()), 4),
                round(pn.ToMM(bb.GetBottom()), 4),
            )
            out.append(
                FootprintInfo(
                    ref=ref,
                    value=str(fp.GetValue()),
                    footprint=str(fp.GetFPIDAsString()),
                    x=round(pn.ToMM(pos.x), 4),
                    y=round(pn.ToMM(pos.y), 4),
                    rot=round(float(fp.GetOrientationDegrees()), 2),
                    layer=str(fp.GetLayerName()),
                    pads=tuple(pads),
                    bbox=bbox,
                )
            )
        out.sort(key=lambda f: f.ref)
        return out

    def tracks(self, *, net: str | None = None, layer: str | None = None, box: Box | None = None) -> list[TrackInfo]:
        pn = self._pn()
        out: list[TrackInfo] = []
        for item in self.board.GetTracks():
            if item.GetClass() == "PCB_VIA":
                continue
            t_net = self.safe_net_name(item)
            t_layer = str(item.GetLayerName())
            if net is not None and t_net != net:
                continue
            if layer is not None and t_layer != layer:
                continue
            st, en = item.GetStart(), item.GetEnd()
            x1, y1 = pn.ToMM(st.x), pn.ToMM(st.y)
            x2, y2 = pn.ToMM(en.x), pn.ToMM(en.y)
            if not _seg_hits_box(x1, y1, x2, y2, box):
                continue
            out.append(
                TrackInfo(
                    net=t_net,
                    net_code=int(item.GetNetCode()),
                    layer=t_layer,
                    x1=round(x1, 4),
                    y1=round(y1, 4),
                    x2=round(x2, 4),
                    y2=round(y2, 4),
                    width=round(pn.ToMM(item.GetWidth()), 4),
                    uid=str(item.m_Uuid.AsString()) if hasattr(item, "m_Uuid") else "",
                )
            )
        return out

    def vias(self, *, net: str | None = None, box: Box | None = None) -> list[ViaInfo]:
        pn = self._pn()
        out: list[ViaInfo] = []
        for item in self.board.GetTracks():
            if item.GetClass() != "PCB_VIA":
                continue
            v_net = self.safe_net_name(item)
            if net is not None and v_net != net:
                continue
            pos = item.GetPosition()
            vx, vy = pn.ToMM(pos.x), pn.ToMM(pos.y)
            if not _in_box(vx, vy, box):
                continue
            out.append(
                ViaInfo(
                    net=v_net,
                    net_code=int(item.GetNetCode()),
                    x=round(vx, 4),
                    y=round(vy, 4),
                    size=round(pn.ToMM(item.GetWidth(item.TopLayer())), 4),
                    drill=round(pn.ToMM(item.GetDrillValue()), 4),
                    layers=(str(self.board.GetLayerName(item.TopLayer())), str(self.board.GetLayerName(item.BottomLayer()))),
                    uid=str(item.m_Uuid.AsString()) if hasattr(item, "m_Uuid") else "",
                )
            )
        return out

    def zones(self, *, net: str | None = None, layer: str | None = None) -> list[ZoneInfo]:
        pn = self._pn()
        out: list[ZoneInfo] = []
        for z in self.board.Zones():
            z_net = self.safe_net_name(z)
            if net is not None and z_net != net:
                continue
            ls = z.GetLayerSet()
            layers = tuple(self.board.GetLayerName(lid) for lid in ls.Seq()) if hasattr(ls, "Seq") else ()
            if layer is not None and layer not in layers:
                continue
            bb = z.GetBoundingBox()
            bbox = (
                round(pn.ToMM(bb.GetX()), 4),
                round(pn.ToMM(bb.GetY()), 4),
                round(pn.ToMM(bb.GetRight()), 4),
                round(pn.ToMM(bb.GetBottom()), 4),
            )
            outline = z.Outline()
            vc = outline.FullPointCount() if hasattr(outline, "FullPointCount") else 0
            out.append(
                ZoneInfo(
                    net=z_net,
                    layers=layers,
                    priority=int(z.GetAssignedPriority()),
                    name=str(z.GetZoneName()) if hasattr(z, "GetZoneName") else "",
                    is_filled=bool(z.IsFilled()) if hasattr(z, "IsFilled") else False,
                    is_rule_area=bool(z.GetIsRuleArea()) if hasattr(z, "GetIsRuleArea") else False,
                    clearance=round(pn.ToMM(z.GetLocalClearance()), 4),
                    min_thickness=round(pn.ToMM(z.GetMinThickness()), 4),
                    vertex_count=int(vc),
                    bbox=bbox,
                    uid=str(z.m_Uuid.AsString()) if hasattr(z, "m_Uuid") else "",
                )
            )
        return out

    def move_fp(self, ref: str, x: float, y: float, rot: float | None = None) -> None:
        self._check_writable("move_fp")
        pn = self._pn()
        fp = self._find_fp(ref)
        fp.SetPosition(pn.VECTOR2I(pn.FromMM(x), pn.FromMM(y)))
        if rot is not None:
            fp.SetOrientationDegrees(float(rot))

    def set_refdes(self, ref: str, x: float, y: float, rot: float | None = None, layer: str | None = None, hide: bool | None = None) -> None:
        self._check_writable("set_refdes")
        pn = self._pn()
        fp = self._find_fp(ref)
        rfield = fp.Reference()
        rfield.SetPosition(pn.VECTOR2I(pn.FromMM(x), pn.FromMM(y)))
        if rot is not None:
            rfield.SetTextAngleDegrees(float(rot))
        if layer is not None:
            lid = self.board.GetLayerID(layer)
            if lid == pn.UNDEFINED_LAYER:
                raise ValueError(f"Invalid layer: {layer!r}")
            rfield.SetLayer(lid)
        if hide is not None:
            rfield.SetVisible(not hide)

    def add_track(self, net: str, layer: str, x1: float, y1: float, x2: float, y2: float, width: float) -> Any:
        self._check_writable("add_track")
        pn = self._pn()
        lid = self.board.GetLayerID(layer)
        if lid == pn.UNDEFINED_LAYER:
            raise ValueError(f"Invalid layer: {layer!r}")
        code = self.resolve_net_code(net)
        tr = pn.PCB_TRACK(self.board)
        tr.SetStart(pn.VECTOR2I(pn.FromMM(x1), pn.FromMM(y1)))
        tr.SetEnd(pn.VECTOR2I(pn.FromMM(x2), pn.FromMM(y2)))
        tr.SetWidth(pn.FromMM(width))
        tr.SetLayer(lid)
        self.board.Add(tr)
        tr.SetNetCode(code)
        actual = self.safe_net_name(tr)
        if actual != net:
            self.board.Remove(tr)
            raise RuntimeError(f"Track net mismatch after board.Add(): expected {net!r}, got {actual!r} (L-017)")
        return tr

    def add_via(self, net: str, x: float, y: float, size: float = 0.6, drill: float = 0.3, layers: tuple[str, str] = ("F.Cu", "B.Cu")) -> Any:
        self._check_writable("add_via")
        pn = self._pn()
        top_id = self.board.GetLayerID(layers[0])
        bot_id = self.board.GetLayerID(layers[1])
        if top_id == pn.UNDEFINED_LAYER or bot_id == pn.UNDEFINED_LAYER:
            raise ValueError(f"Invalid via layers: {layers!r}")
        code = self.resolve_net_code(net)
        via = pn.PCB_VIA(self.board)
        via.SetPosition(pn.VECTOR2I(pn.FromMM(x), pn.FromMM(y)))
        via.SetWidth(pn.FromMM(size))
        via.SetDrill(pn.FromMM(drill))
        via.SetLayerPair(top_id, bot_id)
        self.board.Add(via)
        via.SetNetCode(code)
        actual = self.safe_net_name(via)
        if actual != net:
            self.board.Remove(via)
            raise RuntimeError(f"Via net mismatch after board.Add(): expected {net!r}, got {actual!r} (L-017)")
        return via

    def add_zone(
        self,
        net: str,
        layer: str,
        pts: list[Point],
        *,
        priority: int = 0,
        clearance: float = 0.2,
        min_thickness: float = 0.2,
        island_mode: str = "always",
        pad_connect: str | None = None,
    ) -> Any:
        self._check_writable("add_zone")
        if len(pts) < 3:
            raise ValueError("add_zone requires at least 3 polygon vertices")
        pn = self._pn()
        lid = self.board.GetLayerID(layer)
        if lid == pn.UNDEFINED_LAYER:
            raise ValueError(f"Invalid layer: {layer!r}")
        mode_key = island_mode.lower()
        if mode_key not in ISLAND_MODES or ISLAND_MODES[mode_key] < 0:
            raise ValueError(f"Invalid island_mode for new zone: {island_mode!r} (use always|never|area)")
        mode_map = {
            0: pn.ISLAND_REMOVAL_MODE_ALWAYS,
            1: pn.ISLAND_REMOVAL_MODE_NEVER,
            2: pn.ISLAND_REMOVAL_MODE_AREA,
        }
        code = self.resolve_net_code(net)
        z = pn.ZONE(self.board)
        z.SetLayer(lid)
        z.SetNetCode(code)
        z.SetAssignedPriority(priority)
        z.SetIslandRemovalMode(mode_map[ISLAND_MODES[mode_key]])
        z.SetLocalClearance(pn.FromMM(clearance))
        z.SetMinThickness(pn.FromMM(min_thickness))
        if pad_connect == "solid":
            z.SetPadConnection(pn.ZONE_CONNECTION_FULL)
        elif pad_connect == "thermal":
            z.SetPadConnection(pn.ZONE_CONNECTION_THERMAL)
        poly = z.Outline()
        poly.NewOutline()
        for px, py in pts:
            poly.Append(pn.FromMM(px), pn.FromMM(py))
        self.board.Add(z)
        actual = self.safe_net_name(z)
        if actual != net:
            self.board.Remove(z)
            raise RuntimeError(f"Zone net mismatch after board.Add(): expected {net!r}, got {actual!r} (L-017)")
        return z

    def remove_tracks(self, predicate: Callable[[TrackInfo], bool]) -> int:
        self._check_writable("remove_tracks")
        pn = self._pn()
        to_remove = []
        for item in list(self.board.GetTracks()):
            if item.GetClass() == "PCB_VIA":
                continue
            st, en = item.GetStart(), item.GetEnd()
            info = TrackInfo(
                net=self.safe_net_name(item),
                net_code=int(item.GetNetCode()),
                layer=str(item.GetLayerName()),
                x1=round(pn.ToMM(st.x), 4),
                y1=round(pn.ToMM(st.y), 4),
                x2=round(pn.ToMM(en.x), 4),
                y2=round(pn.ToMM(en.y), 4),
                width=round(pn.ToMM(item.GetWidth()), 4),
                uid=str(item.m_Uuid.AsString()) if hasattr(item, "m_Uuid") else "",
            )
            if predicate(info):
                to_remove.append(item)
        for item in to_remove:
            self.board.Remove(item)
        return len(to_remove)

    def remove_vias(self, predicate: Callable[[ViaInfo], bool]) -> int:
        self._check_writable("remove_vias")
        pn = self._pn()
        to_remove = []
        for item in list(self.board.GetTracks()):
            if item.GetClass() != "PCB_VIA":
                continue
            pos = item.GetPosition()
            info = ViaInfo(
                net=self.safe_net_name(item),
                net_code=int(item.GetNetCode()),
                x=round(pn.ToMM(pos.x), 4),
                y=round(pn.ToMM(pos.y), 4),
                size=round(pn.ToMM(item.GetWidth(item.TopLayer())), 4),
                drill=round(pn.ToMM(item.GetDrillValue()), 4),
                layers=(str(self.board.GetLayerName(item.TopLayer())), str(self.board.GetLayerName(item.BottomLayer()))),
                uid=str(item.m_Uuid.AsString()) if hasattr(item, "m_Uuid") else "",
            )
            if predicate(info):
                to_remove.append(item)
        for item in to_remove:
            self.board.Remove(item)
        return len(to_remove)

    def refill_zones(self, *, island_mode: str = "unchanged") -> int:
        self._check_writable("refill_zones")
        pn = self._pn()
        key = island_mode.lower()
        if key not in ISLAND_MODES:
            raise ValueError(f"Invalid island_mode {island_mode!r}; use always|never|area|unchanged")
        mode_val = ISLAND_MODES[key]
        zones = self.board.Zones()
        if mode_val >= 0:
            mode_map = {
                0: pn.ISLAND_REMOVAL_MODE_ALWAYS,
                1: pn.ISLAND_REMOVAL_MODE_NEVER,
                2: pn.ISLAND_REMOVAL_MODE_AREA,
            }
            for z in zones:
                z.SetIslandRemovalMode(mode_map[mode_val])
        filler = pn.ZONE_FILLER(self.board)
        if not filler.Fill(zones):
            raise RuntimeError("ZONE_FILLER.Fill() returned False")
        return len(zones)

    def commit(self, message: str = "pcb_api transaction") -> None:
        self._check_writable("commit")
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        self.board.Save(str(tmp))
        os.replace(tmp, self.path)

    def rollback(self) -> None:
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        if tmp.exists():
            tmp.unlink(missing_ok=True)


class KipyBackend:
    """Live KiCad 10 GUI IPC backend (`kicad-python` / `kipy`); KiCad 11-proof commit model."""

    name = "kipy"

    def __init__(self, pcb_path: Path, *, read_only: bool = False, board: Any | None = None, timeout_ms: int = 2000) -> None:
        self.path = pcb_path.resolve()
        self.read_only = read_only
        self._commit: Any | None = None
        if board is not None:
            self._board = board
        else:
            from kipy import KiCad

            self._board = KiCad(timeout_ms=timeout_ms).get_board()
            if Path(self._board.name).name != self.path.name:
                raise RuntimeError(
                    f"Live KiCad GUI board ({self._board.name!r}) does not match target ({self.path.name!r})."
                )

    def _check_writable(self, op: str) -> None:
        if self.read_only:
            raise ReadOnlyError(f"Cannot call {op}() without --apply.")

    def _ensure_commit(self) -> Any:
        if self._commit is None:
            self._commit = self._board.begin_commit()
        return self._commit

    def _to_mm(self, val: int) -> float:
        return round(float(val) / 1_000_000.0, 4)

    def _from_mm(self, val: float) -> int:
        return int(round(val * 1_000_000.0))

    def board_bbox(self) -> Box:
        fps = self.footprints()
        if not fps:
            return (0.0, 0.0, 0.0, 0.0)
        return (min(f.x for f in fps), min(f.y for f in fps), max(f.x for f in fps), max(f.y for f in fps))

    def footprints(self, refs: set[str] | None = None) -> list[FootprintInfo]:
        out: list[FootprintInfo] = []
        for fp in self._board.get_footprints():
            ref = str(fp.reference_field.text.value)
            if refs is not None and ref not in refs:
                continue
            pos = fp.position
            rot = float(fp.orientation.degrees) if hasattr(fp, "orientation") else 0.0
            layer = str(self._board.get_layer_name(fp.layer))
            out.append(
                FootprintInfo(
                    ref=ref,
                    value=str(fp.value_field.text.value) if hasattr(fp, "value_field") else "",
                    footprint=str(getattr(getattr(fp, "definition", None), "id", "")),
                    x=self._to_mm(pos.x),
                    y=self._to_mm(pos.y),
                    rot=round(rot, 2),
                    layer=layer,
                    pads=(),
                )
            )
        out.sort(key=lambda f: f.ref)
        return out

    def tracks(self, *, net: str | None = None, layer: str | None = None, box: Box | None = None) -> list[TrackInfo]:
        out: list[TrackInfo] = []
        for tr in self._board.get_tracks():
            t_net = str(tr.net.name) if getattr(tr, "net", None) else ""
            t_layer = str(self._board.get_layer_name(tr.layer))
            if net is not None and t_net != net:
                continue
            if layer is not None and t_layer != layer:
                continue
            x1, y1 = self._to_mm(tr.start.x), self._to_mm(tr.start.y)
            x2, y2 = self._to_mm(tr.end.x), self._to_mm(tr.end.y)
            if not _seg_hits_box(x1, y1, x2, y2, box):
                continue
            out.append(
                TrackInfo(
                    net=t_net,
                    net_code=int(tr.net.code) if getattr(tr, "net", None) else 0,
                    layer=t_layer,
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                    width=self._to_mm(tr.width),
                    uid=str(tr.id.value) if hasattr(tr, "id") else "",
                )
            )
        return out

    def vias(self, *, net: str | None = None, box: Box | None = None) -> list[ViaInfo]:
        out: list[ViaInfo] = []
        for v in self._board.get_vias():
            v_net = str(v.net.name) if getattr(v, "net", None) else ""
            if net is not None and v_net != net:
                continue
            vx, vy = self._to_mm(v.position.x), self._to_mm(v.position.y)
            if not _in_box(vx, vy, box):
                continue
            out.append(
                ViaInfo(
                    net=v_net,
                    net_code=int(v.net.code) if getattr(v, "net", None) else 0,
                    x=vx,
                    y=vy,
                    size=self._to_mm(v.diameter),
                    drill=self._to_mm(v.drill_diameter),
                    layers=tuple(str(self._board.get_layer_name(l)) for l in getattr(v, "layers", ())),
                    uid=str(v.id.value) if hasattr(v, "id") else "",
                )
            )
        return out

    def zones(self, *, net: str | None = None, layer: str | None = None) -> list[ZoneInfo]:
        out: list[ZoneInfo] = []
        for z in self._board.get_zones():
            z_net = str(z.net.name) if getattr(z, "net", None) else ""
            if net is not None and z_net != net:
                continue
            layers = tuple(str(self._board.get_layer_name(l)) for l in getattr(z, "layers", ()))
            if layer is not None and layer not in layers:
                continue
            out.append(
                ZoneInfo(
                    net=z_net,
                    layers=layers,
                    priority=int(getattr(z, "priority", 0)),
                    name=str(getattr(z, "name", "")),
                    is_filled=bool(getattr(z, "filled", False)),
                    is_rule_area=False,
                    clearance=self._to_mm(getattr(z, "clearance", 0)),
                    min_thickness=self._to_mm(getattr(z, "min_thickness", 0)),
                    vertex_count=0,
                    uid=str(z.id.value) if hasattr(z, "id") else "",
                )
            )
        return out

    def move_fp(self, ref: str, x: float, y: float, rot: float | None = None) -> None:
        self._check_writable("move_fp")
        from kipy.geometry import Angle, Vector2

        for fp in self._board.get_footprints():
            if str(fp.reference_field.text.value) == ref:
                self._ensure_commit()
                fp.position = Vector2.from_xy(self._from_mm(x), self._from_mm(y))
                if rot is not None:
                    fp.orientation = Angle.from_degrees(float(rot))
                self._board.update_items([fp])
                return
        raise KeyError(f"Footprint not found in live board: {ref!r}")

    def set_refdes(self, ref: str, x: float, y: float, rot: float | None = None, layer: str | None = None, hide: bool | None = None) -> None:
        self._check_writable("set_refdes")
        raise NotImplementedError("set_refdes is not yet implemented on KipyBackend; use --backend pcbnew.")

    def add_track(self, net: str, layer: str, x1: float, y1: float, x2: float, y2: float, width: float) -> Any:
        self._check_writable("add_track")
        from kipy.board_types import Track
        from kipy.geometry import Vector2

        self._ensure_commit()
        net_obj = self._find_net(net)
        tr = Track()
        tr.start = Vector2.from_xy(self._from_mm(x1), self._from_mm(y1))
        tr.end = Vector2.from_xy(self._from_mm(x2), self._from_mm(y2))
        tr.width = self._from_mm(width)
        tr.layer = self._board.get_layer_by_name(layer)
        tr.net = net_obj
        created = self._board.create_items([tr])
        return created[0] if created else tr

    def add_via(self, net: str, x: float, y: float, size: float = 0.6, drill: float = 0.3, layers: tuple[str, str] = ("F.Cu", "B.Cu")) -> Any:
        self._check_writable("add_via")
        from kipy.board_types import Via
        from kipy.geometry import Vector2

        self._ensure_commit()
        net_obj = self._find_net(net)
        v = Via()
        v.position = Vector2.from_xy(self._from_mm(x), self._from_mm(y))
        v.diameter = self._from_mm(size)
        v.drill_diameter = self._from_mm(drill)
        v.net = net_obj
        created = self._board.create_items([v])
        return created[0] if created else v

    def add_zone(self, net: str, layer: str, pts: list[Point], *, priority: int = 0, clearance: float = 0.2, min_thickness: float = 0.2, island_mode: str = "always", pad_connect: str | None = None) -> Any:
        self._check_writable("add_zone")
        raise NotImplementedError("add_zone is not yet implemented on KipyBackend; use --backend pcbnew.")

    def remove_tracks(self, predicate: Callable[[TrackInfo], bool]) -> int:
        self._check_writable("remove_tracks")
        raw = list(self._board.get_tracks())
        infos = self.tracks()
        ids = [r for r, info in zip(raw, infos) if predicate(info)]
        if ids:
            self._ensure_commit()
            self._board.remove_items(ids)
        return len(ids)

    def remove_vias(self, predicate: Callable[[ViaInfo], bool]) -> int:
        self._check_writable("remove_vias")
        raw = list(self._board.get_vias())
        infos = self.vias()
        ids = [r for r, info in zip(raw, infos) if predicate(info)]
        if ids:
            self._ensure_commit()
            self._board.remove_items(ids)
        return len(ids)

    def refill_zones(self, *, island_mode: str = "unchanged") -> int:
        self._check_writable("refill_zones")
        self._board.refill_zones(block=True)
        return len(self._board.get_zones())

    def _find_net(self, net_name: str) -> Any:
        for n in self._board.get_nets():
            if n.name == net_name:
                return n
        raise KeyError(f"Net not found in live board: {net_name!r}")

    def commit(self, message: str = "pcb_api transaction") -> None:
        self._check_writable("commit")
        if self._commit is not None:
            self._board.push_commit(self._commit, message)
            self._board.save()
            self._commit = None

    def rollback(self) -> None:
        if self._commit is not None:
            self._board.drop_commit(self._commit)
            self._commit = None


class BoardSession:
    """High-level transactional board session exposed to custom scripts via `pcb.py run`."""

    def __init__(self, backend: BoardBackend) -> None:
        self.backend = backend
        self.path = backend.path
        self.dirty = False

    @property
    def read_only(self) -> bool:
        return self.backend.read_only

    @property
    def board_bbox(self) -> Box:
        return self.backend.board_bbox()

    def footprints(self, refs: Iterable[str] | None = None) -> list[FootprintInfo]:
        return self.backend.footprints(set(refs) if refs is not None else None)

    def footprint(self, ref: str) -> FootprintInfo:
        fps = self.backend.footprints({ref})
        if not fps:
            raise KeyError(f"Footprint not found: {ref!r}")
        return fps[0]

    def tracks(self, *, net: str | None = None, layer: str | None = None, box: Box | None = None) -> list[TrackInfo]:
        return self.backend.tracks(net=net, layer=layer, box=box)

    def vias(self, *, net: str | None = None, box: Box | None = None) -> list[ViaInfo]:
        return self.backend.vias(net=net, box=box)

    def zones(self, *, net: str | None = None, layer: str | None = None) -> list[ZoneInfo]:
        return self.backend.zones(net=net, layer=layer)

    def net_stats(self, nets: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
        filt = set(nets) if nets is not None else None
        stats: dict[str, dict[str, Any]] = defaultdict(lambda: {"segments": 0, "length_mm": 0.0, "vias": 0, "layers": set()})
        for t in self.tracks():
            if filt is not None and t.net not in filt:
                continue
            s = stats[t.net]
            s["segments"] += 1
            s["length_mm"] += t.length
            s["layers"].add(t.layer)
        for v in self.vias():
            if filt is not None and v.net not in filt:
                continue
            stats[v.net]["vias"] += 1
        return {
            k: {
                "segments": v["segments"],
                "length_mm": round(v["length_mm"], 3),
                "vias": v["vias"],
                "layers": sorted(v["layers"]),
            }
            for k, v in sorted(stats.items())
        }

    def drc(self, *, schematic_parity: bool = False):
        from .reports import run_drc

        return run_drc(self.path, schematic_parity=schematic_parity)

    def layout_quality(self) -> dict[str, Any]:
        from .reports import audit_layout

        return audit_layout(self.path)

    def move_fp(self, ref: str, x: float, y: float, rot: float | None = None) -> None:
        self.backend.move_fp(ref, x, y, rot)
        self.dirty = True

    def set_refdes(self, ref: str, x: float, y: float, rot: float | None = None, layer: str | None = None, hide: bool | None = None) -> None:
        self.backend.set_refdes(ref, x, y, rot, layer, hide)
        self.dirty = True

    def add_track(self, net: str, layer: str, x1: float, y1: float, x2: float, y2: float, width: float) -> Any:
        res = self.backend.add_track(net, layer, x1, y1, x2, y2, width)
        self.dirty = True
        return res

    def add_via(self, net: str, x: float, y: float, size: float = 0.6, drill: float = 0.3, layers: tuple[str, str] = ("F.Cu", "B.Cu")) -> Any:
        res = self.backend.add_via(net, x, y, size, drill, layers)
        self.dirty = True
        return res

    def add_zone(
        self,
        net: str,
        layer: str,
        pts: list[Point],
        *,
        priority: int = 0,
        clearance: float = 0.2,
        min_thickness: float = 0.2,
        island_mode: str = "always",
        pad_connect: str | None = None,
    ) -> Any:
        res = self.backend.add_zone(
            net,
            layer,
            pts,
            priority=priority,
            clearance=clearance,
            min_thickness=min_thickness,
            island_mode=island_mode,
            pad_connect=pad_connect,
        )
        self.dirty = True
        return res

    def add_rect_zone(
        self,
        net: str,
        layer: str,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        *,
        chamfer: float = 0.0,
        priority: int = 0,
        clearance: float = 0.2,
        min_thickness: float = 0.2,
        island_mode: str = "always",
        pad_connect: str | None = None,
    ) -> Any:
        pts = chamfer_rect_pts(x0, y0, x1, y1, chamfer)
        return self.add_zone(
            net,
            layer,
            pts,
            priority=priority,
            clearance=clearance,
            min_thickness=min_thickness,
            island_mode=island_mode,
            pad_connect=pad_connect,
        )

    def remove_tracks(self, predicate: Callable[[TrackInfo], bool]) -> int:
        n = self.backend.remove_tracks(predicate)
        if n:
            self.dirty = True
        return n

    def remove_vias(self, predicate: Callable[[ViaInfo], bool]) -> int:
        n = self.backend.remove_vias(predicate)
        if n:
            self.dirty = True
        return n

    def refill_zones(self, *, island_mode: str = "unchanged") -> int:
        n = self.backend.refill_zones(island_mode=island_mode)
        self.dirty = True
        return n

    def route(
        self,
        nets: list[str],
        *,
        layers: list[str] | None = None,
        track_width: float | None = None,
        via_cost: int | None = None,
        force_reroute: bool = False,
        timeout: int = 300,
    ) -> RouteResult:
        """Invoke KiCadRoutingTools safely in staged batches (blocks '*' per L-013)."""
        if self.read_only:
            raise ReadOnlyError("route() requires --apply.")
        if not nets or any(n.strip() == "*" for n in nets):
            raise ValueError("Refusing wildcard '--nets *' (L-013); pass explicit staged batches (<= 15 nets).")
        route_py = KRT_DIR / "py_router" / "route.py"
        if not route_py.is_file():
            raise FileNotFoundError(f"KiCadRoutingTools not found at {route_py}")
        kicad_py = str(find_kicad_python(required=True))
        cmd = [
            kicad_py,
            str(route_py),
            str(self.path),
            "--nets",
            *nets,
            "--fab-tier",
            "standard",
            "--escalation",
            "off",
            "--no-fix-drc-settings",
        ]
        if layers:
            cmd.extend(["--layers", *layers])
        if track_width is not None:
            cmd.extend(["--track-width", str(track_width)])
        if via_cost is not None:
            cmd.extend(["--via-cost", str(via_cost)])
        if force_reroute:
            cmd.append("--force-reroute")
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=EDIT_DIR)
        if res.returncode == 0:
            self.dirty = True
        return RouteResult(returncode=res.returncode, stdout=res.stdout, stderr=res.stderr, nets=tuple(nets))

    def commit(self, message: str = "pcb_api transaction") -> None:
        if self.dirty:
            self.backend.commit(message)
            self.dirty = False

    def rollback(self) -> None:
        self.backend.rollback()
        self.dirty = False


def load_board(target: str | Path | None = None, *, backend: str = "auto", apply: bool = False) -> BoardSession:
    """Open a board with the appropriate backend.

    - `backend="auto"` chooses `read` (fast `kicad-tools` in system Python) when `apply=False`,
      or `kipy` (when live GUI matches) / `pcbnew` (when headless KiCad Python) when `apply=True`.
    """
    _, pcb_path = resolve_board_key(target)
    chosen = backend.lower()
    if chosen == "auto":
        if not apply:
            chosen = "read"
        elif has_kipy():
            try:
                from kipy import KiCad

                name = KiCad(timeout_ms=400).get_board().name
                chosen = "kipy" if name and Path(name).name == pcb_path.name else "pcbnew"
            except Exception:
                chosen = "pcbnew"
        elif has_pcbnew():
            chosen = "pcbnew"
        else:
            raise RuntimeError("No writable backend available in this Python interpreter; use `pcb.py run --apply`.")

    if chosen == "read":
        return BoardSession(ReadOnlyKToolsBackend(pcb_path))
    if chosen == "kipy":
        return BoardSession(KipyBackend(pcb_path, read_only=not apply))
    if chosen == "pcbnew":
        return BoardSession(PcbnewBackend(pcb_path, read_only=not apply))
    raise ValueError(f"Unknown backend {backend!r}; expected auto|read|kipy|pcbnew")
