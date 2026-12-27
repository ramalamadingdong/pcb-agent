#!/usr/bin/env python3
"""Sample DRC N times and GATE on it. A violation nobody explained fails.

Two things this pass exists to stop:

* **Counting one DRC run.** KiCad's DRC is not deterministic, so a single run
  can miss a violation that the next run reports. It runs N times (default
  5), and a violation seen in ANY run counts. The kinds that appear in some
  runs but not all are reported by name, never averaged away.
* **Reporting without failing.** `route.py` used to print the violations and
  exit 0, so a board with unexplained DRC errors still built green. That is
  swapping a measurement for an assumption, which CLAUDE.md forbids. This
  pass exits non-zero on:
    - any error not in the ledger (``[[drc.accept]]``). What KiCad ships as
      an error is one here whatever severity the project gives it,
    - holes drilled into each other, which KiCad ships as a warning,
    - any unconnected item, in any run,
    - any schematic-parity issue about connectivity (``GATED_PARITY``: the
      board's nets disagree with the schematic, which level 0 proved equal
      to netlist.csv). KiCad ships these as warnings too,
    - any EXCLUSION set in the KiCad GUI (an exclusion is an acceptance
      stored where no reviewer reads it; move it into the ledger with a
      reason),
    - any of those kinds set to Ignore, in the project or by a rule of the
      board's own ``.kicad_dru``. DRC then does not look, so its report says
      nothing about it: a gap of a third of the rule passed that way,
    - a setting that takes one of them away without that word: courtyards
      that may overlap, pads that may hang on one spoke, mask openings that
      may run together. A footprint may allow the last for itself. Where two
      of its pads get paste, DRC is asked without that tick,
    - a rule in the ``.kicad_dru`` that sets how large the openings in mask and
      stencil are. The gerbers follow it and no report shows it,
    - a ``.kicad_dru`` that KiCad did not read. One slip in it, a length
      without its unit, and KiCad works with none of its rules and does not
      say so. The copy that is checked gets one rule more, which one part
      breaks: DRC has to report that,
    - any ledger entry that matched nothing (a stale acceptance is a check
      that succeeds forever),
    - warnings, only when ``gate_warnings = true``. They are always sampled
      and always reported.

board.toml
----------
::

    [drc]
    runs          = 5        # optional, default 5 (--runs overrides)
    gate_warnings = false    # optional

    [[drc.accept]]
    kind   = "copper_edge_clearance"   # the DRC `type`, required
    refs   = ["J4"]          # EXACT set of refdes named in the violation's
                             # items (may be [] for a via or board text)
    nets   = ["GND"]         # optional: these nets must all appear
    items  = ["Via [GND]"]   # optional: text each of which must appear in
                             # one of the violation's item descriptions.
                             # An entry with no refs needs nets or items:
                             # bare, it would accept ANY violation of its
                             # kind that names no footprint
    count  = 4               # optional, default 1: how many violations this
                             # entry may absorb PER RUN. A fifth J4 pad
                             # starting to violate is a new finding, not
                             # more of the old one. An entry that
                             # matches FEWER than its count fails too
    reason = "..."           # required. The written reason IS the point

``Direct``-tagged parts (direct_connect.py) sit pad-on-pad against a pin on
their net by design, and DRC reports each pair as ``courtyards_overlap``. A
``courtyards_overlap`` between a tagged part and one of ITS OWN candidate
targets from netlist.csv is accepted without a ledger entry and printed as
``accepted (Direct)``. An overlap with any other part is still a finding.

Refs are read from the item descriptions KiCad writes (``Footprint C8``,
``Pad 2 [GND] of J4 on F.Cu``, ``PTH pad 10 [SCL_3V3] of J13``). Nets are
read from the bracketed names in the same text.

Zones
-----
DRC refills stale zones with its own filler, which invents thermal-relief
errors that are not on the board. So zones are filled first with
pcbnew.ZONE_FILLER. ``route.py`` does that on the real board, which it is
rewriting anyway. As a checker (``make check``) this pass writes nothing:
it fills and checks a COPY in a temp directory, together with the
.kicad_pro that holds the rules and the .kicad_sch that parity reads.

Environment: KICAD_CLI (default ``kicad-cli``). --netlist is read for its
``Direct`` column.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _lib  # noqa: E402
import _rules  # noqa: E402
from _lib import kicad_cli  # noqa: E402

PASS = "drc_sample"
DEFAULT_RUNS = 5

# Parity kinds that mean the board's CONNECTIVITY disagrees with the
# schematic. KiCad 10 ships all three at severity "warning", so gating on
# severity alone would pass a board whose pad nets contradict netlist.csv.
# Other parity kinds follow their severity: `extra_footprint` is every
# mounting hole and fiducial the build adds, and `footprint_symbol_mismatch`
# is a library-nickname difference, not a wiring one.
GATED_PARITY = {"net_conflict", "missing_footprint", "duplicate_footprints"}
# Holes too near each other, or in one place. The second hit tears the plating
# out of the first hole or breaks the bit. KiCad ships both as warnings.
GATED_HOLES = {"hole_to_hole", "holes_co_located"}
# What KiCad ships as an error, and what it does not look for unless asked.
# test_gates.py holds both against the KiCad in the container.
ERRORS = frozenset("""
    annular_width clearance copper_edge_clearance courtyards_overlap creepage
    diff_pair_gap_out_of_range diff_pair_uncoupled_length_too_long drill_out_of_range footprint
    hole_clearance invalid_outline item_on_disabled_layer items_not_allowed length_out_of_range
    malformed_courtyard microvia_drill_out_of_range npth_inside_courtyard pth_inside_courtyard
    shorting_items skew_out_of_range solder_mask_bridge starved_thermal text_on_edge_cuts
    through_hole_pad_without_hole too_many_vias track_angle track_on_post_machined_layer
    track_segment_length track_width tracks_crossing unconnected_items unresolved_variable
    zones_intersect""".split())
NOT_LOOKED_FOR = frozenset("""
    footprint_filters_mismatch footprint_type_mismatch missing_courtyard track_not_centered_on_via
    tuning_profile_track_geometries""".split())

REF_RE = re.compile(r"\b(?:Footprint|Symbol|of)\s+([A-Za-z]+[0-9]+[A-Za-z0-9_]*)\b")
NET_RE = re.compile(r"\[([^\]]+)\]")
WITNESS = "pcb-agent: these rules were read"        # the rule that has to fire
LEAST_SPOKES = 2                                    # KiCad's own min_resolved_spokes


def log(*a) -> None:
    print(*a, file=sys.stderr)


# ---- reading a report -------------------------------------------------------

def refs_of(items: list[dict]) -> frozenset[str]:
    return frozenset(r for it in items for r in REF_RE.findall(it.get("description", "")))


def nets_of(items: list[dict]) -> frozenset[str]:
    return frozenset(n for it in items for n in NET_RE.findall(it.get("description", "")))


def normalise(v: dict, source: str) -> dict:
    items = v.get("items", [])
    return {
        "kind": v.get("type", "?"),
        # KiCad keeps the severity of what somebody excluded, and says so beside it
        "severity": "exclusion" if v.get("excluded") else v.get("severity", "?"),
        "source": source,                       # violations / parity
        "refs": refs_of(items),
        "nets": nets_of(items),
        "items": tuple(it.get("description", "") for it in items),
    }


def identity(v: dict) -> tuple:
    """Stable across runs: what the violation is about, not where DRC put its marker."""
    return (v["source"], v["kind"], v["severity"], v["items"])


# ---- what KiCad was told not to look for ---------------------------------------

def settings(project: Path, *section: str) -> dict:
    """One section of a .kicad_pro, {} when it has none."""
    if not project.exists():
        return {}
    try:
        node = json.loads(project.read_text(encoding="utf-8"))
        for key in section:
            node = node.get(key) or {}
        return dict(node)
    except (ValueError, TypeError, AttributeError) as exc:
        _lib.fail(f"{project} cannot be read: {exc}")


def ignored(project: Path, *section: str) -> set[str]:
    """The kinds a .kicad_pro sets to Ignore, in this section of it."""
    return {k for k, v in settings(project, *section, "rule_severities").items() if v == "ignore"}


def own_rules(board: Path) -> list[dict]:
    """The rules in the .kicad_dru beside this board (_rules.own_rules)."""
    path = board.with_suffix(".kicad_dru")
    if not path.exists():
        return []
    try:
        return _rules.own_rules(path.read_text(encoding="utf-8"))
    except (ValueError, IndexError) as exc:
        _lib.fail(f"{path} cannot be read: {exc}")


def hushed(off: set[str], where: str, table: str, must: frozenset | set,
           by_choice: frozenset | set, all_kinds: bool) -> tuple[list[str], list[str]]:
    """(FAIL lines, notes) for the kinds that were set to Ignore."""
    gone = off - by_choice if all_kinds else off & must
    rest = off - by_choice - gone
    fails = [f"{where} sets {', '.join(sorted(gone))} to Ignore. KiCad does not look for it then, and "
             f"its report cannot say so. Set it back under Violation Severity, and put what "
             f"you mean to keep in [[{table}.accept]] with a reason"] if gone else []
    notes = [f"{where} sets {', '.join(sorted(rest))} to Ignore, so no such warning is listed "
             f"here"] if rest else []
    return fails, notes


# "Allow bridged solder mask apertures", as a footprint has it.
TICK = re.compile(r"\(attr\b[^()]*\ballow_soldermask_bridges\b")


def let_through(own: list[dict], dru: str, spokes: object, pro: str, bridges: bool, pcb: str) -> list[str]:
    """What takes an error away without the word Ignore, as FAIL lines.

    `own` are the rules of the board's `.kicad_dru`, `spokes` is the project's
    min_resolved_spokes, `bridges` the board's own setting for mask openings
    that run into each other. The rest are the names of the three files."""
    out = []
    for r in own:
        gap = r["min"].get("courtyard_clearance", 0.0)
        if gap is None or gap < 0:
            out.append(f"{dru}: rule {r['name']} lets parts stand on each other (a courtyard_clearance under 0, "
                       f"or one that is not a plain number with its unit)")
    for where, n in [(pro, spokes), *((f"{dru}: rule {r['name']}", r["min"].get("min_resolved_spokes"))
                                      for r in own)]:
        if n is not None and float(n) < LEAST_SPOKES:
            out.append(f"{where} lets a pad hang on {float(n):g} spoke(s) of its pour (min_resolved_spokes, "
                       f"which KiCad has at {LEAST_SPOKES})")
    if bridges:
        out.append(f"{pcb} lets mask openings of one part run into each other (Board Setup, Solder Mask/Paste)")
    return [f"{line}. DRC says nothing about it then. Set it back, and put what you mean to keep in "
            f"[[drc.accept]] with a reason" for line in out]


# ---- the ledger --------------------------------------------------------------

def load_accepts(cfg: dict, table: str) -> list[dict]:
    out = []
    for i, a in enumerate((cfg.get(table) or {}).get("accept") or []):
        where = f"[[{table}.accept]] #{i + 1}"
        if not a.get("kind"):
            _lib.fail(f"{where}: no kind")
        if not str(a.get("reason") or "").strip():
            _lib.fail(f"{where} ({a['kind']}): no reason. An acceptance without "
                      f"a written reason is a waved-off warning")
        if not (a.get("refs") or a.get("nets") or a.get("items")):
            # No refs matches every violation that names no footprint: any
            # track, via, zone or board text, anywhere. With no nets or item
            # text either, the entry is a wildcard for its whole kind.
            _lib.fail(f"{where} ({a['kind']}): no refs, nets or items. That accepts "
                      f"ANY {a['kind']} that names no footprint. Say which one: "
                      f"`nets = [...]` and/or `items = [\"text from the violation\"]`")
        count = int(a.get("count", 1))
        if count < 1:
            _lib.fail(f"{where} ({a['kind']}): count must be >= 1, got {count}")
        out.append({
            "kind": str(a["kind"]),
            "refs": frozenset(str(r) for r in (a.get("refs") or [])),
            "nets": frozenset(str(n) for n in (a.get("nets") or [])),
            "items": tuple(str(t) for t in (a.get("items") or [])),
            "count": count,
            "reason": str(a["reason"]).strip(),
        })
    return out


def direct_pairs(netlist: str | Path | None, cfg: dict) -> set[frozenset]:
    """{tagged ref, candidate target ref} for every Direct-tagged netlist row."""
    if not netlist or not Path(netlist).exists():
        return set()
    from direct_connect import load_tags
    return {frozenset((t.ref, r)) for t in load_tags(Path(netlist), cfg)
            for r, _p in t.candidates}


def apply_accepts(run: list[dict], accepts: list[dict]) -> tuple[list, list, list[int]]:
    """Split one run into (accepted, unaccepted) and count matches per entry."""
    used = [0] * len(accepts)
    accepted, unaccepted = [], []
    for v in run:
        hit = None
        for i, a in enumerate(accepts):
            if (a["kind"] == v["kind"] and a["refs"] == v["refs"]
                    and a["nets"] <= v["nets"] and used[i] < a["count"]
                    and all(any(t in d for d in v["items"]) for t in a.get("items", ()))):
                hit = i
                break
        if hit is None:
            unaccepted.append(v)
        else:
            used[hit] += 1
            accepted.append((hit, v))
    return accepted, unaccepted, used


def ledger_problems(accepts: list[dict], matched: list[int], table: str) -> list[str]:
    """Entries that claim more than the board shows, as FAIL lines.

    Matching nothing is stale. Matching fewer than `count` is stale in part:
    `count = 4` with one real violation leaves three free slots for the next
    three violations of that shape to disappear into.
    """
    out = []
    for a, n in zip(accepts, matched):
        where = f"[[{table}.accept]] {a['kind']} refs={sorted(a['refs'])}"
        if n == 0:
            out.append(f"stale {where}: matched nothing. Remove it, or it hides "
                       f"the next real violation of that shape")
        elif n < a["count"]:
            out.append(f"over-counted {where}: count = {a['count']} but at most {n} "
                       f"matched. Set count = {n}, or the spare slots accept new "
                       f"violations unseen")
    return out


# ---- running DRC -------------------------------------------------------------

def fill_zones(board: Path) -> None:
    """Fill with the real filler and save. Callers own the file they pass in."""
    import pcbnew
    b = pcbnew.LoadBoard(str(board))
    if b is None:
        _lib.fail(f"pcbnew could not load {board} (KiCad major mismatch?)")
    pcbnew.ZONE_FILLER(b).Fill(b.Zones())
    pcbnew.SaveBoard(str(board), b)
    _lib.assert_net_table(board)


def without_ticks(board: Path) -> list[str]:
    """Take KiCad's TICK out of the footprints of this copy that get paste on two
    pads or more, and say which. With it DRC does not report that one opening
    covers pads of two nets, and paste under it runs from one to the other. The
    footprints that KiCad ships with it have no such paste: jumpers that are
    closed with a drop of solder, card edges, metal mounts."""
    import pcbnew
    b = pcbnew.LoadBoard(str(board))
    refs = []
    for fp in b.GetFootprints():
        pasted = [{p.GetNumber() for p in fp.Pads() if p.IsOnLayer(side)} for side in (pcbnew.F_Paste, pcbnew.B_Paste)]
        if fp.AllowSolderMaskBridges() and max(map(len, pasted)) > 1:
            fp.SetAllowSolderMaskBridges(False)
            refs.append(fp.GetReference())
    if refs:
        pcbnew.SaveBoard(str(board), b)
    return sorted(refs)


def add_witness(board: Path) -> None:
    """A rule more at the end of the .kicad_dru of this copy, which one part breaks."""
    ref = re.search(r'\(property "Reference" "([A-Za-z]+[0-9]+\w*)"', board.read_text(encoding="utf-8"))
    if not ref:
        _lib.fail(f"{board.name}: no part on it, so nothing shows whether KiCad reads its .kicad_dru")
    dru = board.with_suffix(".kicad_dru")
    dru.write_text(dru.read_text(encoding="utf-8")
                   + f'\n(rule "{WITNESS}" (severity error)\n'
                     f" (condition \"A.Type == 'Footprint' && A.Reference == '{ref[1]}'\")\n"
                     f" (constraint assertion \"A.Type == 'Track'\"))\n", encoding="utf-8")


def run_drc(cli: list[str], board: Path, out: Path, parity: bool) -> dict:
    cmd = [*cli, "pcb", "drc", "--format", "json", "--severity-all"]
    if parity:
        cmd.append("--schematic-parity")
    proc = subprocess.run([*cmd, "-o", str(out), str(board)],
                          capture_output=True, text=True)
    if not out.exists():
        _lib.fail(f"kicad-cli pcb drc wrote no report ({proc.returncode}): "
                  f"{(proc.stderr or proc.stdout)[:400]}")
    rep = json.loads(out.read_text(encoding="utf-8"))
    out.unlink(missing_ok=True)
    # A report without a section is not a report of zero findings in it.
    need = ["violations", "unconnected_items"] + (["schematic_parity"] if parity else [])
    absent = [k for k in need if k not in rep]
    if absent:
        _lib.fail(f"kicad-cli pcb drc report has no {', '.join(absent)} section "
                  f"(exit {proc.returncode}): {(proc.stderr or proc.stdout)[:400]}")
    found = [normalise(v, "violations") for v in rep["violations"] if WITNESS not in v.get("description", "")]
    found += [normalise(v, "parity") for v in rep.get("schematic_parity", [])]
    return {
        "found": found,
        # Only a rule of the board's own can assert anything
        "own_rules": any(v.get("type") == "assertion_failure" for v in rep["violations"]),
        "unconnected": [tuple(i.get("description", "") for i in u.get("items", []))
                        for u in rep.get("unconnected_items", [])],
    }


def stage_copy(board: Path, tmp: Path) -> Path:
    """Copy the board and what DRC reads beside it (rules, parity, local libs) into tmp."""
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru", ".kicad_sch"):
        src = board.with_suffix(suffix)
        if src.exists():
            shutil.copy2(src, tmp / src.name)
    for name in ("fp-lib-table", "sym-lib-table"):
        if (board.parent / name).exists():
            shutil.copy2(board.parent / name, tmp / name)
    # Symlink local project libraries and sub-sheets so ${KIPRJMOD} resolves in tmp.
    for item in board.parent.iterdir():
        dst = tmp / item.name
        if dst.exists():
            continue
        if item.suffix in (".kicad_sym", ".kicad_sch") or item.suffix == ".pretty":
            try:
                dst.symlink_to(item.resolve())
            except OSError:
                if item.is_dir():
                    shutil.copytree(item, dst)
                else:
                    shutil.copy2(item, dst)
    return tmp / board.name


def sample(board: Path, cfg: dict, runs: int, *, fill: str,
           netlist: str | Path | None = None) -> tuple[dict, bool]:
    """Run DRC `runs` times and judge it against the ledger.

    fill: "inplace" fills `board` itself first, "copy" fills and checks a temp
    copy (the board is not written), "none" trusts that the caller filled. A
    board with rules of its own (add_witness), or with a footprint that keeps
    DRC quiet (without_ticks), is always checked as a copy.
    """
    cli = kicad_cli()
    accepts = load_accepts(cfg, "drc")
    direct = direct_pairs(netlist, cfg)
    gate_warnings = bool((cfg.get("drc") or {}).get("gate_warnings", False))
    # Parity is a gate, so not being able to run it is a failure, not a
    # line on stderr. A board with no schematic says so: [drc] parity = false.
    want_parity = bool((cfg.get("drc") or {}).get("parity", True))
    parity = want_parity and board.with_suffix(".kicad_sch").exists()
    parity_missing = want_parity and not parity
    if not want_parity:
        log("[drc] parity = false: schematic parity NOT checked")
    must = ERRORS | GATED_HOLES | (GATED_PARITY if want_parity else set())
    pro = board.with_suffix(".kicad_pro")
    quiet, notes = hushed(ignored(pro, "board", "design_settings"), pro.name, "drc", must,
                          NOT_LOOKED_FOR, gate_warnings)
    own = own_rules(board)
    off, more = ([r["name"] for r in own if r["ignore"] is want] for want in (True, False))
    has_own = board.with_suffix(".kicad_dru").exists()
    dru = board.with_suffix(".kicad_dru").name
    if off:
        quiet.append(f"{dru}: rule(s) {', '.join(off)} have severity ignore, which switches a check "
                     f"off where they apply. Take that out, and put what you mean to keep in "
                     f"[[drc.accept]] with a reason")
    quiet += [f"{dru}: rule {r['name']} sets {', '.join(r['openings'])}, how large the openings in the solder mask or "
              f"the stencil are. The gerbers follow it, and no check sees it. Take it out, and write [build] mask_margin_mm, "
              f"paste_margin_mm or paste_margin_ratio, or the margin of the footprint" for r in own if r["openings"]]
    text = board.read_text(encoding="utf-8")
    quiet += let_through(
        own, dru, settings(pro, "board", "design_settings", "rules").get("min_resolved_spokes"), pro.name,
        "(allow_soldermask_bridges_in_footprints yes)" in text, board.name)

    with tempfile.TemporaryDirectory(prefix="drc_sample.") as td:
        target = board
        if fill == "inplace":
            fill_zones(board)
        ticked = bool(TICK.search(text))
        if fill == "copy" or has_own or ticked:
            target = stage_copy(board, Path(td))
        if fill == "copy":
            fill_zones(target)
        loud = without_ticks(target) if ticked else []
        if loud:
            notes.append(f"{_lib.some(loud)}: the footprint allows its mask openings to run together, and its pads get "
                         f"paste. DRC was asked without that. What it says of them and you mean goes in [[drc.accept]]")
        if has_own:
            add_witness(target)
        results = []
        for i in range(max(1, runs)):
            r = run_drc(cli, target, Path(td) / f"drc.{i}.json", parity)
            results.append(r)
            sev = Counter(v["severity"] for v in r["found"])
            log(f"    run {i + 1}: {sev.get('error', 0)} error(s), "
                f"{sev.get('warning', 0)} warning(s), "
                f"{sev.get('exclusion', 0)} exclusion(s), "
                f"{sum(1 for v in r['found'] if v['source'] == 'parity')} parity, "
                f"{len(r['unconnected'])} unconnected")
    if has_own and not all(r["own_rules"] for r in results):
        quiet.append(f"KiCad read nothing of {dru}, and kicad-cli does not say so: one slip is enough, a "
                     f"length without its unit, a name KiCad does not know, a # behind a rule. Board Setup, "
                     f"Custom Rules, `Check rule syntax` in KiCad shows the line")
    elif more:
        notes.append(f"{dru} adds {len(more)} rule(s) of its own to KiCad's: {', '.join(more[:8])}"
                     + (" ..." if len(more) > 8 else ""))

    # ---- judge every run; anything unaccepted in ANY run is a finding --------
    unaccepted: dict[tuple, dict] = {}
    matched_max = [0] * len(accepts)
    direct_seen: set[frozenset] = set()
    for r in results:
        rest = []
        for v in r["found"]:
            if v["kind"] == "courtyards_overlap" and v["refs"] in direct:
                direct_seen.add(v["refs"])
            else:
                rest.append(v)
        _acc, bad, used = apply_accepts(rest, accepts)
        matched_max = [max(a, b) for a, b in zip(matched_max, used)]
        per_run = Counter(identity(v) for v in bad)
        for v in bad:
            k = identity(v)
            if k not in unaccepted:
                unaccepted[k] = {**v, "runs_seen": 0, "per_run": 0}
        for k, n in per_run.items():
            # DISTINCT runs: one run may report the same thing twice
            unaccepted[k]["runs_seen"] += 1
            unaccepted[k]["per_run"] = max(unaccepted[k]["per_run"], n)

    def gated(v: dict) -> bool:
        if v["kind"] in (GATED_PARITY if v["source"] == "parity" else ERRORS | GATED_HOLES):
            return True
        if v["severity"] in ("error", "exclusion"):
            return True
        return gate_warnings

    failing = [v for v in unaccepted.values() if gated(v)]
    reported = [v for v in unaccepted.values() if not gated(v)]
    stale = [a for a, n in zip(accepts, matched_max) if n == 0]
    ledger = ledger_problems(accepts, matched_max, "drc")
    unconnected = max((len(r["unconnected"]) for r in results), default=0)

    kind_sets = [{v["kind"] for v in r["found"] if v["severity"] != "warning"}
                 for r in results]
    every = set.intersection(*kind_sets) if kind_sets else set()
    any_ = set.union(*kind_sets) if kind_sets else set()
    unstable = sorted(any_ - every)

    # ---- say it --------------------------------------------------------------
    for a, n in zip(accepts, matched_max):
        if n:
            log(f"  accepted: {a['kind']} {sorted(a['refs']) or ''} x{n} -- {a['reason']}")
    for pair in sorted(direct_seen, key=sorted):
        log(f"  accepted (Direct): courtyards_overlap {'/'.join(sorted(pair))} -- "
            f"pad-on-pad by netlist.csv's Direct column")
    for v in sorted(failing, key=lambda v: (v["kind"], v["items"])):
        log(f"  FAIL  {v['severity']} {v['kind']} ({v['runs_seen']}/{len(results)} runs): "
            + " ;; ".join(v["items"]))
    by_kind: dict[tuple, list] = {}
    for v in reported:
        by_kind.setdefault((v["source"], v["kind"]), []).append(v)
    for (src, kind), vs in sorted(by_kind.items()):
        if len(vs) > 5:     # 54 parity lines bury the ones that matter
            refs = sorted({r for v in vs for r in v["refs"]})
            log(f"  warn  {src} {kind} x{len(vs)}: {', '.join(refs[:12])}"
                + (" ..." if len(refs) > 12 else ""))
            continue
        for v in sorted(vs, key=lambda v: v["items"]):
            log(f"  warn  {kind} ({v['runs_seen']}/{len(results)} runs"
                + (f", x{v['per_run']} each" if v["per_run"] > 1 else "") + "): "
                + " ;; ".join(v["items"]))
    for line in notes:
        log(f"  note  {line}")
    for line in ledger + quiet:
        log(f"  FAIL  {line}")
    if parity_missing:
        log(f"  FAIL  no {board.with_suffix('.kicad_sch').name} beside the board, so "
            f"schematic parity was not checked. Build the schematic, or set "
            f"[drc] parity = false if this board has none")
    if unconnected:
        log(f"  FAIL  {unconnected} unconnected item(s)")
        seen_unc: set[tuple] = set()
        for r in results:
            for item in r["unconnected"]:
                if item not in seen_unc:
                    seen_unc.add(item)
                    if len(seen_unc) <= 10:
                        log("        " + " ;; ".join(item))
    if unstable:
        log(f"  kinds seen in some runs but not all: {unstable}")

    ok = not (failing or ledger or quiet or unconnected or parity_missing)

    def row(v: dict) -> dict:
        return {"kind": v["kind"], "severity": v["severity"], "source": v["source"],
                "items": list(v["items"]), "runs_seen": v["runs_seen"],
                "per_run": v["per_run"]}

    report = {
        "runs": len(results),
        "ok": ok,
        "parity_checked": parity,
        "kinds_every_run": sorted(every),
        "kinds_unstable": unstable,
        "errors_per_run": [sum(1 for v in r["found"] if v["severity"] == "error")
                           for r in results],
        "warnings_per_run": [sum(1 for v in r["found"] if v["severity"] == "warning")
                             for r in results],
        "unconnected_per_run": [len(r["unconnected"]) for r in results],
        "failing": [row(v) for v in failing],
        "warnings_unaccepted": [row(v) for v in reported],
        "accepted": [{"kind": a["kind"], "refs": sorted(a["refs"]), "matched": n,
                      "reason": a["reason"]} for a, n in zip(accepts, matched_max) if n],
        "stale_accepts": [{"kind": a["kind"], "refs": sorted(a["refs"])} for a in stale],
        "ledger_problems": ledger,
        "switched_off": quiet,
        "accepted_direct": [sorted(p) for p in sorted(direct_seen, key=sorted)],
    }
    return report, ok


def main() -> int:
    ap = _lib.pass_parser(PASS)
    ap.add_argument("--runs", type=int, default=None,
                    help=f"DRC samples (default [drc] runs, else {DEFAULT_RUNS})")
    ap.add_argument("--fill", choices=("copy", "inplace", "none"), default="copy",
                    help="copy (default): fill and check a temp copy, write nothing")
    args = ap.parse_args()

    board = Path(args.board)
    if not board.exists():
        _lib.fail(f"{board}: no board")
    cfg = _lib.load_config(args.config)
    runs = args.runs or int((cfg.get("drc") or {}).get("runs", DEFAULT_RUNS))

    log(f"=== DRC x{runs} on {board} (fill: {args.fill})")
    report, ok = sample(board, cfg, runs, fill=args.fill, netlist=args.netlist)
    _lib.emit(PASS, board=str(board), **report)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
