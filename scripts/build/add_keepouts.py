#!/usr/bin/env python3
"""Add keepout rule areas: board.toml ``[[keepouts]]``, and the parts' own.

A keepout that exists only as a comment in the floorplan is not a keepout.
The board this was ported from carried a "top 8 mm keepout" for a module's
PCB antenna in prose only, and all four pours flooded straight through it.
This pass turns every declared rectangle into a real KiCad rule area, so DRC
enforces it and ``scripts/validate_gerbers.py`` can confirm it in the gerbers.

board.toml — the SAME schema the checker reads
----------------------------------------------
::

    [[keepouts]]
    name   = "antenna"
    x1     = 50.0          # board-frame mm: origin at the board's BOTTOM-LEFT
    y1     = 30.0          # corner, X right, Y UP — the same frame [frame]
    x2     = 60.0          # outline_bbox and validate_gerbers.py use.  KiCad
    y2     = 40.0          # pages run Y DOWN; see _lib.board_frame.
    layers = ["F_Cu", "In1_Cu", "In2_Cu", "B_Cu"]
    # optional, all default false — a keepout bans pours, tracks and vias:
    allow_pours  = false
    allow_tracks = false
    allow_vias   = false

Layer names accept the gerber spelling the checker uses (``In1_Cu``) or
KiCad's own (``In1.Cu``).  Omitting ``layers`` bans on every copper layer.

Two recipes worth knowing:

* **RF antenna clearance** — everything banned on every copper layer.  The
  defaults, no flags.
* **A plane layer that must stay solid** — a full-board rectangle with
  ``allow_pours = true`` and ``allow_vias = true``, banning only tracks.
  A layer declared a solid reference plane in the plan is not one until
  something enforces it: one board shipped with 60 router track segments
  across 17 signal nets on its RF reference plane, and the next revision
  shipped 474 mm of signal track on the power plane one layer down — the
  router simply used whichever inner layer was not yet banned as its escape
  layer.  The DSN export marking those layers ``(type power)`` stops the
  router trying; this rule area is the DRC backstop that catches any other
  tool doing it.

Note keepouts do NOT ban pads.  A fiducial or a mounting pad inside one is
placed without complaint — ``add_fiducials.py`` and the checker both test for
that separately.

Idempotent: every rule area this pass creates is named ``KEEPOUT_<name>``,
and every zone with that prefix is removed before adding.  A keepout deleted
from board.toml therefore disappears from the board on the next run instead
of lingering as stale geometry.  (Geometry is reproduced exactly; the KIIDs
pcbnew mints for new items are not settable from Python, so the file is not
byte-identical at the UUID level.)

The parts' own areas
--------------------
Some footprints bring areas of their own: no copper under an antenna module,
no tracks under a bare shell. KiCad's library has 229 of them. kicad_tools
copies the footprint into the board as it is, and there KiCad reads the
points of an area as places on the PAGE, not on the part: the area stayed at
the corner of the page wherever the part went, and every pour ran on under
the antenna. This pass lays each part's areas where its library footprint has
them, on its side and at its angle, and adds what they say about tracks, vias
and pours to the board's own list as ``KEEPOUT_<ref>_<n>``, which is the one
the router and the finishers read. An area that does not suit a board is
changed in a copy of the footprint in ``[libs] vendor_dir``.

No track reaches a pad whose copper lies wholly in areas that keep tracks out, and
in six of the 229 a pad with a number is one. Each one on this board whose net has
another pad is named here, before the router leaves it open, with what may still
join it (shut_in). Where the maker's layout has copper in there, let it into the
area in that copy of the footprint. The areas of ``[[keepouts]]`` and the rings
below can shut a pad in as well.

Optional: pad-clearance rings
-----------------------------
``[keepouts_from_pad_clearance] enabled = true`` additionally mirrors every
footprint-local pad clearance override into a matching rule area on the
routable layers.  Specctra DSN cannot express a footprint-local clearance, so
the router never sees it — a power net got routed straight into a mounting
hole's clearance ring on one board because of exactly this.  Requires the DSN
export to inject matching keepouts; these are the board-side/DRC view of the
same rule.

Usage:
    python3 add_keepouts.py --board board.kicad_pcb --config board.toml
"""

