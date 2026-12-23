"""Read-only example: score Manhattan MST wirelength across footprints."""

from pcb_api.geometry import manhattan_mst_len


def run(session):
    by_net: dict[str, list[tuple[float, float]]] = {}
    for fp in session.footprints():
        for pad in fp.pads:
            if not pad.net or pad.net in ("GND", ""):
                continue
            by_net.setdefault(pad.net, []).append((pad.x, pad.y))
    total = sum(manhattan_mst_len(pts) for pts in by_net.values())
    ranked = sorted(
        ((n, manhattan_mst_len(pts), len(pts)) for n, pts in by_net.items()),
        key=lambda row: -row[1],
    )[:10]
    print(f"Total non-GND Manhattan MST: {total:.2f} mm across {len(by_net)} nets")
    for net, length, count in ranked:
        print(f"  {net:28s} pads={count:2d} mst={length:.2f} mm")
    return {"total_mst_mm": round(total, 2), "net_count": len(by_net)}
