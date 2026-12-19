#!/usr/bin/env python3
"""render_critical — one picture per critical net, for a person to look at.

A reviewer cannot judge a switch node from a full-board plot. This draws
each net of each ``[[route.critical]]`` class by itself: its tracks in
colour, its pads labelled, every other net's copper on the same layers in
grey, and (when the class names a plane) the plane's copper underneath, with
any stretch of track that has none under it marked. Beside the picture go
the class's reason, its limits and what was measured, taken from the same
measurement the gate uses (``critical_nets.measure`` / ``judge``).

    render_critical.py --board b.kicad_pcb [--out review/critical]

Writes ``<class>__<net>.svg`` and ``index.html`` (all of them on one page).
Writes nothing to the board. Exit 0 even when a class fails: this is a
picture, the gate is ``critical_nets.py``.
"""

from __future__ import annotations

import html
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _critical  # noqa: E402
import critical_nets  # noqa: E402
from _lib import emit, load_config, pass_parser  # noqa: E402

PASS = "render_critical"
MARGIN_MM = 3.0
PX_PER_MM = 40.0

C_BG = "#ffffff"
C_PLANE = "#dfe9f3"
C_OTHER = "#b9bec7"
C_OTHER_PAD = "#d6d9de"
C_NET = "#c8553d"
C_PAD = "#28303d"
C_GAP = "#7a1fa2"
C_TEXT = "#28303d"


def log(*a) -> None:
    print(*a, file=sys.stderr)


