#!/usr/bin/env python3
"""Tests for the DRC/ERC acceptance ledger (drc_sample.py), and for what the
project may not tell KiCad to leave out.

    python3 scripts/build/test_ledger.py     (no KiCad needed)
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drc_sample as d  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def v(kind: str, *descs: str) -> dict:
    return d.normalise({"type": kind, "severity": "error",
                        "items": [{"description": x} for x in descs]}, "violations")


def accepts(*entries: dict):
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return d.load_accepts({"drc": {"accept": list(entries)}}, "drc"), None
    except SystemExit:
        return None, err.getvalue()


COURT = v("courtyards_overlap", "Footprint H1", "Footprint J13")
VIA_EDGE = v("clearance", "Via [GND] on F.Cu - B.Cu", "Board edge")
TRACKS = v("clearance", "Track [SDA] on F.Cu, length 3 mm", "Track [SCL] on F.Cu, length 2 mm")


def main() -> int:
    acc, err = accepts({"kind": "clearance", "refs": [], "reason": "edge via"})
    check("an entry with no refs, nets or items is refused", acc is None and "ANY clearance" in err, str(acc))
    acc, err = accepts({"kind": "clearance", "reason": ""})
    check("an entry with no reason is refused", acc is None)
    acc, err = accepts({"kind": "courtyards_overlap", "refs": ["H1", "J13"], "count": 0, "reason": "r"})
    check("count = 0 is refused", acc is None and "count" in err, str(acc))
    acc, err = accepts({"kind": "courtyards_overlap", "refs": ["H1", "J13"], "count": -1, "reason": "r"})
    check("negative count is refused", acc is None and "count" in err, str(acc))

    acc, _ = accepts({"kind": "courtyards_overlap", "refs": ["H1", "J13"], "reason": "UNO fixture"})
    a, bad, used = d.apply_accepts([COURT, TRACKS], acc)
    check("exact refs accept their violation only", len(a) == 1 and bad == [TRACKS] and used == [1])

    acc, _ = accepts({"kind": "clearance", "refs": [], "nets": ["GND"],
                      "items": ["Board edge"], "reason": "stitching via at the edge"})
    a, bad, used = d.apply_accepts([VIA_EDGE, TRACKS], acc)
    check("a no-refs entry pinned by nets+items takes only its own violation",
          len(a) == 1 and bad == [TRACKS], f"{len(a)} accepted, {len(bad)} left")
    a, bad, used = d.apply_accepts([TRACKS], acc)
    check("...and does not absorb a different one once its own is fixed",
          bad == [TRACKS] and used == [0])
    check("...which then reports the entry stale",
          any("stale" in p for p in d.ledger_problems(acc, used, "drc")))

    acc, _ = accepts({"kind": "courtyards_overlap", "refs": ["H1", "J13"], "count": 4, "reason": "r"})
    _a, _bad, used = d.apply_accepts([COURT], acc)
    probs = d.ledger_problems(acc, used, "drc")
    check("count = 4 with one match is reported over-counted",
          len(probs) == 1 and "over-counted" in probs[0], str(probs))
    _a, _bad, used = d.apply_accepts([COURT] * 4, acc)
    check("count = 4 with four matches is clean", d.ledger_problems(acc, used, "drc") == [])
    _a, bad, used = d.apply_accepts([COURT] * 5, acc)
    check("a fifth is a new finding", len(bad) == 1)

    # ---- Ignore in the project ----
    with tempfile.TemporaryDirectory() as td:
        pro = Path(td) / "b.kicad_pro"
        check("no project file: nothing is switched off", d.ignored(pro, "erc") == set())
        pro.write_text(json.dumps({
            "board": {"design_settings": {"rule_severities": {
                "clearance": "ignore", "track_width": "warning", "silk_overlap": "ignore",
                "missing_courtyard": "ignore"}}},
            "erc": {"rule_severities": {"pin_not_driven": "ignore"}}}))
        off = d.ignored(pro, "board", "design_settings")
        check("DRC and ERC each have their own list", d.ignored(pro, "erc") == {"pin_not_driven"}
              and off == {"clearance", "silk_overlap", "missing_courtyard"}, str(off))
        bad, notes = d.hushed(off, "b.kicad_pro", "drc", d.ERRORS, d.NOT_LOOKED_FOR, False)
        check("an error that is ignored fails, a warning that is ignored is said",
              len(bad) == 1 and "clearance" in bad[0] and "silk" not in bad[0]
              and len(notes) == 1 and "silk_overlap" in notes[0], f"{bad} {notes}")
        bad, notes = d.hushed(off, "b.kicad_pro", "drc", d.ERRORS, d.NOT_LOOKED_FOR, True)
        check("where warnings are gated, that fails too", not notes and "clearance, silk_overlap" in bad[0],
              f"{bad} {notes}")
        check("what KiCad leaves out by itself is nobody's doing",
              d.hushed({"missing_courtyard"}, "b", "drc", d.ERRORS, d.NOT_LOOKED_FOR, True) == ([], []))

    # The example board's own ledger must still load under the stricter rule.
    import tomllib
    cfg = tomllib.loads((Path(__file__).resolve().parents[2]
                         / "examples/unoq-power-shield/board.toml").read_text(encoding="utf-8"))
    for table in ("drc", "erc"):
        try:
            with contextlib.redirect_stderr(io.StringIO()) as e:
                n = len(d.load_accepts(cfg, table))
            check(f"example [[{table}.accept]] loads ({n} entries)", True)
        except SystemExit:
            check(f"example [[{table}.accept]] loads", False, e.getvalue())

    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
