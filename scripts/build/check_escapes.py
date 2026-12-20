#!/usr/bin/env python3
"""
Before the router starts: does every pin of the parts that were fanned out
still have copper leaving it?

WHY
---
The fine-pitch parts are escaped before the snapshot (fanout.py), and other
steps then work on the same board: pours, keepouts, a board's own hooks. Any
of them can take a pin's stub and via away again. Nothing notices: the pin
is simply handed to the autorouter as a bare pad between its neighbours,
which is the one place it cannot start from, and the fault shows up an
hour later as one net the router could not finish.

This pass looks at the board the router is about to be given. For each
listed part, every pad whose net has another pad somewhere must have one of:

  * a track of its net ending on it,
  * a via of its net on it,
  * filled copper of its net touching it on one of its layers.

It changes nothing.

board.toml schema
-----------------
::

    [route.escapes]                 # optional
    refs    = ["U2", "U7"]          # default: every [[fanout.target]] ref
    accept  = ["U7.12"]             # more pins left to the router on purpose
    require = false                 # true: a bare pin stops the route

A pin a [[fanout.target]] lists under skip_pads was never escaped and is
not reported.

Without `require` the bare pins are listed and kept in the route report.
Exit 0, or 2 when `require` is set and a pin is bare.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402

NAME = "check_escapes"


def log(*a) -> None:
    print(*a, file=sys.stderr)


def refs_to_check(cfg: dict) -> list[str]:
    esc = (cfg.get("route") or {}).get("escapes") or {}
    if "refs" in esc:
        return [str(r) for r in esc["refs"]]
    return [str(t["ref"]) for t in ((cfg.get("fanout") or {}).get("target") or []) if "ref" in t]


def left_to_router(cfg: dict) -> set[str]:
    """Pins a [[fanout.target]] names in skip_pads: not escaped on purpose."""
    return {f"{t['ref']}.{pad}" for t in ((cfg.get("fanout") or {}).get("target") or [])
            if "ref" in t for pad in (t.get("skip_pads") or [])}


def bare_pins(board_path: str | Path, refs: list[str]) -> tuple[list[str], list[str], int]:
    """(bare "REF.pad" names, refs not on the board, pads looked at)."""
    import pcbnew
    b = pcbnew.LoadBoard(str(board_path))
    want = set(refs)
    net_pads: dict[int, int] = {}
    for fp in b.GetFootprints():
        for p in fp.Pads():
            net_pads[p.GetNetCode()] = net_pads.get(p.GetNetCode(), 0) + 1
    ends: dict[int, list] = {}
    for t in b.GetTracks():
        nc = t.GetNetCode()
        if t.Type() == pcbnew.PCB_VIA_T:
            ends.setdefault(nc, []).append((t.GetPosition(), None, t))
        else:
            ends.setdefault(nc, []).append((t.GetStart(), t.GetLayer(), t))
            ends.setdefault(nc, []).append((t.GetEnd(), t.GetLayer(), t))
    fills: dict[int, list] = {}
    for z in b.Zones():
        if z.GetIsRuleArea() or z.GetNetCode() <= 0:
            continue
        for layer in z.GetLayerSet().CuStack():
            fills.setdefault(z.GetNetCode(), []).append((layer, z.GetFilledPolysList(layer)))

    bare, seen, looked = [], set(), 0
    for fp in b.GetFootprints():
        ref = fp.GetReference()
        if ref not in want:
            continue
        seen.add(ref)
        for p in fp.Pads():
            nc = p.GetNetCode()
            if nc <= 0 or net_pads.get(nc, 0) < 2:
                continue
            looked += 1
            lset = p.GetLayerSet()
            ok = False
            for pos, layer, item in ends.get(nc, []):
                if layer is None:
                    on = any(lset.Contains(l) and item.IsOnLayer(l) for l in lset.CuStack())
                else:
                    on = lset.Contains(layer)
                if on and p.HitTest(pos):
                    ok = True
                    break
            if not ok:
                for layer, poly in fills.get(nc, []):
                    if lset.Contains(layer) and poly.OutlineCount() and \
                            poly.Collide(p.GetEffectiveShape(layer), 0):
                        ok = True
                        break
            if not ok:
                bare.append(f"{ref}.{p.GetNumber()}")
    return sorted(set(bare)), sorted(want - seen), looked


def main() -> int:
    ap = _lib.pass_parser(NAME)
    args = ap.parse_args()
    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board} not found")
    cfg = _lib.load_config(args.config)
    esc = (cfg.get("route") or {}).get("escapes") or {}
    refs = refs_to_check(cfg)
    if not refs:
        log("escapes: no parts listed ([route.escapes] refs / [[fanout.target]]); nothing to check")
        _lib.emit(NAME, board=str(board), ok=True, refs=[], bare=[], accepted=[], checked_pads=0)
        return 0
    found, missing, looked = bare_pins(board, refs)
    skipped = left_to_router(cfg)
    n_skipped = sum(1 for n in found if n in skipped)
    found = [n for n in found if n not in skipped]
    accept = {str(a) for a in (esc.get("accept") or [])}
    bare = [n for n in found if n not in accept]
    stale = sorted(accept - set(found))
    require = bool(esc.get("require", False))
    for r in missing:
        log(f"  escapes: {r} is listed and not on the board")
    for a in stale:
        log(f"  escapes: accept {a} is no longer bare; remove it")
    if bare:
        log(f"escapes: {len(bare)} pin(s) with no copper leaving them, on parts that were "
            f"to be escaped before routing: {', '.join(bare)}")
        log("  The router is given these as bare pads. Find the step that removed the "
            "escape (a hook, a keepout, a pour), or list the pin under [route.escapes] accept"
            + ("" if require else "  (warning: [route.escapes] require is not set)"))
    else:
        left = n_skipped + len(accept & set(found))
        log(f"escapes: {looked} pin(s) on {len(refs) - len(missing)} part(s): every one has "
            f"copper leaving it" + (f", but for {left} left to the router on purpose "
                                    f"(skip_pads / accept)" if left else ""))
    failed = bool(bare) and require
    _lib.emit(NAME, board=str(board), ok=not failed, refs=refs, refs_not_on_board=missing,
              bare=bare, accepted=sorted(accept & set(found)), stale_accepts=stale,
              checked_pads=looked, skipped_pads=n_skipped, require=require)
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
