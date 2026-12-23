# `pcb_api` — Safe Python API for X19 Float KiCad 10 Scripts

Use `python .agents/pcb.py run <script.py> [float|charger|path.kicad_pcb]` instead of importing `pcbnew` directly or writing `.kicad_pcb` files by hand.

## Quick Commands

```powershell
# Fast read-only script (system Python 3.14 via kicad-tools, <1s)
python .agents/pcb.py run scratch/my_check.py float

# Mutating script (auto-backup, preflight check, atomic commit, optional refill/verify)
python .agents/pcb.py run scratch/my_fix.py float --apply --refill --verify

# Explicit backend (default: auto -> read when dry-run, kipy if live GUI matches, else pcbnew)
python .agents/pcb.py run scratch/my_fix.py float --backend pcbnew --apply

# Machine-readable output
python .agents/pcb.py run scratch/my_check.py float --json
```

## Dataclass Fields (exact names)

- `FootprintInfo`: `ref`, `value`, `footprint`, `x`, `y`, `rot`, `layer`, `pads`, `bbox`, `courtyard`, `.pad(num)`, `.to_dict()`
- `PadInfo`: `number`, `net`, `net_code`, `x`, `y`, `w`, `h`, `layers`, `pad_type`, `shape`, `.is_smd`, `.is_th`
- `TrackInfo`: `net`, `net_code`, `layer`, `x1`, `y1`, `x2`, `y2`, `width`, `uid`, `.length`
- `ViaInfo`: `net`, `net_code`, `x`, `y`, `size`, `drill`, `layers`, `uid`
- `ZoneInfo`: `net`, `layers`, `priority`, `name`, `is_filled`, `is_rule_area`, `clearance`, `min_thickness`, `vertex_count`, `bbox`, `uid`
- `DrcReport`: `path`, `date`, `violations`, `unconnected_items`, `schematic_parity`, `.errors`, `.warnings`, `.filter(...)`, `.summary()`
- `ErcReport`: `path`, `date`, `violations`, `.errors`, `.warnings`, `.filter(...)`, `.summary()`
- `SemanticDiff`: `added_refs`, `removed_refs`, `changed_components`, `added_nets`, `removed_nets`, `changed_nets`, `.has_changes`, `.format_summary()`

## Recipes

### 1. Read-only inspection
```python
def run(session):
    fps = session.footprints(["U2", "U5"])
    for fp in fps:
        print(f"{fp.ref} ({fp.value}) @ ({fp.x:.2f}, {fp.y:.2f}) rot={fp.rot}")
    return {"count": len(fps), "nets": len(session.net_stats())}
```

### 2. Transactional mutation (`--apply --refill --verify`)
```python
def run(session):
    session.move_fp("R1", 50.0, 42.0, rot=90)
    session.add_via("GND", 51.5, 42.0, size=0.6, drill=0.3)
    session.add_rect_zone("GND", "B.Cu", 10, 10, 60, 60, priority=0)
    return {"dirty": session.dirty}
```

### 3. Semantic schematic diff & reports (pure Python)
```python
from pcb_api import load_drc, load_erc, load_schematic, semantic_diff

drc = load_drc("float")
print(drc.summary(), "shorts:", len(drc.filter(types={"shorting_items"})))
print(semantic_diff("old.net", "new.net").format_summary())
```

## Do NOT Use

- `kiutils 1.4.8` — crashes on KiCad 10 `(net "<NAME>")` format (`L-007`).
- `kicad_tools.schema.pcb.PCB.save()` on git-tracked boards — round-trip drops/reformats ~8.4k lines (`L-019`). Use `kicad-tools` only via `ReadOnlyKToolsBackend`.
- Raw `import pcbnew` in `scratch/*.py` — deprecated for removal in KiCad 11 and prone to `SwigPyObject` traps (`L-017`).
- Wildcard `session.route(["*"])` — rejected per `L-013`; route in staged batches of `<= 15` nets.
