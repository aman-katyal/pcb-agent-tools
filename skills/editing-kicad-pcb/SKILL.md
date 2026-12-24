---
name: editing-kicad-pcb
description: Programmatic KiCad 10 schematic, placement, routing, and zone-refill workflow using surgical S-expr/kicad-sch-api edits, live kipy IPC, KiCadRoutingTools, and pcbnew. Use when modifying KiCad schematics or PCBs, moving footprints, widening tracks, or refilling zones.
compatibility: KiCad 10 (Windows) with IPC API enabled and KiCadRoutingTools plugin
metadata:
  allowed-tools: Read, Write, Edit, Bash, Glob, Grep
---

# Editing KiCad 10 Schematics & PCBs

Standardized, reproducible workflow for modifying KiCad 10 schematics (`.kicad_sch`) and layouts (`.kicad_pcb`) without corrupting files, breaking DRC rules, or creating noisy git diffs.

## Canonical Invocation

Run PCB mutations through the repo entrypoint so the guardrails travel with the command under any agent harness:

```bash
python .agents/pcb.py check                                  # preflight guardrails
python .agents/pcb.py edit status --apply                    # live board state / duplicate refdes
python .agents/pcb.py edit free-grid --w 4 --h 4 --x0 136 --x1 184 --y0 86 --y1 122 --include-fcu-tracks
python .agents/pcb.py edit route float --nets "GND" --refill --reload --apply --backup
python .agents/pcb.py edit check-via-in-pad                 # check vias inside SMD pads
python .agents/pcb.py edit inspect-fp float L1 U5            # positional refs or --refs
python .agents/pcb.py run <script.py> float                  # custom read-only pcb_api script (~1s)
python .agents/pcb.py run <script.py> float --backend auto --apply --refill --verify
python .agents/pcb.py edit drc float --fail-on-error            # fast headless DRC, no full audit
python .agents/pcb.py edit reload                             # pull headless writes into the GUI
python .agents/pcb.py update-router [--apply] [--tag vX.Y.Z]   # update KiCadRoutingTools w/ rollback
python .agents/pcb.py audit --render                          # verify after edits
```

