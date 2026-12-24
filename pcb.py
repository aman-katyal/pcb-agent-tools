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
CLI_SUITE = AGENTS_DIR / "tests" / "test_pcb_cli.py"
API_SUITE = AGENTS_DIR / "tests" / "test_pcb_api.py"
EXPORT_JLCPCB = AUDIT_DIR / "export_jlcpcb.py"
REFILL_ZONES = AUDIT_DIR / "refill_zones.py"
SYNC_NETLIST = EDIT_DIR / "sync_netlist.py"
IPC_HELPERS = EDIT_DIR / "kicad_ipc_helpers.py"
PLACEMENT_TOOLS = EDIT_DIR / "placement_tools.py"
REPORT_TOOLS = AUDIT_DIR / "report_tools.py"
DATASHEET_TOOL = AUDIT_DIR / "datasheet_tool.py"
DIGIKEY_BOM = AUDIT_DIR / "verify_digikey_bom.py"
SCH_TOOLS = EDIT_DIR / "sch_tools.py"
AUDIT_HYGIENE = AGENTS_DIR / "hooks" / "audit_hygiene.py"
BACKUP_DIR = AGENTS_DIR / "state" / "backups"
KRT_DIR = Path.home() / "Documents" / "KiCad" / "10.0" / "3rdparty" / "plugins" / "KiCadRoutingTools"
KRT_CACHE_PATH = AGENTS_DIR / "state" / "krt-release-cache.json"
KRT_CACHE_TTL_S = 86400
KRT_GITHUB_REPO = "drandyhaas/KiCadRoutingTools"
KRT_REQUIRED_ROUTE_FLAGS = (
    "--fab-tier",
    "--escalation",
    "--no-fix-drc-settings",
    "--layers",
    "--track-width",
    "--force-reroute",
    "--power-nets",
    "--power-nets-widths",
    "--ordering",
    "--via-cost",
    "--via-size",
    "--via-drill",
    "--bus",
    "--length-match-group",
    "--length-match-tolerance",
    "--strict-sizes",
)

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
    "route-diff",
    "grid-route",
    "clean-dangling",
    "layout-check",
    "check-ref-plane",
    "check-power-drop",
    "add-zone",
    "add-power-pour",
    "add-bcu-gnd-pour",
    "add-gnd-stitch-vias",
    "add-ep-vias",
    "strip-fcu-gnd-pour",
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
    "inspect-silk",
    "inspect-zones",
    "edit-zone",
    "check-power-pads",
    "fanout-pads",
    "inspect-nets",
    "check-zone-islands",
    "render-closeups",
    "simplify-traces",
    "batch",
)
PLACEMENT_VERBS = (
    "inspect-board",
    "check-placement",
    "render-ratsnest",
    "score-rotation",
    "apply-placement",
    "diff-erc",
    "check-models",
    "fix-model-scales",
)
SCH_VERBS = (
    "sch-inspect",
    "sch-net",
    "check-parity",
    "sch-edit",
)
MODEL_FILE_VERBS = {"check-models", "fix-model-scales"}
MUTATING_VERBS = {
    "widen-nets",
    "route",
    "route-diff",
    "grid-route",
    "clean-dangling",
    "add-zone",
    "add-power-pour",
    "add-bcu-gnd-pour",
    "add-gnd-stitch-vias",
    "add-ep-vias",
    "strip-fcu-gnd-pour",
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
    "edit-zone",
    "fanout-pads",
    "add-footprint",
    "simplify-traces",
    "batch",
    "apply-placement",
    "fix-model-scales",
    "sch-edit",
}
PCB_ARG_VERBS = {
    "route",
    "route-diff",
    "grid-route",
    "check-ref-plane",
    "check-power-drop",
    "add-zone",
    "add-power-pour",
    "add-bcu-gnd-pour",
    "add-gnd-stitch-vias",
    "add-ep-vias",
    "strip-fcu-gnd-pour",
    "refill",
    "drc",
    "verify",
    "route-struggle",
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
    "inspect-silk",
    "inspect-zones",
    "edit-zone",
    "check-power-pads",
    "fanout-pads",
    "inspect-nets",
    "check-zone-islands",
    "check-parity",
    "render-closeups",
    "simplify-traces",
    "batch",
    "inspect-board",
    "check-placement",
    "render-ratsnest",
    "score-rotation",
    "apply-placement",
    "check-models",
    "fix-model-scales",
}
BOARD_DIR_VERBS = {"live-drc"}
NO_ARG_VERBS = {"status", "free-grid", "check-via-in-pad", "widen-nets", "clean-dangling", "reload"}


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


