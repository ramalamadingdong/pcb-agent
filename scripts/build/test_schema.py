#!/usr/bin/env python3
"""board.toml held to the list of settings that exist (_schema.py).

    python3 scripts/build/test_schema.py

No KiCad. A name nothing reads used to be ignored, so one wrong letter switched
a rule off and every gate stayed green. These tests keep the list and the code
together: a default written in two places, a setting documented under the wrong
table, a new setting nobody added to the list.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import _inputs  # noqa: E402
import _schema  # noqa: E402
import validate_gerbers as vg  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: object = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def said(text: str) -> str:
    return "\n".join(_schema.check(tomllib.loads(text)))


def slips() -> None:
    """(board.toml, what the message has to name)."""
    cases = {
        "a table with a letter missing": ('[[keepout]]\nname = "a"\n', "[[keepouts]]"),
        "a table in the singular": ("[layer]\nplanes = []\n", "[layers]"),
        "a child table under a slip": ("[net.power]\nmin_width_mm = 0.3\n", "[nets]"),
        "a key from another tool": ('[[floorplan.place]]\nref = "U1"\nx = 1\ny = 2\nrot = 90\n',
                                    "'rotation'"),
        "a key cut short": ("[nets.power]\nmin_width = 0.3\n", "'min_width_mm'"),
        "a key in the wrong table": ("[build]\nwidth_mm = 9\nheight_mm = 9\npasses = 5\n", "[route]"),
        "a table's name used as a key": ("[route]\nkeepouts = 1\n", "a table of its own"),
        "a child table written at the top": ('[[target]]\nref = "U1"\n', "[[fanout.target]]"),
        "single brackets for a list": ('[keepouts]\nname = "a"\n', "double brackets"),
        "double brackets for a table": ("[[route]]\npasses = 5\n", "single brackets"),
        "a setting above the first table": ("width_mm = 50\n", "above the first table"),
        "a word where a list belongs": ('[route]\nno_via_pads = "U5.9"\n', "square brackets"),
        "text where a number belongs": ('[route]\nclearance_mm = "0.15"\n', "a number of mm"),
        "a negative size": ("[route]\ntrack_width_mm = -0.2\n", "0 or more"),
        "a number that is true": ("[route]\npasses = true\n", "whole number"),
        "a side that does not exist": (
            '[[floorplan.place]]\nref = "U1"\nx = 1\ny = 2\nside = "under"\n', '"bottom"'),
        "a missing setting": ('[[zones.pour]]\nnet = "GND"\nlayer = "In1_Cu"\nclearance_mm = 0.2\n',
                              "min_thickness_mm is missing"),
        "an exception without its reason": ('[[lands.accept]]\nref = "U3"\n', "reason is missing"),
        "an exception with an empty reason": ('[[lands.accept]]\nref = "U3"\nreason = "  "\n',
                                              "reason is empty"),
        "a list that must name something and does not": (
            '[[route.critical]]\nname = "sw"\nnets = []\nreason = "r"\n', "nets is empty"),
        "one setting under two names": (
            '[[thermal_vias]]\nx1 = 0\ny1 = 0\nx2 = 1\ny2 = 1\nmin_count = 9\ncount = 4\n', "the same setting"),
        "a setting that is gone": ("[fab.jlc]\nlibrary_check = false\n", "no longer a setting"),
        "a script's settings nobody announced": ("[my_table]\nx = 1\n", 'reads = ["my_table"]'),
        "a name with a space at its end": ('[route]\nfixed_nets = ["SW", "FB "]\n', "\"FB \" has a space"),
        "a word in another case": ('[[floorplan.place]]\nref = "U1"\nx = 1\ny = 2\nside = "Bottom"\n',
                                   'one of "top", "bottom"'),
        "announcing a setting of the tool itself": ('[hooks]\nreads = ["route"]\n', "tool's own"),
    }
    for name, (text, want) in cases.items():
        out = said(text)
        check(f"refused: {name}", want in out, out or "nothing was said")

    ok = {
        "a script's own table and key": '[hooks]\nreads = ["mine", "build.radius"]\n[mine]\nx = 1\n'
                                        '[build]\nwidth_mm = 9\nheight_mm = 9\nradius = 2\n',
        "a note anywhere": '[route]\nnote = "why"\nsource = "datasheet p.4"\n',
        "a space where people read": '[board]\nname = "b"\n[build]\ntitle = "Rev B "\n'
                                     'width_mm = 9\nheight_mm = 9\n',
        "either spelling of a rule": "[rules]\nmin_clearance = 0.1\nmin_track_width_mm = 0.1\n",
        "a pin written as a number": '[[pin_alias]]\nref = "U1"\npin = 4\nlib_pin = 5\n',
    }
    for name, text in ok.items():
        check(f"allowed: {name}", said(text) == "", said(text))


def files() -> None:
    template = (ROOT / "templates" / "board.example.toml").read_text(encoding="utf-8")
    example = ROOT / "examples" / "unoq-power-shield" / "board.toml"
    for name, text in (("the template", template), ("the example board", example.read_text(encoding="utf-8")),
                       ("the package checker's starter file", vg.STARTER)):
        check(f"{name} holds no slip", said(text) == "", said(text))
        check(f"{name} is clean to the checker on its own", vg.misread(tomllib.loads(text)) == [],
              vg.misread(tomllib.loads(text)))
        if name != "the example board":         # its comments are prose
            check(f"{name}: what is commented out would work as well", commented(text) == [], commented(text))

    want = _schema.markdown()
    page = ROOT / "docs" / "settings.md"
    check("docs/settings.md is the list as it is now (python3 scripts/build/_schema.py > "
          "docs/settings.md)", page.is_file() and page.read_text(encoding="utf-8") == want)


def commented(text: str) -> list[str]:
    """Settings a file shows in a comment that are not settings, or stand under
    the wrong table: people take the # away and expect it to work."""
    out, path = [], ""
    for n, line in enumerate(text.splitlines(), 1):
        line = re.sub(r"^\s*#\s?", "", line)
        head = re.match(r"\s*\[\[?([a-z_.]+)(\.\"?[A-Z][^\]]*)?\]\]?\s*(#.*)?$", line)
        key = re.match(r"\s*([a-z][a-z0-9_]*) *= *[\"\[{\-\dtf]", line)
        if head:
            path = head.group(1)
            if path not in _schema.TABLES:
                out.append(f"line {n}: [{path}]")
        elif key and path in _schema.TABLES:
            t = _schema.TABLES[path]
            if key.group(1) not in t.keys and key.group(1) not in _schema.NOTES \
                    and f"{path}.{key.group(1)}" not in _schema.TABLES:
                out.append(f"line {n}: [{path}] {key.group(1)}")
    return out


