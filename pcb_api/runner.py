#!/usr/bin/env python3
"""Transactional script runner invoked by `python .agents/pcb.py run`."""

from __future__ import annotations

import argparse
import importlib.util
import json
import runpy
import sys
import time
import traceback
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from pcb_api.board import load_board  # noqa: E402
from pcb_api.reports import audit_layout, run_drc  # noqa: E402


def _load_script_module(script_path: Path):
    spec = importlib.util.spec_from_file_location("pcb_api_user_script", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load script: {script_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _defines_run_func(script_path: Path) -> bool:
    import ast

    tree = ast.parse(script_path.read_text(encoding="utf-8"), filename=str(script_path))
    return any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run" for node in tree.body)


def execute_script(
    script_path: Path,
    pcb_path: Path,
    *,
    backend: str = "auto",
    apply: bool = False,
    refill: bool = False,
    drc: bool = False,
    verify: bool = False,
    emit_json: bool = False,
    script_args: list[str] | None = None,
) -> int:
    t0 = time.perf_counter()
    session = load_board(pcb_path, backend=backend, apply=apply)
    orig_argv = sys.argv
    sys.argv = [str(script_path), *(script_args or [])]
    result: Any = None
    saved = False

    try:
        if _defines_run_func(script_path):
            mod = _load_script_module(script_path)
            result = mod.run(session)
        else:
            runpy.run_path(
                str(script_path),
                init_globals={"session": session, "PCB_PATH": pcb_path},
                run_name="__main__",
            )

        if apply and session.dirty:
            if refill:
                zcount = session.refill_zones(island_mode="unchanged")
                if not emit_json:
                    print(f"[runner] refilled {zcount} zone(s) (island_mode=unchanged)")
            session.commit(f"pcb.py run {script_path.name}")
            saved = True
        elif apply and refill:
            session.refill_zones(island_mode="unchanged")
            session.commit(f"pcb.py run {script_path.name} --refill")
            saved = True
        else:
            session.rollback()
    except Exception:
        session.rollback()
        traceback.print_exc(file=sys.stderr)
        return 1
    finally:
        sys.argv = orig_argv

    verify_summary: dict[str, Any] = {}
    if drc or verify:
        rep = run_drc(pcb_path)
        verify_summary["drc"] = rep.summary()
        if not emit_json:
            print(f"[verify] DRC: {rep.summary()}")
    if verify:
        from layout_checks import format_geometry_summary

        lq = audit_layout(pcb_path)
        verify_summary["geometry"] = format_geometry_summary(lq)
        if not emit_json:
            print(f"[verify] Geometry: {verify_summary['geometry']}")

    elapsed = time.perf_counter() - t0
    if emit_json:
        print(
            json.dumps(
                {
                    "script": str(script_path),
                    "pcb": str(pcb_path),
                    "backend": session.backend.name,
                    "apply": apply,
                    "dirty": session.dirty,
                    "saved": saved,
                    "elapsed_s": round(elapsed, 3),
                    "verify": verify_summary,
                    "result": result,
                },
                indent=2,
                default=str,
            )
        )
    else:
        state = "saved" if saved else ("dry-run" if not apply else "no-changes")
        print(f"[runner] backend={session.backend.name} state={state} elapsed={elapsed:.2f}s")
    return 0


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw:
        split_at = raw.index("--")
        runner_argv, extra = raw[:split_at], raw[split_at + 1 :]
    else:
        runner_argv, extra = raw, []

    parser = argparse.ArgumentParser(description="Execute a custom script with a transactional BoardSession.")
    parser.add_argument("script", type=Path)
    parser.add_argument("pcb", type=Path)
    parser.add_argument("--backend", choices=["auto", "read", "kipy", "pcbnew"], default="auto")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--refill", action="store_true")
    parser.add_argument("--drc", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--json", dest="emit_json", action="store_true")
    args = parser.parse_args(runner_argv)

    return execute_script(
        args.script.resolve(),
        args.pcb.resolve(),
        backend=args.backend,
        apply=args.apply,
        refill=args.refill,
        drc=args.drc,
        verify=args.verify,
        emit_json=args.emit_json,
        script_args=extra,
    )


if __name__ == "__main__":
    raise SystemExit(main())
