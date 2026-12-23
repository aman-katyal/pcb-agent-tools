"""KiCad 10 schematic inspection and surgical editing helpers (pure stdlib + optional kicad-tools)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .runtime import EDIT_DIR, find_kicad_cli, resolve_board_key, resolve_schematic_target

if str(EDIT_DIR) not in sys.path:
    sys.path.insert(0, str(EDIT_DIR))


@dataclass(frozen=True)
class SymbolInfo:
    ref: str
    value: str
    lib_id: str
    footprint: str
    sheet: str
    x: float
    y: float
    rot: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def find_blocks(text: str, head: str) -> list[str]:
    import sch_tools

    return sch_tools._find_blocks(text, head)


def prop_value(block: str, name: str) -> str:
    import sch_tools

    return sch_tools._prop(block, name)


def check_parens_balanced(text: str) -> None:
    import sch_tools

    sch_tools._check_parens_balanced(text)


def replace_exact(text: str, old: str, new: str, *, expected: int = 1) -> str:
    """Replace exact substring asserting match count (prevents silent drift, L-015)."""
    found = text.count(old)
    if found != expected:
        raise ValueError(f"Expected {expected} occurrence(s) of target text, found {found}: {old[:80]!r}")
    out = text.replace(old, new)
    check_parens_balanced(out)
    return out


class SchematicSession:
    """Read/inspect KiCad 10 schematics with optional surgical, paren-checked edits."""

    def __init__(self, root_sch: Path) -> None:
        self.root_sch = root_sch.resolve()
        if not self.root_sch.is_file():
            raise FileNotFoundError(f"Schematic not found: {self.root_sch}")

    def sheets(self) -> list[Path]:
        import sch_tools

        return sch_tools._sheet_files(self.root_sch)

    def symbols(self, *, ref: str | None = None, sheet: str | None = None) -> list[SymbolInfo]:
        """List placed schematic symbols across hierarchical sheets."""
        out: list[SymbolInfo] = []
        for s_path in self.sheets():
            if sheet and sheet.lower() not in s_path.name.lower():
                continue
            text = s_path.read_text(encoding="utf-8", errors="replace")
            for blk in find_blocks(text, "symbol"):
                if "(lib_id " not in blk:
                    continue
                r = prop_value(blk, "Reference")
                if not r or r.startswith("#"):
                    continue
                if ref and r != ref:
                    continue
                m_lib = re.search(r'\(lib_id\s+"([^"]+)"\)', blk)
                m_at = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)", blk)
                out.append(
                    SymbolInfo(
                        ref=r,
                        value=prop_value(blk, "Value"),
                        lib_id=m_lib.group(1) if m_lib else "",
                        footprint=prop_value(blk, "Footprint"),
                        sheet=s_path.name,
                        x=float(m_at.group(1)) if m_at else 0.0,
                        y=float(m_at.group(2)) if m_at else 0.0,
                        rot=float(m_at.group(3)) if (m_at and m_at.group(3)) else 0.0,
                    )
                )
        out.sort(key=lambda s: (s.sheet, s.ref))
        return out

    def export_netlist(self) -> str:
        cli = str(find_kicad_cli(required=True))
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "board.net"
            res = subprocess.run(
                [cli, "sch", "export", "netlist", "--output", str(out), str(self.root_sch)],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                raise RuntimeError(f"kicad-cli netlist export failed:\n{res.stderr or res.stdout}")
            return out.read_text(encoding="utf-8", errors="replace")

    def nets(self) -> dict[str, list[tuple[str, str, str]]]:
        import sch_tools

        return sch_tools._parse_netlist_nets(self.export_netlist())

    def check_parity(self, pcb: str | Path | None = None) -> dict[str, Any]:
        import sch_tools

        _, pcb_path = resolve_board_key(pcb) if pcb is not None else resolve_board_key(self.root_sch.with_suffix(".kicad_pcb"))
        sch_nets = self.nets()
        sch_pad_net: dict[tuple[str, str], str] = {}
        for net_name, nodes in sch_nets.items():
            for ref, pin, _ in nodes:
                sch_pad_net[(ref, pin)] = net_name
        pcb_pad_net = sch_tools._parse_pcb_pad_nets(pcb_path)
        mismatches = []
        for key in sorted(set(sch_pad_net) & set(pcb_pad_net)):
            if sch_pad_net[key] != pcb_pad_net[key]:
                mismatches.append({"ref": key[0], "pin": key[1], "sch": sch_pad_net[key], "pcb": pcb_pad_net[key]})
        return {
            "pcb": str(pcb_path),
            "sch_only": sorted(set(sch_pad_net) - set(pcb_pad_net)),
            "pcb_only": sorted(set(pcb_pad_net) - set(sch_pad_net)),
            "mismatches": mismatches,
        }

    def apply_ops(self, sheet_path: Path, ops: list[dict[str, Any]], *, apply: bool = False) -> int:
        """Apply surgical sch_tools operations with paren validation and atomic write."""
        import sch_tools

        target = sheet_path.resolve()
        orig = target.read_text(encoding="utf-8")
        text = orig
        for idx, op in enumerate(ops, start=1):
            text = sch_tools._apply_sch_op(text, op, idx)
        check_parens_balanced(text)
        if apply and text != orig:
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, target)
        return len(ops)


def load_schematic(target: str | Path | None = None) -> SchematicSession:
    _, sch_path = resolve_schematic_target(target)
    return SchematicSession(sch_path)
