#!/usr/bin/env python3
"""critical_nets — hold every critical net to the class it was declared in.

``[[route.critical]]`` (see ``_critical.py``) says what a board's critical
nets are and what each must look like. This pass measures what is on the
board and fails when a net is outside its class. It is run three ways:

  --stage declare   no board needed. Fails when netlist.csv has pins that
                    usually carry a critical net (a switch node, a crystal,
                    a USB pair...) and board.toml has neither declared nor
                    accepted them. `make build` and `make route` start here:
                    a board that names nothing critical is not routed.
  --stage pre       after the critical pre-route, before the autorouter.
                    Every critical net must already be complete and inside
                    its class. A net that cannot be laid within its class
                    is a placement to change, and it is cheaper to hear
                    that now than after the router has run.
  --stage final     (default) the routed board. Same measurements; this is
                    the gate `make route` keeps an attempt by and `make
                    check` repeats.

What is measured, per net
-------------------------
  connected     one piece (pad clusters, as ``_lib.unrouted_nets`` counts)
  width         the thinnest track against ``width_mm``
  layers        every track's layer against ``layers``
  vias          their number against ``max_vias``
  length        all tracks summed against ``max_length_mm``
  clearance     the nearest foreign track, via or pad to its tracks, beyond
                ``escape_mm`` of its own pads, against ``clearance_mm``
  over_plane    the longest stretch of track centreline with no filled
                copper of the named net under it on the named layer,
                against ``max_gap_mm``
  skew          two nets of one class: the difference of their lengths

These are the rules of thumb a careful layout follows, measured. They are
not a simulation: a net inside its class can still be a bad net, and the
plane test follows the centreline, not the full width of the track. Pads
are taken as their bounding boxes.

Exit 0 when every class holds, 1 otherwise. One JSON line on stdout.
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _critical  # noqa: E402
from _lib import emit, fail, load_config, unrouted_nets  # noqa: E402

PASS = "critical_nets"
STEP_MM = 0.1           # sampling step along a track


def log(*a) -> None:
    print(*a, file=sys.stderr)


def pour_nets(cfg: dict) -> set[str]:
    out = {z.get("net") for z in (cfg.get("zones", {}).get("pour") or [])}
    out |= {p.get("net") for p in ((cfg.get("route") or {}).get("pours") or [])}
    return {n for n in out if n}


def load_or_fail(cfg: dict, netlist: str) -> _critical.Critical:
    try:
        return _critical.load(cfg, _critical.net_names(netlist))
    except _critical.CriticalError as exc:
        fail(str(exc))


def declaration(crit: _critical.Critical, cfg: dict, netlist: str) -> tuple[dict, list[str]]:
    """The declare-stage verdict: (report, failures)."""
    und = _critical.undeclared(crit, netlist, pour_nets(cfg))
    fails: list[str] = []
    for s in und["open"]:
        fails.append(f"net {s['net']!r} looks like a {s['role']} ({', '.join(s['pins'])}) "
                     f"and is neither in a [[route.critical]] class nor in "
                     f"[[route.critical_accept]]")
    for s in und["poured"]:
        log(f"  note: net {s['net']!r} looks like a {s['role']} ({', '.join(s['pins'])}) and "
            f"is a pour net: its copper is the pour, which no track class can hold. "
            f"Look at that pour's shape yourself")
    for n in und["stale_accepts"]:
        fails.append(f"[[route.critical_accept]] net {n!r}: nothing about that net asks "
                     f"for an answer any more; remove the entry")
    if not und["named_pins"] and not crit.none_reason:
        fails.append(f"{netlist} gives no pin a name, and the names are how this check finds a "
                     f"switching node, a crystal or a pair nobody declared. Fill the PinName "
                     f"column from the datasheets")
    if not crit.classes and not crit.none_reason and not und["open"]:
        fails.append("board.toml declares no [[route.critical]] class and no "
                     "[route] critical_none reason: say which nets are critical, "
                     "or say in words why none is")
    rep = {"class_count": len(crit.classes), "critical_nets": crit.nets,
           "critical_none": crit.none_reason, "detector_found": und["found"],
           "undeclared": und["open"], "poured_suspects": und["poured"], "stale_accepts": und["stale_accepts"],
           "accepted": crit.accepts}
    return rep, fails


def _d_pt_seg(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _d_pt_rect(px, py, cx, cy, hw, hh):
    return math.hypot(max(abs(px - cx) - hw, 0.0), max(abs(py - cy) - hh, 0.0))


def measure(board_path: str | Path, crit: _critical.Critical) -> dict:
    """Every critical net's numbers, in mm. No verdict: see judge()."""
    import pcbnew

    b = pcbnew.LoadBoard(str(board_path))
    if b is None:
        fail(f"pcbnew could not load {board_path}")
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    TM = pcbnew.ToMM

    def via_w(v):
        try:
            return v.GetWidth(pcbnew.F_Cu)
        except TypeError:
            return v.GetWidth()

    segs = []   # (x0, y0, x1, y1, half_w, net, layer_name, length)
    vias = []   # (x, y, r, net)
    for t in b.GetTracks():
        net = t.GetNetname()
        if t.GetClass() == "PCB_VIA":
            p = t.GetPosition()
            vias.append((TM(p.x), TM(p.y), TM(via_w(t)) / 2, net))
        else:
            s, e = t.GetStart(), t.GetEnd()
            segs.append((TM(s.x), TM(s.y), TM(e.x), TM(e.y), TM(t.GetWidth()) / 2, net,
                         _critical.canon_layer(b.GetLayerName(t.GetLayer())),
                         TM(int(t.GetLength()))))
    pads = []   # (cx, cy, hw, hh, net, {layers}, "REF.PAD")
    cu = [(lid, _critical.canon_layer(b.GetLayerName(lid)))
          for lid in b.GetEnabledLayers().CuStack()]
    for fp in b.GetFootprints():
        for p in fp.Pads():
            bb = p.GetBoundingBox()
            c = bb.GetCenter()
            lys = {nm for lid, nm in cu if p.IsOnLayer(lid)}
            pads.append((TM(c.x), TM(c.y), TM(bb.GetWidth()) / 2, TM(bb.GetHeight()) / 2,
                         p.GetNetname(), lys, f"{fp.GetReference()}.{p.GetNumber()}"))

    open_links = unrouted_nets(board_path)["nets"]
    out: dict[str, dict] = {}
    for c in crit.classes:
        plane_zones, plane_lid = [], None
        if c.over_plane:
            want = _critical.canon_layer(c.over_plane["layer"])
            plane_lid = next((lid for lid, nm in cu if nm == want), None)
            if plane_lid is None:
                fail(f"[[route.critical]] {c.name!r}: over_plane layer "
                     f"{c.over_plane['layer']!r} is not a copper layer of this board")
            plane_zones = [z for z in b.Zones() if not z.GetIsRuleArea()
                           and z.GetNetname() == c.over_plane["net"] and z.IsOnLayer(plane_lid)]
        for net in c.nets:
            mine = [s for s in segs if s[5] == net]
            my_vias = [v for v in vias if v[3] == net]
            my_pads = [p for p in pads if p[4] == net]
            m: dict = {
                "class": c.name,
                "open_links": int(open_links.get(net, 0)),
                "segments": len(mine),
                "length_mm": round(sum(s[7] for s in mine), 3),
                "vias": len(my_vias),
                "min_width_mm": round(min((2 * s[4] for s in mine), default=0.0), 4),
                "layers": sorted({s[6] for s in mine}),
                "pads": [p[6] for p in my_pads],
            }
            # ---- sample the centrelines once, for clearance and the plane ----
            worst_gap, worst_at, run, run_start = 0.0, None, 0.0, None
            min_clear, clear_to, clear_at = None, None, None
            uncovered = 0.0
            for (x0, y0, x1, y1, hw, _n, lay, _len) in mine:
                seg_len = math.hypot(x1 - x0, y1 - y0)
                n = max(1, int(math.ceil(seg_len / STEP_MM)))
                step = seg_len / n if n else 0.0
                for k in range(n + 1):
                    x, y = x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n
                    if c.clearance_mm is not None and not any(
                            _d_pt_rect(x, y, p[0], p[1], p[2], p[3]) <= c.escape_mm
                            for p in my_pads):
                        for o in segs:
                            if o[5] == net or o[6] != lay:
                                continue
                            d = _d_pt_seg(x, y, o[0], o[1], o[2], o[3]) - hw - o[4]
                            if min_clear is None or d < min_clear:
                                min_clear, clear_to, clear_at = d, f"track of {o[5] or '(no net)'}", (x, y, lay)
                        for o in vias:
                            if o[3] == net:
                                continue
                            d = math.hypot(x - o[0], y - o[1]) - hw - o[2]
                            if min_clear is None or d < min_clear:
                                min_clear, clear_to, clear_at = d, f"via of {o[3] or '(no net)'}", (x, y, lay)
                        for o in pads:
                            if o[4] == net or lay not in o[5]:
                                continue
                            d = _d_pt_rect(x, y, o[0], o[1], o[2], o[3]) - hw
                            if min_clear is None or d < min_clear:
                                min_clear, clear_to, clear_at = d, f"pad {o[6]}", (x, y, lay)
                    if plane_zones:
                        pt = pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))
                        over = any(z.HitTestFilledArea(plane_lid, pt, 0) for z in plane_zones)
                        if over:
                            run, run_start = 0.0, None
                        else:
                            if run_start is None:
                                run_start = (x, y, lay)
                                run = 0.0
                            elif k > 0:
                                run += step
                            uncovered += step if k > 0 else 0.0
                            if run >= worst_gap:
                                worst_gap, worst_at = run, run_start
                # a gap does not carry from one segment into the next: they
                # are not stored in path order, and the worst run inside a
                # single segment is what a slot or an antipad row shows as
                run, run_start = 0.0, None
            if c.clearance_mm is not None:
                m["min_clearance_mm"] = None if min_clear is None else round(min_clear, 4)
                m["clearance_to"] = clear_to
                m["clearance_at"] = None if clear_at is None else [round(clear_at[0], 3), round(clear_at[1], 3), clear_at[2]]
            if c.over_plane:
                m["plane_zones"] = len(plane_zones)
                m["plane_gap_mm"] = round(worst_gap, 3)
                m["plane_uncovered_mm"] = round(uncovered, 3)
                m["plane_gap_at"] = None if worst_at is None else [round(worst_at[0], 3), round(worst_at[1], 3), worst_at[2]]
            out[net] = m
    return out


