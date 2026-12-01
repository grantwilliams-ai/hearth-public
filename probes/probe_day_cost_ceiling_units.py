#!/usr/bin/env python3
"""GPT-NEW-012 — the daily cost ceiling is a HARD money stop that also bounds
the end-of-day wrap, and fires AT the ceiling (>=), not one turn past it.

day_runtime.run_day checked the cost ceiling with `>` (so a cost landing exactly
on the ceiling did NOT stop the day) and then, on a graceful end, still ran
run_wrap — up to eight PAID model calls — even after the ceiling was reached, so a
paid day spent past the very stop it hit. The fix: `>=` in the loop check, and skip
run_wrap when the ledger cost is at/over the ceiling (keyed on the LEDGER COST, so
it fires however the day ended); the filesystem-only archive still runs.

HERMETIC + SAFE: drives the REAL run_day with a fake Letta client and every model
call / ledger read / lease / sleep faked — NO live Letta, NO real cost, NO network.
A controlled ledger crosses the ceiling deterministically. Standalone main();
registered in SAFE_OFFLINE_TESTS after a hermeticity snapshot-diff.

Cases (RED on current code, GREEN after the fix):
  P1  cost lands EXACTLY on the ceiling -> the day stops (ended_by=cost_ceiling)
      AND the paid wrap is SKIPPED; the archive still runs.
      RED: `>` doesn't stop at ==; the day runs to turn_cap and the wrap RUNS.
  P2  cost stays UNDER the ceiling -> the day runs to turn_cap and the wrap RUNS
      (control: the fix is not too strict).
  P3  the being ends its own day (end_day) but its last turn crossed the ceiling
      -> the paid wrap is SKIPPED (cost-based, not ended_by-based).
      RED: the wrap RUNS (only NO_WRAP_ENDS skipped it).

Runner: .venv/bin/python probes/probe_day_cost_ceiling_units.py
"""

from __future__ import annotations

import contextlib
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import day_runtime as dr        # noqa: E402
import orchestra_common as oc   # noqa: E402
import being_config             # noqa: E402
import model_swap               # noqa: E402
import runtime_world as world   # noqa: E402
from types import SimpleNamespace as NS  # noqa: E402

_results: list[tuple[str, bool, str]] = []
PAID_MODEL = "openrouter/anthropic/claude-opus-4.8"


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _fake_client():
    return NS(agents=NS(
        retrieve=lambda agent_id: NS(llm_config=NS(model=PAID_MODEL)),
        blocks=NS(list=lambda agent_id: [])))


