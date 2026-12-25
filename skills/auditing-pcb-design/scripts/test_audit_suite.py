#!/usr/bin/env python3
"""
Regression & Canary Test Wall for Purdue ROV PCB Audit Scripts.

Proves two invariants:
  1. True positives (real electrical/layout/BOM defects) are NEVER filtered out.
  2. Known false positives (pad-escape stubs, teardrops, 3.3V logic traces) stay ignored.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[3]
sys.path.insert(0, str(SCRIPTS_DIR))

from audit_board import discover_project  # noqa: E402
from dfm_checks import (  # noqa: E402
    audit_dfm_and_dfa, check_3d_models, check_decoupling_proximity, check_esd_placement,
    check_exposed_pad_paste, check_jlcpcb_dfm, check_mounting_hole_keepout,
    check_test_points, check_tombstoning_risk,
)
from electrical_checks import audit_cross_board, audit_electrical_design, audit_schematics_and_bom  # noqa: E402
from kicad_parse import analyze_pcb, parse_bom  # noqa: E402
from export_jlcpcb import rotation_offset_for  # noqa: E402
from jlcfootprint.boardfile import parse_kicad_pcb  # noqa: E402
from layout_checks import (  # noqa: E402
    audit_layout_quality, check_acute_angles, check_copper_balance, check_diff_pairs, check_netclass_widths,
    check_non_octilinear, check_power_polygons, check_return_path_continuity, check_right_angles,
    check_return_vias, check_signal_width_steps, check_stale_zones, check_switching_loops,
    check_teardrops, check_via_in_pad, parse_pcb_geometry,
)
from verify_digikey_bom import audit_digikey_bom  # noqa: E402
from refill_zones import parse_island_mode  # noqa: E402


def _make_pcb(footprints: str = "", segments: str = "", zones: str = "") -> str:
    return (
        '(kicad_pcb (version 20241229)\n'
        '\t(layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
        f"{footprints}\n{segments}\n{zones}\n)\n"
    )


class TestMustCatchAndMustIgnore(unittest.TestCase):
    def test_long_thin_high_current_trace_caught_while_short_stub_filtered(self) -> None:
        segs = (
            '\t(segment (start 10.0 10.0) (end 13.5 10.0) (width 0.2) (layer "F.Cu") (net "+12V"))\n'
            '\t(segment (start 20.0 20.0) (end 21.2 20.0) (width 0.2) (layer "F.Cu") (net "Net-(U1-SW1)"))\n'
            '\t(segment (start 30.0 30.0) (end 35.0 30.0) (width 0.254) (layer "F.Cu") (net "+3.3V"))\n'
            '\t(segment (start 40.0 40.0) (end 46.0 40.0) (width 0.127) (layer "F.Cu") (net "Net-(U1-BATP)"))\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb = Path(td) / "test.kicad_pcb"
            pcb.write_text(_make_pcb(segments=segs), encoding="utf-8")
            res = analyze_pcb(pcb, {}, 0.5)

        self.assertIn("+12V", res["thin_power_nets"])
        self.assertNotIn("Net-(U1-SW1)", res["thin_power_nets"])
        self.assertNotIn("+3.3V", res["thin_power_nets"])
        self.assertNotIn("Net-(U1-BATP)", res["thin_power_nets"])
        self.assertEqual(len(res["filtered"]["short_power_stubs"]), 1)
        self.assertEqual(res["filtered"]["low_current_rails"], 1)
        self.assertEqual(res["filtered"]["sense_bias_nets"], 1)

    def test_teardrops_skipped_while_real_pours_kept(self) -> None:
        zones = (
            '\t(zone (net "GND") (layer "In1.Cu") (uuid "1"))\n'
            '\t(zone (net "+12V") (layer "F.Cu") (teardrop (enabled yes)) (uuid "2"))\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb = Path(td) / "test.kicad_pcb"
            pcb.write_text(_make_pcb(zones=zones), encoding="utf-8")
            res = analyze_pcb(pcb, {}, 0.5)

        self.assertEqual(res["zones"], [("GND", "In1.Cu")])
        self.assertTrue(res["has_gnd_zone"])
        self.assertEqual(res["filtered"]["teardrop_zones"], 1)

    def test_chained_thin_high_current_segments_caught(self) -> None:
        segs = (
            '\t(segment (start 10.0 10.0) (end 11.5 10.0) (width 0.2) (layer "F.Cu") (net "+12V"))\n'
            '\t(segment (start 11.5 10.0) (end 13.0 10.0) (width 0.2) (layer "F.Cu") (net "+12V"))\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb = Path(td) / "test.kicad_pcb"
            pcb.write_text(_make_pcb(segments=segs), encoding="utf-8")
            res = analyze_pcb(pcb, {}, 0.5)

        self.assertIn("+12V", res["thin_power_nets"])
        self.assertEqual(res["thin_power_nets"]["+12V"]["thin_segments"], 2)

    def test_island_removal_mode_keep_caught(self) -> None:
        zones = (
            '\t(zone (net "GND") (layer "In1.Cu") (uuid "1") (fill yes (island_removal_mode 1)))\n'
            '\t(zone (net "+5V") (layer "F.Cu") (uuid "2") (fill yes (island_removal_mode 0)))\n'
            '\t(zone (net "+12V") (layer "F.Cu") (teardrop (enabled yes)) (uuid "3") (fill yes (island_removal_mode 1)))\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb = Path(td) / "test.kicad_pcb"
            pcb.write_text(_make_pcb(zones=zones), encoding="utf-8")
            res = analyze_pcb(pcb, {}, 0.5)

        self.assertEqual(res["island_mode_keep_zones"], [("GND", "In1.Cu")])

    def test_same_board_molex_power_header_polarity_caught(self) -> None:
        fps = (
            '\t(footprint "Connector_Molex:Molex_Micro-Fit_3.0_43650-0200_1x02_P3.00mm_Horizontal"\n'
            '\t\t(property "Reference" "J5")\n'
            '\t\t(pad "1" thru_hole rect (net "GND"))\n'
            '\t\t(pad "2" thru_hole oval (net "+12V"))\n'
            '\t)\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb = Path(td) / "test.kicad_pcb"
            pcb.write_text(_make_pcb(footprints=fps), encoding="utf-8")
            res = audit_electrical_design(pcb, {})

        self.assertTrue(any("J5" in f and "Pin 1=GND" in f for f in res["findings"]))

    def test_stm32c542_pa9_i2c_sda_and_bq25798_floating_ce_caught(self) -> None:
        fps = (
            '\t(footprint "rov_logic:LQFP48-7X7"\n'
            '\t\t(property "Reference" "U2")\n'
            '\t\t(pad "22" smd rect (net "VCAP"))\n'
            '\t\t(pad "30" smd rect (net "SDA"))\n'
            '\t\t(pad "34" smd rect (net "SWDIO"))\n'
            '\t\t(pad "37" smd rect (net "SWCLK"))\n'
            '\t)\n'
            '\t(footprint "Package_DFN_QFN:Texas_RQM0029A_VQFN-29_4x4mm_P0.4mm"\n'
            '\t\t(property "Reference" "U1")\n'
            '\t\t(property "Value" "BQ25798")\n'
            '\t\t(pad "13" smd rect (net "CE"))\n'
            '\t)\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb = Path(td) / "test.kicad_pcb"
            pcb.write_text(_make_pcb(footprints=fps), encoding="utf-8")
            res = audit_electrical_design(pcb, {})

        joined = "\n".join(res["findings"])
        self.assertIn("U2 pin 30 (PA9) is wired to 'SDA'", joined)
        self.assertIn("U1 pin 13 (CE) net 'CE' has no pull-up/pull-down resistor", joined)

    def test_stm32_lqfp48_and_boot0_and_hv_cap(self) -> None:
        fps = (
            '\t(footprint "rov_logic:LQFP48-7X7"\n'
            '\t\t(property "Reference" "U2")\n'
            '\t\t(property "Value" "STM32C542CCT6")\n'
            '\t\t(pad "34" smd rect (net "PA13"))\n'
            '\t\t(pad "37" smd rect (net "PA14"))\n'
            '\t\t(pad "38" smd rect (net "SWCLK"))\n'
            '\t)\n'
            '\t(footprint "rov_logic:LQFP64"\n'
            '\t\t(property "Reference" "U99")\n'
            '\t\t(property "Value" "STM32F405")\n'
            '\t\t(pad "38" smd rect (net "SWCLK"))\n'
            '\t)\n'
            '\t(footprint "Capacitor_SMD:C_0603_1608Metric"\n'
            '\t\t(property "Reference" "C1")\n'
            '\t\t(pad "1" smd rect (net "BOOT0"))\n'
            '\t\t(pad "2" smd rect (net "+3.3V"))\n'
            '\t)\n'
            '\t(footprint "Capacitor_SMD:C_0603_1608Metric"\n'
            '\t\t(property "Reference" "C2")\n'
            '\t\t(pad "1" smd rect (net "+12V"))\n'
            '\t\t(pad "2" smd rect (net "GND"))\n'
            '\t)\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb = Path(td) / "test.kicad_pcb"
            pcb.write_text(_make_pcb(footprints=fps), encoding="utf-8")
            res = audit_electrical_design(pcb, {"C2": ("10uF", "C_0603")})

        joined = "\n".join(res["findings"])
        self.assertIn("U2 SWCLK is wired to pin 38", joined)
        self.assertIn("U2 pin 22 (VCAP) is unconnected", joined)
        self.assertNotIn("U99", joined)  # Non-LQFP-48 must not false-trigger
        self.assertIn("C1 ties BOOT0 directly to 3.3V", joined)
        self.assertIn("DC-BIAS/VOLTAGE: C2", joined)

    def test_digikey_metric_vs_imperial_and_resistor_regex(self) -> None:
        dk_csv = (
            "Manufacturer Part Number,Description,Availability,Stock Status,Requested Quantity 1,Digi-Key Part Number 1,Unit Price 1,Customer Reference,Reference Designator,Original Part numbers\n"
            "MPN_0201_CAP,CAP CER 0.1UF 25V X7R 0201 (0603 Metric),100,In Stock,1,DK1,0.05,C1,,\n"
            "MPN_RES_0603,RES 100 OHM 1% 1/10W 0603,100,In Stock,1,DK2,0.02,R1,,\n"
            "MPN_RES_OOS,RES 10K OHM 1% 1/10W 0603,0,Normally Stocking,1,DK3,0.02,R2,,\n"
        )
        kbom_csv = (
            '"Refs","Value","Footprint","Qty","DNP"\n'
            '"C1","0.1 uF","Capacitor_SMD:C_0201_0603Metric","1",""\n'
            '"R1","100","Resistor_SMD:R_0603_1608Metric","1",""\n'
            '"R2","10k","Resistor_SMD:R_0603_1608Metric","1",""\n'
        )
        with tempfile.TemporaryDirectory() as td:
            dk = Path(td) / "dk.csv"
            kb = Path(td) / "kb.csv"
            dk.write_text(dk_csv, encoding="utf-8")
            kb.write_text(kbom_csv, encoding="utf-8")
            res = audit_digikey_bom(dk, kb, None)

        self.assertEqual(res["critical"], [])  # 0201 (0603 Metric) on 0201 pad + 100 ohm 1/10W 0603 must NOT false-trigger
        self.assertEqual(len(res["out_of_stock"]), 1)
        self.assertIn("MPN_RES_OOS", res["out_of_stock"][0])


class TestLiveRepoCanaries(unittest.TestCase):
    def test_float_board_defects_resolved_canary(self) -> None:
        float_dir = REPO_ROOT / "X19-Float-Board"
        charger_dir = REPO_ROOT / "X-19-Float-Battery-Charging-Board"
        bom_path = REPO_ROOT / "docs" / "bom.csv"
        if not (float_dir.exists() and charger_dir.exists() and bom_path.exists()):
            self.skipTest("Repo board files not present")

        _, _, pcb_path = discover_project(float_dir)
        bom = parse_bom(bom_path)
        sch_bom = audit_schematics_and_bom(float_dir, bom)
        pcb = analyze_pcb(pcb_path, bom, 0.5)
        elec = audit_electrical_design(pcb_path, bom)
        cross = audit_cross_board(float_dir.name, pcb, elec, charger_dir, discover_project)

        self.assertEqual(sch_bom["placeholder_values"], [])
        self.assertEqual(elec["findings"], [])
        self.assertFalse(any("REVERSE POLARITY" in c for c in cross))

    def test_charger_digikey_bom_canary(self) -> None:
        dk = REPO_ROOT / "docs" / "digikey-bom-charger.csv"
        kb = REPO_ROOT / "docs" / "bom-charger.csv"
        pcb = REPO_ROOT / "X-19-Float-Battery-Charging-Board" / "board-template.kicad_pcb"
        if not (dk.exists() and kb.exists() and pcb.exists()):
            self.skipTest("Charger DigiKey BOM canary files not present")

        res = audit_digikey_bom(dk, kb, pcb)
        joined = "\n".join(res["critical"])
        self.assertIn("CC0603ZRY5V7BB105", joined)
        self.assertIn("CC0603MRX5R8BB106", joined)
        self.assertIn("Footprint mismatch on C21", joined)
        self.assertEqual(len(res["out_of_stock"]), 2)

    def test_charger_board_pa9_sda_and_ce_canary(self) -> None:
        charger_dir = REPO_ROOT / "X-19-Float-Battery-Charging-Board"
        bom_path = REPO_ROOT / "docs" / "bom-charger.csv"
        if not (charger_dir.exists() and bom_path.exists()):
            self.skipTest("Charger board canary files not present")
        _, _, pcb_path = discover_project(charger_dir)
        elec = audit_electrical_design(pcb_path, parse_bom(bom_path))
        joined = "\n".join(elec["findings"])
        self.assertIn("Microcontroller1 pin 30 (PA9) is wired to 'SDA'", joined)
        self.assertIn("U1 pin 13 (CE) net 'CE' has no pull-up/pull-down resistor", joined)


class TestLayoutQualityChecks(unittest.TestCase):
    def test_acute_angles_and_octilinear(self) -> None:
        segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.25, "layer": "F.Cu", "net": "N1"},
            {"x1": 10.0, "y1": 0.0, "x2": 7.0, "y2": 3.0, "width": 0.25, "layer": "F.Cu", "net": "N1"},
            {"x1": 0.0, "y1": 10.0, "x2": 5.0, "y2": 12.0, "width": 0.25, "layer": "F.Cu", "net": "N2"},
        ]
        acute = check_acute_angles(segs)
        self.assertEqual(len(acute), 1)
        self.assertAlmostEqual(acute[0]["angle_deg"], 45.0, delta=0.5)
        non_oct = check_non_octilinear(segs)
        self.assertEqual(len(non_oct), 1)
        self.assertEqual(non_oct[0]["net"], "N2")

    def test_right_angles_are_flagged_only_on_current_carrying_bare_copper(self) -> None:
        segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.6, "layer": "F.Cu", "net": "PWR"},
            {"x1": 10.0, "y1": 0.0, "x2": 10.0, "y2": 10.0, "width": 0.6, "layer": "F.Cu", "net": "PWR"},
            {"x1": 30.0, "y1": 0.0, "x2": 40.0, "y2": 0.0, "width": 0.25, "layer": "F.Cu", "net": "SIG"},
            {"x1": 40.0, "y1": 0.0, "x2": 38.0, "y2": 2.0, "width": 0.25, "layer": "F.Cu", "net": "SIG"},
            {"x1": 0.0, "y1": 20.0, "x2": 10.0, "y2": 20.0, "width": 0.2, "layer": "F.Cu", "net": "NARROW"},
            {"x1": 10.0, "y1": 20.0, "x2": 10.0, "y2": 30.0, "width": 0.2, "layer": "F.Cu", "net": "NARROW"},
        ]
        right = check_right_angles(segs)
        self.assertEqual([hit["net"] for hit in right], ["PWR", "NARROW"])
        self.assertEqual(right[0]["widths_mm"], [0.6])

        vias = [{"x": 10.0, "y": 0.0, "size": 0.6, "drill": 0.3, "net": "PWR"}]
        pads = [
            {"ref": "U1", "pad": "1", "x": 40.0, "y": 0.0, "net": "SIG"},
            {"ref": "U2", "pad": "1", "x": 10.0, "y": 20.0, "net": "NARROW"},
        ]
        self.assertEqual(check_right_angles(segs, vias=vias, pads=pads), [])
        self.assertEqual(check_acute_angles(segs, vias=vias, pads=pads), [])

        # Degree-3 T-junction (collinear trunk + perpendicular tap) is exempt from right_angles
        t_segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.4, "layer": "F.Cu", "net": "3.3 V"},
            {"x1": 10.0, "y1": 0.0, "x2": 20.0, "y2": 0.0, "width": 0.4, "layer": "F.Cu", "net": "3.3 V"},
            {"x1": 10.0, "y1": 0.0, "x2": 10.0, "y2": 5.0, "width": 0.4, "layer": "F.Cu", "net": "3.3 V"},
        ]
        self.assertEqual(check_right_angles(t_segs), [])

        # Degree-3 octilinear Y-junction (135/135/90 deg) is also exempt from right_angles
        y_segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.4, "layer": "F.Cu", "net": "3.3 V"},
            {"x1": 10.0, "y1": 0.0, "x2": 12.0, "y2": 2.0, "width": 0.4, "layer": "F.Cu", "net": "3.3 V"},
            {"x1": 10.0, "y1": 0.0, "x2": 12.0, "y2": -2.0, "width": 0.4, "layer": "F.Cu", "net": "3.3 V"},
        ]
        self.assertEqual(check_right_angles(y_segs), [])

    def test_excessive_vias_detours_and_fragmented_traces(self) -> None:
        from layout_checks import check_excessive_vias, check_fragmented_traces, check_route_detours

        pads = [{"x": 0.0, "y": 0.0, "net": "SIG"}, {"x": 20.0, "y": 0.0, "net": "SIG"}]
        vias = [{"x": float(i), "y": 0.0, "net": "SIG"} for i in range(1, 5)]
        self.assertEqual(len(check_excessive_vias(vias, pads)), 1)
        self.assertEqual(check_excessive_vias(vias[:2], pads), [])

        detour_segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 0.0, "y2": 20.0, "width": 0.2, "layer": "F.Cu", "net": "SIG"},
            {"x1": 0.0, "y1": 20.0, "x2": 20.0, "y2": 20.0, "width": 0.2, "layer": "F.Cu", "net": "SIG"},
            {"x1": 20.0, "y1": 20.0, "x2": 20.0, "y2": 0.0, "width": 0.2, "layer": "F.Cu", "net": "SIG"},
        ]
        self.assertEqual(len(check_route_detours(detour_segs, pads)), 1)

        frag_segs = [
            {"x1": float(i), "y1": 0.0, "x2": float(i + 1), "y2": 0.0, "width": 0.2, "layer": "F.Cu", "net": "SIG"}
            for i in range(25)
        ]
        self.assertEqual(len(check_fragmented_traces(frag_segs)), 1)

    def test_collinear_chains_and_close_via_pairs(self) -> None:
        from layout_checks import check_close_via_pairs, check_collinear_chains

        segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 5.0, "y2": 0.0, "width": 0.25, "layer": "F.Cu", "net": "SIG"},
            {"x1": 5.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.25, "layer": "F.Cu", "net": "SIG"},
        ]
        self.assertEqual(check_collinear_chains(segs)[0]["pairs"], 1)
        vias = [{"x": 10.0, "y": 10.0, "net": "SIG"}, {"x": 11.5, "y": 10.0, "net": "SIG"}]
        self.assertEqual(len(check_close_via_pairs(vias)), 1)

    def test_island_mode_names_and_integers_map_to_pcbnew_enums(self) -> None:
        self.assertEqual(parse_island_mode("always"), 0)
        self.assertEqual(parse_island_mode("never"), 1)
        self.assertEqual(parse_island_mode("area"), 2)
        self.assertEqual(parse_island_mode("unchanged"), -1)
        self.assertEqual(parse_island_mode("0"), 0)
        self.assertEqual(parse_island_mode("-1"), -1)
        with self.assertRaises(Exception):
            parse_island_mode("bogus")

    def test_diff_pair_skew_and_via_in_pad(self) -> None:
        segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.25, "layer": "F.Cu", "net": "USB_DP1"},
            {"x1": 0.0, "y1": 2.0, "x2": 15.0, "y2": 2.0, "width": 0.25, "layer": "B.Cu", "net": "USB_DN1"},
        ]
        vias = [{"x": 5.0, "y": 2.0, "size": 0.6, "drill": 0.3, "net": "USB_DN1"}]
        dps = check_diff_pairs(segs, vias)
        self.assertEqual(len(dps), 1)
        self.assertEqual(dps[0]["skew_mm"], 5.0)
        self.assertEqual((dps[0]["pos_vias"], dps[0]["neg_vias"]), (0, 1))
        self.assertTrue(dps[0]["layer_mismatch"])
        self.assertTrue(dps[0]["via_mismatch"])

        # Same-layer diff pair with a third-net via between traces
        segs_par = [
            {"x1": 0.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.2, "layer": "F.Cu", "net": "USB_DP1"},
            {"x1": 0.0, "y1": 0.8, "x2": 10.0, "y2": 0.8, "width": 0.2, "layer": "F.Cu", "net": "USB_DN1"},
        ]
        intr = [{"x": 5.0, "y": 0.4, "size": 0.6, "drill": 0.3, "net": "GND"}]
        dps2 = check_diff_pairs(segs_par, intr, dielectric_h_mm=0.08)
        self.assertFalse(dps2[0]["layer_mismatch"])
        self.assertEqual(len(dps2[0]["intruders"]), 1)
        # Edge gap = 0.8 - 0.2 = 0.6 mm > 2 * 0.2 mm; width 0.2 mm > 2 * 0.08 mm
        self.assertTrue(dps2[0]["gap_exceeds_2w"])
        self.assertTrue(dps2[0]["width_exceeds_2h"])

        segs_tight = [
            {"x1": 0.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.2, "layer": "F.Cu", "net": "USB_DP1"},
            {"x1": 0.0, "y1": 0.45, "x2": 10.0, "y2": 0.45, "width": 0.2, "layer": "F.Cu", "net": "USB_DN1"},
        ]
        dps3 = check_diff_pairs(segs_tight, [], dielectric_h_mm=0.15)
        self.assertFalse(dps3[0]["gap_exceeds_2w"])
        self.assertFalse(dps3[0]["width_exceeds_2h"])

        pads = [{"ref": "C1", "pad": "1", "x": 5.0, "y": 2.0, "net": "USB_DN1"}]
        self.assertEqual(len(check_via_in_pad(pads, vias)), 1)
        pads_off = [{"ref": "C1", "pad": "1", "x": 6.0, "y": 2.0, "net": "USB_DN1"}]
        self.assertEqual(len(check_via_in_pad(pads_off, vias)), 0)

    def test_esd_vias_and_silk_orientations(self) -> None:
        from dfm_checks import check_esd_vias, check_silk_orientations

        fps = [
            {"ref": "J6", "value": "USB4105", "fpid": "Connector:USB_C", "x": 0.0, "y": 0.0, "nets": {"1": "DP"}},
            {"ref": "U11", "value": "USBLC6-2SC6", "fpid": "Package:SOT-23-6", "x": 0.0, "y": 6.0, "nets": {"1": "DP"}},
        ]
        all_pads = [
            {"ref": "J6", "pad": "1", "x": 0.0, "y": 0.0, "net": "DP"},
            {"ref": "U11", "pad": "1", "x": 0.0, "y": 6.0, "net": "DP"},
        ]
        bad_vias = [{"x": 0.2, "y": 3.0, "net": "DP"}]
        good_vias = [{"x": 0.2, "y": 10.0, "net": "DP"}]
        self.assertEqual(len(check_esd_vias(all_pads, fps, bad_vias)), 1)
        self.assertEqual(check_esd_vias(all_pads, fps, good_vias), [])

        ok_pcb = (
            '(gr_text "A" (at 10 10 0) (layer "F.SilkS"))\n'
            '(gr_text "B" (at 12 10 90) (layer "F.SilkS"))\n'
            '(gr_text "C" (at 14 10 180) (layer "F.SilkS"))\n'
        )
        bad_pcb = ok_pcb + '(gr_text "D" (at 16 10 45) (layer "F.SilkS"))\n'
        self.assertTrue(check_silk_orientations(ok_pcb)["ok"])
        self.assertFalse(check_silk_orientations(bad_pcb)["ok"])

    def test_tee_stubs_and_silk_legend_sizes(self) -> None:
        from dfm_checks import check_silk_legend_sizes
        from layout_checks import check_tee_stubs

        segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.2, "layer": "F.Cu", "net": "SPI_CLK"},
            {"x1": 10.0, "y1": 0.0, "x2": 20.0, "y2": 0.0, "width": 0.2, "layer": "F.Cu", "net": "SPI_CLK"},
            {"x1": 10.0, "y1": 0.0, "x2": 10.0, "y2": 3.5, "width": 0.2, "layer": "F.Cu", "net": "SPI_CLK"},
        ]
        pads = [{"ref": "R1", "pad": "1", "x": 10.0, "y": 3.5, "net": "SPI_CLK"}]
        stubs = check_tee_stubs(segs, pads=pads, high_speed_nets={"SPI_CLK"})
        self.assertEqual(len(stubs), 1)
        self.assertEqual(stubs[0]["end"], "R1.1")
        self.assertEqual(stubs[0]["stub_len_mm"], 3.5)
        self.assertEqual(check_tee_stubs(segs, pads=pads, high_speed_nets={"OTHER"}), [])

        pcb_txt = (
            '(gr_text "OK" (at 1 1 0) (layer "F.SilkS") (effects (font (size 0.8 0.8) (thickness 0.15))))\n'
            '(gr_text "TINY" (at 2 2 0) (layer "F.SilkS") (effects (font (size 0.5 0.5) (thickness 0.12))))\n'
            '(gr_text "HID" (at 3 3 0) (layer "F.SilkS") (hide yes) (effects (font (size 0.4 0.4) (thickness 0.08))))\n'
            '(footprint "X" (property "Reference" "R1" (at 4 4 0) (layer "F.SilkS") (effects (font (size 0.7 0.7) (thickness 0.08)))))\n'
            '(footprint "Y" (property "Reference" "R2" (at 5 5 0) (layer "F.Fab") (effects (font (size 0.4 0.4) (thickness 0.06)))))\n'
        )
        small = check_silk_legend_sizes(pcb_txt)
        self.assertEqual(sorted(s["label"] for s in small), ["R1", "TINY"])

    def test_power_polygons_split(self) -> None:
        zones = [{"net": "12 V", "layers": ["F.Cu"]}]
        segs = [{"x1": 0.0, "y1": 0.0, "x2": 5.0, "y2": 0.0, "width": 0.3, "layer": "F.Cu", "net": "5 V"}]
        res = check_power_polygons(zones, segs)
        self.assertEqual(res["with_outer_polygon"], ["12 V"])
        self.assertEqual(res["trace_only"], ["5 V"])

    def test_signal_width_steps(self) -> None:
        segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 5.0, "y2": 0.0, "width": 0.2, "layer": "F.Cu", "net": "/rf/RF MISO"},
            {"x1": 5.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.25, "layer": "F.Cu", "net": "/rf/RF MISO"},
            {"x1": 0.0, "y1": 2.0, "x2": 5.0, "y2": 2.0, "width": 0.25, "layer": "F.Cu", "net": "3.3 V"},
            {"x1": 5.0, "y1": 2.0, "x2": 10.0, "y2": 2.0, "width": 0.6, "layer": "F.Cu", "net": "3.3 V"},
        ]
        res = check_signal_width_steps(segs)
        self.assertEqual(res, [{"net": "/rf/RF MISO", "widths_mm": [0.2, 0.25]}])

    def test_netclass_return_path_switching_and_rotations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pro = Path(td) / "b.kicad_pro"
            pcb = Path(td) / "b.kicad_pcb"
            pro.write_text('{"net_settings":{"classes":[{"name":"Power","track_width":0.5}],"netclass_patterns":[{"pattern":"12V*","netclass":"Power"}]}}', encoding="utf-8")
            nc = check_netclass_widths(pcb, [{"net": "12V_IN", "layer": "F.Cu", "width": 0.25}])
            self.assertEqual(len(nc), 1)
            self.assertEqual(nc[0]["netclass"], "Power")

        zones = [{"net": "GND", "layers": ["In1.Cu"], "filled_polys": {"In1.Cu": [[(0, 0), (10, 0), (10, 10), (0, 10)]]}}]
        segs = [{"x1": 5.0, "y1": 5.0, "x2": 18.0, "y2": 5.0, "width": 0.25, "layer": "F.Cu", "net": "USB_DP1"}]
        rpc = check_return_path_continuity(zones, segs, max_unreferenced_mm=2.0)
        self.assertEqual(len(rpc), 1)
        self.assertGreater(rpc[0]["unreferenced_mm"], 7.5)

        sw_segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 20.0, "y2": 0.0, "width": 0.5, "layer": "F.Cu", "net": "Net-(U5-SW)"},
            {"x1": 20.0, "y1": 0.0, "x2": 20.0, "y2": 10.0, "width": 0.5, "layer": "F.Cu", "net": "Net-(U5-SW)"},
            {"x1": 0.0, "y1": 0.0, "x2": 20.0, "y2": 10.0, "width": 0.25, "layer": "F.Cu", "net": "SWCLK"},
        ]
        swl = check_switching_loops(sw_segs, [], max_area_mm2=50.0)
        self.assertEqual([x["net"] for x in swl], ["Net-(U5-SW)"])

        off = rotation_offset_for("Package_TO_SOT_SMD:SOT-23-5", "C51118", {"C51118": {"SOT-23-5*": 270.0}}, {"SOT-23*": 180.0})
        self.assertEqual(off, 270.0)

    def test_stale_zones_geom_reuse_and_jlcfootprint(self) -> None:
        stale = check_stale_zones([
            {"net": "GND", "layers": ["B.Cu"], "filled_area_mm2": {"B.Cu": 0.0}},
            {"net": "12 V", "layers": ["F.Cu"], "filled_area_mm2": {"F.Cu": 120.0}},
        ])
        self.assertEqual(stale, [{"net": "GND", "layers": ["B.Cu"]}])

        pcb_txt = _make_pcb(
            footprints='(footprint "R:R_0603" (at 10 10 0) (property "Reference" "R1") (pad "1" smd rect (at -0.8 0) (size 0.8 0.8) (layers "F.Cu")))',
            zones='\t(zone (layer "F.Cu") (keepout (tracks not_allowed)))',
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "g.kicad_pcb"
            p.write_text(pcb_txt, encoding="utf-8")
            lq = audit_layout_quality(p)
            self.assertEqual(lq["stale_zones"], [])
            dfm = audit_dfm_and_dfa(p, geom=lq.pop("_geom"))
            self.assertIn("models_3d", dfm)
            jb = parse_kicad_pcb(str(p))
            self.assertEqual(len(jb), 1)

    def test_teardrops_return_vias_and_copper_balance(self) -> None:
        self.assertEqual(check_teardrops('(zone (teardrop (enabled yes)))'), 1)
        self.assertEqual(check_teardrops('(zone (net "GND"))'), 0)
        self.assertEqual(check_teardrops('(via (at 0 0) (teardrops (best_length_ratio 0.5) (enabled yes)))'), 1)
        self.assertEqual(check_teardrops('(pad "1" smd rect (teardrops (enabled no)))'), 0)

        segs = [
            {"x1": 0.0, "y1": 0.0, "x2": 5.0, "y2": 0.0, "width": 0.25, "layer": "F.Cu", "net": "USB_DP1"},
            {"x1": 5.0, "y1": 0.0, "x2": 10.0, "y2": 0.0, "width": 0.25, "layer": "B.Cu", "net": "USB_DP1"},
        ]
        vias_missing = [{"x": 5.0, "y": 0.0, "size": 0.6, "drill": 0.3, "net": "USB_DP1"}]
        self.assertEqual(len(check_return_vias(segs, vias_missing, max_dist_mm=3.0)), 1)
        vias_ok = vias_missing + [{"x": 6.0, "y": 0.0, "size": 0.6, "drill": 0.3, "net": "GND"}]
        self.assertEqual(len(check_return_vias(segs, vias_ok, max_dist_mm=3.0)), 0)

        zones = [{"net": "12 V", "layers": ["F.Cu"], "filled_area_mm2": {"F.Cu": 500.0}}]
        cb = check_copper_balance(zones, [], outline_area_mm2=1000.0)
        self.assertEqual(cb["by_layer_pct"]["F.Cu"], 50.0)
        self.assertTrue(any("B.Cu" in w for w in cb["warnings"]))

    def test_redundant_fat_traces(self) -> None:
        from layout_checks import check_redundant_fat_traces, check_split_power_zones

        zones = [
            {"net": "GND", "layers": ["In1.Cu"], "filled_area_mm2": {"In1.Cu": 5000.0}, "filled_polys": {}},
            {
                "net": "Net-(J5-Pin_1)",
                "layers": ["F.Cu"],
                "filled_area_mm2": {"F.Cu": 100.0},
                "filled_polys": {"F.Cu": [[(160.0, 125.0), (185.0, 125.0), (185.0, 135.0), (160.0, 135.0)]]},
            },
            {
                "net": "3.3 V",
                "layers": ["B.Cu"],
                "filled_area_mm2": {"B.Cu": 120.0},
                "filled_polys": {
                    "B.Cu": [
                        [(100.0, 80.0), (110.0, 80.0), (110.0, 90.0), (100.0, 90.0)],
                        [(120.0, 80.0), (122.0, 80.0), (122.0, 82.0), (120.0, 82.0)],
                    ]
                },
            },
        ]
        segs = [
            {"net": "GND", "layer": "F.Cu", "x1": 170.0, "y1": 128.0, "x2": 178.0, "y2": 128.0, "width": 2.0},
            {"net": "Net-(J5-Pin_1)", "layer": "F.Cu", "x1": 165.0, "y1": 130.0, "x2": 175.0, "y2": 130.0, "width": 0.6},
            # 0.40mm chopped chain buried inside 3.3 V B.Cu pour -> caught as pour_chain_in_same_net_pour
            {"net": "3.3 V", "layer": "B.Cu", "x1": 102.0, "y1": 85.0, "x2": 104.0, "y2": 85.0, "width": 0.4},
            {"net": "3.3 V", "layer": "B.Cu", "x1": 104.0, "y1": 85.0, "x2": 106.0, "y2": 85.0, "width": 0.4},
            {"net": "SIG_A", "layer": "F.Cu", "x1": 10.0, "y1": 10.0, "x2": 20.0, "y2": 10.0, "width": 0.2},
        ]
        hits = check_redundant_fat_traces(zones, segs)
        kinds = {h["kind"] for h in hits}
        self.assertEqual(kinds, {"outer_gnd_strap", "trace_in_same_net_pour", "pour_chain_in_same_net_pour"})
        splits = check_split_power_zones(zones)
        self.assertEqual([s["net"] for s in splits], ["3.3 V"])

    def test_padless_pour_artifacts_stacked_blobs_and_vbat_polygons(self) -> None:
        from layout_checks import (
            check_overlapping_or_blob_traces,
            check_padless_pour_artifacts,
            check_power_polygons,
        )

        zones = [
            {
                "net": "GND",
                "layers": ["In1.Cu"],
                "filled_area_mm2": {"In1.Cu": 5000.0},
                "filled_polys": {},
            },
            {
                "net": "GND",
                "layers": ["F.Cu", "B.Cu"],
                "filled_area_mm2": {"F.Cu": 2000.0, "B.Cu": 2000.0},
                "filled_polys": {
                    "F.Cu": [[(160.0, 110.0), (175.0, 110.0), (175.0, 125.0), (160.0, 125.0)]],
                    "B.Cu": [[(160.0, 110.0), (175.0, 110.0), (175.0, 125.0), (160.0, 125.0)]],
                },
            },
        ]
        segs_padless = [
            # Padless 2-via GND bridge (matches uploaded orphaned loop) -> MUST FLAG
            {"net": "GND", "layer": "F.Cu", "x1": 166.3, "y1": 118.15, "x2": 168.0, "y2": 118.15, "width": 0.2},
            {"net": "GND", "layer": "B.Cu", "x1": 166.3, "y1": 118.15, "x2": 168.8, "y2": 118.50, "width": 0.4},
            # Real pad-connected GND fanout -> MUST IGNORE
            {"net": "GND", "layer": "F.Cu", "x1": 100.0, "y1": 100.0, "x2": 101.0, "y2": 100.0, "width": 0.25},
        ]
        vias = [
            {"x": 166.3, "y": 118.15, "size": 0.6, "drill": 0.3, "net": "GND"},
            {"x": 168.8, "y": 118.50, "size": 0.6, "drill": 0.3, "net": "GND"},
            {"x": 120.0, "y": 120.0, "size": 0.6, "drill": 0.3, "net": "GND"},  # standalone stitch via (0 segs) -> MUST IGNORE
        ]
        pads = [{"ref": "C1", "pad": "2", "kind": "smd", "x": 100.0, "y": 100.0, "w": 0.8, "h": 0.8, "rot": 0.0, "net": "GND"}]
        padless = check_padless_pour_artifacts(zones, segs_padless, vias, pads)
        self.assertEqual(len(padless), 1)
        self.assertEqual(padless[0]["net"], "GND")
        self.assertEqual(padless[0]["segments"], 2)
        self.assertEqual(padless[0]["vias"], 2)

        # Stacked parallel + oversized >1.2mm non-GND traces (matches Q1-Q2 VBAT_PROT blob) -> MUST FLAG
        # 45/90 deg corner joints + normal 0.80mm power trace -> MUST IGNORE
        blob_segs = [
            {"net": "/PWR/VBAT_PROT", "layer": "B.Cu", "x1": 150.0, "y1": 131.21, "x2": 154.5, "y2": 131.21, "width": 1.50},
            {"net": "/PWR/VBAT_PROT", "layer": "B.Cu", "x1": 150.0, "y1": 130.40, "x2": 154.5, "y2": 130.40, "width": 0.80},
            # Valid 45-deg joint and 0.8mm single trace -> ignored
            {"net": "5 V", "layer": "F.Cu", "x1": 10.0, "y1": 10.0, "x2": 14.0, "y2": 10.0, "width": 0.80},
            {"net": "5 V", "layer": "F.Cu", "x1": 14.0, "y1": 10.0, "x2": 16.0, "y2": 12.0, "width": 0.80},
            {"net": "CUSTOM_RAIL", "layer": "F.Cu", "x1": 20.0, "y1": 10.0, "x2": 24.0, "y2": 10.0, "width": 0.80},
        ]
        obs = check_overlapping_or_blob_traces(blob_segs)
        obs_kinds = [o["kind"] for o in obs]
        self.assertIn("oversized_outer_trace", obs_kinds)
        self.assertIn("stacked_parallel_traces", obs_kinds)
        self.assertEqual(len(obs), 2)

        # VBAT net and Power_High netclass nets caught by check_power_polygons
        pp = check_power_polygons(zones, blob_segs, high_power_nets={"CUSTOM_RAIL"})
        self.assertEqual(pp["trace_only"], ["/PWR/VBAT_PROT", "5 V", "CUSTOM_RAIL"])

    def test_metadata_classifier_copper_graph_and_uniform_findings(self) -> None:
        from layout_checks import (
            CopperGraph,
            classify_board_nets,
            collect_layout_findings,
            find_padless_pour_items,
            format_geometry_summary,
        )

        pro_json = json.dumps({
            "net_settings": {
                "classes": [
                    {"name": "Default", "track_width": 0.2},
                    {"name": "Motor_Bulk", "track_width": 0.9},
                    {"name": "RF_Diff", "track_width": 0.18},
                ],
                "netclass_patterns": [
                    {"pattern": "AUX_RAIL_*", "netclass": "Motor_Bulk"},
                    {"pattern": "LINK_*", "netclass": "RF_Diff"},
                ],
            }
        })
        pcb_txt = _make_pcb(
            footprints=(
                '\t(footprint "Inductor_SMD:L_6060" (at 20 20 0) (property "Reference" "L1") (property "Value" "10uH")\n'
                '\t\t(pad "1" smd rect (at -2 0) (size 2.0 2.0) (net "BUCK_NODE"))\n'
                '\t\t(pad "2" smd rect (at 2 0) (size 2.0 2.0) (net "AUX_RAIL_1"))\n'
                '\t)\n'
            ),
            segments=(
                '\t(segment (start 10 10) (end 15 10) (width 0.3) (layer "F.Cu") (net "AUX_RAIL_1"))\n'
                '\t(segment (start 10 12) (end 14 12) (width 0.18) (layer "F.Cu") (net "LINK_DATA"))\n'
                '\t(segment (start 18 20) (end 22 20) (width 0.5) (layer "F.Cu") (net "BUCK_NODE"))\n'
                '\t(segment (start 50 50) (end 53 50) (width 0.2) (layer "F.Cu") (net "GND"))\n'
                '\t(via (at 50 50) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "GND"))\n'
            ),
            zones='\t(zone (net "GND") (layer "In1.Cu") (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 100 0) (xy 100 100) (xy 0 100))))\n',
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "meta.kicad_pcb"
            p.with_suffix(".kicad_pro").write_text(pro_json, encoding="utf-8")
            p.write_text(pcb_txt, encoding="utf-8")
            lq = audit_layout_quality(p)
            roles = classify_board_nets(lq["_geom"], p)
            self.assertIn("AUX_RAIL_1", roles["high_power"])
            self.assertIn("LINK_DATA", roles["high_speed"])
            self.assertIn("BUCK_NODE", roles["switching"])
            self.assertIn("AUX_RAIL_1", lq["power_polygons"]["trace_only"])
            self.assertEqual(len(lq["netclass_widths"]), 1)
            self.assertEqual(lq["netclass_widths"][0]["net"], "AUX_RAIL_1")
            # Shared graph + include_items returns deletable geometry for prune-padless
            items = find_padless_pour_items(p)
            self.assertEqual(len(items), 1)
            self.assertEqual(len(items[0]["raw_segments"]), 1)
            self.assertEqual(len(items[0]["raw_vias"]), 1)
            # Uniform schema & canonical summary string stay aligned
            self.assertIsInstance(CopperGraph, type)
            summary_str = format_geometry_summary(lq)
            self.assertIn("Netclass=1", summary_str)
            self.assertIn("PadlessStubs=1", summary_str)
            checks_present = {f["check"] for f in collect_layout_findings(lq)}
            self.assertIn("netclass_widths", checks_present)
            self.assertIn("padless_pour_artifacts", checks_present)


class TestDfmAndDfaChecks(unittest.TestCase):
    def test_jlcpcb_dfm_limits(self) -> None:
        segs = [{"width": 0.08}, {"width": 0.11}, {"width": 0.20}]
        vias = [{"size": 0.40, "drill": 0.15}, {"size": 0.50, "drill": 0.30}]
        txt = '(gr_text "X" (at 0 0) (layer "F.SilkS") (effects (font (size 0.5 0.5) (thickness 0.08))))'
        res = check_jlcpcb_dfm(segs, vias, txt)
        self.assertEqual(res["traces_below_0_10mm"], 1)
        self.assertEqual(res["traces_below_0_127mm"], 1)
        self.assertEqual(res["vias_drill_below_0_20mm"], 1)
        self.assertEqual(res["vias_annular_below_0_15mm"], 2)
        self.assertEqual(res["silk_below_jlcpcb_floor"], 1)

    def test_refdes_and_silk_hygiene(self) -> None:
        from dfm_checks import check_refdes_and_silk_hygiene

        pcb_txt = '''
        (footprint "Connector_JST:JST_XH_B2B-XH-A_1x02_P2.50mm_Vertical"
          (at 10 10 0)
          (property "Reference" "R13" (at 0 0 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
          (pad "1" thru_hole rect (at 0 0) (size 1.7 2.0))
          (pad "2" thru_hole oval (at 5 0) (size 1.7 2.0))
        )
        (footprint "Resistor_SMD:R_0603"
          (at 20 20 0)
          (property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
          (pad "1" smd rect (at -0.8 0) (size 0.9 0.9))
          (pad "2" smd rect (at 0.8 0) (size 0.9 0.9))
        )
        (footprint "Capacitor_SMD:C_0603"
          (at 21.2 20 0)
          (property "Reference" "C1" (at 0 -1.5 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
          (pad "1" smd rect (at -0.8 0) (size 0.9 0.9))
          (pad "2" smd rect (at 0.8 0) (size 0.9 0.9))
        )
        '''
        kinds = {h["kind"] for h in check_refdes_and_silk_hygiene(pcb_txt)}
        self.assertIn("connector_refdes_mismatch", kinds)
        self.assertIn("hidden_or_occluded_refdes", kinds)
        self.assertIn("crowded_refdes", kinds)

    def test_tombstoning_esd_and_test_points(self) -> None:
        pcb_txt = _make_pcb(
            footprints=(
                '(footprint "Resistor_SMD:R_0603_1608Metric" (at 10 10 0) (property "Reference" "R1")\n'
                '  (pad "1" smd rect (at -0.8 0)) (pad "2" smd rect (at 0.8 0)))'
            ),
            segments=(
                '(segment (start 9.2 10) (end 5 10) (width 0.8) (layer "F.Cu") (net "12V"))\n'
                '(segment (start 10.8 10) (end 15 10) (width 0.2) (layer "F.Cu") (net "SIG"))'
            ),
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "tomb.kicad_pcb"
            p.write_text(pcb_txt, encoding="utf-8")
            risks = check_tombstoning_risk(p)
            self.assertEqual(len(risks), 1)
            self.assertEqual(risks[0]["ref"], "R1")

        fps_ok = [
            {"ref": "J6", "x": 10.0, "y": 10.0, "value": "USB", "fpid": "USB", "nets": {"1": "DP1"}},
            {"ref": "U11", "x": 15.0, "y": 10.0, "value": "ESD122", "fpid": "DMX3", "nets": {}},
            {"ref": "U2", "x": 30.0, "y": 10.0, "value": "STM32C542", "fpid": "LQFP48", "nets": {}},
            {"ref": "TP1", "x": 5.0, "y": 5.0, "value": "TP", "fpid": "TP", "nets": {}},
        ]
        self.assertTrue(check_esd_placement(fps_ok)["ok"])
        self.assertEqual(check_test_points(fps_ok)["count"], 1)

    def test_keepout_decoupling_ep_paste_and_3d_models(self) -> None:
        pcb_txt = (
            '(kicad_pcb (version 20241229)\n'
            '\t(gr_circle (center 10 10) (end 11.6 10) (layer "Edge.Cuts"))\n'
            '\t(footprint "U:QFN" (at 20 20 0) (property "Reference" "U1")\n'
            '\t\t(pad "9" smd rect (at 0 0) (size 3.0 3.0) (layers "F.Cu" "F.Paste" "F.Mask"))\n'
            '\t)\n'
            '\t(footprint "Connector_Molex:Molex_Micro-Fit" (at 40 40 0) (property "Reference" "J5")\n'
            '\t\t(pad "" np_thru_hole circle (at 0 0) (size 3.0 3.0) (drill 3.0) (layers "*.Cu" "*.Mask"))\n'
            '\t\t(model "J5.step")\n'
            '\t)\n'
            '\t(footprint "R:R0603" (at 30 30 0) (property "Reference" "R1"))\n'
            ')\n'
        )
        mh = check_mounting_hole_keepout(pcb_txt, [
            {"x1": 10.0, "y1": 11.0, "x2": 15.0, "y2": 11.0, "width": 0.25, "layer": "F.Cu", "net": "3.3 V"},
            {"x1": 40.0, "y1": 41.0, "x2": 42.0, "y2": 41.0, "width": 0.5, "layer": "F.Cu", "net": "12 V"},
        ], [], [])
        self.assertEqual(len(mh), 1)
        ep = check_exposed_pad_paste(pcb_txt)
        self.assertEqual(ep, [{"ref": "U1", "size_mm": [3.0, 3.0]}])
        fps = [
            {"ref": "U1", "x": 10.0, "y": 10.0, "value": "IC", "fpid": "IC", "nets": {"1": "3.3 V"}},
            {"ref": "C1", "x": 20.0, "y": 10.0, "value": "100nF", "fpid": "C", "nets": {"1": "3.3 V"}},
        ]
        dp = check_decoupling_proximity(fps)
        self.assertEqual(dp[0]["ic"], "U1")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "m.kicad_pcb"
            p.write_text(pcb_txt, encoding="utf-8")
            m3d = check_3d_models(p, pcb_txt)
            self.assertEqual(m3d["missing"], ["R1", "U1"])
        fps_bad = [
            {"ref": "J6", "x": 10.0, "y": 10.0, "value": "USB", "fpid": "USB", "nets": {"1": "DP1"}},
            {"ref": "U13", "x": 12.0, "y": 10.0, "value": "USBLC6", "fpid": "SOT-23-6", "nets": {"1": "SCL"}},
            {"ref": "U11", "x": 40.0, "y": 10.0, "value": "ESD122", "fpid": "DMX3", "nets": {"1": "DP1"}},
            {"ref": "U2", "x": 20.0, "y": 10.0, "value": "STM32C542", "fpid": "LQFP48", "nets": {}},
        ]
        esd_res = check_esd_placement(fps_bad)
        self.assertFalse(esd_res["ok"])
        self.assertEqual(esd_res["esd_ref"], "U11")
        self.assertEqual(check_test_points(fps_bad)["count"], 0)

        from dfm_checks import check_crystal_proximity, check_mlcc_edge_clearance

        edge_txt = '\t(gr_rect (start 0 0) (end 50 50) (layer "Edge.Cuts"))\n'
        edge_fps = [
            {"ref": "C10", "x": 0.8, "y": 25.0, "nets": {}},
            {"ref": "C11", "x": 5.0, "y": 25.0, "nets": {}},
            {"ref": "U1", "x": 10.0, "y": 10.0, "nets": {"1": "OSC_IN"}},
            {"ref": "Y1", "x": 25.0, "y": 10.0, "nets": {"1": "OSC_IN", "2": "GND"}},
        ]
        self.assertEqual([c["ref"] for c in check_mlcc_edge_clearance(edge_txt, edge_fps)], ["C10"])
        self.assertEqual(check_crystal_proximity(edge_fps)[0]["crystal"], "Y1")


class TestToolingAndBatchCli(unittest.TestCase):
    def test_batch_normalizes_string_and_tuple_ops(self) -> None:
        ipc_dir = Path(__file__).resolve().parents[2] / "editing-kicad-pcb" / "scripts"
        sys.path.insert(0, str(ipc_dir))
        import kicad_ipc_helpers as kih

        ops = kih._normalize_batch_ops([
            {
                "op": "edit-track",
                "net": "3.3 V",
                "width": 0.4,
                "remove": ["B.Cu:1,2->3,4", [5, 6, 7, 8]],
                "add": ["F.Cu:10,20->30,40", [1, 2, 3, 4, 0.5, "B.Cu"]],
                "add_via": ["via:11,22", [33, 44]],
                "remove_via": ["55,66"],
            }
        ])
        self.assertEqual(ops[0]["remove"], [[1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0]])
        self.assertEqual(ops[0]["add"], [[10.0, 20.0, 30.0, 40.0, 0.4, "F.Cu"], [1.0, 2.0, 3.0, 4.0, 0.5, "B.Cu"]])
        self.assertEqual(ops[0]["add_via"], [[11.0, 22.0], [33.0, 44.0]])
        self.assertEqual(ops[0]["remove_via"], [[55.0, 66.0]])
        with self.assertRaises(ValueError):
            kih._normalize_batch_ops([{"op": "edit-track", "net": "GND", "add": ["1,2->3,4"]}])

    def test_pcb_resolve_target_and_nonfatal_post_edit_exit_zero(self) -> None:
        import argparse
        import importlib.util
        from unittest import mock

        pcb_py_path = Path(__file__).resolve().parents[4] / ".agents" / "pcb.py"
        if not pcb_py_path.is_file():
            self.skipTest(".agents/pcb.py not present")
        spec = importlib.util.spec_from_file_location("pcb_wrapper", pcb_py_path)
        pcb_mod = importlib.util.module_from_spec(spec)
        sys.modules["pcb_wrapper"] = pcb_mod
        spec.loader.exec_module(pcb_mod)

        with self.assertRaises(SystemExit):
            pcb_mod.resolve_target("check-via-in-pad", ["float"])
        lc = pcb_mod.resolve_target("layout-check", ["float"])
        self.assertTrue(lc[0].endswith(".kicad_pcb"))
        self.assertEqual(pcb_mod.resolve_target("free-grid", ["--w", "4"]), ["--w", "4"])
        mv = pcb_mod.resolve_target("move-fp", ["R12", "--x", "10", "--y", "20"])
        self.assertTrue(mv[0].endswith(".kicad_pcb") and mv[1] == "R12")
        ld = pcb_mod.resolve_target("live-drc", ["float"])
        self.assertTrue(Path(ld[0]).is_dir())

        args = argparse.Namespace(verb="edit-track", rest=["float", "--net", "5 V", "--apply", "--no-verify"])
        with mock.patch.object(pcb_mod, "build_check_run") as m_chk, mock.patch.object(pcb_mod.subprocess, "run") as m_run:
            m_chk.return_value = mock.Mock(failed=False)
            m_run.return_value = mock.Mock(returncode=0)
            rc = pcb_mod.cmd_edit(args)
        self.assertEqual(rc, 0)

    def test_right_angles_severity_is_warning(self) -> None:
        from layout_checks import collect_layout_findings

        findings = collect_layout_findings({
            "right_angles": [{"net": "3.3 V", "layer": "B.Cu", "x": 152.77, "y": 89.8, "angle_deg": 90.0, "widths_mm": [0.4]}]
        })
        self.assertEqual(findings[0]["severity"], "warning")

    def test_check_power_pour_bridges_flags_outside_segments(self) -> None:
        from layout_checks import check_power_pour_bridges, collect_layout_findings

        zones = [{"net": "12 V", "layers": ["B.Cu"], "filled_polys": {"B.Cu": [[(0, 0), (10, 0), (10, 10), (0, 10)]]}}]
        segs = [
            {"net": "12 V", "layer": "B.Cu", "x1": 2.0, "y1": 2.0, "x2": 8.0, "y2": 2.0, "width": 0.8},
            {"net": "12 V", "layer": "B.Cu", "x1": 10.0, "y1": 5.0, "x2": 22.0, "y2": 5.0, "width": 0.8},
        ]
        hits = check_power_pour_bridges(zones, segs, high_power_nets={"12 V"}, min_bridge_mm=8.0)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["net"], "12 V")
        self.assertAlmostEqual(hits[0]["len_mm"], 12.0, places=2)
        findings = collect_layout_findings({"power_pour_bridges": hits})
        self.assertEqual(findings[0]["kind"], "power_pour_bridge")

    def test_check_fcu_gnd_pour_flags_large_fcu_gnd_with_inner_planes(self) -> None:
        from layout_checks import check_fcu_gnd_pour, collect_layout_findings

        zones_4l = [
            {"net": "GND", "layers": ["In1.Cu"], "filled_area_mm2": {"In1.Cu": 900.0}},
            {"net": "GND", "layers": ["F.Cu"], "filled_area_mm2": {"F.Cu": 450.0}},
        ]
        hits = check_fcu_gnd_pour(zones_4l, outline_area_mm2=1000.0)
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0]["area_pct"], 45.0, places=1)
        findings = collect_layout_findings({"fcu_gnd_pour": hits})
        self.assertEqual(findings[0]["kind"], "fcu_gnd_pour")
        self.assertEqual(findings[0]["severity"], "note")

        zones_2l = [{"net": "GND", "layers": ["F.Cu"], "filled_area_mm2": {"F.Cu": 450.0}}]
        self.assertEqual(check_fcu_gnd_pour(zones_2l, outline_area_mm2=1000.0), [])

    def test_bcu_signal_share_non_orthogonal_passives_and_ep_vias(self) -> None:
        from dfm_checks import check_ep_thermal_vias
        from layout_checks import check_bcu_signal_share, check_non_orthogonal_passives

        segs = [
            {"net": "SIG1", "layer": "F.Cu", "x1": 0.0, "y1": 0.0, "x2": 30.0, "y2": 0.0, "width": 0.2},
            {"net": "SIG2", "layer": "B.Cu", "x1": 0.0, "y1": 0.0, "x2": 30.0, "y2": 0.0, "width": 0.2},
        ]
        self.assertEqual(check_bcu_signal_share(segs)[0]["bcu_pct"], 50.0)

        pcb_txt = """
        (footprint "Resistor_SMD:R_0603" (at 10 10 45)
          (property "Reference" "R1")
        )
        (footprint "QFN-24" (at 20 20 0)
          (property "Reference" "U2")
          (pad "25" smd rect (at 0 0) (size 3.0 3.0) (layers "F.Cu") (net 1 "GND"))
        )
        """
        self.assertEqual([h["ref"] for h in check_non_orthogonal_passives(pcb_txt)], ["R1"])
        self.assertEqual(check_ep_thermal_vias(pcb_txt, [{"x": 20.0, "y": 20.0, "net": "GND"}])[0]["ref"], "U2")
        self.assertEqual(check_ep_thermal_vias(pcb_txt, [{"x": 19.5, "y": 20.0, "net": "GND"}, {"x": 20.5, "y": 20.0, "net": "GND"}]), [])
        pcb_pth = pcb_txt.replace(
            '(pad "25" smd rect (at 0 0) (size 3.0 3.0) (layers "F.Cu") (net 1 "GND"))',
            '(pad "25" smd rect (at 0 0) (size 3.0 3.0) (layers "F.Cu") (net 1 "GND"))\n'
            '          (pad "25" thru_hole circle (at -0.5 0) (size 0.6 0.6) (drill 0.3) (layers "*.Cu") (net 1 "GND"))\n'
            '          (pad "25" thru_hole circle (at 0.5 0) (size 0.6 0.6) (drill 0.3) (layers "*.Cu") (net 1 "GND"))',
        )
        self.assertEqual(check_ep_thermal_vias(pcb_pth, []), [])

    def test_audit_board_helpers_tp_count_and_suffix(self) -> None:
        from audit_board import _tp_count, default_report_names

        self.assertEqual(_tp_count({"test_points": {"count": 7, "refs": ["TP1", "TP2"]}}), 7)
        self.assertEqual(_tp_count({"test_points": ["TP1", "TP2", "TP3"]}), 3)
        erc, _drc, _bom = default_report_names(Path("X-19-Float-Battery-Charging-Board"), Path("docs"), None)
        self.assertEqual(erc.name, "erc-charger-report.json")

    def test_detect_gerber_layers_and_jlcfootprint_cross_check(self) -> None:
        from export_jlcpcb import detect_gerber_layers, verify_cpl_with_jlcfootprint

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pcb_2l = root / "two.kicad_pcb"
            pcb_2l.write_text(
                '(kicad_pcb (version 20241229)\n\t(layers\n\t\t(0 "F.Cu" signal)\n\t\t(31 "B.Cu" signal)\n\t)\n)\n',
                encoding="utf-8",
            )
            self.assertEqual(detect_gerber_layers(pcb_2l), "Edge.Cuts,F.Cu,B.Cu,F.Mask,B.Mask,F.SilkS,B.SilkS,F.Paste")

            pcb_4l = root / "four.kicad_pcb"
            pcb_4l.write_text(
                '(kicad_pcb (version 20241229)\n\t(layers\n\t\t(0 "F.Cu" signal)\n\t\t(1 "In1.Cu" power)\n\t\t(2 "In2.Cu" power)\n\t\t(31 "B.Cu" signal)\n\t)\n'
                '\t(footprint "R_0603" (at 10 10 0) (layer "B.Cu") (property "Reference" "R1")\n'
                '\t\t(pad "1" smd rect (at -0.8 0) (size 0.9 0.9) (layers "B.Cu" "B.Mask" "B.Paste"))\n'
                '\t)\n)\n',
                encoding="utf-8",
            )
            self.assertEqual(
                detect_gerber_layers(pcb_4l),
                "Edge.Cuts,F.Cu,In1.Cu,In2.Cu,B.Cu,F.Mask,B.Mask,F.SilkS,B.SilkS,F.Paste,B.Paste",
            )
            cpl = root / "CPL.csv"
            cpl.write_text("Designator,Mid X,Mid Y,Layer,Rotation\nR1,10.0mm,10.0mm,Bottom,0.0\n", encoding="utf-8")
            jlc = verify_cpl_with_jlcfootprint(pcb_4l, cpl)
            self.assertEqual(jlc, {"checked": 0, "skipped_no_data": 0, "mismatches": []})

    def test_check_3d_models_env_var_and_unverified(self) -> None:
        import os
        from unittest import mock

        pcb_txt = (
            '(kicad_pcb (version 20241229)\n'
            '\t(footprint "R:R0603" (at 10 10 0) (property "Reference" "R1")\n'
            '\t\t(model "${KICAD10_3DMODEL_DIR}/R_0603.step")\n'
            '\t)\n)\n'
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pcb = root / "b.kicad_pcb"
            pcb.write_text(pcb_txt, encoding="utf-8")
            m3d_dir = root / "3d"
            m3d_dir.mkdir()
            (m3d_dir / "R_0603.step").write_text("ISO-10303-21;", encoding="utf-8")
            with mock.patch.dict(os.environ, {"KICAD10_3DMODEL_DIR": str(m3d_dir)}):
                res_ok = check_3d_models(pcb, pcb_txt)
            self.assertEqual(res_ok["ok"], 1)
            self.assertEqual(res_ok["unverified"], 0)
            with mock.patch("dfm_checks.find_kicad_3dmodel_dirs", return_value={}):
                res_unv = check_3d_models(pcb, pcb_txt)
            self.assertEqual(res_unv["ok"], 0)
            self.assertEqual(res_unv["unverified"], 1)
            scaled_txt = (
                '(kicad_pcb (version 20241229)\n'
                '\t(footprint "C:Sock" (at 10 10 0) (property "Reference" "U1")\n'
                '\t\t(model "${KICAD10_3DMODEL_DIR}/R_0603.step"\n'
                '\t\t\t(offset (xyz 0 0 0))\n'
                '\t\t\t(scale (xyz 1 1 0.538))\n'
                '\t\t\t(rotate (xyz 0 0 0))\n'
                '\t\t)\n'
                '\t)\n)\n'
            )
            with mock.patch.dict(os.environ, {"KICAD10_3DMODEL_DIR": str(m3d_dir)}):
                res_sc = check_3d_models(pcb, scaled_txt)
            self.assertEqual(res_sc["scaled"], [{"ref": "U1", "model": "${KICAD10_3DMODEL_DIR}/R_0603.step", "scale": [1.0, 1.0, 0.538]}])

    def test_deterministic_electrical_rule_header_nrst_protection_checks(self) -> None:
        from electrical_checks import (
            check_custom_dru_and_netclasses,
            check_nrst_pullup,
            check_power_entry_protection,
            check_pro_design_rules,
            check_unreferenced_headers,
            load_datasheet_specs,
        )

        specs = load_datasheet_specs()
        self.assertIn("BQ25798", specs["parts"])
        self.assertEqual(specs["parts"]["BQ25798"]["forbidden_bit_aliases"]["EN_HVDCP"], "HVDCP_EN")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pcb = root / "b.kicad_pcb"
            pro = root / "b.kicad_pro"
            dru = root / "custom_rules.kicad_dru"
            pcb.write_text("(kicad_pcb (version 20241229))\n", encoding="utf-8")
            pro.write_text(
                json.dumps(
                    {
                        "board": {"design_settings": {"rules": {"min_hole_clearance": 0.05, "min_via_annular_width": 0.1}}},
                        "net_settings": {
                            "classes": [{"name": "Default", "track_width": 0.2}, {"name": "12V", "track_width": 1.0}],
                            "netclass_patterns": [{"pattern": "*12V*", "netclass": "12V"}],
                        },
                        "schematic": {"bom_settings": {"exclude_dnp": False, "include_excluded_from_bom": True}},
                    }
                ),
                encoding="utf-8",
            )
            dru.write_text(
                '(rule "ISO" (constraint clearance (min 2.0mm)) (condition "A.NetClass == \'Power_Thruster\' && B.NetClass == \'Logic_3V3\'"))\n',
                encoding="utf-8",
            )
            fps = [
                {"ref": "J7", "value": "I2C", "footprint": "PinHeader_1x02", "pad_nets": {"1": "SDA", "2": "SCL"}, "pad_funcs": {}},
                {"ref": "J1", "value": "I2C_OK", "footprint": "PinHeader_1x03", "pad_nets": {"1": "SDA", "2": "SCL", "3": "GND"}, "pad_funcs": {}},
                {"ref": "U1", "value": "STM32C542CCT6", "footprint": "LQFP48-7X7", "pad_nets": {"7": "NRST"}, "pad_funcs": {"7": "NRST"}},
                {"ref": "J11", "value": "12V Bat", "footprint": "rov_connectors:0436500200", "pad_nets": {"1": "+12V", "2": "GND"}, "pad_funcs": {}},
            ]
            dru_hits = check_custom_dru_and_netclasses(pcb, fps + [{"ref": "U2", "value": "BQ25798", "footprint": "RQM0029A", "pad_nets": {"1": "SYS_LOAD", "2": "D+"}, "pad_funcs": {}}])
            self.assertEqual(len(dru_hits), 2)
            self.assertIn("Power_Thruster", dru_hits[0])
            self.assertIn("SYS_LOAD", dru_hits[1])

            pro_hits = check_pro_design_rules(pcb)
            self.assertEqual(len(pro_hits), 4)

            hdr_hits = check_unreferenced_headers(fps)
            self.assertEqual(len(hdr_hits), 1)
            self.assertIn("J7", hdr_hits[0])

            nrst_hits = check_nrst_pullup(fps)
            self.assertEqual(len(nrst_hits), 1)
            fps_with_r = fps + [{"ref": "R1", "value": "10k", "footprint": "R_0603", "pad_nets": {"1": "NRST", "2": "+3.3V"}, "pad_funcs": {}}]
            self.assertEqual(check_nrst_pullup(fps_with_r), [])

            prot_hits = check_power_entry_protection(fps)
            self.assertEqual(len(prot_hits), 1)
            fps_with_fuse = fps + [{"ref": "F1", "value": "2A", "footprint": "Fuse", "pad_nets": {"1": "+12V", "2": "BAT_IN"}, "pad_funcs": {}}]
            self.assertEqual(check_power_entry_protection(fps_with_fuse), [])

    def test_decoupling_loops_land_pattern_and_hidden_tp(self) -> None:
        from dfm_checks import check_decoupling_loops, check_land_pattern_specs, check_refdes_and_silk_hygiene
        from electrical_checks import load_datasheet_specs

        fps = [{"ref": "U1"}, {"ref": "C1"}, {"ref": "C2"}]
        pads = [
            {"ref": "U1", "pad": "1", "net": "+3.3V", "x": 0.0, "y": 0.0},
            {"ref": "U1", "pad": "2", "net": "+5V", "x": 0.0, "y": 0.0},
            {"ref": "C1", "pad": "1", "net": "+3.3V", "x": 1.0, "y": 0.0},
            {"ref": "C1", "pad": "2", "net": "GND", "x": 2.0, "y": 0.0},
            {"ref": "C2", "pad": "1", "net": "+5V", "x": 8.0, "y": 0.0},
            {"ref": "C2", "pad": "2", "net": "GND", "x": 9.0, "y": 0.0},
        ]
        vias = [{"net": "GND", "x": 2.5, "y": 0.0}]
        hits = check_decoupling_loops(pads, fps, vias)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["cap"], "C2")
        self.assertEqual(hits[0]["pin_to_cap_mm"], 8.0)

        specs = load_datasheet_specs()
        bad_l1 = (
            '(kicad_pcb (footprint "Inductor_SMD:L_Coilcraft_XAL4020-XXX" (at 0 0 0)'
            ' (property "Reference" "L1")'
            ' (pad "1" smd rect (at -1.185 0) (size 0.98 3.4))'
            ' (pad "2" smd rect (at 1.185 0) (size 0.98 3.4))))'
        )
        dk_rows = [{"Manufacturer Part Number": "SPM4020T-1R0M-LR", "Customer Reference": "L1"}]
        lp_bad = check_land_pattern_specs(bad_l1, dk_rows, specs)
        self.assertEqual(len(lp_bad), 1)
        self.assertEqual(lp_bad[0]["ref"], "L1")

        good_l1 = (
            '(kicad_pcb (footprint "Inductor_SMD:L_TDK_SPM4020" (at 0 0 0)'
            ' (property "Reference" "L1")'
            ' (pad "1" smd rect (at -1.65 0) (size 1.65 2.2))'
            ' (pad "2" smd rect (at 1.65 0) (size 1.65 2.2))))'
        )
        self.assertEqual(check_land_pattern_specs(good_l1, dk_rows, specs), [])

        tp_pcb = (
            '(kicad_pcb'
            ' (footprint "TP" (at 5 5 0) (property "Reference" "TP6" (at 0 0 0) (layer "F.SilkS") (hide yes)))'
            ' (footprint "MH" (at 1 1 0) (property "Reference" "H1" (at 0 0 0) (layer "F.SilkS") (hide yes))))'
        )
        rh = check_refdes_and_silk_hygiene(tp_pcb)
        self.assertEqual([h["kind"] for h in rh], ["hidden_tp_refdes"])
        self.assertEqual(rh[0]["ref"], "TP6")

    def test_diff_pair_bc12_copper_pour_nets_stale_csv_and_hygiene(self) -> None:
        import importlib.util
        from audit_board import check_stale_csv_exports

        segs = [
            {"net": "D+", "layer": "F.Cu", "width": 0.127, "x1": 0, "y1": 0, "x2": 10, "y2": 0},
            {"net": "D-", "layer": "F.Cu", "width": 0.127, "x1": 0, "y1": 1, "x2": 12, "y2": 1},
        ]
        pairs_bc12 = check_diff_pairs(segs, [], non_hs_nets={"D+", "D-"})
        self.assertEqual(pairs_bc12[0]["signal_class"], "bc12_detect")
        pairs_hs = check_diff_pairs(segs, [])
        self.assertEqual(pairs_hs[0]["signal_class"], "high_speed")

        cb = check_copper_balance(
            [{"net": "+3.3V", "filled_area_mm2": {"B.Cu": 500.0}}, {"net": "GND", "filled_area_mm2": {"In1.Cu": 900.0}}],
            [],
            1000.0,
        )
        self.assertEqual(cb["pour_nets_by_layer"], {"B.Cu": ["+3.3V"], "In1.Cu": ["GND"]})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sch = root / "b.kicad_sch"
            sch.write_text("(kicad_sch)", encoding="utf-8")
            fresh_bom = root / "bom.csv"
            fresh_bom.write_text("Refs,Value\nR1,10k\n", encoding="utf-8")
            stale_csv = root / "b.csv"
            stale_csv.write_text("Refs,Value\nR1,17.4k\n", encoding="utf-8")
            hits = check_stale_csv_exports(root, sch, fresh_bom)
            self.assertEqual(len(hits), 1)
            self.assertIn("b.csv", hits[0])

            hyg_path = SCRIPTS_DIR.parents[2] / "hooks" / "audit_hygiene.py"
            spec = importlib.util.spec_from_file_location("test_audit_hygiene", hyg_path)
            hyg = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(hyg)
            docs = root / "docs"
            docs.mkdir()
            bad_doc = docs / "sample-audit.md"
            bad_doc.write_text("Set EN_HVDCP = 0 and set island_removal_mode = 1.\n", encoding="utf-8")
            viols = hyg.check_audit_file(root, "docs/sample-audit.md")
            rules = {v["rule"] for v in viols}
            self.assertEqual(rules, {"FORBIDDEN_ALIAS", "INVERTED_ISLAND_MODE"})
            good_doc = docs / "clean-audit.md"
            good_doc.write_text("Keep HVDCP_EN = 0 and island_removal_mode = 0.\n", encoding="utf-8")
            self.assertEqual(hyg.check_audit_file(root, "docs/clean-audit.md"), [])

            (docs / "audit-summary.json").write_text(
                json.dumps({"erc": {"errors": 0, "warnings": 2}, "drc": {"errors": 0, "warnings": 8, "unconnected": 1}}),
                encoding="utf-8",
            )
            drift_doc = docs / "x19-float-board-audit.md"
            drift_doc.write_text(
                "* **Schematic ERC**: **0 Errors**, **5 Warnings**\n"
                "* **Layout DRC**: **0 Errors**, **8 Warnings**, **0 Unconnected Items**\n",
                encoding="utf-8",
            )
            drifts = hyg.check_audit_summary_drift(root, "docs/x19-float-board-audit.md")
            self.assertEqual(len(drifts), 2)
            self.assertTrue(all(d["rule"] == "AUDIT_SUMMARY_DRIFT" for d in drifts))

            synced_doc = docs / "synced-audit.md"
            synced_doc.write_text(
                "* **Schematic ERC**: **0 Errors**, **2 Warnings**\n"
                "* **Layout DRC**: **0 Errors**, **8 Warnings**, **1 Unconnected Items**\n",
                encoding="utf-8",
            )
            self.assertEqual(hyg.check_audit_summary_drift(root, "docs/synced-audit.md"), [])

    def test_bq25798_config_usbc_cc_and_float_specs(self) -> None:
        from electrical_checks import (
            check_bq25798_configuration,
            check_usbc_cc_protection,
            load_datasheet_specs,
        )

        specs = load_datasheet_specs()
        for part in ("BQ25798", "INA237", "TPS2116", "ESD122", "TPD1E05U06", "RFM95W"):
            self.assertIn(part, specs["parts"])

        fps = [
            {
                "ref": "U1",
                "value": "BQ25798",
                "footprint": "Package_DFN_QFN:Texas_RQM0029A_VQFN-29_4x4mm_P0.4mm",
                "pad_nets": {"16": "TS", "17": "REGN", "20": "PROG"},
                "pad_funcs": {},
            },
            {"ref": "R4", "value": "10.5k", "footprint": "R_0603", "pad_nets": {"1": "GND", "2": "PROG"}, "pad_funcs": {}},
            {"ref": "R5", "value": "5.24k", "footprint": "R_0603", "pad_nets": {"1": "REGN", "2": "TS"}, "pad_funcs": {}},
            {"ref": "R6", "value": "30.31k", "footprint": "R_0603", "pad_nets": {"1": "TS", "2": "GND"}, "pad_funcs": {}},
            {
                "ref": "J10",
                "value": "USB_C_Receptacle_USB2.0_14P",
                "footprint": "Connector_USB:USB_C_Receptacle_GCT_USB4105-xx-A_16P_TopMnt_Horizontal",
                "pad_nets": {"A5": "CC1", "B5": "CC2"},
                "pad_funcs": {"A5": "CC1", "B5": "CC2"},
            },
            {"ref": "R8", "value": "5.1k", "footprint": "R_0603", "pad_nets": {"1": "CC1", "2": "GND"}, "pad_funcs": {}},
            {"ref": "R9", "value": "5.1k", "footprint": "R_0603", "pad_nets": {"1": "CC2", "2": "GND"}, "pad_funcs": {}},
        ]
        bq_hits = check_bq25798_configuration(fps, specs)
        joined = "\n".join(bq_hits)
        self.assertIn("3S, 1.5 MHz", joined)
        self.assertIn("ILIM_HIZ", joined)
        self.assertIn("VT3_RISE", joined)
        self.assertIn("WATCHDOG=40s", joined)

        cc_hits = check_usbc_cc_protection(fps)
        self.assertEqual(len(cc_hits), 2)
        self.assertTrue(any("Rd-only" in h for h in cc_hits))
        self.assertTrue(any("ESD/TVS" in h for h in cc_hits))

        fps_ok = fps + [
            {"ref": "U9", "value": "TPD1E05U06", "footprint": "SOT", "pad_nets": {"1": "CC1", "2": "GND"}, "pad_funcs": {}},
            {"ref": "U10", "value": "MCU", "footprint": "QFN", "pad_nets": {"1": "CC1"}, "pad_funcs": {}},
        ]
        self.assertEqual(check_usbc_cc_protection(fps_ok), [])


if __name__ == "__main__":
    unittest.main()