def judge(crit: _critical.Critical, meas: dict) -> list[str]:
    """The failures, as sentences. Empty when every class holds."""
    fails: list[str] = []
    for c in crit.classes:
        allowed = {_critical.canon_layer(x) for x in (c.layers or [])}
        for net in c.nets:
            m = meas[net]
            tag = f"{net} [{c.name}]"
            if m["open_links"]:
                fails.append(f"{tag}: not connected ({m['open_links']} link(s) open)")
            if not m["segments"]:
                if len(m["pads"]) > 1 and not m["open_links"]:
                    # joined with no track of its own (pads overlapping, or a pour)
                    continue
                continue
            if c.width_mm is not None and m["min_width_mm"] < c.width_mm - 1e-6:
                fails.append(f"{tag}: a track is {m['min_width_mm']:.3f} mm wide, "
                             f"class width is {c.width_mm:g} mm")
            if allowed and set(m["layers"]) - allowed:
                fails.append(f"{tag}: tracks on {sorted(set(m['layers']) - allowed)}, "
                             f"class allows {sorted(allowed)}")
            if c.max_vias is not None and m["vias"] > c.max_vias:
                fails.append(f"{tag}: {m['vias']} via(s), class allows {c.max_vias}")
            if c.max_length_mm is not None and m["length_mm"] > c.max_length_mm + 1e-6:
                fails.append(f"{tag}: {m['length_mm']:.2f} mm of track, class allows "
                             f"{c.max_length_mm:g} mm")
            if c.clearance_mm is not None and m.get("min_clearance_mm") is not None \
                    and m["min_clearance_mm"] < c.clearance_mm - 1e-6:
                at = m["clearance_at"]
                fails.append(f"{tag}: {m['min_clearance_mm']:.3f} mm from a {m['clearance_to']} "
                             f"at ({at[0]}, {at[1]}) on {at[2]}, class wants {c.clearance_mm:g} mm")
            if c.over_plane:
                if not m["plane_zones"]:
                    fails.append(f"{tag}: no {c.over_plane['net']} pour on "
                                 f"{c.over_plane['layer']} to run over")
                elif m["plane_gap_mm"] > c.over_plane["max_gap_mm"] + 1e-6:
                    at = m["plane_gap_at"]
                    fails.append(f"{tag}: {m['plane_gap_mm']:.2f} mm of track with no "
                                 f"{c.over_plane['net']} copper under it on "
                                 f"{c.over_plane['layer']}, from ({at[0]}, {at[1]}); class "
                                 f"allows {c.over_plane['max_gap_mm']:g} mm")
        if c.max_skew_mm is not None:
            a, bn = c.nets
            skew = abs(meas[a]["length_mm"] - meas[bn]["length_mm"])
            meas[a]["skew_mm"] = meas[bn]["skew_mm"] = round(skew, 3)
            if skew > c.max_skew_mm + 1e-6:
                fails.append(f"{a} / {bn} [{c.name}]: lengths differ by {skew:.2f} mm "
                             f"({meas[a]['length_mm']:.2f} and {meas[bn]['length_mm']:.2f}), "
                             f"class allows {c.max_skew_mm:g} mm")
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(prog=PASS)
    ap.add_argument("--board", default=None, help="path to .kicad_pcb (not needed for --stage declare)")
    ap.add_argument("--netlist", default="netlist.csv")
    ap.add_argument("--config", default="board.toml")
    ap.add_argument("--stage", choices=("declare", "pre", "final"), default="final")
    args = ap.parse_args()
    cfg = load_config(args.config)
    crit = load_or_fail(cfg, args.netlist)

    decl, fails = declaration(crit, cfg, args.netlist)
    meas: dict = {}
    if args.stage != "declare":
        if not args.board:
            fail("--board is needed for --stage pre / final")
        if crit.classes:
            meas = measure(args.board, crit)
            fails += judge(crit, meas)
            for c in crit.classes:
                for net in c.nets:
                    m = meas[net]
                    bits = [f"{m['length_mm']:.2f} mm", f"{m['vias']} via(s)",
                            f"w>={m['min_width_mm']:.2f}", "/".join(m["layers"]) or "no track"]
                    if "min_clearance_mm" in m and m["min_clearance_mm"] is not None:
                        bits.append(f"clear {m['min_clearance_mm']:.2f}")
                    if "plane_gap_mm" in m:
                        bits.append(f"plane gap {m['plane_gap_mm']:.2f}")
                    log(f"  {net:<14} [{c.name}]  " + "  ".join(bits))
    for f in fails:
        log(f"  FAIL {f}")
    if crit.none_reason and not fails:
        log(f"  no critical nets declared: {crit.none_reason}")
    log(f"critical_nets ({args.stage}): "
        + ("PASS" if not fails else f"{len(fails)} failure(s)")
        + f", {len(crit.classes)} class(es), {len(crit.nets)} net(s)")
    emit(PASS, stage=args.stage, board=args.board, ok=not fails, failures=fails,
         classes=[c.as_dict() for c in crit.classes], nets=meas, **decl)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