def _drive(cost_fn, *, turn_cap: int, ceiling: float, end_day: bool):
    """Run the REAL run_day for one paid day under a controlled ledger. cost_fn(n)
    maps the number of model calls so far -> the ledger cost_usd. Returns
    (ended_by, wrap_calls, archive_calls, do_turn_kinds, runlog_lines)."""
    state = {"model_calls": 0}
    do_turn_kinds: list[str] = []
    wrap_calls: list = []
    archive_calls: list = []
    runlog_lines: list[str] = []

    def _fake_do_turn(client, being, agent_id, prompt, kind, **kw):
        do_turn_kinds.append(kind)
        state["model_calls"] += 1
        calls = []
        if end_day and kind not in ("arrival", "pause", "wrap"):
            calls = [dr.Call("end_day", {"note": ""}, "c", "")]
        return ("", {"total_tokens": 5, "step_count": 1}, calls)

    def _fake_ledger_total(being, date):
        return {"cost_usd": float(cost_fn(state["model_calls"])),
                "total_tokens": 0, "turns": state["model_calls"], "by_kind": {}}

    def _fake_run_wrap(*a, **k):
        wrap_calls.append(1)

    def _fake_archive(being, date, day_run_id, *, beings_root):
        archive_calls.append(1)
        return Path("/tmp/fake-archive.md"), []

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        being = "probe_cost_being"
        day = {"model": None, "turn_cap": turn_cap, "cost_ceiling": ceiling,
               "token_budget": None}
        patches = [
            (being_config, "load", lambda b: {"agent_id": "agent-x", "status": "active"}),
            (being_config, "capability", lambda b, name, default=False: True),
            (being_config, "agent_id_for", lambda b: "agent-x"),
            (model_swap, "_handle_of", lambda cfg: PAID_MODEL),
            (oc, "turn_lease", lambda *a, **k: contextlib.nullcontext()),
            (oc, "ledger_total", _fake_ledger_total),
            (oc, "halt_active", lambda: False),
            (oc, "pause_active", lambda b: False),
            (oc, "day_should_wait", lambda b: False),
            (oc, "floor_active", lambda b: False),
            (dr, "do_turn", _fake_do_turn),
            (dr, "run_wrap", _fake_run_wrap),
            (dr, "_render_turn", lambda *a, **k: "card"),
            (dr, "_flush_room_state", lambda *a, **k: None),
            (dr, "_publish_status", lambda *a, **k: None),
            (dr, "_record_day_in_memory", lambda *a, **k: True),
            (dr, "_read_stop_requested", lambda b, r: False),
            (dr, "_install_signal_handlers", lambda: None),
            (dr, "_runlog", lambda b, d, r, msg: runlog_lines.append(msg)),
            (world, "archive_then_prune", _fake_archive),
        ]
        saved = [(mod, attr, getattr(mod, attr)) for mod, attr, _ in patches]
        # neutralize the inter-turn sleep (module-level `import time`)
        saved_sleep = dr.time.sleep
        try:
            for mod, attr, val in patches:
                setattr(mod, attr, val)
            dr.time.sleep = lambda *a, **k: None
            dr._STOP["requested"] = False
            res = dr.run_day(_fake_client(), being, day, "2026-07-14",
                             beings_root=root, dry_run=False)
        finally:
            for mod, attr, val in saved:
                setattr(mod, attr, val)
            dr.time.sleep = saved_sleep
    return (res.get("ended_by"), len(wrap_calls), len(archive_calls),
            do_turn_kinds, runlog_lines)


