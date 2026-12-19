#!/usr/bin/env python3
"""Cross-check a DigiKey Cart/BOM CSV export against a KiCad BOM CSV (and optional .kicad_pcb)."""

from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kicad_parse import parse_pcb_nets

SMD_SIZES = ("0201", "0402", "0603", "0805", "1206", "1210", "1812", "2010", "2512")

# Tokens that look like refdes prefixes in KiCad BOMs
REF_TOKEN_RE = re.compile(
    r"^([A-Z]+)(\d+)\s*-\s*(?:([A-Z]+))?(\d+)$|^([A-Z]+\d+)$"
)


def _expand_ref_tokens(text: str, valid_refs: set[str]) -> list[str]:
    """Extract and expand refdes tokens (including ranges like 'r14-17' or 'C12-C16')."""
    if not text:
        return []
    found: list[str] = []
    # Split on commas, whitespace, semicolons, slashes
    parts = re.split(r"[,;\s]+", text.strip())
    for raw in parts:
        tok = raw.strip().upper()
        if not tok:
            continue
        m = REF_TOKEN_RE.match(tok)
        if not m:
            continue
        if m.group(5):
            ref = m.group(5)
            if ref in valid_refs:
                found.append(ref)
        else:
            p1, n1, p2, n2 = m.group(1), int(m.group(2)), m.group(3) or m.group(1), int(m.group(4))
            if p1 == p2 and n1 <= n2 and (n2 - n1) <= 50:
                for i in range(n1, n2 + 1):
                    ref = f"{p1}{i}"
                    if ref in valid_refs:
                        found.append(ref)
    return found


def _parse_digikey_csv(path: Path) -> list[dict[str, str]]:
    """Read DigiKey CSV, skipping any preamble lines before the header row."""
    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    header_idx = None
    for i, line in enumerate(lines):
        if "Manufacturer Part Number" in line and ("Digi-Key Part Number" in line or "Description" in line):
            header_idx = i
            break
    if header_idx is None:
        raise ValueError(f"Could not locate DigiKey CSV header row in {path}")
    reader = csv.DictReader(lines[header_idx:])
    return [row for row in reader if any((v or "").strip() for v in row.values())]


