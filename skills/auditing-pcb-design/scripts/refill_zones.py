"""Headless KiCad 10 copper zone refiller using KiCad's bundled pcbnew Python."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

_LOCAL_APPDATA = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else None

_KICAD_BIN_DIRS = [
    Path(r"C:\Program Files\KiCad\10.0\bin"),
    *([_LOCAL_APPDATA / "Programs" / "KiCad" / "10.0" / "bin"] if _LOCAL_APPDATA else []),
]


def find_kicad_bin(exe_name: str) -> str:
    for d in _KICAD_BIN_DIRS:
        candidate = d / exe_name
        if candidate.exists():
            return str(candidate)
    found = shutil.which(exe_name)
    if found:
        return found
    sys.exit(f"ERROR: {exe_name} not found in KiCad 10 install dirs or PATH.")


def run_drc_summary(kicad_cli: str, pcb_path: Path) -> tuple[int, int, int, dict[str, int]]:
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        out_json = Path(tf.name)
    try:
        subprocess.run(
            [kicad_cli, "pcb", "drc", "--format", "json", "--output", str(out_json), str(pcb_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        data = json.loads(out_json.read_text(encoding="utf-8"))
        violations = data.get("violations", [])
        unconnected = data.get("unconnected_items", [])
        errors = Counter(v["type"] for v in violations if v.get("severity") == "error")
        warnings = sum(1 for v in violations if v.get("severity") == "warning")
        return sum(errors.values()), warnings, len(unconnected), dict(errors)
    finally:
        out_json.unlink(missing_ok=True)


ISLAND_MODES = {
    "always": 0,   # pcbnew.ISLAND_REMOVAL_MODE_ALWAYS - drop copper islands
    "never": 1,    # pcbnew.ISLAND_REMOVAL_MODE_NEVER  - keep every island
    "area": 2,     # pcbnew.ISLAND_REMOVAL_MODE_AREA   - drop islands below the area threshold
    "unchanged": -1,
}


def parse_island_mode(value: str) -> int:
    """Accept a pcbnew enum name, a legacy 0/1/2 integer, or -1/unchanged."""
    text = value.strip().lower()
    if text in ISLAND_MODES:
        return ISLAND_MODES[text]
    if text in {"-1", "0", "1", "2"}:
        return int(text)
    raise argparse.ArgumentTypeError(
        f"invalid island mode {value!r}; use always|never|area|unchanged (or 0|1|2|-1)"
    )


_PCBNEW_RUNNER = """
import sys
import pcbnew

in_pcb, out_pcb, island_mode = sys.argv[1], sys.argv[2], int(sys.argv[3])
board = pcbnew.LoadBoard(in_pcb)
zones = board.Zones()
if island_mode >= 0:
    mode_map = {
        0: pcbnew.ISLAND_REMOVAL_MODE_ALWAYS,
        1: pcbnew.ISLAND_REMOVAL_MODE_NEVER,
        2: pcbnew.ISLAND_REMOVAL_MODE_AREA,
    }
    if island_mode not in mode_map:
        sys.exit(f"ERROR: invalid island_mode {island_mode}")
    for z in zones:
        z.SetIslandRemovalMode(mode_map[island_mode])
filler = pcbnew.ZONE_FILLER(board)
ok = filler.Fill(zones)
if not ok:
    sys.exit("ERROR: ZONE_FILLER.Fill() returned False")
board.Save(out_pcb)
print(f"Refilled {len(zones)} zone(s) -> {out_pcb}")
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Refill KiCad 10 PCB copper zones headlessly via pcbnew.")
    parser.add_argument("pcb", type=Path, help="Path to .kicad_pcb file")
    parser.add_argument("--out", type=Path, default=None, help="Output .kicad_pcb path (default: overwrite input)")
    parser.add_argument(
        "--island-mode",
        type=parse_island_mode,
        default=0,
        help=(
            "Island removal override for this fill: always (0, drop copper islands; default), "
            "never (1, keep islands), area (2, drop islands below the area threshold), "
            "or unchanged (-1, respect each zone's saved setting)."
        ),
    )
    parser.add_argument("--check-drc", action="store_true", help="Run kicad-cli DRC before and after refill")
    args = parser.parse_args()

    in_pcb = args.pcb.resolve()
    if not in_pcb.exists():
        sys.exit(f"ERROR: PCB file not found: {in_pcb}")
    out_pcb = args.out.resolve() if args.out else in_pcb

    kicad_py = find_kicad_bin("python.exe")
    kicad_cli = find_kicad_bin("kicad-cli.exe") if args.check_drc else None

    mode_label = {0: "always (drop islands)", 1: "never (keep islands)", 2: "area threshold", -1: "unchanged (board settings)"}
    print(f"Island mode: {mode_label[args.island_mode]}")

    if kicad_cli:
        e0, w0, u0, _ = run_drc_summary(kicad_cli, in_pcb)
        print(f"DRC before: {e0} errors, {w0} warnings, {u0} unconnected")

    res = subprocess.run(
        [kicad_py, "-c", _PCBNEW_RUNNER, str(in_pcb), str(out_pcb), str(args.island_mode)],
        capture_output=True,
        text=True,
    )
    if res.stdout:
        print(res.stdout.strip())
    if res.returncode != 0:
        sys.exit(res.stderr.strip() or f"ERROR: pcbnew exited with {res.returncode}")

    if kicad_cli:
        e1, w1, u1, err_types = run_drc_summary(kicad_cli, out_pcb)
        print(f"DRC after:  {e1} errors, {w1} warnings, {u1} unconnected | errors={err_types}")
        if e1 > e0 or u1 > u0:
            print(f"REGRESSION: refill added {e1 - e0} error(s) and {u1 - u0} unconnected item(s)")


if __name__ == "__main__":
    main()
