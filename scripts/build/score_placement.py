#!/usr/bin/env python3
"""Score a placement for routability in milliseconds, before routing it.

score_route.py judges a ROUTED board, which costs a build and a route per
question. This judges the placement itself, off the board file as text: no
KiCad, no router. Use it to throw out a bad floorplan edit in a second and
spend the fifteen-minute build and route only on the ones worth measuring.

    cost = ratsnest_mm + crossing_mm * crossings + bypass_weight * bypass_mm

(see _placement.py for what each term means and what the score cannot see).
It is a PROXY. A lower cost says the router has less to do, not that it will
finish; `make route` and `make score` are still the measurement, and they
overrule this.

    make score-placement                    # the board as it stands
    make score-placement PLAN=trial.toml    # the board with those positions

``--floorplan FILE`` scores the board with the `[[floorplan.place]]` entries
of that file applied (a floorplan.auto.toml, or a trial board.toml), so an
edit can be judged before anything is rebuilt. ``--baseline score.json``
compares with a previous score; ``--out`` saves this one. ``--svg`` draws the
parts and the ratsnest, crossings marked, for looking at.

Writes nothing to the board. Exit 0 unless it cannot read its inputs.
"""

from __future__ import annotations

import html
import json
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
from _boardtext import load_board  # noqa: E402
from _placement import Model, Pose, _cross, courtyard_rect  # noqa: E402

NAME = "score_placement"


def log(*a) -> None:
    print(*a, file=sys.stderr)


def apply_floorplan(model: Model, poses: dict[str, Pose], path: Path) -> list[str]:
    """Move parts to the [[floorplan.place]] entries of a TOML file."""
    if not path.exists():
        _lib.fail(f"{path}: floorplan file not found")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        _lib.fail(f"{path}: not valid TOML ({exc})")
    moved = []
    for i, e in enumerate((data.get("floorplan") or {}).get("place") or []):
        ref = str(e.get("ref", "")).strip()
        if ref not in poses:
            _lib.fail(f"{path}: [[floorplan.place]] #{i + 1} names {ref!r}, which is not on the board")
        if "x" not in e or "y" not in e:
            _lib.fail(f"{path}: [[floorplan.place]] #{i + 1} ({ref}): missing x/y")
        x, y = model.board.to_page(float(e["x"]), float(e["y"]))
        new = (x, y, float(e.get("rotation", 0.0)))
        part = model.board.parts[ref]
        want_back = str(e.get("side", "top")).lower() == "bottom"
        flipped = want_back != part.back
        if flipped:
            # Mirror local Y for pads and courtyard when switching sides.
            part.back = want_back
            for p in part.pads:
                p.y = -p.y
            cx1, cy1, cx2, cy2 = part.courtyard
            part.courtyard = (cx1, -cy2, cx2, -cy1)
        if flipped or any(abs(a - b) > 1e-6 for a, b in zip(new, poses[ref])):
            moved.append(ref)
        poses[ref] = new
    return moved