# --------------------------------------------------------------------------
# the code against the list
# --------------------------------------------------------------------------


class Reader(ast.NodeVisitor):
    """[(line, dotted setting, literal default or ...)] that one file reads,
    following names through assignments and loops. `cfg` is the whole file."""

    def __init__(self, path: Path):
        self.env: dict[str, str | None] = {"cfg": ""}
        self.found: list[tuple[int, str, object]] = []
        self.visit(ast.parse(path.read_text(encoding="utf-8")))

    def name(self, node) -> str | None:
        """The dotted setting an expression is, "" for the file itself."""
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            return self.name(node.values[0])
        if isinstance(node, ast.IfExp):
            return self.name(node.body)
        if isinstance(node, ast.Name):
            return self.env.get(node.id)
        key = base = None
        if isinstance(node, ast.Call) and ast.unparse(node.func) in (
                "load_config", "_lib.load_config", "tomllib.loads"):
            return ""                           # cfg = load_config(args.config)
        if isinstance(node, ast.Call) and node.args:
            if isinstance(node.func, ast.Name) and node.func.id in ("dict", "list", "enumerate",
                                                                    "sorted"):
                return self.name(node.args[0])
            if isinstance(node.func, ast.Attribute) and node.func.attr == "get":
                key, base = node.args[0], node.func.value
        elif isinstance(node, ast.Subscript):
            key, base = node.slice, node.value
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return None
        head = self.name(base)
        return None if head is None else f"{head}.{key.value}" if head else key.value

    def note(self, node, default: object) -> None:
        name = self.name(node)
        if name and "." in name:
            self.found.append((node.lineno, name, default))

    def bind(self, target, value) -> None:
        if isinstance(target, ast.Tuple):           # for i, e in enumerate(...)
            for t in target.elts[:-1]:
                self.bind(t, None)
            target = target.elts[-1]
        if isinstance(target, ast.Name):
            self.env[target.id] = None if value is None else self.name(value)

    def scope(self, node, first=()) -> None:
        outer, self.env = self.env, dict(self.env)
        for gen in first:
            self.visit(gen.iter)
            self.bind(gen.target, gen.iter)
            for test in gen.ifs:
                self.visit(test)
        for field, value in ast.iter_fields(node):
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST) and field != "generators":
                    self.visit(child)
        self.env = outer

    def visit_FunctionDef(self, node) -> None:
        outer = dict(self.env)
        for arg in node.args.args + node.args.kwonlyargs:
            if arg.arg != "cfg":
                self.env[arg.arg] = None
        self.scope(node)
        self.env = outer

    def comprehension(self, node) -> None:
        self.scope(node, node.generators)

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = comprehension

    def visit_Assign(self, node) -> None:
        self.visit(node.value)
        for t in node.targets:
            self.bind(t, node.value)

    def visit_For(self, node) -> None:
        self.visit(node.iter)
        self.bind(node.target, node.iter)
        for child in node.body + node.orelse:
            self.visit(child)

    def visit_BoolOp(self, node) -> None:
        if isinstance(node.op, ast.Or) and len(node.values) == 2 \
                and isinstance(node.values[1], ast.Constant):
            self.note(node.values[0], node.values[1].value)
        self.generic_visit(node)

    def visit_Call(self, node) -> None:
        self.note(node, node.args[1].value if len(node.args) == 2
                  and isinstance(node.args[1], ast.Constant) else ...)
        self.generic_visit(node)

    def visit_Subscript(self, node) -> None:
        self.note(node, ...)
        self.generic_visit(node)


