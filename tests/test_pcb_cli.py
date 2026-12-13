#!/usr/bin/env python3
"""Tests for the harness-agnostic workflow entrypoint (.agents/pcb.py)."""

from __future__ import annotations

import argparse
import contextlib
import io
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
            with mock.patch.object(pcb, "backup_pcb", return_value=None) as backup_fn:
                with mock.patch.object(pcb.subprocess, "run", return_value=mock.Mock(returncode=0)) as runner:
                    code, _ = run_cli(pcb.cmd_edit, namespace)
        self.assertEqual(code, 0)
        backup_fn.assert_called_once_with(Path(pcb.resolve_target("drc", ["float"])[0]))
        runner.assert_called_once()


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
        for flag in ("--fab-tier", "standard", "--escalation", "off", "--no-fix-drc-settings"):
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


if __name__ == "__main__":
    unittest.main()
