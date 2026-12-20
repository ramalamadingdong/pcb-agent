#!/usr/bin/env python3
"""Rip-up and re-route in finish_routes.py, on a board small enough to read.

    20 x 10 mm, two layers.

    X: two through pads at the left and right edge. It has to cross the board.
    Y: two through pads top and bottom, joined on the back by a trace that
       walls the back layer off (the "router's" trace).
    Z: a locked trace on the front that walls the front layer off for X.

X has no free path on either layer. The only way to finish the board is to
move Y: take its back-layer trace out, run X across the back, and put Y back
on the front.

Needs pcbnew (run in the container: `make test`).
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pcbnew

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from _lib import unrouted_nets  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def mm(v):
    return pcbnew.FromMM(v)


def pt(x, y):
    return pcbnew.VECTOR2I(mm(x), mm(y))


CFG = """
[layers]
copper = ["F_Cu", "B_Cu"]
planes = []
front = "F_Cu"
back = "B_Cu"

[route]
track_width_mm = 0.2
via_size_mm = 0.6
via_drill_mm = 0.3
"""


def make_board(path: Path, *, block_front_for_y: bool) -> None:
    b = pcbnew.BOARD()
    edge = pcbnew.PCB_SHAPE(b)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(pt(0, 0))
    edge.SetEnd(pt(20, 10))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(mm(0.1))
    b.Add(edge)

    nets = {}
    for name in ("X", "Y", "Z"):
        ni = pcbnew.NETINFO_ITEM(b, name)
        b.Add(ni)
        nets[name] = ni

    def tht(ref, x, y, net):
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(ref)
        fp.SetPosition(pt(x, y))
        pad = pcbnew.PAD(fp)
        pad.SetNumber("1")
        pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
        try:
            pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(1.0), mm(1.0)))
        except TypeError:
            pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetSize(pcbnew.VECTOR2I(mm(1.0), mm(1.0)))
        pad.SetDrillSize(pcbnew.VECTOR2I(mm(0.5), mm(0.5)))
        pad.SetLayerSet(pcbnew.PAD.PTHMask())
        pad.SetPosition(pt(x, y))
        pad.SetNet(nets[net])
        fp.Add(pad)
        b.Add(fp)

    tht("JX1", 1.5, 5, "X")
    tht("JX2", 18.5, 5, "X")
    tht("JY1", 10, 1.5, "Y")
    tht("JY2", 10, 8.5, "Y")

    def track(x0, y0, x1, y1, net, layer, locked=False):
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(pt(x0, y0))
        t.SetEnd(pt(x1, y1))
        t.SetWidth(mm(0.2))
        t.SetLayer(layer)
        t.SetNet(nets[net])
        t.SetLocked(locked)
        b.Add(t)

    track(10, 1.5, 10, 8.5, "Y", pcbnew.B_Cu)                 # the router's trace
    track(6, 0, 6, 10, "Z", pcbnew.F_Cu, locked=True)         # front wall for X
    if block_front_for_y:
        # ... and for Y: its top pad is boxed in on the front. (Kept clear of
        # X's pads: a trace touching a pad takes that pad's net on save.)
        track(6, 3, 20, 3, "Z", pcbnew.F_Cu, locked=True)
    pcbnew.SaveBoard(str(path), b)


def make_pin_row(path: Path) -> None:
    """A 0.5 mm pitch pin row whose other pins' tracks run straight out for
    4 mm, the way a router leaves a QFN side. The middle pin (net X) has open
    board beyond them and a through-hole pad to reach."""
    b = pcbnew.BOARD()
    edge = pcbnew.PCB_SHAPE(b)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(pt(0, 0))
    edge.SetEnd(pt(24, 16))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(mm(0.1))
    b.Add(edge)
    nets = {}
    for name in ["X", "EP"] + [f"N{i}" for i in range(10)]:
        ni = pcbnew.NETINFO_ITEM(b, name)
        b.Add(ni)
        nets[name] = ni

    def setshape(pad, w, h):
        try:
            pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT)
            pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(w), mm(h)))
        except TypeError:
            pad.SetShape(pcbnew.PAD_SHAPE_RECT)
            pad.SetSize(pcbnew.VECTOR2I(mm(w), mm(h)))

    fp = pcbnew.FOOTPRINT(b)
    fp.SetReference("U1")
    fp.SetPosition(pt(12, 12))
    row_y = 10.0
    k = 0
    for i in range(-5, 6):
        pad = pcbnew.PAD(fp)
        pad.SetNumber(str(i + 6))
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        setshape(pad, 0.25, 0.8)
        pad.SetLayerSet(pcbnew.PAD.SMDMask())
        pad.SetPosition(pt(12 + 0.5 * i, row_y))
        if i == 0:
            pad.SetNet(nets["X"])
        else:
            pad.SetNet(nets[f"N{k}"])
            k += 1
        fp.Add(pad)
    ep = pcbnew.PAD(fp)                      # the body's own copper, behind the row
    ep.SetNumber("EP")
    ep.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
    setshape(ep, 6.0, 3.0)
    ep.SetLayerSet(pcbnew.PAD.SMDMask())
    ep.SetPosition(pt(12, 12.4))
    ep.SetNet(nets["EP"])
    fp.Add(ep)
    b.Add(fp)

    j = pcbnew.FOOTPRINT(b)
    j.SetReference("J1")
    j.SetPosition(pt(20, 3))
    pad = pcbnew.PAD(j)
    pad.SetNumber("1")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
    try:
        pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_CIRCLE)
        pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(1.0), mm(1.0)))
    except TypeError:
        pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
        pad.SetSize(pcbnew.VECTOR2I(mm(1.0), mm(1.0)))
    pad.SetDrillSize(pcbnew.VECTOR2I(mm(0.5), mm(0.5)))
    pad.SetLayerSet(pcbnew.PAD.PTHMask())
    pad.SetPosition(pt(20, 3))
    pad.SetNet(nets["X"])
    j.Add(pad)
    b.Add(j)

    k = 0
    for i in range(-5, 6):
        if i == 0:
            continue
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(pt(12 + 0.5 * i, row_y))
        t.SetEnd(pt(12 + 0.5 * i, row_y - 4.0))
        t.SetWidth(mm(0.15))
        t.SetLayer(pcbnew.F_Cu)
        t.SetNet(nets[f"N{k}"])
        t.SetLocked(True)
        b.Add(t)
        k += 1
    pcbnew.SaveBoard(str(path), b)


def make_corridor(path: Path, *, closed: bool) -> None:
    """A pad smaller than a grid cell in a lane between two locked tracks,
    too narrow for the plain grid's margins and exactly wide enough for the
    rule. `closed` shuts both ends of the lane."""
    b = pcbnew.BOARD()
    edge = pcbnew.PCB_SHAPE(b)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(pt(0, 0))
    edge.SetEnd(pt(30, 10))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(mm(0.1))
    b.Add(edge)
    nets = {}
    for name in ("X", "Z1", "Z2"):
        ni = pcbnew.NETINFO_ITEM(b, name)
        b.Add(ni)
        nets[name] = ni

    fp = pcbnew.FOOTPRINT(b)
    fp.SetReference("C1")
    fp.SetPosition(pt(13, 5))
    pad = pcbnew.PAD(fp)
    pad.SetNumber("1")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
    try:
        pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT)
        pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(0.3), mm(0.3)))
    except TypeError:
        pad.SetShape(pcbnew.PAD_SHAPE_RECT)
        pad.SetSize(pcbnew.VECTOR2I(mm(0.3), mm(0.3)))
    pad.SetLayerSet(pcbnew.PAD.SMDMask())
    pad.SetPosition(pt(13, 5))
    pad.SetNet(nets["X"])
    fp.Add(pad)
    b.Add(fp)

    j = pcbnew.FOOTPRINT(b)
    j.SetReference("J1")
    j.SetPosition(pt(27, 5))
    pad = pcbnew.PAD(j)
    pad.SetNumber("1")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
    try:
        pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_CIRCLE)
        pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(1.0), mm(1.0)))
    except TypeError:
        pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
        pad.SetSize(pcbnew.VECTOR2I(mm(1.0), mm(1.0)))
    pad.SetDrillSize(pcbnew.VECTOR2I(mm(0.5), mm(0.5)))
    pad.SetLayerSet(pcbnew.PAD.PTHMask())
    pad.SetPosition(pt(27, 5))
    pad.SetNet(nets["X"])
    j.Add(pad)
    b.Add(j)

    def wall(x0, y0, x1, y1, net="Z1"):
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(pt(x0, y0))
        t.SetEnd(pt(x1, y1))
        t.SetWidth(mm(0.2))
        t.SetLayer(pcbnew.F_Cu)
        t.SetNet(nets[net])
        t.SetLocked(True)
        b.Add(t)

    # 10 mm of lane each way: further than the straight escape stub reaches
    wall(3, 4.55, 23, 4.55)
    wall(3, 5.45, 23, 5.45, "Z1" if closed else "Z2")
    if closed:
        wall(3, 4.55, 3, 5.45)
        wall(23, 4.55, 23, 5.45)
    pcbnew.SaveBoard(str(path), b)


def make_ring(path: Path) -> None:
    """A small pad inside a closed ring of ANOTHER net's router-laid track,
    too small for a via. Half the ring is redundant, so the net survives
    losing it."""
    b = pcbnew.BOARD()
    edge = pcbnew.PCB_SHAPE(b)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(pt(0, 0))
    edge.SetEnd(pt(20, 10))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(mm(0.1))
    b.Add(edge)
    nets = {}
    for name in ("X", "Y"):
        ni = pcbnew.NETINFO_ITEM(b, name)
        b.Add(ni)
        nets[name] = ni

    def pad_fp(ref, x, y, net, smd):
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(ref)
        fp.SetPosition(pt(x, y))
        pad = pcbnew.PAD(fp)
        pad.SetNumber("1")
        shape = pcbnew.PAD_SHAPE_RECT if smd else pcbnew.PAD_SHAPE_CIRCLE
        size = 0.3 if smd else 1.0
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD if smd else pcbnew.PAD_ATTRIB_PTH)
        try:
            pad.SetShape(pcbnew.F_Cu, shape)
            pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(size), mm(size)))
        except TypeError:
            pad.SetShape(shape)
            pad.SetSize(pcbnew.VECTOR2I(mm(size), mm(size)))
        if smd:
            pad.SetLayerSet(pcbnew.PAD.SMDMask())
        else:
            pad.SetDrillSize(pcbnew.VECTOR2I(mm(0.5), mm(0.5)))
            pad.SetLayerSet(pcbnew.PAD.PTHMask())
        pad.SetPosition(pt(x, y))
        pad.SetNet(nets[net])
        fp.Add(pad)
        b.Add(fp)

    pad_fp("C1", 10, 5, "X", True)
    pad_fp("JX", 10, 8.5, "X", False)
    pad_fp("JY1", 2, 5, "Y", False)
    pad_fp("JY2", 18, 5, "Y", False)
    r = 0.6
    pts = [((2, 5), (10 - r, 5)), ((10 + r, 5), (18, 5)),
           ((10 - r, 5), (10 - r, 5 - r)), ((10 - r, 5 - r), (10 + r, 5 - r)), ((10 + r, 5 - r), (10 + r, 5)),
           ((10 - r, 5), (10 - r, 5 + r)), ((10 - r, 5 + r), (10 + r, 5 + r)), ((10 + r, 5 + r), (10 + r, 5))]
    for a, c in pts:
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(pt(*a))
        t.SetEnd(pt(*c))
        t.SetWidth(mm(0.2))
        t.SetLayer(pcbnew.F_Cu)
        t.SetNet(nets["Y"])
        b.Add(t)
    pcbnew.SaveBoard(str(path), b)


def make_notch(path: Path) -> None:
    """A surface pad standing in the notch of a U-shaped area that keeps
    tracks out. The notch is open board; only the area's bounding rectangle
    covers it. The net's other pad is below, outside."""
    b = pcbnew.BOARD()
    edge = pcbnew.PCB_SHAPE(b)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(pt(0, 0))
    edge.SetEnd(pt(20, 12))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(mm(0.1))
    b.Add(edge)
    ni = pcbnew.NETINFO_ITEM(b, "X")
    b.Add(ni)
    for ref, x, y in (("U1", 10, 5), ("R1", 10, 10)):
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(ref)
        fp.SetPosition(pt(x, y))
        pad = pcbnew.PAD(fp)
        pad.SetNumber("1")
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT)
        pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(0.4), mm(0.4)))
        pad.SetLayerSet(pcbnew.PAD.SMDMask())
        pad.SetPosition(pt(x, y))
        pad.SetNet(ni)
        fp.Add(pad)
        b.Add(fp)
    z = pcbnew.ZONE(b)
    z.SetIsRuleArea(True)
    z.SetDoNotAllowTracks(True)
    z.SetDoNotAllowVias(True)
    z.SetDoNotAllowZoneFills(False)
    z.SetDoNotAllowPads(False)
    z.SetDoNotAllowFootprints(False)
    z.SetLayerSet(pcbnew.LSET.AllCuMask())
    o = z.Outline()
    o.NewOutline()
    # a U, open downward: the notch is x 9..11, y 4..8
    for x, y in ((6, 3), (14, 3), (14, 8), (11, 8), (11, 4), (9, 4), (9, 8), (6, 8)):
        o.Append(mm(x), mm(y))
    b.Add(z)
    pcbnew.SaveBoard(str(path), b)