from __future__ import annotations

import itertools
import math
import sys
from collections import Counter
from pathlib import Path

import pcbnew

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
import _rules  # noqa: E402
from _boardtext import local_to_page  # noqa: E402
from _lib import kicad_layer as layer_name  # noqa: E402

PASS = "add_keepouts"

NAME_PREFIX = "KEEPOUT_"
RING = NAME_PREFIX + "PAD_RING"
RING_SEGMENTS = 16
FINE_MM = 0.09          # the finest track a fab makes. A strip of a pad narrower than that is no way in


def layers_of(b, names: list[str], where: str, copper: list[str]) -> list[int]:
    ids = []
    for name in names:
        lid = b.GetLayerID(name)
        if lid < 0:
            _lib.fail(
                f"{where}: layer '{name}' is not on this board. "
                "Don't assume the generated layer names match yours — "
                f"available copper: {', '.join(copper)}"
            )
        ids.append(lid)
    return ids


# What an area keeps out, and how KiCad is asked and told.
BANS = {"tracks": "DoNotAllowTracks", "vias": "DoNotAllowVias", "pours": "DoNotAllowZoneFills",
        "pads": "DoNotAllowPads", "footprints": "DoNotAllowFootprints"}


def layer_set(ids):
    out = pcbnew.LSET()
    for lid in ids:
        out.AddLayer(lid)
    return out


def shape_area(z, layers, contours: list[list[tuple[int, int]]], bans: set[str] | None) -> None:
    """Make `z`, which has no outline yet, the area of these (the first, less
    the others) that keeps `bans` out. None: it is copper, and stays that."""
    if bans is not None:
        z.SetIsRuleArea(True)
        for what, flag in BANS.items():
            getattr(z, "Set" + flag)(what in bans)
    z.SetLayerSet(layers)
    for points in contours:
        rim = pcbnew.SHAPE_LINE_CHAIN()
        for x, y in points:
            rim.Append(round(x), round(y))
        rim.SetClosed(True)
        z.AddPolygon(rim)


def lay_part_areas(b, lib_dir) -> list[dict]:
    """Put each part's own areas where its library footprint has them.
    Returns them: ref, layers, outlines in page units, and what stays out (None for
    a zone of copper). `lib_dir` is a function: a board whose parts bring none needs
    no library.

    The places are worked out here. KiCad turns a part over only when it stands
    on a board, and a second board made after one was loaded crashes KiCad 10
    in SaveBoard, on some boards and not on others. check_lands.py saves
    nothing, so it holds the result to KiCad's own flip."""
    out = []
    on_board = list(b.GetEnabledLayers().CuStack())
    for fp in b.GetFootprints():
        mine = list(fp.Zones())
        if not mine:
            continue
        ref, name = fp.GetReference(), str(fp.GetFPID().GetLibItemName())
        lib = lib_dir()
        if not (lib / f"{name}.kicad_mod").exists():
            print(f"  note: {ref} brings an area of its own and {lib.name} has no {name}: "
                  f"left as it is", file=sys.stderr)
            continue
        drawn = pcbnew.FootprintLoad(str(lib), name)        # at (0, 0), face up
        want = list(drawn.Zones())
        if [z.GetIsRuleArea() for z in want] != [z.GetIsRuleArea() for z in mine]:
            _lib.fail(f"{ref} has {len(mine)} area(s) of its own on the board and {len(want)} in "
                      f"{lib.name}/{name}.kicad_mod, or others. Run `make build`")
        at, turn, over = fp.GetPosition(), fp.GetOrientationDegrees(), fp.IsFlipped()
        for z, w in zip(mine, want):
            o = w.Outline()
            contours = [[local_to_page(at.x, at.y, turn, p.x, -p.y if over else p.y)
                         for p in (c.CPoint(k) for k in range(c.PointCount()))]
                        for c in (o.COutline(0), *(o.CHole(0, h) for h in range(o.HoleCount(0))))]
            # Of its layers those that this board has. An area on none of them (In1
            # on a board of two layers) is the library's as it is, and keeps out nothing.
            layers = {b.FlipLayer(ly) if over else ly for ly in on_board if w.GetLayerSet().Contains(ly)}
            bans = ({what for what, flag in BANS.items() if getattr(w, "Get" + flag)()}
                    if w.GetIsRuleArea() else None)
            z.SetZoneName(w.GetZoneName())
            z.Outline().RemoveAllContours()
            shape_area(z, layer_set(layers) if layers else w.GetLayerSet(), contours, bans)
            out.append({"ref": ref, "layers": layers, "contours": contours, "bans": bans})
    return out


