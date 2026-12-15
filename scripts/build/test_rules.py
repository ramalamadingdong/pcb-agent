#!/usr/bin/env python3
"""Tests for the shared rule set (_rules.py), the config overrides the retry
ladder travels in (_lib), and the ladder itself (route.py).

    python3 scripts/build/test_rules.py     (no KiCad needed)
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
import _rules  # noqa: E402
import route  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def raises(cfg: dict) -> str | None:
    try:
        _rules.load(cfg)
    except _rules.RuleError as exc:
        return str(exc)
    return None


def dies(fn) -> str | None:
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            fn()
    except SystemExit:
        return err.getvalue() or "exit"
    return None


def main() -> int:
    r = _rules.load({})
    check("defaults: rule 0.15, router told rule + 10 um",
          r.clearance_mm == 0.15 and abs(r.router_clearance_mm - 0.16) < 1e-9)
    check("defaults: completion and A* sit at or above the rule",
          r.completion_clearance_mm >= r.clearance_mm and r.astar_clearance_mm >= r.clearance_mm)

    # A real case: router at 0.127, completion at 0.13. Legal -- a finisher
    # may keep MORE than the rule -- and the strip threshold is the rule.
    r = _rules.load({"route": {"clearance_mm": 0.127, "completion": {"clearance_mm": 0.13}}})
    check("completion above the rule is accepted", r.completion_clearance_mm == 0.13)
    check("completion defaults follow a changed rule",
          abs(_rules.load({"route": {"clearance_mm": 0.127}}).completion_clearance_mm - 0.137) < 1e-9)
    why = raises({"route": {"clearance_mm": 0.2, "completion": {"clearance_mm": 0.16}}})
    check("completion under the rule is refused", bool(why) and "never less" in why, str(why))
    why = raises({"route": {"clearance_mm": 0.2, "astar_clearance_mm": 0.18}})
    check("A* clearance under the rule is refused", bool(why))
    check("a non-positive rule is refused", bool(raises({"route": {"clearance_mm": 0}})))

    # via-in-pad: one policy
    r = _rules.load({"route": {"allow_via_in_pad": ["U1.9", "TP*"], "no_via_pads": ["U5.EP", "TP3"]},
                     "fanout": {"thermal_vias": [{"ref": "U4", "pad": "25"}]}})
    check("via in an ordinary pad is forbidden by default", not r.via_in_pad_allowed("R1", "1"))
    check("allow_via_in_pad Ref.Pad", r.via_in_pad_allowed("U1", "9") and not r.via_in_pad_allowed("U1", "8"))
    check("allow_via_in_pad Ref glob", r.via_in_pad_allowed("TP12", "1"))
    check("no_via_pads wins over allow", not r.via_in_pad_allowed("TP3", "1"))
    check("a [[fanout.thermal_vias]] pad is open to vias", r.via_in_pad_allowed("U4", "25"))
    r = _rules.load({"route": {"forbid_via_in_pad": False, "no_via_pads": ["U5.EP"]}})
    check("policy off: allowed, except no_via_pads",
          r.via_in_pad_allowed("R1", "1") and not r.via_in_pad_allowed("U5", "EP"))

    r = _rules.load({"route": {"small_via_size_mm": 0.45, "small_via_drill_mm": 0.2}})
    check("a small fallback via is declared, never assumed",
          r.small_via_mm == (0.45, 0.2) and _rules.load({}).small_via_mm is None)
    check("half a small via is refused", bool(raises({"route": {"small_via_size_mm": 0.45}})))
    doc: dict = {}
    _lib.sync_project_rules(doc, {"route": {"via_size_mm": 0.6, "via_drill_mm": 0.3,
                                            "small_via_size_mm": 0.45, "small_via_drill_mm": 0.2}})
    check("the project's DRC minimum follows the small via",
          doc["board"]["design_settings"]["rules"]["min_via_diameter"] == 0.45
          and doc["board"]["design_settings"]["rules"]["min_through_hole_diameter"] == 0.2)

    # the finishers ask _rules, not their own tables
    here = Path(__file__).resolve().parent
    for name in ("finish_routes.py", "post_route_fix.py", "export_dsn.py"):
        src = (here / name).read_text(encoding="utf-8")
        check(f"{name} reads the shared rule set", "_rules.load_or_fail(cfg)" in src)
        check(f"{name} takes the pad ring from _rules", "_rules.pad_ring(" in src)
    fin = (here / "finish_routes.py").read_text(encoding="utf-8")
    check("finish_routes strips against the DRC rule, not its own clearance",
          "strip_clearance_iu" in fin and "if d < mm(CLEAR):\n                hit = d" not in fin)

    # config overrides
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "board.toml"
        p.write_text('[route]\nedge_clearance_mm = 0.4\nvia_size_mm = 0.6\n', encoding="utf-8")
        os.environ.pop(_lib.OVERRIDE_ENV, None)
        check("no override: board.toml as written",
              _lib.load_config(p)["route"]["edge_clearance_mm"] == 0.4)
        os.environ[_lib.OVERRIDE_ENV] = json.dumps({"route": {"edge_clearance_mm": 0.44}})
        cfg = _lib.load_config(p)
        check("override replaces one key and keeps the table's others",
              cfg["route"]["edge_clearance_mm"] == 0.44 and cfg["route"]["via_size_mm"] == 0.6)
        os.environ[_lib.OVERRIDE_ENV] = "{not json"
        check("a malformed override fails loudly", bool(dies(lambda: _lib.load_config(p))))
        os.environ.pop(_lib.OVERRIDE_ENV, None)

    # the retry ladder
    lad = route.retry_ladder({"route": {"edge_clearance_mm": 0.4}})
    check("ladder: first rung is board.toml as written", lad[0] == {})
    check("ladder: default is four attempts, each a wider edge margin",
          [x.get("edge_clearance_mm") for x in lad] == [None, 0.42, 0.44, 0.46], str(lad))
    check("ladder: no edge margin declared -> one attempt",
          route.retry_ladder({"route": {}}) == [{}])
    check("ladder: attempts = 1 switches it off",
          route.retry_ladder({"route": {"edge_clearance_mm": 0.4, "retry": {"attempts": 1}}}) == [{}])
    lad = route.retry_ladder({"route": {"edge_clearance_mm": 0.4,
                                        "retry": {"edge_clearance_mm": [0.4, 0.45, 0.5]}}})
    check("ladder: explicit rungs", [x.get("edge_clearance_mm") for x in lad] == [None, 0.45, 0.5])
    check("ladder: a rung that relaxes the rule is refused",
          bool(dies(lambda: route.retry_ladder(
              {"route": {"edge_clearance_mm": 0.4, "retry": {"edge_clearance_mm": [0.3]}}}))))

    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