def make_chain(path: Path, n: int) -> None:
    """One net on `n` surface pads in a row on an empty board: n-1 links to
    lay, each of them trivially free."""
    b = pcbnew.BOARD()
    edge = pcbnew.PCB_SHAPE(b)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(pt(0, 0))
    edge.SetEnd(pt(3 * n + 3, 10))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(mm(0.1))
    b.Add(edge)
    ni = pcbnew.NETINFO_ITEM(b, "X")
    b.Add(ni)
    for k in range(n):
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(f"R{k + 1}")
        fp.SetPosition(pt(3 + 3 * k, 5))
        pad = pcbnew.PAD(fp)
        pad.SetNumber("1")
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT)
        pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(0.4), mm(0.4)))
        pad.SetLayerSet(pcbnew.PAD.SMDMask())
        pad.SetPosition(pt(3 + 3 * k, 5))
        pad.SetNet(ni)
        fp.Add(pad)
        b.Add(fp)
    pcbnew.SaveBoard(str(path), b)


def make_back_land(path: Path) -> None:
    """A net from a front-side pad to a long land on the BACK of the board:
    the link has to change layer, and the nearest place for its via is the
    middle of that land."""
    b = pcbnew.BOARD()
    edge = pcbnew.PCB_SHAPE(b)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(pt(0, 0))
    edge.SetEnd(pt(30, 12))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(mm(0.1))
    b.Add(edge)
    ni = pcbnew.NETINFO_ITEM(b, "X")
    b.Add(ni)
    for ref, x, y, w, h, back in (("U1", 6, 6, 0.4, 0.4, False), ("J1", 22, 6, 2.4, 0.5, True)):
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(ref)
        fp.SetPosition(pt(x, y))
        pad = pcbnew.PAD(fp)
        pad.SetNumber("1")
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT)
        pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(w), mm(h)))
        ls = pcbnew.LSET()
        for l in ((pcbnew.B_Cu, pcbnew.B_Mask, pcbnew.B_Paste) if back
                  else (pcbnew.F_Cu, pcbnew.F_Mask, pcbnew.F_Paste)):
            ls.AddLayer(l)
        pad.SetLayerSet(ls)
        pad.SetPosition(pt(x, y))
        pad.SetNet(ni)
        fp.Add(pad)
        b.Add(fp)
    pcbnew.SaveBoard(str(path), b)


