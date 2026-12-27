#!/usr/bin/env python3
"""Level 1: ERC, run by the pipeline instead of by hand, and gated.

Before this pass, ERC existed only as a committed `erc_report.json` someone
had produced by hand, and nothing re-ran it after a netlist edit. It runs as
part of `make check` now:

    kicad-cli sch erc --format json --severity-all

and exits non-zero on any error (or GUI exclusion) that is not in the ledger,
on any ledger entry that matched nothing, and on an error the project sets to
Ignore, which KiCad then does not look for. What KiCad ships as an error is
one here whatever severity the project gives it, and so are two kinds of pin
that must not meet, whatever the project's Pin Conflicts Map says of them.
Warnings are always reported and gated only with ``gate_warnings = true``. Same
ledger rules as DRC (drc_sample.py)::

    [erc]
    gate_warnings = false

    [[erc.accept]]
    kind   = "pin_not_driven"
    refs   = ["U3"]        # exact set of refdes the violation names
    count  = 1             # per-report, default 1
    reason = "..."         # required

ERC is deterministic, so one run. It reads the schematic (--schematic),
which generate_schematic.py wrote and verified against netlist.csv.

Environment: KICAD_CLI (default ``kicad-cli``). --netlist is accepted for
contract uniformity and unused.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
from drc_sample import (  # noqa: E402
    apply_accepts, hushed, ignored, ledger_problems, load_accepts, normalise, settings)

PASS = "erc_check"
# What KiCad ships as an error, and what it does not look for unless asked.
ERRORS = frozenset("""
    bus_definition_conflict bus_entry_needed bus_label_syntax bus_to_bus_conflict
    bus_to_net_conflict conflicting_netclasses different_unit_footprint different_unit_net
    duplicate_reference duplicate_sheet_names extra_units hier_label_mismatch label_dangling
    missing_power_pin overlapping_rule_areas pin_not_connected pin_not_driven power_pin_not_driven
    unannotated undefined_netclass unit_value_mismatch unresolved_variable wire_dangling""".split())
NOT_LOOKED_FOR = frozenset(
    "footprint_filter four_way_junction simulation_model_issue single_global_label".split())
# What KiCad says when a pin of one kind meets one of another: 0 nothing, 1 a
# warning, 2 an error. test_front.py holds it against the KiCad in the container.
PINS = ("input", "output", "bidirectional", "tri-state", "passive", "free", "unspecified",
        "power input", "power output", "open collector", "open emitter", "unconnected")
PIN_MAP = ("000000100002", "020100102222", "000000101012", "010000112112", "000000100002", "000000000002",
           "111110111112", "000100100002", "021200102222", "020100102002", "021100102002", "222222222222")


def log(*a) -> None:
    print(*a, file=sys.stderr)


def softened(pin_map: list | None, shipped: str) -> list[str]:
    """The pairs of pins that KiCad gives this mark and the project's map a lower
    one. What KiCad cannot use of a map, it leaves as it ships."""
    if not isinstance(pin_map, list) or len(pin_map) != len(PINS):
        return []
    return sorted({" + ".join((PINS[min(i, k)], PINS[max(i, k)]))
                   for i, row in enumerate(pin_map) if isinstance(row, list) and len(row) == len(PINS)
                   for k, mark in enumerate(row)
                   if PIN_MAP[i][k] == shipped and type(mark) is int and 0 <= mark < int(shipped)})


def main() -> int:
    ap = _lib.pass_parser(PASS, board=False, schematic=True)
    args = ap.parse_args()
    sch = Path(args.schematic)
    if not sch.exists():
        _lib.fail(f"{sch}: no schematic -- run the build first")
    cfg = _lib.load_config(args.config)
    accepts = load_accepts(cfg, "erc")
    gate_warnings = bool((cfg.get("erc") or {}).get("gate_warnings", False))

    with tempfile.TemporaryDirectory(prefix="erc_check.") as td:
        out = Path(td) / "erc.json"
        proc = subprocess.run(
            [*_lib.kicad_cli(), "sch", "erc", "--format", "json", "--severity-all",
             "-o", str(out), str(sch)],
            capture_output=True, text=True)
        if not out.exists():
            _lib.fail(f"kicad-cli sch erc wrote no report ({proc.returncode}): "
                      f"{(proc.stderr or proc.stdout)[:400]}")
        rep = json.loads(out.read_text(encoding="utf-8"))
        if "sheets" not in rep:
            _lib.fail(f"kicad-cli sch erc report has no 'sheets' section "
                      f"(exit {proc.returncode}): {(proc.stderr or proc.stdout)[:400]}")

    found = [normalise(v, "erc") for s in rep.get("sheets", [])
             for v in s.get("violations", [])]
    accepted, unaccepted, used = apply_accepts(found, accepts)

    # `pin_to_pin` is one severity for two findings: Ignore on the warning also
    # hides two outputs that drive one net.
    pro = sch.with_suffix(".kicad_pro")
    quiet, notes = hushed(ignored(pro, "erc"), pro.name, "erc", ERRORS | {"pin_to_pin"},
                          NOT_LOOKED_FOR, gate_warnings)
    # Its map of which pins may meet is a third way, and per pair of kinds.
    pin_map = settings(pro, "erc").get("pin_map")
    for pairs, what, to in ((softened(pin_map, "2"), "an error", quiet),
                            (softened(pin_map, "1"), "a warning", quiet if gate_warnings else notes)):
        if pairs:
            to.append(f"{pro.name} lets pins meet that KiCad calls {what}: {', '.join(pairs[:6])}"
                      + (f" and {len(pairs) - 6} more" if len(pairs) > 6 else "") + ". Set them back (Schematic "
                      "Setup, Pin Conflicts Map), and put what you mean to keep in [[erc.accept]] with a reason")

    def gated(v: dict) -> bool:
        return v["severity"] in ("error", "exclusion") or v["kind"] in ERRORS or gate_warnings

    failing = [v for v in unaccepted if gated(v)]
    reported = [v for v in unaccepted if not gated(v)]
    stale = [a for a, n in zip(accepts, used) if n == 0]
    ledger = ledger_problems(accepts, used, "erc") + quiet
    sev = Counter(v["severity"] for v in found)
    log(f"=== ERC {sch}: {sev.get('error', 0)} error(s), "
        f"{sev.get('warning', 0)} warning(s), {sev.get('exclusion', 0)} exclusion(s)")

    for a, n in zip(accepts, used):
        if n:
            log(f"  accepted: {a['kind']} {sorted(a['refs'])} x{n} -- {a['reason']}")
    for v in failing:
        log(f"  FAIL  {v['severity']} {v['kind']}: " + " ;; ".join(v["items"]))
    for line in ledger:
        log(f"  FAIL  {line}")
    for kind, n in sorted(Counter(v["kind"] for v in reported).items()):
        refs = sorted({r for v in reported if v["kind"] == kind for r in v["refs"]})
        log(f"  warn  {kind} x{n}" + (f": {', '.join(refs[:12])}" if refs else "")
            + (" ..." if len(refs) > 12 else ""))
    for line in notes:
        log(f"  note  {line}")
    if not failing and not ledger:
        log("  PASS  no unaccepted ERC errors")

    ok = not failing and not ledger
    _lib.emit(
        PASS,
        schematic=str(sch),
        ok=ok,
        kicad_version=rep.get("kicad_version"),
        errors=sev.get("error", 0),
        warnings=sev.get("warning", 0),
        exclusions=sev.get("exclusion", 0),
        failing=[{"kind": v["kind"], "severity": v["severity"], "items": list(v["items"])}
                 for v in failing],
        warnings_by_kind=dict(Counter(v["kind"] for v in reported)),
        accepted=[{"kind": a["kind"], "refs": sorted(a["refs"]), "matched": n,
                   "reason": a["reason"]} for a, n in zip(accepts, used) if n],
        stale_accepts=[{"kind": a["kind"], "refs": sorted(a["refs"])} for a in stale],
        ledger_problems=ledger,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