def shut_in(b, areas, rules: _rules.Rules) -> list[dict]:
    """The pads that no track can reach, because all of their copper lies in areas
    that keep tracks out, one or several: ref, pad, net, those areas, and what may
    still join the pad. Not one whose net has no other pad, or that touches an open
    pad of its net. `areas`: every one on the board as (name, outlines, layers, what
    stays out)."""
    on_board = list(b.GetEnabledLayers().CuStack())
    pads_on = Counter(p.GetNetCode() for fp in b.GetFootprints() for p in fp.Pads())
    no_via = {(ref, number) for ref, number, *_ in _rules.protected_pads(b, rules)}
    fine = pcbnew.FromMM(0.002)
    shapes = []
    for name, contours, layers, bans in areas:
        shape = pcbnew.SHAPE_POLY_SET()
        for k, points in enumerate(contours):
            rim = pcbnew.SHAPE_LINE_CHAIN()
            for x, y in points:
                rim.Append(round(x), round(y))
            rim.SetClosed(True)
            shape.AddOutline(rim) if k == 0 else shape.AddHole(rim)
        shapes.append((name, shape, set(layers), bans))

    def copper(pad):
        for ly in (ly for ly in on_board if pad.IsOnLayer(ly)):
            shape = pcbnew.SHAPE_POLY_SET()
            pad.TransformShapeToPolygon(shape, ly, 0, fine, pcbnew.ERROR_INSIDE)
            yield ly, shape

    def is_open(pad, what: str, near) -> bool:
        """Do they leave some of the pad's copper open to `what`, on one of its layers?"""
        for ly, left in copper(pad):
            for _name, shape, on, bans in near:
                # A via goes through the whole board, so an area on any layer stops it.
                if what in bans and (ly in on or what == "vias"):
                    left.BooleanSubtract(shape)
            left.Deflate(pcbnew.FromMM(FINE_MM / 2), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, fine)
            if left.OutlineCount():
                return True
        return False

    def over(area, pad) -> bool:
        """Does the area keep tracks off some of the pad's copper?"""
        _name, shape, on, bans = area
        for ly, part in copper(pad) if "tracks" in bans else ():
            if ly in on:
                part.BooleanIntersection(shape)
                if part.Area() > pcbnew.FromMM(0.01) ** 2:
                    return True
        return False

    def via(pad) -> str | None:
        """May a via stand in it, by [route]?"""
        ref, number = pad.GetParentFootprint().GetReference(), pad.GetNumber()
        if (ref, number) not in no_via:
            return "a via in the pad"
        if _rules.pad_matches(ref, number, rules.no_via_pads):
            return None
        return "a via in the pad (once [route] allow_via_in_pad names it)"

    def touch(p, q) -> bool:
        return p.GetNetCode() == q.GetNetCode() and any(
            p.IsOnLayer(ly) and q.IsOnLayer(ly) and p.GetEffectiveShape(ly).Collide(q.GetEffectiveShape(ly), 0)
            for ly in on_board)

    out = []
    for fp in b.GetFootprints():
        pads, shut = list(fp.Pads()), {}
        for k, pad in enumerate(pads):
            box = pad.GetBoundingBox()
            near = [a for a in shapes if a[1].BBox().Intersects(box)]
            if (pad.GetNetCode() > 0 and pads_on[pad.GetNetCode()] > 1 and any("tracks" in a[3] for a in near)
                    and not is_open(pad, "tracks", near)):
                shut[k] = near
        reached = [k for k in range(len(pads)) if k not in shut] if shut else []
        for k in reached:                       # grows on the way
            more = [m for m in shut if touch(pads[k], pads[m])]
            reached += more
            shut = {m: near for m, near in shut.items() if m not in more}
        done: set[int] = set()
        for k in shut:
            if k in done:
                continue
            one = [k]                           # with what it touches: a pad may be drawn as several shapes
            for m in one:                       # grows on the way
                one += [n for n in shut if n not in one and touch(pads[m], pads[n])]
            done.update(one)
            if len(one) == pads_on[pads[k].GetNetCode()]:
                continue
            ways = ["a pour of its net"] if any(is_open(pads[m], "pours", shut[m]) for m in one) else []
            vias = {via(pads[m]) for m in one if not pads[m].HasHole() and is_open(pads[m], "vias", shut[m])}
            ways += sorted(vias - {None}, key=len)[:1]
            for number in dict.fromkeys(pads[m].GetNumber() for m in one):
                names = [a[0] for m in one if pads[m].GetNumber() == number for a in shut[m] if over(a, pads[m])]
                out.append({"ref": fp.GetReference(), "pad": number, "net": pads[k].GetNetname(),
                            "areas": list(dict.fromkeys(names)), "ways": ways})
    return out


