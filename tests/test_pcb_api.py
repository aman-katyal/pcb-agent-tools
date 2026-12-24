#!/usr/bin/env python3
"""Unit tests for pcb_api runtime, geometry, backends, reports, schematic, and runner."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from pcb_api import (  # noqa: E402
    BoardSession,
    KipyBackend,
    PcbnewBackend,
    ReadOnlyError,
    ReadOnlyKToolsBackend,
    geometry,
    load_drc,
    load_erc,
    reports,
    runner,
    runtime,
    schematic,
    semantic_diff,
)
from pcb_api.board import _local_to_board  # noqa: E402


class RuntimeTests(unittest.TestCase):
    def test_resolve_board_key(self) -> None:
        key, path = runtime.resolve_board_key("float")
        self.assertEqual(key, "float")
        self.assertEqual(path.suffix, ".kicad_pcb")
        self.assertTrue(path.is_file())

    def test_resolve_explicit_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "custom.kicad_pcb"
            p.write_text("(kicad_pcb)\n", encoding="utf-8")
            key, resolved = runtime.resolve_board_key(p)
            self.assertIsNone(key)
            self.assertEqual(resolved, p.resolve())

    def test_find_kicad_tools_exist(self) -> None:
        cli = runtime.find_kicad_cli(required=False)
        py = runtime.find_kicad_python(required=False)
        if cli is not None:
            self.assertTrue(cli.is_file())
        if py is not None:
            self.assertTrue(py.is_file())


class GeometryTests(unittest.TestCase):
    def test_seg_and_box_helpers(self) -> None:
        self.assertAlmostEqual(geometry.pt_seg_dist(5.0, 3.0, 0.0, 0.0, 10.0, 0.0), 3.0)
        self.assertEqual(geometry.seg_seg_dist(0, 0, 10, 10, 0, 10, 10, 0), 0.0)
        self.assertAlmostEqual(geometry.box_gap((0, 0, 1, 1), (4, 5, 6, 6)), 5.0)
        self.assertAlmostEqual(geometry.rect_overlap_frac((0, 0, 2, 2), (1, 0, 3, 2)), 0.5)
        self.assertEqual(geometry.box_union([(1, 2, 3, 4), (0, 5, 2, 6)]), (0, 2, 3, 6))

    def test_chamfer_and_mst(self) -> None:
        pts = geometry.chamfer_rect_pts(0, 0, 10, 10, 1.0)
        self.assertEqual(len(pts), 8)
        self.assertEqual(len(geometry.chamfer_rect_pts(0, 0, 10, 10, 0.0)), 4)
        self.assertAlmostEqual(geometry.manhattan_mst_len([(0, 0), (3, 0), (3, 4)]), 7.0)

    def test_local_to_board_transform(self) -> None:
        # 90 deg CCW in KiCad screen-up rotates +x toward -y on Y-down canvas
        x, y = _local_to_board(10.0, 20.0, 90.0, 2.0, 0.0)
        self.assertAlmostEqual(x, 10.0, places=3)
        self.assertAlmostEqual(y, 18.0, places=3)


class ReadOnlyBackendTests(unittest.TestCase):
    @unittest.skipUnless(runtime.has_kicad_tools(), "kicad-tools not installed")
    def test_reads_float_board_and_blocks_mutations(self) -> None:
        from kicad_tools.schema.pcb import PCB

        _, pcb_path = runtime.resolve_board_key("float")
        raw = PCB.load(pcb_path)
        session = BoardSession(ReadOnlyKToolsBackend(pcb_path))
        fps = session.footprints()
        self.assertEqual(len(fps), len(raw.footprints))
        self.assertEqual(len(session.tracks()), len(raw.segments))
        self.assertEqual(len(session.vias()), len(raw.vias))
        self.assertEqual(len(session.zones()), len(raw.zones))
        with self.assertRaises(ReadOnlyError):
            session.move_fp(fps[0].ref, 0.0, 0.0)
        with self.assertRaises(ReadOnlyError):
            session.add_via("GND", 0.0, 0.0)
        with self.assertRaises(ReadOnlyError):
            session.refill_zones()

    def test_route_rejects_wildcard(self) -> None:
        fake = mock.MagicMock(spec=ReadOnlyKToolsBackend)
        fake.read_only = False
        fake.path = Path("demo.kicad_pcb")
        session = BoardSession(fake)
        with self.assertRaises(ValueError):
            session.route(["*"])


class PcbnewSwigGuardTests(unittest.TestCase):
    def test_resolve_net_code_falls_back_from_raw_swig(self) -> None:
        class RawSwigObj:
            pass

        fake_track = SimpleNamespace(GetNetname=lambda: "GND", GetNetCode=lambda: 7)
        fake_board = SimpleNamespace(
            FindNet=lambda name: RawSwigObj(),
            GetTracks=lambda: [fake_track],
            GetFootprints=lambda: [],
        )
        backend = PcbnewBackend(Path("demo.kicad_pcb"), read_only=False, board=fake_board)
        self.assertEqual(backend.resolve_net_code("GND"), 7)
        self.assertEqual(backend.safe_net_name(SimpleNamespace(GetNetCode=lambda: 7)), "GND")
        with self.assertRaises(RuntimeError):
            backend.safe_net_name(RawSwigObj())

    def test_via_get_width_passes_top_layer(self) -> None:
        seen_layers: list = []

        def fake_get_width(layer=None):
            if layer is None:
                raise AssertionError("PCB_VIA.GetWidth() called without layer argument")
            seen_layers.append(layer)
            return 600_000

        fake_via = SimpleNamespace(
            GetClass=lambda: "PCB_VIA",
            GetNetname=lambda: "GND",
            GetNetCode=lambda: 1,
            GetPosition=lambda: SimpleNamespace(x=10_000_000, y=20_000_000),
            GetWidth=fake_get_width,
            GetDrillValue=lambda: 300_000,
            TopLayer=lambda: 0,
            BottomLayer=lambda: 31,
        )
        fake_board = SimpleNamespace(
            GetTracks=lambda: [fake_via],
            GetLayerName=lambda lid: "F.Cu" if lid == 0 else "B.Cu",
            Remove=lambda _item: None,
        )
        fake_pn = SimpleNamespace(ToMM=lambda nm: nm / 1_000_000.0)
        backend = PcbnewBackend(Path("demo.kicad_pcb"), read_only=False, board=fake_board)
        backend._pcbnew = fake_pn
        vias = backend.vias()
        self.assertEqual(len(vias), 1)
        self.assertEqual(vias[0].size, 0.6)
        self.assertEqual(backend.remove_vias(lambda v: v.net == "GND"), 1)
        self.assertEqual(seen_layers, [0, 0])


class KipyBackendTests(unittest.TestCase):
    def test_commit_and_rollback(self) -> None:
        calls: list[str] = []
        fp = SimpleNamespace(
            reference_field=SimpleNamespace(text=SimpleNamespace(value="R1")),
            value_field=SimpleNamespace(text=SimpleNamespace(value="10k")),
            position=SimpleNamespace(x=0, y=0),
            orientation=SimpleNamespace(degrees=0.0),
            layer=1,
        )
        fake_board = SimpleNamespace(
            begin_commit=lambda: (calls.append("begin"), "tok")[1],
            push_commit=lambda c, msg: calls.append(f"push:{c}:{msg}"),
            save=lambda: calls.append("save"),
            drop_commit=lambda c: calls.append(f"drop:{c}"),
            get_footprints=lambda: [fp],
            update_items=lambda items: calls.append(f"update:{len(items)}"),
            get_layer_name=lambda lid: "F.Cu",
        )
        with mock.patch.dict(
            sys.modules,
            {
                "kipy": SimpleNamespace(KiCad=object),
                "kipy.geometry": SimpleNamespace(
                    Angle=SimpleNamespace(from_degrees=lambda d: d),
                    Vector2=SimpleNamespace(from_xy=lambda x, y: (x, y)),
                ),
            },
        ):
            session = BoardSession(KipyBackend(Path("demo.kicad_pcb"), read_only=False, board=fake_board))
            session.move_fp("R1", 12.5, 34.0, rot=90.0)
            self.assertTrue(session.dirty)
            session.commit("move R1")
            self.assertEqual(calls, ["begin", "update:1", "push:tok:move R1", "save"])
            session.move_fp("R1", 1.0, 2.0)
            session.rollback()
            self.assertEqual(calls[-1], "drop:tok")


class ReportsAndSchematicTests(unittest.TestCase):
    def test_drc_erc_filter_and_semantic_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            drc_p = Path(td) / "drc.json"
            drc_p.write_text(
                json.dumps(
                    {
                        "date": "2026-12-22",
                        "violations": [
                            {"severity": "error", "type": "shorting_items", "description": "Short on GND", "items": []},
                            {"severity": "warning", "type": "silk_over_copper", "description": "Silk", "items": []},
                        ],
                        "unconnected_items": [],
                        "schematic_parity": [],
                    }
                ),
                encoding="utf-8",
            )
            rep = load_drc(drc_p)
            self.assertEqual(len(rep.errors), 1)
            self.assertEqual(len(rep.filter(types={"shorting_items"})), 1)
            self.assertEqual(len(rep.filter(text="silk")), 1)

            erc_p = Path(td) / "erc.json"
            erc_p.write_text(
                json.dumps(
                    {
                        "date": "2026-12-22",
                        "sheets": [
                            {
                                "path": "/pwr/",
                                "violations": [
                                    {"severity": "warning", "type": "lib_symbol_mismatch", "description": "Mismatch", "items": []}
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            erc = load_erc(erc_p)
            self.assertEqual(len(erc.filter(sheet="pwr")), 1)

            net_a = Path(td) / "a.net"
            net_b = Path(td) / "b.net"
            net_a.write_text(
                '(export (components (comp (ref "R1") (value "10k") (footprint "R_0603"))) '
                '(nets (net (code "1") (name "GND") (node (ref "R1") (pin "2")))))',
                encoding="utf-8",
            )
            net_b.write_text(
                '(export (components (comp (ref "R1") (value "4.7k") (footprint "R_0603")) '
                '(comp (ref "R2") (value "1k") (footprint "R_0603"))) '
                '(nets (net (code "1") (name "GND") (node (ref "R1") (pin "2")) (node (ref "R2") (pin "2")))))',
                encoding="utf-8",
            )
            same = semantic_diff(net_a, net_a)
            self.assertFalse(same.has_changes)
            diff = semantic_diff(net_a, net_b)
            self.assertEqual(diff.added_refs, ("R2",))
            self.assertEqual(len(diff.changed_components), 1)
            self.assertEqual(diff.changed_nets[0]["added_pins"], ["R2.2"])

    def test_replace_exact_asserts_count(self) -> None:
        txt = '(symbol (property "Value" "10k"))'
        self.assertIn('"4.7k"', schematic.replace_exact(txt, '"10k"', '"4.7k"'))
        with self.assertRaises(ValueError):
            schematic.replace_exact(txt, '"missing"', '"x"')
        with self.assertRaises(ValueError):
            schematic.replace_exact(txt, '"', '')


class RunnerTests(unittest.TestCase):
    def test_dry_run_never_modifies_board_and_exception_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, real_pcb = runtime.resolve_board_key("float")
            tmp_pcb = Path(td) / "copy.kicad_pcb"
            tmp_pcb.write_bytes(real_pcb.read_bytes())
            orig_hash = hashlib.sha256(tmp_pcb.read_bytes()).hexdigest()

            ro_script = Path(td) / "ro.py"
            ro_script.write_text(
                "def run(session):\n"
                "    return {'fps': len(session.footprints())}\n",
                encoding="utf-8",
            )
            if runtime.has_kicad_tools():
                rc = runner.execute_script(ro_script, tmp_pcb, backend="read", apply=False, emit_json=False)
                self.assertEqual(rc, 0)
                self.assertEqual(hashlib.sha256(tmp_pcb.read_bytes()).hexdigest(), orig_hash)

            fail_script = Path(td) / "boom.py"
            fail_script.write_text(
                "def run(session):\n"
                "    raise RuntimeError('intentional failure')\n",
                encoding="utf-8",
            )
            if runtime.has_kicad_tools():
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc = runner.execute_script(fail_script, tmp_pcb, backend="read", apply=False, emit_json=False)
                self.assertEqual(rc, 1)
                self.assertEqual(hashlib.sha256(tmp_pcb.read_bytes()).hexdigest(), orig_hash)

    def test_pcb_cli_run_parses_flags_after_target(self) -> None:
        import pcb

        with tempfile.TemporaryDirectory() as td:
            _, real_pcb = runtime.resolve_board_key("float")
            tmp_pcb = Path(td) / "copy.kicad_pcb"
            tmp_pcb.write_bytes(real_pcb.read_bytes())
            script = Path(td) / "noop.py"
            script.write_text("def run(session): return {'ok': True}\n", encoding="utf-8")

            captured: dict = {}

            def fake_run(cmd, **_kwargs):
                captured["cmd"] = cmd
                return SimpleNamespace(returncode=0)

            with mock.patch.object(pcb.subprocess, "run", side_effect=fake_run), mock.patch.object(
                pcb, "build_check_run", return_value=SimpleNamespace(failed=False)
            ):
                rc = pcb.main(["run", str(script), str(tmp_pcb), "--backend", "pcbnew", "--apply", "--no-backup", "--refill", "--verify", "--", "--foo", "bar"])
            self.assertEqual(rc, 0)
            cmd = captured["cmd"]
            self.assertIn("--apply", cmd)
            self.assertIn("--refill", cmd)
            self.assertIn("--verify", cmd)
            self.assertEqual(cmd[-3:], ["--", "--foo", "bar"])

    def test_read_backend_origin_and_bbox_match_board_coords(self) -> None:
        if not runtime.has_kicad_tools():
            self.skipTest("kicad-tools not installed")
        _, real_pcb = runtime.resolve_board_key("float")
        from pcb_api.board import ReadOnlyKToolsBackend

        be = ReadOnlyKToolsBackend(real_pcb)
        x0, y0, x1, y1 = be.board_bbox()
        self.assertGreater(x0, 100.0)
        self.assertGreater(y0, 50.0)
        self.assertAlmostEqual(x1 - x0, 76.2, delta=0.5)
        self.assertAlmostEqual(y1 - y0, 76.2, delta=0.5)
        u2 = be.footprints({"U2"})[0]
        self.assertGreater(u2.x, 120.0)
        self.assertGreater(u2.y, 80.0)


if __name__ == "__main__":
    unittest.main()
