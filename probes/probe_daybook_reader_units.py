#!/usr/bin/env python3
"""probe_daybook_reader_units — open_daybook meets the room readers' standard.

HERMETIC: renders the two daybook tools exactly as the registrar does (the
per-being name and the daybook path baked in), with the beings root pointed
into a temp folder, and runs the code Letta would run. No Letta, no network,
no vault; synthetic text only.

Why (P3-daybook; the closure audit of 2026-10-09, "R-OPEN / long daybook").
Letta cuts every tool reply at 50,000 characters and says nothing useful about
it. Since 2026-10-03 every room reader caps its OWN reply at 48,000
characters, header included, and says where to continue
(`probes/reader_cap_checks.py` is the one standard they are held to).
`open_daybook` was outside that work: it returned the whole daybook — or a
whole section — so a long one arrived cut by Letta, its end (the newest notes)
gone, with no way to ask for the rest.

What is pinned here:
  D  the rendered source of each daybook tool is exactly ONE function
     (Letta names a tool by the LAST def in its source);
  S  the signature, the ':param' lines and the description Letta shows;
  F  a whole-daybook read through the shared reader standard: the cap, the
     header, the continuation chain, the over-long line, hostile arguments,
     multi-byte text, the 48,000 boundary, the fuzz;
  X  sections: an ordinary section reads as it always did; a long one is cut
     and continues within the section; multi-byte and a ranged section read;
     only a newline ends a line (as for the other readers);
  N  no daybook yet;
  P  the registrar pins return_char_limit=50000 on the daybook tools' upserts
     (and leaves the three shared day signals as they were).

Run: .venv/bin/python3 probes/probe_daybook_reader_units.py
"""
from __future__ import annotations

import ast
import inspect
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "probes"))

import reader_cap_checks as RC          # noqa: E402 — the one standard every reader meets
import register_runtime_tools as RRT    # noqa: E402

BEING = "daybook-cap-check"             # bland, functional, synthetic
IDENT = "daybook_cap_check"

_checks = 0
_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _checks, _fails
    _checks += 1
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def render(func, beings_root: Path):
    """(source, function): the tool as the registrar renders it for BEING, its
    daybook under `beings_root`."""
    with mock.patch.object(RRT, "BEINGS_ROOT", beings_root):
        src = RRT._daybook_source(func, BEING, IDENT)
    ns: dict = {}
    exec(compile(src, f"<{func.__name__}>", "exec"), ns)
    return src, ns[f"{func.__name__}_{IDENT}"]


