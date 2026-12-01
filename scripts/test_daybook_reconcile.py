#!/usr/bin/env python3
"""Offline unit tests for the daybook open-loop reconcile fix (separable from the
inner-step-cap / wind-down work). NO Letta, NO real beings/. Run:
    .venv/bin/python scripts/test_daybook_reconcile.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent  # scripts/
sys.path.insert(0, str(HERE))

import runtime_world as world  # noqa: E402
import day_runtime as dr       # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    # ===== A. _reconcile_open_loops (pure) =====
    lines = ["- water the plants tomorrow",
             "- finish the watering section of the guide",
             "DONE: finish the watering section of the guide"]
    out = world._reconcile_open_loops(lines)
    check("A reconcile drops the DONE loop, keeps the rest + no marker",
          out == ["- water the plants tomorrow"], f"out={out}")

    # forgiving overlap (paraphrase) + bullet on the marker + ✓ form
    lines2 = ["- finish the watering section",
              "- draft the light-needs table",
              "- DONE: watering section",          # substring overlap
              "✓ light-needs"]                       # ✓ form, overlap
    out2 = world._reconcile_open_loops(lines2)
    check("A reconcile: paraphrase/✓/bullet markers all resolve",
          out2 == [], f"out={out2}")

    # an unmatched DONE marker is simply dropped; real loops carry forward
    lines3 = ["- ship the thing", "DONE: something never listed"]
    out3 = world._reconcile_open_loops(lines3)
    check("A reconcile: unmatched marker dropped, loop carried",
          out3 == ["- ship the thing"], f"out={out3}")

    # the wrong-loop hazard — TWO overlapping still-open loops. An exact marker
    # must close exactly ITS loop, never the first overlapping sibling (the old
    # first-overlap-wins scan closed "- write the tests" here and carried the
    # finished superstring loop forward as still-to-do).
    lines4 = ["- write the tests",
              "- write the tests for the reconciler",
              "DONE: write the tests for the reconciler"]
    out4 = world._reconcile_open_loops(lines4)
    check("A reconcile: exact marker closes the RIGHT one of two overlapping loops",
          out4 == ["- write the tests"], f"out={out4}")

    # same two loops, a marker that overlaps BOTH and equals neither: refuse —
    # resolve nothing, both carried forward (never guess which one is finished).
    lines5 = ["- write the tests",
              "- write the tests for the reconciler",
              "DONE: tests"]
    out5 = world._reconcile_open_loops(lines5)
    check("A reconcile: ambiguous marker refused — both overlapping loops carried",
          out5 == ["- write the tests", "- write the tests for the reconciler"],
          f"out={out5}")

    # duplicate identical loops: one exact marker closes ONE copy (they are
    # indistinguishable), leaving the duplicate visible to close next wrap.
    lines6 = ["- water plants", "- water plants", "DONE: water plants"]
    out6 = world._reconcile_open_loops(lines6)
    check("A reconcile: duplicate identical loops — marker closes one copy",
          out6 == ["- water plants"], f"out={out6}")

    # unique paraphrase overlap still resolves even beside a NON-overlapping
    # sibling (the forgiving path stays forgiving when it is unambiguous).
    lines7 = ["- draft the light-needs table",
              "- water plants",
              "DONE: light-needs table"]
    out7 = world._reconcile_open_loops(lines7)
    check("A reconcile: unique overlap beside unrelated loop still resolves",
          out7 == ["- water plants"], f"out={out7}")

    # ===== B. prune end-to-end honors the convention =====
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        b = "probe_reconcile"
        world.init_daybook(b, date="2026-06-14", time="09:00",
                           model="ollama/qwen3:32b", budget_cap=20, ceiling=None,
                           beings_root=root)
        # one finished loop (with a DONE marker) + one still-open loop
        world.append(b, "Open loops", "- finish the guide", beings_root=root)
        world.append(b, "Open loops", "- water the plants tomorrow",
                     beings_root=root)
        world.append(b, "Open loops", "DONE: finish the guide", beings_root=root)
        world.prune(b, beings_root=root)
        text = world.read_daybook(b, beings_root=root)
        _pre, secs = world._split_sections(text)
        carried = dict((s[0], "\n".join(s[1])) for s in secs).get("Carried forward", "")
        openl = dict((s[0], "\n".join(s[1])) for s in secs).get("Open loops", "")
        check("B prune: finished loop NOT carried forward",
              "finish the guide" not in carried, f"carried={carried!r}")
        check("B prune: open loop IS carried forward",
              "water the plants tomorrow" in carried, f"carried={carried!r}")
        check("B prune: DONE marker never carried forward",
              "DONE" not in carried, f"carried={carried!r}")
        check("B prune: Open loops cleared after prune",
              openl.strip() == "", f"open={openl!r}")

    # ===== C. the wrap now includes a reconcile step =====
    titles = [t for (t, _p) in dr.WRAP_STEPS]
    check("C wrap sequence includes a 'reconcile' step", "reconcile" in titles,
          f"titles={titles}")

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
