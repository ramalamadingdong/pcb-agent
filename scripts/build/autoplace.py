#!/usr/bin/env python3
"""Place the free parts where the router will have the least to do.

The placement loop (place.py) hands free parts to an optimiser that scores
courtyard conflicts. It packs; it does not know which pads connect. This pass
places by the nets: each free part goes beside the pins it connects to, turned
the way that leaves its ratsnest short and uncrossed, never overlapping
another courtyard, a keepout or the board edge. Then it shuffles (seeded
simulated annealing) to lower the placement score in _placement.py:

    cost = ratsnest_mm + crossing_mm * crossings + bypass_weight * bypass_mm

It READS the board (as text, no KiCad) and WRITES a floorplan, never the
board: `[[floorplan.place]]` entries in a file beside board.toml. Set

    [floorplan]
    auto_file = "floorplan.auto.toml"

and every pass reads those entries as if they were written in board.toml
(_lib.load_config merges them; an entry in board.toml for the same ref wins).
The next `make build` then applies them through floorplan.py like any hand
placement, and place.py finds nothing left free and skips the optimiser.

    make build        # once, so the board and its footprints exist
    make autoplace    # seconds; writes floorplan.auto.toml and the score
    make build route  # the measurement that decides

What is free
------------
By default, every part place.py would hand the optimiser: not in
`[[floorplan.place]]`, not a mounting hole, not in `[floorplan] anchors`, not
`Direct`-tagged in netlist.csv, and carrying at least one net. Everything
else is fixed where the board has it.

``--free R3,R4,C1`` or ``--free-prefix R,C`` ALSO releases those refs even if
board.toml places them: a what-if. board.toml wins on the next build, so to
adopt the result for such a part, delete its entry from board.toml.

``--keep-start`` skips the from-scratch construction and only improves the
positions the board already has.

What it does not know
---------------------
The score is a proxy, not a route. It knows nothing of creepage, heat,
switching loops, antenna clearance or which way a connector must face. Parts
with constraints like those belong in `[[floorplan.place]]`, by hand, with
the reason in `note`. This pass is for the fifty passives around them.

Deterministic: the search is seeded (``--seed``, default 1), so the same
board and config give the same file.

board.toml schema
-----------------
::

    [placement]
    crossing_mm       = 4.0   # optional: cost of one ratsnest crossing, in mm
    bypass_weight     = 1.0   # optional
    courtyard_gap_mm  = 0.2   # optional: room between courtyards for a track
    edge_clearance_mm = 0.3   # optional (shared with tuck_in.py)
"""

from __future__ import annotations

import math
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
from _boardtext import load_board  # noqa: E402
from _placement import Model, Pose, courtyard_rect, rects_overlap  # noqa: E402

NAME = "autoplace"
GRID_MM = 0.05          # positions are written on this grid, in board.toml's frame
SEARCH_STEP_MM = 0.5    # spacing of candidate sites during construction
ROTATIONS = (0.0, 90.0, 180.0, 270.0)


def log(*a) -> None:
    print(*a, file=sys.stderr)


def _direct_refs(cfg: dict, netlist: str | None) -> set[str]:
    """Direct-tagged refs from netlist.csv, ignoring auto-generated floorplan entries
    so tagging a previously autoplaced part Direct never deadlocks autoplace."""
    if not netlist or not Path(netlist).exists():
        return set()
    from direct_connect import load_tags
    fp = cfg.get("floorplan") or {}
    hand_only = {
        **cfg,
        "floorplan": {
            **fp,
            "place": [e for e in (fp.get("place") or []) if not (isinstance(e, dict) and e.get("auto"))],
        },
    }
    return {t.ref for t in load_tags(Path(netlist), hand_only)}


def default_free(model: Model, cfg: dict, netlist: str | None) -> list[str]:
    """The refs place.py would leave to the optimiser."""
    from add_mounting_holes import hole_refs
    fp = cfg.get("floorplan") or {}
    held = {
        str(e.get("ref")).strip()
        for e in (fp.get("place") or [])
        if isinstance(e, dict) and not e.get("auto") and e.get("locked", True) is not False
    }
    held |= {str(r).strip() for r in (fp.get("anchors") or [])}
    held |= set(hole_refs(cfg))
    held |= _direct_refs(cfg, netlist)
    return sorted(r for r, p in model.board.parts.items()
                  if r not in held and any(pad.net for pad in p.pads))