def _parse_kicad_bom(path: Path) -> dict[str, dict[str, str]]:
    """Read KiCad BOM CSV keyed by uppercase Ref."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    bom: dict[str, dict[str, str]] = {}
    for r in rows:
        for ref in re.split(r"[,\s]+", (r.get("Refs") or "").strip()):
            ref = ref.strip().upper()
            if ref:
                bom[ref] = {
                    "value": (r.get("Value") or "").strip(),
                    "footprint": (r.get("Footprint") or "").strip(),
                    "dnp": (r.get("DNP") or "").strip(),
                }
    return bom


def _extract_smd_size(text: str) -> str | None:
    """Return imperial SMD size (e.g. '0603') if present, ignoring metric equivalents."""
    cleaned = re.sub(r"\(\s*\d{4}\s*Metric\s*\)|\d{4}Metric", " ", text, flags=re.IGNORECASE)
    for sz in SMD_SIZES:
        if re.search(rf"(?<!\d){sz}(?!\d)|_{sz}_", cleaned):
            return sz
    return None


def _parse_voltage_v(desc: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*V\b", desc, re.IGNORECASE)
    return float(m.group(1)) if m else None


def _parse_cap_uf(text: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(uF|µF|nF|pF)\b", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("uf", "µf"):
        return val
    if unit == "nf":
        return val / 1000.0
    if unit == "pf":
        return val / 1_000_000.0
    return None


def _parse_res_ohm(text: str) -> float | None:
    t = text.replace("Ω", "OHM").replace("Ω", "OHM")
    m = re.search(r"(?<![/\d.])(\d+(?:\.\d+)?)\s*(?:(K|M)\s*(?:OHM)?\b|\s*OHM\b)", t, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    mult = (m.group(2) or "").upper()
    if mult == "K":
        return val * 1e3
    if mult == "M":
        return val * 1e6
    return val


def audit_digikey_bom(
    digikey_csv: Path,
    kicad_bom_csv: Path,
    pcb_path: Path | None = None,
) -> dict:
    """Cross-check DigiKey CSV against KiCad BOM CSV and optional .kicad_pcb."""
    dk_rows = _parse_digikey_csv(digikey_csv)
    kbom = _parse_kicad_bom(kicad_bom_csv)
    valid_refs = set(kbom.keys())
    ref_nets = parse_pcb_nets(pcb_path)

    critical: list[str] = []
    warnings: list[str] = []
    out_of_stock: list[str] = []
    spares_advisory: list[str] = []
    matched_refs: dict[str, list[str]] = {}  # ref -> [mpns]

    led_refs_pool = sorted(r for r in valid_refs if r.startswith("D") and kbom[r]["value"].upper() == "LED")
    led_idx = 0

    for row in dk_rows:
        mpn = (row.get("Manufacturer Part Number") or "").strip()
        dk_pn = (row.get("Digi-Key Part Number 1") or "").strip()
        desc = (row.get("Description") or "").strip()
        cust_ref = (row.get("Customer Reference") or "").strip()
        ref_des = (row.get("Reference Designator") or "").strip()
        orig_pn = (row.get("Original Part numbers") or "").strip()
        avail_raw = (row.get("Availability") or "").replace(",", "").strip()
        stock_status = (row.get("Stock Status") or "").strip()
        qty_raw = (row.get("Requested Quantity 1") or "0").strip()
        unit_price_raw = (row.get("Unit Price 1") or "0").replace("$", "").strip()

        try:
            qty = int(float(qty_raw))
        except ValueError:
            qty = 0
        try:
            avail = int(float(avail_raw)) if avail_raw else 0
        except ValueError:
            avail = 0
        try:
            unit_price = float(unit_price_raw)
        except ValueError:
            unit_price = 999.0

        # 1. Stock / Lead-time check
        if avail <= 0 or (stock_status and stock_status.lower() != "in stock"):
            lt = (row.get("Availability") or stock_status or "Out of stock").strip()
            out_of_stock.append(f"{mpn} ({dk_pn}) — {lt} (Refs: {cust_ref or orig_pn or ref_des or '?'})")

        # 2. Match refdes
        refs = _expand_ref_tokens(cust_ref, valid_refs)
        if not refs:
            refs = _expand_ref_tokens(ref_des, valid_refs)
        if not refs:
            refs = _expand_ref_tokens(orig_pn, valid_refs)

        # Fallback: exact KiCad ref match on Original Part numbers (e.g. Microcontroller1, LDO1)
        if not refs and orig_pn.upper() in valid_refs:
            refs = [orig_pn.upper()]

        # Fallback: descriptive LED rows ("green led", "red led", "orange led")
        if not refs and "LED" in desc.upper() and led_refs_pool:
            assigned = []
            for _ in range(min(qty, len(led_refs_pool) - led_idx)):
                assigned.append(led_refs_pool[led_idx])
                led_idx += 1
            if assigned:
                refs = assigned
                warnings.append(f"{mpn} ({cust_ref or desc}): no explicit refdes tag; matched by count to {assigned}")

        for r in refs:
            matched_refs.setdefault(r, []).append(mpn)

        # 3. Quantity vs matched refs (skip split-group rows like TP1-TP8 split 4+4 across 5010/5011)
        is_tp_split = bool(refs) and all(r.startswith("TP") for r in refs) and len(refs) == 8 and qty == 4
        if refs and not is_tp_split and qty < len(refs):
            critical.append(f"Quantity short for {mpn}: Qty={qty} < {len(refs)} refs ({', '.join(refs)})")

        # 4. Package / Footprint check
        dk_size = _extract_smd_size(desc) or _extract_smd_size(mpn)
        for r in refs:
            k_fp = kbom[r]["footprint"]
            k_size = _extract_smd_size(k_fp)
            if dk_size and k_size and dk_size != k_size:
                critical.append(
                    f"Footprint mismatch on {r}: DigiKey {mpn} is {dk_size}, KiCad BOM '{k_fp}' is {k_size}"
                )

        # 5. Capacitor dielectric & voltage rating checks
        if desc.upper().startswith("CAP CER"):
            v_rated = _parse_voltage_v(desc)
            is_bad_dielectric = any(d in desc.upper() for d in ("Y5V", "Z5U"))
            if is_bad_dielectric:
                critical.append(
                    f"Bad dielectric on {mpn} ({', '.join(refs) or cust_ref}): {desc} — Y5V/Z5U loses >80% capacitance; use X5R/X7R"
                )
            for r in refs:
                nets = ref_nets.get(r, set())
                net_str = " ".join(nets).upper()
                if v_rated is not None:
                    if any(k in net_str for k in ("+12V", "SYS_LOAD", "BAT", "VBAT")) and v_rated < 25.0:
                        critical.append(
                            f"Under-rated cap on {r} ({mpn}): {v_rated:g}V rated on high-voltage rail {sorted(nets)} — need >= 25V"
                        )
                    elif "SDRV" in net_str and v_rated < 50.0:
                        critical.append(
                            f"Under-rated cap on {r} ({mpn}): {v_rated:g}V rated on BQ25798 SDRV — TI datasheet specifies 50V"
                        )
                    elif any(k in net_str for k in ("+5V", "PMID", "REGN")) and v_rated < 10.0:
                        warnings.append(
                            f"Low voltage margin on {r} ({mpn}): {v_rated:g}V rated on {sorted(nets)}"
                        )

            # Capacitance sanity check
            dk_uf = _parse_cap_uf(desc)
            for r in refs:
                k_uf = _parse_cap_uf(kbom[r]["value"])
                if dk_uf and k_uf and abs(dk_uf - k_uf) / max(dk_uf, k_uf) > 0.15:
                    critical.append(
                        f"Cap value mismatch on {r}: DigiKey {mpn} ({dk_uf:g} uF) vs KiCad '{kbom[r]['value']}'"
                    )

        # 6. Resistor sanity check (allow E96 close matches like 5.23k vs 5.24k, 30.1k vs 30.31k)
        if desc.upper().startswith("RES "):
            dk_ohm = _parse_res_ohm(desc)
            for r in refs:
                k_ohm = _parse_res_ohm(kbom[r]["value"])
                if dk_ohm and k_ohm:
                    rel_diff = abs(dk_ohm - k_ohm) / max(dk_ohm, k_ohm)
                    if rel_diff > 0.05:
                        critical.append(
                            f"Resistor value mismatch on {r}: DigiKey {mpn} ({dk_ohm:g} ohm) vs KiCad '{kbom[r]['value']}'"
                        )

        # 7. Hand-solder spares advisory
        if dk_size in ("0402", "0603") and qty == 1 and unit_price <= 0.50:
            spares_advisory.append(f"{mpn} ({', '.join(refs) or cust_ref}, ${unit_price:.2f}/ea, Qty=1)")

    missing_refs = sorted(r for r in valid_refs if r not in matched_refs and kbom[r]["dnp"].upper() != "DNP")

    return {
        "digikey_csv": str(digikey_csv),
        "kicad_bom": str(kicad_bom_csv),
        "rows_checked": len(dk_rows),
        "matched_count": len(matched_refs),
        "total_kicad_refs": len(valid_refs),
        "critical": critical,
        "out_of_stock": out_of_stock,
        "warnings": warnings,
        "missing_refs": missing_refs,
        "spares_advisory": spares_advisory,
    }


def print_digikey_report(res: dict) -> None:
    print(f"DigiKey BOM Cross-Check: {Path(res['digikey_csv']).name} vs {Path(res['kicad_bom']).name}")
    print(f"Matched {res['matched_count']}/{res['total_kicad_refs']} KiCad refs across {res['rows_checked']} DigiKey lines")

    if res["critical"]:
        print(f"\n[CRITICAL] ({len(res['critical'])})")
        for c in res["critical"]:
            print(f"  * {c}")
    if res["out_of_stock"]:
        print(f"\n[OUT OF STOCK / LEAD TIME] ({len(res['out_of_stock'])})")
        for o in res["out_of_stock"]:
            print(f"  * {o}")
    if res["warnings"]:
        print(f"\n[WARNINGS] ({len(res['warnings'])})")
        for w in res["warnings"]:
            print(f"  * {w}")
    if res["missing_refs"]:
        print(f"\n[UNMATCHED KICAD REFS] ({len(res['missing_refs'])}): {res['missing_refs']}")
    if res["spares_advisory"]:
        print(f"\n[SPARES ADVISORY] Qty=1 SMD passives (recommend ordering 3-5 spares):")
        for s in res["spares_advisory"]:
            print(f"  * {s}")


def _norm_val(v: str) -> str:
    s = v.strip().lower().replace("\u2126", "").replace("\u03c9", "").replace("\u03a9", "").replace("\u00b5", "u").replace(" ", "")
    if s in (".1uf", "0.1uf", "100nf"):
        return "100nf"
    return s


def _pkg(fp: str) -> str:
    for sz in SMD_SIZES:
        if sz in fp:
            return sz
    return fp.split(":")[-1]


def cmd_combine(args: argparse.Namespace) -> None:
    from collections import defaultdict

    buckets: dict[tuple[str, str], dict] = defaultdict(lambda: {"qty": 0, "refs": [], "dnp": 0})
    for bom_path in args.boms:
        label = bom_path.stem
        with bom_path.open(encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                val = row.get("Value", "").strip()
                fp = row.get("Footprint", "").strip()
                qty = int(row.get("Qty", "0") or 0)
                refs = row.get("Refs", row.get("Reference", "")).strip()
                dnp = bool((row.get("DNP", "") or "").strip())
                key = (_norm_val(val), _pkg(fp))
                if dnp and not args.include_dnp:
                    buckets[key]["dnp"] += qty
                    continue
                buckets[key]["qty"] += qty
                buckets[key]["refs"].append(f"{label}:{refs}")
    print(f"Combined {len(args.boms)} BOM(s) -> {len(buckets)} unique (value, package) line(s)")
    print(f"{'Qty':>4s}  {'DNP':>3s}  {'Value':<18s}  {'Package':<24s}  Refs")
    rows_out = []
    for (nv, pk), info in sorted(buckets.items(), key=lambda kv: (-kv[1]["qty"], kv[0])):
        refs_joined = "; ".join(info["refs"])
        print(f"{info['qty']:4d}  {info['dnp']:3d}  {nv:<18s}  {pk:<24s}  {refs_joined[:80]}")
        rows_out.append({"Qty": info["qty"], "DNP": info["dnp"], "Value": nv, "Package": pk, "Refs": refs_joined})
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with args.out.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["Qty", "DNP", "Value", "Package", "Refs"])
            w.writeheader()
            w.writerows(rows_out)
        print(f"Wrote {args.out}")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "combine":
        cp = argparse.ArgumentParser(description="Merge multiple KiCad BOM CSVs by normalized (value, package)")
        cp.add_argument("boms", nargs="+", type=Path)
        cp.add_argument("--out", type=Path, default=None)
        cp.add_argument("--include-dnp", action="store_true")
        cmd_combine(cp.parse_args(sys.argv[2:]))
        return
    parser = argparse.ArgumentParser(description="Verify a DigiKey BOM CSV against a KiCad BOM CSV")
    parser.add_argument("digikey_csv", type=Path, help="Path to DigiKey Cart/BOM CSV export")
    parser.add_argument("--kicad-bom", type=Path, required=True, help="Path to KiCad BOM CSV (e.g. docs/bom-charger.csv)")
    parser.add_argument("--pcb", type=Path, default=None, help="Optional .kicad_pcb for rail voltage net checks")
    args = parser.parse_args()

    res = audit_digikey_bom(args.digikey_csv, args.kicad_bom, args.pcb)
    print_digikey_report(res)
    if res["critical"] or res["out_of_stock"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
