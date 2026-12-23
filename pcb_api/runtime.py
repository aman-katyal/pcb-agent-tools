"""Shared KiCad 10 paths, board definitions, and interpreter discovery (pure stdlib)."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TOOLS_DIR.parent
AGENTS_DIR = REPO_ROOT / ".agents"
DOCS_DIR = REPO_ROOT / "docs"
AUDIT_DIR = TOOLS_DIR / "skills" / "auditing-pcb-design" / "scripts"
EDIT_DIR = TOOLS_DIR / "skills" / "editing-kicad-pcb" / "scripts"
BACKUP_DIR = AGENTS_DIR / "state" / "backups"
KRT_DIR = Path.home() / "Documents" / "KiCad" / "10.0" / "3rdparty" / "plugins" / "KiCadRoutingTools"


@dataclass(frozen=True)
class Board:
    key: str
    directory: str
    audit_doc: str
    suffix: str
    peer: str | None

    @property
    def repo(self) -> Path:
        return REPO_ROOT / self.directory

    @property
    def erc_report(self) -> Path:
        return DOCS_DIR / f"erc{self.suffix}-report.json"

    @property
    def drc_report(self) -> Path:
        return DOCS_DIR / f"drc{self.suffix}-report.json"

    @property
    def bom_csv(self) -> Path:
        return DOCS_DIR / f"bom{self.suffix}.csv"


BOARDS: dict[str, Board] = {
    "float": Board(
        key="float",
        directory="X19-Float-Board",
        audit_doc="docs/x19-float-board-audit.md",
        suffix="",
        peer="charger",
    ),
    "charger": Board(
        key="charger",
        directory="X-19-Float-Battery-Charging-Board",
        audit_doc="docs/x19-battery-charging-board-audit.md",
        suffix="-charger",
        peer="float",
    ),
}


def _candidate_bin_dirs() -> list[Path]:
    dirs: list[Path] = []
    if sys.platform == "win32":
        dirs.append(Path(r"C:\Program Files\KiCad\10.0\bin"))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(Path(local) / "Programs" / "KiCad" / "10.0" / "bin")
    elif sys.platform == "darwin":
        dirs.append(Path("/Applications/KiCad/KiCad.app/Contents/MacOS"))
    else:
        dirs.append(Path("/usr/bin"))
    return dirs


def find_kicad_bin_dir(required: bool = True) -> Path | None:
    for d in _candidate_bin_dirs():
        if d.is_dir():
            return d
    exe_name = "kicad-cli.exe" if sys.platform == "win32" else "kicad-cli"
    found = shutil.which(exe_name) or shutil.which("kicad-cli")
    if found:
        return Path(found).resolve().parent
    if required:
        raise FileNotFoundError("KiCad 10 bin directory not found in standard install paths or PATH.")
    return None


def find_kicad_cli(required: bool = True) -> Path | None:
    exe_name = "kicad-cli.exe" if sys.platform == "win32" else "kicad-cli"
    for d in _candidate_bin_dirs():
        cand = d / exe_name
        if cand.is_file():
            return cand
    found = shutil.which(exe_name) or shutil.which("kicad-cli")
    if found:
        return Path(found)
    if required:
        raise FileNotFoundError(f"{exe_name} not found in KiCad 10 install dirs or PATH.")
    return None


def find_kicad_python(required: bool = True) -> Path | None:
    exe_name = "python.exe" if sys.platform == "win32" else "python3"
    for d in _candidate_bin_dirs():
        cand = d / exe_name
        if cand.is_file():
            return cand
    cli = find_kicad_cli(required=False)
    if cli is not None:
        cand = cli.resolve().parent / exe_name
        if cand.is_file():
            return cand
    if required:
        raise FileNotFoundError("KiCad bundled Python interpreter not found.")
    return None


def has_pcbnew() -> bool:
    try:
        import pcbnew  # noqa: F401

        return True
    except ImportError:
        return False


def has_kicad_tools() -> bool:
    try:
        import kicad_tools  # noqa: F401

        return True
    except ImportError:
        return False


def has_kipy() -> bool:
    try:
        import kipy  # noqa: F401

        return True
    except ImportError:
        return False


def board_pcb(board: Board) -> Path:
    candidates = [p for p in sorted(board.repo.glob("*.kicad_pcb")) if " (1)." not in p.name]
    if not candidates:
        raise FileNotFoundError(f"No *.kicad_pcb found in {board.directory}")
    return candidates[0]


def board_sch(board: Board) -> Path:
    pcb = board_pcb(board)
    cand = pcb.with_suffix(".kicad_sch")
    if cand.is_file():
        return cand
    candidates = [p for p in sorted(board.repo.glob("*.kicad_sch")) if " (1)." not in p.name]
    if not candidates:
        raise FileNotFoundError(f"No *.kicad_sch found in {board.directory}")
    return candidates[0]


def detect_live_gui_pcb(timeout_ms: int = 400) -> Path | None:
    """Return the configured board PCB matching the open KiCad GUI window, or None."""
    try:
        from kipy import KiCad

        name = KiCad(timeout_ms=timeout_ms).get_board().name
    except Exception:
        return None
    if not name:
        return None
    base = Path(name).name
    for board in BOARDS.values():
        try:
            cand = board_pcb(board)
        except FileNotFoundError:
            continue
        if cand.name == base:
            return cand
    return None


def resolve_board_key(target: str | Path | None = None) -> tuple[str | None, Path]:
    """Resolve 'float', 'charger', a file path, or None (live GUI -> float) to (key, pcb_path)."""
    if target is None:
        live = detect_live_gui_pcb()
        if live is not None:
            for key, board in BOARDS.items():
                try:
                    if board_pcb(board).resolve() == live.resolve():
                        return key, live
                except FileNotFoundError:
                    continue
            return None, live
        return "float", board_pcb(BOARDS["float"])

    text = str(target)
    if text in BOARDS:
        return text, board_pcb(BOARDS[text])

    p = Path(target)
    if not p.is_absolute():
        p = REPO_ROOT / p
    resolved = p.resolve()
    for key, board in BOARDS.items():
        try:
            if board_pcb(board).resolve() == resolved:
                return key, resolved
        except FileNotFoundError:
            continue
    return None, resolved


def resolve_schematic_target(target: str | Path | None = None) -> tuple[str | None, Path]:
    if target is None:
        return "float", board_sch(BOARDS["float"])
    text = str(target)
    if text in BOARDS:
        return text, board_sch(BOARDS[text])
    p = Path(target)
    if not p.is_absolute():
        p = REPO_ROOT / p
    resolved = p.resolve()
    for key, board in BOARDS.items():
        try:
            if board_sch(board).resolve() == resolved:
                return key, resolved
        except FileNotFoundError:
            continue
    return None, resolved
