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

import math
import sys
from pathlib import Path

import pcbnew

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
from _boardtext import local_to_page  # noqa: E402
from _lib import kicad_layer as layer_name  # noqa: E402

PASS = "add_keepouts"

NAME_PREFIX = "KEEPOUT_"
RING_SEGMENTS = 16


def layer_set(b, names: list[str], where: str):
    ls = pcbnew.LSET()
    resolved = []
    for raw in names:
        n = layer_name(str(raw))
        lid = b.GetLayerID(n)
        if lid < 0:
            _lib.fail(
                f"{where}: layer '{raw}' is not on this board. "
                "Don't assume the generated layer names match yours — "
                f"available copper: {', '.join(copper_layers(b))}"
            )
        ls.AddLayer(lid)
        resolved.append(n)
    return ls, resolved


def copper_layers(b) -> list[str]:
    return [b.GetLayerName(lid) for lid in b.GetEnabledLayers().CuStack()]


# What an area keeps out, and how KiCad is asked and told.
BANS = {"tracks": "DoNotAllowTracks", "vias": "DoNotAllowVias", "pours": "DoNotAllowZoneFills",
        "pads": "DoNotAllowPads", "footprints": "DoNotAllowFootprints"}


def shape_area(z, layers, contours: list[list[tuple[int, int]]], bans: set[str]) -> None:
    """Make `z`, which has no outline yet, the area of these (the first, less
    the others) that keeps `bans` out."""
    z.SetIsRuleArea(True)
    z.SetLayerSet(layers)
    for what, flag in BANS.items():
        getattr(z, "Set" + flag)(what in bans)
    for points in contours:
        chain = pcbnew.SHAPE_LINE_CHAIN()
        for x, y in points:
            chain.Append(round(x), round(y))
        chain.SetClosed(True)
        z.AddPolygon(chain)


