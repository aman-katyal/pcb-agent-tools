"""Read-only example: inspect board bounds, counts, and power net copper stats."""


def run(session):
    bx0, by0, bx1, by1 = session.board_bbox
    fps = session.footprints()
    stats = session.net_stats()
    top_nets = sorted(stats.items(), key=lambda kv: -kv[1]["length_mm"])[:8]
    print(f"Board: {session.path.name} [{bx1 - bx0:.2f} x {by1 - by0:.2f} mm]")
    print(f"Footprints: {len(fps)} | Tracks: {len(session.tracks())} | Vias: {len(session.vias())} | Zones: {len(session.zones())}")
    for name, s in top_nets:
        print(f"  {name or '(no-net)':24s} segs={s['segments']:4d} vias={s['vias']:3d} len={s['length_mm']:.1f} mm")
    return {
        "footprints": len(fps),
        "tracks": len(session.tracks()),
        "vias": len(session.vias()),
        "zones": len(session.zones()),
    }
