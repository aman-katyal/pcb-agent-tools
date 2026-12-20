#!/usr/bin/env python3
"""Deterministic schematic, electrical, and cross-board PCB checks."""

from __future__ import annotations

import fnmatch
import json
import math
import re
from pathlib import Path
from typing import Callable

from kicad_parse import analyze_pcb, parse_pcb_footprints

DATASHEET_SPECS_PATH = Path(__file__).resolve().parent.parent / "references" / "datasheet_specs.json"


def load_datasheet_specs(path: Path | None = None) -> dict:
    """Load source-cited datasheet specifications JSON."""
    target = path or DATASHEET_SPECS_PATH
    if not target.is_file():
        return {"parts": {}}
    return json.loads(target.read_text(encoding="utf-8"))


def _matches_part_spec(fp: dict, spec: dict) -> bool:
    val_up = (fp.get("value") or "").upper()
    fp_up = (fp.get("footprint") or "").upper()
    return any(tok.upper() in val_up for tok in spec.get("match_value_tokens", [])) or any(
        tok.upper() in fp_up for tok in spec.get("match_fp_tokens", [])
    )


def _is_gnd_net(net: str) -> bool:
    return net.upper() in ("GND", "AGND", "DGND", "GNDA")


def _is_vdd_net(net: str) -> bool:
    up = net.upper()
    return up in ("3.3 V", "+3.3V", "3V3", "VDD", "VCC")


def check_custom_dru_and_netclasses(pcb_path: Path, all_fps: list[dict] | None = None) -> list[str]:
    """Flag dead custom_rules.kicad_dru netclass references and key power/SW/USB nets left in Default."""
    findings: list[str] = []
    pro_path = pcb_path.with_suffix(".kicad_pro")
    pro: dict = {}
    if pro_path.is_file():
        pro = json.loads(pro_path.read_text(encoding="utf-8", errors="ignore"))
    ns = pro.get("net_settings", {})
    classes = {c.get("name") for c in ns.get("classes", []) if c.get("name")}
    patterns = [
        (p.get("pattern", ""), p.get("netclass", ""))
        for p in ns.get("netclass_patterns", [])
        if p.get("pattern") and p.get("netclass")
    ]
    assignments = ns.get("netclass_assignments") or {}

    dru_path = pcb_path.parent / "custom_rules.kicad_dru"
    if dru_path.is_file():
        dru_text = dru_path.read_text(encoding="utf-8", errors="ignore")
        referenced = sorted(set(re.findall(r"""NetClass\s*==\s*['"]([^'"]+)['"]""", dru_text)))
        dead = [nc for nc in referenced if nc not in classes]
        if dead:
            findings.append(
                f"WARNING: custom_rules.kicad_dru references nonexistent netclass(es) {dead} (dead DRC rule)"
            )

    if classes and all_fps is not None:
        all_nets = sorted(
            {
                n
                for fp in all_fps
                for n in fp["pad_nets"].values()
                if n and n != "UNCONNECTED" and not n.lower().startswith("unconnected-")
            }
        )
        key_re = re.compile(
            r"(?:^|[^A-Za-z0-9])(?:SYS_LOAD|PMID|VBAT|VBUS|GND|SW\d+|D[+-]|D_IN[+-]|USB_D[PN]|DP|DN)(?:$|[^A-Za-z0-9])",
            re.I,
        )
        # Note: trailing +/- can be a boundary itself so match explicitly too
        usb_diff_re = re.compile(r"(?:^|/|[-_])(?:D_IN|USB_)?D[+-]$", re.I)

        def _assigned_class(net: str) -> str:
            if net in assignments and assignments[net] in classes:
                return assignments[net]
            for pat, nc in patterns:
                if fnmatch.fnmatchcase(net, pat) and nc in classes:
                    return nc
            return "Default"

        unclassed = [
            n
            for n in all_nets
            if (key_re.search(n) or usb_diff_re.search(n))
            and "SENSE" not in n.upper()
            and _assigned_class(n) == "Default"
        ]
        if unclassed:
            findings.append(
                f"WARNING: Key power/switching/USB nets fall back to 'Default' netclass ({len(unclassed)}): {unclassed[:12]}"
            )
    return findings


