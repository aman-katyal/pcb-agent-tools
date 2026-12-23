"""Public surface for X19 Float KiCad 10 tooling.

Pure-Python modules (`runtime`, `geometry`, `reports`, `schematic`) import cleanly
in both system Python 3.14 and KiCad 10's bundled Python 3.11. `board` exposes
backend-neutral dataclasses and `BoardSession`, importing `pcbnew` or `kipy` lazily.
"""

from __future__ import annotations

from . import geometry, reports, runtime, schematic
from .board import (
    BoardBackend,
    BoardSession,
    FootprintInfo,
    KipyBackend,
    PadInfo,
    PcbnewBackend,
    ReadOnlyError,
    ReadOnlyKToolsBackend,
    TrackInfo,
    ViaInfo,
    ZoneInfo,
    load_board,
)
from .reports import DrcReport, ErcReport, SemanticDiff, load_bom, load_drc, load_erc, run_drc, semantic_diff
from .schematic import SchematicSession, load_schematic

__version__ = "0.1.0"

__all__ = [
    "BoardBackend",
    "BoardSession",
    "DrcReport",
    "ErcReport",
    "FootprintInfo",
    "KipyBackend",
    "PadInfo",
    "PcbnewBackend",
    "ReadOnlyError",
    "ReadOnlyKToolsBackend",
    "SchematicSession",
    "SemanticDiff",
    "TrackInfo",
    "ViaInfo",
    "ZoneInfo",
    "__version__",
    "geometry",
    "load_board",
    "load_bom",
    "load_drc",
    "load_erc",
    "load_schematic",
    "reports",
    "run_drc",
    "runtime",
    "schematic",
    "semantic_diff",
]
