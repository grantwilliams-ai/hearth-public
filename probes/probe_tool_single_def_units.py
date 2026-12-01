#!/usr/bin/env python3
"""probe_tool_single_def_units — every being tool body is exactly ONE function.

HERMETIC: renders every tool in provisioner.CUSTOM_GROUPS and the five Orchestra
day tools of scripts/register_runtime_tools.py (registered outside it) and parses it; no
Letta, no network, no vault.

Why this exists. Proven on the installed Letta 0.16.8 (2026-09-20, agent-less
throwaway tools): Letta names a tool — and derives its JSON schema — from the
LAST function definition it finds ANYWHERE in the submitted source, nested
scopes included. A body with a nested `def exchange():` either fails to
register (400, "Function exchange missing docstring") or, if the inner function
has a docstring, registers as a tool called `exchange` with no parameters: the
being's real tool is silently replaced by a broken one at the next attach or
Refresh. Six networked image tools were one merge away from shipping that way.

The rule: a rendered tool body contains exactly one FunctionDef /
AsyncFunctionDef and no ClassDef, counted with ast.walk over the WHOLE source.
Lambdas are fine. Work that needs a second thread runs an exec'd source string
(`threading.Thread(target=exec, args=(src, namespace))`) — also proven in the
sandbox, including that an abandoned daemon thread does not hold it open.

Run: .venv/bin/python3 probes/probe_tool_single_def_units.py
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import provisioner  # noqa: E402
import register_runtime_tools as rrt  # noqa: E402 — the Orchestra day tools, registered outside CUSTOM_GROUPS

_checks = 0
_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _checks, _fails
    _checks += 1
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def main() -> int:
    seen = 0
    for key, (mod, funcs, _subdirs) in provisioner.CUSTOM_GROUPS.items():
        for fn in funcs:
            seen += 1
            src = mod.render_source(fn, being="probe-being", being_ident="probe_being")
            tree = ast.parse(src)
            defs = [n for n in ast.walk(tree)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            classes = [n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
            expected = f"{fn.__name__}_probe_being"
            check(f"D01 {key}/{fn.__name__}: exactly one function in the body, and it is the tool",
                  len(defs) == 1 and defs[0].name == expected and not classes,
                  f"defs={[d.name for d in defs]} classes={classes}")
            # The one def must be top-level and carry a docstring (Letta refuses
            # a tool without one).
            top = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            check(f"D02 {key}/{fn.__name__}: that function is top-level and documented",
                  len(top) == 1 and bool(ast.get_docstring(top[0])))
    check("D00 the sweep saw every group's tools", seen >= 39, f"tools={seen}")

    # O5-09: the five Orchestra day tools are registered by register_runtime_tools,
    # not through CUSTOM_GROUPS: three generic signals (bare name) and two daybook
    # tools (name suffixed per being).
    day_tools = ([(fn, rrt._signal_source(fn), fn.__name__) for fn in rrt.SIGNAL_FUNCS]
                 + [(fn, rrt._daybook_source(fn, "probe-being", "probe_being"),
                     f"{fn.__name__}_probe_being") for fn in rrt.DAYBOOK_FUNCS])
    for fn, src, expected in day_tools:
        tree = ast.parse(src)
        defs = [n for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        classes = [n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
        check(f"D03 runtime/{fn.__name__}: exactly one function in the body, and it is the tool",
              len(defs) == 1 and defs[0].name == expected and not classes,
              f"defs={[d.name for d in defs]} classes={classes}")
        top = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        check(f"D04 runtime/{fn.__name__}: that function is top-level and documented",
              len(top) == 1 and bool(ast.get_docstring(top[0])))
    check("D05 the sweep saw all five day tools", len(day_tools) == 5, f"tools={len(day_tools)}")
    print()
    if _fails:
        print(f"FAIL — {_fails} single-definition check(s) failed")
        return 1
    print(f"PASS — all {_checks} single-definition checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