def check_pro_design_rules(pcb_path: Path) -> list[str]:
    """Flag permissive .kicad_pro DRC rule floors and BOM exclusion settings."""
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if not pro_path.is_file():
        return []
    pro = json.loads(pro_path.read_text(encoding="utf-8", errors="ignore"))
    findings: list[str] = []
    rules = pro.get("board", {}).get("design_settings", {}).get("rules", {})
    mhc = rules.get("min_hole_clearance")
    if mhc is not None and float(mhc) < 0.25 - 1e-6:
        findings.append(
            f"WARNING: {pro_path.name} min_hole_clearance={mhc}mm (<0.25mm recommended floor)"
        )
    maw = rules.get("min_via_annular_width")
    if maw is not None and float(maw) < 0.15 - 1e-6:
        findings.append(
            f"WARNING: {pro_path.name} min_via_annular_width={maw}mm (<0.15mm JLCPCB 4L safe floor)"
        )
    bom_s = pro.get("schematic", {}).get("bom_settings", {})
    if bom_s.get("exclude_dnp") is False:
        findings.append(
            f"WARNING: {pro_path.name} schematic.bom_settings.exclude_dnp is false (DNP parts may enter BOM)"
        )
    if bom_s.get("include_excluded_from_bom") is True:
        findings.append(
            f"WARNING: {pro_path.name} schematic.bom_settings.include_excluded_from_bom is true"
        )
    return findings


def check_unreferenced_headers(all_fps: list[dict]) -> list[str]:
    """Flag J* digital bus headers (>=2 pins) that carry bus signals with no GND reference pin."""
    bus_re = re.compile(r"(?:^|[^A-Za-z0-9])(SDA\d*|SCL\d*|MOSI|MISO|SCK|NSS|TXD?|RXD?|CAN[HL]?)(?:$|[^A-Za-z0-9])", re.I)
    findings: list[str] = []
    for fp in all_fps:
        ref = fp.get("ref", "")
        if not ref.startswith("J"):
            continue
        nets = [n for n in fp["pad_nets"].values() if n and n != "UNCONNECTED" and not n.lower().startswith("unconnected-")]
        if len(nets) < 2:
            continue
        bus_nets = sorted({n for n in nets if bus_re.search(n)})
        if bus_nets and not any(_is_gnd_net(n) for n in nets):
            findings.append(
                f"WARNING: {ref} ({fp.get('value', '')}) carries bus nets {bus_nets} with no GND return pin"
            )
    return findings


def check_nrst_pullup(all_fps: list[dict]) -> list[str]:
    """Flag STM32/LQFP-48 MCUs whose NRST net lacks a pull-up resistor to a VDD/3.3V rail."""
    res_pairs: list[tuple[str, set[str]]] = []
    for fp in all_fps:
        if fp.get("ref", "").startswith("R"):
            rnets = {n for n in fp["pad_nets"].values() if n and n != "UNCONNECTED"}
            res_pairs.append((fp["ref"], rnets))

    findings: list[str] = []
    for fp in all_fps:
        ref = fp.get("ref", "")
        fp_low = fp.get("footprint", "").lower()
        val_low = fp.get("value", "").lower()
        if not ("lqfp48" in fp_low or "lqfp-48" in fp_low or "stm32" in val_low):
            continue
        nrst_net = ""
        for pnum, pnet in fp["pad_nets"].items():
            pfunc = fp.get("pad_funcs", {}).get(pnum, "").upper()
            if pnet and pnet != "UNCONNECTED" and ("NRST" in pfunc or "NRST" in pnet.upper()):
                nrst_net = pnet
                break
        if not nrst_net:
            continue
        has_pullup = any(nrst_net in rnets and any(_is_vdd_net(n) for n in rnets) for _r, rnets in res_pairs)
        if not has_pullup:
            findings.append(
                f"WARNING: {ref} NRST net {nrst_net!r} has no external pull-up resistor to VDD/3.3V"
            )
    return findings


def _parse_res_value_ohm(val: str) -> float | None:
    s = val.strip().replace("\u2126", "").replace("\u03c9", "").replace("\u03a9", "")
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([kKmMrR])?(?:ohm)?$", s)
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if unit == "k":
        return num * 1e3
    if unit == "m":
        return num * 1e6
    return num


