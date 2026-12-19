#!/usr/bin/env python3
"""Read-only KiCad 10 schematic inspector, net/pin tracer, netlist-vs-PCB parity checker, and surgical editor."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

_LOCAL_APPDATA = Path(os.environ.get("LOCALAPPDATA", "")) if sys.platform == "win32" else Path("")
_KICAD_CLI_CANDIDATES = [
    Path(r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe"),
    *([_LOCAL_APPDATA / "Programs" / "KiCad" / "10.0" / "bin" / "kicad-cli.exe"] if str(_LOCAL_APPDATA) else []),
]


def _find_kicad_cli() -> str:
    for c in _KICAD_CLI_CANDIDATES:
        if c.is_file():
            return str(c)
    found = shutil.which("kicad-cli")
    if found:
        return found
    sys.exit("ERROR: kicad-cli not found.")


def _find_blocks(text: str, head: str) -> list[str]:
    """Extract balanced S-expression blocks starting with '(<head>'."""
    out: list[str] = []
    needle = f"({head}"
    idx = 0
    n = len(text)
    while True:
        i = text.find(needle, idx)
        if i == -1:
            break
        nxt = i + len(needle)
        if nxt < n and text[nxt] not in " \t\r\n)":
            idx = i + 1
            continue
        depth = 0
        in_str = False
        esc = False
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        out.append(text[i : j + 1])
                        idx = j + 1
                        break
            j += 1
        else:
            break
    return out


def _prop(block: str, name: str) -> str:
    m = re.search(rf'\(property\s+"{re.escape(name)}"\s+"([^"]*)"', block)
    return m.group(1) if m else ""


def _export_netlist(root_sch: Path) -> str:
    cli = _find_kicad_cli()
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "board.net"
        res = subprocess.run(
            [cli, "sch", "export", "netlist", "--output", str(out), str(root_sch)],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            sys.exit(f"ERROR: kicad-cli netlist export failed:\n{res.stderr or res.stdout}")
        return out.read_text(encoding="utf-8", errors="replace")


def _parse_netlist_nets(net_text: str) -> dict[str, list[tuple[str, str, str]]]:
    """Return {net_name: [(ref, pin, pinfunction), ...]}."""
    nets: dict[str, list[tuple[str, str, str]]] = {}
    for block in _find_blocks(net_text, "net"):
        nm = re.search(r'\(name\s+"([^"]+)"\)', block)
        if not nm:
            continue
        name = nm.group(1)
        nodes = []
        for nb in _find_blocks(block, "node"):
            rm = re.search(r'\(ref\s+"([^"]+)"\)', nb)
            pm = re.search(r'\(pin\s+"([^"]+)"\)', nb)
            fm = re.search(r'\(pinfunction\s+"([^"]*)"\)', nb)
            if rm and pm:
                nodes.append((rm.group(1), pm.group(1), fm.group(1) if fm else ""))
        nets[name] = nodes
    return nets


def _parse_pcb_pad_nets(pcb_path: Path) -> dict[tuple[str, str], str]:
    text = pcb_path.read_text(encoding="utf-8", errors="replace")
    pad_nets: dict[tuple[str, str], str] = {}
    for fp in _find_blocks(text, "footprint"):
        ref = _prop(fp, "Reference")
        if not ref:
            continue
        for pd in _find_blocks(fp, "pad"):
            pm = re.match(r'\(pad\s+"([^"]*)"', pd)
            nm = re.search(r'\(net\s+"([^"]*)"\)', pd)
            if not pm:
                continue
            pin = pm.group(1)
            net = nm.group(1) if nm else ""
            if pin:
                pad_nets[(ref, pin)] = net
    return pad_nets


def _sheet_files(root_sch: Path) -> list[Path]:
    files = [root_sch]
    text = root_sch.read_text(encoding="utf-8", errors="replace")
    for sb in _find_blocks(text, "sheet"):
        sf = _prop(sb, "Sheetfile")
        if sf:
            cand = root_sch.parent / sf
            if cand.is_file() and cand not in files:
                files.append(cand)
    return files


def cmd_sch_inspect(args: argparse.Namespace) -> None:
    root = args.sch.resolve()
    refs = set(args.refs or [])
    sheets = [root] if args.single else _sheet_files(root)
    for sh in sheets:
        text = sh.read_text(encoding="utf-8", errors="replace")
        syms = [b for b in _find_blocks(text, "symbol") if "(lib_id " in b]
        labels = []
        if args.labels:
            for kind in ("label", "global_label", "hierarchical_label"):
                for lb in _find_blocks(text, kind):
                    lm = re.match(rf'\({kind}\s+"([^"]*)"', lb)
                    am = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)", lb)
                    if lm:
                        pos = f"({am.group(1)},{am.group(2)})" if am else ""
                        labels.append((kind, lm.group(1), pos))
        hits = []
        for s in syms:
            ref = _prop(s, "Reference")
            if refs and ref not in refs:
                continue
            lid = re.search(r'\(lib_id\s+"([^"]+)"\)', s)
            am = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)(?:\s+([-\d.]+))?\)", s)
            val = _prop(s, "Value")
            fp = _prop(s, "Footprint")
            at = f"({am.group(1)},{am.group(2)}, rot={am.group(3) or '0'})" if am else ""
            hits.append((ref, val, lid.group(1) if lid else "", fp, at))
        if not hits and not labels:
            continue
        print(f"=== {sh.name} ({len(hits)} symbol(s)) ===")
        for ref, val, lid, fp, at in sorted(hits):
            print(f"  {ref:8s} {val:<18s} lib={lid} @ {at} fp={fp}")
        if args.labels and labels:
            print(f"  Labels ({len(labels)}):")
            for kind, name, pos in sorted(labels):
                print(f"    {kind:18s} {name:<28s} @ {pos}")


def cmd_sch_net(args: argparse.Namespace) -> None:
    net_text = _export_netlist(args.sch.resolve())
    nets = _parse_netlist_nets(net_text)
    if args.refs:
        wanted = set(args.refs)
        by_ref: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for nname, nodes in nets.items():
            for ref, pin, fn in nodes:
                if ref in wanted:
                    by_ref[ref].append((pin, fn, nname))
        for ref in sorted(wanted):
            pins = sorted(by_ref.get(ref, []), key=lambda x: (int(x[0]) if x[0].isdigit() else 9999, x[0]))
            print(f"=== {ref} ({len(pins)} pins) ===")
            for pin, fn, nname in pins:
                print(f"  pin {pin:4s} ({fn:<16s}) -> {nname}")
        return

    pat = re.compile(args.net, re.IGNORECASE) if args.net else None
    matched = [(k, v) for k, v in sorted(nets.items()) if (not pat or pat.search(k))]
    for nname, nodes in matched:
        if args.hide_unconnected and nname.startswith("unconnected-"):
            continue
        node_str = ", ".join(f"{r}.{p}" + (f"({fn})" if fn else "") for r, p, fn in sorted(nodes))
        print(f"  {nname}: {node_str}")
    print(f"Matched {len(matched)} net(s).")


def cmd_check_parity(args: argparse.Namespace) -> None:
    pcb_path = args.pcb.resolve()
    sch_candidates = [p for p in sorted(pcb_path.parent.glob("*.kicad_sch")) if p.stem == pcb_path.stem]
    root_sch = args.sch.resolve() if args.sch else (sch_candidates[0] if sch_candidates else None)
    if root_sch is None or not root_sch.is_file():
        sys.exit(f"ERROR: Could not locate root .kicad_sch next to {pcb_path}; pass --sch")
    nets = _parse_netlist_nets(_export_netlist(root_sch))
    sch_map: dict[tuple[str, str], str] = {}
    for nname, nodes in nets.items():
        if nname.startswith("unconnected-"):
            continue
        for ref, pin, _fn in nodes:
            sch_map[(ref, pin)] = nname
    pcb_map = _parse_pcb_pad_nets(pcb_path)
    wanted_refs = set(args.refs or [])

    mismatches = []
    missing_on_pcb = []
    for (ref, pin), snet in sorted(sch_map.items()):
        if wanted_refs and ref not in wanted_refs:
            continue
        if (ref, pin) not in pcb_map:
            missing_on_pcb.append((ref, pin, snet))
        elif pcb_map[(ref, pin)] != snet:
            mismatches.append((ref, pin, snet, pcb_map[(ref, pin)]))

    print(f"Parity {root_sch.name} <-> {pcb_path.name}: {len(mismatches)} net mismatch(es), {len(missing_on_pcb)} missing pad(s)")
    for ref, pin, snet, pnet in mismatches[: args.limit]:
        print(f"  MISMATCH {ref}.{pin}: sch={snet!r}  pcb={pnet!r}")
    for ref, pin, snet in missing_on_pcb[: args.limit]:
        print(f"  MISSING  {ref}.{pin}: sch={snet!r}  (not on PCB)")
    if args.fail_on_mismatch and (mismatches or missing_on_pcb):
        sys.exit(1)


def _find_block_spans(text: str, head: str) -> list[tuple[int, int, str]]:
    """Return [(start, end, block_text), ...] for balanced S-expression blocks starting with '(<head>'."""
    out: list[tuple[int, int, str]] = []
    needle = f"({head}"
    idx = 0
    n = len(text)
    while True:
        i = text.find(needle, idx)
        if i == -1:
            break
        nxt = i + len(needle)
        if nxt < n and text[nxt] not in " \t\r\n)":
            idx = i + 1
            continue
        depth = 0
        in_str = False
        esc = False
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        out.append((i, j + 1, text[i : j + 1]))
                        idx = j + 1
                        break
            j += 1
        else:
            break
    return out


def _check_parens_balanced(text: str) -> None:
    depth = 0
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    raise SystemExit("ERROR: Unbalanced ')' after schematic edit; aborting write")
    if depth != 0 or in_str:
        raise SystemExit(f"ERROR: Unbalanced S-expression after schematic edit (depth={depth}, in_str={in_str}); aborting write")


def _at_matches(block: str, x: float, y: float, tol: float = 0.02) -> bool:
    m = re.search(r"\(at\s+([-\d.]+)\s+([-\d.]+)", block)
    if not m:
        return False
    return abs(float(m.group(1)) - x) <= tol and abs(float(m.group(2)) - y) <= tol


def _pts_match(block: str, x1: float, y1: float, x2: float, y2: float, tol: float = 0.02) -> bool:
    pts = [(float(a), float(b)) for a, b in re.findall(r"\(xy\s+([-\d.]+)\s+([-\d.]+)\)", block)]
    if len(pts) != 2:
        return False
    (sx, sy), (ex, ey) = pts
    fwd = abs(sx - x1) <= tol and abs(sy - y1) <= tol and abs(ex - x2) <= tol and abs(ey - y2) <= tol
    rev = abs(sx - x2) <= tol and abs(sy - y2) <= tol and abs(ex - x1) <= tol and abs(ey - y1) <= tol
    return fwd or rev


def _apply_sch_op(text: str, op: dict, idx: int) -> str:
    import uuid as _uuid

    kind = op.get("op")
    if kind in ("move-label", "rename-label", "remove-label"):
        ltype = op.get("kind", "hierarchical_label")
        name = op["name"]
        ox, oy = op.get("old_x"), op.get("old_y")
        hits = [
            (s, e, b) for s, e, b in _find_block_spans(text, ltype)
            if re.match(rf'\({re.escape(ltype)}\s+"{re.escape(name)}"', b)
            and (ox is None or oy is None or _at_matches(b, float(ox), float(oy)))
        ]
        if len(hits) != 1:
            raise SystemExit(f"ERROR [op {idx}]: {kind} {ltype} {name!r} matched {len(hits)} block(s) (expected 1)")
        s, e, b = hits[0]
        if kind == "remove-label":
            return text[:s] + text[e:]
        if kind == "rename-label":
            new_b = re.sub(rf'^(\({re.escape(ltype)}\s+)"{re.escape(name)}"', rf'\g<1>"{op["new_name"]}"', b, count=1)
        else:
            ang = op.get("ang")
            if ang is None:
                new_b = re.sub(r"\(at\s+[-\d.]+\s+[-\d.]+(\s+[-\d.]+)?\)", lambda m: f"(at {op['x']} {op['y']}{m.group(1) or ''})", b, count=1)
            else:
                new_b = re.sub(r"\(at\s+[-\d.]+\s+[-\d.]+(?:\s+[-\d.]+)?\)", f"(at {op['x']} {op['y']} {ang})", b, count=1)
        return text[:s] + new_b + text[e:]

    if kind == "add-label":
        ltype = op.get("kind", "hierarchical_label")
        shape = f" (shape {op.get('shape', 'bidirectional')})" if ltype == "hierarchical_label" else ""
        ang = op.get("ang", 0)
        justify = op.get("justify", "right" if float(ang) == 180 else "left")
        block = (
            f'\n\t({ltype} "{op["name"]}"{shape}\n'
            f'\t\t(at {op["x"]} {op["y"]} {ang})\n'
            f'\t\t(effects (font (size 1.27 1.27)) (justify {justify}))\n'
            f'\t\t(uuid "{_uuid.uuid4()}")\n'
            f'\t)\n'
        )
        return text[: text.rfind(")")] + block + ")\n"

    if kind in ("move-nc", "remove-nc"):
        ox, oy = float(op["old_x"]), float(op["old_y"])
        hits = [(s, e, b) for s, e, b in _find_block_spans(text, "no_connect") if _at_matches(b, ox, oy)]
        if len(hits) != 1:
            raise SystemExit(f"ERROR [op {idx}]: {kind} at ({ox},{oy}) matched {len(hits)} no_connect(s) (expected 1)")
        s, e, b = hits[0]
        if kind == "remove-nc":
            return text[:s] + text[e:]
        new_b = re.sub(r"\(at\s+[-\d.]+\s+[-\d.]+\)", f"(at {op['x']} {op['y']})", b, count=1)
        return text[:s] + new_b + text[e:]

    if kind == "add-nc":
        block = f'\n\t(no_connect (at {op["x"]} {op["y"]}) (uuid "{_uuid.uuid4()}"))\n'
        return text[: text.rfind(")")] + block + ")\n"

    if kind == "remove-wire":
        hits = [
            (s, e, b) for s, e, b in _find_block_spans(text, "wire")
            if _pts_match(b, float(op["x1"]), float(op["y1"]), float(op["x2"]), float(op["y2"]))
        ]
        if len(hits) != 1:
            raise SystemExit(f"ERROR [op {idx}]: remove-wire matched {len(hits)} wire(s) (expected 1)")
        s, e, _b = hits[0]
        return text[:s] + text[e:]

    if kind == "add-wire":
        block = (
            f'\n\t(wire (pts (xy {op["x1"]} {op["y1"]}) (xy {op["x2"]} {op["y2"]}))\n'
            f'\t\t(stroke (width 0) (type default))\n'
            f'\t\t(uuid "{_uuid.uuid4()}")\n'
            f'\t)\n'
        )
        return text[: text.rfind(")")] + block + ")\n"

    if kind == "set-prop":
        ref = op["ref"]
        prop = op["prop"]
        val = op["value"]
        hits = [(s, e, b) for s, e, b in _find_block_spans(text, "symbol") if "(lib_id " in b and _prop(b, "Reference") == ref]
        if not hits:
            raise SystemExit(f"ERROR [op {idx}]: set-prop symbol {ref!r} not found")
        if len(hits) > 1 and not op.get("all"):
            raise SystemExit(f"ERROR [op {idx}]: set-prop symbol {ref!r} matched {len(hits)} blocks; pass 'all': true")
        for s, e, b in reversed(hits):
            pat = re.compile(rf'(\(property\s+"{re.escape(prop)}"\s+)"[^"]*"')
            if not pat.search(b):
                raise SystemExit(f"ERROR [op {idx}]: property {prop!r} not found on {ref!r}")
            new_b = pat.sub(rf'\g<1>"{val}"', b, count=1)
            text = text[:s] + new_b + text[e:]
        return text

    if kind == "remove-symbol":
        ref = op.get("ref")
        lid = op.get("lib_id")
        ox, oy = op.get("x"), op.get("y")
        hits = [
            (s, e, b) for s, e, b in _find_block_spans(text, "symbol")
            if "(lib_id " in b
            and (ref is None or _prop(b, "Reference") == ref)
            and (lid is None or f'(lib_id "{lid}")' in b)
            and (ox is None or oy is None or _at_matches(b, float(ox), float(oy)))
        ]
        if len(hits) != 1:
            raise SystemExit(f"ERROR [op {idx}]: remove-symbol matched {len(hits)} block(s) (expected 1)")
        s, e, _b = hits[0]
        return text[:s] + text[e:]

    if kind == "replace-exact":
        old = op["old"]
        new = op["new"]
        cnt = text.count(old)
        if cnt != 1:
            raise SystemExit(f"ERROR [op {idx}]: replace-exact expected 1 match, found {cnt}")
        return text.replace(old, new, 1)

    raise SystemExit(f"ERROR [op {idx}]: Unknown sch-edit op {kind!r}")


def cmd_sch_edit(args: argparse.Namespace) -> None:
    import json

    sch = args.sch.resolve()
    if not sch.is_file():
        sys.exit(f"ERROR: Schematic not found: {sch}")
    raw = json.loads(args.file.resolve().read_text(encoding="utf-8"))
    ops = raw["ops"] if isinstance(raw, dict) else raw
    if not isinstance(ops, list) or not ops:
        sys.exit("ERROR: Batch JSON must be a non-empty list of op dicts or {'ops': [...]}")
    text = sch.read_text(encoding="utf-8")
    for idx, op in enumerate(ops, 1):
        text = _apply_sch_op(text, op, idx)
        _check_parens_balanced(text)
    sch.write_text(text, encoding="utf-8")
    print(f"[sch-edit] Applied {len(ops)} op(s) to {sch.name} (parens balanced)")


def main() -> None:
    parser = argparse.ArgumentParser(description="KiCad schematic inspector, parity checker, and surgical editor.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    si = sub.add_parser("sch-inspect", help="List symbols, positions, footprints, and optionally labels")
    si.add_argument("sch", type=Path)
    si.add_argument("--refs", nargs="*", default=[])
    si.add_argument("--labels", action="store_true")
    si.add_argument("--single", action="store_true", help="Inspect only the given sheet (skip child sheets)")

    sn = sub.add_parser("sch-net", help="Dump net->pins or ref->pins from exported kicad-cli netlist")
    sn.add_argument("sch", type=Path)
    sn.add_argument("--net", default=None, help="Case-insensitive regex for net names")
    sn.add_argument("--refs", nargs="*", default=[], help="Show pinout table for specific refdes")
    sn.add_argument("--hide-unconnected", action="store_true")

    cp = sub.add_parser("check-parity", help="Compare exported schematic netlist against PCB pad nets")
    cp.add_argument("pcb", type=Path)
    cp.add_argument("--sch", type=Path, default=None)
    cp.add_argument("--refs", nargs="*", default=[])
    cp.add_argument("--limit", type=int, default=40)
    cp.add_argument("--fail-on-mismatch", action="store_true")

    se = sub.add_parser("sch-edit", help="Apply balanced S-expr schematic ops from JSON (move/rename/add/remove labels, nc, wires, set-prop, remove-symbol, replace-exact)")
    se.add_argument("sch", type=Path)
    se.add_argument("--file", type=Path, required=True, help="JSON file containing ops list or {'ops': [...]}")

    args = parser.parse_args()
    {
        "sch-inspect": cmd_sch_inspect,
        "sch-net": cmd_sch_net,
        "check-parity": cmd_check_parity,
        "sch-edit": cmd_sch_edit,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
