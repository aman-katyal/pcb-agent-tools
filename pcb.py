#!/usr/bin/env python3
"""Harness-agnostic entrypoint for the X19 Float PCB workflows.

The audit and PCB-editing workflows run the same way under every agent harness
(and for a human) because ordering, interpreter choice, and preconditions live
here instead of in harness-specific hooks or prompt prose.

Nothing here re-implements a check: every subcommand invokes the scripts under
``.agents/skills/`` with the arguments the workspace rules require.

Commands
--------
check   Guardrails: audit-report hygiene, toolchain, KiCad-source churn.
audit   Print the previous report as a baseline, then run audit_board.py.
edit    Guarded wrapper around the live KiCad IPC helpers.
export  JLCPCB release export, refused while DRC has errors.
test    Regression wall for the audit scripts.

Examples
--------
    python .agents/pcb.py check
    python .agents/pcb.py audit --render
    python .agents/pcb.py audit charger --mode diff
    python .agents/pcb.py edit status --apply
    python .agents/pcb.py edit route float --nets GND --apply --backup
    python .agents/pcb.py export float
    python .agents/pcb.py test
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENTS_DIR = REPO_ROOT / ".agents"
AUDIT_DIR = AGENTS_DIR / "skills" / "auditing-pcb-design" / "scripts"
EDIT_DIR = AGENTS_DIR / "skills" / "editing-kicad-pcb" / "scripts"
AUDIT_BOARD = AUDIT_DIR / "audit_board.py"
AUDIT_SUITE = AUDIT_DIR / "test_audit_suite.py"
EXPORT_JLCPCB = AUDIT_DIR / "export_jlcpcb.py"
REFILL_ZONES = AUDIT_DIR / "refill_zones.py"
SYNC_NETLIST = EDIT_DIR / "sync_netlist.py"
IPC_HELPERS = EDIT_DIR / "kicad_ipc_helpers.py"
AUDIT_HYGIENE = AGENTS_DIR / "hooks" / "audit_hygiene.py"
BACKUP_DIR = AGENTS_DIR / "state" / "backups"

DOCS_DIR = REPO_ROOT / "docs"
SKIP_DIRS = {".git", "__pycache__", ".pcb-devops-cache", ".history", ".rov-hooks"}
KICAD_SOURCE_SUFFIXES = (".kicad_sch", ".kicad_pcb", ".kicad_pro", ".kicad_sym", ".kicad_mod", ".kicad_dru")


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

IPC_VERBS = (
    "status",
    "free-grid",
    "check-via-in-pad",
    "widen-nets",
    "route",
    "clean-dangling",
    "layout-check",
    "add-zone",
    "add-bcu-gnd-pour",
    "add-gnd-stitch-vias",
    "live-drc",
    "drc",
    "reload",
    "swap-footprint",
    "remove-component",
    "add-silk",
    "edit-refdes",
    "move-fp",
    "prune-dangling",
    "prune-padless",
    "add-teardrops",
    "set-track-width",
    "edit-track",
    "add-footprint",
    "inspect-fp",
    "inspect-nets",
    "render-closeups",
    "simplify-traces",
)
MUTATING_VERBS = {
    "widen-nets",
    "route",
    "clean-dangling",
    "add-zone",
    "add-bcu-gnd-pour",
    "add-gnd-stitch-vias",
    "refill",
    "sync-netlist",
    "swap-footprint",
    "remove-component",
    "add-silk",
    "edit-refdes",
    "move-fp",
    "prune-dangling",
    "prune-padless",
    "add-teardrops",
    "set-track-width",
    "edit-track",
    "add-footprint",
    "simplify-traces",
}
PCB_ARG_VERBS = {
    "route",
    "add-zone",
    "add-bcu-gnd-pour",
    "add-gnd-stitch-vias",
    "refill",
    "drc",
    "verify",
    "sync-netlist",
    "swap-footprint",
    "remove-component",
    "add-silk",
    "edit-refdes",
    "move-fp",
    "prune-dangling",
    "prune-padless",
    "add-teardrops",
    "set-track-width",
    "edit-track",
    "add-footprint",
    "inspect-fp",
    "inspect-nets",
    "render-closeups",
    "simplify-traces",
}
BOARD_DIR_VERBS = {"live-drc"}
NO_ARG_VERBS = {"status", "free-grid", "check-via-in-pad", "widen-nets", "clean-dangling", "layout-check", "reload"}


# --------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------


@dataclass
class CheckRun:
    findings: list[tuple[str, str]] = field(default_factory=list)

    def ok(self, message: str) -> None:
        self.findings.append(("OK", message))

    def warn(self, message: str) -> None:
        self.findings.append(("WARN", message))

    def fail(self, message: str) -> None:
        self.findings.append(("FAIL", message))

    @property
    def failed(self) -> bool:
        return any(level == "FAIL" for level, _ in self.findings)

    def render(self) -> None:
        for wanted in ("FAIL", "WARN", "OK"):
            for level, message in self.findings:
                if level == wanted:
                    print(f"[{level}] {message}")

    def summary(self) -> str:
        counts = {level: sum(1 for lvl, _ in self.findings if lvl == level) for level in ("FAIL", "WARN", "OK")}
        return f"{counts['FAIL']} fail, {counts['WARN']} warn, {counts['OK']} ok"


# --------------------------------------------------------------------------
# Toolchain helpers
# --------------------------------------------------------------------------


def find_kicad_cli(required: bool = True) -> str | None:
    candidates = [Path(r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe")]
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "KiCad" / "10.0" / "bin" / "kicad-cli.exe")
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    found = shutil.which("kicad-cli")
    if found:
        return found
    if required:
        raise SystemExit("ERROR: kicad-cli not found. Install KiCad 10 or add kicad-cli to PATH.")
    return None


def load_hygiene():
    if not AUDIT_HYGIENE.is_file():
        return None
    spec = importlib.util.spec_from_file_location("float_audit_hygiene", AUDIT_HYGIENE)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(repo: Path, *args: str, timeout: int = 10) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout


def iter_files(root: Path):
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if rel_parts[:2] == (".agents", "state"):
            continue
        if any(part in SKIP_DIRS or part.endswith("-backups") for part in rel_parts[:-1]):
            continue
        yield path


# --------------------------------------------------------------------------
# check
# --------------------------------------------------------------------------


def build_check_run() -> CheckRun:
    run = CheckRun()

    cli = find_kicad_cli(required=False)
    if cli:
        run.ok(f"kicad-cli: {cli}")
    else:
        run.fail("kicad-cli not found in the KiCad 10 install locations or PATH")

    hygiene = load_hygiene()
    if hygiene is None:
        run.fail(f"audit hygiene checker missing: {AUDIT_HYGIENE.relative_to(REPO_ROOT).as_posix()}")
    else:
        audit_docs = sorted(DOCS_DIR.glob("*-audit.md"))
        if not audit_docs:
            run.warn("no docs/*-audit.md reports found")
        violations = 0
        for doc in audit_docs:
            rel = doc.relative_to(REPO_ROOT).as_posix()
            for violation in hygiene.check_audit_file(REPO_ROOT, rel):
                violations += 1
                run.fail(f"{rel}:{violation['line']} {violation['rule']} - {violation['message']}")
        if audit_docs and not violations:
            run.ok(f"audit-report hygiene clean ({len(audit_docs)} report(s))")

    for board in BOARDS.values():
        if not board.repo.is_dir():
            run.fail(f"{board.directory}: board directory missing")
            continue
        if not (board.repo / ".git").exists():
            run.warn(f"{board.directory}: not a git repository in this checkout")
        if not (REPO_ROOT / board.audit_doc).is_file():
            run.warn(f"{board.audit_doc}: audit report missing; run `pcb.py audit {board.key}`")

        status = git(board.repo, "status", "--porcelain", "--untracked-files=all")
        touched = []
        for line in status.splitlines():
            path_part = line[3:].split(" -> ")[-1].strip().strip('"')
            if path_part.endswith(KICAD_SOURCE_SUFFIXES):
                touched.append(path_part)
        if touched:
            preview = ", ".join(touched[:4])
            if len(touched) > 4:
                preview += f", +{len(touched) - 4} more"
            run.warn(f"{board.directory}: {len(touched)} KiCad source file(s) changed in working tree ({preview})")
        else:
            run.ok(f"{board.directory}: KiCad sources clean in git")

        report = board.drc_report
        if report.is_file():
            sources = [p.stat().st_mtime for p in iter_files(board.repo) if p.suffix in (".kicad_sch", ".kicad_pcb")]
            if sources and max(sources) > report.stat().st_mtime + 1:
                run.warn(f"{report.name} is older than the board sources; re-run `pcb.py audit {board.key}`")
        else:
            run.warn(f"{report.relative_to(REPO_ROOT).as_posix()}: no DRC report yet")

    duplicates = [p for p in iter_files(REPO_ROOT) if " (1)." in p.name]
    if duplicates:
        preview = ", ".join(p.relative_to(REPO_ROOT).as_posix() for p in duplicates[:3])
        if len(duplicates) > 3:
            preview += f", +{len(duplicates) - 3} more"
        run.warn(f"{len(duplicates)} stale '* (1).*' duplicate(s); delete them instead of editing them ({preview})")
    else:
        run.ok("no stale '* (1).*' duplicates")

    return run


def cmd_check(args: argparse.Namespace) -> int:
    run = build_check_run()
    run.render()
    print(f"\n[check] {run.summary()}")
    if run.failed:
        return 1
    if getattr(args, "strict", False) and any(level == "WARN" for level, _ in run.findings):
        print("[check] --strict: warnings treated as failures")
        return 1
    return 0


# --------------------------------------------------------------------------
# audit
# --------------------------------------------------------------------------


BASELINE_PATTERNS = {
    "date": re.compile(r"\*\*Audit Date\*\*:\s*([0-9]{4}-[0-9]{2}-[0-9]{2})"),
    "commit": re.compile(r"`([0-9a-f]{7,40})`"),
    "erc": re.compile(r"Schematic ERC.{0,40}?\*\*(\d+)\s+Errors?\*\*,\s*\*\*(\d+)\s+Warnings?\*\*"),
    "drc": re.compile(r"Layout DRC.{0,60}?\*\*(\d+)\s+Errors?\*\*,\s*\*\*(\d+)\s+Warnings?\*\*"),
    "unconnected": re.compile(r"(\d+)\s+Unconnected"),
}


def parse_baseline(doc: Path) -> dict[str, str] | None:
    if not doc.is_file():
        return None
    text = doc.read_text(encoding="utf-8", errors="replace")
    found: dict[str, str] = {}

    if match := BASELINE_PATTERNS["date"].search(text):
        found["date"] = match.group(1)
    if match := BASELINE_PATTERNS["commit"].search(text):
        found["commit"] = match.group(1)
    if match := BASELINE_PATTERNS["erc"].search(text):
        found["erc"] = f"{match.group(1)}E/{match.group(2)}W"
    if match := BASELINE_PATTERNS["drc"].search(text):
        found["drc"] = f"{match.group(1)}E/{match.group(2)}W"
    if match := BASELINE_PATTERNS["unconnected"].search(text):
        found["unconnected"] = match.group(1)
    return found


def print_baseline(board: Board) -> None:
    doc = REPO_ROOT / board.audit_doc
    baseline = parse_baseline(doc)
    print(f"\n== BASELINE {board.directory} ({board.audit_doc}) ==")
    if not baseline:
        print("   no previous report parsed; treating this as a first-principles audit")
    else:
        parts = []
        for key in ("date", "commit", "erc", "drc", "unconnected"):
            if key in baseline:
                label = {"date": "date", "commit": "commit", "erc": "ERC", "drc": "DRC", "unconnected": "unconnected"}[key]
                parts.append(f"{label} {baseline[key]}")
        print("   " + " | ".join(parts))
    print(f"   audit_board.py will overwrite {board.erc_report.name}, {board.drc_report.name}, " f"bom{board.suffix}.csv")


def read_report_counts(board: Board) -> dict[str, int] | None:
    if not (board.erc_report.is_file() and board.drc_report.is_file()):
        return None
    try:
        erc = json.loads(board.erc_report.read_text(encoding="utf-8", errors="replace"))
        drc = json.loads(board.drc_report.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    erc_violations = [v for sheet in erc.get("sheets", []) for v in sheet.get("violations", [])]
    unconnected = drc.get("unconnected_items", 0)
    return {
        "erc_errors": sum(1 for v in erc_violations if v.get("severity") == "error"),
        "erc_warnings": sum(1 for v in erc_violations if v.get("severity") == "warning"),
        "drc_errors": sum(1 for v in drc.get("violations", []) if v.get("severity") == "error"),
        "drc_warnings": sum(1 for v in drc.get("violations", []) if v.get("severity") == "warning"),
        "unconnected": len(unconnected) if isinstance(unconnected, list) else int(unconnected or 0),
    }


def print_report_counts(board: Board) -> None:
    counts = read_report_counts(board)
    if counts is None:
        print(f"\n[{board.key}] no ERC/DRC reports produced")
        return
    print(
        f"\n[{board.key}] ERC {counts['erc_errors']}E/{counts['erc_warnings']}W | "
        f"DRC {counts['drc_errors']}E/{counts['drc_warnings']}W | "
        f"{counts['unconnected']} unconnected"
    )


def cmd_audit(args: argparse.Namespace) -> int:
    if not args.no_check:
        preflight = build_check_run()
        if preflight.failed:
            preflight.render()
            print("\n[abort] guardrail check failed; fix the FAIL items (or pass --no-check)")
            return 1

    for key in args.boards:
        board = BOARDS[key]
        print_baseline(board)

        command = [
            sys.executable,
            str(AUDIT_BOARD),
            board.directory,
            "--mode",
            args.mode,
            "--out-dir",
            "docs",
        ]
        if board.suffix:
            command.append(f"--suffix={board.suffix}")
        if args.peer and board.peer:
            command.extend(["--peer", BOARDS[board.peer].directory])
        if args.render:
            command.append("--render")
        if args.pull:
            command.append("--pull")
        if args.digikey_bom:
            command.extend(["--digikey-bom", str(args.digikey_bom)])

        print(f"\n[audit] {' '.join(command[1:])}\n")
        result = subprocess.run(command, cwd=REPO_ROOT)
        if result.returncode != 0:
            print(f"\n[audit] audit_board.py exited {result.returncode} for {key}; stopping")
            return result.returncode
        print_report_counts(board)

    print(
        "\n[next] Update docs/<board>-audit.md with open, actionable items only, then run "
        "`python .agents/pcb.py check` and `python .agents/pcb.py test`."
    )
    return 0


# --------------------------------------------------------------------------
# edit
# --------------------------------------------------------------------------


def board_pcb(board: Board) -> Path:
    candidates = [p for p in sorted(board.repo.glob("*.kicad_pcb")) if " (1)." not in p.name]
    if not candidates:
        raise SystemExit(f"ERROR: no *.kicad_pcb found in {board.directory}")
    return candidates[0]


def resolve_target(verb: str, extras: list[str]) -> list[str]:
    """Translate a board key into the positional path the helper expects."""
    if verb in NO_ARG_VERBS:
        if extras and extras[0] in BOARDS:
            raise SystemExit(f"ERROR: '{verb}' operates on the live KiCad GUI (omit board key '{extras[0]}').")
        return extras
    if verb in PCB_ARG_VERBS:
        if extras and extras[0] in BOARDS:
            extras[0] = str(board_pcb(BOARDS[extras[0]]))
        elif not extras or extras[0].startswith("-"):
            extras.insert(0, str(board_pcb(BOARDS["float"])))
    elif verb in BOARD_DIR_VERBS:
        if extras and extras[0] in BOARDS:
            extras[0] = str(BOARDS[extras[0]].repo)
        elif not extras or extras[0].startswith("-"):
            extras.insert(0, str(BOARDS["float"].repo))
    return extras


def backup_pcb(pcb: Path) -> Path | None:
    if not pcb.is_file():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    import datetime as _dt

    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    base = pcb.name.removesuffix(".kicad_pcb")
    target = BACKUP_DIR / f"{base}-{stamp}.kicad_pcb"
    shutil.copy2(pcb, target)
    return target


def _run_fast_verify(pcb_path: Path) -> int:
    import tempfile
    import time

    t0 = time.perf_counter()
    kicad_cli = find_kicad_cli()
    if kicad_cli is None:
        print("ERROR: kicad-cli.exe not found")
        return 1
    sys.path.insert(0, str(AUDIT_DIR))
    import layout_checks

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        out_json = Path(tf.name)
    try:
        subprocess.run(
            [kicad_cli, "pcb", "drc", "--format", "json", "--output", str(out_json), str(pcb_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        drc = json.loads(out_json.read_text(encoding="utf-8"))
    finally:
        out_json.unlink(missing_ok=True)

    errs = sum(1 for v in drc.get("violations", []) if v.get("severity") == "error")
    warns = sum(1 for v in drc.get("violations", []) if v.get("severity") != "error")
    unconn = len(drc.get("unconnected_items", []))
    lq = layout_checks.audit_layout_quality(pcb_path)
    dt = time.perf_counter() - t0
    print(f"[verify] {pcb_path.name} ({dt:.1f}s)")
    print(f"  DRC     : {errs}E/{warns}W | Unconnected={unconn}")
    print(f"  Geometry: {layout_checks.format_geometry_summary(lq)}")
    return 0


def _run_post_edit_check(pcb_path: Path) -> None:
    if not pcb_path.is_file():
        return
    if str(AUDIT_DIR) not in sys.path:
        sys.path.insert(0, str(AUDIT_DIR))
    import layout_checks

    lq = layout_checks.audit_layout_quality(pcb_path)
    print(f"[post-edit] {layout_checks.format_geometry_summary(lq)}")
    for item in lq.get("padless_pour_artifacts", [])[:5]:
        print(f"  * WARN padless pour artifact: {item['net']} on {item['layers']} @ ({item['x']},{item['y']}) segs={item['segments']} vias={item['vias']}")
    for item in lq.get("overlapping_blob_traces", [])[:5]:
        print(f"  * WARN {item['kind']}: {item['net']} on {item['layer']} @ ({item['x']},{item['y']})")


def cmd_edit(args: argparse.Namespace) -> int:
    verb = args.verb
    extras = list(args.rest)
    apply = "--apply" in extras
    backup = "--backup" in extras
    skip_verify = "--no-verify" in extras
    extras = [item for item in extras if item not in ("--apply", "--backup", "--no-verify")]

    extras = resolve_target(verb, extras)

    if verb == "verify":
        return _run_fast_verify(Path(extras[0]))

    if verb in IPC_VERBS:
        base = [sys.executable, str(IPC_HELPERS), verb]
    elif verb == "sync-netlist":
        base = [sys.executable, str(SYNC_NETLIST)]
    else:
        base = [sys.executable, str(REFILL_ZONES)]
    command = [*base, *extras]

    is_mutating = verb in MUTATING_VERBS and not (verb == "sync-netlist" and "--dry-run" in extras)
    pcb_target: Path | None = None
    if verb in PCB_ARG_VERBS and extras:
        cand = Path(extras[0])
        if cand.suffix == ".kicad_pcb":
            pcb_target = cand

    if is_mutating and not any(item in extras for item in ("-h", "--help")):
        preflight = build_check_run()
        if preflight.failed:
            preflight.render()
            print(f"\n[abort] guardrail check failed; refusing to run mutating verb '{verb}'")
            return 1
        if not apply:
            print(f"[plan] {' '.join(command[1:])}")
            print("[plan] mutating verb: re-run with --apply to execute")
            if not backup:
                print("[plan] add --backup to snapshot the board before writing")
            return 0
        if backup:
            pcb = pcb_target if pcb_target is not None else Path(resolve_target("drc", ["float"])[0])
            snapshot = backup_pcb(pcb)
            if snapshot:
                print(f"[backup] {snapshot.relative_to(REPO_ROOT).as_posix()}")

    result = subprocess.run(command, cwd=REPO_ROOT)
    if result.returncode == 0 and is_mutating and apply and pcb_target is not None and not skip_verify:
        _run_post_edit_check(pcb_target)
    return result.returncode


# --------------------------------------------------------------------------
# export
# --------------------------------------------------------------------------


def cmd_export(args: argparse.Namespace) -> int:
    for key in args.boards:
        board = BOARDS[key]
        counts = read_report_counts(board)
        if counts is None:
            print(f"[refuse] {key}: no ERC/DRC reports; run `pcb.py audit {key}` first")
            return 1
        if counts["drc_errors"] or counts["unconnected"]:
            print(
                f"[refuse] {key}: DRC has {counts['drc_errors']} error(s) and "
                f"{counts['unconnected']} unconnected item(s); fix them before exporting"
            )
            return 1
        out_dir = Path(args.out_dir) if args.out_dir else DOCS_DIR / "jlcpcb" / key
        command = [sys.executable, str(EXPORT_JLCPCB), board.directory, "--out-dir", str(out_dir)]
        print(f"[export] {' '.join(command[1:])}")
        result = subprocess.run(command, cwd=REPO_ROOT)
        if result.returncode != 0:
            return result.returncode
    return 0


# --------------------------------------------------------------------------
# clean
# --------------------------------------------------------------------------


def find_clean_targets(root: Path = REPO_ROOT) -> list[Path]:
    targets = [p for p in iter_files(root) if " (1)." in p.name]
    for b in BOARDS.values():
        b_dir = root / b.directory
        if b_dir.is_dir():
            for name in ("temp-freerouting.dsn", "temp-freerouting.ses"):
                cand = b_dir / name
                if cand.is_file():
                    targets.append(cand)
    return sorted(set(targets))


def cmd_clean(args: argparse.Namespace) -> int:
    targets = find_clean_targets(REPO_ROOT)
    if not targets:
        print("[clean] workspace already clean (0 stale duplicates or temp freerouting files)")
        return 0
    if not args.apply:
        for p in targets:
            print(f"[plan] remove {p.relative_to(REPO_ROOT).as_posix()}")
        print(f"[plan] {len(targets)} file(s); re-run with --apply to delete")
        return 0
    for p in targets:
        p.unlink(missing_ok=True)
    print(f"[clean] removed {len(targets)} stale/temp file(s)")
    return 0


# --------------------------------------------------------------------------
# test
# --------------------------------------------------------------------------


def cmd_test(args: argparse.Namespace) -> int:
    command = [sys.executable, str(AUDIT_SUITE), *args.rest]
    if not any(item in ("-v", "--verbose") for item in args.rest):
        command.append("-v")
    print(f"[test] {' '.join(command[1:])}")
    return subprocess.run(command, cwd=REPO_ROOT).returncode


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def add_board_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "boards",
        nargs="*",
        choices=[*BOARDS],
        default=[*BOARDS],
        help="Board key(s) to operate on (default: both)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pcb.py",
        description="Harness-agnostic entrypoint for the X19 Float audit and PCB workflows.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="Run the guardrails (no harness hooks required)")
    check.add_argument("--strict", action="store_true", help="Treat warnings as failures")
    check.set_defaults(func=cmd_check)

    audit = sub.add_parser("audit", help="Baseline the previous report, then run audit_board.py")
    add_board_arguments(audit)
    audit.add_argument("--mode", choices=["full", "diff"], default="full")
    audit.add_argument("--render", action="store_true", help="Render top/bottom 3D PNGs")
    audit.add_argument("--pull", action="store_true", help="git pull each board first")
    audit.add_argument("--digikey-bom", type=Path, default=None, help="Optional DigiKey cart CSV")
    audit.add_argument("--no-peer", dest="peer", action="store_false", help="Skip cross-board checks")
    audit.add_argument("--no-check", action="store_true", help="Skip the preflight guardrails")
    audit.set_defaults(func=cmd_audit, peer=True)

    edit = sub.add_parser("edit", help="Guarded wrapper around the live KiCad IPC helpers")
    edit.add_argument("verb", choices=[*IPC_VERBS, "refill", "verify", "sync-netlist"])
    edit.add_argument("rest", nargs=argparse.REMAINDER, help="Arguments forwarded to the helper (--apply/--backup stripped)")
    edit.set_defaults(func=cmd_edit)

    clean = sub.add_parser("clean", help="Remove stale '* (1).*' duplicates and temp-freerouting files")
    clean.add_argument("--apply", action="store_true", help="Actually delete the files (default: dry-run plan)")
    clean.set_defaults(func=cmd_clean)

    export = sub.add_parser("export", help="JLCPCB release export (refused while DRC is dirty)")
    add_board_arguments(export)
    export.add_argument("--out-dir", default=None, help="Output directory (default: docs/jlcpcb/<board>)")
    export.set_defaults(func=cmd_export)

    test = sub.add_parser("test", help="Run the audit regression wall")
    test.add_argument("rest", nargs=argparse.REMAINDER, help="Arguments forwarded to unittest")
    test.set_defaults(func=cmd_test)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