class Placer:
    def __init__(self, model: Model, free: list[str], seed: int = 1):
        self.m = model
        self.parts = model.board.parts
        self.free = sorted(free)
        self.rng = random.Random(seed)
        self.poses: dict[str, Pose] = model.poses()
        self.rects = {r: courtyard_rect(self.parts[r], self.poses[r]) for r in self.parts}
        self.gap = model.opts["courtyard_gap_mm"]
        e = model.opts["edge_clearance_mm"]
        o = model.board.outline
        self.inner = (o[0] + e, o[1] + e, o[2] - e, o[3] - e)

    # ---- frame grid: positions land on GRID_MM in board.toml's frame ---------

    def snap(self, x: float, y: float) -> tuple[float, float]:
        bx, by = self.m.board.to_frame(x, y)
        bx, by = round(bx / GRID_MM) * GRID_MM, round(by / GRID_MM) * GRID_MM
        return self.m.board.to_page(bx, by)

    # ---- legality of one part at one pose, against a set of others -----------

    def legal(self, ref: str, pose: Pose, others, skip: tuple = ()) -> bool:
        part = self.parts[ref]
        c = courtyard_rect(part, pose)
        i = self.inner
        if c[0] < i[0] or c[1] < i[1] or c[2] > i[2] or c[3] > i[3]:
            return False
        if self.m.in_keepout(part, c):
            return False
        if self.m.free_part_problem(ref, pose, self.poses, c):
            return False
        g = self.gap - 1e-9
        for o in others:
            if o == ref or o in skip:
                continue
            if self.m.blocks(part, self.parts[o]) and rects_overlap(c, self.rects[o], g):
                return False
        return True

    def put(self, ref: str, pose: Pose) -> None:
        self.poses[ref] = pose
        self.rects[ref] = courtyard_rect(self.parts[ref], pose)

    # ---- construction: one part at a time, most-connected first --------------

    def _pull(self, ref: str, pose: Pose, placed: set[str]) -> float:
        """How far this pose leaves the part's pads from what they connect to
        among the parts already placed."""
        total = 0.0
        saved = self.poses[ref]
        self.poses[ref] = pose
        for net in self.m.nets_of.get(ref, []):
            mine = [self.m.pad_xy(self.poses, r, i) for r, i in self.m.nets[net] if r == ref]
            theirs = [self.m.pad_xy(self.poses, r, i) for r, i in self.m.nets[net]
                      if r != ref and r in placed]
            if theirs:
                total += sum(min(math.dist(p, q) for q in theirs) for p in mine)
        for cref, i, net in self.m.bypass:
            if cref == ref:
                pins = [self.m.pad_xy(self.poses, r, j) for r, j in self.m.supply_pins.get(net, [])
                        if r in placed]
                if pins:
                    here = self.m.pad_xy(self.poses, ref, i)
                    total += self.m.opts["bypass_weight"] * min(math.dist(here, q) for q in pins)
        self.poses[ref] = saved
        return total

    def _target(self, ref: str, placed: set[str]) -> tuple[float, float]:
        xs, ys, n = 0.0, 0.0, 0
        nets = list(self.m.nets_of.get(ref, []))
        pins = []
        for net in nets:
            pins += [(r, i) for r, i in self.m.nets[net] if r != ref and r in placed]
        for cref, _i, net in self.m.bypass:
            if cref == ref:
                pins += [(r, i) for r, i in self.m.supply_pins.get(net, []) if r in placed]
        for r, i in pins:
            x, y = self.m.pad_xy(self.poses, r, i)
            xs, ys, n = xs + x, ys + y, n + 1
        if n:
            return xs / n, ys / n
        o = self.m.board.outline
        return (o[0] + o[2]) / 2, (o[1] + o[3]) / 2

    def _links_to(self, ref: str, placed: set[str]) -> int:
        n = 0
        for net in self.m.nets_of.get(ref, []):
            n += any(r != ref and r in placed for r, _ in self.m.nets[net])
        n += sum(1 for cref, _i, net in self.m.bypass if cref == ref
                 and any(r in placed for r, _ in self.m.supply_pins.get(net, [])))
        return n

    def construct(self) -> None:
        placed = {r for r in self.parts if r not in self.free}
        todo = set(self.free)
        o = self.m.board.outline
        reach = math.hypot(o[2] - o[0], o[3] - o[1])
        while todo:
            def area(r: str) -> float:
                c = self.parts[r].courtyard
                return (c[2] - c[0]) * (c[3] - c[1])
            ref = max(sorted(todo), key=lambda r: (self._links_to(r, placed), area(r)))
            tx, ty = self._target(ref, placed)
            best: tuple[float, Pose] | None = None
            found = 0
            ring = 0
            while True:
                r = ring * SEARCH_STEP_MM
                if r > reach:
                    break
                # sites on a square ring of half-side r round the target
                if ring == 0:
                    sites = [(tx, ty)]
                else:
                    k = ring
                    sites = []
                    for a in range(-k, k + 1):
                        sites += [(tx + a * SEARCH_STEP_MM, ty - r), (tx + a * SEARCH_STEP_MM, ty + r)]
                    for a in range(-k + 1, k):
                        sites += [(tx - r, ty + a * SEARCH_STEP_MM), (tx + r, ty + a * SEARCH_STEP_MM)]
                for sx, sy in sites:
                    sx, sy = self.snap(sx, sy)
                    for rot in ROTATIONS:
                        pose = (sx, sy, rot)
                        if not self.legal(ref, pose, placed):
                            continue
                        found += 1
                        cost = self._pull(ref, pose, placed)
                        if best is None or cost < best[0] - 1e-9:
                            best = (cost, pose)
                # A site further out than the best pull found cannot beat it by
                # much; stop once the ring is well past that and enough sites
                # have been tried.
                if best is not None and found >= 40 and r > best[0] / max(1, len(self.parts[ref].pads)) + 3.0:
                    break
                ring += 1
            if best is None:
                _lib.fail(f"autoplace: no legal site for {ref} anywhere on the board -- "
                          f"it is too full for a {self.gap} mm courtyard gap "
                          f"([placement] courtyard_gap_mm), or a fixed part blocks it")
            self.put(ref, best[1])
            placed.add(ref)
            todo.discard(ref)

    # ---- refinement: seeded annealing on the real score ----------------------

    def _centre(self, ref: str) -> tuple[float, float]:
        c = self.rects[ref]
        return (c[0] + c[2]) / 2, (c[1] + c[3]) / 2

    def _pose_with_centre(self, ref: str, cx: float, cy: float, rot: float) -> Pose:
        """The pose that puts the part's courtyard centre at (cx, cy)."""
        c = courtyard_rect(self.parts[ref], (0.0, 0.0, rot))
        x, y = self.snap(cx - (c[0] + c[2]) / 2, cy - (c[1] + c[3]) / 2)
        return (x, y, rot)

    def refine(self, iterations: int) -> dict:
        m = self.m
        if not self.free or iterations <= 0:
            return {"iterations": 0, "accepted": 0}
        links = {n: m.net_links(self.poses, n) for n in m.nets}

        def cost_of() -> float:
            return m.score(self.poses, links)["cost_raw"]

        cur = cost_of()
        best_cost, best_poses = cur, dict(self.poses)
        everyone = list(self.parts)
        t0, t1 = 6.0, 0.05
        accepted = 0
        for it in range(iterations):
            frac = it / max(1, iterations - 1)
            temp = t0 * (t1 / t0) ** frac
            ref = self.rng.choice(self.free)
            x, y, rot = self.poses[ref]
            kind = self.rng.random()
            moves: dict[str, Pose] = {}
            if kind < 0.50:                                   # nudge
                step = max(SEARCH_STEP_MM, 8.0 * (1.0 - frac))
                nx, ny = self.snap(x + self.rng.uniform(-step, step), y + self.rng.uniform(-step, step))
                if nx == x and ny == y:
                    continue
                moves[ref] = (nx, ny, rot)
            elif kind < 0.72:                                 # turn, body stays put
                cx, cy = self._centre(ref)
                moves[ref] = self._pose_with_centre(ref, cx, cy, self.rng.choice(
                    [r for r in ROTATIONS if r != rot % 360]))
            elif kind < 0.88 and len(self.free) > 1:          # swap two bodies
                other = self.rng.choice([r for r in self.free if r != ref])
                (ax, ay), (bx, by) = self._centre(ref), self._centre(other)
                moves[ref] = self._pose_with_centre(ref, bx, by, rot)
                moves[other] = self._pose_with_centre(other, ax, ay, self.poses[other][2])
            else:                                             # jump to what it connects to
                tx, ty = self._target(ref, set(everyone))
                nx, ny = self.snap(tx + self.rng.uniform(-3, 3), ty + self.rng.uniform(-3, 3))
                moves[ref] = (nx, ny, self.rng.choice(ROTATIONS))

            old = {r: (self.poses[r], self.rects[r]) for r in moves}
            for r, p in moves.items():
                self.put(r, p)
            if not all(self.legal(r, self.poses[r], everyone) for r in moves):
                for r, (p, c) in old.items():
                    self.poses[r], self.rects[r] = p, c
                continue
            touched = sorted({n for r in moves for n in m.nets_of.get(r, [])})
            old_links = {n: links[n] for n in touched}
            for n in touched:
                links[n] = m.net_links(self.poses, n)
            new = cost_of()
            if new <= cur or self.rng.random() < math.exp((cur - new) / temp):
                cur = new
                accepted += 1
                if cur < best_cost - 1e-9:
                    best_cost, best_poses = cur, dict(self.poses)
            else:
                links.update(old_links)
                for r, (p, c) in old.items():
                    self.poses[r], self.rects[r] = p, c
        for r, p in best_poses.items():
            self.put(r, p)
        return {"iterations": iterations, "accepted": accepted}