def reads(path: Path) -> list[tuple[int, str, object]]:
    return Reader(path).found


# A pass's own answer to a setting that has no default, and why it is one.
HIDDEN = {("autoplace.py", "floorplan.auto_file"): "the file it writes, and says how to set"}


def code() -> None:
    wrong, unlisted, seen = [], [], 0
    for path in sorted(HERE.glob("*.py")) + [HERE.parent / "validate_gerbers.py"]:
        if path.name.startswith("test_") or path.name == "_schema.py":
            continue
        for line, name, default in reads(path):
            table, _, key = name.rpartition(".")
            spec = _schema.TABLES[table].keys.get(key) if table in _schema.TABLES else None
            if table in _schema.TABLES and spec is None and name not in _schema.TABLES \
                    and key not in _schema.NOTES:
                unlisted.append(f"{path.name}:{line} reads {name}")
            if spec is None or default is ...:
                continue
            seen += 1
            if spec.default is not None and default not in (spec.default, None):
                wrong.append(f"{path.name}:{line} {name}: {default!r}, the list says {spec.default!r}")
            elif spec.default is None and not spec.need and default and (path.name, name) not in HIDDEN:
                wrong.append(f"{path.name}:{line} {name}: {default!r}, and the list has no default")
    check("every default in the code is the one in the list", not wrong and seen > 120,
          "; ".join(wrong) or f"only {seen} found: the scan broke")
    check("every setting the code reads is in the list", not unlisted, "; ".join(unlisted))

    known = set(vg.READS)
    missing = sorted({name for _l, name, _d in reads(HERE.parent / "validate_gerbers.py")
                      for table, _, key in [name.rpartition(".")]
                      if table in _schema.TABLES and key not in _schema.NOTES
                      and key not in vg.READS.get(table, "").split() and name not in known})
    check("the package checker knows every setting it reads", not missing, missing)

    ours: dict = {}
    for path, t in _schema.TABLES.items():
        node = ours
        for part in path.split("."):
            node = node.setdefault(part, {})
        node.update({k: None for k in t.keys})
    check("no setting of the build reads as a slip to the checker on its own",
          vg.misread(ours) == [], vg.misread(ours))

    gone = [n for n in _inputs.LATER if n not in _schema.TABLES and not _schema._has(n)]
    check("every setting a build is said not to read exists", not gone, gone)


def reading() -> None:
    cfg = {"route": {"clearance_mm": 0.2}, "thermal_vias": [{"count": 4}]}
    got = _schema.settings(cfg, "route")
    check("settings() fills in what is not written", got["clearance_mm"] == 0.2
          and got["via_size_mm"] == 0.6 and "small_via_size_mm" not in got, got)
    check("another spelling arrives under the proper name",
          _schema.entry("thermal_vias", cfg["thermal_vias"][0])["min_count"] == 4)
    strict = _schema.strict({"route": {}, "keepouts": [{}], "hooks": {"reads": ["mine", "build.r"]},
                             "mine": {"x": 1}, "build": {"r": 2}})
    strict["route"].get("clearance_mm")
    strict["mine"].get("anything")
    strict["build"].get("r")
    for name, ask in (("a table", lambda: strict.get("keepout")),
                      ("a key", lambda: strict["route"].get("clearence_mm")),
                      ("a key of a list entry", lambda: "nam" in strict["keepouts"][0])):
        try:
            ask()
        except KeyError:
            check(f"strict reading refuses {name} that is not in the list", True)
        else:
            check(f"strict reading refuses {name} that is not in the list", False)

    text = ('[[route.critical]]\nname = "sw"\nnets = ["SW"]\nreason = "r"\n'
            '[route.critical.over_plane]\nnet = "GND"\nlayer = "In1_Cu"\n'
            '[parts.D1]\nfootprint = "x"\n[[connectors]]\nref = "J1"\naccept_blockers = ["R1", "R2"]\n')
    found = {(where, key, one) for where, key, _of, one, _e in _schema.named(tomllib.loads(text))}
    check("named() finds the names in lists, in tables inside a list entry and in named tables",
          found == {("[[route.critical]] sw", "nets", "SW"),
                    ("[[route.critical]] sw over_plane", "net", "GND"),
                    ("[[route.critical]] sw over_plane", "layer", "In1_Cu"),
                    ("[[connectors]] J1", "ref", "J1"), ("[[connectors]] J1", "accept_blockers", "R1"),
                    ("[[connectors]] J1", "accept_blockers", "R2")}, found)


def one_board() -> None:
    """KiCad 10 crashes in SaveBoard when a board was made after another was
    loaded, on some boards only (CONTRACT.md). So it is looked for in the code."""
    both = []
    for path in sorted(HERE.glob("*.py")):
        if path.name.startswith(("test_", "_testboard")):
            continue
        called = {n.func.attr for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        if "SaveBoard" in called and called & {"BOARD", "NewBoard", "CreateEmptyBoard"}:
            both.append(path.name)
    check("no pass that saves a board makes a second one", not both, both)


def main() -> int:
    slips()
    files()
    code()
    reading()
    one_board()
    print(f"\n{len(failures)} failed" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
