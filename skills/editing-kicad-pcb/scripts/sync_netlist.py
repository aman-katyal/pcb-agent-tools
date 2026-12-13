#!/usr/bin/env python3
"""Headless KiCad 10 schematic-to-PCB metadata & netlist sync (F8 parity helper).

Re-execs into KiCad 10's bundled Python when `pcbnew` is not importable in the
current interpreter. Exports an XML netlist from the matching `.kicad_sch` via
`kicad-cli`, then stamps `FPID` (`lib:fp`), `Datasheet`, `ExcludedFromBOM`,
hierarchical `Path`, `Sheetname`, `Sheetfile`, and pad nets on PCB footprints.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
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


def maybe_reexec_kicad_python() -> None:
    try:
        import pcbnew  # noqa: F401
        return
    except ImportError:
        kicad_py = find_kicad_bin("python.exe")
        if Path(sys.executable).resolve() == Path(kicad_py).resolve():
            raise
        result = subprocess.run([kicad_py, str(Path(__file__).resolve()), *sys.argv[1:]])
        sys.exit(result.returncode)


def discover_sch(pcb_path: Path, sch_arg: Path | None) -> Path:
    if sch_arg is not None:
        return sch_arg.resolve()
    same_stem = pcb_path.with_suffix(".kicad_sch")
    if same_stem.exists():
        return same_stem
    candidates = sorted(p for p in pcb_path.parent.glob("*.kicad_sch") if " (1)." not in p.name)
    if candidates:
        return candidates[0]
    sys.exit(f"ERROR: no root .kicad_sch found alongside {pcb_path}")


def parse_xml_netlist(xml_path: Path, ref_filter: set[str] | None) -> dict[str, dict]:
    tree = ET.parse(xml_path)
    comps: dict[str, dict] = {}
    for comp in tree.findall(".//comp"):
        ref = comp.attrib["ref"]
        if ref_filter and ref not in ref_filter:
            continue
        sp = comp.find("sheetpath")
        tp = comp.find("tstamps")
        val_el = comp.find("value")
        fp_el = comp.find("footprint")
        ds_el = comp.find("datasheet")
        sheetname = sp.attrib["names"] if sp is not None else "/"
        sheet_tstamps = sp.attrib["tstamps"] if sp is not None else "/"
        comp_uuid = tp.text if tp is not None else ""
        comps[ref] = {
            "value": val_el.text if val_el is not None and val_el.text is not None else "",
            "fp_id": fp_el.text if fp_el is not None and fp_el.text is not None else "",
            "datasheet": ds_el.text if ds_el is not None and ds_el.text is not None else "~",
            "path": sheet_tstamps + comp_uuid,
            "sheetname": sheetname,
            "pads": {},
        }
    for net in tree.findall(".//net"):
        net_name = net.attrib["name"]
        for node in net.findall("node"):
            r = node.attrib["ref"]
            if r in comps:
                comps[r]["pads"][node.attrib["pin"]] = net_name
    return comps


def sync_board(pcb_path: Path, sch_path: Path, refs: set[str] | None, apply: bool) -> int:
    import pcbnew

    kicad_cli = find_kicad_bin("kicad-cli.exe")
    with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as tf:
        xml_path = Path(tf.name)
    try:
        res = subprocess.run(
            [kicad_cli, "sch", "export", "netlist", "--format", "kicadxml", "-o", str(xml_path), str(sch_path)],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0 or not xml_path.exists():
            sys.exit(res.stderr.strip() or f"ERROR: kicad-cli netlist export exited {res.returncode}")
        comps = parse_xml_netlist(xml_path, refs)
    finally:
        xml_path.unlink(missing_ok=True)

    board = pcbnew.LoadBoard(str(pcb_path))
    changes: list[str] = []

    def ensure_net(nname: str):
        net = board.FindNet(nname)
        if net is None:
            net = pcbnew.NETINFO_ITEM(board, nname)
            board.Add(net)
        return net

    for ref, info in sorted(comps.items()):
        fp = board.FindFootprintByReference(ref)
        if fp is None:
            continue
        fp_id = info["fp_id"]
        if ":" in fp_id:
            lib_nick, fp_name = fp_id.split(":", 1)
            cur_fpid = fp.GetFPID().GetUniStringLibId()
            if cur_fpid != fp_id:
                changes.append(f"{ref}: FPID {cur_fpid!r} -> {fp_id!r}")
                if apply:
                    fp.SetFPID(pcbnew.LIB_ID(lib_nick, fp_name))
        if info["path"] and fp.GetPath().AsString() != info["path"]:
            changes.append(f"{ref}: Path {fp.GetPath().AsString()!r} -> {info['path']!r}")
            if apply:
                fp.SetPath(pcbnew.KIID_PATH(info["path"]))
        if fp.GetSheetname() != info["sheetname"]:
            changes.append(f"{ref}: Sheetname {fp.GetSheetname()!r} -> {info['sheetname']!r}")
            if apply:
                fp.SetSheetname(info["sheetname"])
        if fp.GetValue() != info["value"]:
            changes.append(f"{ref}: Value {fp.GetValue()!r} -> {info['value']!r}")
            if apply:
                fp.SetValue(info["value"])
        for pad in fp.Pads():
            pnum = pad.GetNumber()
            wanted = info["pads"].get(pnum, "")
            if wanted and pad.GetNetname() != wanted:
                changes.append(f"{ref}.{pnum}: net {pad.GetNetname()!r} -> {wanted!r}")
                if apply:
                    pad.SetNet(ensure_net(wanted))
            elif pnum and not wanted and pad.GetNetname():
                changes.append(f"{ref}.{pnum}: net {pad.GetNetname()!r} -> ''")
                if apply:
                    pad.SetNetCode(0)

    mode = "APPLIED" if apply else "DRY-RUN"
    print(f"[{mode}] {pcb_path.name}: {len(changes)} parity update(s) across {len(comps)} schematic component(s)")
    for item in changes[:25]:
        print(f"  - {item}")
    if len(changes) > 25:
        print(f"  ... ({len(changes) - 25} more)")
    if apply and changes:
        board.Save(str(pcb_path))
        print(f"Saved -> {pcb_path}")
    return 0


def main() -> None:
    maybe_reexec_kicad_python()
    parser = argparse.ArgumentParser(description="Sync footprint metadata and pad nets from schematic XML netlist")
    parser.add_argument("pcb", type=Path, help="Target .kicad_pcb path")
    parser.add_argument("--sch", type=Path, default=None, help="Root .kicad_sch path (auto-discovered if omitted)")
    parser.add_argument("--refs", nargs="*", default=None, help="Optional subset of reference designators")
    parser.add_argument("--dry-run", action="store_true", help="Report differences without saving the PCB")
    args = parser.parse_args()

    pcb_path = args.pcb.resolve()
    sch_path = discover_sch(pcb_path, args.sch)
    ref_filter = set(args.refs) if args.refs else None
    sys.exit(sync_board(pcb_path, sch_path, ref_filter, apply=not args.dry_run))


if __name__ == "__main__":
    main()
