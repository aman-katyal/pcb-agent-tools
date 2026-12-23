# pcb-agent-tools

KiCad 10 PCB auditing, schematic/layout editing, JLCPCB export, and agent-harness tooling.

## Contents
- `pcb.py` — Unified CLI entrypoint (`check`, `audit`, `run`, `edit`, `export`, `test`)
- `pcb_api/` — Backend-neutral KiCad 10 Python API (`ReadOnlyKToolsBackend`, `KipyBackend`, `PcbnewBackend`, reports, semantic diff, schematic helpers) + transactional `runner.py`
- `examples/` — Reference scripts for `pcb.py run`
- `skills/auditing-pcb-design/` — KiCad DRC/ERC, layout/SI/PI/DFM checks, JLCPCB Gerber/BOM/CPL export, and unit tests
- `skills/editing-kicad-pcb/` — KiCad 10 `kipy`/`pcbnew`/`KiCadRoutingTools` placement, routing, and zone-refill helpers
- `skills/float-knowledge-capture/` — Knowledge capture and audit hygiene promotion workflow
- `hooks/` & `hooks.json` — Session, pre-tool, post-edit, and stop guardrails
- `tests/` — CLI wrapper tests (`test_pcb_cli.py`)