def check_bq25798_configuration(all_fps: list[dict], specs: dict | None = None) -> list[str]:
    """Deterministic BQ25798 config checks: PROG resistor, ILIM_HIZ tied to REGN, TS divider vs VT1-VT3, and POR watchdog."""
    spec = ((specs or {}).get("parts") or {}).get("BQ25798") or {}
    if not spec:
        return []
    prog_pin = str(spec.get("prog_pin", "20"))
    ts_pin = str(spec.get("ts_pin", "16"))
    ilim_pin = str(spec.get("ilim_hiz_pin", "17"))
    prog_table = {float(k): v for k, v in (spec.get("prog_table_ohm") or {}).items()}
    ts_thr = spec.get("ts_thresholds_pct") or {}
    por = spec.get("por_defaults") or {}

    resistors = [fp for fp in all_fps if fp.get("ref", "").startswith("R")]
    findings: list[str] = []

    for fp in all_fps:
        if not _matches_part_spec(fp, spec):
            continue
        ref = fp["ref"]
        pns = fp["pad_nets"]

        # 1. PROG resistor (pin 20)
        prog_net = pns.get(prog_pin, "")
        if prog_net and prog_net != "UNCONNECTED":
            prog_rs = [r for r in resistors if prog_net in r["pad_nets"].values()]
            if not prog_rs:
                findings.append(f"WARNING: {ref} PROG (pin {prog_pin}) net {prog_net!r} has no programming resistor ({spec.get('prog_source', '')})")
            else:
                for r in prog_rs:
                    ohm = _parse_res_value_ohm(r.get("value", ""))
                    if ohm is None:
                        continue
                    matched = next((label for k, label in prog_table.items() if abs(ohm - k) / k <= 0.03), None)
                    if matched:
                        findings.append(f"NOTE: {ref} PROG ({r['ref']}={r['value']}) sets {matched} ({spec.get('prog_source', '')})")
                    else:
                        findings.append(f"WARNING: {ref} PROG ({r['ref']}={r['value']}) does not match verified table entries {sorted(prog_table)} ({spec.get('prog_source', '')})")

        # 2. ILIM_HIZ (pin 17) tied directly to REGN
        ilim_net = pns.get(ilim_pin, "")
        if ilim_net and "REGN" in ilim_net.upper():
            findings.append(
                f"WARNING: {ref} ILIM_HIZ (pin {ilim_pin}) is tied directly to {ilim_net!r} (no hardware input current limit clamp; bq25798.pdf p. 5)"
            )

        # 3. TS resistor divider (pin 16) vs VT1_RISE/VT2_RISE/VT3_RISE (Semitec 103AT-2 B=3435K)
        ts_net = pns.get(ts_pin, "")
        if ts_net and ts_net != "UNCONNECTED" and ts_thr:
            r_top = r_bot = None
            for r in resistors:
                rnets = set(r["pad_nets"].values())
                if ts_net not in rnets:
                    continue
                other = next((n for n in rnets if n != ts_net), "")
                ohm = _parse_res_value_ohm(r.get("value", ""))
                if ohm is None:
                    continue
                if "REGN" in other.upper():
                    r_top = (r["ref"], ohm)
                elif _is_gnd_net(other):
                    r_bot = (r["ref"], ohm)
            if r_top and r_bot:
                def _ntc_ohm(temp_c: float) -> float:
                    return 10000.0 * math.exp(3435.0 * (1.0 / (temp_c + 273.15) - 1.0 / 298.15))

                def _ratio_pct(temp_c: float) -> float:
                    r_p = (r_bot[1] * _ntc_ohm(temp_c)) / (r_bot[1] + _ntc_ohm(temp_c))
                    return 100.0 * r_p / (r_top[1] + r_p)

                p0, p5, p45 = _ratio_pct(0.0), _ratio_pct(5.0), _ratio_pct(45.0)
                if "VT3_RISE" in ts_thr and abs(p45 - float(ts_thr["VT3_RISE"])) > 1.0:
                    findings.append(
                        f"WARNING: {ref} TS divider ({r_top[0]}={r_top[1]:g}, {r_bot[0]}={r_bot[1]:g}) gives 0C={p0:.2f}%, 5C={p5:.2f}%, 45C={p45:.2f}% (ideal 103AT-2 B=3435K) vs VT3_RISE={ts_thr['VT3_RISE']}% ({spec.get('ts_source', '')})"
                    )

        # 4. POR watchdog charging hazard reminder
        if por:
            findings.append(
                f"NOTE: {ref} POR defaults EN_CHG={por.get('EN_CHG')}, STOP_WD_CHG={por.get('STOP_WD_CHG')}, WATCHDOG={por.get('WATCHDOG_s')}s — firmware must explicitly manage watchdog/charge enable ({spec.get('por_source', '')})"
            )

    return findings


