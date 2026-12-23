"""Typed DRC/ERC/BOM report loaders, layout-quality wrapper, and semantic netlist diff."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .runtime import AUDIT_DIR, BOARDS, find_kicad_cli, resolve_board_key, resolve_schematic_target

if str(AUDIT_DIR) not in sys.path:
    sys.path.insert(0, str(AUDIT_DIR))


@dataclass(frozen=True)
class Finding:
    severity: str
    type: str
    description: str
    items: tuple[dict[str, Any], ...]
    sheet: str = "/"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DrcReport:
    path: Path | None
    date: str | None
    violations: tuple[Finding, ...]
    unconnected_items: tuple[dict[str, Any], ...]
    schematic_parity: tuple[dict[str, Any], ...]

    @property
    def errors(self) -> list[Finding]:
        return [v for v in self.violations if v.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [v for v in self.violations if v.severity == "warning"]

    def filter(
        self,
        *,
        severity: str | None = None,
        types: set[str] | list[str] | None = None,
        text: str | None = None,
    ) -> list[Finding]:
        type_set = set(types) if types is not None else None
        needle = text.lower() if text else None
        out: list[Finding] = []
        for v in self.violations:
            if severity and v.severity != severity:
                continue
            if type_set is not None and v.type not in type_set:
                continue
            if needle:
                blob = f"{v.type} {v.description} " + " ".join(
                    str(i.get("description", "")) for i in v.items
                )
                if needle not in blob.lower():
                    continue
            out.append(v)
        return out

    def summary(self) -> str:
        return f"{len(self.errors)}E/{len(self.warnings)}W | Unconnected={len(self.unconnected_items)} | Parity={len(self.schematic_parity)}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path) if self.path else None,
            "date": self.date,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "unconnected": len(self.unconnected_items),
            "schematic_parity": len(self.schematic_parity),
            "violations": [v.to_dict() for v in self.violations],
        }


@dataclass(frozen=True)
class ErcReport:
    path: Path | None
    date: str | None
    violations: tuple[Finding, ...]

    @property
    def errors(self) -> list[Finding]:
        return [v for v in self.violations if v.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [v for v in self.violations if v.severity == "warning"]

    def filter(
        self,
        *,
        severity: str | None = None,
        types: set[str] | list[str] | None = None,
        sheet: str | None = None,
        text: str | None = None,
    ) -> list[Finding]:
        type_set = set(types) if types is not None else None
        needle = text.lower() if text else None
        out: list[Finding] = []
        for v in self.violations:
            if severity and v.severity != severity:
                continue
            if type_set is not None and v.type not in type_set:
                continue
            if sheet and sheet not in v.sheet:
                continue
            if needle:
                blob = f"{v.type} {v.sheet} {v.description} " + " ".join(
                    str(i.get("description", "")) for i in v.items
                )
                if needle not in blob.lower():
                    continue
            out.append(v)
        return out

    def summary(self) -> str:
        return f"{len(self.errors)}E/{len(self.warnings)}W"

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path) if self.path else None,
            "date": self.date,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "violations": [v.to_dict() for v in self.violations],
        }


@dataclass(frozen=True)
class SemanticDiff:
    added_refs: tuple[str, ...]
    removed_refs: tuple[str, ...]
    changed_components: tuple[dict[str, Any], ...]
    added_nets: tuple[str, ...]
    removed_nets: tuple[str, ...]
    changed_nets: tuple[dict[str, Any], ...]

    @property
    def has_changes(self) -> bool:
        return bool(
            self.added_refs
            or self.removed_refs
            or self.changed_components
            or self.added_nets
            or self.removed_nets
            or self.changed_nets
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def format_summary(self) -> str:
        if not self.has_changes:
            return "No electrical changes (UUID/coordinate-only diff ignored)."
        parts: list[str] = []
        if self.added_refs:
            parts.append(f"+refs({len(self.added_refs)}): {', '.join(self.added_refs[:10])}")
        if self.removed_refs:
            parts.append(f"-refs({len(self.removed_refs)}): {', '.join(self.removed_refs[:10])}")
        if self.changed_components:
            parts.append(f"~refs({len(self.changed_components)})")
        if self.added_nets:
            parts.append(f"+nets({len(self.added_nets)}): {', '.join(self.added_nets[:10])}")
        if self.removed_nets:
            parts.append(f"-nets({len(self.removed_nets)}): {', '.join(self.removed_nets[:10])}")
        if self.changed_nets:
            parts.append(f"~nets({len(self.changed_nets)})")
        return " | ".join(parts)


def _resolve_report_path(target: str | Path, kind: str) -> Path:
    text = str(target)
    if text in BOARDS:
        return BOARDS[text].drc_report if kind == "drc" else BOARDS[text].erc_report
    return Path(target)


def load_drc(target: str | Path) -> DrcReport:
    path = _resolve_report_path(target, "drc")
    data = json.loads(path.read_text(encoding="utf-8"))
    return _drc_from_dict(data, path)


def _drc_from_dict(data: dict[str, Any], path: Path | None) -> DrcReport:
    viols = tuple(
        Finding(
            severity=str(v.get("severity", "unknown")),
            type=str(v.get("type", "unknown")),
            description=str(v.get("description", "")),
            items=tuple(v.get("items") or ()),
        )
        for v in data.get("violations", [])
    )
    return DrcReport(
        path=path,
        date=data.get("date"),
        violations=viols,
        unconnected_items=tuple(data.get("unconnected_items") or ()),
        schematic_parity=tuple(data.get("schematic_parity") or ()),
    )


def load_erc(target: str | Path) -> ErcReport:
    path = _resolve_report_path(target, "erc")
    data = json.loads(path.read_text(encoding="utf-8"))
    viols: list[Finding] = []
    for sheet in data.get("sheets", []):
        spath = str(sheet.get("path", "/"))
        for v in sheet.get("violations", []):
            viols.append(
                Finding(
                    severity=str(v.get("severity", "unknown")),
                    type=str(v.get("type", "unknown")),
                    description=str(v.get("description", "")),
                    items=tuple(v.get("items") or ()),
                    sheet=spath,
                )
            )
    return ErcReport(path=path, date=data.get("date"), violations=tuple(viols))


def load_bom(target: str | Path) -> dict[str, tuple[str, str]]:
    import kicad_parse

    text = str(target)
    path = BOARDS[text].bom_csv if text in BOARDS else Path(target)
    return kicad_parse.parse_bom(path)


def run_drc(target: str | Path | None = None, *, schematic_parity: bool = False) -> DrcReport:
    _, pcb_path = resolve_board_key(target)
    cli = str(find_kicad_cli(required=True))
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        out_json = Path(tf.name)
    try:
        cmd = [cli, "pcb", "drc", "--format", "json", "--output", str(out_json)]
        if schematic_parity:
            cmd.append("--schematic-parity")
        cmd.append(str(pcb_path))
        subprocess.run(cmd, capture_output=True, text=True, check=False)
        if not out_json.is_file() or out_json.stat().st_size == 0:
            raise RuntimeError(f"kicad-cli drc produced no output for {pcb_path}")
        data = json.loads(out_json.read_text(encoding="utf-8"))
    finally:
        out_json.unlink(missing_ok=True)
    return _drc_from_dict(data, pcb_path)


def audit_layout(target: str | Path | None = None) -> dict[str, Any]:
    import layout_checks

    _, pcb_path = resolve_board_key(target)
    return layout_checks.audit_layout_quality(pcb_path)


def _extract_netlist_state(net_text: str) -> tuple[dict[str, dict[str, str]], dict[str, set[str]]]:
    """Parse KiCad S-expr netlist into ({ref: {value, footprint}}, {net: {(ref.pin)}})."""
    from .schematic import find_blocks, prop_value

    comps: dict[str, dict[str, str]] = {}
    for blk in find_blocks(net_text, "comp"):
        import re

        m_ref = re.search(r'\(ref\s+"([^"]+)"\)', blk)
        if not m_ref:
            continue
        m_val = re.search(r'\(value\s+"([^"]*)"\)', blk)
        m_fp = re.search(r'\(footprint\s+"([^"]*)"\)', blk)
        comps[m_ref.group(1)] = {
            "value": m_val.group(1) if m_val else prop_value(blk, "Value"),
            "footprint": m_fp.group(1) if m_fp else prop_value(blk, "Footprint"),
        }

    nets: dict[str, set[str]] = defaultdict(set)
    import re

    for blk in find_blocks(net_text, "net"):
        m_name = re.search(r'\(name\s+"([^"]+)"\)', blk)
        if not m_name:
            continue
        name = m_name.group(1)
        for node in find_blocks(blk, "node"):
            mr = re.search(r'\(ref\s+"([^"]+)"\)', node)
            mp = re.search(r'\(pin\s+"([^"]+)"\)', node)
            if mr and mp:
                nets[name].add(f"{mr.group(1)}.{mp.group(1)}")
    return comps, dict(nets)


def _load_netlist_text(target: str | Path) -> str:
    p = Path(target)
    if str(target) in BOARDS or p.suffix == ".kicad_sch":
        _, sch_path = resolve_schematic_target(target)
        cli = str(find_kicad_cli(required=True))
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "board.net"
            res = subprocess.run(
                [cli, "sch", "export", "netlist", "--output", str(out), str(sch_path)],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                raise RuntimeError(f"kicad-cli netlist export failed: {res.stderr or res.stdout}")
            return out.read_text(encoding="utf-8", errors="replace")
    return p.read_text(encoding="utf-8", errors="replace")


def semantic_diff(before: str | Path, after: str | Path) -> SemanticDiff:
    """Compare two netlists or schematics electrically, ignoring UUID and coordinate noise."""
    comps_a, nets_a = _extract_netlist_state(_load_netlist_text(before))
    comps_b, nets_b = _extract_netlist_state(_load_netlist_text(after))

    refs_a, refs_b = set(comps_a), set(comps_b)
    changed_comps: list[dict[str, Any]] = []
    for ref in sorted(refs_a & refs_b):
        if comps_a[ref] != comps_b[ref]:
            changed_comps.append({"ref": ref, "before": comps_a[ref], "after": comps_b[ref]})

    net_names_a, net_names_b = set(nets_a), set(nets_b)
    changed_nets: list[dict[str, Any]] = []
    for net in sorted(net_names_a & net_names_b):
        pa, pb = nets_a[net], nets_b[net]
        if pa != pb:
            changed_nets.append(
                {
                    "net": net,
                    "added_pins": sorted(pb - pa),
                    "removed_pins": sorted(pa - pb),
                }
            )

    return SemanticDiff(
        added_refs=tuple(sorted(refs_b - refs_a)),
        removed_refs=tuple(sorted(refs_a - refs_b)),
        changed_components=tuple(changed_comps),
        added_nets=tuple(sorted(net_names_b - net_names_a)),
        removed_nets=tuple(sorted(net_names_a - net_names_b)),
        changed_nets=tuple(changed_nets),
    )