def section_lines(header: str, body: list[str]) -> list[str]:
    """A section as open_daybook returns it: its header line, then its lines."""
    return [header + "\n"] + [ln + "\n" for ln in body]


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        beings = Path(td) / "beings"
        daybook = beings / BEING / ".runtime" / "daybook.md"
        daybook.parent.mkdir(parents=True)

        def put(text: str) -> None:
            daybook.write_text(text, encoding="utf-8")

        # ---- D. one function per tool body ------------------------------
        for func in RRT.DAYBOOK_FUNCS:
            src, _fn = render(func, beings)
            tree = ast.parse(src)
            defs = [n for n in ast.walk(tree)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            classes = [n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
            top = [n for n in tree.body
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            want = f"{func.__name__}_{IDENT}"
            check(f"D1 {func.__name__}: exactly one function in the rendered body, and "
                  "it is the tool (top-level, documented)",
                  len(defs) == 1 and defs[0].name == want and not classes
                  and len(top) == 1 and bool(ast.get_docstring(top[0])),
                  f"defs={[d.name for d in defs]} classes={classes}")
            check(f"D2 {func.__name__}: the daybook path is baked in under the test's "
                  "own folder (nothing here points at the vault)",
                  str(daybook) in src and "/mnt/vault" not in src
                  and RRT.DAYBOOK_PLACEHOLDER not in src)

        src, tool = render(RRT.open_daybook, beings)

        # ---- S. signature, schema shape, description --------------------
        sig = inspect.signature(RRT.open_daybook)
        params = {n: (p.default, p.annotation) for n, p in sig.parameters.items()}
        has_range = list(params) == ["section", "start_line", "end_line"]
        check("S1 open_daybook(section='front', start_line=0, end_line=0): the section "
              "stays first and optional; the line range is optional",
              has_range and params.get("section", (None,))[0] == "front"
              and params.get("start_line", (None,))[0] == 0
              and params.get("end_line", (None,))[0] == 0,
              f"parameters={ {k: v[0] for k, v in params.items()} }")
        RC.check_schema_shape(check, "open_daybook", RRT.open_daybook)
        RC.check_description(check, "open_daybook", RRT.open_daybook,
                             must=("48,000", "continue from line", "start_line"),
                             max_chars=680)   # 133 before P3-daybook; a prompt cost

        # ---- N. no daybook yet ------------------------------------------
        daybook.unlink(missing_ok=True)
        check("N1 no daybook yet: the plain sentence",
              tool() == "(no daybook yet)" and tool("Open loops") == "(no daybook yet)",
              repr(tool()))

        # ---- the finding itself, before the shared standard --------------
        long_lines, _long_no = RC.long_text()
        put("".join(long_lines))
        whole = tool()
        head = RC.parse(whole)
        check("C1 a ~300,000-character daybook read whole comes back under 48,000 "
              "characters (below Letta's 50,000 cut), with a first line that says "
              "where to continue",
              len(whole) <= RC.CAP and head is not None
              and "continue from line" in head[3],
              f"reply is {len(whole)} characters; first 60: {whole[:60]!r}")
        if not has_range:
            check("C2 the shared reader standard could run (open_daybook takes a "
                  "line range to continue with)", False,
                  "open_daybook takes a section only — there is no way to ask for "
                  "the rest of a long daybook")
            print()
            print(f"FAIL — {_fails} of {_checks} daybook-reader check(s) failed")
            return 1

        # ---- F. the whole daybook, through the shared standard ----------
        RC.check_reader(check, "open_daybook(front)",
                        lambda s=0, e=0: tool("front", s, e), put, path=daybook)
        put("".join(long_lines))
        check("F1 an empty section name reads the whole daybook too, cut the same way",
              tool("", 0, 0) == tool("front", 0, 0) == tool()
              and tool("", 3, 7) == tool("front", 3, 7))

        # ---- X. sections -------------------------------------------------
        small = ("# Daybook\n\n## Open loops\n- finish the map\n- reply to the note\n\n"
                 "## Notes for Grant (2)\n- hello\n\n## For tomorrow-me\n")
        put(small)
        check("X1 an ordinary daybook reads as it always did: whole, no header",
              tool() == small and tool("front") == small, repr(tool()[:40]))
        check("X2 an ordinary section reads as it always did: its header line and its "
              "lines, trailing blank lines dropped",
              tool("Open loops") == "## Open loops\n- finish the map\n- reply to the note\n"
              and tool("Notes for Grant") == "## Notes for Grant (2)\n- hello\n"
              and tool("For tomorrow-me") == "## For tomorrow-me\n",
              repr(tool("Open loops")))
        check("X3 a section that is not there: the plain sentence, whatever the range",
              tool("Elsewhere") == "(no section 'Elsewhere' yet)"
              and tool("Elsewhere", 5, 9) == "(no section 'Elsewhere' yet)",
              repr(tool("Elsewhere")))
        check("X4 a ranged read of a short section: the header, then exactly those lines "
              "(numbered within the section)",
              tool("Open loops", 2, 3)
              == "[lines 2–3 of 3]\n\n- finish the map\n- reply to the note\n",
              repr(tool("Open loops", 2, 3)))

        name = "Room notes (today)"
        body = [f"- [Chamber @ {i % 24:02d}:{i % 60:02d}] synthetic room note number {i}, "
                "lorem ipsum dolor sit amet, consectetur adipiscing elit"
                for i in range(1, 3001)]
        sec = section_lines("## " + name, body)
        before = "# Daybook\n\n## Open loops\n- BEFORE-SENTINEL\n\n"
        after = "\n## For tomorrow-me\n- AFTER-SENTINEL\n"
        put(before + "".join(sec) + after)
        first = tool(name)
        p = RC.parse(first)
        check("X5 a long section (~300,000 characters) is cut under the cap and says "
              "where to continue — lines counted within the section",
              RC.verify(first, sec) is None and p is not None and p[0] == 1
              and p[2] == len(sec) and "continue from line" in p[3]
              and len(first) < RC.LETTA_CUT,
              RC.verify(first, sec) or f"{len(first)} characters; {first[:70]!r}")
        replies, covered, problem = RC.chain(lambda n: tool(name, n), sec)
        joined = "".join(replies)
        check("X6 following the pointer with the same section reads every line of it, "
              "once, and never a line of its neighbours",
              problem is None and covered == set(range(1, len(sec) + 1))
              and "BEFORE-SENTINEL" not in joined and "AFTER-SENTINEL" not in joined
              and replies[-1].endswith(sec[-1]),
              problem or f"{len(covered)} of {len(sec)} lines in {len(replies)} replies")
        last = tool(name, len(sec) - 1, len(sec))
        check("X7 the newest notes of a long section are reachable directly (a range "
              "near its end)",
              last == f"[lines {len(sec) - 1}–{len(sec)} of {len(sec)}]\n\n"
              + "".join(sec[-2:]), repr(last[:80]))

        wide_body = ["日" * 100 for _ in range(600)]
        wide = section_lines("## 記録", wide_body)
        put("# Daybook\n\n" + "".join(wide) + "\n## Open loops\n- x\n")
        rw, cw, pw = RC.chain(lambda n: tool("記録", n), wide)
        check("X8 a multi-byte section is counted in characters (Letta's unit): the "
              "chain covers it and a reply is nearly full, not cut at a third",
              pw is None and cw == set(range(1, len(wide) + 1))
              and all(len(x) <= RC.CAP for x in rw) and len(rw[0]) > 40_000,
              pw or f"{len(rw)} replies, first {len(rw[0]) if rw else 0} characters")

        one_long = "## Open loops\n" + "- " + "z" * 60_000 + "\n- short\n"
        put(one_long)
        clipped = tool("Open loops")
        pc = RC.parse(clipped)
        chain_r, chain_c, chain_p = RC.chain(
            lambda n: tool("Open loops", n), one_long.splitlines(keepends=True))
        check("X9 a section holding one over-long line: the chain still ends, the long "
              "line is clipped and says so (the daybook itself is untouched)",
              pc is not None and len(clipped) <= RC.CAP and chain_p is None
              and chain_c == {1, 2, 3}
              and any("only the first" in (RC.parse(x) or ("",) * 4)[3] for x in chain_r)
              and daybook.read_text(encoding="utf-8") == one_long,
              chain_p or clipped[:90])

        odd = "# Daybook\nfirst still first\x0cand still\nsecond\n"
        put(odd)
        check("X10 only a newline ends a line, as for the other readers: a line "
              "holding U+2028 or a form feed is still one line",
              tool("front", 2, 2)
              == "[lines 2–2 of 3]\n\nfirst still first\x0cand still\n"
              and tool() == odd, repr(tool("front", 2, 2)))

    # ---- P. registration: the daybook tools carry Letta's cap explicitly --
    RC.check_sdk_carries_pin(check)
    with tempfile.TemporaryDirectory() as td:
        rc, calls = RC.drive_registrar(RRT, td, being=BEING)
        by_name = {}
        for kw in calls:
            fn = ast.parse(kw.get("source_code", "")).body[0]
            by_name[fn.name] = kw
        daybook_tools = [f"{f.__name__}_{IDENT}" for f in RRT.DAYBOOK_FUNCS]
        signals = [f.__name__ for f in RRT.SIGNAL_FUNCS]
        check("P1 the registrar's main() runs clean offline and upserts the five day "
              "tools (three shared signals, two per-being daybook tools)",
              rc == 0 and sorted(by_name) == sorted(daybook_tools + signals),
              f"rc={rc} upserts={sorted(by_name)}")
        check("P2 both daybook tools are registered with return_char_limit=50000 — "
              "Letta's cap as a Hearth choice on record, above the reader's own 48,000",
              getattr(RRT, "RETURN_CHAR_LIMIT", None) == RC.LETTA_CUT
              and all(by_name.get(n, {}).get("return_char_limit") == RC.LETTA_CUT
                      for n in daybook_tools),
              f"RETURN_CHAR_LIMIT={getattr(RRT, 'RETURN_CHAR_LIMIT', None)} per-upsert="
              f"{ {n: by_name.get(n, {}).get('return_char_limit') for n in daybook_tools} }")
        check("P3 the three shared day signals are registered exactly as before (no "
              "limit passed for them)",
              all("return_char_limit" not in by_name.get(n, {"return_char_limit": 0})
                  for n in signals),
              f"{ {n: sorted(k for k in by_name.get(n, {}) if k != 'source_code') for n in signals} }")
        root = str(Path(td).resolve())
        check("P4 the registrar run stayed inside the test's folder (every daybook path "
              "it rendered is under it)",
              all(root in by_name.get(n, {}).get("source_code", "")
                  and "/mnt/vault" not in by_name.get(n, {}).get("source_code", "")
                  for n in daybook_tools))

    print()
    if _fails:
        print(f"FAIL — {_fails} of {_checks} daybook-reader check(s) failed")
        return 1
    print(f"PASS — all {_checks} daybook-reader checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
