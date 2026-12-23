---
name: auditing-pcb-design
description: Runs KiCad DRC/ERC checks, exports gerbers and BOM, and generates a structured findings report. Use when reviewing PCB designs, running design rule checks, or preparing manufacturing outputs.
compatibility: KiCad 10 workspace; run through .agents/pcb.py so any agent harness works
metadata:
  allowed-tools: Read, Write, Bash, Glob, Grep
  argument-hint: [float|charger]
  stability: stable
---

# PCB Design Audit

**Target**: $ARGUMENTS

Run KiCad design rule checks and export manufacturing outputs.

## Canonical Invocation

Use the repo entrypoint so the sequence, baseline, and `--suffix`/`--peer` wiring are correct under any agent harness:

```bash
python .agents/pcb.py audit --render              # both boards, full mode, peer checks
python .agents/pcb.py audit charger --mode diff   # fast incremental check
python .agents/pcb.py check                        # guardrails (hygiene, toolchain, churn)
python .agents/pcb.py test                         # regression wall (audit, CLI, pcb_api)
python .agents/pcb.py run <script.py> float        # read-only pcb_api query / semantic_diff (~1s)
```

The long-form `audit_board.py` commands below stay valid for direct use; `pcb.py audit` adds the baseline print, guardrail preflight, and per-board suffix/peer mapping. For custom read-only queries, DRC/ERC report filtering, or electrical netlist diffs (`semantic_diff`), use `pcb_api.reports` via `python .agents/pcb.py run` (see `pcb-agent-tools/pcb_api/README.md`).

## References (MUST READ)

Read these before proceeding:

- `references/kicad-cli-reference.md` — DRC/ERC commands, JSON output schema, gerber/BOM export
- `references/dfm-si-pi-checklist.md` — JLCPCB 4L DFM limits, IPC-2152, TI Buck/Driver polygon rules, ST AN4488/AN5406, and 4-layer SI/PI/DFA checklists (enforced by `layout_checks.py` and `dfm_checks.py`)
- `references/High-Speed-PCB-Design-Guide.pdf` — *High-Speed PCB Design Guide* (hosted by NASA SSRI-KB / Sierra Circuits, 115 pp.): signal integrity & return paths (Ch. 2), controlled impedance & differential pairs (Ch. 3, checklist in Sec. 3.5.7), stackup & materials (Ch. 4), layout, routing & vias (Ch. 7), and the High-Speed PCB Design Checklist (Sec. 8.1, pp. 109–110). Extract relevant sections/pages as needed when auditing PCB layout, stackup, or high-speed routing beyond automated DRC/ERC.

## Audit Modes: Full (First-Principles) vs. Diff

* **First-Principles Full Audit (`--mode full`, default)**: Required on initial board review, before fabrication, or whenever the user requests a full audit. Must inspect **every schematic sheet (`*.kicad_sch`) and every BOM entry** from first principles (power tree, resistor dividers, decoupling, I2C/SPI/USB/SWD pinouts, voltage/wattage ratings, real MPNs & valid footprints, mechanical/optical feasibility, and competition rules in `docs/competition/`), in addition to DRC/ERC, 3D renders, and layout/return-path checks.
* **Diff Audit (`--mode diff`)**: Fast incremental check after new commits (`git pull`). Re-runs `audit_board.py`, inspects changed sheets/layouts/renders, and computes a **before → after delta** against the previous `docs/*-audit.md` baseline without re-auditing unchanged sheets from scratch.

## Workflow

1. **Read the previous audit report first (baseline)**: `python .agents/pcb.py audit` prints the parsed baseline for you, but still read the existing `docs/<board>-audit.md` and note the prior commit hash, ERC/DRC/unconnected counts, and open defects. `audit_board.py` overwrites `docs/erc*-report.json`, `docs/drc*-report.json`, and `docs/bom*.csv`, so this establishes the exact baseline needed to see what changed.
2. **Run the unified local audit script** (handles `git pull`, KiCad 10 `erc`, `drc`, `bom`, schematic↔PCB parity, placeholder/generic BOM check, STM32 SWD/`BOOT0`/`VCAP` & `0603` high-voltage MLCC checks, cross-board `--peer` checks, power trace widths, `GND` zone check, `layout_checks.py` trace-shape/acute-angle/diff-pair/via-in-pad/power-polygon checks, board outline/mounting holes, repo hygiene, and optional 3D PNG renders in one command):

   ```bash
   python .agents/pcb.py audit --render            # both boards, full mode, peer checks
   python .agents/pcb.py audit float --mode diff   # one board, fast incremental check
   ```

   * Add `--pull` to `pcb.py audit` to `git pull` each board first; omit `--render` for a fast (~5 s) check.
   * Use `pcb.py export <board>` (or `python .agents/skills/auditing-pcb-design/scripts/export_jlcpcb.py <board_dir> --out-dir <out_dir>`) only after the DRC report has zero errors and zero unconnected items; `pcb.py` enforces that gate.
   * Use `--digikey-bom <digikey-csv>` with `pcb.py audit` (or run `python .agents/skills/auditing-pcb-design/scripts/verify_digikey_bom.py <digikey-csv> --kicad-bom <bom-csv> --pcb <board.kicad_pcb>`) when a DigiKey Cart/List CSV is available to verify stock, footprints, dielectrics (`Y5V` check), and rail voltage ratings (`>= 25 V` power rails, `50 V` `SDRV`).
   * Use `--show-filtered` to inspect any suppressed `< 2.5 mm` high-current stubs (suppression counts are always printed in the default report).
   * **Verifiable Wall & Escape Loop**: Whenever a manual first-principles audit catches a defect that the scripts missed, (1) add a failing test in `scripts/test_audit_suite.py`, (2) add the deterministic check to `electrical_checks.py` / `kicad_parse.py` / `verify_digikey_bom.py`, and (3) run `python .agents/pcb.py test` to verify zero regressions.