def entries(model: Model, poses: dict[str, Pose], refs: list[str]) -> list[dict]:
    out = []
    for ref in refs:
        x, y, rot = poses[ref]
        bx, by = model.board.to_frame(x, y)
        row = {"ref": ref, "x": round(bx, 2), "y": round(by, 2), "rotation": int(round(rot)) % 360}
        if model.board.parts[ref].back:
            row["side"] = "bottom"
        out.append(row)
    return out


def write_floorplan(path: Path, rows: list[dict], before: dict, after: dict, board: Path) -> None:
    def line(s: dict) -> str:
        return (f"cost {s['cost']}  (ratsnest {s['ratsnest_mm']} mm, "
                f"{s['crossings']} crossings, bypass {s['bypass_mm']} mm)")
    text = [
        "# Written by scripts/build/autoplace.py. Do not edit: re-run `make autoplace`.",
        "# Read as [[floorplan.place]] entries when board.toml sets",
        "#     [floorplan]",
        f"#     auto_file = \"{path.name}\"",
        "# An entry in board.toml for the same ref wins over one here.",
        "#",
        f"# from {board.name}",
        f"# before: {line(before)}",
        f"# after:  {line(after)}",
        "# The score is a proxy. `make build route` is the measurement.",
        "",
    ]
    for r in rows:
        block = ["[[floorplan.place]]", f"ref = \"{r['ref']}\"", f"x = {r['x']:.2f}",
                 f"y = {r['y']:.2f}", f"rotation = {r['rotation']}"]
        if r.get("side") == "bottom":
            block.append('side = "bottom"')
        block.append("")
        text += block
    path.parent.mkdir(parents=True, exist_ok=True)
    _lib.write_text_atomic(path, "\n".join(text))


