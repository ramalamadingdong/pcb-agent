#!/usr/bin/env python3
"""apply_netclasses — pin this board's power nets to the power netclass BY NAME.

The root cause this pass exists for: a freshly generated .kicad_pro carries
generic power-class patterns (VCC*, VDD*, +*V, V_*) that can match NONE of a
given board's actual power net names. Every one of them then falls into
Default and routes at the default width — on the board this was written for,
a 500 mA charge path routed at 0.2 mm, and nothing anywhere reported a
problem. The .kicad_pro is what pcbnew (and therefore the freerouting DSN
export) resolves widths from, so a net-class map living anywhere else does not
reach the router.

So the assignment is pinned explicitly: every net name in netlist.csv matched
by a [nets.power] pattern is written into the .kicad_pro as its own literal
netclass pattern, and the class track width is set to
[nets.power] class_width_mm.

A declared pattern that matches no net in netlist.csv FAILS the pass. That is
the whole defect restated — a power rule that silently applies to nothing —
and the generic defaults are exactly what it looks like. Patterns are
anchored, so `VBAT` does not also grab a `VBAT_SENSE` divider tap; write the
wildcard yourself if you really mean the family.

On choosing class_width_mm: freerouting applies the class width to the WHOLE
net, so a width that cannot enter the smallest pad on that net (a USB-C
receptacle's 0.3 mm pads, say) does not fail — it leaves those connections
unrouted and the congestion shows up somewhere else entirely. Size it against
the narrowest pad the net has to reach, not just against the current.

Run immediately after create_pcb; the .kicad_pro is regenerated there.

Idempotent: every pattern already assigned to the power class is stripped
before the resolved set is written back sorted, so a re-run is byte-identical
and a net dropped from netlist.csv does not leave a rule behind. That strip
also clears the ineffective generated patterns, which is the point.

Config consumed: [nets.power] (patterns, class_width_mm, and optionally
class). The pass reads the .kicad_pro beside --board.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

# Running the script by path already puts this directory on sys.path; the
# insert only covers the isolated-mode / -P invocations where it does not.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _lib import emit, fail, load_config, pass_parser, read_netlist, sync_project_rules, write_text_atomic  # noqa: E402


def log(msg: str) -> None:
    """Progress goes to stderr. Exactly one JSON line goes to stdout."""
    print(msg, file=sys.stderr)


def net_matches(net: str, pattern: str) -> bool:
    """Anchored, case-insensitive glob — `*` any run, `?` one character.

    MIRRORS scripts/validate_gerbers.py:net_matches. The same [nets.power]
    patterns decide what this pass pins and what the gerber checker holds to
    min_width_mm; if the two disagree about what a pattern means, a board can
    pass the checker on nets that were never pinned. Keep them identical.
    """
    regex = "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"
    return re.match(regex, net, re.I) is not None


def netlist_nets(path: Path) -> list[str]:
    """Distinct real net names from netlist.csv, in file order."""
    seen: list[str] = []
    for net, _ref, _pin in read_netlist(path):
        if net != "NC" and net not in seen:
            seen.append(net)
    if not seen:
        fail(f"{path}: no nets")
    return seen


def main() -> int:
    ap = pass_parser("apply_netclasses", board=True, netlist=True)
    args = ap.parse_args()

    cfg = load_config(args.config)
    if not cfg:
        fail(f"{args.config}: config not found or empty")

    power = (cfg.get("nets") or {}).get("power") or {}
    patterns = list(power.get("patterns") or [])
    if not patterns:
        fail("board.toml needs [nets.power] patterns — the power nets to pin by name")
    width = power.get("class_width_mm")
    if width is None:
        fail(
            "board.toml needs [nets.power] class_width_mm — the netclass track width. "
            "Size it against the narrowest pad the net must reach, not only its current."
        )
    class_name = str(power.get("class", "Power"))

    nets = netlist_nets(Path(args.netlist))

    # Resolve every declared pattern to real net names BEFORE creating or
    # mutating .kicad_pro, so a config error leaves nothing half-written.
    resolved: set[str] = set()
    dead: list[str] = []
    for pattern in patterns:
        hits = [n for n in nets if net_matches(n, pattern)]
        if not hits:
            dead.append(pattern)
        resolved.update(hits)
    if dead:
        fail(
            f"{args.config}: [nets.power] pattern(s) matched no net in {args.netlist}: "
            + ", ".join(repr(p) for p in dead)
            + ". A power rule that applies to nothing is how power routes at the default "
            "width with no error anywhere — fix the names or drop the pattern."
        )

    route_cfg = cfg.get("route") or {}
    def_track = float(route_cfg.get("track_width_mm", 0.25))
    def_clear = float(route_cfg.get("clearance_mm", 0.2))
    def_via_d = float(route_cfg.get("via_size_mm", 0.6))
    def_via_dr = float(route_cfg.get("via_drill_mm", 0.3))

    pro = Path(args.board).with_suffix(".kicad_pro")
    if not pro.exists():
        # kct create-pcb writes only the board; bootstrap a minimal project
        # file. It must exist: the .kicad_pro is where net classes live in
        # KiCad 6+, and pcbnew (and therefore the freerouting DSN export)
        # resolves widths from it when it sits beside the board.
        doc: dict = {
            "meta": {"filename": pro.name, "version": 3},
            "net_settings": {
                "classes": [{
                    "name": "Default",
                    "track_width": def_track,
                    "clearance": def_clear,
                    "via_diameter": def_via_d,
                    "via_drill": def_via_dr,
                }],
                "meta": {"version": 4},
            },
        }
        print(f"  bootstrapped minimal {pro.name}", file=sys.stderr)
    else:
        doc = json.loads(pro.read_text(encoding="utf-8"))

    ns = doc.get("net_settings")
    if not isinstance(ns, dict):
        ns = {}
        doc["net_settings"] = ns

    classes = ns.get("classes")
    if not isinstance(classes, list):
        classes = []
        ns["classes"] = classes
    cls = next((c for c in classes if isinstance(c, dict) and c.get("name") == class_name), None)
    if cls is None:
        # kct create-pcb does not write netclasses at all — create the
        # power class here rather than assuming an upstream tool did.
        cls = {
            "name": class_name,
            "clearance": def_clear,
            "via_diameter": def_via_d,
            "via_drill": def_via_dr,
        }
        classes.append(cls)
        print(f"  created {class_name!r} netclass in {pro.name}", file=sys.stderr)
    old_width = cls.get("track_width")
    cls["track_width"] = float(width)

    # Sync [route] rules onto every netclass (clearance/via sizes on all
    # classes; track_width_mm on Default) so the DSN matches board.toml.
    route_clear = route_cfg.get("clearance_mm")
    route_track = route_cfg.get("track_width_mm")
    route_via_d = route_cfg.get("via_size_mm")
    route_via_dr = route_cfg.get("via_drill_mm")
    for c in classes:
        if not isinstance(c, dict):
            continue
        if route_clear is not None and c.get("clearance") != float(route_clear):
            old_c = c.get("clearance")
            c["clearance"] = float(route_clear)
            print(
                f"  {c.get('name')}.clearance {old_c} -> {route_clear} mm "
                "(matches [route] clearance_mm)",
                file=sys.stderr,
            )
        if route_track is not None and c.get("name") == "Default" and c.get("track_width") != float(route_track):
            c["track_width"] = float(route_track)
        if route_via_d is not None and c.get("via_diameter") != float(route_via_d):
            c["via_diameter"] = float(route_via_d)
        if route_via_dr is not None and c.get("via_drill") != float(route_via_dr):
            c["via_drill"] = float(route_via_dr)

    pats = ns.get("netclass_patterns")
    if not isinstance(pats, list):
        pats = []
    before = len(pats)
    kept = [p for p in pats if isinstance(p, dict) and p.get("netclass") != class_name]
    stripped = before - len(kept)
    pinned = sorted(resolved)
    ns["netclass_patterns"] = kept + [
        {"netclass": class_name, "pattern": net} for net in pinned
    ]

    design_rules = sync_project_rules(doc, cfg)
    if design_rules:
        log("  design rules: " + ", ".join(f"{k}={v}" for k, v in sorted(design_rules.items())))

    write_text_atomic(pro, json.dumps(doc, indent=2) + "\n")

    log(f"  {class_name}.track_width {old_width} -> {width} mm")
    log(f"  stripped {stripped} old {class_name} pattern(s)")
    log(f"  pinned to {class_name}: {', '.join(pinned)}")

    emit(
        "apply_netclasses",
        project=str(pro),
        netclass=class_name,
        track_width_mm=float(width),
        previous_track_width_mm=old_width,
        patterns_declared=patterns,
        nets_pinned=pinned,
        patterns_stripped=stripped,
        design_rules=design_rules,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
