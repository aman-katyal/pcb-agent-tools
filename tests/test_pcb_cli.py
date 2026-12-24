#!/usr/bin/env python3
"""Tests for the harness-agnostic workflow entrypoint (.agents/pcb.py)."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

AGENTS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = AGENTS_DIR.parent
sys.path.insert(0, str(AGENTS_DIR))
sys.path.insert(0, str(AGENTS_DIR / "skills" / "editing-kicad-pcb" / "scripts"))

import kicad_ipc_helpers  # noqa: E402
import pcb  # noqa: E402
import placement_tools  # noqa: E402


def run_cli(func, namespace: argparse.Namespace) -> tuple[int, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = func(namespace)
    return code, buffer.getvalue()


class BaselineParserTests(unittest.TestCase):
    def test_parses_repository_reports(self) -> None:
        baseline = pcb.parse_baseline(REPO_ROOT / pcb.BOARDS["float"].audit_doc)
        self.assertIsNotNone(baseline)
        assert baseline is not None
        self.assertRegex(baseline["erc"], r"^\d+E/\d+W$")
        self.assertRegex(baseline["drc"], r"^\d+E/\d+W$")
        self.assertIn("unconnected", baseline)

    def test_parses_counts_from_synthetic_report(self) -> None:
        text = (
            "# PCB Audit Report: Demo\n\n"
            "**Audit Date**: 2026-01-02\n"
            "**Project**: demo (`abc1234`)\n\n"
            "* **Schematic ERC**: **1 Errors**, **2 Warnings** (`x`)\n"
            "* **Layout DRC**: **3 Errors**, **4 Warnings**, **5 Unconnected Items**\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "demo-audit.md"
            doc.write_text(text, encoding="utf-8")
            baseline = pcb.parse_baseline(doc)
        self.assertEqual(baseline["erc"], "1E/2W")
        self.assertEqual(baseline["drc"], "3E/4W")
        self.assertEqual(baseline["unconnected"], "5")
        self.assertEqual(baseline["commit"], "abc1234")

    def test_missing_report_returns_none(self) -> None:
        self.assertIsNone(pcb.parse_baseline(Path(tempfile.gettempdir()) / "no-such-audit.md"))


class HygieneTests(unittest.TestCase):
    def test_flags_local_paths_in_audit_reports(self) -> None:
        hygiene = pcb.load_hygiene()
        self.assertIsNotNone(hygiene)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            report = root / "docs" / "demo-audit.md"
            report.write_text(
                "render at C:\\Users\\someone\\render.png\n"
                "[link](file:///tmp/x.png)\n"
                "![local](renders/top.png)\n",
                encoding="utf-8",
            )
            violations = hygiene.check_audit_file(root, "docs/demo-audit.md")
        rules = {violation["rule"] for violation in violations}
        self.assertEqual(rules, {"NO_LOCAL_PATH", "NO_FILE_URI", "NO_LOCAL_IMAGE"})

    def test_ignores_non_audit_documents(self) -> None:
        hygiene = pcb.load_hygiene()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "lessons.md").write_text("C:\\local\\path\n", encoding="utf-8")
            violations = hygiene.check_audit_file(root, "docs/lessons.md")
        self.assertEqual(violations, [])


class TargetResolutionTests(unittest.TestCase):
    def test_board_key_becomes_pcb_path(self) -> None:
        extras = pcb.resolve_target("route", ["charger", "--nets", "GND"])
        self.assertTrue(extras[0].endswith("board-template.kicad_pcb"))

    def test_missing_target_defaults_to_float_board(self) -> None:
        extras = pcb.resolve_target("add-zone", ["--net", "GND", "--x0", "1"])
        self.assertTrue(extras[0].endswith("X19-Float-Board.kicad_pcb"))

    def test_verify_and_sync_netlist_resolve_pcb(self) -> None:
        self.assertTrue(pcb.resolve_target("verify", ["float"])[0].endswith("X19-Float-Board.kicad_pcb"))
        self.assertTrue(pcb.resolve_target("sync-netlist", ["float"])[0].endswith("X19-Float-Board.kicad_pcb"))

    def test_check_zone_islands_is_read_only_and_resolves_pcb(self) -> None:
        self.assertIn("check-zone-islands", pcb.IPC_VERBS)
        self.assertIn("check-zone-islands", pcb.PCB_ARG_VERBS)
        self.assertNotIn("check-zone-islands", pcb.MUTATING_VERBS)
        self.assertTrue(pcb.resolve_target("check-zone-islands", ["float"])[0].endswith("X19-Float-Board.kicad_pcb"))

    def test_no_arg_verb_rejects_board_key(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            pcb.resolve_target("clean-dangling", ["float"])
        self.assertIn("omit board key", str(ctx.exception))


class CleanCommandTests(unittest.TestCase):
    def test_clean_dry_run_and_apply_on_temp_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "X19-Float-Board").mkdir()
            dup = root / "docs" / "drc-report (1).json"
            dsn = root / "X19-Float-Board" / "temp-freerouting.dsn"
            dup.write_text("{}", encoding="utf-8")
            dsn.write_text("(pcb)", encoding="utf-8")
            with mock.patch.object(pcb, "REPO_ROOT", root):
                code, out = run_cli(pcb.cmd_clean, argparse.Namespace(apply=False))
                self.assertEqual(code, 0)
                self.assertIn("[plan] remove", out)
                self.assertTrue(dup.exists() and dsn.exists())
                code2, out2 = run_cli(pcb.cmd_clean, argparse.Namespace(apply=True))
                self.assertEqual(code2, 0)
                self.assertIn("removed 2", out2)
                self.assertFalse(dup.exists() or dsn.exists())

    def test_live_drc_takes_board_directory(self) -> None:
        extras = pcb.resolve_target("live-drc", ["charger"])
        self.assertTrue(extras[0].endswith("X-19-Float-Battery-Charging-Board"))

    def test_drc_takes_pcb_path(self) -> None:
        extras = pcb.resolve_target("drc", ["charger", "--fail-on-error"])
        self.assertTrue(extras[0].endswith("board-template.kicad_pcb"))
        self.assertIn("--fail-on-error", extras)


class AuditCommandTests(unittest.TestCase):
    def _namespace(self, **overrides) -> argparse.Namespace:
        base = dict(
            boards=["charger"],
            mode="diff",
            render=False,
            pull=False,
            digikey_bom=None,
            peer=True,
            no_check=True,
        )
        base.update(overrides)
        return argparse.Namespace(**base)

    def test_charger_uses_suffix_and_peer(self) -> None:
        with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
            code, output = run_cli(pcb.cmd_audit, self._namespace())
        self.assertEqual(code, 0)
        command = runner.call_args.args[0]
        self.assertIn("--suffix=-charger", command)
        self.assertIn("--peer", command)
        self.assertIn("X19-Float-Board", command)
        self.assertIn("BASELINE", output)

    def test_peer_can_be_disabled(self) -> None:
        with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
            run_cli(pcb.cmd_audit, self._namespace(peer=False))
        self.assertNotIn("--peer", runner.call_args.args[0])

    def test_failure_stops_the_run(self) -> None:
        with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=3)):
            code, _ = run_cli(pcb.cmd_audit, self._namespace())
        self.assertEqual(code, 3)


class EditGuardTests(unittest.TestCase):
    def test_mutating_verb_without_apply_is_planned_only(self) -> None:
        namespace = argparse.Namespace(verb="route", rest=["--nets", "GND"])
        with mock.patch.object(pcb, "git", return_value=""):
            with mock.patch.object(pcb.subprocess, "run") as runner:
                code, output = run_cli(pcb.cmd_edit, namespace)
        self.assertEqual(code, 0)
        runner.assert_not_called()
        self.assertIn("[plan]", output)
        self.assertIn("--apply", output)

    def test_read_only_verb_runs_without_apply(self) -> None:
        namespace = argparse.Namespace(verb="status", rest=[])
        with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
            code, _ = run_cli(pcb.cmd_edit, namespace)
        self.assertEqual(code, 0)
        runner.assert_called_once()

    def test_drc_and_reload_are_read_only(self) -> None:
        for verb in ("drc", "reload"):
            namespace = argparse.Namespace(verb=verb, rest=[])
            with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
                code, _ = run_cli(pcb.cmd_edit, namespace)
            self.assertEqual(code, 0, verb)
            runner.assert_called_once()

    def test_inspect_verbs_are_read_only_and_resolve_board(self) -> None:
        for verb, rest in (("inspect-fp", ["float", "--refs", "J5"]), ("inspect-nets", ["float", "--nets", "GND"])):
            namespace = argparse.Namespace(verb=verb, rest=rest)
            with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
                code, _ = run_cli(pcb.cmd_edit, namespace)
            self.assertEqual(code, 0, verb)
            forwarded = runner.call_args.args[0]
            self.assertIn(verb, forwarded)
            self.assertTrue(any(arg.endswith("X19-Float-Board.kicad_pcb") for arg in forwarded))

    def test_apply_flag_is_stripped_before_forwarding(self) -> None:
        namespace = argparse.Namespace(verb="widen-nets", rest=["--nets", "GND", "--width-mm", "0.6", "--apply"])
        with mock.patch.object(pcb, "git", return_value=""):
            with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
                code, _ = run_cli(pcb.cmd_edit, namespace)
        self.assertEqual(code, 0)
        forwarded = runner.call_args.args[0]
        self.assertNotIn("--apply", forwarded)
        self.assertIn("widen-nets", forwarded)

    def test_help_is_forwarded_instead_of_planned(self) -> None:
        namespace = argparse.Namespace(verb="route", rest=["--help"])
        with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
            code, output = run_cli(pcb.cmd_edit, namespace)
        self.assertEqual(code, 0)
        runner.assert_called_once()
        self.assertIn("--help", runner.call_args.args[0])
        self.assertNotIn("[plan]", output)

    def test_new_headless_verbs_resolve_board_and_require_apply(self) -> None:
        cases = [
            ("swap-footprint", ["float", "--ref", "R1", "--lib", "Resistor_SMD.pretty", "--fp", "R_0603_1608Metric"]),
            ("remove-component", ["float", "--refs", "U6"]),
            ("add-silk", ["float", "--text", "+", "--x", "180.75", "--y", "126.35"]),
            ("edit-refdes", ["float", "--ref", "U3", "--x", "158.25", "--y", "121.50"]),
            ("move-fp", ["float", "--ref", "C20", "--x", "121.65", "--y", "73.40"]),
            ("prune-dangling", ["float"]),
            ("prune-padless", ["float"]),
            ("add-teardrops", ["float"]),
            ("set-track-width", ["float", "--net", "GND", "--to-width", "0.4"]),
            ("edit-track", ["float", "--net", "GND"]),
            ("grid-route", ["float", "--net", "GND", "--from", "10", "10", "--to", "20", "20"]),
            ("add-footprint", ["float", "--ref", "FID1", "--lib", "Fiducial.pretty", "--fp", "Fiducial_1mm_Mask2mm", "--x", "118", "--y", "75"]),
        ]
        for verb, rest in cases:
            namespace = argparse.Namespace(verb=verb, rest=rest)
            with mock.patch.object(pcb, "git", return_value=""):
                with mock.patch.object(pcb.subprocess, "run") as runner:
                    code, output = run_cli(pcb.cmd_edit, namespace)
            self.assertEqual(code, 0, verb)
            runner.assert_not_called()
            self.assertIn("[plan]", output)
            self.assertIn("X19-Float-Board.kicad_pcb", output)

    def test_post_edit_check_runs_after_apply_and_respects_no_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            board = Path(tmp) / "tmp.kicad_pcb"
            board.write_text('(kicad_pcb (version 20241229)\n\t(segment (start 0 0) (end 5 0) (width 0.2) (layer "F.Cu") (net "GND"))\n\t(via (at 0 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "GND"))\n\t(zone (net "GND") (layer "In1.Cu") (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 10 0) (xy 10 10) (xy 0 10))))\n)\n', encoding="utf-8")
            clean_check = mock.Mock(failed=False)
            ns_verify = argparse.Namespace(verb="move-fp", rest=[str(board), "--ref", "R1", "--x", "1", "--y", "2", "--apply"])
            with mock.patch.object(pcb, "build_check_run", return_value=clean_check):
                with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)):
                    code, out = run_cli(pcb.cmd_edit, ns_verify)
            self.assertEqual(code, 0)
            self.assertIn("[post-edit]", out)
            self.assertIn("PadlessStubs=1", out)

            ns_skip = argparse.Namespace(verb="move-fp", rest=[str(board), "--ref", "R1", "--x", "1", "--y", "2", "--apply", "--no-verify"])
            with mock.patch.object(pcb, "build_check_run", return_value=clean_check):
                with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)):
                    code2, out2 = run_cli(pcb.cmd_edit, ns_skip)
            self.assertEqual(code2, 0)
            self.assertNotIn("[post-edit]", out2)


class BackupTests(unittest.TestCase):
    def test_backup_keeps_kicad_pcb_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board = root / "X19-Float-Board.kicad_pcb"
            board.write_text("(kicad_pcb)", encoding="utf-8")
            with mock.patch.object(pcb, "BACKUP_DIR", root / "backups"):
                target = pcb.backup_pcb(board)
        self.assertIsNotNone(target)
        assert target is not None
        self.assertEqual(target.suffix, ".kicad_pcb")
        self.assertTrue(target.name.startswith("X19-Float-Board-"))

    def test_clean_dangling_backup_defaults_to_float_board(self) -> None:
        namespace = argparse.Namespace(verb="clean-dangling", rest=["--apply", "--backup"])
        clean_check = mock.Mock(failed=False)
        with mock.patch.object(pcb, "build_check_run", return_value=clean_check):
            with mock.patch.object(pcb, "detect_live_gui_pcb", return_value=None):
                with mock.patch.object(pcb, "backup_pcb", return_value=None) as backup_fn:
                    with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
                        code, _ = run_cli(pcb.cmd_edit, namespace)
        self.assertEqual(code, 0)
        backup_fn.assert_called_once_with(Path(pcb.resolve_target("drc", ["float"])[0]))
        runner.assert_called_once()

    def test_clean_dangling_backup_uses_live_gui_board(self) -> None:
        namespace = argparse.Namespace(verb="clean-dangling", rest=["--apply", "--backup"])
        clean_check = mock.Mock(failed=False)
        charger_pcb = Path(pcb.resolve_target("drc", ["charger"])[0])
        with mock.patch.object(pcb, "build_check_run", return_value=clean_check):
            with mock.patch.object(pcb, "detect_live_gui_pcb", return_value=charger_pcb):
                with mock.patch.object(pcb, "backup_pcb", return_value=None) as backup_fn:
                    with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)):
                        code, _ = run_cli(pcb.cmd_edit, namespace)
        self.assertEqual(code, 0)
        backup_fn.assert_called_once_with(charger_pcb)


class HookGuardTests(unittest.TestCase):
    def test_pre_tool_use_blocks_junction_and_real_hook_paths(self) -> None:
        import json as _json
        import subprocess as _sp

        hook = AGENTS_DIR / "hooks" / "pre_tool_use.py"
        for target in (
            ".agents/hooks/pre_tool_use.py",
            "pcb-agent-tools/hooks/pre_tool_use.py",
            str(REPO_ROOT / "pcb-agent-tools" / "hooks.json"),
        ):
            payload = _json.dumps({"toolCall": {"name": "edit_file", "args": {"Path": target}}})
            res = _sp.run([sys.executable, str(hook)], input=payload, capture_output=True, text=True, check=True)
            decision = _json.loads(res.stdout)
            self.assertEqual(decision["decision"], "force_ask", target)


class ExportGuardTests(unittest.TestCase):
    def test_refuses_when_drc_has_errors(self) -> None:
        dirty = {"erc_errors": 0, "erc_warnings": 0, "drc_errors": 2, "drc_warnings": 0, "unconnected": 0}
        with mock.patch.object(pcb, "read_report_counts", return_value=dirty):
            with mock.patch.object(pcb.subprocess, "run") as runner:
                code, output = run_cli(pcb.cmd_export, argparse.Namespace(boards=["float"], out_dir=None))
        self.assertEqual(code, 1)
        runner.assert_not_called()
        self.assertIn("refuse", output)

    def test_refuses_when_unconnected_items_remain(self) -> None:
        dirty = {"erc_errors": 0, "erc_warnings": 0, "drc_errors": 0, "drc_warnings": 1, "unconnected": 3}
        with mock.patch.object(pcb, "read_report_counts", return_value=dirty):
            code, _ = run_cli(pcb.cmd_export, argparse.Namespace(boards=["float"], out_dir=None))
        self.assertEqual(code, 1)

    def test_exports_when_drc_is_clean(self) -> None:
        clean = {"erc_errors": 0, "erc_warnings": 1, "drc_errors": 0, "drc_warnings": 1, "unconnected": 0}
        with mock.patch.object(pcb, "read_report_counts", return_value=clean):
            with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
                code, _ = run_cli(pcb.cmd_export, argparse.Namespace(boards=["charger"], out_dir=None))
        self.assertEqual(code, 0)
        runner.assert_called_once()


class RouteCommandBuilderTests(unittest.TestCase):
    def _base_args(self, **overrides: object) -> argparse.Namespace:
        defaults: dict[str, object] = {
            "nets": ["Net-(J6-DP1)", "Net-(J6-DN1)"],
            "track_width": None,
            "force_reroute": False,
            "power_nets": [],
            "power_nets_widths": [],
            "ordering": None,
            "via_cost": None,
            "via_size": None,
            "via_drill": None,
            "bus": False,
            "length_match_groups": [],
            "length_match_tolerance": None,
        }
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    def test_default_omits_track_width_and_passes_core_flags(self) -> None:
        cmd = kicad_ipc_helpers.build_route_command(
            self._base_args(),
            "kicad-py.exe",
            Path("route.py"),
            Path("in.kicad_pcb"),
            Path("out.kicad_pcb"),
        )
        self.assertNotIn("--track-width", cmd)
        self.assertEqual(cmd[:4], ["kicad-py.exe", "route.py", "in.kicad_pcb", "--output"])
        self.assertIn("--layers", cmd)
        self.assertEqual(cmd[cmd.index("--layers") + 1:cmd.index("--layers") + 3], ["F.Cu", "B.Cu"])
        for flag in ("--fab-tier", "standard", "--escalation", "off", "--no-fix-drc-settings", "--via-cost", "150"):
            self.assertIn(flag, cmd)

    def test_forwards_all_optional_routing_flags(self) -> None:
        args = self._base_args(
            track_width=0.25,
            force_reroute=True,
            power_nets=["GND", "3.3 V"],
            power_nets_widths=[0.4, 0.4],
            ordering="bus",
            via_cost=150,
            via_size=0.6,
            via_drill=0.3,
            bus=True,
            length_match_groups=[["Net-(J6-DP1)", "Net-(J6-DN1)"], ["RF_SCK", "RF_MOSI"]],
            length_match_tolerance=0.5,
        )
        cmd = kicad_ipc_helpers.build_route_command(
            args,
            "kicad-py.exe",
            Path("route.py"),
            Path("in.kicad_pcb"),
            Path("out.kicad_pcb"),
        )
        self.assertIn("--force-reroute", cmd)
        self.assertIn("--bus", cmd)
        for flag, val in (
            ("--track-width", "0.25"),
            ("--ordering", "bus"),
            ("--via-cost", "150"),
            ("--via-size", "0.6"),
            ("--via-drill", "0.3"),
            ("--length-match-tolerance", "0.5"),
        ):
            idx = cmd.index(flag)
            self.assertEqual(cmd[idx + 1], val)
        self.assertEqual(cmd.count("--length-match-group"), 2)
        p_idx = cmd.index("--power-nets")
        self.assertEqual(cmd[p_idx + 1:p_idx + 3], ["GND", "3.3 V"])
        pw_idx = cmd.index("--power-nets-widths")
        self.assertEqual(cmd[pw_idx + 1:pw_idx + 3], ["0.4", "0.4"])

    def test_cmd_route_uses_default_timeout_for_copy(self) -> None:
        args = self._base_args()
        args.pcb = Path("in.kicad_pcb")
        args.out = Path("copy.kicad_pcb")
        args.refill = False
        args.reload = False
        args.island_mode = -1
        args.timeout = None
        res = mock.Mock(stdout="EXIT=0\n", stderr="", returncode=0)
        with mock.patch.object(kicad_ipc_helpers, "find_kicad_cli", return_value="kicad-cli.exe"):
            with mock.patch.object(kicad_ipc_helpers, "net_copper_stats", return_value={}):
                with mock.patch.object(kicad_ipc_helpers, "print_net_delta"):
                    with mock.patch.object(Path, "exists", return_value=True):
                        with mock.patch.object(kicad_ipc_helpers.subprocess, "run", return_value=res) as run_fn:
                            kicad_ipc_helpers.cmd_route(args)
        self.assertEqual(run_fn.call_args.kwargs.get("timeout"), 45)

    def test_strict_sizes_and_route_diff_command(self) -> None:
        args = self._base_args(strict_sizes=True, diff_pair_gap=0.2, impedance=90.0)
        cmd = kicad_ipc_helpers.build_route_command(
            args, "kicad-py.exe", Path("route.py"), Path("in.kicad_pcb"), Path("out.kicad_pcb")
        )
        self.assertIn("--strict-sizes", cmd)

        diff_cmd = kicad_ipc_helpers.build_route_diff_command(
            args, "kicad-py.exe", Path("route_diff.py"), Path("in.kicad_pcb"), Path("out.kicad_pcb")
        )
        self.assertIn("--escalation", diff_cmd)
        self.assertIn("--no-fix-drc-settings", diff_cmd)
        self.assertIn("--strict-sizes", diff_cmd)
        self.assertEqual(diff_cmd[diff_cmd.index("--diff-pair-gap") + 1], "0.2")
        self.assertEqual(diff_cmd[diff_cmd.index("--impedance") + 1], "90.0")

    def test_new_krt_verbs_registered_in_pcb_cli(self) -> None:
        self.assertIn("route-diff", pcb.MUTATING_VERBS)
        self.assertNotIn("check-ref-plane", pcb.MUTATING_VERBS)
        self.assertNotIn("check-power-drop", pcb.MUTATING_VERBS)
        for verb in ("route-diff", "check-ref-plane", "check-power-drop"):
            self.assertIn(verb, pcb.IPC_VERBS)
            self.assertIn(verb, pcb.PCB_ARG_VERBS)
        self.assertIn("--strict-sizes", pcb.KRT_REQUIRED_ROUTE_FLAGS)

    def test_fab_tier_escalation_and_wildcard_guard(self) -> None:
        args = self._base_args(fab_tier="advanced", escalation="board")
        cmd = kicad_ipc_helpers.build_route_command(
            args, "kicad-py.exe", Path("route.py"), Path("in.kicad_pcb"), Path("out.kicad_pcb")
        )
        self.assertEqual(cmd[cmd.index("--fab-tier") + 1], "advanced")
        self.assertEqual(cmd[cmd.index("--escalation") + 1], "board")
        args.nets = ["*"]
        with self.assertRaises(SystemExit):
            kicad_ipc_helpers.cmd_route(args)


class KrtVersionAndUpdateTests(unittest.TestCase):
    def test_check_krt_version_stale_latest_offline_and_cached(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            krt_dir = root / "KiCadRoutingTools"
            krt_dir.mkdir()
            (krt_dir / "VERSION").write_text("0.23.7\n", encoding="utf-8")
            cache_path = root / "state" / "krt-release-cache.json"

            with mock.patch.object(pcb, "KRT_DIR", krt_dir), mock.patch.object(pcb, "KRT_CACHE_PATH", cache_path):
                # 1. Offline / failed API fetch emits WARN (never FAIL).
                run_offline = pcb.CheckRun()
                with mock.patch.object(pcb, "_fetch_krt_release", side_effect=OSError("offline")):
                    pcb._check_krt_version(run_offline)
                self.assertFalse(run_offline.failed)
                self.assertTrue(any(lvl == "WARN" and "offline" in msg for lvl, msg in run_offline.findings))

                # 2. Stale local version vs fetched 0.24.18 emits WARN + populates cache.
                run_stale = pcb.CheckRun()
                with mock.patch.object(pcb, "_fetch_krt_release", return_value={"tag_name": "v0.24.18"}) as m_fetch:
                    pcb._check_krt_version(run_stale)
                m_fetch.assert_called_once()
                self.assertFalse(run_stale.failed)
                self.assertTrue(any(lvl == "WARN" and "0.23.7 < 0.24.18" in msg for lvl, msg in run_stale.findings))
                self.assertTrue(cache_path.is_file())

                # 3. Cached fresh + matching local VERSION emits OK without hitting API.
                (krt_dir / "VERSION").write_text("0.24.18\n", encoding="utf-8")
                run_ok = pcb.CheckRun()
                with mock.patch.object(pcb, "_fetch_krt_release", side_effect=AssertionError("should use cache")):
                    pcb._check_krt_version(run_ok)
                self.assertFalse(run_ok.failed)
                self.assertIn(("OK", "KiCadRoutingTools: 0.24.18 (latest)"), run_ok.findings)

    def test_update_router_dry_run_plan_and_rollback_on_bad_smoke_test(self) -> None:
        import zipfile as _zf

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            krt_dir = root / "KiCadRoutingTools"
            (krt_dir / "py_router").mkdir(parents=True)
            (krt_dir / "rust_router").mkdir(parents=True)
            (krt_dir / "VERSION").write_text("0.23.7\n", encoding="utf-8")
            (krt_dir / "py_router" / "route.py").write_text("# old route\n", encoding="utf-8")
            (krt_dir / "rust_router" / "grid_router.pyd").write_bytes(b"OLD_PYD")
            cache_path = root / "state" / "krt-release-cache.json"
            backup_dir = root / "backups"

            src_zip = root / "release.zip"
            with _zf.ZipFile(src_zip, "w") as zf:
                zf.writestr("drandyhaas-KiCadRoutingTools-abc/VERSION", "0.24.18\n")
                zf.writestr("drandyhaas-KiCadRoutingTools-abc/py_router/route.py", "# new route\n")

            release_meta = {
                "tag_name": "v0.24.18",
                "zipball_url": "https://example.invalid/krt.zip",
                "assets": [{"name": "grid_router-windows-x86_64.pyd", "browser_download_url": "https://example.invalid/grid_router.pyd"}],
            }

            def fake_download(url: str, dst: Path, timeout: int = 60) -> None:
                if url.endswith("krt.zip"):
                    dst.write_bytes(src_zip.read_bytes())
                else:
                    dst.write_bytes(b"NEW_PYD")

            def fake_run(cmd: list[str], **_kwargs) -> mock.Mock:
                if "-c" in cmd:
                    return mock.Mock(returncode=0, stdout="", stderr="")
                # Missing --via-cost on purpose to trigger smoke-test rollback.
                bad_help = "usage: route.py --fab-tier --escalation --no-fix-drc-settings"
                return mock.Mock(returncode=0, stdout=bad_help, stderr="")

            with (
                mock.patch.object(pcb, "KRT_DIR", krt_dir),
                mock.patch.object(pcb, "KRT_CACHE_PATH", cache_path),
                mock.patch.object(pcb, "BACKUP_DIR", backup_dir),
                mock.patch.object(pcb, "_fetch_krt_release", return_value=release_meta),
            ):
                plan_ns = argparse.Namespace(apply=False, tag=None, force=False)
                code_plan, out_plan = run_cli(pcb.cmd_update_router, plan_ns)
                self.assertEqual(code_plan, 0)
                self.assertIn("[plan] KiCadRoutingTools 0.23.7 -> 0.24.18", out_plan)
                self.assertEqual((krt_dir / "VERSION").read_text(encoding="utf-8").strip(), "0.23.7")

                apply_ns = argparse.Namespace(apply=True, tag=None, force=False)
                with (
                    mock.patch.object(pcb, "_download_file", side_effect=fake_download),
                    mock.patch.object(pcb, "find_kicad_cli", return_value=r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe"),
                    mock.patch.object(pcb.subprocess, "run", side_effect=fake_run),
                ):
                    code_apply, _ = run_cli(pcb.cmd_update_router, apply_ns)
                self.assertEqual(code_apply, 1)
                self.assertEqual((krt_dir / "VERSION").read_text(encoding="utf-8").strip(), "0.23.7")
                self.assertEqual((krt_dir / "rust_router" / "grid_router.pyd").read_bytes(), b"OLD_PYD")


class PlacementToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import placement_tools as pt  # noqa: PLC0415

        cls.pt = pt

    def _sample_board(self) -> dict:
        return {
            "board_bbox": [100.0, 100.0, 176.2, 176.2],
            "track_count": 0,
            "via_count": 0,
            "silk_text_count": 2,
            "zones": [],
            "fps": [
                {
                    "ref": "U1",
                    "value": "RF",
                    "fpid": "RF:Module",
                    "layer": "F.Cu",
                    "x": 130.0,
                    "y": 110.0,
                    "rot": 0.0,
                    "crt": [128.0, 108.0, 134.0, 114.0],
                    "pad_bb": [129.0, 109.0, 133.0, 113.0],
                    "bb": [128.0, 108.0, 6.0, 6.0],
                    "pads": [["1", 130.0, 110.0, "/rf/RF SCK", 0.8, True], ["2", 132.0, 110.0, "GND", 0.8, True]],
                },
                {
                    "ref": "U2",
                    "value": "MCU",
                    "fpid": "Package_QFP:LQFP-48",
                    "layer": "F.Cu",
                    "x": 130.0,
                    "y": 130.0,
                    "rot": 0.0,
                    "crt": [126.0, 126.0, 134.0, 134.0],
                    "pad_bb": [126.5, 126.5, 133.5, 133.5],
                    "bb": [126.0, 126.0, 8.0, 8.0],
                    "pads": [
                        ["1", 130.0, 127.0, "/rf/RF SCK", 0.0, False],
                        ["2", 130.0, 133.0, "/stm32/EXP_PA4", 0.0, False],
                        ["3", 133.0, 130.0, "3.3 V", 0.0, False],
                    ],
                },
                {
                    "ref": "J10",
                    "value": "EXP",
                    "fpid": "Connector:PinHeader",
                    "layer": "F.Cu",
                    "x": 160.0,
                    "y": 130.0,
                    "rot": 0.0,
                    "crt": [158.0, 128.0, 162.0, 132.0],
                    "pad_bb": [159.0, 129.0, 161.0, 131.0],
                    "bb": [158.0, 128.0, 4.0, 4.0],
                    "pads": [["1", 160.0, 130.0, "/stm32/EXP_PA4", 1.0, True]],
                },
                {
                    "ref": "C1",
                    "value": "100nF",
                    "fpid": "Capacitor_SMD:C_0603",
                    "layer": "F.Cu",
                    "x": 135.5,
                    "y": 130.0,
                    "rot": 0.0,
                    "crt": [133.5, 129.0, 136.5, 131.0],
                    "pad_bb": [134.5, 129.5, 136.0, 130.5],
                    "bb": [133.5, 129.0, 3.0, 2.0],
                    "pads": [["1", 134.8, 130.0, "3.3 V", 0.0, False], ["2", 136.0, 130.0, "GND", 0.0, False]],
                },
                {
                    "ref": "H1",
                    "value": "M3",
                    "fpid": "MountingHole:MountingHole_3.2mm_M3",
                    "layer": "F.Cu",
                    "x": 103.0,
                    "y": 103.0,
                    "rot": 0.0,
                    "crt": [101.0, 101.0, 105.0, 105.0],
                    "pad_bb": [101.4, 101.4, 104.6, 104.6],
                    "bb": [101.0, 101.0, 4.0, 4.0],
                    "pads": [["1", 103.0, 103.0, "", 3.2, True]],
                },
            ],
        }

    def test_placement_verbs_registered_and_gated(self) -> None:
        for verb in (
            "inspect-board",
            "check-placement",
            "render-ratsnest",
            "score-rotation",
            "apply-placement",
            "diff-erc",
            "check-models",
            "fix-model-scales",
        ):
            self.assertIn(verb, pcb.PLACEMENT_VERBS)
        self.assertIn("apply-placement", pcb.MUTATING_VERBS)
        self.assertIn("fix-model-scales", pcb.MUTATING_VERBS)
        self.assertNotIn("check-placement", pcb.MUTATING_VERBS)
        self.assertNotIn("check-models", pcb.MUTATING_VERBS)
        self.assertNotIn("diff-erc", pcb.PCB_ARG_VERBS)
        self.assertTrue(pcb.resolve_target("check-placement", ["float"])[0].endswith("X19-Float-Board.kicad_pcb"))
        self.assertEqual(pcb.resolve_target("diff-erc", ["a.json", "b.json"]), ["a.json", "b.json"])
        self.assertEqual(pcb.resolve_target("check-models", ["rf module.kicad_mod"]), ["rf module.kicad_mod"])
        self.assertEqual(pcb.resolve_target("fix-model-scales", ["rf module.kicad_mod"]), ["rf module.kicad_mod"])

    def test_fix_model_scales_text_resets_scale_and_offsets_z(self) -> None:
        sample = (
            '(kicad_pcb (version 20241229)\n'
            '\t(footprint "RF:Mod" (at 10 10 0)\n'
            '\t\t(property "Reference" "U1")\n'
            '\t\t(model "${KICAD10_3DMODEL_DIR}/PinSocket_1x05.step"\n'
            '\t\t\t(offset (xyz 0 0 0))\n'
            '\t\t\t(scale (xyz 1 1 0.538))\n'
            '\t\t\t(rotate (xyz 0 0 -90))\n'
            '\t\t)\n'
            '\t\t(model "${KICAD10_3DMODEL_DIR}/PinHeader_1x05.step"\n'
            '\t\t\t(offset (xyz 0 0 6.09))\n'
            '\t\t\t(scale (xyz 1 1 0.6))\n'
            '\t\t\t(rotate (xyz 180 0 90))\n'
            '\t\t)\n'
            '\t\t(model "${KIPRJMOD}/CustomComponents/RFM95W_v5.step"\n'
            '\t\t\t(offset (xyz -2.54 -27.94 6.1))\n'
            '\t\t\t(scale (xyz 1 1 1))\n'
            '\t\t\t(rotate (xyz -90 0 0))\n'
            '\t\t)\n'
            '\t)\n'
            '\t(footprint "Other:Part" (at 30 30 0)\n'
            '\t\t(property "Reference" "U2")\n'
            '\t\t(model "${KICAD10_3DMODEL_DIR}/Other.step"\n'
            '\t\t\t(offset (xyz 0 0 0))\n'
            '\t\t\t(scale (xyz 1 1 0.5))\n'
            '\t\t\t(rotate (xyz 0 0 0))\n'
            '\t\t)\n'
            '\t)\n)\n'
        )
        updated, changes, hits = self.pt.fix_model_scales_text(
            sample,
            ref_filter="U1",
            z_offsets=[("PinHeader_1x05", 11.04), ("RFM95W_v5.step", 11.04)],
        )
        self.assertEqual(len(changes), 3)
        self.assertEqual(hits, {"PinHeader_1x05": 1, "RFM95W_v5.step": 1})
        self.assertIn("(scale (xyz 1 1 1))", updated)
        self.assertIn("(offset (xyz 0 0 11.04))", updated)
        self.assertIn("(offset (xyz -2.54 -27.94 11.04))", updated)
        self.assertIn("(scale (xyz 1 1 0.5))", updated)
        # Second pass is idempotent
        updated2, changes2, _ = self.pt.fix_model_scales_text(
            updated,
            ref_filter="U1",
            z_offsets=[("PinHeader_1x05", 11.04), ("RFM95W_v5.step", 11.04)],
        )
        self.assertEqual(updated2, updated)
        self.assertEqual(changes2, [])

    def test_rect_gap_radial_max_and_seg_cross(self) -> None:
        self.assertAlmostEqual(self.pt.rect_gap((0, 0, 2, 2), (5, 0, 7, 2)), 3.0)
        self.assertAlmostEqual(self.pt.rect_gap((0, 0, 3, 3), (2, 1, 5, 4)), -1.0)
        self.assertAlmostEqual(self.pt.radial_max((10, 20, 14, 23), 10, 20), 5.0)
        self.assertTrue(self.pt.seg_cross((0, 0), (2, 2), (0, 2), (2, 0)))
        self.assertFalse(self.pt.seg_cross((0, 0), (2, 0), (2, 0), (2, 2)))

    def test_analyze_placement_detects_overlap_and_decap(self) -> None:
        rep = self.pt.analyze_placement(self._sample_board(), decap_ic="U2", decap_caps=["C1"])
        self.assertEqual(len(rep["overlaps"]), 1)
        self.assertEqual({rep["overlaps"][0]["a"], rep["overlaps"][0]["b"]}, {"U2", "C1"})
        self.assertAlmostEqual(rep["decap_distances"]["C1"], 1.8, places=2)
        self.assertIn("H1", rep["hole_clearances"])
        self.assertGreater(rep["hpwl_mm"], 0.0)

    def test_analyze_placement_dfm_rules(self) -> None:
        data = self._sample_board()
        data["fps"].extend([
            {
                "ref": "FID1", "value": "FID", "fpid": "Fiducial:Fiducial_1mm_Mask2mm", "layer": "F.Cu",
                "x": 102.5, "y": 102.5, "rot": 0.0,
                "crt": [101.5, 101.5, 103.5, 103.5], "pad_bb": [102.0, 102.0, 103.0, 103.0],
                "bb": [101.5, 101.5, 2.0, 2.0], "pads": [["1", 102.5, 102.5, "", 0.0, False]],
            },
            {
                "ref": "FID2", "value": "FID", "fpid": "Fiducial:Fiducial_1mm_Mask2mm", "layer": "F.Cu",
                "x": 108.0, "y": 108.0, "rot": 0.0,
                "crt": [107.0, 107.0, 109.0, 109.0], "pad_bb": [107.5, 107.5, 108.5, 108.5],
                "bb": [107.0, 107.0, 2.0, 2.0], "pads": [["1", 108.0, 108.0, "", 0.0, False]],
            },
            {
                "ref": "C9", "value": "22uF", "fpid": "Capacitor_SMD:C_0805", "layer": "F.Cu",
                "x": 159.0, "y": 102.5, "rot": 0.0,
                "crt": [157.5, 102.0, 160.5, 103.5], "pad_bb": [158.0, 102.2, 160.0, 103.3],
                "bb": [157.5, 102.0, 3.0, 1.5],
                "pads": [["1", 158.2, 102.7, "12 V", 0.0, False], ["2", 159.8, 102.7, "GND", 0.0, False]],
            },
            {
                "ref": "R9", "value": "10k", "fpid": "Resistor_SMD:R_0603", "layer": "F.Cu",
                "x": 161.5, "y": 130.0, "rot": 0.0,
                "crt": [160.5, 129.0, 162.5, 131.0], "pad_bb": [161.0, 129.5, 162.0, 130.5],
                "bb": [160.5, 129.0, 2.0, 2.0],
                "pads": [["1", 161.2, 130.0, "3.3 V", 0.0, False], ["2", 161.8, 130.0, "GND", 0.0, False]],
            },
            {
                "ref": "D1", "value": "LED", "fpid": "LED_SMD:LED_0603", "layer": "F.Cu",
                "x": 140.0, "y": 140.0, "rot": 0.0,
                "crt": [139.0, 139.0, 141.0, 141.0], "pad_bb": [139.5, 139.5, 140.5, 140.5],
                "bb": [139.0, 139.0, 2.0, 2.0], "pads": [["1", 139.6, 140.0, "3.3 V", 0.0, False]],
            },
            {
                "ref": "D2", "value": "LED", "fpid": "LED_SMD:LED_0603", "layer": "F.Cu",
                "x": 144.0, "y": 140.0, "rot": 0.0,
                "crt": [143.0, 139.0, 145.0, 141.0], "pad_bb": [143.5, 139.5, 144.5, 140.5],
                "bb": [143.0, 139.0, 2.0, 2.0], "pads": [["1", 143.6, 140.0, "3.3 V", 0.0, False]],
            },
            {
                "ref": "D3", "value": "LED", "fpid": "LED_SMD:LED_0603", "layer": "F.Cu",
                "x": 148.0, "y": 140.0, "rot": 180.0,
                "crt": [147.0, 139.0, 149.0, 141.0], "pad_bb": [147.5, 139.5, 148.5, 140.5],
                "bb": [147.0, 139.0, 2.0, 2.0], "pads": [["1", 147.6, 140.0, "3.3 V", 0.0, False]],
            },
            {
                "ref": "U5", "value": "BUCK", "fpid": "Package_TO_SOT_SMD:SOT-23-6", "layer": "F.Cu",
                "x": 150.0, "y": 150.0, "rot": 0.0,
                "crt": [148.0, 148.0, 152.0, 152.0], "pad_bb": [148.5, 148.5, 151.5, 151.5],
                "bb": [148.0, 148.0, 4.0, 4.0],
                "pads": [
                    ["1", 149.0, 150.0, "Net-(U5-SW)", 0.0, False],
                    ["2", 151.0, 150.0, "Net-(U5-VBST)", 0.0, False],
                ],
            },
            {
                "ref": "U3", "value": "INA237", "fpid": "Package_SO:VSSOP-10", "layer": "F.Cu",
                "x": 156.0, "y": 150.0, "rot": 0.0,
                "crt": [154.0, 148.0, 158.0, 152.0], "pad_bb": [154.5, 148.5, 157.5, 151.5],
                "bb": [154.0, 148.0, 4.0, 4.0],
                "pads": [["1", 155.0, 150.0, "SWDIO", 0.0, False]],
            },
        ])
        rep = self.pt.analyze_placement(data)
        self.assertEqual(rep["fiducial_check"]["count"], 2)
        self.assertEqual([w["ref"] for w in rep["fiducial_check"]["edge_warnings"]], ["FID1"])
        self.assertTrue(any("Only 2 fiducial" in m for m in rep["fiducial_check"]["spread_warnings"]))
        self.assertEqual(rep["smd_edge_warnings"][0]["ref"], "C9")
        self.assertEqual(rep["smd_edge_warnings"][0]["severity"], "edge-tight")
        self.assertEqual(rep["connector_stress_warnings"], [{"conn": "J10", "ref": "R9", "pad_dist_mm": 1.2}])
        self.assertEqual(rep["diode_orientation"]["mode_deg"], 0)
        self.assertEqual(rep["diode_orientation"]["outliers"], [{"ref": "D3", "rot": 180}])
        self.assertEqual(len(rep["switcher_proximity"]), 1)
        self.assertEqual(rep["switcher_proximity"][0]["ic"], "U3")
        self.assertAlmostEqual(rep["switcher_proximity"][0]["pad_dist_mm"], 4.0, places=2)
        self.assertFalse(self.pt._is_switching_net("SWDIO"))
        self.assertFalse(self.pt._is_switching_net("SWCLK"))
        self.assertFalse(self.pt._is_switching_net("BOOT0"))
        self.assertTrue(self.pt._is_switching_net("Net-(U5-SW)"))
        self.assertTrue(self.pt._is_switching_net("Net-(U5-VBST)"))

    def test_analyze_placement_holes_shadow_reset_crossings(self) -> None:
        data = {
            "board_bbox": [100.0, 100.0, 160.0, 160.0],
            "edge_holes": [{"x": 103.0, "y": 103.0, "r": 1.6}],
            "fps": [
                {
                    "ref": "J1", "value": "CONN", "fpid": "Connector:Conn_1x02", "layer": "F.Cu",
                    "x": 110.0, "y": 110.0, "rot": 0.0,
                    "crt": [108.0, 108.0, 112.0, 112.0], "pad_bb": [109.0, 109.0, 111.0, 111.0],
                    "bb": [108.0, 108.0, 4.0, 4.0],
                    "pads": [["1", 109.0, 110.0, "SIG_A", 0.8, True]],
                },
                {
                    "ref": "J2", "value": "CONN", "fpid": "Connector:Conn_1x02", "layer": "F.Cu",
                    "x": 110.0, "y": 135.0, "rot": 0.0,
                    "crt": [108.0, 133.0, 112.0, 137.0], "pad_bb": [109.0, 134.0, 111.0, 136.0],
                    "bb": [108.0, 133.0, 4.0, 4.0],
                    "pads": [["1", 109.0, 135.0, "SIG_B", 0.8, True]],
                },
                {
                    "ref": "FID1", "value": "FID", "fpid": "Fiducial:Fiducial_1mm", "layer": "F.Cu",
                    "x": 113.5, "y": 110.0, "rot": 0.0,
                    "crt": [112.5, 109.0, 114.5, 111.0], "pad_bb": [113.0, 109.5, 114.0, 110.5],
                    "bb": [112.5, 109.0, 2.0, 2.0], "pads": [["1", 113.5, 110.0, "", 0.0, False]],
                },
                {
                    "ref": "U2", "value": "MCU", "fpid": "Package_QFP:LQFP-48", "layer": "F.Cu",
                    "x": 130.0, "y": 130.0, "rot": 0.0,
                    "crt": [125.0, 125.0, 135.0, 135.0], "pad_bb": [126.0, 126.0, 134.0, 134.0],
                    "bb": [125.0, 125.0, 10.0, 10.0],
                    "pads": [
                        ["1", 126.0, 128.0, "/NRST", 0.0, False],
                        ["3", 126.0, 132.0, "SIG_A", 0.0, False],
                    ],
                },
                {
                    "ref": "U3", "value": "SENS", "fpid": "Package_SO:SOIC-8", "layer": "F.Cu",
                    "x": 130.0, "y": 110.0, "rot": 0.0,
                    "crt": [128.0, 108.0, 132.0, 112.0], "pad_bb": [129.0, 109.0, 131.0, 111.0],
                    "bb": [128.0, 108.0, 4.0, 4.0],
                    "pads": [["1", 129.0, 110.0, "SIG_B", 0.0, False]],
                },
                {
                    "ref": "C24", "value": "100nF", "fpid": "Capacitor_SMD:C_0603", "layer": "F.Cu",
                    "x": 106.0, "y": 106.0, "rot": 0.0,
                    "crt": [105.0, 105.0, 107.0, 107.0], "pad_bb": [105.5, 105.5, 106.5, 106.5],
                    "bb": [105.0, 105.0, 2.0, 2.0],
                    "pads": [["1", 105.5, 106.0, "/NRST", 0.0, False], ["2", 106.5, 106.0, "GND", 0.0, False]],
                },
            ],
        }
        rep = self.pt.analyze_placement(data)
        self.assertIn("EH1", rep["hole_clearances"])
        self.assertEqual(rep["hole_clearances"]["EH1"][0]["ref"], "C24")
        self.assertEqual(rep["fiducial_check"]["shadow_warnings"][0]["fid"], "FID1")
        self.assertEqual(rep["fiducial_check"]["shadow_warnings"][0]["tall"], "J1")
        self.assertEqual(rep["reset_cap_checks"][0]["kind"], "NRST")
        self.assertEqual(rep["reset_cap_checks"][0]["cap"], "C24")
        # SIG_A (J1->U2) and /NRST (C24->U2) both cross SIG_B (J2->U3).
        self.assertEqual(rep["mst_crossings"]["total"], 2)

    def test_score_rotations_and_pair_cross(self) -> None:
        rep = self.pt.score_rotations(self._sample_board(), "U2", angles=[0, 90, 180, 270], pair_cross=("RF", "EXP"))
        self.assertEqual(len(rep["scores"]), 4)
        self.assertTrue(rep["scores"][0]["current"])
        self.assertEqual(rep["pair_cross"], ["RF", "EXP"])

    def test_diff_erc_reports(self) -> None:
        import json as _json

        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base.json"
            cand = Path(td) / "cand.json"
            base.write_text(_json.dumps({"sheets": [{"violations": [
                {"severity": "warning", "type": "t1", "description": "kept"},
                {"severity": "warning", "type": "t2", "description": "fixed"},
            ]}]}), encoding="utf-8")
            cand.write_text(_json.dumps({"sheets": [{"violations": [
                {"severity": "warning", "type": "t1", "description": "kept"},
                {"severity": "error", "type": "t3", "description": "new bug"},
            ]}]}), encoding="utf-8")
            diff = self.pt.diff_erc_reports(base, cand)
            self.assertEqual(diff["baseline_total"], 2)
            self.assertEqual(diff["new_total"], 2)
            self.assertEqual(len(diff["added"]), 1)
            self.assertEqual(diff["added"][0]["description"], "new bug")
            self.assertEqual(len(diff["removed"]), 1)
            self.assertEqual(diff["removed"][0]["description"], "fixed")

    def test_render_ratsnest_png_writes_valid_image(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "ratsnest.png"
            res = self.pt.render_ratsnest_png(self._sample_board(), out, title="Unit Test", scale=6.0)
            self.assertTrue(out.is_file())
            self.assertGreater(out.stat().st_size, 1000)
            self.assertEqual(res["mst_edges"], 2)


class NewCliToolsTests(unittest.TestCase):
    def test_report_tools_filters_drc(self) -> None:
        import json
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            rpt = Path(tmp) / "drc.json"
            rpt.write_text(json.dumps({
                "violations": [
                    {"type": "clearance", "severity": "error", "description": "U2 pad 1 GND vs +3V3", "items": []},
                    {"type": "silk_over_copper", "severity": "warning", "description": "R1 ref", "items": []},
                ],
                "unconnected_items": [],
            }), encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(AGENTS_DIR / "skills" / "auditing-pcb-design" / "scripts" / "report_tools.py"),
                 "drc", str(rpt), "--severity", "error", "--ref", "U2"],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("1 matching", res.stdout)
            self.assertIn("clearance", res.stdout)
            self.assertNotIn("silk_over_copper", res.stdout)

    def test_sch_tools_find_blocks_and_pad_nets(self) -> None:
        sys.path.insert(0, str(AGENTS_DIR / "skills" / "editing-kicad-pcb" / "scripts"))
        import sch_tools
        with tempfile.TemporaryDirectory() as tmp:
            pcb_file = Path(tmp) / "demo.kicad_pcb"
            pcb_file.write_text(
                '(kicad_pcb\n  (footprint "R_0603"\n    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (net "+3V3"))\n    (pad "2" smd rect (net "GND"))\n  )\n)\n',
                encoding="utf-8",
            )
            nets = sch_tools._parse_pcb_pad_nets(pcb_file)
            self.assertEqual(nets[("R1", "1")], "+3V3")
            self.assertEqual(nets[("R1", "2")], "GND")

    def test_pcb_parser_registers_new_verbs_and_commands(self) -> None:
        parser = pcb.build_parser()
        for v in ("inspect-silk", "inspect-zones", "edit-zone", "check-power-pads", "fanout-pads", "sch-inspect", "sch-net", "check-parity", "sch-edit"):
            args = parser.parse_args(["edit", v])
            self.assertEqual(args.verb, v)
        self.assertIn("sch-edit", pcb.MUTATING_VERBS)
        self.assertEqual(parser.parse_args(["query", "drc"]).command, "query")
        self.assertEqual(parser.parse_args(["datasheet", "extract", "x.pdf"]).command, "datasheet")
        self.assertEqual(parser.parse_args(["bom", "combine", "a.csv"]).command, "bom")

    def test_sch_edit_ops_and_paren_balance(self) -> None:
        sys.path.insert(0, str(AGENTS_DIR / "skills" / "editing-kicad-pcb" / "scripts"))
        import sch_tools
        sample = (
            '(kicad_sch\n'
            '\t(hierarchical_label "RF INT" (shape input)\n'
            '\t\t(at 92.71 60.96 180)\n'
            '\t)\n'
            '\t(symbol (lib_id "Device:R") (at 10 20 0)\n'
            '\t\t(property "Reference" "R1")\n'
            '\t\t(property "Value" "10k")\n'
            '\t)\n'
            ')\n'
        )
        out = sch_tools._apply_sch_op(sample, {"op": "move-label", "name": "RF INT", "old_x": 92.71, "old_y": 60.96, "x": 163.83, "y": 76.20, "ang": 0}, 1)
        out = sch_tools._apply_sch_op(out, {"op": "set-prop", "ref": "R1", "prop": "Value", "value": "4.7k"}, 2)
        sch_tools._check_parens_balanced(out)
        self.assertIn("(at 163.83 76.2 0)", out)
        self.assertIn('(property "Value" "4.7k")', out)

    def test_backup_preserves_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bak_dir = Path(tmp) / "backups"
            src = Path(tmp) / "stm32.kicad_sch"
            src.write_text("(kicad_sch)\n", encoding="utf-8")
            with mock.patch.object(pcb, "BACKUP_DIR", bak_dir):
                snap = pcb.backup_pcb(src)
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertTrue(snap.name.startswith("stm32-"))
            self.assertEqual(snap.suffix, ".kicad_sch")

    def test_datasheet_page_spec_parser(self) -> None:
        sys.path.insert(0, str(AGENTS_DIR / "skills" / "auditing-pcb-design" / "scripts"))
        import datasheet_tool
        self.assertEqual(datasheet_tool.parse_page_spec("1,3-5"), {1, 3, 4, 5})
        self.assertIsNone(datasheet_tool.parse_page_spec(None))

    def test_load_project_via_defaults_and_timeout_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb_path = Path(tmp) / "board.kicad_pcb"
            pcb_path.write_text("(kicad_pcb)\n", encoding="utf-8")
            pro_path = Path(tmp) / "board.kicad_pro"
            pro_path.write_text(json.dumps({
                "board": {"design_settings": {"rules": {"min_via_annular_width": 0.15, "min_via_diameter": 0.5}}},
                "net_settings": {"classes": [{"name": "Default", "via_diameter": 0.5, "via_drill": 0.3}]},
            }), encoding="utf-8")
            self.assertEqual(kicad_ipc_helpers.load_project_via_defaults(pcb_path), (0.6, 0.3))

            args = argparse.Namespace(
                nets=["SIG1"], track_width=None, force_reroute=False, power_nets=[], power_nets_widths=[],
                ordering=None, via_cost=None, via_size=None, via_drill=None, bus=False,
                length_match_groups=[], length_match_tolerance=None,
            )
            cmd = kicad_ipc_helpers.build_route_command(args, "kpy.exe", Path("route.py"), pcb_path, pcb_path)
            self.assertEqual(cmd[cmd.index("--via-size") + 1], "0.6")
            self.assertEqual(cmd[cmd.index("--via-drill") + 1], "0.3")

            args.pcb = pcb_path
            args.out = pcb_path
            args.refill = False
            args.reload = False
            args.island_mode = -1
            args.timeout = 1
            with mock.patch.object(kicad_ipc_helpers, "find_kicad_cli", return_value="kicad-cli.exe"):
                with mock.patch.object(kicad_ipc_helpers, "net_copper_stats", return_value={}):
                    with mock.patch.object(kicad_ipc_helpers, "print_net_delta") as delta_fn:
                        with mock.patch.object(Path, "exists", return_value=True):
                            with mock.patch.object(
                                kicad_ipc_helpers.subprocess,
                                "run",
                                side_effect=subprocess.TimeoutExpired("route.py", 1),
                            ):
                                with self.assertRaises(SystemExit):
                                    kicad_ipc_helpers.cmd_route(args)
            delta_fn.assert_called_once()

    def test_placement_dry_run_moves_and_diff(self) -> None:
        base = {
            "board_bbox": [0.0, 0.0, 100.0, 100.0],
            "fps": [
                {
                    "ref": "U1", "value": "MCU", "fpid": "QFN", "layer": "F.Cu",
                    "x": 10.0, "y": 10.0, "rot": 0.0,
                    "crt": [8.0, 8.0, 12.0, 12.0], "pad_bb": [9.0, 9.0, 11.0, 11.0],
                    "bb": [8.0, 8.0, 4.0, 4.0],
                    "pads": [["1", 10.0, 10.0, "SIG_A", 0.0, False]],
                },
                {
                    "ref": "R1", "value": "10k", "fpid": "0603", "layer": "F.Cu",
                    "x": 30.0, "y": 10.0, "rot": 0.0,
                    "crt": [29.0, 9.0, 31.0, 11.0], "pad_bb": [29.5, 9.5, 30.5, 10.5],
                    "bb": [29.0, 9.0, 2.0, 2.0],
                    "pads": [["1", 30.0, 10.0, "SIG_A", 0.0, False]],
                },
            ],
        }
        moved = placement_tools.apply_moves_to_board_data(base, {"R1": [16.0, 10.0, 90.0]})
        r1 = next(f for f in moved["fps"] if f["ref"] == "R1")
        self.assertEqual((r1["x"], r1["y"], r1["rot"]), (16.0, 10.0, 90.0))
        base_rep = placement_tools.analyze_placement(base)
        cand_rep = placement_tools.analyze_placement(moved)
        delta = placement_tools.diff_placement_reports(base, moved, base_rep, cand_rep)
        self.assertLess(delta["signal_mst_delta_mm"], 0.0)
        self.assertEqual(delta["top_net_deltas"][0]["net"], "SIG_A")
        with self.assertRaises(ValueError):
            placement_tools.apply_moves_to_board_data(base, {"NO_SUCH": [0.0, 0.0, 0.0]})

    def test_route_scorecard_and_layout_check_cli_args(self) -> None:
        self.assertNotIn("layout-check", pcb.NO_ARG_VERBS)
        self.assertEqual(pcb.resolve_target("layout-check", []), [])
        self.assertEqual(pcb.resolve_target("layout-check", ["trial.kicad_pcb"]), ["trial.kicad_pcb"])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "trial.kicad_pcb"
            p.write_text(
                '(kicad_pcb\n'
                '\t(footprint "R" (at 10 10 0) (property "Reference" "R1") (pad "1" smd rect (at 0 0) (net "SIG_DP1")))\n'
                '\t(footprint "R" (at 20 10 0) (property "Reference" "R2") (pad "1" smd rect (at 0 0) (net "SIG_DP1")))\n'
                '\t(footprint "R" (at 10 12 0) (property "Reference" "R3") (pad "1" smd rect (at 0 0) (net "SIG_DN1")))\n'
                '\t(footprint "R" (at 20 12 0) (property "Reference" "R4") (pad "1" smd rect (at 0 0) (net "SIG_DN1")))\n'
                '\t(segment (start 10 10) (end 15 10) (width 0.2) (layer "F.Cu") (net "SIG_DP1"))\n'
                '\t(segment (start 15 10) (end 15 20) (width 0.2) (layer "B.Cu") (net "SIG_DP1"))\n'
                '\t(segment (start 15 20) (end 20 10) (width 0.2) (layer "F.Cu") (net "SIG_DP1"))\n'
                '\t(segment (start 10 12) (end 20 12) (width 0.2) (layer "F.Cu") (net "SIG_DN1"))\n'
                '\t(via (at 15 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "SIG_DP1"))\n'
                ')\n',
                encoding="utf-8",
            )
            drc_mock = {
                "violations": [
                    {"severity": "error", "type": "clearance", "items": [{"description": "Zone [GND] on In1.Cu"}]},
                    {"severity": "error", "type": "annular_width", "items": [{"description": "Via [SIG_DP1]"}]},
                ],
                "unconnected_items": [
                    {"description": "Missing connection", "items": [
                        {"description": "Pad 1 [SIG_X] of U1", "pos": {"x": 17.0, "y": 12.1}},
                        {"description": "Pad 2 [SIG_X] of U2", "pos": {"x": 20.0, "y": 12.1}},
                    ]},
                ],
            }
            sc = kicad_ipc_helpers.compute_route_scorecard(p, drc_data=drc_mock)
            self.assertEqual(sc["total_vias"], 1)
            self.assertGreater(sc["signal_b_pct"], 0.0)
            self.assertEqual(len(sc["diff_pairs"]), 1)
            self.assertGreater(sc["diff_pairs"][0]["skew_mm"], 10.0)
            self.assertEqual(sc["drc"]["errors_zone"], 1)
            self.assertEqual(sc["drc"]["errors_non_zone"], 1)
            self.assertEqual(sc["drc"]["unconnected_non_gnd"], 1)
            self.assertIn("SIG_DN1", sc["drc"]["unconnected_details"][0]["nearest_track"])
            txt = kicad_ipc_helpers.format_route_scorecard(sc)
            self.assertIn("Scorecard (trial.kicad_pcb)", txt)

            # Verify --hide-zone-errors ignores zone clearance errors for --fail-on-error
            drc_payload = {
                "violations": [
                    {"severity": "error", "type": "clearance", "description": "zone", "items": [{"description": "Zone [GND]"}]},
                ],
                "unconnected_items": [],
            }

            def fake_run(cmd, capture_output=True, text=True):
                out_idx = cmd.index("--output") + 1
                Path(cmd[out_idx]).write_text(json.dumps(drc_payload), encoding="utf-8")
                return mock.Mock(returncode=0, stdout="", stderr="")

            drc_args = argparse.Namespace(
                pcb=p, schematic_parity=False, json_out=None, max_items=10,
                hide_zone_errors=True, fail_on_error=True,
            )
            buf = io.StringIO()
            with mock.patch.object(kicad_ipc_helpers, "find_kicad_cli", return_value="kicad-cli.exe"):
                with mock.patch.object(kicad_ipc_helpers.subprocess, "run", side_effect=fake_run):
                    with contextlib.redirect_stdout(buf):
                        kicad_ipc_helpers.cmd_drc(drc_args)
            self.assertIn("0 non-zone, 1 zone", buf.getvalue())

    def test_capped_via_parsing_and_auto_power_widths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "p.kicad_pcb"
            pro = Path(tmp) / "p.kicad_pro"
            pro.write_text(json.dumps({
                "net_settings": {
                    "classes": [
                        {"name": "Default", "priority": 99, "track_width": 0.2},
                        {"name": "Power_High", "priority": 0, "track_width": 0.8},
                        {"name": "Power_Logic", "priority": 1, "track_width": 0.4},
                    ],
                    "netclass_patterns": [
                        {"netclass": "Power_High", "pattern": "*12 V*"},
                        {"netclass": "Power_Logic", "pattern": "3.3 V*"},
                    ],
                },
            }), encoding="utf-8")
            p.write_text(
                '(kicad_pcb\n'
                '\t(footprint "R" (at 10 10 0) (property "Reference" "R1") (pad "1" smd rect (at 0 0) (net "5 V")))\n'
                '\t(segment (start 10 10) (end 15 10) (width 0.2) (layer "F.Cu") (net "5 V"))\n'
                '\t(via (at 10 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (capping yes) (filling yes) (net "5 V"))\n'
                ')\n',
                encoding="utf-8",
            )
            auto_pw = kicad_ipc_helpers.load_project_power_widths(p, ["/PWR/12 V High", "3.3 V", "5 V"])
            self.assertEqual(auto_pw, ([0.8, 0.4, 0.4], ["5 V"]))
            sc = kicad_ipc_helpers.compute_route_scorecard(p)
            self.assertEqual(sc["total_vias"], 1)
            self.assertEqual(sc["via_in_pad_sites"], 1)
            self.assertEqual(len(sc["power_width_issues"]), 1)
            self.assertEqual(sc["power_width_issues"][0]["net"], "5 V")
            self.assertIn("Thin power rails:", kicad_ipc_helpers.format_route_scorecard(sc))

    def test_power_pour_cli_and_route_preflight_helpers(self) -> None:
        self.assertIn("add-power-pour", pcb.IPC_VERBS)
        self.assertIn("add-power-pour", pcb.MUTATING_VERBS)
        self.assertIn("add-power-pour", pcb.PCB_ARG_VERBS)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "b.kicad_pcb"
            dru = Path(tmp) / "b.kicad_dru"
            dru.write_text(
                '(version 1)\n'
                '(rule "Power_High_to_USB_Isolation"\n'
                '  (constraint clearance (min 0.4mm))\n'
                '  (condition "A.NetName == \'Net-(J6-DP1)\' && B.NetName == \'12 V\'"))\n',
                encoding="utf-8",
            )
            pads = "".join(
                f'\t\t(pad "{i}" smd rect (at {i * 0.5:.2f} 0) (size 0.3 0.8) (layers "F.Cu") (net "SIG{i}"))\n'
                for i in range(1, 10)
            )
            p.write_text(
                '(kicad_pcb\n'
                f'\t(footprint "QFP" (at 10 10 0) (property "Reference" "U2")\n{pads}\t)\n'
                '\t(zone (net_name "GND") (layer "In1.Cu") (clearance 0.25) (min_thickness 0.2))\n'
                ')\n',
                encoding="utf-8",
            )
            dru_warns = kicad_ipc_helpers.check_dru_mixed_groups(p, ["Net-(J6-DP1)", "/stm32/NRST"])
            self.assertEqual(len(dru_warns), 1)
            self.assertIn("Power_High_to_USB_Isolation", dru_warns[0])
            self.assertEqual(kicad_ipc_helpers.check_dru_mixed_groups(p, ["/stm32/NRST", "SWCLK"]), [])

            gnd_warns = kicad_ipc_helpers.check_gnd_pour_fanout_clearance(p)
            self.assertEqual(len(gnd_warns), 1)
            self.assertIn("U2(0.50mm)", gnd_warns[0])

        fake_stdout = (
            'router: WARNING: plane web under U2 (0.5mm pitch)\n'
            'router: Hint: 2 of this net\'s 2 pad(s) sit off the 0.1 mm grid\n'
            'router: JSON_SUMMARY: {"successful": 4, "failed": 0, "multipoint_edges_failed": 3, '
            '"rescue": {"recovered": ["12 V", "5 V"]}, "failed_single": [], "open_single": []}\n'
        )
        summary = kicad_ipc_helpers.summarize_krt_stdout(fake_stdout)
        self.assertEqual(summary["routed"], 4)
        self.assertEqual(summary["mp_edges_failed"], 3)
        self.assertEqual(summary["rescued"], ["12 V", "5 V"])
        self.assertEqual(summary["plane_web_refs"], ["U2"])
        self.assertEqual(summary["off_grid_hints"], 1)

        rt_args = argparse.Namespace(
            nets=["A"], layers=["F.Cu", "B.Cu"], track_width=None, force_reroute=False,
            power_nets=[], power_nets_widths=[], ordering=None, grid_step=0.05,
            via_cost=None, via_size=0.6, via_drill=0.3, bus=False,
            length_match_groups=[], length_match_tolerance=None,
            fab_tier="standard", escalation="off", strict_sizes=False,
        )
        cmd = kicad_ipc_helpers.build_route_command(rt_args, "py", Path("route.py"), Path("in.kicad_pcb"), Path("out.kicad_pcb"))
        self.assertIn("--grid-step", cmd)
        self.assertEqual(cmd[cmd.index("--grid-step") + 1], "0.05")

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "auditing-pcb-design" / "scripts"))
        import layout_checks
        txt = layout_checks.format_geometry_summary({
            "power_polygons": {"trace_only": ["12 V", "5 V"]},
            "power_pour_bridges": [{"net": "12 V", "len_mm": 60.5}],
            "copper_balance": {"by_layer_pct": {"F.Cu": 7.8, "B.Cu": 2.9}},
        })
        self.assertIn("PourBridges=1", txt)
        self.assertIn("TraceOnlyPwr=2", txt)
        self.assertIn("Cu(F/B)=7.8/2.9%", txt)


if __name__ == "__main__":
    unittest.main()