def lay_part_areas(b, lib_dir) -> list[dict]:
    """Put each part's own areas where its library footprint has them.
    Returns them: ref, layers, outlines in page units and what stays out.
    `lib_dir` is a function: a board whose parts bring none needs no library.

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
        want = [z for z in drawn.Zones() if z.GetIsRuleArea()]
        if len(want) != len(mine):
            _lib.fail(f"{ref} has {len(mine)} area(s) of its own on the board and {len(want)} in "
                      f"{lib.name}/{name}.kicad_mod. Run `make build`")
        at, turn, over = fp.GetPosition(), fp.GetOrientationDegrees(), fp.IsFlipped()
        for z, w in zip(mine, want):
            o = w.Outline()
            contours = [[local_to_page(at.x, at.y, turn, p.x, -p.y if over else p.y)
                         for p in (c.CPoint(k) for k in range(c.PointCount()))]
                        for c in (o.COutline(0), *(o.CHole(0, h) for h in range(o.HoleCount(0))))]
            layers = pcbnew.LSET(w.GetLayerSet())
            if over:
                layers.FlipStandardLayers(b.GetCopperLayerCount())
            bans = {what for what, flag in BANS.items() if getattr(w, "Get" + flag)()}
            z.SetZoneName(w.GetZoneName())
            z.Outline().RemoveAllContours()
            shape_area(z, layers, contours, bans)
            out.append({"ref": ref, "layers": [ly for ly in on_board if layers.Contains(ly)],
                        "contours": contours, "bans": bans})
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

    # Collect clearance-override pads NOW, before ANY zone Add/Remove --
    # pcbnew's SWIG wrapping goes stale after container mutation and
    # GetFootprints() starts returning raw pointers (iterating pads after
    # the zone strip below segfaults hard). Only un-netted pads (mounting
    # holes, fiducials): walling off a netted pad makes it unroutable.
    all_cu = list(b.GetEnabledLayers().CuStack())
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

    # The parts' own, read and laid before the board's list changes, too.
    own = lay_part_areas(b, lambda: _lib.footprint_lib(cfg, board, config_path=args.config))

    # strip previous runs
    removed = 0
    for z in list(b.Zones()):
        name = z.GetZoneName() or ""
        if name.startswith(NAME_PREFIX):
            b.Remove(z)
            removed += 1
    if removed:
        print(f"  removed {removed} existing keepout rule area(s)", file=sys.stderr)

    added = []

    def add_rule_area(name, contours, layers, bans):
        """On the board's list. Pads and parts are never kept out here: the
        part the area belongs to stands in it."""
        z = pcbnew.ZONE(b)
        z.SetZoneName(name)
        shape_area(z, layers, contours, bans - {"pads", "footprints"})
        b.Add(z)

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

        names = ko.get("layers") or list(copper_layers(b))
        lset, resolved = layer_set(b, list(names), f"{where} '{raw_name}'")

        no_pour = not bool(ko.get("allow_pours", False))
        no_tracks = not bool(ko.get("allow_tracks", False))
        no_vias = not bool(ko.get("allow_vias", False))

        left, top, right, bottom = FM(kx1), FM(ky1), FM(kx2), FM(ky2)
        add_rule_area(zname, [[(left, top), (right, top), (right, bottom), (left, bottom)]], lset,
                      {w for w, no in (("tracks", no_tracks), ("vias", no_vias), ("pours", no_pour)) if no})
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

    part_areas = []
    count: dict[str, int] = {}
    for area in own:
        copper = sorted(area["bans"] & {"tracks", "vias", "pours"})
        if not copper or not area["layers"]:
            continue
        ref = area["ref"]
        count[ref] = count.get(ref, 0) + 1
        lset = pcbnew.LSET()
        for lid in area["layers"]:
            lset.AddLayer(lid)
        zname = f"{NAME_PREFIX}{ref}_{count[ref]}"
        add_rule_area(zname, area["contours"], lset, area["bans"])
        xs, ys = zip(*area["contours"][0])
        part_areas.append({
            "name": zname, "ref": ref, "layers": [b.GetLayerName(lid) for lid in area["layers"]],
            "bans": copper,
            "box": [round(pcbnew.ToMM(min(xs)) - frame[0], 3), round(frame[1] - pcbnew.ToMM(max(ys)), 3),
                    round(pcbnew.ToMM(max(xs)) - frame[0], 3), round(frame[1] - pcbnew.ToMM(min(ys)), 3)]})
    for ref, n in count.items():
        first = next(a for a in part_areas if a["ref"] == ref)
        print(f"  {ref}: its footprint keeps {n} area(s) free of {', '.join(first['bans'])}"
              f"{' and more' if any(a['bans'] != first['bans'] for a in part_areas if a['ref'] == ref) else ''}"
              f", the first at ({first['box'][0]:.1f},{first['box'][1]:.1f})..."
              f"({first['box'][2]:.1f},{first['box'][3]:.1f}) board-frame", file=sys.stderr)

    rings = 0
    if want_rings and ring_pads:
        explicit_layers = ring_cfg.get("layers")
        rlset_override, rresolved = (
            layer_set(b, list(explicit_layers), "[keepouts_from_pad_clearance]")
            if explicit_layers else (None, ["pad-layers"])
        )
        # 16-gon circle, NOT a bounding square -- the pad's clearance override
        # is radial, and a square rule area banned legal copper in its corners
        # (0.45 mm2 per corner; a hand-routed USB pair tripped it).  The
        # injected DSN keepouts are circles, so this keeps board and DSN
        # agreeing.
        for px, py, r, plids in ring_pads:
            if rlset_override is not None:
                lset_use = rlset_override
            else:
                lset_use = pcbnew.LSET()
                for lid in plids:
                    lset_use.AddLayer(lid)
            turns = [2 * math.pi * q / RING_SEGMENTS for q in range(RING_SEGMENTS)]
            add_rule_area(NAME_PREFIX + "PAD_RING",
                          [[(px + r * math.cos(a), py + r * math.sin(a)) for a in turns]],
                          lset_use, {"tracks", "vias"})
            rings += 1
        print(
            f"  pad-clearance rule areas: {rings} ({RING_SEGMENTS}-gon) on "
            f"{'+'.join(rresolved)}",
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
        pad_clearance_rings=rings,
        **nothing,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