def brief(s: dict) -> dict:
    return {k: s[k] for k in ("cost", "ratsnest_mm", "crossings", "bypass_mm")}


def default_effort(n_free: int) -> int:
    """Refinement moves per free part when --effort is not given.

    400 is right for a board of a few dozen parts. The total work is
    moves-per-part x parts, and each move costs more as the board fills, so
    the run time grows with the square of the part count: 400 on a 200-part
    board ran for tens of minutes, where 10 to 25 took two and gave a usable
    placement (measured 2026-12-16). Above 60 parts the default falls with
    the square, never under 10.
    """
    if n_free <= 60:
        return 400
    return max(10, int(400 * (60.0 / n_free) ** 2))


def main() -> int:
    ap = _lib.pass_parser(NAME)
    ap.add_argument("--out", default=None,
                    help="floorplan file to write (default: [floorplan] auto_file, "
                         "else floorplan.auto.toml, beside the config)")
    ap.add_argument("--free", default="", help="also release these refs (comma-separated)")
    ap.add_argument("--free-prefix", default="",
                    help="also release every ref with these prefixes (comma-separated)")
    ap.add_argument("--keep-start", action="store_true",
                    help="improve the board's current positions; do not start from scratch")
    ap.add_argument("--effort", type=int, default=None,
                    help="refinement moves per free part (default 400 up to 60 free "
                         "parts, fewer above that; 0 = construction only)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--dry-run", action="store_true", help="score and report; write no file")
    args = ap.parse_args()

    board_path = Path(args.board)
    if not board_path.exists():
        _lib.fail(f"{board_path} not found -- run `make build` once so the board exists")
    cfg = _lib.load_config(args.config)
    board = load_board(board_path)
    if not board.outline_is_rect:
        log("  WARNING: the outline is not a plain rectangle; parts are kept inside "
            "its bounding box, which may include area that is not board")
    model = Model.build(board, cfg)

    free = set(default_free(model, cfg, args.netlist))
    extra = {r.strip() for r in args.free.split(",") if r.strip()}
    unknown = sorted(extra - set(board.parts))
    if unknown:
        _lib.fail(f"--free names refs not on the board: {unknown}")
    prefixes = tuple(p.strip() for p in args.free_prefix.split(",") if p.strip())
    if prefixes:
        import re
        extra |= {r for r in board.parts if re.fullmatch(r"[A-Za-z]+", re.sub(r"\d+$", "", r))
                  and re.sub(r"\d+$", "", r) in prefixes}
    # Never emit Direct-tagged refs into floorplan.auto.toml (conflicts with direct_connect).
    direct = _direct_refs(cfg, args.netlist)
    if extra & direct:
        log(f"  note: keeping Direct-tagged ref(s) out of autoplace: {sorted(extra & direct)}")
        extra -= direct
    released = sorted(extra - free)
    free_list = sorted(free | extra)
    before = model.score()
    if not free_list:
        log("  nothing is free: every part is placed by board.toml, a hole or an anchor. "
            "Use --free / --free-prefix to try releasing some.")
        _lib.emit(NAME, board=str(board_path), free=0, before=brief(before), after=brief(before),
                  wrote=None)
        return 0

    t = time.time()
    placer = Placer(model, free_list, seed=args.seed)
    if not args.keep_start:
        placer.construct()
    built = model.score(placer.poses)
    effort = args.effort if args.effort is not None else default_effort(len(free_list))
    log(f"autoplace: {len(free_list)} free part(s), effort {effort} move(s) per part"
        + ("" if args.effort is not None else " (default for this many parts; --effort to change)"))
    stats = placer.refine(effort * len(free_list))
    after = model.score(placer.poses)
    problems = model.problems(placer.poses, free_list)
    if args.keep_start:
        # Positions kept from the board may already break a rule this pass
        # would not have broken; say so instead of failing on someone's
        # accepted overlap.
        for p in problems:
            log(f"  note: {p}")
    elif problems:
        _lib.fail("autoplace produced an illegal placement (a bug):\n  " + "\n  ".join(problems))

    log(f"  {len(free_list)} free part(s), {len(board.parts) - len(free_list)} fixed; "
        f"{time.time() - t:.1f} s")
    for label, s in (("before", before), ("built", built), ("after", after)):
        if label == "built" and args.keep_start:
            continue
        log(f"  {label:6}: cost {s['cost']:8.1f}   ratsnest {s['ratsnest_mm']:7.1f} mm   "
            f"{s['crossings']:3d} crossings   bypass {s['bypass_mm']:.1f} mm")
    if released:
        log(f"  released by --free: {', '.join(released)} -- board.toml still places "
            f"these; delete their entries there to adopt this result")

    rows = entries(model, placer.poses, free_list)
    wrote = None
    if not args.dry_run:
        fp = cfg.get("floorplan") or {}
        out = Path(args.out) if args.out else \
            Path(args.config).resolve().parent / str(fp.get("auto_file") or "floorplan.auto.toml")
        write_floorplan(out, rows, before, after, board_path)
        wrote = str(out)
        log(f"  wrote {out}")
        if not fp.get("auto_file"):
            log(f"  board.toml does not read it yet. Add:\n"
                f"      [floorplan]\n      auto_file = \"{out.name}\"")

    _lib.emit(NAME, board=str(board_path), free=len(free_list), released=released,
              before=brief(before), constructed=None if args.keep_start else brief(built),
              after=brief(after), moves=stats, placements=rows, wrote=wrote)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
