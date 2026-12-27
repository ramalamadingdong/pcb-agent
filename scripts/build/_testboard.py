"""Small boards for the tests, a line per item. Needs pcbnew.

    b = TestBoard(40, 30, layers=4)
    b.pour("GND", "In1.Cu")
    b.part("U1", 20, 15, [("1", -1, 0, 0.6, 0.3, "VDD"), ("2", 1, 0, 0.6, 0.3, "GND")])
    b.track("VDD", "F.Cu", [(19, 15), (10, 15)], 0.3)
    b.save(path)

Everything is in the board frame, like board.toml: origin at the outline's
bottom-left corner, X right, Y up, mm. Each fault gets the smallest board that
shows it, so a test says in a few lines what the fault needs. Nothing here
comes from a real board.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pcbnew

HERE = Path(__file__).resolve().parent
MM = pcbnew.FromMM
# The outline's bottom-left corner on KiCad's page. Off the round numbers, so
# that a pass which mixes up the two frames does not get away with it.
ORIGIN = (71.3, 92.7)


def at(x: float, y: float) -> pcbnew.VECTOR2I:
    return pcbnew.VECTOR2I(MM(ORIGIN[0] + x), MM(ORIGIN[1] - y))


def back(p) -> tuple[float, float]:
    """A KiCad point in the board frame, mm."""
    return round(pcbnew.ToMM(p.x) - ORIGIN[0], 4), round(ORIGIN[1] - pcbnew.ToMM(p.y), 4)


class TestBoard:
    """A board under construction."""

    def __init__(self, width: float = 40, height: float = 30, layers: int = 2,
                 outline: list[tuple[float, float]] | None = None):
        self.b = pcbnew.BOARD()
        self.b.SetCopperLayerCount(layers)
        self.size = width, height
        self.shape(outline or [(0, 0), (width, 0), (width, height), (0, height)])

    def shape(self, points: list[tuple[float, float]], layer: str = "Edge.Cuts") -> None:
        """A closed line: the outline, or a cut-out in it."""
        for p, q in zip(points, points[1:] + points[:1]):
            s = pcbnew.PCB_SHAPE(self.b)
            s.SetShape(pcbnew.SHAPE_T_SEGMENT)
            s.SetStart(at(*p))
            s.SetEnd(at(*q))
            s.SetLayer(self.b.GetLayerID(layer))
            s.SetWidth(MM(0.05))
            self.b.Add(s)

    def net(self, name: str):
        if not name:
            return None
        have = self.b.FindNet(name)
        if have is None:
            have = pcbnew.NETINFO_ITEM(self.b, name)
            self.b.Add(have)
        return have

    def part(self, ref: str, x: float, y: float, pads: list[tuple], *, side: str = "F",
             rot: float = 0, name: str = "Test:Part", locked: bool = False):
        """pads: (number, dx, dy, width, height, net[, drill]) in the part's own
        frame, Y up. A drill makes it a plated through-hole pad."""
        fp = pcbnew.FOOTPRINT(self.b)
        fp.SetReference(ref)
        lib, _, item = name.partition(":")
        fp.SetFPID(pcbnew.LIB_ID(lib, item))
        self.b.Add(fp)
        for num, dx, dy, w, h, net, *drill in pads:
            p = pcbnew.PAD(fp)
            p.SetNumber(num)
            p.SetShape(pcbnew.PAD_SHAPE_RECTANGLE)
            p.SetSize(pcbnew.VECTOR2I(MM(w), MM(h)))
            if drill:
                p.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
                p.SetLayerSet(pcbnew.PAD.PTHMask())
                p.SetDrillSize(pcbnew.VECTOR2I(MM(drill[0]), MM(drill[0])))
            else:
                p.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
                p.SetLayerSet(pcbnew.PAD.SMDMask())
            p.SetPosition(pcbnew.VECTOR2I(MM(dx), MM(-dy)))
            if net:
                p.SetNet(self.net(net))
            fp.Add(p)
        fp.SetPosition(at(x, y))
        if side == "B":
            fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
        fp.SetOrientationDegrees(rot)
        fp.SetLocked(locked)
        return fp

    def track(self, net: str, layer: str, points: list[tuple[float, float]], width: float = 0.25,
              locked: bool = False) -> list:
        out = []
        for p, q in zip(points, points[1:]):
            t = pcbnew.PCB_TRACK(self.b)
            t.SetStart(at(*p))
            t.SetEnd(at(*q))
            t.SetWidth(MM(width))
            t.SetLayer(self.b.GetLayerID(layer))
            t.SetNet(self.net(net))
            t.SetLocked(locked)
            self.b.Add(t)
            out.append(t)
        return out

    def via(self, net: str, x: float, y: float, size: float = 0.6, drill: float = 0.3,
            locked: bool = False):
        v = pcbnew.PCB_VIA(self.b)
        v.SetPosition(at(x, y))
        v.SetWidth(MM(size))
        v.SetDrill(MM(drill))
        v.SetNet(self.net(net))
        v.SetLocked(locked)
        self.b.Add(v)
        return v

    def pour(self, net: str, layer: str, box: tuple | None = None, *, clearance: float = 0.2,
             priority: int = 0):
        z = pcbnew.ZONE(self.b)
        z.SetLayer(self.b.GetLayerID(layer))
        if net:                 # an opening in the mask has none
            z.SetNet(self.net(net))
        x1, y1, x2, y2 = box or (0.5, 0.5, self.size[0] - 0.5, self.size[1] - 0.5)
        z.Outline().NewOutline()
        for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
            z.Outline().Append(at(x, y))
        z.SetLocalClearance(MM(clearance))
        z.SetMinThickness(MM(0.15))
        z.SetAssignedPriority(priority)
        self.b.Add(z)
        return z

    def keepout(self, layers: list[str], box: tuple, *, tracks: bool = True, vias: bool = True,
                pours: bool = False):
        """A rule area. tracks, vias, pours: what it forbids."""
        z = pcbnew.ZONE(self.b)
        z.SetIsRuleArea(True)
        z.SetDoNotAllowTracks(tracks)
        z.SetDoNotAllowVias(vias)
        z.SetDoNotAllowZoneFills(pours)
        z.SetDoNotAllowPads(False)
        z.SetDoNotAllowFootprints(False)
        ls = pcbnew.LSET()
        for name in layers:
            ls.AddLayer(self.b.GetLayerID(name))
        z.SetLayerSet(ls)
        x1, y1, x2, y2 = box
        z.Outline().NewOutline()
        for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
            z.Outline().Append(at(x, y))
        self.b.Add(z)
        return z

    def save(self, path: Path, *, clearance: float = 0.15, rules: dict | None = None) -> Path:
        """The board, and beside it its project and the netlist.csv it would
        have come from. `clearance` is the default net class's, `rules` are
        KiCad's names for the board's own minimums."""
        self.b.BuildConnectivity()
        pcbnew.ZONE_FILLER(self.b).Fill(self.b.Zones())
        self.b.Save(str(path))
        # After the board, because KiCad writes a project of its own with it.
        project = path.with_suffix(".kicad_pro")
        pro = json.loads(project.read_text(encoding="utf-8")) if project.exists() else {}
        settings = pro.setdefault("board", {}).setdefault("design_settings", {})
        settings.setdefault("rules", {}).update(rules or {})
        nets = pro.setdefault("net_settings", {})
        nets["classes"] = [{"name": "Default", "clearance": clearance, "track_width": 0.25,
                            "via_diameter": 0.6, "via_drill": 0.3}]
        project.write_text(json.dumps(pro), encoding="utf-8")
        write_netlist(path)
        return path


def write_netlist(board: Path) -> Path:
    """The netlist.csv a finished board would have come from, beside it."""
    pins = {(pad.GetNetname() or "NC", fp.GetReference(), pad.GetNumber())
            for fp in pcbnew.LoadBoard(str(board)).GetFootprints() for pad in fp.Pads()
            if pad.GetNumber()}
    out = board.with_name("netlist.csv")
    out.write_text("Net,RefDes,Pin\n" + "".join(",".join(row) + "\n" for row in sorted(pins)),
                   encoding="utf-8")
    return out


def run(script: str, board: Path, toml: str, *extra: str) -> tuple[int, dict, str]:
    """Run a pass on a saved board: (exit code, its JSON line, what it said)."""
    cfg = board.with_name("board.toml")
    cfg.write_text(toml, encoding="utf-8")
    p = subprocess.run([sys.executable, str(HERE / script), "--board", str(board), "--config", str(cfg),
                        "--netlist", str(board.with_name("netlist.csv")), *extra],
                       capture_output=True, text=True,
                       env={**os.environ, "PCB_AGENT_STRICT_SETTINGS": "1"})
    lines = [ln for ln in p.stdout.splitlines() if ln.startswith("{")]
    return p.returncode, json.loads(lines[-1]) if lines else {}, p.stderr


def tracks(path: Path) -> list[dict]:
    """What a pass left: {net, layer, width, ends, via, locked}, board frame."""
    out = []
    b = pcbnew.LoadBoard(str(path))
    for t in b.GetTracks():
        via = t.Type() == pcbnew.PCB_VIA_T
        out.append({"net": t.GetNetname(), "via": via, "locked": t.IsLocked(),
                    "layer": "" if via else b.GetLayerName(t.GetLayer()),
                    "width": round(pcbnew.ToMM(t.GetWidth(pcbnew.F_Cu) if via else t.GetWidth()), 4),
                    "ends": [back(t.GetPosition())] if via else [back(t.GetStart()), back(t.GetEnd())]})
    return sorted(out, key=lambda d: (d["net"], d["layer"], d["ends"]))