def check_usbc_cc_protection(all_fps: list[dict]) -> list[str]:
    """Flag USB-C receptacles whose CC1/CC2 pins lack MCU/IC monitoring or ESD/TVS clamping."""
    esd_tokens = ("ESD122", "USBLC6", "TPD1E", "SMAJ", "PESD", "PRTR", "TVS")
    findings: list[str] = []
    for fp in all_fps:
        ref = fp.get("ref", "")
        if not ref.startswith("J"):
            continue
        fp_up = fp.get("footprint", "").upper()
        val_up = fp.get("value", "").upper()
        if "USB_C" not in fp_up and "USB4105" not in fp_up and "USB_C" not in val_up:
            continue
        cc_nets: set[str] = set()
        for pnum, pnet in fp["pad_nets"].items():
            pfunc = fp.get("pad_funcs", {}).get(pnum, "").upper()
            if pnet and pnet != "UNCONNECTED" and ("CC1" in pfunc or "CC2" in pfunc or "CC1" in pnet.upper() or "CC2" in pnet.upper()):
                cc_nets.add(pnet)
        if not cc_nets:
            continue
        monitored = False
        esd_protected = False
        for other in all_fps:
            oref = other.get("ref", "")
            if oref == ref or oref.startswith("R"):
                continue
            onets = set(other["pad_nets"].values())
            if not (onets & cc_nets):
                continue
            oval = other.get("value", "").upper()
            ofp = other.get("footprint", "").upper()
            if any(tok in oval or tok in ofp for tok in esd_tokens):
                esd_protected = True
            elif oref.startswith(("U", "LDO")) or "MICROCONTROLLER" in oref.upper():
                monitored = True
        if not monitored:
            findings.append(f"NOTE: {ref} CC1/CC2 nets {sorted(cc_nets)} are Rd-only (no MCU/charger monitoring of native USB-C Rp current)")
        if not esd_protected:
            findings.append(f"WARNING: {ref} CC1/CC2 nets {sorted(cc_nets)} have no ESD/TVS clamp device")
    return findings


def check_power_entry_protection(all_fps: list[dict]) -> list[str]:
    """Flag 2-pin external power connectors on battery/SYS/12V rails with no fuse, diode/TVS, or FET on the net."""
    prot_nets: set[str] = {
        n
        for fp in all_fps
        if fp.get("ref", "").startswith(("F", "D", "Q", "TVS"))
        for n in fp["pad_nets"].values()
        if n and n != "UNCONNECTED"
    }
    pwr_re = re.compile(r"(?:^|[^A-Za-z0-9])(?:12\s*V|VBAT|BAT|SYS_LOAD)(?:$|[^A-Za-z0-9])", re.I)
    findings: list[str] = []
    for fp in all_fps:
        ref = fp.get("ref", "")
        fp_low = fp.get("footprint", "").lower()
        if not (ref.startswith("J") and ("0436500200" in fp_low or "43650-0200" in fp_low)):
            continue
        nets = [n for n in fp["pad_nets"].values() if n and n != "UNCONNECTED" and not _is_gnd_net(n)]
        for net in sorted(set(nets)):
            if pwr_re.search(net) and net not in prot_nets:
                findings.append(
                    f"WARNING: {ref} power entry net {net!r} has no on-board fuse (F*), diode/TVS (D*), or reverse-polarity FET (Q*)"
                )
    return findings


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
    """Deterministic checks: datasheet specs, STM32 LQFP-48 pins, rules/netclasses, headers, NRST, and connectors."""
    findings: list[str] = []
    connectors: dict[str, dict[str, str]] = {}
    specs = load_datasheet_specs()
    spec_parts = specs.get("parts", {})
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

        # 1b. Data-driven datasheet pin checks (no_float_pins, pin_mux_rules)
        for _part_name, pspec in spec_parts.items():
            if not _matches_part_spec(fp, pspec):
                continue
            for pnum, info in (pspec.get("no_float_pins") or {}).items():
                pnet = pad_nets.get(pnum, "")
                if pnet and pnet != "UNCONNECTED" and pnet not in resistor_nets:
                    findings.append(
                        f"WARNING: {ref} pin {pnum} ({info['name']}) net {pnet!r} has no pull-up/pull-down resistor ({info['reason']}; {info['source']})"
                    )
            for rule in pspec.get("pin_mux_rules") or []:
                pnet = pad_nets.get(rule["pin"], "")
                if any(tok.lower() in pnet.lower() for tok in rule.get("forbidden_net_tokens", [])):
                    findings.append(
                        f"CRITICAL: {ref} pin {rule['pin']} ({rule['name']}) is wired to {pnet!r} — {rule['reason']} ({rule['source']})"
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

    rule_findings = check_custom_dru_and_netclasses(pcb_path, all_fps) + check_pro_design_rules(pcb_path)
    config_findings = check_bq25798_configuration(all_fps, specs) + check_usbc_cc_protection(all_fps)
    header_findings = check_unreferenced_headers(all_fps)
    nrst_findings = check_nrst_pullup(all_fps)
    protection_findings = check_power_entry_protection(all_fps)
    findings.extend(header_findings)
    findings.extend(nrst_findings)
    findings.extend(protection_findings)

    return {
        "findings": findings,
        "connectors": connectors,
        "rule_findings": rule_findings,
        "config_findings": config_findings,
        "header_findings": header_findings,
        "nrst_findings": nrst_findings,
        "protection_findings": protection_findings,
    }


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