def make_boxed(path: Path, *, corner_pads: bool, h: float = 1.6, lock: bool = True) -> None:
    """A small surface pad inside a closed, LOCKED ring of another net's
    track on its own layer: the only way out is a via inside the ring.

    corner_pads: four foreign pads in the ring's corners, so every via site
    is beside a pad corner (legal by the pad's real shape, not by its padded
    bounding box). Otherwise a wide, unlocked track of another net runs
    under the ring on the back layer, under every via site."""
    b = pcbnew.BOARD()
    edge = pcbnew.PCB_SHAPE(b)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(pt(0, 0))
    edge.SetEnd(pt(20, 14))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(mm(0.1))
    b.Add(edge)
    nets = {}
    for n in ("X", "Y", "W", "Z1", "Z2", "Z3", "Z4"):
        nets[n] = pcbnew.NETINFO_ITEM(b, n)
        b.Add(nets[n])

    def pad(ref, x, y, net, size, smd=True):
        fp = pcbnew.FOOTPRINT(b)
        fp.SetReference(ref)
        fp.SetPosition(pt(x, y))
        p = pcbnew.PAD(fp)
        p.SetNumber("1")
        p.SetAttribute(pcbnew.PAD_ATTRIB_SMD if smd else pcbnew.PAD_ATTRIB_PTH)
        p.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_RECT if smd else pcbnew.PAD_SHAPE_CIRCLE)
        p.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(size), mm(size)))
        if smd:
            p.SetLayerSet(pcbnew.PAD.SMDMask())
        else:
            p.SetDrillSize(pcbnew.VECTOR2I(mm(0.5), mm(0.5)))
            p.SetLayerSet(pcbnew.PAD.PTHMask())
        p.SetPosition(pt(x, y))
        p.SetNet(nets[net])
        fp.Add(p)
        b.Add(fp)

    pad("U1", 10, 6, "X", 0.3)
    pad("JX", 10, 11, "X", 1.0, smd=False)
    if corner_pads:
        for k, (dx, dy) in enumerate(((.85, .85), (-.85, .85), (.85, -.85), (-.85, -.85))):
            pad(f"C{k + 1}", 10 + dx, 6 + dy, f"Z{k + 1}", 0.6)
    else:
        pad("W1", 3, 6, "W", 1.0, smd=False)
        pad("W2", 17, 6, "W", 1.0, smd=False)
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(pt(3, 6))
        t.SetEnd(pt(17, 6))
        t.SetWidth(mm(1.2))
        t.SetLayer(pcbnew.B_Cu)
        t.SetNet(nets["W"])
        b.Add(t)
    for a, c in (((10 - h, 6 - h), (10 + h, 6 - h)), ((10 + h, 6 - h), (10 + h, 6 + h)),
                 ((10 + h, 6 + h), (10 - h, 6 + h)), ((10 - h, 6 + h), (10 - h, 6 - h))):
        t = pcbnew.PCB_TRACK(b)
        t.SetStart(pt(*a))
        t.SetEnd(pt(*c))
        t.SetWidth(mm(0.2))
        t.SetLayer(pcbnew.F_Cu)
        t.SetNet(nets["Y"])
        t.SetLocked(lock)
        b.Add(t)
    pcbnew.SaveBoard(str(path), b)