def _parse_semver(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", ver.lstrip("vV"))
    return tuple(int(n) for n in nums) if nums else (0,)


def _read_krt_cache(max_age_s: int = KRT_CACHE_TTL_S) -> dict | None:
    import time

    if not KRT_CACHE_PATH.is_file():
        return None
    try:
        data = json.loads(KRT_CACHE_PATH.read_text(encoding="utf-8"))
        if time.time() - float(data.get("checked_at", 0)) < max_age_s and data.get("version"):
            return data
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_krt_cache(tag_name: str, version: str) -> None:
    import time

    KRT_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"tag_name": tag_name, "version": version, "checked_at": time.time()}
    KRT_CACHE_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _fetch_krt_release(tag: str | None = None, timeout: int = 10) -> dict:
    import urllib.request

    if tag:
        norm_tag = tag if tag.startswith("v") else f"v{tag}"
        url = f"https://api.github.com/repos/{KRT_GITHUB_REPO}/releases/tags/{norm_tag}"
    else:
        url = f"https://api.github.com/repos/{KRT_GITHUB_REPO}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "x19-float-pcb.py"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _check_krt_version(run: CheckRun) -> None:
    ver_file = KRT_DIR / "VERSION"
    if not ver_file.is_file():
        run.warn(f"KiCadRoutingTools VERSION missing at {ver_file}; run `pcb.py update-router --apply`")
        return
    local_ver = ver_file.read_text(encoding="utf-8", errors="replace").strip().lstrip("vV")
    cached = _read_krt_cache()
    if cached is not None:
        latest_ver = str(cached["version"]).lstrip("vV")
    else:
        try:
            release = _fetch_krt_release(tag=None, timeout=5)
            tag_name = str(release.get("tag_name") or "").strip()
            latest_ver = tag_name.lstrip("vV")
            if not latest_ver:
                raise ValueError("missing tag_name in GitHub release response")
            _write_krt_cache(tag_name, latest_ver)
        except Exception as exc:
            run.warn(f"KiCadRoutingTools: {local_ver} (release check offline/failed: {exc})")
            return

    if _parse_semver(local_ver) < _parse_semver(latest_ver):
        run.warn(f"KiCadRoutingTools {local_ver} < {latest_ver}; run `pcb.py update-router --apply`")
    elif _parse_semver(local_ver) == _parse_semver(latest_ver):
        run.ok(f"KiCadRoutingTools: {local_ver} (latest)")
    else:
        run.ok(f"KiCadRoutingTools: {local_ver} (ahead of {latest_ver})")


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
            if hasattr(hygiene, "check_audit_summary_drift"):
                for drift in hygiene.check_audit_summary_drift(REPO_ROOT, rel):
                    run.warn(f"{rel}: {drift['rule']} - {drift['message']}")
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

    _check_krt_version(run)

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
    if verb == "layout-check":
        if extras and extras[0] in BOARDS:
            extras[0] = str(board_pcb(BOARDS[extras[0]]))
        return extras
    if verb in PCB_ARG_VERBS:
        suffixes = (".kicad_pcb", ".kicad_mod") if verb in MODEL_FILE_VERBS else (".kicad_pcb",)
        if extras and extras[0] in BOARDS:
            extras[0] = str(board_pcb(BOARDS[extras[0]]))
        elif not extras or (extras[0] not in ("-h", "--help") and not extras[0].endswith(suffixes)):
            extras.insert(0, str(board_pcb(BOARDS["float"])))
    elif verb in BOARD_DIR_VERBS:
        if extras and extras[0] in BOARDS:
            extras[0] = str(BOARDS[extras[0]].repo)
        elif not extras or (extras[0] not in ("-h", "--help") and not Path(extras[0]).is_dir()):
            extras.insert(0, str(BOARDS["float"].repo))
    return extras


def backup_pcb(pcb: Path) -> Path | None:
    if not pcb.is_file():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    import datetime as _dt

    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = pcb.suffix or ".kicad_pcb"
    base = pcb.name.removesuffix(suffix)
    target = BACKUP_DIR / f"{base}-{stamp}{suffix}"
    shutil.copy2(pcb, target)
    _prune_backups(base, keep=15, suffix=suffix)
    return target