Mutating verbs (`route`, `widen-nets`, `clean-dangling`, `add-zone`, `add-bcu-gnd-pour`, `add-gnd-stitch-vias`, `refill`) print their exact command and exit unless `--apply` is passed; add `--backup` to snapshot the board to `.agents/state/backups/` first. Read-only verbs (`status`, `free-grid`, `check-via-in-pad`, `layout-check`, `live-drc`, `drc`) run directly. `route` omits `--track-width` by default so each net keeps its own netclass width; pass it only for an explicit override, and read the printed `Net copper before -> after` delta to catch silent width/length changes. `--island-mode` defaults to `-1` (respect each zone's saved setting) and is persisted only when you pass it explicitly.

## Tool Matrix (KiCad 10)

| Task | Tool | Notes |
|---|---|---|
| **Schematics (`.kicad_sch`)** | `kicad-sch-api` (or surgical S-expr edits) | `kicad-sch-api` requires standard `[A-Z]+[0-9]+` refdes (no underscores). Never use `kiutils` (reformats 8,000+ lines). |
| **Live PCB Placement / Cleanup** | `kipy` (`kicad-python`) via IPC API | Requires KiCad 10 GUI open with *Preferences → Plugins → Enable IPC API*. Use `begin_commit()` / `push_commit()` for `Ctrl+Z` Undo. |
| **Incremental Routing** | `KiCadRoutingTools` (`py_router/route.py`) | Run with KiCad's bundled Python 3.11 (`C:\Program Files\KiCad\10.0\bin\python.exe`). Always pass `--fab-tier standard --escalation off --no-fix-drc-settings`. |
| **Custom Scripts / Queries (`pcb_api`)** | `python .agents/pcb.py run <script.py> [float\|charger\|pcb]` | Default `--backend auto` uses fast read-only `ReadOnlyKToolsBackend` (`kicad-tools` on Python 3.14); `--apply` dispatches to `KipyBackend` (live GUI undo commit) or `PcbnewBackend` (atomic save) with backup + `--refill` + `--verify`. See `pcb-agent-tools/pcb_api/README.md` and `examples/`. Never call `kicad-tools` `PCB.save()` or import raw `pcbnew` in `scratch/*.py`. |
| **Headless Zone & Stitching Ops** | `pcb-agent-tools/skills/editing-kicad-pcb/scripts/pcbnew_ops.py` & `refill_zones.py` | `pcb-agent-tools/skills/` is the git source of truth (synced to `.agents/skills/` — do not read both trees for the same script). Uses KiCad 10 `pcbnew` (`add-zone`, `add-bcu-gnd-pour`, `add-gnd-stitch-vias`, `ZONE_FILLER`). Also wrapped in `kicad_ipc_helpers.py` with `--check-drc --reload`. When calling `PCB_VIA.GetWidth()` in KiCad 10, always pass a layer arg (e.g. `item.TopLayer()`, `L-019`). |
| **Verification** | `pcb-agent-tools/skills/auditing-pcb-design/scripts/audit_board.py` | Run `--mode full --peer <peer-dir> --out-dir docs --render` after edits (includes `layout_checks.py` and `dfm_checks.py`). |

## Hard-Won Guardrails

1. **Standardize Refdes (`[A-Z]+[0-9]+`)**: Rename underscore refdes (e.g. `R_BUCK_D_3` → `R22`) before running `kicad-sch-api`. Short refdes also cut silkscreen overlap warnings in half.
2. **Backup Before Mutating**: Copy `<board>.kicad_pcb` to your scratch directory before any `kipy` or `route.py` batch.
3. **Check Duplicate Footprints After `F8`**: Changing a footprint in the schematic and pressing `F8` without *Delete footprints with no symbols* leaves duplicate footprints outside the board edge. Always run `kicad_ipc_helpers.py status` first and deduplicate via `kipy`.
4. **Check BOTH Courtyards AND `F.Cu` Tracks Before Placing**: Checking only footprint bounding boxes causes shorts to existing `F.Cu` tracks. Use:
   ```bash
   python .agents/pcb.py edit free-grid --w 4 --h 4 --x0 136 --x1 184 --y0 86 --y1 122 --include-fcu-tracks
   ```
5. **Autorouter Safety Flags, Compact Wrapper & Via-in-Pad Check**:
   - Always route via the compact wrapper so 50–100 KB verbose logs aren't dumped into context, and `--fab-tier standard --escalation off --no-fix-drc-settings` are enforced automatically:
     ```bash
     python .agents/pcb.py edit route <float|charger> --nets "<net1>" "<net2>" --refill --reload --apply --backup
     ```
   - Only add `--track-width 0.25` when you deliberately want every target net at that width. Omitting it routes each net at its own netclass width, which prevents accidental widening. The wrapper prints `Net copper before -> after` (segments, length, widths, vias) so any change is explicit.
   - `--refill` now respects each zone's saved island setting by default. Pass `--island-mode never|always|area` only when you intend to change design intent; forcing `never` previously left dozens of isolated-copper warnings.
   - Pass `--force-reroute` when re-routing already-connected nets around moved components.
   - Immediately run `python .agents/pcb.py edit check-via-in-pad` after routing — pull any vias out of SMD pads with a short `F.Cu` escape stub unless IPC-4761 Type VII via-in-pad is explicitly intended.
   - Verify the edit without a full audit: `python .agents/pcb.py edit drc <float|charger> --fail-on-error`.
6. **DRC-Guided Track Widening & Cleanup**:
   - Never blindly widen every segment on a net through fine-pitch IC pins (`0.5–0.65 mm` pitch). Use `python .agents/pcb.py edit widen-nets --nets ... --width-mm 0.6 --safe-drc --apply` to auto-revert only colliding pad-entry segments.
   - Remove leftover stubs with `python .agents/pcb.py edit clean-dangling --apply` and verify copper compliance (USB skew, power widths, component distances, via-in-pad) with `python .agents/pcb.py edit layout-check`.
7. **Token Efficiency, Subagent Isolation & Tool Promotion**:
   - **Consolidate into `pcb.py edit batch`**: Every `pcb.py edit` / `kicad-cli` call takes 14s–60s (>10s sync cap), so consolidate independent `move-fp` / `edit-track` / `route` ops for a region into one `pcb.py edit batch` JSON instead of sequential micro-batches.
   - **Verify flags & symbols before calling**: Check `--help` or `rg -n "^def "` before calling unfamiliar `pcb.py` flags or `layout_checks` functions instead of guessing.
   - **No render loops during routing/edits**: Batch placement, routing, and zone edits; verify with text-only `python .agents/pcb.py edit drc` and `layout-check` until zero errors, and render/inspect PNGs only at the end or major milestones.
   - **Isolate render inspection in a `flash` subagent**: Delegate top/bottom PNG reading to a `flash` subagent returning a short bullet list of visual issues so image tokens stay out of the main context.
   - **No ad-hoc inline script loops**: Use `pcb.py edit` subcommands (`inspect-fp float L1 U5`, `inspect-nets`, `swap-footprint`, `remove-component`, `add-silk`, `add-footprint`, `free-grid`, `drc`) or `python .agents/pcb.py run <script.py> [target]` against `pcb_api` (`BoardSession`) instead of `@' ... '@` one-liners or raw `pcbnew` scripts in `scratch/*.py`. `dump_board_json` exposes `"footprints"` alongside `"fps"`. Promote any newly repeated pattern into `.agents/pcb.py` or `pcb_api/`.
   - **Offload & truncate**: Offload multi-file reads and log audits to `flash`/`flash_lite` subagents, and keep `run_command` output truncated (`Select-Object -First 25`).
8. **Reload Live GUI & Final Visual Check**: After `route` or `refill_zones.py` writes to disk, `--reload` (or `KiCad().get_board().revert()`) reloads the open KiCad window cleanly; at major milestones or completion, run `python .agents/pcb.py audit --render`, `visual_diff.py` (offline SVG overlay vs `HEAD`), and inspect the rendered PNGs via a `flash` subagent.

## Reliability & Mutation Guardrails
- **`ipc` vs. `saved` Consistency**: Never silently fall back to editing files on disk if `kipy` IPC drops mid-session; save or revert cleanly first.
- **Bounded Batches + Live Readback**: Apply placement/routing edits in one batch per board region/phase (stopping to `/compact` around ~200k tokens) and verify live coordinates/DRC (`kicad-cli pcb drc --schematic-parity`) before overwriting saved files.
- **Staged Router Batches (Never `--nets "*"`)**: Never pass `--nets "*"` to `route` (it pulls in `GND` and hangs). Route in small staged batches (`<= 12–15` nets per call with `--timeout 120–180`): critical diff/SPI/I2C buses first, then remaining signals (default `--via-cost 150`), then power nets (`--power-nets` + `--power-nets-widths` + `--refill`). When `--via-size` and `--via-drill` are omitted, the wrapper automatically reads the companion `.kicad_pro` to enforce `min_via_annular_width` and `min_via_diameter`. On timeout, it prints any partial copper delta already written to `--out`. For `DP1`/`DN1` pairs that `route-diff` does not match, use `route --bus --length-match-group`.
- **Trial-Route -> Placement Loop**:
  1. **Simulate moves first**: `python .agents/pcb.py edit check-placement float --from-json scratch/board.json --moves scratch/moves.json` prints overlaps, bounds, HPWL/MST/crossing deltas, and top net deltas without reloading `pcbnew` or mutating the board.
  2. **Trial-route to a disposable copy**: pass `--out scratch/trial.kicad_pcb` so the live board stays clean during placement iterations.
  3. **Grade with the route scorecard (not HPWL alone)**: `python .agents/pcb.py edit layout-check scratch/trial.kicad_pcb --drc` (or `--drc-json ...`) reports non-`GND` unconnected items with nearest blocking track, top detour ratios (`actual / Manhattan MST`), signal `B.Cu%`, total vias, and `via-in-pad` sites. Use `python .agents/pcb.py edit drc scratch/trial.kicad_pcb --hide-zone-errors` when inspecting unrefilled trial routes so zone-clearance noise doesn't mask real shorts.
  4. **Defer silkscreen/refdes polish**: only reposition silkscreen labels and run final cleanup after a trial route passes the scorecard cleanly.
- **DRC Ownership Attribution**: Distinguish `footprint`-owned intrinsic issues (e.g., `U11` `DMX3_TEX` pad spacing) from `board`-owned routing/silkscreen defects.

## 4-Layer Layout & Routing Discipline
1. **No full-board `F.Cu` `GND` pour on 4-layer boards**: Keep `GND` on inner planes (`In1.Cu`/`In2.Cu`) and reserve `F.Cu` for clean signal routing and compact local power polygons. Full-board `F.Cu` `GND` pours cause split-zone unconnected items, pour necking, and isolated copper islands between traces.
2. **Hand-route MCU fanouts, buses, and differential pairs**: Use KiCad's interactive router (`Push & Shove`, `Route Differential Pair`, `Tune Length`) for parallel, evenly spaced 45° bundles rather than autorouting dense buses (autorouters leave `route_detours`, `collinear_chains`, `excessive_vias`, and width steps).
3. **Pack passives and GND via drops tightly around each IC**: Place decoupling caps and series/pull-up resistors right at the pins they serve with uniform orientation and immediate `GND` via drops to `In1.Cu`, leaving wide, unobstructed routing channels between blocks.
4. **Use compact local polygons for high-current power pads**: Prefer short, solid polygons on `F.Cu` (e.g. `VBUS`, `VBAT`, `12 V`) over long fat traces that trigger `redundant_fat_traces` or width transitions.
5. **Replicate repeated subcircuits**: For identical channels, lay out one hierarchical sheet cleanly and use KiCad's `Replicate Layout`.

## 4-Layer Placement Hierarchy & Rules
Follow this priority order from fixed mechanics down to general passives:
1. **Fixed Mechanicals**: Place and lock mounting holes, board-edge connectors (USB, headers), switches, and LEDs first.
2. **Protection & Interface**: Place ESD/TVS diodes (`USBLC6`, `ESD122`) and chokes within `3–5 mm` of the connector they protect, before traces reach internal ICs.
3. **Power & RF Subsystems**:
   - **Isolation**: Keep switching regulators (buck/boost inductors) on the opposite corner from RF modules/antennas (`>= 10–15 mm` from tall metal/shielded inductors).
   - **RF Keep-Out**: Place RF antennas at a board edge/corner and add an all-layer (`F.Cu`–`B.Cu`) pour keep-out Rule Area (`Ctrl+Shift+K`) matching the datasheet keep-out zone.
   - **Switching Hot-Loop**: Keep `CIN -> SW IC -> L -> COUT` tight on `F.Cu` so high-`di/dt` current stays on the top layer without vias.
4. **Core ICs & Critical Passives**: Place MCUs/sensors on `F.Cu` (referencing unbroken `In1.Cu` GND); rotate to minimize signal crossings (hide `GND` airwires in KiCad's Nets panel while rotating, or use `P` to pack schematic sub-circuits). Place decoupling caps at `VDD` pins with immediate GND vias, and crystals + load caps directly beside MCU clock pins with no noisy traces underneath.
5. **General Passives & DFM**: Place pull-ups/non-critical passives on `F.Cu` where possible (reserve `B.Cu` for non-critical passives/test points), keep MLCCs `>= 1.2 mm` (`50 mil`) from `Edge.Cuts`, align polarized parts/Pin 1 consistently, and leave routing channels between blocks.
