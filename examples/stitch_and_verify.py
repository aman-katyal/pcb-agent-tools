"""Mutating smoke example: run ONLY on a temp copy with --apply --refill --verify."""


def run(session):
    bx0, by0, bx1, by1 = session.board_bbox
    cx, cy = round((bx0 + bx1) / 2.0, 2), round((by0 + by1) / 2.0, 2)
    before = len(session.vias(net="GND"))
    session.add_via("GND", cx, cy, size=0.6, drill=0.3)
    after = len(session.vias(net="GND"))
    print(f"Added GND via @ ({cx}, {cy}) | GND vias: {before} -> {after}")
    return {"gnd_vias_before": before, "gnd_vias_after": after}
