#!/usr/bin/env python3
"""Deterministic schematic, electrical, and cross-board PCB checks."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from kicad_parse import analyze_pcb, parse_pcb_footprints


def audit_schematics_and_bom(board_dir: Path, bom_parts: dict[str, tuple[str, str]]) -> dict:
    """Enumerate all schematic sheets and flag placeholder/generic BOM values or missing footprints."""
    sheets = sorted(p.name for p in board_dir.glob("*.kicad_sch"))
    placeholder_vals: list[tuple[str, str, str]] = []
    missing_footprints: list[tuple[str, str]] = []

    generic_re = re.compile(
        r"^(?:~|\?|tbd|todo|placeholder|generic\b.*|photoresistor|r|c|l|d|u|q|j|sw)$",
        re.I,
    )
    for ref, (val, fp) in sorted(bom_parts.items()):
        if ref.startswith(("TP", "H", "FID", "LOGO", "G***")):
            continue
        if not val or generic_re.match(val):
            placeholder_vals.append((ref, val, fp))
        if not fp:
            missing_footprints.append((ref, val))

    return {
        "sheets": sheets,
        "bom_count": len(bom_parts),
        "placeholder_values": placeholder_vals,
        "missing_footprints": missing_footprints,
    }


def _parse_cap_uf(val: str) -> float | None:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(u|µ|n|p)?f?", val.strip(), re.I)
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "u").lower()
    if unit == "n":
        return num / 1000.0
    if unit == "p":
        return num / 1_000_000.0
    return num


def audit_electrical_design(pcb_path: Path, bom_parts: dict[str, tuple[str, str]]) -> dict:
    """Deterministic checks: STM32 LQFP-48 SWD/BOOT0/VCAP pins, 0603 HV MLCC derating, and connectors."""
    findings: list[str] = []
    connectors: dict[str, dict[str, str]] = {}
    all_fps = parse_pcb_footprints(pcb_path)
    resistor_nets: set[str] = {
        n
        for fp in all_fps
        if fp["ref"].startswith("R")
        for n in fp["pad_nets"].values()
        if n and n != "UNCONNECTED"
    }

    for fp in all_fps:
        ref = fp["ref"]
        if not ref:
            continue
        fp_name = fp["footprint"]
        pad_nets = fp["pad_nets"]

        # 1. STM32 LQFP-48 pin-function checks (guarded strictly by LQFP-48 footprint)
        fp_low = fp_name.lower()
        if "lqfp48" in fp_low or "lqfp-48" in fp_low:
            p34, p37, p38, p22 = pad_nets.get("34", ""), pad_nets.get("37", ""), pad_nets.get("38", ""), pad_nets.get("22", "")
            if "swdio" not in p34.lower():
                findings.append(f"CRITICAL: {ref} pin 34 (PA13/SWDIO) is {p34!r} instead of SWDIO")
            if "swclk" not in p37.lower():
                findings.append(f"CRITICAL: {ref} pin 37 (PA14/SWCLK) is {p37!r} instead of SWCLK")
            if "swclk" in p38.lower():
                findings.append(f"FATAL: {ref} SWCLK is wired to pin 38 (PA15) instead of pin 37 (PA14) — MCU unprogrammable!")
            if not p22 or p22.startswith("unconnected"):
                findings.append(f"CRITICAL: {ref} pin 22 (VCAP) is unconnected")
            p30 = pad_nets.get("30", "")
            if "sda" in p30.lower():
                findings.append(
                    f"CRITICAL: {ref} pin 30 (PA9) is wired to {p30!r}, but PA9 has NO hardware I2C1_SDA (AF9 is I2C1_SMBA) — move to PB6/PB7 (AF4), PB8/PB9 (AF4), or PA11/PA12 (AF8)"
                )

        # 1b. BQ25798 CE (pin 13) must not float (datasheet p. 5)
        if "bq25798" in fp["value"].lower() or "rqm0029a" in fp_low:
            ce_net = pad_nets.get("13", "")
            if ce_net and ce_net != "UNCONNECTED" and ce_net not in resistor_nets:
                findings.append(
                    f"WARNING: {ref} pin 13 (CE) net {ce_net!r} has no pull-up/pull-down resistor (BQ25798 datasheet forbids floating CE)"
                )

        # 2. BOOT0 cap tied to 3.3V check & 0603 HV MLCC derating check
        if ref.startswith("C"):
            nets_set = set(pad_nets.values())
            has_boot0 = any("boot0" in n.lower() for n in nets_set)
            has_3v3 = any(n in ("3.3 V", "+3.3V", "3V3") for n in nets_set)
            if has_boot0 and has_3v3:
                findings.append(f"CRITICAL: {ref} ties BOOT0 directly to 3.3V (can latch STM32 into System Bootloader on power-up!)")

            val = bom_parts.get(ref, ("", ""))[0]
            uf = _parse_cap_uf(val)
            hv_nets = [n for n in nets_set if any(k in n.upper() for k in ("12 V", "+12V", "12V", "BAT", "SYS_LOAD", "PMID"))]
            if uf is not None and uf >= 4.7 and "0603" in fp_name and hv_nets:
                findings.append(f"DC-BIAS/VOLTAGE: {ref} ({val}) is 0603 on {hv_nets} — upgrade to 0805/1206 (>=25V X7R)")

        # 3. Record key connectors & check Molex 0436500200 power header polarity (Pin 1=+V, Pin 2=GND)
        if ref in ("J2", "J4", "J5", "J6", "J11"):
            connectors[ref] = pad_nets
            if ("0436500200" in fp_low or "43650-0200" in fp_low) and pad_nets.get("1", "").upper() == "GND":
                findings.append(
                    f"CRITICAL: {ref} ({fp_name}) has Pin 1=GND, Pin 2={pad_nets.get('2')} — team standard is Pin 1=+V, Pin 2=GND"
                )

    return {"findings": findings, "connectors": connectors}


def audit_cross_board(
    board_name: str,
    pcb: dict,
    elec: dict,
    peer_dir: Path,
    discover_project_fn: Callable[[Path], tuple[Path, Path, Path]],
) -> list[str]:
    """Compare mounting holes, SYS_LOAD polarity, and ST-Link SWD pin order against peer board."""
    issues: list[str] = []
    peer_dir = peer_dir.resolve()
    _, _, peer_pcb_path = discover_project_fn(peer_dir)
    peer_elec = audit_electrical_design(peer_pcb_path, {})
    peer_pcb = analyze_pcb(peer_pcb_path, {}, 0.5)

    # 1. Mounting hole pitch check
    def _hole_pitch(holes: list[str]) -> tuple[float, float] | None:
        pts = []
        for h in holes:
            hm = re.search(r"@\(([-\d.]+),([-\d.]+)", h)
            if hm:
                pts.append((float(hm.group(1)), float(hm.group(2))))
        if len(pts) < 4:
            return None
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return (round(max(xs) - min(xs), 2), round(max(ys) - min(ys), 2))

    p1 = _hole_pitch(pcb["mounting_holes"])
    p2 = _hole_pitch(peer_pcb["mounting_holes"])
    if p1 and p2 and (abs(p1[0] - p2[0]) > 0.1 or abs(p1[1] - p2[1]) > 0.1):
        issues.append(f"MOUNTING PITCH MISMATCH: {board_name} {p1} mm vs {peer_dir.name} {p2} mm")

    # 2. SYS_LOAD J4 vs J5 polarity check (explicitly attribute which board has Pin 1 == GND)
    c_self, c_peer = elec["connectors"], peer_elec["connectors"]
    j5_on_self = "J5" in c_self
    j5 = c_self.get("J5") or c_peer.get("J5")
    j4_sys = None
    j4_on_self = False
    for is_self, cmap in ((True, c_self), (False, c_peer)):
        if "J4" in cmap and any("sys" in v.lower() for v in cmap["J4"].values()):
            j4_sys = cmap["J4"]
            j4_on_self = is_self
    if j5 and j4_sys:
        j5_p1_gnd = j5.get("1", "").upper() == "GND"
        j4_p1_gnd = j4_sys.get("1", "").upper() == "GND"
        if j5_p1_gnd != j4_p1_gnd:
            j4_owner = board_name if j4_on_self else peer_dir.name
            j5_owner = board_name if j5_on_self else peer_dir.name
            bad_side = f"{j5_owner} J5" if j5_p1_gnd else f"{j4_owner} J4"
            issues.append(
                f"REVERSE POLARITY RISK ({bad_side} has Pin 1=GND): {j4_owner} J4 (pin1={j4_sys.get('1')}, pin2={j4_sys.get('2')}) "
                f"vs {j5_owner} J5 (pin1={j5.get('1')}, pin2={j5.get('2')})"
            )

    # 3. ST-Link 5-pin SWD order check (J2 vs J6)
    swd_self = next((c_self[k] for k in ("J2", "J6") if k in c_self and any("swdio" in v.lower() for v in c_self[k].values())), None)
    swd_peer = next((c_peer[k] for k in ("J2", "J6") if k in c_peer and any("swdio" in v.lower() for v in c_peer[k].values())), None)
    if swd_self and swd_peer:
        if ("swdio" in swd_self.get("2", "").lower()) != ("swdio" in swd_peer.get("2", "").lower()):
            issues.append(
                f"SWD HEADER PIN SWAP: {board_name} (pin2={swd_self.get('2')}, pin4={swd_self.get('4')}) "
                f"vs {peer_dir.name} (pin2={swd_peer.get('2')}, pin4={swd_peer.get('4')})"
            )

    return issues