def main() -> int:
    args = _lib.pass_parser(PASS).parse_args()
    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board}: no such board")

    cfg = _lib.load_config(args.config)
    keepouts = cfg.get("keepouts", []) or []
    ring_cfg = cfg.get("keepouts_from_pad_clearance", {}) or {}
    want_rings = bool(ring_cfg.get("enabled", False))

    b = pcbnew.LoadBoard(str(board))
    FM = pcbnew.FromMM
    # config is board-frame (bottom-left, Y-up) — see _lib.board_frame
    frame = _lib.board_frame(b)

    # Read the layers and the clearance-override pads NOW, before ANY zone
    # Add/Remove -- pcbnew's SWIG wrapping goes stale after container mutation
    # and GetFootprints() starts returning raw pointers (iterating pads after
    # the zone strip below segfaults hard). Only un-netted pads (mounting
    # holes, fiducials): walling off a netted pad makes it unroutable.
    all_cu = list(b.GetEnabledLayers().CuStack())
    copper = [b.GetLayerName(lid) for lid in all_cu]
    ring_pads = []
    if want_rings:
        for fp in b.GetFootprints():
            for p in fp.Pads():
                if p.GetNetCode() > 0:
                    continue
                try:
                    lc = p.GetLocalClearance()
                except TypeError:
                    lc = p.GetLocalClearance(None)
                if not lc:
                    continue
                bb = p.GetBoundingBox()
                c = bb.GetCenter()
                r = max(bb.GetWidth(), bb.GetHeight()) // 2 + int(lc)
                plids = [lid for lid in all_cu if p.IsOnLayer(lid)] or all_cu
                ring_pads.append((c.x, c.y, r, plids))
    rresolved = [layer_name(str(raw)) for raw in ring_cfg.get("layers") or ()] if ring_pads else []
    everywhere = layers_of(b, rresolved, "[keepouts_from_pad_clearance]", copper)
    # 16-gon circle, NOT a bounding square -- the pad's clearance override
    # is radial, and a square rule area banned legal copper in its corners
    # (0.45 mm2 per corner; a hand-routed USB pair tripped it).  The
    # injected DSN keepouts are circles, so this keeps board and DSN
    # agreeing.
    turns = [2 * math.pi * q / RING_SEGMENTS for q in range(RING_SEGMENTS)]
    rings = [(RING, [[(px + r * math.cos(a), py + r * math.sin(a)) for a in turns]], everywhere or plids,
              {"tracks", "vias"}) for px, py, r, plids in ring_pads]

    asked, added = [], []           # what board.toml asks for: (name, outlines, layers, what stays out)
    for i, ko in enumerate(keepouts):
        where = f"[[keepouts]] #{i + 1}"
        missing = [k for k in ("x1", "y1", "x2", "y2") if k not in ko]
        if missing:
            _lib.fail(f"{where} is missing " + ", ".join(missing))
        raw_name = str(ko.get("name", f"keepout{i + 1}"))
        zname = NAME_PREFIX + raw_name
        x1, x2 = sorted((float(ko["x1"]), float(ko["x2"])))
        y1, y2 = sorted((float(ko["y1"]), float(ko["y2"])))
        if x2 - x1 <= 0 or y2 - y1 <= 0:
            _lib.fail(f"{where} '{raw_name}' is a zero-area rectangle")

        # config is board-frame (bottom-left, Y-up) — see _lib.board_frame.
        # The Y flip inverts the y-order, so re-sort: a rule area built from
        # (top, bottom) the wrong way round is not a well-formed rectangle.
        kx1, ky_a = _lib.to_kicad_xy(frame, x1, y1)
        kx2, ky_b = _lib.to_kicad_xy(frame, x2, y2)
        ky1, ky2 = sorted((ky_a, ky_b))

        resolved = [layer_name(str(raw)) for raw in ko.get("layers") or copper]
        on = layers_of(b, resolved, f"{where} '{raw_name}'", copper)

        no_pour = not bool(ko.get("allow_pours", False))
        no_tracks = not bool(ko.get("allow_tracks", False))
        no_vias = not bool(ko.get("allow_vias", False))

        left, top, right, bottom = FM(kx1), FM(ky1), FM(kx2), FM(ky2)
        asked.append((zname, [[(left, top), (right, top), (right, bottom), (left, bottom)]], on,
                      {w for w, no in (("tracks", no_tracks), ("vias", no_vias), ("pours", no_pour)) if no}))
        print(
            f"  {zname}: ({x1:.1f},{y1:.1f})...({x2:.1f},{y2:.1f}) board-frame, "
            f"layers={'+'.join(resolved)}, "
            f"pour={'NO' if no_pour else 'yes'} "
            f"tracks={'NO' if no_tracks else 'yes'} "
            f"vias={'NO' if no_vias else 'yes'}",
            file=sys.stderr,
        )
        added.append(
            {
                "name": zname,
                "rect": [x1, y1, x2, y2],
                "layers": resolved,
                "bans": {
                    "pours": no_pour,
                    "tracks": no_tracks,
                    "vias": no_vias,
                },
            }
        )

    own = lay_part_areas(b, lambda: _lib.footprint_lib(cfg, board, config_path=args.config))
    count = Counter()
    for area in own:
        area["bans"] = area["bans"] and area["bans"] & {"tracks", "vias", "pours"}
        if area["bans"] and area["layers"]:
            count[area["ref"]] += 1
            area["name"] = f"{NAME_PREFIX}{area['ref']}_{count[area['ref']]}"
    theirs = [area for area in own if "name" in area]
    closed = shut_in(b, [*asked, *((a["name"], a["contours"], a["layers"], a["bans"]) for a in theirs), *rings],
                     _rules.load_or_fail(cfg))
    old = [z for z in b.Zones() if (z.GetZoneName() or "").startswith(NAME_PREFIX)]

    # Now the list changes, and what KiCad hands out from here on may be a raw pointer.
    removed = len(old)
    for z in old:
        b.Remove(z)
    if removed:
        print(f"  removed {removed} existing keepout rule area(s)", file=sys.stderr)

    def add_rule_area(name, contours, layers, bans):
        """On the board's list. Pads and parts are never kept out here: the
        part the area belongs to stands in it."""
        z = pcbnew.ZONE(b)
        z.SetZoneName(name)
        shape_area(z, layer_set(layers), contours, bans - {"pads", "footprints"})
        b.Add(z)

    for name, contours, on, bans in asked:
        add_rule_area(name, contours, on, bans)
    for ref in sorted({area["ref"] for area in own if area["bans"] is None}):
        print(f"  note: {ref}: its footprint has a zone of copper of its own, and KiCad makes no copper of "
              f"that: the fab's files have none there. [[zones.pour]] pours what the part needs",
              file=sys.stderr)
    for (ref, areas, ways), pads in itertools.groupby(closed, lambda c: (c["ref"], c["areas"], c["ways"])):
        names = ", ".join(dict.fromkeys(f"{c['pad']} [{c['net']}]" for c in pads))
        whose = {a["name"]: f"a copy of {a['ref']}'s footprint in [libs] vendor_dir" for a in theirs}
        whose[RING] = "[keepouts_from_pad_clearance], or the clearance of the pad in its middle"
        places = dict.fromkeys(whose.get(name, "[[keepouts]]") for name in areas)
        print(f"  note: {ref}: pad {names} lies wholly in {' and '.join(areas)}, which no track may cross, and "
              f"{'only ' + ' or '.join(ways) if ways else 'nothing'} can join it to its net. Where the maker's layout "
              f"has copper there, let it into the area. That is set in {' and in '.join(places)}", file=sys.stderr)
    part_areas = []
    for area in theirs:
        add_rule_area(area["name"], area["contours"], area["layers"], area["bans"])
        xs, ys = zip(*area["contours"][0])
        part_areas.append({
            "name": area["name"], "ref": area["ref"],
            "layers": [b.GetLayerName(lid) for lid in all_cu if lid in area["layers"]], "bans": sorted(area["bans"]),
            "box": [round(pcbnew.ToMM(min(xs)) - frame[0], 3), round(frame[1] - pcbnew.ToMM(max(ys)), 3),
                    round(pcbnew.ToMM(max(xs)) - frame[0], 3), round(frame[1] - pcbnew.ToMM(min(ys)), 3)]})
    for ref in count:
        areas = [a for a in part_areas if a["ref"] == ref]
        first = areas[0]
        print(f"  {ref}: its footprint keeps {len(areas)} area(s) free of {', '.join(first['bans'])}"
              f"{' and more' if any(a['bans'] != first['bans'] for a in areas) else ''}"
              f", the first at ({first['box'][0]:.1f},{first['box'][1]:.1f})..."
              f"({first['box'][2]:.1f},{first['box'][3]:.1f}) board-frame", file=sys.stderr)

    for name, contours, on, bans in rings:
        add_rule_area(name, contours, on, bans)
    if rings:
        print(
            f"  pad-clearance rule areas: {len(rings)} ({RING_SEGMENTS}-gon) on "
            f"{'+'.join(rresolved) or 'pad-layers'}",
            file=sys.stderr,
        )

    nothing = {}
    if removed or added or own or rings:
        pcbnew.SaveBoard(str(board), b)
        _lib.assert_net_table(board)
        print("saved", file=sys.stderr)
    else:
        nothing["skipped"] = "no [[keepouts]] declared, and no part brings an area of its own"
        print(f"  {args.config}: {nothing['skipped']}", file=sys.stderr)

    _lib.emit(
        PASS,
        board=str(board),
        removed=removed,
        keepouts=added,
        part_areas=part_areas,
        shut_in=closed,
        pad_clearance_rings=len(rings),
        **nothing,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
