#!/usr/bin/env python3
"""Offline unit tests for two hardening additions layered on the inner-step-cap
work:

  1. Heartbeat watchdog — if a runner turn reports step_count > inner_step_cap,
     the server is not enforcing max_steps; after STEP_CAP_BREACH_LIMIT
     consecutive over-cap turns the day ends HARD (no wrap) with
     ended_by="step_cap_unenforced". A turn at exactly the cap does NOT trip it.
  2. Reconcile regex hardening — an open loop that merely begins with the word
     "done" (no marker punctuation) is carried forward, not eaten as a marker.

Reuses the FakeClient + control-plane redirection from test_orchestra_caps.py.
NO Letta, NO real beings/, NO real /mnt/vault. Run:
    .venv/bin/python scripts/test_orchestra_watchdog.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent  # scripts/
sys.path.insert(0, str(HERE))

import runtime_world as world          # noqa: E402
import day_runtime as dr               # noqa: E402
import orchestra_common as oc          # noqa: E402
# Reuse the hermetic scaffolding (these are module-level; main() is __main__-guarded).
from test_orchestra_caps import (      # noqa: E402
    FakeClient, _redirect_orchestra, _stub_being, _restore_being, REAL_BEINGS,
)

results: list[tuple[str, bool, str]] = []


class _BlindPerTurn(FakeClient):
    """FakeClient whose usage_statistics is emitted PER TURN: `blind` is a set of
    0-based create-call indices (0 = arrival, 1 = first loop turn, ...) that carry
    NO usage_statistics; every other turn reports tokens + step_count normally.
    (FakeClient's `emit_usage` is a single flag — this drives GPT-NEW-013's
    consecutive-vs-non-consecutive blindness.)"""
    def __init__(self, *, blind, **kw):
        super().__init__(**kw)
        self._blind = set(blind)

    def _events_for_turn(self):
        self.emit_usage = self._turn not in self._blind
        return super()._events_for_turn()


class _PartialUsage(FakeClient):
    """FakeClient whose usage_statistics carries prompt/completion counts but NO
    total_tokens and NO step_count — the R2-012 partial shape (a provider that
    reports the parts without the sum). A turn like this is NOT blind: the
    token brakes can advance on prompt+completion."""
    def _events_for_turn(self):
        events = super()._events_for_turn()
        for ev in events:
            if getattr(ev, "message_type", None) == "usage_statistics":
                ev.total_tokens = None
                ev.step_count = None
        return events


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    # ===== A. reconcile regex hardening (pure) =====
    carried = ["- done reviewing the PR, now write tests", "- ship the thing"]
    out = world._reconcile_open_loops(carried)
    check("A 'done <text>' (no punctuation) is carried forward, not a marker",
          out == carried, f"out={out}")

    # the real marker form still resolves (hardening didn't over-tighten)
    out2 = world._reconcile_open_loops(["- finish the guide", "DONE: finish the guide"])
    check("A 'DONE: <loop>' still resolves the matching loop",
          out2 == [], f"out={out2}")

    # ✓ / [x] still work
    out3 = world._reconcile_open_loops(["- light table", "[x] light table",
                                        "- water plants", "✓ water plants"])
    check("A '[x]' and '✓' markers still resolve", out3 == [], f"out={out3}")

    # ===== A2. schema upper-bound on inner_step_cap =====
    at_max = {"schema_version": 2, "days": {"hearth-probe-m": {
        "model": "ollama/qwen3-vl:30b-a3b-instruct", "inner_step_cap": oc.MAX_INNER_STEP_CAP}}}
    check("A2 inner_step_cap == MAX is accepted",
          oc.validate_program(at_max) == [], str(oc.validate_program(at_max)))
    too_big = {"schema_version": 2, "days": {"hearth-probe-n": {
        "model": "ollama/qwen3-vl:30b-a3b-instruct",
        "inner_step_cap": oc.MAX_INNER_STEP_CAP + 1}}}
    eb = oc.validate_program(too_big)
    check("A2 inner_step_cap > MAX is rejected",
          any("inner_step_cap" in e and "<=" in e for e in eb), f"{eb}")

    # ===== B. watchdog trips when the cap is not enforced =====
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        ctl = Path(td) / "orchestra"
        _redirect_orchestra(ctl)

        # B1: every turn reports 99 steps >> cap 6, model never ends → after
        # STEP_CAP_BREACH_LIMIT consecutive breaches the day ends hard.
        saved = _stub_being()
        try:
            fc = FakeClient(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=10,
                            step_count=99, tool_calls_by_turn={})
            res = dr.run_day(fc, "probe_wd_trip",
                             {"model": None, "turn_cap": 50, "cost_ceiling": None,
                              "inner_step_cap": 6, "token_budget": None},
                             "2026-06-14", beings_root=root)
            check("B watchdog: over-cap turns → ended_by=step_cap_unenforced",
                  res["ended_by"] == "step_cap_unenforced",
                  f"ended_by={res['ended_by']} turns={res['turns']}")
            check("B watchdog: trips fast (turns == breach limit)",
                  res["turns"] == dr.STEP_CAP_BREACH_LIMIT,
                  f"turns={res['turns']} limit={dr.STEP_CAP_BREACH_LIMIT}")
            # hard end ⇒ NO wrap, NO archive written
            arc = world.archive_dir("probe_wd_trip", beings_root=root)
            archived = list(arc.glob("2026-06-14__run-*.md")) if arc.exists() else []
            check("B watchdog: hard end ran NO wrap (no archive file)",
                  len(archived) == 0, f"archives={[p.name for p in archived]}")
        finally:
            _restore_being(saved)

        # B2: step_count exactly at the cap must NOT trip; a being that ends
        # cleanly still ends ended_by_being.
        saved = _stub_being()
        try:
            fc = FakeClient(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=10,
                            step_count=6,
                            tool_calls_by_turn={1: [("end_day", '{"note":"bye"}')]})
            res = dr.run_day(fc, "probe_wd_ok",
                             {"model": None, "turn_cap": 50, "cost_ceiling": None,
                              "inner_step_cap": 6, "token_budget": None},
                             "2026-06-14", beings_root=root)
            check("B watchdog: step_count == cap does NOT trip the watchdog",
                  res["ended_by"] == "ended_by_being",
                  f"ended_by={res['ended_by']} turns={res['turns']}")
        finally:
            _restore_being(saved)

        leaked = [b for b in ("probe_wd_trip", "probe_wd_ok")
                  if (REAL_BEINGS / b).exists()]
        check("containment: nothing under real /mnt/vault/beings/",
              not leaked, f"leaked={leaked}")

    # ===== C. BUG-15: run_wrap honors SIGTERM (_STOP). The wrap ignores graceful
    # session_control stop by design, but the process-level SIGTERM tier must
    # skip the remaining conversational steps instead of running all 8 past the
    # shutdown grace and being SIGKILLed mid-stream (a zombie Letta run). =====
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        ctl = Path(td) / "orchestra"
        _redirect_orchestra(ctl)
        saved = _stub_being()
        try:
            fc = FakeClient(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=10,
                            step_count=1, tool_calls_by_turn={})
            dr._STOP["requested"] = True
            try:
                dr.run_wrap(fc, "probe_wd_term", "agent-x", "2026-06-14",
                            model_handle="ollama/qwen3-vl:30b-a3b-instruct", beings_root=root,
                            day_run_id="run-term")
            finally:
                dr._STOP["requested"] = False
            check("C BUG-15: run_wrap under SIGTERM makes no wrap model calls",
                  len(fc.create_calls) == 0,
                  f"create_calls={len(fc.create_calls)} (WRAP_STEPS={len(dr.WRAP_STEPS)})")
        finally:
            _restore_being(saved)
        leaked = [b for b in ("probe_wd_term",) if (REAL_BEINGS / b).exists()]
        check("containment: run_wrap SIGTERM test left nothing under real beings/",
              not leaked, f"leaked={leaked}")

    # ===== D. BUG-68: a turn reporting no usage_statistics is LOUD, not silent.
    # Such a turn contributes 0 to the ledger and resets the step-cap watchdog —
    # the cost/step brakes go quiet — so it must note the warnings ledger once. =
    import os
    import warnings_ledger as wl
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        ctl = Path(td) / "orchestra"
        _redirect_orchestra(ctl)   # now also redirects $HEARTH_WARNINGS_DIR (leak-proof)
        dr._warned_kinds.clear()
        saved = _stub_being()
        try:
            fc = FakeClient(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=10,
                            emit_usage=False,
                            tool_calls_by_turn={1: [("end_day", '{"note":"bye"}')]})
            dr.run_day(fc, "probe_wd_nousage",
                       {"model": None, "turn_cap": 50, "cost_ceiling": None,
                        "inner_step_cap": 6, "token_budget": None},
                       "2026-06-14", beings_root=root)
            snap = {r["name"]: r["count"] for r in wl.snapshot()}
            check("D BUG-68: a usage-absent turn notes the ledger once",
                  snap.get("day_usage_absent") == 1, f"snap={snap}")
        finally:
            _restore_being(saved)
        leaked = [b for b in ("probe_wd_nousage",) if (REAL_BEINGS / b).exists()]
        check("containment: BUG-68 test left nothing under real beings/",
              not leaked, f"leaked={leaked}")

    # ===== D2. GPT-NEW-013: PERSISTENT usage-absence ends the day HARD (no wrap).
    # BUG-68's warn-once is legible but stops nothing; every blind turn ALSO
    # resets the step-cap watchdog, so all the brakes go quiet while the day keeps
    # making paid calls. On CURRENT code an all-blind day runs to turn_cap and
    # then runs the 8-step paid wrap; on FIXED code it ends after 2 consecutive
    # blind turns with ended_by="usage_absent" and NO wrap. =====
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        ctl = Path(td) / "orchestra"
        _redirect_orchestra(ctl)   # now also redirects $HEARTH_WARNINGS_DIR (leak-proof)
        dr._warned_kinds.clear()
        saved = _stub_being()
        _sleep = dr.time.sleep
        try:
            dr.time.sleep = lambda *a, **k: None   # no 2s/turn wait in the test
            fc = FakeClient(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=10,
                            emit_usage=False, tool_calls_by_turn={})  # never ends
            res = dr.run_day(fc, "probe_wd_blind",
                             {"model": None, "turn_cap": 4, "cost_ceiling": None,
                              "inner_step_cap": 6, "token_budget": None},
                             "2026-06-14", beings_root=root)
            check("D2 GPT-NEW-013: an all-blind day ends HARD as usage_absent "
                  "after 2 turns (RED: runs to turn_cap)",
                  res["ended_by"] == "usage_absent" and res["turns"] == 2,
                  f"ended_by={res['ended_by']} turns={res['turns']}")
            check("D2 GPT-NEW-013: the blind hard-end runs NO paid wrap "
                  "(RED: the wrap runs)",
                  len(fc.create_calls) == 1 + res["turns"],
                  f"create_calls={len(fc.create_calls)} want={1 + res['turns']} "
                  f"(arrival+loop, no {len(dr.WRAP_STEPS)}-step wrap)")
        finally:
            dr.time.sleep = _sleep
            _restore_being(saved)
        leaked = [b for b in ("probe_wd_blind",) if (REAL_BEINGS / b).exists()]
        check("containment: D2 left nothing under real beings/", not leaked, "")

    # ===== D3. GPT-NEW-013 not-too-strict: NON-consecutive blind turns RESET the
    # counter, so the day is NOT hard-ended and the wrap still runs (one hiccup is
    # tolerated). Blind on loop turns 1 & 3 (create idx 1 & 3), usage between ->
    # the counter goes 1,0,1,0 and never reaches 2. If the reset were broken it
    # would hard-end at turn 3. =====
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        ctl = Path(td) / "orchestra"
        _redirect_orchestra(ctl)   # now also redirects $HEARTH_WARNINGS_DIR (leak-proof)
        dr._warned_kinds.clear()
        saved = _stub_being()
        _sleep = dr.time.sleep
        try:
            dr.time.sleep = lambda *a, **k: None
            fc = _BlindPerTurn(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=10,
                               step_count=1, tool_calls_by_turn={}, blind={1, 3})
            res = dr.run_day(fc, "probe_wd_reset",
                             {"model": None, "turn_cap": 4, "cost_ceiling": None,
                              "inner_step_cap": 6, "token_budget": None},
                             "2026-06-14", beings_root=root)
            snap = {r["name"]: r["count"] for r in wl.snapshot()}
            check("D3 GPT-NEW-013: non-consecutive blind turns RESET -> the day is "
                  "NOT hard-ended (runs to turn_cap)",
                  res["ended_by"] == "turn_cap",
                  f"ended_by={res['ended_by']} turns={res['turns']}")
            check("D3 GPT-NEW-013: the (graceful) day still runs the wrap",
                  len(fc.create_calls) == 1 + res["turns"] + len(dr.WRAP_STEPS),
                  f"create_calls={len(fc.create_calls)} "
                  f"want={1 + res['turns'] + len(dr.WRAP_STEPS)}")
            check("D3 GPT-NEW-013: the warn-once note still fires exactly once",
                  snap.get("day_usage_absent") == 1, f"snap={snap}")
        finally:
            dr.time.sleep = _sleep
            _restore_being(saved)
        leaked = [b for b in ("probe_wd_reset",) if (REAL_BEINGS / b).exists()]
        check("containment: D3 left nothing under real beings/", not leaked, "")

    # ===== D4. R2-012: a PARTIAL usage shape (prompt/completion present,
    # total_tokens absent) is NOT blind. consume_stream derives the total from
    # the parts, so (a) the pure function reports a non-zero total, and (b) a
    # day of such turns runs to its cap + wrap instead of hard-ending
    # usage_absent after 2 turns. RED on pre-fix code: total zeroed -> the
    # GPT-NEW-013 counter treats every turn as fully blind -> hard end. =====
    from types import SimpleNamespace as NS
    _text, u, _calls = dr.consume_stream([
        NS(message_type="usage_statistics", prompt_tokens=4,
           completion_tokens=6, total_tokens=None, step_count=None)])
    check("D4 R2-012: consume_stream derives total from prompt+completion "
          "when total is absent (RED: 0)",
          u.get("total_tokens") == 10, f"usage={u}")
    _text, u2, _calls = dr.consume_stream([
        NS(message_type="usage_statistics", prompt_tokens=0,
           completion_tokens=0, total_tokens=None, step_count=None)])
    check("D4 R2-012: a truly empty usage event still reads 0 (stays blind)",
          u2.get("total_tokens") == 0, f"usage={u2}")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        ctl = Path(td) / "orchestra"
        _redirect_orchestra(ctl)   # now also redirects $HEARTH_WARNINGS_DIR (leak-proof)
        dr._warned_kinds.clear()
        saved = _stub_being()
        _sleep = dr.time.sleep
        try:
            dr.time.sleep = lambda *a, **k: None
            fc = _PartialUsage(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=10,
                               tool_calls_by_turn={})  # never ends
            res = dr.run_day(fc, "probe_wd_partial",
                             {"model": None, "turn_cap": 4, "cost_ceiling": None,
                              "inner_step_cap": 6, "token_budget": None},
                             "2026-06-14", beings_root=root)
            check("D4 R2-012: a partial-usage day is NOT hard-ended "
                  "(RED: usage_absent after 2 turns)",
                  res["ended_by"] == "turn_cap" and res["turns"] == 4,
                  f"ended_by={res['ended_by']} turns={res['turns']}")
            led = oc.ledger_total("probe_wd_partial", "2026-06-14")
            check("D4 R2-012: the ledger's total_tokens advances on the "
                  "derived value (RED: 0)",
                  int(led.get("total_tokens", 0)) > 0,
                  f"ledger total_tokens={led.get('total_tokens')}")
        finally:
            dr.time.sleep = _sleep
            _restore_being(saved)
        leaked = [b for b in ("probe_wd_partial",) if (REAL_BEINGS / b).exists()]
        check("containment: D4 left nothing under real beings/", not leaked, "")

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
