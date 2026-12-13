#!/usr/bin/env python3
"""
Self-contained KiCad 10 visual PCB diff viewer (KiRI-style <feColorMatrix> SVG overlay).

Compares a base Git ref (default HEAD) against the current working-tree .kicad_pcb
and writes a zero-CDN offline HTML file with layer tabs and pan/zoom.
"""

from __future__ import annotations

import argparse
import base64
import html
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_board import discover_project, find_kicad_cli

DIFF_LAYERS = ("F.Cu", "B.Cu", "In1.Cu", "In2.Cu", "F.SilkS")


def _export_layer_svg(kicad_cli: str, pcb_path: Path, layer: str, out_svg: Path) -> str | None:
    env = os.environ.copy()
    env["LANG"] = "en"
    res = subprocess.run(
        [
            kicad_cli, "pcb", "export", "svg",
            "--output", str(out_svg),
            "--layers", f"Edge.Cuts,{layer}",
            "--black-and-white",
            "--page-size-mode", "0",
            str(pcb_path),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
    )
    if res.returncode != 0 or not out_svg.exists():
        return None
    return base64.b64encode(out_svg.read_bytes()).decode("ascii")


def generate_visual_diff(board_dir: Path, base_ref: str, out_html: Path) -> Path:
    _, _, pcb_path = discover_project(board_dir)
    kicad_cli = find_kicad_cli()

    git_root = subprocess.run(
        ["git", "-C", str(board_dir), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    rel_pcb = pcb_path.resolve().relative_to(Path(git_root).resolve()).as_posix()
    old_bytes = subprocess.run(
        ["git", "-C", git_root, "show", f"{base_ref}:{rel_pcb}"],
        capture_output=True, check=True,
    ).stdout

    layers_data: list[tuple[str, str, str]] = []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        old_pcb = tmp / f"base_{pcb_path.name}"
        old_pcb.write_bytes(old_bytes)
        for lay in DIFF_LAYERS:
            old_b64 = _export_layer_svg(kicad_cli, old_pcb, lay, tmp / f"old_{lay}.svg")
            new_b64 = _export_layer_svg(kicad_cli, pcb_path, lay, tmp / f"new_{lay}.svg")
            if old_b64 and new_b64:
                layers_data.append((lay, old_b64, new_b64))

    tabs_html = "\n".join(
        f'<button class="tab{" active" if i == 0 else ""}" onclick="showLayer(\'{html.escape(lay)}\', this)">{html.escape(lay)}</button>'
        for i, (lay, _, _) in enumerate(layers_data)
    )
    js_layers = ",\n".join(
        f'"{lay}": {{old: "data:image/svg+xml;base64,{old_b64}", new: "data:image/svg+xml;base64,{new_b64}"}}'
        for lay, old_b64, new_b64 in layers_data
    )
    first_lay = layers_data[0][0] if layers_data else ""

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>PCB Visual Diff: {html.escape(pcb_path.name)} ({html.escape(base_ref)} vs working tree)</title>
<style>
  body {{ margin:0; font-family: system-ui, sans-serif; background:#11161d; color:#e6edf3; display:flex; flex-direction:column; height:100vh; }}
  header {{ padding:10px 16px; background:#161b22; border-bottom:1px solid #30363d; display:flex; align-items:center; gap:12px; flex-wrap:wrap; }}
  .tab {{ background:#21262d; color:#c9d1d9; border:1px solid #30363d; padding:6px 12px; border-radius:6px; cursor:pointer; }}
  .tab.active {{ background:#1f6feb; color:#fff; border-color:#388bfd; }}
  .legend {{ margin-left:auto; font-size:13px; display:flex; gap:14px; }}
  .cyan {{ color:#00ffff; }} .red {{ color:#ff6b6b; }}
  #stage {{ flex:1; overflow:hidden; position:relative; cursor:grab; background:#0d1117; }}
  svg {{ width:100%; height:100%; }}
</style>
</head>
<body>
<header>
  <strong>{html.escape(pcb_path.name)}</strong>
  <span>{html.escape(base_ref)} &rarr; working tree</span>
  <div>{tabs_html}</div>
  <button class="tab" onclick="toggleMode()">Toggle: <span id="mode">Overlay</span></button>
  <button class="tab" onclick="resetView()">Reset Zoom</button>
  <div class="legend"><span class="cyan">&#9632; Added</span><span class="red">&#9632; Removed</span><span>&#9632; Unchanged (gray)</span></div>
</header>
<div id="stage">
  <svg id="svg" viewBox="0 0 1000 1000">
    <defs>
      <filter id="f-new"><feColorMatrix type="matrix" values="0 0 0 0 0  0 0 0 0 1  0 0 0 0 1  0 0 0 0.85 0"/></filter>
      <filter id="f-old"><feColorMatrix type="matrix" values="0 0 0 0 1  0 0 0 0 0.25  0 0 0 0 0.25  0 0 0 0.65 0"/></filter>
    </defs>
    <g id="vp">
      <image id="img-old" x="0" y="0" width="1000" height="1000" filter="url(#f-old)"/>
      <image id="img-new" x="0" y="0" width="1000" height="1000" filter="url(#f-new)"/>
    </g>
  </svg>
</div>
<script>
const LAYERS = {{\n{js_layers}\n}};
let mode = 0, scale = 1, tx = 0, ty = 0, drag = false, sx = 0, sy = 0;
const imgOld = document.getElementById('img-old'), imgNew = document.getElementById('img-new'), vp = document.getElementById('vp');
function showLayer(lay, btn) {{
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  imgOld.setAttribute('href', LAYERS[lay].old);
  imgNew.setAttribute('href', LAYERS[lay].new);
}}
function toggleMode() {{
  mode = (mode + 1) % 3;
  const lbl = ['Overlay', 'New Only', 'Base Only'][mode];
  document.getElementById('mode').textContent = lbl;
  imgOld.style.display = mode === 1 ? 'none' : 'inline';
  imgNew.style.display = mode === 2 ? 'none' : 'inline';
}}
function applyTx() {{ vp.setAttribute('transform', `translate(${{tx}},${{ty}}) scale(${{scale}})`); }}
function resetView() {{ scale = 1; tx = 0; ty = 0; applyTx(); }}
const st = document.getElementById('stage');
st.addEventListener('wheel', e => {{ e.preventDefault(); const f = e.deltaY < 0 ? 1.15 : 0.87; scale = Math.max(0.5, Math.min(20, scale * f)); applyTx(); }});
st.addEventListener('mousedown', e => {{ drag = true; sx = e.clientX - tx; sy = e.clientY - ty; }});
window.addEventListener('mouseup', () => drag = false);
window.addEventListener('mousemove', e => {{ if (!drag) return; tx = e.clientX - sx; ty = e.clientY - sy; applyTx(); }});
if ("{first_lay}") showLayer("{first_lay}", document.querySelector('.tab'));
</script>
</body>
</html>"""
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(doc, encoding="utf-8")
    return out_html


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate self-contained KiCad visual PCB diff HTML")
    ap.add_argument("board_dir", type=Path)
    ap.add_argument("--base", default="HEAD", help="Git ref to compare against (default: HEAD)")
    ap.add_argument("--out", type=Path, default=None, help="Output HTML path")
    args = ap.parse_args()
    out = args.out or (args.board_dir / "visual_diff.html")
    res = generate_visual_diff(args.board_dir.resolve(), args.base, out)
    print(f"Visual diff written -> {res}")


if __name__ == "__main__":
    main()