3. **Subsheet-by-subsheet schematic, ground-truth & BOM sweep (`--mode full`)**: Consult `docs/ground-truth-facts.md` and `docs/datasheets/` first (never silently assume missing specs), then enumerate every `*.kicad_sch` sheet in `<board-dir>` and verify each subcircuit from first principles:
   * Every BOM entry has a real purchasable MPN/value (no `"Generic ..."`, `"~"`, or placeholder footprints) and appropriate voltage/power/DC-bias rating.
   * Power stages (buck, LDO, mux, charger, MOSFET switches, fuses) match datasheet feedback/divider math and max ratings.
   * MCU (`VDD`/`VDDA`/`NRST`/`BOOT0`/`SWD`/USB/SPI/I2C pull-ups & address map) and sensors (optical/mechanical orientation, `3.3 V` vs `5 V` supply) have no latent bugs that automated ERC misses.
4. **Design, visual layout & cross-board audit** — Delegate top/bottom PNG render inspection to a **`flash` subagent** (returning only a short bullet list of visual issues so image tokens stay out of the main context), and cross-check board layout, stackup, return paths, via usage, and any controlled-impedance/differential-pair nets against `references/High-Speed-PCB-Design-Guide.pdf` (see Sec. 3.5.7 and Sec. 8.1 checklists). Offload multi-sheet/log sweeps to `flash`/`flash_lite` subagents and truncate long command outputs (`Select-Object -First 25`). Visually verify every bold `F.SilkS` connector label (`12V IN`, `MOTOR`, `SYS_LOAD`, `NTC`) against the actual copper nets underneath, and cross-check inter-board/MCAD alignment (shared mounting-hole pitch/diameter, connector physical pinout polarity, and 3D STEP enclosure clearances via `& "$env:LOCALAPPDATA\Programs\KiCad\10.0\bin\python.exe" .agents/skills/auditing-pcb-design/scripts/inspect_step.py "<assembly.step>"`, backed by `trimesh` + `cascadio`/OpenCASCADE).
5. **Diff against the previous audit & re-verify every finding** — Compare the freshly pulled `*.kicad_sch`, `*.kicad_pcb`, JSON reports, and renders against the Step 1 baseline to classify every prior defect as **Resolved**, **Partially Fixed**, or **Still Open**, and surface **New / Regressed** findings. Re-verify every carried-over finding (nets, component values, coordinates, clearances, mechanical dimensions, and datasheet claims) directly against primary sources — never blindly carry over unverified text. If a primary source (e.g., external CAD model or datasheet) is unavailable, flag it explicitly as an assumption in the chat response rather than stating it as freshly verified.
6. **If clean** (no errors and 0 unconnected items), verify datasheets & export manufacturing/diff outputs:
   - Guardrails: `python .agents/pcb.py check`
   - Datasheets: `python .agents/skills/auditing-pcb-design/scripts/datasheet_tool.py inspect docs/datasheets/*.pdf`
   - Visual diff vs `HEAD`: `python .agents/skills/auditing-pcb-design/scripts/visual_diff.py <board_dir> --base HEAD`
   - JLCPCB release package (Gerbers zip + separate PTH/NPTH drills + BOM + rotation-corrected CPL): `python .agents/pcb.py export <float|charger>` (refuses while the DRC report has errors or unconnected items)
7. **Update findings report & summarize delta**: Update `docs/<board>-audit.md` with open, actionable defects only (no historical resolved items or changelogs inside the `.md` file), and present a concise **before → after delta** (resolved, still open, and new items) in the chat response to the user.

## Output Format

```markdown
# PCB Audit Report: <Project Name>

## Tool Version
kicad-cli <version>

## ERC Results
- Errors: N
- Warnings: N
  - <violation description> @ <sheet:component>

## DRC Results
- Errors: N
- Warnings: N
  - <violation description> @ <coordinates>

## Manufacturing Outputs
- [ ] Gerbers exported to gerbers/
- [ ] Drill files exported to gerbers/
- [ ] BOM exported to bom.csv

## Recommendations
...
```

## Rules

- Never export gerbers if DRC has unresolved errors
- Report all warnings even if they are excluded in KiCad
- Include exact coordinates/references for every DRC/ERC finding
- Do not modify KiCad project files — this is a read-only audit
- Audit reports (`docs/*-audit.md`) must strictly document open, actionable defects and required fixes. Do not retain historical "resolved items" or changelogs in audit reports
- Always read the existing `docs/<board>-audit.md` before running `audit_board.py` so you can compute an accurate before → after delta for the user and account for every previously reported defect (while keeping the updated `docs/*-audit.md` strictly focused on open, actionable items with no changelog)
- Always freshly verify every item in `docs/*-audit.md` (nets, values, coordinates, clearances, and ERC/DRC counts) against the latest pulled `*.kicad_sch`, `*.kicad_pcb`, JSON reports, and renders — never blindly carry over unverified text from a previous audit report
- Call out any assumptions (missing datasheets, unverified external CAD dimensions, fab-house assumptions) explicitly in the chat response rather than presenting carried-over claims as freshly verified
- Never include local file paths (`file:///...`) or local/relative render links inside `docs/*-audit.md` — audit reports are shared independently with teammates