def main() -> int:
    CEIL = 1.0

    # P1 — cost lands EXACTLY on the ceiling from the first check.
    ended, wraps, arch, kinds, logs = _drive(
        lambda n: CEIL, turn_cap=3, ceiling=CEIL, end_day=False)
    check("P1 cost == ceiling -> day STOPS at cost_ceiling (>= boundary)",
          ended == "cost_ceiling", f"ended_by={ended} (RED: turn_cap)")
    check("P1 cost == ceiling -> the paid wrap is SKIPPED",
          wraps == 0, f"wrap_calls={wraps} (RED: 1)")
    check("P1 the day is still ARCHIVED (filesystem-only, no model call)",
          arch == 1, f"archive_calls={arch}")
    check("P1 the skip is logged (no paid wrap past the hard $ stop)",
          any("wrap SKIPPED" in m for m in logs), f"logs={logs}")

    # P2 — cost stays UNDER the ceiling: the wrap RUNS (not too strict).
    ended, wraps, arch, kinds, logs = _drive(
        lambda n: CEIL - 0.01, turn_cap=3, ceiling=CEIL, end_day=False)
    check("P2 cost under ceiling -> day runs to turn_cap and the wrap RUNS",
          ended == "turn_cap" and wraps == 1,
          f"ended_by={ended} wrap_calls={wraps}")

    # P3 — being ends its own day, but the last turn crossed the ceiling: the
    # wrap is skipped on a COST basis (not because ended_by==cost_ceiling).
    # cost grows 0.5 per model call: arrival -> 0.5 (< 1.0, no loop-check stop);
    # the loop turn (end_day) -> 1.0 (>= ceiling at the wrap gate).
    ended, wraps, arch, kinds, logs = _drive(
        lambda n: 0.5 * n, turn_cap=3, ceiling=CEIL, end_day=True)
    check("P3 being-ended day whose last turn crossed the ceiling -> wrap SKIPPED",
          ended == "ended_by_being" and wraps == 0,
          f"ended_by={ended} wrap_calls={wraps} (RED: wrap runs)")
    check("P3 the being-ended day is still archived",
          arch == 1, f"archive_calls={arch}")

    # P4 — R2-009: an opening ledger already AT the ceiling (a same-date
    # re-run after a restart) never runs the PAID arrival. RED: arrival runs
    # before the first loop check.
    ended, wraps, arch, kinds, logs = _drive(
        lambda n: CEIL, turn_cap=3, ceiling=CEIL, end_day=False)
    check("P4 R2-009: at-ceiling opening ledger -> NO paid arrival call",
          "arrival" not in kinds and kinds == [],
          f"kinds={kinds} (RED: ['arrival'])")
    check("P4 R2-009: the skipped arrival is logged",
          any("arrival skipped" in m for m in logs),
          f"logs={[m for m in logs if 'arrival' in m]}")

    # P5 — R2-009: the REAL run_wrap re-checks the ledger before EVERY step —
    # a ledger crossing the ceiling mid-wrap stops the remaining steps. Cost
    # grows 0.3/call against a 1.0 ceiling: steps run while cost(n) < 1.0 ->
    # exactly 4 of the 8 steps, never all 8. RED: all 8 run.
    wrap_turns: list[str] = []
    wrap_logs: list[str] = []
    n_steps = len(dr.WRAP_STEPS)

    def _wrap_do_turn(client, being, agent_id, prompt, kind, **kw):
        wrap_turns.append(kind)
        return ("", {"total_tokens": 5, "step_count": 1}, [])

    def _wrap_ledger(being, date):
        return {"cost_usd": 0.3 * len(wrap_turns), "total_tokens": 0,
                "turns": len(wrap_turns), "by_kind": {}}

    saved = [(dr, "do_turn", dr.do_turn), (oc, "ledger_total", oc.ledger_total),
             (oc, "halt_active", oc.halt_active), (dr, "_runlog", dr._runlog)]
    try:
        dr.do_turn = _wrap_do_turn
        oc.ledger_total = _wrap_ledger
        oc.halt_active = lambda: False
        dr._runlog = lambda b, d, r, msg: wrap_logs.append(msg)
        dr._STOP["requested"] = False
        try:
            dr.run_wrap(_fake_client(), "probe_cost_being", "agent-x",
                        "2026-07-14", model_handle=PAID_MODEL,
                        beings_root=Path("/tmp"), day_run_id="run-w",
                        cost_ceiling=1.0)
            p5_calls = len(wrap_turns)
            p5_err = ""
        except TypeError as e:
            p5_calls = -1
            p5_err = f"no cost_ceiling kwarg: {e}"
        check("P5 R2-009: the REAL wrap stops when the ledger crosses the "
              f"ceiling mid-wrap (4 of {n_steps} steps)",
              p5_calls == 4, f"steps run={p5_calls} {p5_err} "
              f"(RED: {n_steps})")
        check("P5 R2-009: the mid-wrap stop is logged",
              any("wrap stopped before step" in m for m in wrap_logs),
              f"logs={wrap_logs[-1:]}")

        # P6 control — no ceiling: all steps still run (not too strict).
        wrap_turns.clear()
        wrap_logs.clear()
        dr.run_wrap(_fake_client(), "probe_cost_being", "agent-x",
                    "2026-07-14", model_handle=PAID_MODEL,
                    beings_root=Path("/tmp"), day_run_id="run-w2")
        check("P6 control: with NO ceiling the real wrap runs every step",
              len(wrap_turns) == n_steps,
              f"steps run={len(wrap_turns)} want={n_steps}")
    finally:
        for mod, attr, val in saved:
            setattr(mod, attr, val)

    # containment: nothing under the real beings root
    leaked = (Path("/mnt/vault/beings") / "probe_cost_being").exists()
    check("containment: nothing under real /mnt/vault/beings/", not leaked, "")

    passed = sum(1 for _, ok, _ in _results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(_results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