def _prune_backups(base: str, keep: int = 15, suffix: str = ".kicad_pcb") -> int:
    if not BACKUP_DIR.is_dir():
        return 0
    files = sorted(
        BACKUP_DIR.glob(f"{base}-*{suffix}"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = 0
    for old in files[keep:]:
        old.unlink(missing_ok=True)
        removed += 1
    return removed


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
    trace_only = (lq.get("power_polygons") or {}).get("trace_only") or []
    if trace_only:
        print(f"  Polygons: trace-only power nets ({len(trace_only)}): {', '.join(trace_only[:8])}")
    for w in (lq.get("copper_balance") or {}).get("warnings") or []:
        print(f"  CuBal   : {w}")
    return 0


def _run_post_edit_check(pcb_path: Path) -> None:
    if not pcb_path.is_file():
        return
    if str(AUDIT_DIR) not in sys.path:
        sys.path.insert(0, str(AUDIT_DIR))
    import layout_checks

    lq = layout_checks.audit_layout_quality(pcb_path)
    print(f"[post-edit] {layout_checks.format_geometry_summary(lq)}")
    for item in lq.get("acute_angles", [])[:5]:
        print(f"  * WARN acute_angle: {item['net']} on {item['layer']} @ ({item['x']},{item['y']}) ({item['angle_deg']} deg)")
    for item in lq.get("right_angles", [])[:5]:
        print(f"  * WARN right_angle: {item['net']} on {item['layer']} @ ({item['x']},{item['y']})")
    for item in lq.get("non_octilinear", [])[:5]:
        print(f"  * WARN off_45: {item['net']} on {item['layer']} @ ({item['x']},{item['y']}) dev={item['dev_deg']} deg")
    for item in lq.get("padless_pour_artifacts", [])[:5]:
        print(f"  * WARN padless pour artifact: {item['net']} on {item['layers']} @ ({item['x']},{item['y']}) segs={item['segments']} vias={item['vias']}")
    for item in lq.get("overlapping_blob_traces", [])[:5]:
        print(f"  * WARN {item['kind']}: {item['net']} on {item['layer']} @ ({item['x']},{item['y']})")
    trace_only = (lq.get("power_polygons") or {}).get("trace_only") or []
    if trace_only:
        print(f"  * INFO trace_only_power ({len(trace_only)}): {', '.join(trace_only[:8])}")
    for w in (lq.get("copper_balance") or {}).get("warnings") or []:
        print(f"  * WARN copper_balance: {w}")


def detect_live_gui_pcb() -> Path | None:
    """Match the open KiCad GUI board filename to a configured project PCB, or None if unreachable."""
    try:
        from kipy import KiCad

        name = KiCad(timeout_ms=400).get_board().name
    except Exception:
        return None
    if not name:
        return None
    base = Path(name).name
    for board in BOARDS.values():
        cand = board_pcb(board)
        if cand.name == base:
            return cand
    return None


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
    if verb == "route-struggle":
        sys.path.insert(0, str(AUDIT_BOARD.parent))
        from layout_checks import compute_route_struggle, format_route_struggle

        rep = compute_route_struggle(Path(extras[0]))
        if "--json" in extras:
            print(json.dumps(rep, indent=2))
        else:
            print(format_route_struggle(rep))
        return 0

    if verb in IPC_VERBS:
        base = [sys.executable, str(IPC_HELPERS), verb]
    elif verb in PLACEMENT_VERBS:
        base = [sys.executable, str(PLACEMENT_TOOLS), verb]
    elif verb in SCH_VERBS:
        base = [sys.executable, str(SCH_TOOLS), verb]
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
            if verb == "sch-edit" and extras and Path(extras[0]).suffix == ".kicad_sch":
                target = Path(extras[0])
            else:
                target = pcb_target if pcb_target is not None else (detect_live_gui_pcb() or Path(resolve_target("drc", ["float"])[0]))
            snapshot = backup_pcb(target)
            if snapshot:
                print(f"[backup] {snapshot.relative_to(REPO_ROOT).as_posix()}")

    result = subprocess.run(command, cwd=REPO_ROOT)
    wrote_separate_out = verb in ("apply-placement", "fix-model-scales") and "--out" in extras
    if result.returncode == 0 and is_mutating and apply and pcb_target is not None and not skip_verify and not wrote_separate_out:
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
# update-router
# --------------------------------------------------------------------------


def _download_file(url: str, dst: Path, timeout: int = 60) -> None:
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "x19-float-pcb.py"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, dst.open("wb") as out:
        shutil.copyfileobj(resp, out)


def _smoke_test_krt(krt_dir: Path) -> tuple[bool, str]:
    kicad_cli = find_kicad_cli(required=False)
    if not kicad_cli:
        return False, "kicad-cli not found for KiCad bundled Python smoke-test"
    kicad_py = str(Path(kicad_cli).parent / "python.exe")
    rust_dir = str(krt_dir / "rust_router")
    imp_res = subprocess.run(
        [kicad_py, "-c", f"import sys; sys.path.insert(0, {rust_dir!r}); import grid_router"],
        capture_output=True,
        text=True,
    )
    if imp_res.returncode != 0:
        return False, f"grid_router import failed: {(imp_res.stderr or imp_res.stdout).strip()}"

    route_py = krt_dir / "py_router" / "route.py"
    help_res = subprocess.run(
        [kicad_py, str(route_py), "--help"],
        capture_output=True,
        text=True,
    )
    if help_res.returncode != 0:
        return False, f"route.py --help failed ({help_res.returncode}): {(help_res.stderr or help_res.stdout).strip()}"
    help_text = help_res.stdout or ""
    missing = [flag for flag in KRT_REQUIRED_ROUTE_FLAGS if flag not in help_text]
    if missing:
        return False, f"route.py --help missing required flag(s): {', '.join(missing)}"
    return True, ""


def _restore_krt_backup(backup_path: Path | None) -> None:
    if KRT_DIR.exists():
        shutil.rmtree(KRT_DIR, ignore_errors=True)
    if backup_path is not None and backup_path.exists():
        shutil.move(str(backup_path), str(KRT_DIR))


def cmd_update_router(args: argparse.Namespace) -> int:
    import datetime as _dt
    import tempfile
    import zipfile

    ver_file = KRT_DIR / "VERSION"
    old_ver = ver_file.read_text(encoding="utf-8", errors="replace").strip().lstrip("vV") if ver_file.is_file() else "none"
    try:
        release = _fetch_krt_release(tag=args.tag)
    except Exception as exc:
        print(f"[update-router] ERROR querying GitHub release: {exc}", file=sys.stderr)
        return 1

    tag_name = str(release.get("tag_name") or "").strip()
    new_ver = tag_name.lstrip("vV")
    if not new_ver:
        print("[update-router] ERROR: release metadata missing tag_name", file=sys.stderr)
        return 1

    if old_ver == new_ver and not args.force:
        print(f"[update-router] KiCadRoutingTools {old_ver} is already up to date ({tag_name})")
        _write_krt_cache(tag_name, new_ver)
        return 0

    if not args.apply:
        print(f"[plan] KiCadRoutingTools {old_ver} -> {new_ver} ({tag_name}) at {KRT_DIR}")
        print("[plan] re-run with --apply to stage, backup, swap, and smoke-test")
        return 0

    zip_url = release.get("zipball_url") or f"https://github.com/{KRT_GITHUB_REPO}/archive/refs/tags/{tag_name}.zip"
    pyd_url = None
    for asset in release.get("assets") or []:
        if asset.get("name") == "grid_router-windows-x86_64.pyd" and asset.get("browser_download_url"):
            pyd_url = str(asset["browser_download_url"])
            break

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        archive_path = tmp_dir / "krt.zip"
        try:
            _download_file(zip_url, archive_path)
            extract_dir = tmp_dir / "extracted"
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(extract_dir)
        except Exception as exc:
            print(f"[update-router] ERROR staging release archive: {exc}", file=sys.stderr)
            return 1

        route_candidates = list(extract_dir.rglob("py_router/route.py"))
        if not route_candidates:
            print("[update-router] ERROR: release archive missing py_router/route.py", file=sys.stderr)
            return 1
        staged_root = route_candidates[0].parents[1]
        (staged_root / "rust_router").mkdir(parents=True, exist_ok=True)
        dst_pyd = staged_root / "rust_router" / "grid_router.pyd"
        if pyd_url:
            try:
                _download_file(pyd_url, dst_pyd)
            except Exception as exc:
                print(f"[update-router] ERROR downloading {pyd_url}: {exc}", file=sys.stderr)
                return 1
        elif (staged_root / "build_router.py").is_file():
            res = subprocess.run([sys.executable, str(staged_root / "build_router.py"), "--tag", tag_name], cwd=staged_root)
            if res.returncode != 0 or not dst_pyd.is_file():
                print("[update-router] ERROR: failed to obtain rust_router/grid_router.pyd", file=sys.stderr)
                return 1
        else:
            print("[update-router] ERROR: no grid_router-windows-x86_64.pyd release asset found", file=sys.stderr)
            return 1

        if not (staged_root / "VERSION").is_file():
            (staged_root / "VERSION").write_text(new_ver + "\n", encoding="utf-8")

        backup_path: Path | None = None
        if KRT_DIR.exists():
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_path = BACKUP_DIR / f"KiCadRoutingTools-{old_ver}-{stamp}"
            try:
                shutil.move(str(KRT_DIR), str(backup_path))
            except PermissionError as exc:
                print(
                    f"[update-router] ERROR moving {KRT_DIR} (is KiCad GUI holding grid_router.pyd open?): {exc}",
                    file=sys.stderr,
                )
                return 1
        else:
            KRT_DIR.parent.mkdir(parents=True, exist_ok=True)

        try:
            shutil.move(str(staged_root), str(KRT_DIR))
        except Exception as exc:
            _restore_krt_backup(backup_path)
            print(f"[update-router] ERROR installing staged KiCadRoutingTools ({exc}); restored backup", file=sys.stderr)
            return 1

        ok, detail = _smoke_test_krt(KRT_DIR)
        if not ok:
            _restore_krt_backup(backup_path)
            print(f"[update-router] ERROR smoke-test failed ({detail}); rolled back to {old_ver}", file=sys.stderr)
            return 1

    _write_krt_cache(tag_name, new_ver)
    print(f"[update-router] updated KiCadRoutingTools {old_ver} -> {new_ver} (smoke-test OK)")
    return 0


# --------------------------------------------------------------------------
# test
# --------------------------------------------------------------------------


def cmd_test(args: argparse.Namespace) -> int:
    rest = list(args.rest)
    if not any(item in ("-v", "--verbose") for item in rest):
        rest.append("-v")
    if any(item.endswith(".py") for item in args.rest):
        suites = [Path(item) for item in args.rest if item.endswith(".py")]
        rest = [item for item in rest if not item.endswith(".py")]
    else:
        suites = [AUDIT_SUITE, CLI_SUITE, API_SUITE]
    rc = 0
    for suite in suites:
        command = [sys.executable, str(suite), *rest]
        print(f"[test] {' '.join(command[1:])}")
        res = subprocess.run(command, cwd=REPO_ROOT)
        if res.returncode != 0:
            rc = res.returncode
    return rc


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


def cmd_query(args: argparse.Namespace) -> int:
    kind = args.kind
    extras = list(args.rest)
    if extras and extras[0] in BOARDS:
        board = BOARDS[extras[0]]
        extras[0] = str(board.drc_report if kind == "drc" else board.erc_report)
    elif not extras or (extras[0] not in ("-h", "--help") and not extras[0].endswith(".json")):
        board = BOARDS["float"]
        extras.insert(0, str(board.drc_report if kind == "drc" else board.erc_report))
    return subprocess.run([sys.executable, str(REPORT_TOOLS), kind, *extras], cwd=REPO_ROOT).returncode


def cmd_datasheet(args: argparse.Namespace) -> int:
    return subprocess.run([sys.executable, str(DATASHEET_TOOL), *args.rest], cwd=REPO_ROOT).returncode


def cmd_run(args: argparse.Namespace) -> int:
    tools_dir = Path(__file__).resolve().parent
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    from pcb_api.runtime import detect_live_gui_pcb as _detect_live
    from pcb_api.runtime import find_kicad_python, has_kipy, resolve_board_key

    raw = list(args.run_args)
    if "--" in raw:
        split_at = raw.index("--")
        runner_argv, script_args = raw[:split_at], raw[split_at + 1 :]
    else:
        runner_argv, script_args = raw, []

    rp = argparse.ArgumentParser(prog="pcb.py run")
    rp.add_argument("script", help="Path to Python script (defines run(session) or uses injected session)")
    rp.add_argument("target", nargs="?", default=None, help="Board key (float|charger) or .kicad_pcb path")
    rp.add_argument("--backend", choices=["auto", "read", "kipy", "pcbnew"], default="auto")
    rp.add_argument("--apply", action="store_true", help="Allow mutations and commit changes")
    rp.add_argument("--no-backup", action="store_true", help="Skip automatic pre-edit backup when --apply is set")
    rp.add_argument("--refill", action="store_true", help="Refill copper zones (island_mode=unchanged) before commit")
    rp.add_argument("--drc", action="store_true", help="Run KiCad DRC summary after execution")
    rp.add_argument("--verify", action="store_true", help="Run DRC + geometry audit summary after execution")
    rp.add_argument("--json", dest="emit_json", action="store_true", help="Emit machine-readable JSON result")
    rargs = rp.parse_args(runner_argv)

    script = Path(rargs.script)
    if not script.is_absolute():
        script = (REPO_ROOT / script).resolve() if (REPO_ROOT / script).is_file() else script.resolve()
    if not script.is_file():
        print(f"ERROR: script not found: {rargs.script}", file=sys.stderr)
        return 1

    _, pcb_path = resolve_board_key(rargs.target)
    if not pcb_path.is_file():
        print(f"ERROR: PCB file not found: {pcb_path}", file=sys.stderr)
        return 1

    backend = rargs.backend
    if rargs.apply:
        preflight = build_check_run()
        if preflight.failed:
            preflight.render()
            print("\n[abort] guardrail check failed; refusing to run mutating script")
            return 1
        if not rargs.no_backup:
            snapshot = backup_pcb(pcb_path)
            if snapshot:
                print(f"[backup] {snapshot.relative_to(REPO_ROOT).as_posix()}")

    chosen_backend = backend
    if chosen_backend == "auto":
        if not rargs.apply:
            chosen_backend = "read"
        elif has_kipy() and (_detect_live() or Path("")).name == pcb_path.name:
            chosen_backend = "kipy"
        else:
            chosen_backend = "pcbnew"

    if chosen_backend == "pcbnew":
        py_exe = str(find_kicad_python(required=True))
    else:
        py_exe = sys.executable

    runner_py = tools_dir / "pcb_api" / "runner.py"
    cmd = [py_exe, str(runner_py), str(script), str(pcb_path), "--backend", chosen_backend]
    if rargs.apply:
        cmd.append("--apply")
    if rargs.refill:
        cmd.append("--refill")
    if rargs.drc:
        cmd.append("--drc")
    if rargs.verify:
        cmd.append("--verify")
    if rargs.emit_json:
        cmd.append("--json")
    if script_args:
        cmd.append("--")
        cmd.extend(script_args)

    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{tools_dir}{os.pathsep}{existing_pp}" if existing_pp else str(tools_dir)
    return subprocess.run(cmd, cwd=REPO_ROOT, env=env).returncode


def cmd_bom(args: argparse.Namespace) -> int:
    return subprocess.run([sys.executable, str(DIGIKEY_BOM), *args.rest], cwd=REPO_ROOT).returncode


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
    edit.add_argument("verb", choices=[*IPC_VERBS, *PLACEMENT_VERBS, *SCH_VERBS, "refill", "verify", "route-struggle", "sync-netlist"])
    edit.add_argument("rest", nargs=argparse.REMAINDER, help="Arguments forwarded to the helper (--apply/--backup stripped)")
    edit.set_defaults(func=cmd_edit)

    query = sub.add_parser("query", help="Filter existing DRC/ERC JSON reports without launching KiCad")
    query.add_argument("kind", choices=["drc", "erc"])
    query.add_argument("rest", nargs=argparse.REMAINDER)
    query.set_defaults(func=cmd_query)

    ds = sub.add_parser("datasheet", help="Fetch, inspect, extract (fitz/pypdf/pdftotext), or search datasheets")
    ds.add_argument("rest", nargs=argparse.REMAINDER)
    ds.set_defaults(func=cmd_datasheet)

    run_p = sub.add_parser("run", help="Run a custom Python script against a safe transactional BoardSession")
    run_p.add_argument("run_args", nargs=argparse.REMAINDER, help="<script.py> [float|charger|pcb] [flags] [-- script args]")
    run_p.set_defaults(func=cmd_run)

    bom = sub.add_parser("bom", help="Verify DigiKey CSV against KiCad BOM or combine multi-board BOM CSVs")
    bom.add_argument("rest", nargs=argparse.REMAINDER)
    bom.set_defaults(func=cmd_bom)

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

    upd = sub.add_parser("update-router", help="Update external KiCadRoutingTools plugin with smoke-test & rollback")
    upd.add_argument("--apply", action="store_true", help="Actually install the update (default: dry-run plan)")
    upd.add_argument("--tag", default=None, help="Optional release tag (e.g. v0.24.18; default: latest)")
    upd.add_argument("--force", action="store_true", help="Reinstall even if local VERSION already matches")
    upd.set_defaults(func=cmd_update_router)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