def main() -> int:
    ap = pass_parser(PASS)
    ap.add_argument("--out", default=None,
                    help="output dir (default: review/critical beside the board)")
    args = ap.parse_args()
    cfg = load_config(args.config)
    crit = critical_nets.load_or_fail(cfg, args.netlist)
    board = Path(args.board)
    out_dir = Path(args.out) if args.out else board.parent / "review" / "critical"
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in list(out_dir.glob("*.svg")) + list(out_dir.glob("index.html")):
        old.unlink()                       # strip and rebuild: no stale picture
    if not crit.classes:
        log(f"render_critical: no critical classes"
            + (f" ({crit.none_reason})" if crit.none_reason else ""))
        emit(PASS, board=str(board), out=str(out_dir), written=[])
        return 0

    import pcbnew

    meas = critical_nets.measure(board, crit)
    fails = critical_nets.judge(crit, meas)
    b = pcbnew.LoadBoard(str(board))
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    TM = pcbnew.ToMM
    cu = {_critical.canon_layer(b.GetLayerName(lid)): lid
          for lid in b.GetEnabledLayers().CuStack()}

    def via_w(v):
        try:
            return v.GetWidth(pcbnew.F_Cu)
        except TypeError:
            return v.GetWidth()

    segs, vias, pads = [], [], []
    for t in b.GetTracks():
        if t.GetClass() == "PCB_VIA":
            p = t.GetPosition()
            vias.append((TM(p.x), TM(p.y), TM(via_w(t)) / 2, t.GetNetname()))
        else:
            s, e = t.GetStart(), t.GetEnd()
            segs.append((TM(s.x), TM(s.y), TM(e.x), TM(e.y), TM(t.GetWidth()), t.GetNetname(),
                         _critical.canon_layer(b.GetLayerName(t.GetLayer()))))
    for fp in b.GetFootprints():
        for p in fp.Pads():
            bb = p.GetBoundingBox()
            c = bb.GetCenter()
            pads.append((TM(c.x), TM(c.y), TM(bb.GetWidth()), TM(bb.GetHeight()), p.GetNetname(),
                         {nm for nm, lid in cu.items() if p.IsOnLayer(lid)},
                         f"{fp.GetReference()}.{p.GetNumber()}"))

    def plane_paths(net: str, layer: str) -> list[str]:
        lid = cu.get(_critical.canon_layer(layer))
        out = []
        if lid is None:
            return out
        for z in b.Zones():
            if z.GetIsRuleArea() or z.GetNetname() != net or not z.IsOnLayer(lid):
                continue
            poly = z.GetFilledPolysList(lid)
            for i in range(poly.OutlineCount()):
                rings = [poly.Outline(i)] + [poly.Hole(i, j) for j in range(poly.HoleCount(i))]
                d = []
                for ring in rings:
                    pts = [ring.CPoint(k) for k in range(ring.PointCount())]
                    if len(pts) < 3:
                        continue
                    d.append("M" + " L".join(f"{TM(q.x):.3f},{TM(q.y):.3f}" for q in pts) + " Z")
                if d:
                    out.append(" ".join(d))
        return out

    def uncovered(net: str, c) -> list[tuple[float, float]]:
        """Centreline points with no plane copper under them."""
        lid = cu.get(_critical.canon_layer(c.over_plane["layer"]))
        zones = [z for z in b.Zones() if not z.GetIsRuleArea()
                 and z.GetNetname() == c.over_plane["net"] and z.IsOnLayer(lid)]
        pts = []
        for x0, y0, x1, y1, _w, n, _lay in segs:
            if n != net:
                continue
            k = max(1, int(math.ceil(math.hypot(x1 - x0, y1 - y0) / 0.1)))
            for i in range(k + 1):
                x, y = x0 + (x1 - x0) * i / k, y0 + (y1 - y0) * i / k
                pt = pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))
                if not any(z.HitTestFilledArea(lid, pt, 0) for z in zones):
                    pts.append((x, y))
        return pts

    written, cards = [], []
    for c in crit.classes:
        for net in c.nets:
            m = meas[net]
            mine = [s for s in segs if s[5] == net]
            my_pads = [p for p in pads if p[4] == net]
            my_vias = [v for v in vias if v[3] == net]
            xs = [v for s in mine for v in (s[0], s[2])] + [p[0] for p in my_pads]
            ys = [v for s in mine for v in (s[1], s[3])] + [p[1] for p in my_pads]
            if not xs:
                continue
            x0, y0 = min(xs) - MARGIN_MM, min(ys) - MARGIN_MM
            w, h = max(xs) - min(xs) + 2 * MARGIN_MM, max(ys) - min(ys) + 2 * MARGIN_MM
            layers = set(m["layers"]) or {next(iter(p[5])) for p in my_pads if p[5]}
            svg = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{x0:.3f} {y0:.3f} {w:.3f} {h:.3f}" '
                   f'width="{w * PX_PER_MM:.0f}" height="{h * PX_PER_MM:.0f}" '
                   f'font-family="system-ui, sans-serif">',
                   f'<title>{html.escape(net)} [{html.escape(c.name)}]</title>',
                   f'<rect x="{x0:.3f}" y="{y0:.3f}" width="{w:.3f}" height="{h:.3f}" fill="{C_BG}"/>']
            if c.over_plane:
                for d in plane_paths(c.over_plane["net"], c.over_plane["layer"]):
                    svg.append(f'<path d="{d}" fill="{C_PLANE}" fill-rule="evenodd"/>')
            for px, py, pw, ph, pnet, plys, _name in pads:
                if pnet != net and plys & layers:
                    svg.append(f'<rect x="{px - pw / 2:.3f}" y="{py - ph / 2:.3f}" width="{pw:.3f}" '
                               f'height="{ph:.3f}" fill="{C_OTHER_PAD}"/>')
            for sx, sy, ex, ey, sw, snet, slay in segs:
                if snet != net and slay in layers:
                    svg.append(f'<line x1="{sx:.3f}" y1="{sy:.3f}" x2="{ex:.3f}" y2="{ey:.3f}" '
                               f'stroke="{C_OTHER}" stroke-width="{sw:.3f}" stroke-linecap="round"/>')
            for vx, vy, vr, vnet in vias:
                if vnet != net:
                    svg.append(f'<circle cx="{vx:.3f}" cy="{vy:.3f}" r="{vr:.3f}" fill="{C_OTHER}"/>')
            for px, py, pw, ph, _n, _l, name in my_pads:
                svg.append(f'<rect x="{px - pw / 2:.3f}" y="{py - ph / 2:.3f}" width="{pw:.3f}" '
                           f'height="{ph:.3f}" fill="none" stroke="{C_PAD}" stroke-width="0.06"/>')
            for sx, sy, ex, ey, sw, _n, _l in mine:
                svg.append(f'<line x1="{sx:.3f}" y1="{sy:.3f}" x2="{ex:.3f}" y2="{ey:.3f}" '
                           f'stroke="{C_NET}" stroke-width="{sw:.3f}" stroke-linecap="round" '
                           f'stroke-opacity="0.85"/>')
            for vx, vy, vr, _n in my_vias:
                svg.append(f'<circle cx="{vx:.3f}" cy="{vy:.3f}" r="{vr:.3f}" fill="{C_NET}" '
                           f'stroke="{C_PAD}" stroke-width="0.05"/>')
            gaps = uncovered(net, c) if c.over_plane else []
            for gx, gy in gaps:
                svg.append(f'<circle cx="{gx:.3f}" cy="{gy:.3f}" r="0.09" fill="{C_GAP}"/>')
            for px, py, _pw, ph, _n, _l, name in my_pads:
                svg.append(f'<text x="{px:.3f}" y="{py - ph / 2 - 0.15:.3f}" font-size="0.55" '
                           f'text-anchor="middle" fill="{C_TEXT}">{html.escape(name)}</text>')
            svg.append("</svg>")
            path = out_dir / f"{c.name}__{net.replace('/', '_')}.svg"
            path.write_text("\n".join(svg), encoding="utf-8")
            written.append(str(path))

            rows = [("length", f"{m['length_mm']:.2f} mm",
                     f"≤ {c.max_length_mm:g} mm" if c.max_length_mm is not None else "—"),
                    ("narrowest track", f"{m['min_width_mm']:.2f} mm" if m["segments"] else "no track",
                     f"≥ {c.width_mm:g} mm" if c.width_mm is not None else "—"),
                    ("layers", ", ".join(m["layers"]) or "—", ", ".join(c.layers) if c.layers else "—"),
                    ("vias", str(m["vias"]), f"≤ {c.max_vias}" if c.max_vias is not None else "—")]
            if c.clearance_mm is not None:
                got = m.get("min_clearance_mm")
                rows.append(("nearest other copper",
                             "nothing beyond its pads" if got is None
                             else f"{got:.2f} mm ({m['clearance_to']})",
                             f"≥ {c.clearance_mm:g} mm, past {c.escape_mm:g} mm from its pads"))
            if c.over_plane:
                rows.append((f"no {c.over_plane['net']} under it on {c.over_plane['layer']}",
                             f"{m['plane_gap_mm']:.2f} mm longest stretch",
                             f"≤ {c.over_plane['max_gap_mm']:g} mm"))
            if "skew_mm" in m:
                rows.append(("length difference in the pair", f"{m['skew_mm']:.2f} mm",
                             f"≤ {c.max_skew_mm:g} mm"))
            mine_fails = [f for f in fails if f.startswith(f"{net} [") or f.startswith(f"{net} / ")
                          or f" / {net} [" in f]
            cards.append((c, net, path.name, rows, mine_fails, bool(c.over_plane)))

    esc = html.escape
    page = ["<!doctype html><meta charset='utf-8'>",
            f"<title>Critical nets: {esc(board.stem)}</title>",
            "<style>body{font:15px/1.5 system-ui,sans-serif;color:#28303d;max-width:1100px;margin:2rem auto;padding:0 1rem}"
            "h2{margin:2.2rem 0 .2rem}section{border-top:1px solid #d6d9de;padding-top:.6rem}"
            ".fig{overflow:auto;border:1px solid #d6d9de;margin:.6rem 0}.fig img{display:block;max-width:100%;height:auto}"
            "table{border-collapse:collapse;margin:.4rem 0}td,th{padding:.2rem .9rem .2rem 0;text-align:left;vertical-align:top}"
            "th{font-weight:600}.fail{color:#a32117;font-weight:600}.ok{color:#256b3c;font-weight:600}"
            ".key span{display:inline-block;width:.9em;height:.9em;vertical-align:-.1em;margin:0 .3em 0 1em}"
            "p.why{margin:.2rem 0 .4rem;max-width:70ch}</style>",
            f"<h1>Critical nets: {esc(board.stem)}</h1>",
            f"<p>{len(cards)} net(s) in {len(crit.classes)} class(es). "
            + (f"<span class='fail'>{len(fails)} failure(s).</span>" if fails
               else "<span class='ok'>Every class holds.</span>")
            + " These are measured rules of thumb, not a simulation.</p>",
            f"<p class='key'>Key:<span style='background:{C_NET}'></span>this net"
            f"<span style='background:{C_OTHER}'></span>other copper on its layers"
            f"<span style='background:{C_PLANE}'></span>the plane under it"
            f"<span style='background:{C_GAP}'></span>track with no plane under it</p>"]
    for c, net, fname, rows, mine_fails, _has_plane in cards:
        page.append(f"<section><h2>{esc(net)} <small>[{esc(c.name)}]</small></h2>")
        page.append(f"<p class='why'>{esc(c.reason)}</p>")
        page.append("<p>" + ("<span class='fail'>FAIL</span>: " + "; ".join(esc(f) for f in mine_fails)
                             if mine_fails else "<span class='ok'>Inside its class.</span>") + "</p>")
        page.append(f"<div class='fig'><img src='{esc(fname)}' alt='{esc(net)}'></div>")
        page.append("<table><tr><th></th><th>measured</th><th>class</th></tr>"
                    + "".join(f"<tr><td>{esc(a)}</td><td>{esc(v)}</td><td>{esc(l)}</td></tr>"
                              for a, v, l in rows) + "</table></section>")
    index = out_dir / "index.html"
    index.write_text("\n".join(page), encoding="utf-8")
    written.append(str(index))
    log(f"render_critical: {len(cards)} net(s) -> {out_dir}")
    emit(PASS, board=str(board), out=str(out_dir), written=written, failures=fails)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