def tracks(path: Path) -> set:
    b = pcbnew.LoadBoard(str(path))
    out = set()
    for t in b.GetTracks():
        if t.Type() == pcbnew.PCB_VIA_T:
            out.add(("via", t.GetPosition().x, t.GetPosition().y, t.GetNetname()))
        else:
            a, c = (t.GetStart().x, t.GetStart().y), (t.GetEnd().x, t.GetEnd().y)
            out.add((t.GetLayer(), min(a, c), max(a, c), t.GetNetname()))
    return out


def finish(board: Path, cfg: Path, *extra: str):
    p = subprocess.run([sys.executable, str(HERE / "finish_routes.py"), "--board", str(board),
                        "--config", str(cfg), "--netlist", str(cfg.parent / "netlist.csv"), *extra],
                       capture_output=True, text=True)
    data = {}
    for line in reversed(p.stdout.strip().splitlines()):
        try:
            data = json.loads(line)
            break
        except json.JSONDecodeError:
            continue
    return p, data


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        cfg = td / "board.toml"
        cfg.write_text(CFG)
        # The multi-layer search solves the rip-up boards without moving
        # anything, so the rip-up cases run with it off.
        cfg_rip = td / "rip.toml"
        cfg_rip.write_text(CFG + "\n[route.completion]\nmulti_layer = false\n")
        (td / "netlist.csv").write_text("")

        # 1. the rip-up finishes a board the plain pass cannot
        board = td / "a.kicad_pcb"
        make_board(board, block_front_for_y=False)
        before = unrouted_nets(board)["nets"]
        check("the test board starts with X unrouted and Y routed", list(before) == ["X"], str(before))
        p, d = finish(board, cfg_rip)
        left = unrouted_nets(board)["nets"]
        check("X is routed by moving Y, and Y is put back",
              p.returncode == 0 and not left and not d.get("unfixed")
              and d.get("ripped") == [{"net": "X", "layer": "B.Cu", "moved": ["Y"]}],
              f"rc={p.returncode} left={left} json={d} err={p.stderr[-600:]}")
        board2 = td / "a2.kicad_pcb"
        make_board(board2, block_front_for_y=False)
        was2 = tracks(board2)
        p2, d2 = finish(board2, cfg)
        check("with the multi-layer search on, X hops layers and nothing is moved",
              p2.returncode == 0 and not unrouted_nets(board2)["nets"] and not d2.get("ripped")
              and was2 <= tracks(board2) and "via(s)" in p2.stderr,
              f"rc={p2.returncode} json={d2} err={p2.stderr[-400:]}")
        check("the locked front trace was not touched",
              any(t[0] == pcbnew.F_Cu and t[3] == "Z" for t in tracks(board)))

        # 2. with rip-up switched off the same board is reported unfinished
        board = td / "b.kicad_pcb"
        make_board(board, block_front_for_y=False)
        cfg_off = td / "off.toml"
        cfg_off.write_text(CFG + "\n[route.completion]\nrip_up = false\nmulti_layer = false\n")
        p, d = finish(board, cfg_off)
        check("rip_up = false leaves X unfinished and says so",
              p.returncode == 2 and d.get("unfixed") == ["X"], f"rc={p.returncode} json={d}")

        # 3. copper that was there before the router is never moved
        board = td / "c.kicad_pcb"
        make_board(board, block_front_for_y=False)
        orig = td / "c.orig.kicad_pcb"
        orig.write_bytes(board.read_bytes())
        was = tracks(board)
        p, d = finish(board, cfg_rip, "--protect", str(orig))
        check("--protect: Y's trace is not ripped, X is reported unfinished",
              p.returncode == 2 and d.get("unfixed") == ["X"] and tracks(board) == was,
              f"rc={p.returncode} json={d}")

        # 4. a rip-up that cannot put its victim back is undone exactly
        board = td / "d.kicad_pcb"
        make_board(board, block_front_for_y=True)
        was = tracks(board)
        p, d = finish(board, cfg_rip)
        check("a victim with nowhere to go: the rip-up is rolled back, board unchanged",
              p.returncode == 2 and d.get("unfixed") == ["X"] and not d.get("ripped")
              and tracks(board) == was and "undone" in p.stderr,
              f"rc={p.returncode} json={d} diff={sorted(map(str, tracks(board) ^ was))[:6]}")

        check("a T-junction is one piece of copper, not a net to complete",
              d.get("nets_worked") == ["X"], str(d.get("nets_worked")))

        # 6. a pin boxed in by its neighbours' straight tracks
        for label, extra in (("on another layer, by a via past the row", ()),
                             ("on the pad's own layer", ("--only", "X", "--front-first"))):
            board = td / "pinrow.kicad_pcb"
            make_pin_row(board)
            was = tracks(board)
            p, d = finish(board, cfg, *extra)
            left = unrouted_nets(board)["nets"]
            got = tracks(board)
            stub = [t for t in got - was if t[0] == pcbnew.F_Cu and t[3] == "X"
                    and t[1][0] == t[2][0] == mm(12) and max(t[1][1], t[2][1]) == mm(10)]
            check(f"a fine-pitch pin leaves its row by a straight stub: {label}",
                  p.returncode == 0 and not left and not d.get("unfixed") and len(stub) == 1
                  and was <= got,
                  f"rc={p.returncode} left={left} json={d} err={p.stderr[-500:]}")

        # 7. the verified search: a lane the plain grid's margins close
        board = td / "lane.kicad_pcb"
        make_corridor(board, closed=False)
        was = tracks(board)
        p, d = finish(board, cfg)
        left = unrouted_nets(board)["nets"]
        check("a pad in a lane only as wide as the rule is routed by the verified search",
              p.returncode == 0 and not left and "(verified search)" in p.stderr and was <= tracks(board),
              f"rc={p.returncode} left={left} json={d} err={p.stderr[-500:]}")

        board = td / "lane_pre.kicad_pcb"
        make_corridor(board, closed=False)
        p, d = finish(board, cfg, "--only", "X", "--front-first")
        check("pre-route mode uses the verified search too",
              p.returncode == 0 and not d.get("unfixed") and "(verified search)" in p.stderr,
              f"rc={p.returncode} json={d} err={p.stderr[-400:]}")

        board = td / "ring.kicad_pcb"
        make_ring(board)
        cfg_norip = td / "norip.toml"
        cfg_norip.write_text(CFG + "\n[route.completion]\nrip_up = false\n")
        p, d = finish(board, cfg_norip)
        check("a pad ringed by another net's track is walled in when nothing may be moved",
              p.returncode == 2 and "walled in" in p.stderr, f"rc={p.returncode} err={p.stderr[-300:]}")
        make_ring(board)
        p, d = finish(board, cfg)
        left = unrouted_nets(board)["nets"]
        check("the verified search frees a walled-in pad by moving the track that closes it",
              p.returncode == 0 and not left and [r["moved"] for r in d.get("ripped", [])] == [["Y"]],
              f"rc={p.returncode} left={left} json={d} err={p.stderr[-500:]}")

        board = td / "pocket.kicad_pcb"
        make_corridor(board, closed=True)
        was = tracks(board)
        p, d = finish(board, cfg)
        check("a pad closed in by locked copper is reported as walled in, board unchanged",
              p.returncode == 2 and d.get("unfixed") == ["X"] and "walled in" in p.stderr
              and tracks(board) == was,
              f"rc={p.returncode} json={d} err={p.stderr[-500:]}")

        # 5. pre-route mode: only the named net, front layer first, no rip
        board = td / "e.kicad_pcb"
        make_board(board, block_front_for_y=False)
        b = pcbnew.LoadBoard(str(board))
        for t in list(b.GetTracks()):
            b.Remove(t)
        pcbnew.SaveBoard(str(board), b)
        p, d = finish(board, cfg, "--only", "Y", "--front-first")
        got = tracks(board)
        check("--only Y --front-first routes Y on the front and leaves X alone",
              p.returncode == 0 and d.get("nets_worked") == ["Y"]
              and got and all(t[0] == pcbnew.F_Cu and t[3] == "Y" for t in got),
              f"rc={p.returncode} json={d} tracks={sorted(map(str, got))[:6]}")

    # 7. a no-track area is its outline, not its bounding rectangle
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "netlist.csv").write_text("Net,Ref,Pin\nX,U1,1\nX,R1,1\n")
        board, cfg = td / "notch.kicad_pcb", td / "board.toml"
        cfg.write_text(CFG)
        make_notch(board)
        p, d = finish(board, cfg)
        got = [t for t in tracks(board)]
        def in_arms(x, y):
            return mm(3) < y < mm(8) and (mm(6) < x < mm(9) or mm(11) < x < mm(14))
        inside = [t for t in got if (in_arms(t[1], t[2]) if t[0] == "via"
                                     else any(in_arms(*q) for q in t[1:3]))]
        check("a pin in the notch of a U-shaped no-track area is left through the notch",
              p.returncode == 0 and not d.get("unfixed") and got and not inside,
              f"rc={p.returncode} {d.get('unfixed')} {sorted(map(str, got))[:6]} {p.stderr[-300:]}")

    # 8. a via never lands in a pad the via-in-pad gate protects, either side
    with tempfile.TemporaryDirectory() as td:
        import _lib
        import _rules
        td = Path(td)
        (td / "netlist.csv").write_text("Net,Ref,Pin\nX,U1,1\nX,J1,1\n")
        board, cfg = td / "land.kicad_pcb", td / "board.toml"
        cfg.write_text(CFG)
        make_back_land(board)
        p, d = finish(board, cfg, "--only", "X", "--front-first", "--lock")
        rules = _rules.load_or_fail(_lib.load_config(str(cfg)))
        vip = _rules.vias_in_pads(pcbnew.LoadBoard(str(board)), rules)
        nvias = len([t for t in tracks(board) if t[0] == "via"])
        check("a link to a back-side land puts its via beside the land, not in it",
              p.returncode == 0 and not d.get("unfixed") and nvias >= 1 and not vip,
              f"rc={p.returncode} {d.get('unfixed')} vias={nvias} {vip} {p.stderr[-300:]}")

        # the gate tests the pad's copper, not its bounding box
        br = pcbnew.BOARD()
        fp = pcbnew.FOOTPRINT(br)
        fp.SetReference("MK1")
        fp.SetPosition(pt(10, 10))
        pad = pcbnew.PAD(fp)
        pad.SetNumber("1")
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        pad.SetShape(pcbnew.F_Cu, pcbnew.PAD_SHAPE_CIRCLE)
        pad.SetSize(pcbnew.F_Cu, pcbnew.VECTOR2I(mm(2), mm(2)))
        pad.SetLayerSet(pcbnew.PAD.SMDMask())
        pad.SetPosition(pt(10, 10))
        fp.Add(pad)
        br.Add(fp)
        for x, y in ((11.05, 11.05), (10.2, 10.1), (11.2, 10)):
            v = pcbnew.PCB_VIA(br)
            v.SetPosition(pt(x, y))
            v.SetWidth(pcbnew.F_Cu, mm(0.6))
            v.SetDrill(mm(0.3))
            br.Add(v)
        hows = {(h["x"], h["y"]): h["how"] for h in _rules.vias_in_pads(br, rules)}
        check("a via in the empty corner of a round pad's bounding box is not in the pad",
              (11.05, 11.05) not in hows, str(hows))
        check("a via on the round pad, and one whose ring touches it, still are",
              hows.get((10.2, 10.1)) == "centre in pad"
              and hows.get((11.2, 10.0)) == "ring overlaps pad", str(hows))

    # 9. a pad shut in on its own layer gets out through a via beside it
    with tempfile.TemporaryDirectory() as td:
        import _lib
        import _rules
        td = Path(td)
        cfg = td / "board.toml"
        cfg.write_text(CFG + "clearance_mm = 0.15\n\n[route.completion]\nclearance_mm = 0.2\n")
        rules = _rules.load_or_fail(_lib.load_config(str(cfg)))

        def inside_ring(path):
            return [t for t in tracks(path) if t[0] == "via" and t[3] == "X"
                    and abs(t[1] - mm(10)) < mm(1.6) and abs(t[2] - mm(6)) < mm(1.6)]

        (td / "netlist.csv").write_text("Net,Ref,Pin\nX,U1,1\nX,JX,1\n")
        board = td / "corners.kicad_pcb"
        make_boxed(board, corner_pads=True)
        p, d = finish(board, cfg)
        vip = _rules.vias_in_pads(pcbnew.LoadBoard(str(board)), rules)
        check("a via site beside a pad's corner is judged by the pad's shape, not its padded box",
              p.returncode == 0 and not d.get("unfixed") and len(inside_ring(board)) == 1
              and not vip and not unrouted_nets(board)["nets"],
              f"rc={p.returncode} {d.get('unfixed')} {vip} {p.stderr[-300:]}")

        (td / "netlist.csv").write_text("Net,Ref,Pin\nX,U1,1\nX,JX,1\nW,W1,1\nW,W2,1\n")
        board = td / "under.kicad_pcb"
        make_boxed(board, corner_pads=False)
        p, d = finish(board, cfg)
        vip = _rules.vias_in_pads(pcbnew.LoadBoard(str(board)), rules)
        check("a via may displace a movable track on another layer, which is then put back",
              p.returncode == 0 and not d.get("unfixed") and len(inside_ring(board)) == 1
              and [r for r in d.get("ripped", []) if r.get("moved") == ["W"]]
              and not vip and not unrouted_nets(board)["nets"],
              f"rc={p.returncode} {d.get('unfixed')} {d.get('ripped')} {vip} {p.stderr[-300:]}")

    # 10. a locked track that sits too close to a foreign pad is left, and said
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        cfg = td / "board.toml"
        cfg.write_text(CFG)
        (td / "netlist.csv").write_text("Net,Ref,Pin\nX,U1,1\nX,JX,1\n")
        ring = {}
        for lock in (True, False):
            board = td / f"graze{int(lock)}.kicad_pcb"
            # the ring's tracks run 0.05 mm from the corner pads
            make_boxed(board, corner_pads=True, h=1.3, lock=lock)
            p, d = finish(board, cfg)
            ring[lock] = (len([t for t in tracks(board) if t[0] != "via" and t[3] == "Y"]),
                          d.get("locked_too_close"), p.stderr)
        check("locked tracks too close to a foreign pad stay on the board and are counted",
              ring[True][0] == 4 and ring[True][1] == 4 and "LOCKED" in ring[True][2],
              str(ring[True][:2]))
        check("the same tracks, not locked, are stripped as before",
              ring[False][0] == 0 and ring[False][1] == 0, str(ring[False][:2]))

    # 11. a net in many pieces gets as many links as it has pieces to join
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        cfg = td / "board.toml"
        cfg.write_text(CFG)
        n = 20
        (td / "netlist.csv").write_text("Net,Ref,Pin\n" + "".join(f"X,R{k + 1},1\n" for k in range(n)))
        for label, extra in (("the completion pass", ()),
                             ("the pre-route", ("--only", "X", "--front-first"))):
            board = td / f"chain{len(extra)}.kicad_pcb"
            make_chain(board, n)
            p, d = finish(board, cfg, *extra)
            check(f"{label} joins a {n}-pad net on an empty board",
                  p.returncode == 0 and not d.get("unfixed") and not unrouted_nets(board)["nets"],
                  f"rc={p.returncode} {d.get('unfixed')} {p.stderr[-300:]}")

    # 6. the retry ladder's memory
    import route
    check("the nets the last attempt left open are routed first on the next",
          route.learn_from(["B", "C"], [], set(), 3) == ["B", "C"])
    check("nets learned earlier are dropped, not carried forward",
          route.learn_from(["B"], ["A"], set(), 3) == ["B"])
    check("[route] fixed_nets are never pre-routed by the ladder",
          route.learn_from(["RF", "A"], [], {"RF"}, 3) == ["A"])
    check("the pre-route list is capped",
          route.learn_from(["A", "B", "C", "D"], [], set(), 3) == ["A", "B", "C"])

    print("all passed" if not failures else f"{len(failures)} FAILED: {failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
