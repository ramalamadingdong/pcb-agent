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
and the generic defaults are exactly what it looks like. A pattern has to
match the whole name, so `VBAT` does not also grab a `VBAT_SENSE` divider tap;
write the wildcard yourself if you really mean the family.

On choosing class_width_mm: freerouting applies the class width to the WHOLE
net, so a width that cannot enter the smallest pad on that net (a USB-C
receptacle's 0.3 mm pads, say) does not fail — it leaves those connections
unrouted and the congestion shows up somewhere else entirely. Size it against
the narrowest pad the net has to reach, not just against the current.

Run immediately after create_pcb; the .kicad_pro is regenerated there.

Two classes are this pass's: Default and the power class. Both get the board's
one clearance and via size ([route]). A class of any other name is somebody's
own, for a net that needs more room than the rest, and is left as it is.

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

import _rules  # noqa: E402
from _lib import emit, fail, load_config, pass_parser, read_netlist, sync_project_rules, write_text_atomic  # noqa: E402


def log(msg: str) -> None:
    """Progress goes to stderr. Exactly one JSON line goes to stdout."""
    print(msg, file=sys.stderr)


def class_pattern(net: str) -> str:
    """How to write one net's name into the project so it names that net only.

    KiCad reads a class pattern as a name with wildcards, as a regular
    expression and as a bus, so `D+` also takes a net called D, `V1.8` one
    called V1_8, `VDD*` takes VDDA, and `V\\{2\\}` nothing at all. A sign that
    means something to one of them goes in square brackets, `V1[.]8`, which
    all three read as the sign (measured on KiCad 10; test_front.py has them).
    """
    return re.sub(r"[.*+?$(){}|]|[\\^\[\]]",
                  lambda m: "\\" + m[0] if m[0] in "\\^[]" else f"[{m[0]}]", net)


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
        hits = [n for n in nets if _rules.net_matches(n, [pattern])]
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

    rules = _rules.load_or_fail(cfg)

    pro = Path(args.board).with_suffix(".kicad_pro")
    if not pro.exists():
        # create_pcb writes only the board; bootstrap a minimal project
        # file. It must exist: the .kicad_pro is where net classes live in
        # KiCad 6+, and pcbnew (and therefore the freerouting DSN export)
        # resolves widths from it when it sits beside the board.
        doc: dict = {
            "meta": {"filename": pro.name, "version": 3},
            "net_settings": {
                "classes": [{"name": "Default"}],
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
        # kicad_tools does not write netclasses at all — create the
        # power class here rather than assuming an upstream tool did.
        cls = {"name": class_name}
        classes.append(cls)
        print(f"  created {class_name!r} netclass in {pro.name}", file=sys.stderr)
    old_width = cls.get("track_width")
    cls["track_width"] = float(width)
    if not any(isinstance(c, dict) and c.get("name") == "Default" for c in classes):
        classes.insert(0, {"name": "Default"})

    # Both classes get the board's one clearance and via size, written down or
    # not: a class left at KiCad's own 0.2 mm was held to it by DRC while the
    # passes laid copper at 0.15.
    others = []
    for c in classes:
        if not isinstance(c, dict):
            continue
        if c.get("name") not in ("Default", class_name):
            others.append(str(c.get("name")))
            continue
        want = {"clearance": rules.clearance_mm, "via_diameter": rules.via_size_mm,
                "via_drill": rules.via_drill_mm}
        if c.get("name") == "Default":
            want["track_width"] = rules.track_width_mm
        for k, v in want.items():
            if c.get(k) != v:
                log(f"  {c.get('name')}.{k} {c.get(k)} -> {v} mm")
                c[k] = v

    pats = ns.get("netclass_patterns")
    if not isinstance(pats, list):
        pats = []
    before = len(pats)
    kept = [p for p in pats if isinstance(p, dict) and p.get("netclass") != class_name]
    stripped = before - len(kept)
    pinned = sorted(resolved)
    ns["netclass_patterns"] = kept + [
        {"netclass": class_name, "pattern": class_pattern(net)} for net in pinned
    ]

    design_rules = sync_project_rules(doc, cfg)
    if design_rules:
        log("  design rules: " + ", ".join(f"{k}={v}" for k, v in sorted(design_rules.items())))

    write_text_atomic(pro, json.dumps(doc, indent=2) + "\n")

    log(f"  {class_name}.track_width {old_width} -> {width} mm")
    log(f"  stripped {stripped} old {class_name} pattern(s)")
    log(f"  pinned to {class_name}: {', '.join(pinned)}")
    if others:
        log(f"  left as they are, not ours: {', '.join(others)}")

    emit(
        "apply_netclasses",
        project=str(pro),
        netclass=class_name,
        track_width_mm=float(width),
        previous_track_width_mm=old_width,
        patterns_declared=patterns,
        nets_pinned=pinned,
        patterns_stripped=stripped,
        other_classes=others,
        design_rules=design_rules,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