def svg(model: Model, poses: dict[str, Pose], score: dict, title: str) -> str:
    o = model.board.outline
    w, h = o[2] - o[0], o[3] - o[1]
    k = 12.0                                     # px per mm
    pad = 6.0

    def X(x: float) -> float:
        return round((x - o[0] + pad) * k, 1)

    def Y(y: float) -> float:
        return round((y - o[1] + pad) * k, 1)

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {(w + 2 * pad) * k:.0f} '
           f'{(h + 2 * pad + 4) * k:.0f}" font-family="sans-serif">',
           '<rect width="100%" height="100%" fill="#ffffff"/>',
           f'<rect x="{X(o[0])}" y="{Y(o[1])}" width="{w * k:.1f}" height="{h * k:.1f}" '
           f'fill="#f4f6f4" stroke="#222" stroke-width="2"/>']
    for kx1, ky1, kx2, ky2 in model.keepouts:
        out.append(f'<rect x="{X(kx1)}" y="{Y(ky1)}" width="{(kx2 - kx1) * k:.1f}" '
                   f'height="{(ky2 - ky1) * k:.1f}" fill="#f3d9d9" stroke="#b55" '
                   f'stroke-dasharray="6 4"/>')
    for ref, part in sorted(model.board.parts.items()):
        c = courtyard_rect(part, poses[ref])
        out.append(f'<rect x="{X(c[0])}" y="{Y(c[1])}" width="{(c[2] - c[0]) * k:.1f}" '
                   f'height="{(c[3] - c[1]) * k:.1f}" fill="#dfe6ee" stroke="#567" stroke-width="1"/>')
        for i, p in enumerate(part.pads):
            px, py = model.pad_xy(poses, ref, i)
            turned = round(poses[ref][2]) % 180 == 90
            pw, ph = (p.h, p.w) if turned else (p.w, p.h)
            out.append(f'<rect x="{X(px - pw / 2)}" y="{Y(py - ph / 2)}" width="{pw * k:.1f}" '
                       f'height="{ph * k:.1f}" fill="{"#c9a227" if p.net else "#bbb"}"/>')
        out.append(f'<text x="{X((c[0] + c[2]) / 2)}" y="{Y((c[1] + c[3]) / 2) + 4}" font-size="11" '
                   f'text-anchor="middle" fill="#123">{ref}</text>')
    links = [(n, a, b) for n in model.nets for a, b, _ in model.net_links(poses, n)]
    for _n, a, b in links:
        out.append(f'<line x1="{X(a[0])}" y1="{Y(a[1])}" x2="{X(b[0])}" y2="{Y(b[1])}" '
                   f'stroke="#1f5fbf" stroke-width="1.2" opacity="0.75"/>')
    for i in range(len(links)):
        for j in range(i + 1, len(links)):
            (n1, a, b), (n2, c, d) = links[i], links[j]
            if n1 != n2 and _cross(a, b, c, d):
                den = (a[0] - b[0]) * (c[1] - d[1]) - (a[1] - b[1]) * (c[0] - d[0])
                t = ((a[0] - c[0]) * (c[1] - d[1]) - (a[1] - c[1]) * (c[0] - d[0])) / den
                out.append(f'<circle cx="{X(a[0] + t * (b[0] - a[0]))}" cy="{Y(a[1] + t * (b[1] - a[1]))}" '
                           f'r="4" fill="#d22"/>')
    out.append(f'<text x="{X(o[0])}" y="{Y(o[3]) + 30}" font-size="18" fill="#111">{html.escape(title)}: '
               f'cost {score["cost"]}, ratsnest {score["ratsnest_mm"]} mm, '
               f'{score["crossings"]} crossings (red)</text>')
    out.append("</svg>")
    return "\n".join(out)


def main() -> int:
    ap = _lib.pass_parser(NAME)
    ap.add_argument("--floorplan", default=None,
                    help="score the board with this file's [[floorplan.place]] entries applied")
    ap.add_argument("--baseline", default=None, help="a previous score JSON to compare with")
    ap.add_argument("--out", default=None, help="write this score as JSON")
    ap.add_argument("--svg", default=None, help="draw parts and ratsnest to this SVG")
    args = ap.parse_args()

    board_path = Path(args.board)
    if not board_path.exists():
        _lib.fail(f"{board_path} not found")
    cfg = _lib.load_config(args.config)
    model = Model.build(load_board(board_path), cfg)
    poses = model.poses()
    moved: list[str] = []
    if args.floorplan:
        moved = apply_floorplan(model, poses, Path(args.floorplan))
    s = model.score(poses)
    problems = model.problems(poses, moved if args.floorplan else None)

    log(f"  cost {s['cost']}   ratsnest {s['ratsnest_mm']} mm   {s['crossings']} crossings   "
        f"bypass {s['bypass_mm']} mm   ({s['nets']} nets to route, "
        f"{len(model.planes)} plane net(s) excluded)")
    worst = sorted(s["per_net"].items(), key=lambda kv: (-kv[1]["crossings"], -kv[1]["ratsnest_mm"]))
    for net, v in worst[:8]:
        if v["crossings"] or v["ratsnest_mm"] > 20:
            log(f"    {net:16} {v['pads']:2d} pads  {v['ratsnest_mm']:6.1f} mm  {v['crossings']:3d} crossings")
    for p in problems:
        log(f"  ILLEGAL  {p}")

    verdict = None
    if args.baseline:
        bp = Path(args.baseline)
        if not bp.exists():
            _lib.fail(f"{bp}: baseline score not found")
        try:
            base = json.loads(bp.read_text(encoding="utf-8"))
            d = s["cost"] - float(base["cost"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            _lib.fail(f"{bp}: unreadable baseline score ({exc})")
        verdict = "same" if abs(d) < 0.5 else ("better" if d < 0 else "worse")
        log(f"  vs baseline: {verdict} (cost {base['cost']} -> {s['cost']}, "
            f"crossings {base['crossings']} -> {s['crossings']})")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        _lib.write_text_atomic(args.out, json.dumps(s, indent=1) + "\n")
    if args.svg:
        Path(args.svg).parent.mkdir(parents=True, exist_ok=True)
        _lib.write_text_atomic(args.svg, svg(model, poses, s, board_path.stem
                                             + (" + " + Path(args.floorplan).name if args.floorplan else "")))
        log(f"  drew {args.svg}")

    _lib.emit(NAME, board=str(board_path), floorplan=args.floorplan, moved=moved,
              **{k: s[k] for k in ("cost", "ratsnest_mm", "crossings", "bypass_mm", "nets", "links")},
              illegal=problems, verdict=verdict)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
