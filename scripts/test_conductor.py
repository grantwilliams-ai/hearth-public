#!/usr/bin/env python3
"""Offline unit tests for scripts/conductor.py — NO Letta, NO real beings/,
NO real /mnt/vault/orchestra writes (RUNLOGS_DIR is redirected to a tempdir and
all disk/process touchpoints are monkeypatched).

Covers the Phase-4 milestone-1 hardening:
  - _spawn_day result enum (MANUAL_SESSION_LIVE / LAUNCH_FAILED / HALTED / STARTED)
  - last_woken_date set ONLY on STARTED (start_now wiring)
  - start_now refuses under HALT

Run:  .venv/bin/python scripts/test_conductor.py
"""

from __future__ import annotations

import errno
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import conductor as cd  # noqa: E402

# K-S1: the one-local-model gate reads the program, the house's manifests and
# the turn leases. Every test below that is not about it runs with the gate
# answering "no conflict"; _test_one_local_model_at_a_time puts the real one
# back over a private house.
_REAL_LOCAL_GATE = cd._local_model_conflict
_REAL_SESSION_LOOK = cd._manual_session_live   # Kimi M1: the real look
cd._local_model_conflict = lambda being, day: None

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _only_these_days_run(runners: dict):
    """Kimi N3: a day claim is live by its process's COMMAND LINE now
    (orchestra_common.day_claim_live), not by its number merely existing.
    Point that rule at a made-up /proc in which exactly `runners`
    ({pid: being}) are day runners and no other number is in use. Returns
    the callable that puts the real one back."""
    td = tempfile.TemporaryDirectory()
    for pid, being in runners.items():
        d = Path(td.name) / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(b"".join(
            a.encode() + b"\0" for a in (
                "/venv/bin/python3", "/repo/scripts/day_runtime.py",
                "--being", being)))
    saved = cd.oc._PROC_ROOT
    cd.oc._PROC_ROOT = Path(td.name)

    def _undo() -> None:
        cd.oc._PROC_ROOT = saved
        td.cleanup()
    return _undo


class _FakeProc:
    pid = 4242

    def poll(self):
        return None  # "alive"


def _reset():
    cd._children.clear()
    cd._missed.clear()


def main() -> int:
    being = "hearth-probe-unit"
    day = {"enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct", "daily_turn_cap": 4}

    # Save originals to restore.
    orig = {
        "halt": cd.oc.halt_active,
        "manual": cd._manual_session_live,
        "popen": cd.subprocess.Popen,
        "runlogs": cd.RUNLOGS_DIR,
        "drain": cd.oc.drain_commands,
        "mark": cd.oc.mark_processed,
        "read_json": cd.oc.read_json,
        "now_local": cd.oc.now_local,
        "spawn": cd._spawn_day,
        "scpath": cd._session_control_path,
        "pidalive": cd._pid_alive,
    }
    tmp = tempfile.TemporaryDirectory()
    cd.RUNLOGS_DIR = Path(tmp.name)
    # O1: redirect the durable-claim path to the tempdir so _spawn_day's
    # session_control read/write + flock never touch the real vault.
    cd._session_control_path = lambda being: Path(tmp.name) / f"{being}__sc.json"
    try:
        # ---- _spawn_day result enum ----
        # MANUAL_SESSION_LIVE
        _reset()
        cd.oc.halt_active = lambda: False
        cd._manual_session_live = lambda b: True
        r = cd._spawn_day(being, day, "2026-06-14", "")
        check("_spawn_day → MANUAL_SESSION_LIVE",
              r == "MANUAL_SESSION_LIVE" and being not in cd._children,
              f"r={r} child={being in cd._children}")

        # LAUNCH_FAILED (Popen raises)
        _reset()
        cd._manual_session_live = lambda b: False

        def _boom(*a, **k):
            raise OSError("simulated launch failure")
        cd.subprocess.Popen = _boom
        r = cd._spawn_day(being, day, "2026-06-14", "")
        check("_spawn_day → LAUNCH_FAILED",
              r == "LAUNCH_FAILED" and being not in cd._children,
              f"r={r} child={being in cd._children}")

        # HALTED (start_now refuses under HALT, at the spawn level)
        _reset()
        cd.oc.halt_active = lambda: True
        cd.subprocess.Popen = lambda *a, **k: _FakeProc()
        r = cd._spawn_day(being, day, "2026-06-14", "")
        check("_spawn_day → HALTED under HALT (no spawn)",
              r == "HALTED" and being not in cd._children,
              f"r={r} child={being in cd._children}")

        # STARTED
        _reset()
        cd.oc.halt_active = lambda: False
        r = cd._spawn_day(being, day, "2026-06-14", "")
        check("_spawn_day → STARTED",
              r == "STARTED" and being in cd._children,
              f"r={r} child={being in cd._children}")
        _reset()

        # O1: the DURABLE whole-day claim survives a conductor restart. Simulate
        # one — _children is empty, but a LIVE claim sits on disk — and assert
        # _spawn_day refuses a second day (pre-fix it saw only _children and
        # spawned a double day).
        _reset()
        cd.oc.halt_active = lambda: False
        cd._manual_session_live = lambda b: False
        _popen_o1 = []
        cd.subprocess.Popen = lambda *a, **k: (_popen_o1.append(a), _FakeProc())[1]
        scp_o1 = cd._session_control_path(being)
        scp_o1.parent.mkdir(parents=True, exist_ok=True)
        cd.oc.atomic_write_json(scp_o1, {
            "day_run_pid": 999001,
            "day_claim_created_at": "2026-07-17T00:00:00+00:00"})
        undo_o1 = _only_these_days_run({999001: being})  # the orphaned day is alive
        r = cd._spawn_day(being, day, "2026-06-14", "")
        check("_spawn_day → ALREADY_RUNNING on a live durable claim (post-restart, "
              "empty _children; no second day)",
              r == "ALREADY_RUNNING" and being not in cd._children
              and _popen_o1 == [],
              f"r={r} popen={len(_popen_o1)} child={being in cd._children}")

        # The claim's pid is now DEAD (the day finished) — the stale claim is
        # adopted and a fresh day starts, rewriting the claim with the new pid.
        undo_o1()
        undo_o1 = _only_these_days_run({})
        r = cd._spawn_day(being, day, "2026-06-14", "")
        d_o1 = cd.oc.read_json(scp_o1, {})
        check("_spawn_day → STARTED on a dead (stale) claim; the claim is rewritten "
              "with the new pid",
              r == "STARTED" and being in cd._children
              and d_o1.get("day_run_pid") == _FakeProc.pid
              and bool(d_o1.get("day_claim_created_at")),
              f"r={r} claim_pid={d_o1.get('day_run_pid')} "
              f"child={being in cd._children}")

        # Kimi N3: the claim's number is IN USE again — by another program.
        # That is a stale claim, not a running day: the day starts.
        _reset()
        cd.oc.atomic_write_json(scp_o1, {
            "day_run_pid": 999001,
            "day_claim_created_at": "2026-07-17T00:00:00+00:00"})
        undo_o1()
        undo_o1 = _only_these_days_run({})
        (cd.oc._PROC_ROOT / "999001").mkdir()
        (cd.oc._PROC_ROOT / "999001" / "cmdline").write_bytes(
            b"/venv/bin/python3\0/repo/server.py\0")
        r = cd._spawn_day(being, day, "2026-06-14", "")
        check("N3 _spawn_day → STARTED when the claim's number now belongs to "
              "another program (a reused number is a stale claim)",
              r == "STARTED"
              and cd.oc.read_json(scp_o1, {}).get("day_run_pid") == _FakeProc.pid,
              f"r={r}")
        undo_o1()
        _reset()

        # BUG-64: an unsafe program.json key (e.g. "../../x") is refused at the
        # single _spawn_day chokepoint — LAUNCH_FAILED, no Popen, no runlog path.
        cd.oc.halt_active = lambda: False
        cd._manual_session_live = lambda b: False
        _popen_calls = []
        cd.subprocess.Popen = lambda *a, **k: (_popen_calls.append(a), _FakeProc())[1]
        r = cd._spawn_day("../../x", day, "2026-06-14", "")
        check("_spawn_day → LAUNCH_FAILED on an unsafe being name (BUG-64)",
              r == "LAUNCH_FAILED" and "../../x" not in cd._children
              and _popen_calls == [],
              f"r={r} popen_calls={len(_popen_calls)}")
        _reset()

        # ---- last_woken_date set ONLY on STARTED (start_now wiring) ----
        cd.oc.mark_processed = lambda p: None
        cd.oc.now_local = lambda prog=None: datetime(2026, 6, 14, 9, 0)
        cd.oc.read_json = lambda path, default=None: {
            "days": {being: day}, "timezone": "UTC"}
        cd.oc.drain_commands = lambda: [
            (Path("/tmp/x.json"), {"action": "start_now", "being": being})]

        # STARTED → last_woken set
        cd._spawn_day = lambda b, d, dl, mn: "STARTED"
        st = cd._handle_commands({"beings": {}})
        woke = st.get("beings", {}).get(being, {}).get("last_woken_date")
        check("start_now STARTED → last_woken set",
              woke == "2026-06-14", f"last_woken={woke}")

        # MANUAL_SESSION_LIVE → last_woken NOT set
        cd._spawn_day = lambda b, d, dl, mn: "MANUAL_SESSION_LIVE"
        st = cd._handle_commands({"beings": {}})
        woke = st.get("beings", {}).get(being, {}).get("last_woken_date")
        check("start_now MANUAL_SESSION_LIVE → no last_woken",
              woke is None, f"last_woken={woke}")

        # LAUNCH_FAILED → last_woken NOT set
        cd._spawn_day = lambda b, d, dl, mn: "LAUNCH_FAILED"
        st = cd._handle_commands({"beings": {}})
        woke = st.get("beings", {}).get(being, {}).get("last_woken_date")
        check("start_now LAUNCH_FAILED → no last_woken",
              woke is None, f"last_woken={woke}")

        # start_now under HALT → HALTED, no wake
        cd._spawn_day = lambda b, d, dl, mn: "HALTED"
        st = cd._handle_commands({"beings": {}})
        woke = st.get("beings", {}).get(being, {}).get("last_woken_date")
        check("start_now under HALT → no last_woken",
              woke is None, f"last_woken={woke}")

        # BUG-65: start_now must NOT wake a being the Steward has paused (or that
        # has a live floor) — it skips + logs before _spawn_day, mirroring the
        # scheduler.
        _dsw_orig = cd.oc.day_should_wait
        _pause_orig = cd.oc.pause_active
        _floor_orig = cd.oc.floor_active
        _spawn_seen: list = []
        cd._spawn_day = lambda b, d, dl, mn: (_spawn_seen.append(b), "STARTED")[1]
        cd.oc.day_should_wait = lambda b: True          # paused / live floor
        cd.oc.pause_active = lambda b: False
        cd.oc.floor_active = lambda b: False
        try:
            st = cd._handle_commands({"beings": {}})
        finally:
            cd.oc.day_should_wait = _dsw_orig
            cd.oc.pause_active = _pause_orig
            cd.oc.floor_active = _floor_orig
        woke = st.get("beings", {}).get(being, {}).get("last_woken_date")
        check("start_now respects pause/floor → not woken (BUG-65)",
              _spawn_seen == [] and woke is None,
              f"spawned={_spawn_seen} last_woken={woke}")

    finally:
        cd.oc.halt_active = orig["halt"]
        cd._manual_session_live = orig["manual"]
        cd.subprocess.Popen = orig["popen"]
        cd.RUNLOGS_DIR = orig["runlogs"]
        cd.oc.drain_commands = orig["drain"]
        cd.oc.mark_processed = orig["mark"]
        cd.oc.read_json = orig["read_json"]
        cd.oc.now_local = orig["now_local"]
        cd._spawn_day = orig["spawn"]
        cd._session_control_path = orig["scpath"]
        cd._pid_alive = orig["pidalive"]
        tmp.cleanup()

    _test_schema_and_preflight()
    _test_pause_floor()
    _test_start_deferred()
    _test_shutdown_legibility()
    _test_shutdown_reaches_a_surviving_day()
    _test_pid_handle_on_the_real_kernel()
    _test_day_runner_identity()
    _test_shutdown_survives_a_failed_stop_and_a_failed_scan()
    _test_runlog_source()
    _test_also_awake_note()
    _test_ledger_follows_the_runner_day()
    _test_ledger_follows_a_surviving_claim()
    _test_stop_all_reaches_a_surviving_day()
    _test_an_oversized_claim_pid_blocks_no_one()
    _test_plan_stays_off_the_command_line()
    _test_refused_launch_does_not_read_as_an_earlier_day()
    _test_refused_cleanup_does_not_abort_a_newer_session()
    _test_failed_cleanup_retries_the_refusal()
    _test_restart_before_reap_does_not_resurrect_an_earlier_day()
    _test_earlier_log_is_not_this_launch()
    _test_session_end_is_not_this_launch_outcome()
    _test_seed_is_not_this_launch_outcome()
    _test_crash_before_clear_does_not_show_an_older_refusal()
    _test_unlink_failure_does_not_keep_an_old_refusal()
    _test_previous_day_end_does_not_hide_todays_refusal()
    _test_same_pid_different_identity_is_not_this_launch()
    _test_manual_runtime_does_not_finish_a_refused_launch()
    _test_publisher_does_not_borrow_a_different_identity()
    _test_a_wake_time_already_past_is_not_started_on_open()
    _test_one_local_model_at_a_time()
    _test_a_held_day_past_its_wake_drops_the_promise()
    _test_a_dropped_hold_says_the_day_did_not_start()
    _test_session_is_looked_for_again_under_the_lock()
    _test_a_reused_claim_number_is_a_stale_claim()
    _test_a_failed_claim_write_is_noted_and_written_again()

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


def _test_ledger_follows_the_runner_day() -> None:
    """O7: the runner ledgers every turn under the date its day BEGAN (its
    --date). The state the console reads used to total the ledger under the
    CLOCK's date, so a day running past midnight — or one that began yesterday
    and ended today — showed zeros. Now: a running day reads its spawn date, a
    day that ended today reads the date it ran under, an older day reads today
    (zeros: no day today); the date used is published as `day_date`. Hermetic:
    program, session_control reads, the ledger and the state write are faked."""
    from datetime import timezone as _tz

    class _Live:
        def poll(self):
            return None

    prog = {"schema_version": 2, "timezone": "UTC", "armed": False, "days": {
        "cedar": {"enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct"},
        "birch": {"enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct"},
        "alder": {"enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct"}}}
    scps = {
        "cedar": {"date": "2026-10-07", "phase": "at:map"},
        "birch": {"date": "2026-10-07", "phase": "ended", "ended_by": "turn_cap",
                  "ended_at": "2026-10-08T00:30:00+00:00"},
        "alder": {"date": "2026-10-05", "phase": "ended", "ended_by": "complete",
                  "ended_at": "2026-10-05T18:00:00+00:00"},
    }
    asked: list[tuple] = []
    written: list[dict] = []
    real_read_json = cd.oc.read_json

    def _rj(path, default=None):
        if path == cd.oc.PROGRAM_PATH:
            return prog
        p = Path(path)
        if p.name == "session_control.json":
            return dict(scps.get(p.parent.parent.name, {}))
        return real_read_json(path, default)

    def _ledger(being, date):
        asked.append((being, date))
        return {"turns": 7, "total_tokens": 700, "cost_usd": 0.0}

    saved = {k: getattr(cd.oc, k) for k in ("read_json", "now_local",
                                             "ledger_total", "write_state",
                                             "floor_active", "pause_active",
                                             "halt_active")}
    saved_children = dict(cd._children)
    try:
        cd.oc.read_json = _rj
        cd.oc.now_local = lambda prog=None: datetime(2026, 10, 8, 9, 0,
                                                     tzinfo=_tz.utc)
        cd.oc.ledger_total = _ledger
        cd.oc.write_state = lambda out: written.append(out)
        cd.oc.floor_active = lambda b: False
        cd.oc.pause_active = lambda b: False
        cd.oc.halt_active = lambda: False
        cd._children.clear()
        cd._children["cedar"] = cd.Child("cedar", _Live(), "2026-10-07", None)
        cd._assemble_state({"beings": {}})
    finally:
        for k, v in saved.items():
            setattr(cd.oc, k, v)
        cd._children.clear()
        cd._children.update(saved_children)
    dates = dict(asked)
    beings = (written[-1] if written else {}).get("beings", {})
    check("O7 the ledger is read under the runner's date: running past midnight "
          "-> its spawn date; ended today -> the date it ran under; an older day "
          "-> today",
          dates == {"cedar": "2026-10-07", "birch": "2026-10-07",
                    "alder": "2026-10-08"}, f"asked={asked}")
    check("O7 the state publishes that date as day_date, with the day's counts",
          {b: v.get("day_date") for b, v in beings.items()}
          == {"cedar": "2026-10-07", "birch": "2026-10-07", "alder": "2026-10-08"}
          and beings.get("cedar", {}).get("turns_today") == 7,
          f"beings={ {b: (v.get('day_date'), v.get('turns_today')) for b, v in beings.items()} }")


def _test_ledger_follows_a_surviving_claim() -> None:
    """O7, Codex on J3 finding 5: after a Conductor restart a day_runtime that
    survived is in no process-local `_children` map, but it still holds the
    DURABLE day claim (day_run_pid in session_control) and still ledgers under
    the date it began. Post-midnight, with `_children` EMPTY: a live claim reads
    the runner's date (the same liveness rule _spawn_day uses — the claim's pid
    exists); a dead-pid (stale) claim with no end reads today's, as before.
    Hermetic: synthetic pids with _pid_alive faked; no process is signalled."""
    from datetime import timezone as _tz

    live_pid, dead_pid = 424242, 535353
    prog = {"schema_version": 2, "timezone": "UTC", "armed": False, "days": {
        "dogwood": {"enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct"},
        "elm": {"enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct"}}}
    scps = {
        "dogwood": {"date": "2026-10-07", "phase": "at:map",
                    "day_run_pid": live_pid,
                    "day_claim_created_at": "2026-10-07T21:00:00+00:00"},
        "elm": {"date": "2026-10-07", "phase": "at:map",
                "day_run_pid": dead_pid,
                "day_claim_created_at": "2026-10-07T21:00:00+00:00"},
    }
    asked: list[tuple] = []
    written: list[dict] = []
    real_read_json = cd.oc.read_json

    def _rj(path, default=None):
        if path == cd.oc.PROGRAM_PATH:
            return prog
        p = Path(path)
        if p.name == "session_control.json":
            return dict(scps.get(p.parent.parent.name, {}))
        return real_read_json(path, default)

    def _ledger(being, date):
        asked.append((being, date))
        return {"turns": 3, "total_tokens": 300, "cost_usd": 0.0}

    saved = {k: getattr(cd.oc, k) for k in ("read_json", "now_local",
                                             "ledger_total", "write_state",
                                             "floor_active", "pause_active",
                                             "halt_active")}
    saved_alive = cd._pid_alive
    saved_children = dict(cd._children)
    try:
        cd.oc.read_json = _rj
        cd.oc.now_local = lambda prog=None: datetime(2026, 10, 8, 0, 40,
                                                     tzinfo=_tz.utc)
        cd.oc.ledger_total = _ledger
        cd.oc.write_state = lambda out: written.append(out)
        cd.oc.floor_active = lambda b: False
        cd.oc.pause_active = lambda b: False
        cd.oc.halt_active = lambda: False
        undo_runners = _only_these_days_run({live_pid: "dogwood"})
        cd._children.clear()              # a restarted Conductor: no children
        try:
            cd._assemble_state({"beings": {}})
        finally:
            undo_runners()
    finally:
        for k, v in saved.items():
            setattr(cd.oc, k, v)
        cd._pid_alive = saved_alive
        cd._children.clear()
        cd._children.update(saved_children)
    dates = dict(asked)
    beings = (written[-1] if written else {}).get("beings", {})
    check("O7 after a Conductor restart (no children), a surviving day's "
          "durable claim keeps its ledger date past midnight (2026-10-07); a "
          "dead-pid claim reads today's (2026-10-08)",
          dates == {"dogwood": "2026-10-07", "elm": "2026-10-08"}
          and beings.get("dogwood", {}).get("day_date") == "2026-10-07"
          and beings.get("elm", {}).get("day_date") == "2026-10-08",
          f"asked={asked} day_date="
          f"{ {b: v.get('day_date') for b, v in beings.items()} }")
    # Grok's manual review of J3, finding 3: the same day is LIVE for the
    # console too — running true and its own phase, so the card shows it
    # running (with its Stop), not "Not started today" with a Start that the
    # spawn refusal would swallow.
    check("O7 the surviving day reads running with its own phase on the "
          "console; the dead-pid claim reads not running",
          beings.get("dogwood", {}).get("running") is True
          and beings.get("dogwood", {}).get("phase") == "at:map"
          and beings.get("elm", {}).get("running") is False
          and beings.get("elm", {}).get("phase") == "idle",
          f"dogwood={ {k: beings.get('dogwood', {}).get(k) for k in ('running', 'phase')} } "
          f"elm={ {k: beings.get('elm', {}).get(k) for k in ('running', 'phase')} }")


def _test_also_awake_note() -> None:
    """O3: the Conductor's arrival note names ONLY the beings whose autonomous
    day is live right now (a running day_runtime child), never the waking being
    itself, names only — and says nothing when no one else is awake. Before, it
    listed every OTHER enabled being in the program whether or not its day was
    running (and pointed at a "Commons" that is not a place)."""

    class _Live:
        def poll(self):
            return None

    class _Done:
        def poll(self):
            return 0

    # The program and every being's session_control are SYNTHETIC here (never
    # the live program or a real being's file): dogwood holds a live durable
    # claim from a day that survived a Conductor restart; elm a dead one.
    live_pid, dead_pid = 424242, 535353
    prog = {"schema_version": 2, "days": {
        b: {"enabled": True} for b in ("alder", "birch", "cedar", "dogwood",
                                       "elm")}}
    scps = {"dogwood": {"day_run_pid": live_pid},
            "elm": {"day_run_pid": dead_pid}}
    real_read_json = cd.oc.read_json

    def _rj(path, default=None):
        if path == cd.oc.PROGRAM_PATH:
            return prog
        p = Path(path)
        if p.name == "session_control.json":
            return dict(scps.get(p.parent.parent.name, {}))
        return real_read_json(path, default)

    saved = dict(cd._children)
    saved_rj, saved_alive = cd.oc.read_json, cd._pid_alive
    try:
        cd.oc.read_json = _rj
        undo_runners = _only_these_days_run({live_pid: "dogwood"})
        cd._children.clear()
        cd._children["alder"] = cd.Child("alder", _Live(), "2026-10-08", None)
        cd._children["birch"] = cd.Child("birch", _Done(), "2026-10-08", None)
        cd._children["cedar"] = cd.Child("cedar", _Live(), "2026-10-07", None)
        scps_backup = dict(scps)
        scps.clear()                  # first: no survivors anywhere
        try:
            note_a = cd._mail_note("alder")
            note_d = cd._mail_note("dogwood")
            cd._children.clear()
            note_alone = cd._mail_note("alder")
            err = None
        except TypeError as e:          # the pre-O3 (program, being, date) signature
            note_a = note_d = note_alone = None
            err = f"TypeError: {e}"
        check("O3 the note names only beings whose day is LIVE (not the waker, "
              "not a finished day)",
              note_a == "Also awake in the Hearth right now: cedar."
              and note_d == "Also awake in the Hearth right now: alder, cedar.",
              f"note_a={note_a!r} note_d={note_d!r} err={err}")
        check("O3 no one else awake -> no note at all",
              note_alone == "", f"note_alone={note_alone!r} err={err}")
        # Grok's manual review of J3, finding 3: after a Conductor restart the
        # map is EMPTY, but dogwood's day survived (its durable claim is live):
        # it is awake, so the waking being's note names it; the dead claim
        # (elm) is not; the survivor's own note does not name itself.
        scps.update(scps_backup)
        note_survivor = cd._mail_note("alder")
        note_self = cd._mail_note("dogwood")
        check("O3 after a Conductor restart, a surviving day (live durable "
              "claim, no child) is named; a dead claim is not; never the waker",
              note_survivor == "Also awake in the Hearth right now: dogwood."
              and note_self == "",
              f"note_survivor={note_survivor!r} note_self={note_self!r}")
    finally:
        undo_runners()
        cd.oc.read_json, cd._pid_alive = saved_rj, saved_alive
        cd._children.clear()
        cd._children.update(saved)


def _test_stop_all_reaches_a_surviving_day() -> None:
    """Grok's manual review of J3, finding 3: Stop-all (the console's red
    button) stopped only this process's children, so after a Conductor restart
    a surviving day kept running. It now writes stop_requested for every LIVE
    day — this Conductor's children and a surviving durable claim alike (never
    for a dead claim). Hermetic: a tempdir beings root and program, synthetic
    pids, the HALT/arm writers recorded instead of run."""
    import json as _json

    live_pid, dead_pid = 424242, 535353
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        for being, pid in (("dogwood", live_pid), ("elm", dead_pid)):
            mem = root / "beings" / being / "Memory"
            mem.mkdir(parents=True)
            (mem / "session_control.json").write_text(_json.dumps({
                "date": "2026-10-07", "phase": "at:map",
                "day_run_pid": pid}), encoding="utf-8")
        program = root / "program.json"
        program.write_text(_json.dumps({"schema_version": 2, "days": {
            "dogwood": {"enabled": True}, "elm": {"enabled": True}}}),
            encoding="utf-8")
        halts: list = []
        saved = {k: getattr(cd.oc, k) for k in (
            "BEINGS_ROOT", "PROGRAM_PATH", "drain_commands", "engage_halt",
            "mark_processed")}
        saved_cd = {"alive": cd._pid_alive, "arm": cd._persist_armed}
        saved_children = dict(cd._children)
        try:
            cd.oc.BEINGS_ROOT = root / "beings"
            cd.oc.PROGRAM_PATH = program
            cd.oc.drain_commands = lambda: [(root / "cmd-stop-all.json", {
                "action": "stop_all", "issued_by": "steward"})]
            cd.oc.engage_halt = lambda reason=None: halts.append(reason)
            cd.oc.mark_processed = lambda path: None
            cd._persist_armed = lambda value: None
            undo_runners = _only_these_days_run({live_pid: "dogwood"})
            cd._children.clear()              # a restarted Conductor
            try:
                cd._handle_commands({"beings": {}})
            finally:
                undo_runners()
            stops = {b: _json.loads((root / "beings" / b / "Memory"
                                     / "session_control.json")
                                    .read_text(encoding="utf-8"))
                     .get("stop_requested") for b in ("dogwood", "elm")}
        finally:
            for k, v in saved.items():
                setattr(cd.oc, k, v)
            cd._pid_alive = saved_cd["alive"]
            cd._persist_armed = saved_cd["arm"]
            cd._children.clear()
            cd._children.update(saved_children)
    check("stop_all after a Conductor restart writes stop_requested for the "
          "surviving day (live claim) and not for a dead claim",
          halts == ["steward"] and stops == {"dogwood": True, "elm": None},
          f"halts={halts} stops={stops}")


def _test_an_oversized_claim_pid_blocks_no_one() -> None:
    """Codex's confirming pass 4 on J3, finding 2: the arrival note, the console
    and Stop-all read EVERY program member's durable claim (disabled days too),
    and os.kill(pid, 0) raises OverflowError — not an OSError — for a JSON
    integer beyond the platform's pid range. One such malformed claim on a
    DISABLED member made the real _schedule raise before any wake (a healthy,
    due being never woke), the console's state stop assembling, and Stop-all's
    live-day scan raise before any per-being stop. An oversized pid is now an
    invalid claim — not live — like any other malformed pid.

    Grok's post-landing review of J3, finding 2: a JSON `true` passed the int
    guard (a bool is an int in Python) and read as pid 1, which always exists —
    so a disabled member holding it was named in other beings' arrival notes,
    shown running and sent every Stop-all's stop, and could never be woken. A
    boolean is now an invalid claim too.

    Hermetic: a tempdir beings root and program; the REAL _pid_alive (the
    oversized pid fails its conversion and the boolean the type guard, both
    before any syscall; the other members hold no claim or are this
    Conductor's own child, so no process is signalled); the spawn, the state
    write and the HALT/arm writers recorded instead of run."""
    import json as _json
    from datetime import timezone as _tz

    class _Live:
        def poll(self):
            return None

    def _scenario(birch_claim, kills=None) -> dict:
        """alder enabled and due now, birch DISABLED holding `birch_claim` as
        its day_run_pid, cedar a live child of this Conductor: one scheduler
        tick, the console's state, then Stop-all. With `kills`, conductor's
        os.kill is a spy that records every call there and sends nothing."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for being, scp in (("alder", {}),
                               ("birch", {"day_run_pid": birch_claim}),
                               ("cedar", {"phase": "at:map"})):
                mem = root / "beings" / being / "Memory"
                mem.mkdir(parents=True)
                (mem / "session_control.json").write_text(_json.dumps(scp),
                                                          encoding="utf-8")
            program = root / "program.json"
            program.write_text(_json.dumps({
                "schema_version": 2, "timezone": "UTC", "armed": True,
                "days": {
                    "alder": {"enabled": True, "wake": "00:00"},
                    "birch": {"enabled": False, "wake": "00:00"},
                    "cedar": {"enabled": True}}}), encoding="utf-8")
            spawned: list = []
            written: list = []
            halts: list = []
            saved = {k: getattr(cd.oc, k) for k in (
                "BEINGS_ROOT", "PROGRAM_PATH", "now_local", "halt_active",
                "day_should_wait", "ledger_total", "write_state", "floor_active",
                "pause_active", "drain_commands", "engage_halt",
                "mark_processed")}
            saved_cd = {"spawn": cd._spawn_day, "arm": cd._persist_armed,
                        "os": cd.os}
            saved_children = dict(cd._children)
            try:
                if kills is not None:
                    def _spy(pid, sig):
                        kills.append((pid, sig))
                        raise ProcessLookupError(pid)
                    cd.os = _Proxy(os, kill=_spy)
                cd.oc.BEINGS_ROOT = root / "beings"
                cd.oc.PROGRAM_PATH = program
                cd.oc.now_local = lambda prog=None: datetime(
                    2026, 10, 8, 9, 0, tzinfo=_tz.utc)
                cd.oc.halt_active = lambda: False
                cd.oc.day_should_wait = lambda b: False
                cd.oc.ledger_total = lambda b, d: {}
                cd.oc.write_state = lambda out: written.append(out)
                cd.oc.floor_active = lambda b: False
                cd.oc.pause_active = lambda b: False
                cd._spawn_day = lambda b, d, dl, mn: (spawned.append((b, mn)),
                                                      "STARTED")[1]
                cd._children.clear()
                cd._children["cedar"] = cd.Child("cedar", _Live(),
                                                 "2026-10-08", None)

                # 1. the scheduler tick: alder is due, birch is disabled.
                try:
                    state = cd._schedule({"beings": {}})
                    err_sched = None
                except Exception as e:  # noqa: BLE001 — the regression raised here
                    state, err_sched = {}, type(e).__name__
                woke = state.get("beings", {}).get("alder", {}).get(
                    "last_woken_date")

                # 2. the console's state.
                try:
                    cd._assemble_state({"beings": {}})
                    err_state = None
                except Exception as e:  # noqa: BLE001
                    err_state = type(e).__name__
                beings = (written[-1] if written else {}).get("beings", {})
                running = {b: beings.get(b, {}).get("running")
                           for b in ("alder", "birch", "cedar")}

                # 3. Stop-all.
                cd.oc.drain_commands = lambda: [(root / "cmd-stop-all.json", {
                    "action": "stop_all", "issued_by": "steward"})]
                cd.oc.engage_halt = lambda reason=None: halts.append(reason)
                cd.oc.mark_processed = lambda path: None
                cd._persist_armed = lambda value: None
                cd._handle_commands({"beings": {}})
                stops = {b: _json.loads((root / "beings" / b / "Memory"
                                         / "session_control.json")
                                        .read_text(encoding="utf-8"))
                         .get("stop_requested")
                         for b in ("alder", "birch", "cedar")}
            finally:
                for k, v in saved.items():
                    setattr(cd.oc, k, v)
                cd._spawn_day = saved_cd["spawn"]
                cd._persist_armed = saved_cd["arm"]
                cd.os = saved_cd["os"]
                cd._children.clear()
                cd._children.update(saved_children)
        return {"err_sched": err_sched, "spawned": spawned, "woke": woke,
                "err_state": err_state, "running": running, "halts": halts,
                "stops": stops}

    r = _scenario(10 ** 100)
    check("an oversized claim pid on a DISABLED member does not stop the "
          "healthy due member's scheduled wake, and its arrival note still "
          "names the live day",
          r["err_sched"] is None
          and r["spawned"] == [("alder", "Also awake in the Hearth right now: "
                                         "cedar.")]
          and r["woke"] == "2026-10-08",
          f"err={r['err_sched']} spawned={r['spawned']} woke={r['woke']}")
    check("the console's state still assembles: the oversized claim reads not "
          "running, the live day running",
          r["err_state"] is None
          and r["running"] == {"alder": False, "birch": False, "cedar": True},
          f"err={r['err_state']} running={r['running']}")
    check("Stop-all still writes the live day's stop (none for the oversized "
          "claim)",
          r["halts"] == ["steward"]
          and r["stops"] == {"alder": None, "birch": None, "cedar": True},
          f"halts={r['halts']} stops={r['stops']}")
    b = _scenario(True)
    check("a JSON true claim pid on a DISABLED member is no live day: alder "
          "still wakes with a note that does not name birch, birch reads not "
          "running, and Stop-all writes it no stop",
          b["err_sched"] is None
          and b["spawned"] == [("alder", "Also awake in the Hearth right now: "
                                         "cedar.")]
          and b["woke"] == "2026-10-08"
          and b["running"] == {"alder": False, "birch": False, "cedar": True}
          and b["halts"] == ["steward"]
          and b["stops"] == {"alder": None, "birch": None, "cedar": True},
          f"spawned={b['spawned']} running={b['running']} stops={b['stops']}")
    # Codex's confirming pass 6 on J3: a direct spy — the boolean claim is
    # refused before it can reach os.kill at all (as pid 1).
    kills: list = []
    _scenario(True, kills=kills)
    check("the JSON true claim never reaches os.kill (spy over the scheduler, "
          "the console and Stop-all)",
          not any(isinstance(p, bool) for p, _ in kills),
          f"kills={kills}")


def _test_schema_and_preflight() -> None:
    """validate_program v2 + preflight (router), monkeypatched — no real beings,
    no Letta. being_config.load/capability are stubbed so nothing under
    /mnt/vault/beings is read."""
    import orchestra_common as oc
    import orchestra_router as r

    # ---- guard against a silently-degraded run ----
    # MODEL_OPTIONS_PATH is resolved relative to orchestra_common's own location
    # (parent.parent), and model_allowlist() fails OPEN to an empty set when the
    # file can't be read. If that happens the allow-list membership + preflight
    # checks below silently no-op and the suite reports a MISLEADING pass. Assert
    # the allow-list resolves and is populated so the suite FAILS LOUDLY instead
    # of pass-skipping. (A hard guard, not a counted check — leaves the count
    # unchanged on a healthy run.)
    if not (oc.MODEL_OPTIONS_PATH.exists()
            and "ollama/qwen3-vl:30b-a3b-instruct" in oc.model_allowlist()):
        raise RuntimeError(
            "model_options.json not resolvable — the allow-list/preflight checks "
            f"would silently no-op. path={oc.MODEL_OPTIONS_PATH} "
            f"exists={oc.MODEL_OPTIONS_PATH.exists()} "
            f"n_allowed={len(oc.model_allowlist())}. Refusing a misleading pass.")

    # ---- validate_program v2 ----
    good = {"schema_version": 2, "timezone": "UTC", "armed": False,
            "days": {"hearth-probe-x": {"enabled": True, "wake": "09:00",
                                        "model": "ollama/qwen3-vl:30b-a3b-instruct",
                                        "daily_turn_cap": 8,
                                        "daily_cost_ceiling_usd": None,
                                        "places": ["Chamber", "Memory"]}}}
    check("validate_program v2 good → []", oc.validate_program(good) == [],
          str(oc.validate_program(good)))
    bad = {"schema_version": 1, "days": {"hearth-probe-y": {
        "wake": "9am", "model": "ollama/not-real", "places": ["Kitchen"]}}}
    be = oc.validate_program(bad)
    check("validate_program v2 bad → errors",
          any("schema_version" in e for e in be)
          and any("wake" in e for e in be)
          and any("model" in e and "not in model_options" in e for e in be)
          and any("Kitchen" in e for e in be),
          f"{len(be)} errors")

    # ---- optional per-day intention ----
    def _prog_with_intention(intention):
        return {"schema_version": 2, "timezone": "UTC", "armed": False,
                "days": {"hearth-probe-x": {"enabled": True, "wake": "09:00",
                                            "model": "ollama/qwen3-vl:30b-a3b-instruct",
                                            "intention": intention}}}
    check("validate_program: string intention → []",
          oc.validate_program(_prog_with_intention("water the garden")) == [],
          str(oc.validate_program(_prog_with_intention("water the garden"))))
    over = _prog_with_intention("x" * (oc.MAX_INTENTION_CHARS + 1))
    eo = oc.validate_program(over)
    check("validate_program: over-long intention → error",
          any("intention" in e and str(oc.MAX_INTENTION_CHARS) in e for e in eo),
          str(eo))
    en = oc.validate_program(_prog_with_intention(123))
    check("validate_program: non-string intention → error",
          any("intention must be a string" in e for e in en),
          str(en))

    # ---- optional per-day "voice & wording" overrides (string-or-null) ----
    def _prog_with(field, value):
        return {"schema_version": 2, "timezone": "UTC", "armed": False,
                "days": {"hearth-probe-x": {"enabled": True, "wake": "09:00",
                                            "model": "ollama/qwen3-vl:30b-a3b-instruct",
                                            field: value}}}
    for field, cap in (("opening_message", oc.MAX_OPENING_MESSAGE_CHARS),
                       ("pause_message", oc.MAX_PAUSE_MESSAGE_CHARS),
                       ("intention_label", oc.MAX_INTENTION_LABEL_CHARS)):
        ok_forms = all(oc.validate_program(_prog_with(field, v)) == []
                       for v in (None, "", "a custom value"))
        check(f"validate_program: {field} accepts null/blank/string → []",
              ok_forms, f"{field}: null/''/valid all accepted")
        en2 = oc.validate_program(_prog_with(field, 123))
        check(f"validate_program: non-string {field} → error",
              any(f"{field} must be a string" in e for e in en2), str(en2))
        eo2 = oc.validate_program(_prog_with(field, "x" * (cap + 1)))
        check(f"validate_program: over-cap {field} → error",
              any(field in e and str(cap) in e for e in eo2), str(eo2))

    # ---- preflight (stub being_config + liveness/halt) ----
    # Every preflight below looks a price up, and none of them may read the
    # DEPLOYED table (a hermetic file reads nothing in the live house). So the
    # block's own table is a missing one — and THAT is what orig["prices_path"]
    # holds, so a case that swaps a table in and "puts the original back" stays
    # off the live file as well. The live path returns in the finally.
    live_prices_path = oc.PRICES_PATH
    oc.PRICES_PATH = Path("/nonexistent/__no_prices__.json")
    orig = {"load": r.being_config.load, "cap": r.being_config.capability,
            "alive": r._conductor_alive, "halt": oc.halt_active,
            "prices_path": oc.PRICES_PATH}
    try:
        r._conductor_alive = lambda: True
        oc.halt_active = lambda: False

        # no autonomy capability → hard block
        r.being_config.load = lambda b: {"schema_version": 1, "status": "active"}
        r.being_config.capability = lambda b, name, default=False: False
        pf = r._preflight({"days": {"hearth-probe-x": {
            "enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct"}}})
        # The blocker's words name the switch and where it is (N6, 2026-10-09):
        # the console shows this line to the Steward as it is.
        check("preflight: no autonomy → hard block",
              any("autonomous sessions are off" in x
                  and "Well-Being Center" in x for x in pf["blockers"]),
              str(pf["blockers"]))

        # model off allow-list → hard block (capability present)
        r.being_config.capability = lambda b, name, default=False: True
        pf = r._preflight({"days": {"hearth-probe-x": {
            "enabled": True, "model": "ollama/not-a-real-model"}}})
        check("preflight: model off allow-list → hard block",
              any("not in model_options" in x for x in pf["blockers"]),
              str(pf["blockers"]))

        # P3-price (the closure audit of 2026-10-09, "Unpriced handle
        # warning"): a day on a paid (API) model whose handle has no row in
        # the price table spends real money while every turn's estimate reads
        # $0 (orchestra_common.estimate_cost) — the ledger shows $0 and the
        # hard-$ ceiling can never fire. The preflight said so only when that
        # day ALSO set a ceiling; a plan with no ceiling was accepted in
        # silence. One plain sentence now, ceiling or not, and it says what to
        # do. A warning, never a refusal. Decoupled from the live prices.json:
        # every price read here is a tempdir file or a path that is not there.
        api_model = "anthropic/claude-haiku-4-5"
        if api_model not in oc.model_allowlist():       # the menu moved on
            api_model = sorted(h for h in oc.model_allowlist()
                               if oc.is_api_model_handle(h))[0]
        no_price = (f"hearth-probe-x: this day runs on {api_model}, which has "
                    "no price in the price table — its cost will read $0 "
                    "whatever it spends")
        add_it = ("; add the model's price before running the day "
                  "(docs/design/PRICES.md)")
        want_capped = (no_price + ", so the day's cost ceiling can never stop "
                       "it" + add_it)
        want_open = no_price + add_it

        def _price_warnings(day: dict, prices=None) -> dict:
            """_preflight of one enabled hearth-probe-x day against a price
            table holding exactly `prices` (None: no table at all)."""
            with tempfile.TemporaryDirectory() as ptd:
                oc.PRICES_PATH = Path(ptd) / "prices.json"
                if prices is not None:
                    oc.atomic_write_json(oc.PRICES_PATH, prices)
                try:
                    return r._preflight({"days": {"hearth-probe-x": dict(
                        {"enabled": True}, **day)}})
                finally:
                    oc.PRICES_PATH = orig["prices_path"]

        def _about_price(pf: dict) -> list:
            return [w for w in pf["warnings"] if "price" in w]

        pf = _price_warnings({"model": api_model,
                              "daily_cost_ceiling_usd": 5.0})
        check("preflight P3-price: a paid model with no price row and a cost "
              "ceiling → the plain sentence (the ceiling can never stop the "
              "day), no blocker",
              _about_price(pf) == [want_capped] and not pf["blockers"],
              f"warnings={pf['warnings']} blockers={pf['blockers']}")
        pf = _price_warnings({"model": api_model})
        check("preflight P3-price: the same with NO cost ceiling → still told "
              "(it was silent), no blocker",
              _about_price(pf) == [want_open] and not pf["blockers"],
              f"warnings={pf['warnings']} blockers={pf['blockers']}")
        pf_other = _price_warnings(
            {"model": api_model, "daily_cost_ceiling_usd": 5.0},
            prices={"some/other-model": {"in_per_1k": 0.001,
                                         "out_per_1k": 0.002}})
        pf_zero = _price_warnings({"model": api_model,
                                   "daily_cost_ceiling_usd": 0})
        check("preflight P3-price: a table that prices only OTHER models "
              "still warns; a zero ceiling gets the sentence without the "
              "'can never stop it' claim (a $0 ceiling ends a day at once)",
              _about_price(pf_other) == [want_capped]
              and _about_price(pf_zero) == [want_open],
              f"other={pf_other['warnings']} zero={pf_zero['warnings']}")
        pf_priced = _price_warnings(
            {"model": api_model, "daily_cost_ceiling_usd": 5.0},
            prices={api_model: {"in_per_1k": 0.001, "out_per_1k": 0.005}})
        pf_local = _price_warnings({"model": "ollama/qwen3-vl:30b-a3b-instruct",
                                    "daily_cost_ceiling_usd": 5.0})
        pf_off = _price_warnings({"model": api_model, "enabled": False})
        check("preflight P3-price: no warning for a priced model, a local "
              "model (free by convention) or a day that is switched off",
              _about_price(pf_priced) == [] and _about_price(pf_local) == []
              and _about_price(pf_off) == [],
              f"priced={pf_priced['warnings']} local={pf_local['warnings']} "
              f"off={pf_off['warnings']}")

        # clean program → passes (no blockers)
        pf = r._preflight({"days": {"hearth-probe-x": {
            "enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct"}}})
        check("preflight: clean program → no blockers",
              pf["blockers"] == [], str(pf["blockers"]))

        # O-OPEN-4: the day plan's model differs from the model the being lives
        # on (the manifest's record) → ONE plain warning sentence, never a
        # blocker. The day will move the being and leave it there (P2-O2).
        want = ("hearth-probe-x: this day runs on ollama/qwen3-vl:30b-a3b-instruct, but "
                "hearth-probe-x lives on ollama/mistral-small:24b — starting the "
                "day moves hearth-probe-x onto ollama/qwen3-vl:30b-a3b-instruct, and "
                "hearth-probe-x stays on it after the day")
        r.being_config.load = lambda b: {
            "schema_version": 1, "status": "active",
            "runtime": {"model": "ollama/mistral-small:24b"}}
        prog_o4 = {"days": {"hearth-probe-x": {
            "enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct"}}}
        pf = r._preflight(prog_o4)
        check("preflight O-OPEN-4: plan model != the model the being lives on → "
              "the plain warning sentence, no blocker",
              want in pf["warnings"] and pf["blockers"] == [],
              f"warnings={pf['warnings']} blockers={pf['blockers']}")
        r.being_config.load = lambda b: {
            "schema_version": 1, "status": "active",
            "runtime": {"model": "ollama/qwen3-vl:30b-a3b-instruct"}}
        pf_same = r._preflight(prog_o4)
        r.being_config.load = lambda b: {"schema_version": 1, "status": "active"}
        pf_none = r._preflight(prog_o4)
        check("preflight O-OPEN-4: same model, or no recorded model → no warning",
              not any("lives on" in w for w in pf_same["warnings"])
              and not any("lives on" in w for w in pf_none["warnings"]),
              f"same={pf_same['warnings']} none={pf_none['warnings']}")

        # ... and the ARM response carries it (POST /arm, typed confirm), with
        # the program read from a tempdir and the command spool captured.
        from unittest import mock as _mock
        from fastapi import FastAPI as _FastAPI
        from fastapi.testclient import TestClient as _TC
        r.being_config.load = lambda b: {
            "schema_version": 1, "status": "active",
            "runtime": {"model": "ollama/mistral-small:24b"}}
        with tempfile.TemporaryDirectory() as _td:
            _prog_path = Path(_td) / "program.json"
            oc.atomic_write_json(_prog_path, dict(prog_o4, schema_version=2,
                                                  armed=False))
            _spool: list = []
            with _mock.patch.object(oc, "PROGRAM_PATH", _prog_path), \
                    _mock.patch.object(oc, "enqueue_command",
                                       lambda *a, **k: _spool.append(a) or "n"):
                _app = _FastAPI()
                _app.include_router(r.create_orchestra_router(),
                                    prefix="/api/orchestra")
                _resp = _TC(_app).post("/api/orchestra/arm",
                                       json={"confirm": "ARM ORCHESTRA"})
        check("arm O-OPEN-4: the arm response carries the sentence (never a "
              "refusal)",
              _resp.status_code == 200 and want in _resp.json().get("warnings", [])
              and _spool == [("arm",)],
              f"{_resp.status_code} {_resp.text[:300]}")

        # P3-price on the Steward's two surfaces: the day-plan SAVE answers
        # 200, saves, and carries the sentence (a warning never refuses a
        # save); the ARM response carries it too — beside the model-change
        # sentence when both apply, as two separate notes. The program, the
        # price table (absent) and the command spool are a tempdir / captured.
        moved = (f"hearth-probe-x: this day runs on {api_model}, but "
                 "hearth-probe-x lives on ollama/mistral-small:24b — starting "
                 f"the day moves hearth-probe-x onto {api_model}, and "
                 "hearth-probe-x stays on it after the day")
        with tempfile.TemporaryDirectory() as _td:
            _prog_path = Path(_td) / "program.json"
            _spool = []
            with _mock.patch.object(oc, "PROGRAM_PATH", _prog_path), \
                    _mock.patch.object(oc, "PRICES_PATH",
                                       Path(_td) / "prices.json"), \
                    _mock.patch.object(oc, "enqueue_command",
                                       lambda *a, **k: _spool.append(a) or "n"):
                _app = _FastAPI()
                _app.include_router(r.create_orchestra_router(),
                                    prefix="/api/orchestra")
                _client = _TC(_app)
                _save = _client.put("/api/orchestra/program", json={"program": {
                    "schema_version": 2, "timezone": "UTC",
                    "days": {"hearth-probe-x": {"enabled": True,
                                                "model": api_model}}}})
                _saved = oc.read_json(_prog_path, {})
                _arm = _client.post("/api/orchestra/arm",
                                    json={"confirm": "ARM ORCHESTRA"})
        _sj = _save.json() if _save.status_code == 200 else {}
        check("save P3-price: PUT /program answers 200, saves the plan and "
              "carries the sentence — a warning, never a refusal",
              _sj.get("ok") is True and want_open in _sj.get("warnings", [])
              and _sj.get("blockers") == []
              and _saved.get("days", {}).get("hearth-probe-x", {})
              .get("model") == api_model,
              f"{_save.status_code} {_save.text[:400]}")
        _aw = _arm.json().get("warnings", []) if _arm.status_code == 200 else []
        check("arm P3-price: the arm response carries it too, beside the "
              "model-change sentence — two separate notes, no refusal",
              _arm.status_code == 200 and want_open in _aw and moved in _aw
              and _spool == [("reload",), ("arm",)],
              f"{_arm.status_code} {_arm.text[:500]} spool={_spool}")
    finally:
        r.being_config.load = orig["load"]
        r.being_config.capability = orig["cap"]
        r._conductor_alive = orig["alive"]
        oc.halt_active = orig["halt"]
        oc.PRICES_PATH = live_prices_path


def _test_shutdown_legibility() -> None:
    """_shutdown's hard-kill boundary is legible: a child still alive when the
    conductor exits gets a DISTINCT journal line ('STILL RUNNING at conductor
    exit') AND a line in its own day log, because KillMode=mixed SIGKILLs the
    unit's remaining processes the moment the conductor exits — a hard, mid-turn
    end that previously looked identical to a clean stop. A child that exits on
    SIGTERM must NOT get the hard-kill line. Fully monkeypatched: no processes,
    no sleeps, no state/beings writes."""
    import io
    from types import SimpleNamespace as NS

    class _ExitsOnTerm:
        pid = 111

        def __init__(self):
            self._terminated = False
            self.returncode = None

        def poll(self):
            if self._terminated:
                self.returncode = 0
                return 0
            return None

        def terminate(self):
            self._terminated = True

    class _NeverDies:
        pid = 222
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            pass

    logged: list[str] = []
    orig = {"grace": cd.SHUTDOWN_GRACE_SECONDS, "time": cd.time, "log": cd.log,
            "stop": cd._graceful_stop_being, "read_state": cd.oc.read_state,
            "write_state": cd.oc.write_state,
            "scpath": cd._session_control_path,
            "program": cd.oc.PROGRAM_PATH}
    _reset()
    clean_fh, stuck_fh = io.StringIO(), io.StringIO()
    sc_tmp = tempfile.TemporaryDirectory()
    try:
        cd.SHUTDOWN_GRACE_SECONDS = 0
        cd.time = NS(monotonic=orig["time"].monotonic, sleep=lambda s: None)
        cd.log = lambda msg: logged.append(msg)
        cd._graceful_stop_being = lambda b: None
        cd.oc.read_state = lambda: {}
        cd.oc.write_state = lambda st: None
        # The reap after the stop clears each exited child's durable day claim
        # (_clear_day_claim) under a session_control lock: keep that in a
        # tempdir — never a lock file under the live beings tree.
        cd._session_control_path = lambda b: Path(sc_tmp.name) / f"{b}__sc.json"
        # The shutdown also reads the program for every live day
        # (_live_days): an absent program in the tempdir, never the live one.
        cd.oc.PROGRAM_PATH = Path(sc_tmp.name) / "program.json"

        cd._children["clean-exit"] = cd.Child(
            "clean-exit", _ExitsOnTerm(), "2026-06-14", clean_fh)
        cd._children["stuck-day"] = cd.Child(
            "stuck-day", _NeverDies(), "2026-06-14", stuck_fh)
        cd._shutdown()

        hard = [m for m in logged if "STILL RUNNING at conductor exit" in m]
        check("shutdown: stuck child gets ONE distinct hard-kill journal line",
              len(hard) == 1 and "stuck-day" in hard[0], f"hard={hard}")
        check("shutdown: clean-exiting child gets NO hard-kill line",
              not any("clean-exit" in m for m in hard), f"hard={hard}")
        check("shutdown: stuck child's own day log records the hard kill",
              "day hard-killed at service stop" in stuck_fh.getvalue()
              and "daybook is left intact" in stuck_fh.getvalue(),
              f"fh={stuck_fh.getvalue()!r}")
    finally:
        cd.SHUTDOWN_GRACE_SECONDS = orig["grace"]
        cd.time = orig["time"]
        cd.log = orig["log"]
        cd._graceful_stop_being = orig["stop"]
        cd.oc.read_state = orig["read_state"]
        cd.oc.write_state = orig["write_state"]
        cd._session_control_path = orig["scpath"]
        cd.oc.PROGRAM_PATH = orig["program"]
        sc_tmp.cleanup()
        _reset()


class _Proxy:
    """A stand-in for one of conductor's module globals (`os`, `signal`): the
    named attributes are replaced, every other one is the real module's."""

    def __init__(self, real, **fake) -> None:
        self._real, self._fake = real, fake

    def __getattr__(self, name):
        if name in self._fake:
            return self._fake[name]
        return getattr(self._real, name)


class _FakeHost:
    """Synthetic processes for the shutdown tests: a fake /proc (each live
    process's command line in a tempdir) and conductor's os.kill,
    os.pidfd_open, os.close, signal.pidfd_send_signal and select.poll answered
    from a process table. A pidfd is bound to the PROCESS it was opened on,
    not to its number — as the kernel's is — so a process that ends and has
    its number reused is never confused with the newcomer. Signals are
    recorded as (pid, signal, receiving process's name, clock), never sent.

    A process is "running"; then, once it has exited but nothing has collected
    it yet, a "zombie"; then "gone". What the zombie state models is the
    kernel's own behaviour (checked on the real one by
    _test_pid_handle_on_the_real_kernel): the process keeps its number, so the
    number cannot be reused; its command line reads empty; signal 0 still
    SUCCEEDS for it, by number and through a pidfd alike; and a pidfd on it
    polls readable (POLLIN). Once gone, a pidfd on it polls POLLIN|POLLHUP and
    a signal through it is ESRCH."""

    def __init__(self, proc_root: Path, now) -> None:
        self.proc_root, self.now = proc_root, now
        self.by_pid: dict = {}          # pid -> the process holding it now
        self.fds: dict = {}             # open fake pidfd -> its process
        self.next_fd = 9000
        self.signals: list = []
        self.closed: list = []
        self.pidfd_ok = True            # False: this host has no pidfd

    def start(self, pid: int, name: str, argv: list) -> None:
        self.by_pid[pid] = {"pid": pid, "name": name, "state": "running"}
        d = self.proc_root / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        (d / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))

    def exit(self, pid: int) -> None:
        """The process ends and is NOT collected: a zombie (see the class)."""
        proc = self.by_pid.get(pid)
        if proc is not None and proc["state"] == "running":
            proc["state"] = "zombie"
            (self.proc_root / str(pid) / "cmdline").write_bytes(b"")

    def end(self, pid: int) -> None:
        """The process ends and is collected: gone, its number free again."""
        proc = self.by_pid.pop(pid, None)
        if proc is not None:
            proc["state"] = "gone"
        (self.proc_root / str(pid) / "cmdline").unlink(missing_ok=True)

    def _record(self, proc, sig) -> None:
        if sig:
            self.signals.append((proc["pid"], sig, proc["name"], self.now()))

    def kill(self, pid, sig):
        proc = self.by_pid.get(pid)     # a zombie still holds its number
        if proc is None:
            raise ProcessLookupError(pid)
        self._record(proc, sig)

    def pidfd_open(self, pid, flags=0):
        if not self.pidfd_ok:
            raise OSError(errno.ENOSYS, "pidfd_open")
        proc = self.by_pid.get(pid)
        if proc is None:
            raise ProcessLookupError(pid)
        fd, self.next_fd = self.next_fd, self.next_fd + 1
        self.fds[fd] = proc
        return fd

    def pidfd_send_signal(self, fd, sig, siginfo=None, flags=0):
        proc = self.fds.get(fd)
        if proc is None:
            raise OSError(errno.EBADF, "pidfd_send_signal")
        if proc["state"] == "gone":
            raise ProcessLookupError(proc["pid"])
        self._record(proc, sig)         # running OR a zombie: no error

    def poll(self):
        """conductor's select.poll(): a poller answering from the table."""
        host = self

        class _Poller:
            def __init__(self) -> None:
                self._fds: list = []

            def register(self, fd, eventmask=select.POLLIN) -> None:
                self._fds.append(fd)

            def poll(self, timeout=None) -> list:
                out = []
                for fd in self._fds:
                    proc = host.fds.get(fd)
                    if proc is None:
                        out.append((fd, select.POLLNVAL))
                    elif proc["state"] == "zombie":
                        out.append((fd, select.POLLIN))
                    elif proc["state"] == "gone":
                        out.append((fd, select.POLLIN | select.POLLHUP))
                return out
        return _Poller()

    def close(self, fd):
        self.closed.append(fd)          # every close asked for, in order
        if fd in self.fds:
            del self.fds[fd]
            return None
        return os.close(fd)             # a real descriptor: the real call

    def install(self) -> dict:
        # getattr: this harness also runs against a conductor that never
        # polls (the one before P3-survivor — the red half of that fix),
        # which has no `select` to save.
        saved = {"os": cd.os, "signal": cd.signal, "proc": cd._PROC_ROOT,
                 "oc_proc": cd.oc._PROC_ROOT,
                 "select": getattr(cd, "select", None)}
        cd.os = _Proxy(os, kill=self.kill, pidfd_open=self.pidfd_open,
                       close=self.close)
        cd.signal = _Proxy(signal, pidfd_send_signal=self.pidfd_send_signal)
        cd.select = _Proxy(select, poll=self.poll)
        cd._PROC_ROOT = self.proc_root
        cd.oc._PROC_ROOT = self.proc_root   # N3: the claim rule reads it too
        return saved

    @staticmethod
    def uninstall(saved: dict) -> None:
        cd.os, cd.signal, cd._PROC_ROOT = (saved["os"], saved["signal"],
                                           saved["proc"])
        cd.oc._PROC_ROOT = saved["oc_proc"]
        if saved["select"] is None:
            del cd.select
        else:
            cd.select = saved["select"]


def _runner_argv(being: str) -> list:
    """The command line _spawn_day launches a day with (routing only)."""
    return ["/venv/bin/python3", "/repo/scripts/day_runtime.py",
            "--being", being,
            "--date", "2026-10-07",
            "--spawned-at", "2026-10-07T21:00:00+00:00",
            "--plan-fd", "7"]


_OTHER_ARGV = ["/venv/bin/python3", "/repo/server.py"]


def _not_quite_runner_argv(being: str) -> list:
    """A command line that names day_runtime.py and the being — so the day
    claim reads live (orchestra_common.day_claim_live) — but is not the launch
    _spawn_day emits (the runner is not in the script position), so the
    stricter check taken before anything is waited on or signalled
    (_is_day_runtime) refuses it."""
    return ["/venv/bin/python3", "/repo/worker.py",
            "/repo/scripts/day_runtime.py", "--being", being]


def _test_shutdown_reaches_a_surviving_day() -> None:
    """Grok's post-landing review of J3, finding 1: _shutdown — the path a
    `systemctl restart hearth-conductor` runs — stopped and waited for this
    process's children only. A day that survived an earlier Conductor (a live
    durable claim, no child of ours, `running: true` on the console) got no
    stop_requested and no wait: the Conductor exited at once, KillMode=mixed
    then SIGKILLed the day mid-turn, and the journal never said so. Now every
    live day gets the stop; a survivor is waited out within the same grace,
    sent SIGTERM at the deadline and named at the hard-kill boundary.

    Codex's confirming pass 6 on J3, finding 1: the deadline SIGTERM went to
    the pid NUMBER after the identity check, so a survivor that ended between
    the check and the signal had its reused number signalled — another
    process. A survivor is now held by a pidfd taken before its identity is
    checked, and polled and signalled through it; with no pidfd it gets the
    stop but is never waited on or signalled (no numeric kill).

    Codex's confirming pass 7 on J3, the first LOW it left (P3-survivor,
    2026-10-09): signal 0 through a pidfd also succeeds for a survivor that
    has exited but is not collected yet — a zombie — so the shutdown waited
    out the whole grace on a day that had already finished, sent it SIGTERM
    and wrote that it was "still running" and hard-killed. A survivor has
    ended once its pidfd polls readable. The second LOW: the survivors'
    pidfds were closed only on the normal way out — they are closed when the
    shutdown raises, too. The independent review of 2026-10-09 (finding 3):
    that cleanup began only AFTER every pidfd had been acquired, so a failure
    during acquisition (a log line that cannot be written, an identity check
    that raises) still left one open; each pidfd is now owned by the
    shutdown's cleanup from the moment it exists (cases I and J).

    Hermetic: a tempdir beings root, program and runlogs; a fake host (fake
    /proc command lines; os.kill, pidfds, pidfd signals and pidfd polls
    answered from a process table, recorded and never sent); a fake clock.
    The identity check and the signal path are the real ones."""
    import json as _json
    from types import SimpleNamespace as NS

    grace = 10

    def _run(claims: dict, setup, on_sleep=None, on_log=None,
             after_identity=None) -> dict:
        """One _shutdown with NO children over a fresh home and fake host:
        each being in `claims` holds a live-looking claim on its pid.
        `after_identity` runs on the host right after each (real) command-line
        identity check. An exception out of the shutdown comes back as its
        TYPE name under "err" (None: it returned)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for being, pid in claims.items():
                mem = root / "beings" / being / "Memory"
                mem.mkdir(parents=True)
                (mem / "session_control.json").write_text(_json.dumps({
                    "date": "2026-10-07", "phase": "at:map",
                    "day_run_pid": pid}), encoding="utf-8")
            (root / "program.json").write_text(_json.dumps({
                "schema_version": 2,
                "days": {b: {"enabled": True} for b in claims}}),
                encoding="utf-8")
            (root / "runlogs").mkdir()
            clock = {"t": 0.0}
            host = _FakeHost(root / "proc", lambda: clock["t"])
            setup(host)
            logged: list = []

            def _sleep(s):
                clock["t"] += s
                if on_sleep:
                    on_sleep(host)

            def _log(msg):
                logged.append(msg)
                if on_log:
                    on_log(host, msg)

            saved_oc = {k: getattr(cd.oc, k) for k in (
                "BEINGS_ROOT", "PROGRAM_PATH", "read_state", "write_state")}
            saved_cd = {k: getattr(cd, k) for k in (
                "RUNLOGS_DIR", "SHUTDOWN_GRACE_SECONDS", "time", "log",
                "_is_day_runtime")}
            saved_children = dict(cd._children)
            saved_host = host.install()
            try:
                if after_identity is not None:
                    real_identity = saved_cd["_is_day_runtime"]

                    def _identity(pid, being):
                        ok = real_identity(pid, being)
                        after_identity(host)
                        return ok
                    cd._is_day_runtime = _identity
                cd.oc.BEINGS_ROOT = root / "beings"
                cd.oc.PROGRAM_PATH = root / "program.json"
                cd.oc.read_state = lambda: {}
                cd.oc.write_state = lambda st: None
                cd.RUNLOGS_DIR = root / "runlogs"
                cd.SHUTDOWN_GRACE_SECONDS = grace
                cd.time = NS(monotonic=lambda: clock["t"], sleep=_sleep)
                cd.log = _log
                cd._children.clear()              # a restarted Conductor
                try:
                    cd._shutdown()
                    err = None
                except Exception as ex:  # noqa: BLE001 — case H injects one
                    err = type(ex).__name__
                stops = {b: _json.loads((root / "beings" / b / "Memory"
                                         / "session_control.json")
                                        .read_text(encoding="utf-8"))
                         .get("stop_requested") for b in claims}
                day_logs = {}
                for b in claims:
                    p = root / "runlogs" / f"{b}__2026-10-07.log"
                    day_logs[b] = p.read_text(encoding="utf-8") \
                        if p.exists() else ""
            finally:
                _FakeHost.uninstall(saved_host)
                for k, v in saved_oc.items():
                    setattr(cd.oc, k, v)
                for k, v in saved_cd.items():
                    setattr(cd, k, v)
                cd._children.clear()
                cd._children.update(saved_children)
            return {"stops": stops, "waited": clock["t"], "logged": logged,
                    "hard": [m for m in logged
                             if "STILL RUNNING at conductor exit" in m],
                    "signals": list(host.signals), "open": list(host.fds),
                    "closed": list(host.closed), "day_logs": day_logs,
                    "err": err}

    term = signal.SIGTERM
    exits_pid, stuck_pid, reused_pid = 424242, 535353, 646464

    # A. dogwood's runner ends during the grace; elm's never does; fir's
    #    claim names a pid held by a program that is not the launch a day is
    #    started with (N3: a number reused by a plainly different program is
    #    not a live day at all — case K).
    def _setup_a(host):
        host.start(exits_pid, "dogwood runner", _runner_argv("dogwood"))
        host.start(stuck_pid, "elm runner", _runner_argv("elm"))
        host.start(reused_pid, "another program",
                   _not_quite_runner_argv("fir"))

    a = _run({"dogwood": exits_pid, "elm": stuck_pid, "fir": reused_pid},
             _setup_a, on_sleep=lambda host: host.end(exits_pid))
    fir_said = any(m.startswith("fir:") and "nothing to wait on" in m
                   for m in a["logged"])

    # B. only that claim: stopped, but no wait and no signal.
    b = _run({"fir": reused_pid},
             lambda host: host.start(reused_pid, "another program",
                                     _not_quite_runner_argv("fir")))

    # K. Kimi N3: the claim's number now belongs to a plainly different
    #    program. That is a stale claim, not a live day: it gets no stop,
    #    nothing is opened on the number, nothing is waited on or signalled.
    k = _run({"fir": reused_pid},
             lambda host: host.start(reused_pid, "another program",
                                     _OTHER_ARGV))

    # C. elm's runner ends at the deadline — after its check, before the
    #    signal — and its number is given to another program at once.
    def _swap_at_deadline(host, msg):
        if msg.startswith("elm: still running at grace deadline"):
            host.end(stuck_pid)
            host.start(stuck_pid, "another program", _OTHER_ARGV)

    c = _run({"elm": stuck_pid},
             lambda host: host.start(stuck_pid, "elm runner",
                                     _runner_argv("elm")),
             on_log=_swap_at_deadline)

    # D. no pidfd on this host: elm still gets the stop, but nothing waits on
    #    it or signals it — never a kill by number.
    def _setup_d(host):
        host.pidfd_ok = False
        host.start(stuck_pid, "elm runner", _runner_argv("elm"))

    d = _run({"elm": stuck_pid}, _setup_d)

    # E. elm's runner ends right after its command line was read, and its
    #    number goes to another program at once: the handle, taken BEFORE the
    #    read, still points at the ended runner — nothing is followed and
    #    nothing is signalled. (A handle opened after the read would bind the
    #    newcomer and signal it at the deadline.)
    def _swap_after_read(host):
        if host.by_pid.get(stuck_pid, {}).get("name") == "elm runner":
            host.end(stuck_pid)
            host.start(stuck_pid, "another program", _OTHER_ARGV)

    e = _run({"elm": stuck_pid},
             lambda host: host.start(stuck_pid, "elm runner",
                                     _runner_argv("elm")),
             after_identity=_swap_after_read)

    # F. elm's runner finishes its day during the grace and nothing has
    #    collected it yet: a zombie. Its number is still taken and signal 0
    #    still succeeds for it — but it has ENDED.
    f = _run({"elm": stuck_pid},
             lambda host: host.start(stuck_pid, "elm runner",
                                     _runner_argv("elm")),
             on_sleep=lambda host: host.exit(stuck_pid))

    # G. elm's runner had already finished, uncollected, before the shutdown
    #    began: its claim's number still answers signal 0, but its command
    #    line reads empty, so the claim is stale (N3) — no day to stop or
    #    follow.
    def _setup_g(host):
        host.start(stuck_pid, "elm runner", _runner_argv("elm"))
        host.exit(stuck_pid)

    g = _run({"elm": stuck_pid}, _setup_g)

    # H. something unexpected raises while the shutdown is following elm's
    #    runner (here: the wait itself). The shutdown does not swallow it —
    #    but the pidfd it opened on the runner is closed on the way out.
    def _raise_in_the_wait(host):
        raise RuntimeError("synthetic failure during the shutdown wait")

    h = _run({"elm": stuck_pid},
             lambda host: host.start(stuck_pid, "elm runner",
                                     _runner_argv("elm")),
             on_sleep=_raise_in_the_wait)

    # I, J. The independent review of 2026-10-09 (finding 3): the failure can
    #    come earlier — while the survivors' pidfds are still being ACQUIRED,
    #    before the stop-and-wait (and its cleanup) has begun. Two days
    #    survived: elm's runner is followed (its pidfd opened and kept); fir's
    #    claim names a number another program now holds.
    def _two_survivors(host):
        host.start(stuck_pid, "elm runner", _runner_argv("elm"))
        host.start(reused_pid, "another program",
                   _not_quite_runner_argv("fir"))

    # I. fir's pidfd is opened, its identity check fails, it is closed — and
    #    the line that says so cannot be written (the journal pipe is gone).
    #    elm's pidfd, already collected, must not be left open.
    def _log_fails_for_fir(host, msg):
        if msg.startswith("fir:"):
            raise BrokenPipeError(errno.EPIPE, "synthetic journal write failure")

    i = _run({"elm": stuck_pid, "fir": reused_pid}, _two_survivors,
             on_log=_log_fails_for_fir)

    # J. the identity check itself fails on fir — while fir's pidfd is open
    #    and belongs to no collection yet. Neither it nor elm's may leak.
    identity_calls = {"n": 0}

    def _identity_fails_on_the_second(host):
        identity_calls["n"] += 1
        if identity_calls["n"] == 2:
            raise RuntimeError("synthetic failure in the identity check")

    j = _run({"elm": stuck_pid, "fir": reused_pid}, _two_survivors,
             after_identity=_identity_fails_on_the_second)

    # A poll that cannot answer (it raises) leaves the signal-0 answer
    # standing: alive() never raises into the shutdown's wait.
    with tempfile.TemporaryDirectory() as td:
        host = _FakeHost(Path(td) / "proc", lambda: 0.0)
        host.start(stuck_pid, "elm runner", _runner_argv("elm"))
        saved_host = host.install()
        try:
            def _no_poll():
                raise OSError(errno.ENOSYS, "poll")
            cd.select = _Proxy(select, poll=_no_poll)
            handle = cd._PidHandle(stuck_pid)
            try:
                no_poll = {"running": handle.alive()}
                host.end(stuck_pid)
                no_poll["gone"] = handle.alive()
            except Exception as ex:  # noqa: BLE001 — the regression raised
                no_poll = {"raised": type(ex).__name__}
            handle.close()
        finally:
            _FakeHost.uninstall(saved_host)

    check("shutdown with no children: every live day gets stop_requested — "
          "the surviving days and the claim held by a not-quite runner alike",
          a["stops"] == {"dogwood": True, "elm": True, "fir": True},
          f"stops={a['stops']}")
    check("shutdown waits out the grace while a surviving day still runs, and "
          "SIGTERMs it at the deadline — not before",
          a["signals"] == [(stuck_pid, term, "elm runner", float(grace))]
          and a["waited"] >= grace,
          f"signals={a['signals']} waited={a['waited']}")
    check("shutdown names the survivor still running at exit in the journal "
          "AND its own day log",
          len(a["hard"]) == 1 and "elm" in a["hard"][0]
          and str(stuck_pid) in a["hard"][0]
          and "day hard-killed at service stop" in a["day_logs"]["elm"],
          f"hard={a['hard']} elm_log={a['day_logs']['elm']!r}")
    check("shutdown: a survivor that ends during the grace is neither "
          "signalled nor described as hard-killed",
          all(s[0] != exits_pid for s in a["signals"])
          and not any("dogwood" in m for m in a["hard"])
          and a["day_logs"]["dogwood"] == "",
          f"signals={a['signals']} hard={a['hard']} "
          f"dogwood_log={a['day_logs']['dogwood']!r}")
    check("shutdown: a claim whose pid is not the being's day runner is "
          "stopped but never waited on or signalled",
          all(s[0] != reused_pid for s in a["signals"]) and fir_said
          and not any("fir" in m for m in a["hard"])
          and a["day_logs"]["fir"] == ""
          and b["stops"] == {"fir": True} and b["signals"] == []
          and b["waited"] < grace and b["open"] == [],
          f"fir_said={fir_said} stops_b={b['stops']} "
          f"signals_b={b['signals']} waited_b={b['waited']} open_b={b['open']}")
    check("shutdown: a survivor that ends between its check and the deadline "
          "SIGTERM is not signalled — and neither is the program given its "
          "number; every pidfd it opened is closed",
          c["signals"] == [] and c["hard"] == [] and c["open"] == []
          and a["open"] == [] and c["stops"] == {"elm": True},
          f"signals={c['signals']} hard={c['hard']} "
          f"open_c={c['open']} open_a={a['open']}")
    check("shutdown with no pidfd: the survivor gets the stop, but nothing "
          "waits on it or signals it (no kill by number)",
          d["stops"] == {"elm": True} and d["signals"] == []
          and d["waited"] < grace
          and any(m.startswith("elm:") and "no safe handle" in m
                  for m in d["logged"]),
          f"stops={d['stops']} signals={d['signals']} waited={d['waited']} "
          f"logged={[m for m in d['logged'] if m.startswith('elm:')]}")
    check("shutdown takes a survivor's pidfd BEFORE reading its command line: "
          "a runner that ends just after the read, its number given to "
          "another program, is not followed and the newcomer is never "
          "signalled",
          e["signals"] == [] and e["open"] == [] and e["waited"] < grace
          and e["stops"] == {"elm": True}
          and any(m.startswith("elm:") and "does not name a running day "
                  "runner" in m for m in e["logged"]),
          f"signals={e['signals']} open={e['open']} waited={e['waited']} "
          f"logged={[m for m in e['logged'] if m.startswith('elm:')]}")
    check("shutdown: a survivor that finishes during the grace and is not yet "
          "collected (a zombie — signal 0 still succeeds for it) has ENDED: "
          "the wait stops at the next poll, nothing is signalled, and it is "
          "not called still running or hard-killed",
          f["signals"] == [] and f["hard"] == [] and f["waited"] < grace
          and not any("still running" in m for m in f["logged"])
          and f["day_logs"]["elm"] == "" and f["open"] == []
          and f["stops"] == {"elm": True},
          f"signals={f['signals']} hard={f['hard']} waited={f['waited']} "
          f"elm_log={f['day_logs']['elm']!r} open={f['open']} "
          f"logged={[m for m in f['logged'] if m.startswith('elm:')]}")
    check("shutdown: a claim whose runner had already finished, uncollected, "
          "is a stale claim — no stop, nothing waited on or signalled",
          g["signals"] == [] and g["hard"] == [] and g["waited"] < grace
          and g["open"] == [] and g["closed"] == []
          and g["stops"] == {"elm": None},
          f"signals={g['signals']} hard={g['hard']} waited={g['waited']} "
          f"open={g['open']} "
          f"logged={[m for m in g['logged'] if m.startswith('elm:')]}")
    check("N3 shutdown: a claim whose number now belongs to another program "
          "is a stale claim, not a live day — no stop is written for it, no "
          "pidfd is opened on the number, nothing is waited on or signalled",
          k["stops"] == {"fir": None} and k["signals"] == []
          and k["open"] == [] and k["closed"] == [] and k["hard"] == []
          and k["waited"] < grace,
          f"stops={k['stops']} signals={k['signals']} closed={k['closed']} "
          f"waited={k['waited']}")
    check("a pidfd poll that cannot answer leaves the signal-0 answer "
          "standing (running: alive; gone: ended) — alive() never raises",
          no_poll == {"running": True, "gone": False}, f"{no_poll}")
    check("shutdown: an exception while a survivor is being followed still "
          "closes every pidfd it opened (the exception itself is not "
          "swallowed; the stop had already been written)",
          h["err"] == "RuntimeError" and h["open"] == []
          and h["stops"] == {"elm": True} and h["signals"] == [],
          f"err={h['err']} open={h['open']} stops={h['stops']} "
          f"signals={h['signals']}")
    check("shutdown: a failure while the survivors' pidfds are still being "
          "ACQUIRED — the second survivor's log line cannot be written — "
          "closes the pidfd already collected for the first (the exception "
          "is not swallowed, nothing is signalled, and the pidfd closed "
          "early is not closed a second time)",
          i["err"] == "BrokenPipeError" and i["open"] == []
          and i["signals"] == [] and sorted(i["closed"]) == [9000, 9001],
          f"err={i['err']} open={i['open']} signals={i['signals']} "
          f"closed={i['closed']}")
    check("shutdown: a failure while a survivor's pidfd is open and not yet "
          "collected — its identity check raises — closes that pidfd too, "
          "and the first survivor's, each once",
          j["err"] == "RuntimeError" and j["open"] == []
          and j["signals"] == [] and identity_calls["n"] == 2
          and sorted(j["closed"]) == [9000, 9001],
          f"err={j['err']} open={j['open']} signals={j['signals']} "
          f"closed={j['closed']} identity_calls={identity_calls['n']}")
    check("shutdown: on the ordinary way out, too, each pidfd it opened is "
          "closed exactly once — the followed survivors' and the one closed "
          "early for a claim that is not a day runner",
          sorted(a["closed"]) == [9000, 9001, 9002] and a["open"] == [],
          f"closed={a['closed']} open={a['open']}")


def _test_pid_handle_on_the_real_kernel() -> None:
    """The fake host encodes what the kernel does with a process that has
    exited but is not collected yet; this checks the real kernel, on stand-in
    children this test starts itself — a bare Python that waits on its stdin
    and ends by itself when the test closes it. No other process is touched.
    The one signal sent is a SIGTERM through the second stand-in's own pidfd
    (the Conductor's signalling path); nothing is ever signalled by number.

    P3-survivor (Codex's confirming pass 7 on J3, reproduced there on a
    disposable child): a zombie still answers signal 0, so _PidHandle.alive()
    read "alive" for a day that had already finished. It reads ended as soon
    as the pidfd polls readable."""
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        check("real kernel: a _PidHandle on a stand-in child (SKIPPED — this "
              "host has no pidfd; the no-pidfd path is case D above)", True)
        return

    def _stand_in():
        return subprocess.Popen(
            [sys.executable, "-S", "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)

    def _exited_uncollected(proc, timeout=10.0) -> bool:
        """True once `proc` has exited — WITHOUT collecting it (WNOWAIT)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if os.waitid(os.P_PID, proc.pid,
                         os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                return True
            time.sleep(0.01)
        return False

    def _state(pid) -> str:
        """The process state letter from /proc/<pid>/stat ("Z": a zombie)."""
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8",
                                                      errors="replace")
            return raw.rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return "?"

    got: dict = {}
    first = second = handle = handle2 = None
    try:
        # 1. a survivor that ends by itself and is not collected.
        first = _stand_in()
        handle = cd._PidHandle(first.pid)
        got["running_alive"] = handle.alive()
        first.stdin.close()                      # it ends by itself
        got["exited"] = _exited_uncollected(first)
        got["state"] = _state(first.pid)
        try:                                     # the kernel fact behind it
            signal.pidfd_send_signal(handle._fd, 0)
            got["signal0_on_zombie"] = "succeeds"
        except OSError as e:
            got["signal0_on_zombie"] = type(e).__name__
        got["zombie_alive"] = handle.alive()
        first.wait(timeout=10)                   # collect it (never an open-ended wait)
        got["collected_alive"] = handle.alive()
        handle.close()
        got["closed_alive"] = handle.alive()

        # 2. a survivor still running at the deadline: SIGTERM through its
        #    pidfd ends it, and it then reads ended before it is collected.
        second = _stand_in()
        handle2 = cd._PidHandle(second.pid)
        got["second_running_alive"] = handle2.alive()
        handle2.terminate()
        got["second_exited"] = _exited_uncollected(second)
        got["second_ended_alive"] = handle2.alive()
        got["second_rc"] = second.wait(timeout=10)
    except Exception as e:  # noqa: BLE001 — reported as the failing detail
        got["error"] = type(e).__name__
    finally:
        for h in (handle, handle2):
            if h is not None:
                h.close()
        for proc in (first, second):             # this test's own children
            if proc is None:
                continue
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()           # it ends by itself
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001 — still ours and uncollected:
                proc.kill()                      # its number cannot be reused
                proc.wait()

    check("real kernel: a _PidHandle reads a running stand-in child alive, "
          "and ENDED once it has exited — before anything collects it (a "
          "zombie, for which signal 0 still succeeds), after, and when closed",
          got.get("running_alive") is True and got.get("exited") is True
          and got.get("zombie_alive") is False
          and got.get("collected_alive") is False
          and got.get("closed_alive") is False and "error" not in got,
          f"{ {k: v for k, v in got.items() if not k.startswith('second')} }")
    check("real kernel: SIGTERM through the pidfd ends the stand-in it was "
          "opened on, which then reads ended",
          got.get("second_running_alive") is True
          and got.get("second_exited") is True
          and got.get("second_ended_alive") is False
          and got.get("second_rc") == -signal.SIGTERM and "error" not in got,
          f"{ {k: v for k, v in got.items() if k.startswith('second') or k == 'error'} }")


def _test_day_runner_identity() -> None:
    """The shutdown follows a surviving day only while its claim pid is still
    that being's day runner, read from the process's command line
    (<proc>/<pid>/cmdline). Codex's confirming pass 6 on J3, finding 2: the
    check searched EVERY argument for day_runtime.py and, separately, for a
    matching --being, after dropping empty arguments — so another program
    carrying the runner's path as an argument, a runner whose argparse
    settles on another being, or a malformed argv passed. Now the shape must
    be the launch _spawn_day emits — a Python interpreter, then
    day_runtime.py in the script position — and the tail is read for --being
    as the runner's argparse reads it: the last --being wins, empty arguments
    stay arguments, and an empty, option-like or ambiguous selection is none.
    Hermetic: a fake proc root in a tempdir."""
    fn = getattr(cd, "_is_day_runtime", None)
    saved = cd._PROC_ROOT
    py, runner = "/venv/bin/python3", "/repo/scripts/day_runtime.py"
    # (label, argv, being, expected)
    cases = [
        ("the canonical launch", _runner_argv("dogwood"), "dogwood", True),
        ("a survivor from an older Conductor (plan was on the command line)",
         ["/venv/bin/python3", "/repo/scripts/day_runtime.py",
          "--being", "dogwood", "--day-json", "{}",
          "--date", "2026-10-07",
          "--spawned-at", "2026-10-07T21:00:00+00:00",
          "--mail-note", "Also awake in the Hearth right now: elm."],
         "dogwood", True),
        ("the canonical launch, another being", _runner_argv("dogwood"),
         "elm", False),
        ("--being=<being>", [py, runner, "--being=dogwood"], "dogwood", True),
        ("--beings-root is not --being",
         [py, runner, "--beings-root", "/x", "--being", "dogwood"],
         "dogwood", True),
        ("another program", [py, "/repo/server.py", "--being", "dogwood"],
         "dogwood", False),
        ("another program carrying the runner as an argument",
         [py, "/repo/worker.py", runner, "--being", "elm"], "elm", False),
        ("not a Python interpreter",
         ["/usr/bin/bash", runner, "--being", "dogwood"], "dogwood", False),
        ("duplicate --being: not the overridden one",
         [py, runner, "--being", "elm", "--being", "fir"], "elm", False),
        ("duplicate --being: the last one wins",
         [py, runner, "--being", "elm", "--being", "fir"], "fir", True),
        ("mixed forms: the last one wins",
         [py, runner, "--being=elm", "--being", "dogwood"], "elm", False),
        ("an empty --being value is kept, not skipped",
         [py, runner, "--being", "", "elm"], "elm", False),
        ("an empty --being= value", [py, runner, "--being="], "dogwood",
         False),
        ("--being with nothing after it",
         [py, runner, "--date", "2026-10-07", "--being"], "dogwood", False),
        ("an option-like value", [py, runner, "--being", "-x"], "-x", False),
        ("an ambiguous abbreviation (also --beings-root)",
         [py, runner, "--bein", "dogwood"], "dogwood", False),
        ("an ambiguous abbreviation after a selection (argparse exits)",
         [py, runner, "--being", "dogwood", "--bein", "elm"], "dogwood",
         False),
        ("after the end-of-options marker",
         [py, runner, "--", "--being", "dogwood"], "dogwood", False),
    ]
    with tempfile.TemporaryDirectory() as td:
        proc = Path(td)
        for n, (_label, argv, _being, _want) in enumerate(cases):
            (proc / str(7001 + n)).mkdir()
            (proc / str(7001 + n) / "cmdline").write_bytes(
                b"".join(a.encode() + b"\0" for a in argv))
        try:
            cd._PROC_ROOT = proc
            wrong = None if fn is None else [
                label for n, (label, _argv, being, want) in enumerate(cases)
                if fn(7001 + n, being) is not want]
            others = None if fn is None else {
                "no such pid": fn(7999, "dogwood"),
                "a boolean": fn(True, "dogwood")}
        finally:
            cd._PROC_ROOT = saved
    check("shutdown identity: a claim pid is the being's day runner only for "
          "python day_runtime.py in the script position with that being as "
          "the --being the runner's argparse settles on",
          wrong == [] and others == {"no such pid": False, "a boolean": False},
          f"wrong={wrong} others={others}")


def _test_shutdown_survives_a_failed_stop_and_a_failed_scan() -> None:
    """Two failure paths of the shutdown broadcast (round 6), pinned at
    Codex's request after its confirming pass 6 checked them by injection:
    a stop write that fails for one being does not end the broadcast — the
    survivor and the child after it are still stopped — and a failing
    live-day scan (_live_days) falls back to this Conductor's children. Each
    failure is one bounded line naming its type, never its text. Hermetic:
    a tempdir beings root, program and runlogs, the fake host, a fake
    clock; the stop writes recorded instead of written."""
    import json as _json
    from types import SimpleNamespace as NS

    class _Proc:
        """A child that runs until it is sent SIGTERM."""

        def __init__(self, pid):
            self.pid, self.returncode = pid, None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

    secret = "/synthetic/never-logged"

    def _run(children: dict, claims: dict, failing_stop=None,
             failing_scan=False) -> dict:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for being, pid in claims.items():
                mem = root / "beings" / being / "Memory"
                mem.mkdir(parents=True)
                (mem / "session_control.json").write_text(_json.dumps({
                    "date": "2026-10-07", "day_run_pid": pid}),
                    encoding="utf-8")
            (root / "program.json").write_text(_json.dumps({
                "schema_version": 2,
                "days": {b: {"enabled": True}
                         for b in list(claims) + list(children)}}),
                encoding="utf-8")
            (root / "runlogs").mkdir()
            clock = {"t": 0.0}
            host = _FakeHost(root / "proc", lambda: clock["t"])
            for being, pid in claims.items():
                host.start(pid, f"{being} runner", _runner_argv(being))
            stopped: list = []
            logged: list = []

            def _stop(being):
                if being == failing_stop:
                    raise OSError(f"synthetic stop-write failure at {secret}")
                stopped.append(being)

            def _sleep(s):
                clock["t"] += s
                for pid in list(host.by_pid):     # every survivor hands off
                    host.end(pid)

            def _scan(candidates=None):
                raise RuntimeError(f"synthetic scan failure at {secret}")

            saved_oc = {k: getattr(cd.oc, k) for k in (
                "BEINGS_ROOT", "PROGRAM_PATH", "read_state", "write_state")}
            saved_cd = {k: getattr(cd, k) for k in (
                "RUNLOGS_DIR", "SHUTDOWN_GRACE_SECONDS", "time", "log",
                "_graceful_stop_being", "_live_days")}
            saved_children = dict(cd._children)
            saved_host = host.install()
            try:
                cd.oc.BEINGS_ROOT = root / "beings"
                cd.oc.PROGRAM_PATH = root / "program.json"
                cd.oc.read_state = lambda: {}
                cd.oc.write_state = lambda st: None
                cd.RUNLOGS_DIR = root / "runlogs"
                cd.SHUTDOWN_GRACE_SECONDS = 10
                cd.time = NS(monotonic=lambda: clock["t"], sleep=_sleep)
                cd.log = lambda msg: logged.append(msg)
                cd._graceful_stop_being = _stop
                if failing_scan:
                    cd._live_days = _scan
                cd._children.clear()
                for being, pid in children.items():
                    cd._children[being] = cd.Child(being, _Proc(pid),
                                                   "2026-10-07", None)
                try:
                    cd._shutdown()
                    err = None
                except Exception as e:  # noqa: BLE001 — the regression
                    err = type(e).__name__
                terminated = sorted(b for b, c in children.items()
                                    if b not in cd._children)
            finally:
                _FakeHost.uninstall(saved_host)
                for k, v in saved_oc.items():
                    setattr(cd.oc, k, v)
                for k, v in saved_cd.items():
                    setattr(cd, k, v)
                cd._children.clear()
                cd._children.update(saved_children)
            return {"err": err, "stopped": stopped, "logged": logged,
                    "reaped": terminated, "open": list(host.fds)}

    # 1. the FIRST stop write (ash, a child) fails: birch (a survivor) and
    #    cedar (a child) after it are still stopped.
    one = _run({"ash": 111, "cedar": 333}, {"birch": 222}, failing_stop="ash")
    one_line = [m for m in one["logged"] if "stage=conductor_shutdown_stop" in m]
    # 2. the live-day scan fails: the children are still stopped.
    two = _run({"ash": 111}, {"birch": 222}, failing_scan=True)
    two_line = [m for m in two["logged"] if "stage=conductor_shutdown " in m]
    check("shutdown: one being's failed stop write does not end the broadcast "
          "— the survivor and the child after it are still stopped; one "
          "bounded line names the failure's type, never its text",
          one["err"] is None and one["stopped"] == ["birch", "cedar"]
          and len(one_line) == 1 and "type=OSError" in one_line[0]
          and "ash" in one_line[0]
          and not any(secret in m for m in one["logged"])
          and one["open"] == [],
          f"err={one['err']} stopped={one['stopped']} line={one_line}")
    check("shutdown: a failing live-day scan falls back to this Conductor's "
          "children — they are still stopped and reaped; one bounded line "
          "names the failure's type, never its text",
          two["err"] is None and two["stopped"] == ["ash"]
          and two["reaped"] == ["ash"]
          and len(two_line) == 1 and "type=RuntimeError" in two_line[0]
          and not any(secret in m for m in two["logged"]),
          f"err={two['err']} stopped={two['stopped']} reaped={two['reaped']} "
          f"line={two_line}")


def _test_runlog_source() -> None:
    """The console log peek tails the day-runner's structured PER-RUN log
    (runlogs/<being>/<date>__run-<id>.log — where day_runtime._runlog writes),
    not just the Conductor's flat stdout capture (runlogs/<being>__<date>.log,
    which holds one summary line per day). Newest run wins on a same-date
    re-run; the flat capture remains the fallback (launch-crash tracebacks);
    the id scrubber still applies. Hermetic: router RUNLOGS_DIR → tempdir."""
    import os
    import orchestra_router as r

    being, date = "hearth-probe-runlog", "2026-06-14"
    orig_dir = r.RUNLOGS_DIR
    tmp = tempfile.TemporaryDirectory()
    try:
        r.RUNLOGS_DIR = Path(tmp.name)

        # Nothing on disk → no source, empty tail.
        check("runlog: no files → empty tail",
              r._runlog_file(being, date) is None
              and r._tail_runlog(being, date) == [], "")

        # Flat stdout capture only → fallback works.
        flat = r.RUNLOGS_DIR / f"{being}__{date}.log"
        flat.write_text("day_runtime: ended_by=complete\n", encoding="utf-8")
        check("runlog: flat capture is the fallback",
              r._tail_runlog(being, date) == ["day_runtime: ended_by=complete"],
              f"{r._tail_runlog(being, date)}")

        # A per-run structured log appears → it is preferred over the flat file.
        run_dir = r.RUNLOGS_DIR / being
        run_dir.mkdir()
        run1 = run_dir / f"{date}__run-aaa111.log"
        run1.write_text("t1 | wind-down: threshold crossed\n", encoding="utf-8")
        check("runlog: per-run structured log preferred over stdout capture",
              r._tail_runlog(being, date) == ["t1 | wind-down: threshold crossed"],
              f"{r._tail_runlog(being, date)}")

        # A newer same-date run wins (start_now re-run).
        run2 = run_dir / f"{date}__run-bbb222.log"
        run2.write_text("t2 | day ended: complete after 3 turns\n",
                        encoding="utf-8")
        os.utime(run1, (1, 1))  # force run1 older regardless of fs timestamping
        check("runlog: newest same-date run wins",
              r._tail_runlog(being, date)
              == ["t2 | day ended: complete after 3 turns"],
              f"{r._tail_runlog(being, date)}")

        # The id scrubber still applies on the per-run path.
        run2.write_text("clean line\nagent-123 leaked line\n", encoding="utf-8")
        check("runlog: id-shaped lines still scrubbed",
              r._tail_runlog(being, date) == ["clean line"],
              f"{r._tail_runlog(being, date)}")

        # A different date's runs never bleed in.
        check("runlog: other-date query falls back cleanly",
              r._runlog_file(being, "2026-06-15") is None, "")
    finally:
        r.RUNLOGS_DIR = orig_dir
        tmp.cleanup()


def _test_pause_floor() -> None:
    """Manual pause vs live Steward floor: distinct files, EITHER pauses the day,
    resume clears ONLY the pause. Pause/floor files live in orchestra/, not
    beings/ — a fake being name touches nothing under /mnt/vault/beings."""
    import orchestra_common as oc
    b = "hearth-probe-pft"
    # GPT-NEW-017: isolate EVERY Orchestra path to a tempdir before any write —
    # ensure_dirs/set_pause/set_floor previously wrote pause+floor markers into
    # the LIVE /mnt/vault/orchestra control plane (the other Orchestra tests
    # already redirect their roots: main()/_test_runlog_source redirect
    # RUNLOGS_DIR). orchestra_common derives all paths from module-level
    # constants at load, so rebind them here (conductor shares the SAME module
    # via cd.oc, so it sees the redirect too); restored in the finally below.
    tmp = tempfile.TemporaryDirectory()
    _root = Path(tmp.name)
    _orch = {
        "ORCHESTRA_ROOT": _root,
        "PROGRAM_PATH": _root / "program.json",
        "STATE_PATH": _root / "state.json",
        "COMMANDS_DIR": _root / "commands",
        "PROCESSED_DIR": _root / "commands" / "processed",
        "FLOOR_DIR": _root / "floor",
        "PAUSES_DIR": _root / "pauses",
        "LEDGER_DIR": _root / "ledger",
        "LEASES_DIR": _root / "leases",
        "PRICES_PATH": _root / "prices.json",
        "HALT_PATH": _root / "HALT",
    }
    _saved = {k: getattr(oc, k) for k in _orch}
    for _k, _v in _orch.items():
        setattr(oc, _k, _v)
    try:
        oc.ensure_dirs()
        oc.clear_pause(b)
        oc.clear_floor(b)
        check("pause/floor: neither → no wait", oc.day_should_wait(b) is False)

        oc.set_pause(b)
        check("pause/floor: pause-only → wait",
              oc.day_should_wait(b) and oc.pause_active(b)
              and not oc.floor_active(b))
        oc.clear_pause(b)
        check("pause/floor: clear_pause → no wait", oc.day_should_wait(b) is False)

        oc.set_floor(b)
        check("pause/floor: floor-only → wait",
              oc.day_should_wait(b) and oc.floor_active(b)
              and not oc.pause_active(b))

        # resume clears ONLY the pause; the floor must survive
        oc.set_pause(b)
        oc.clear_pause(b)  # the conductor 'resume' action
        check("pause/floor: resume clears only pause (floor survives)",
              not oc.pause_active(b) and oc.floor_active(b)
              and oc.day_should_wait(b))
        oc.clear_floor(b)

        # distinct files
        check("pause/floor: distinct files (pauses/ vs floor/)",
              oc._pause_path(b).parent.name == "pauses"
              and oc._floor_path(b).parent.name == "floor")

        # scheduler honors a pause (does not spawn while paused)
        import conductor as cd
        save = {"read_json": cd.oc.read_json, "now_local": cd.oc.now_local,
                "halt": cd.oc.halt_active, "due": cd._due_today,
                "spawn": cd._spawn_day}
        try:
            _real_read_json = save["read_json"]
            _prog = {"armed": True,
                     "days": {b: {"enabled": True, "wake": "00:00",
                                  "model": "ollama/qwen3-vl:30b-a3b-instruct"}}}

            def _rj(path, default=None):
                # Only the program is faked; pause/floor reads must hit real files.
                if path == cd.oc.PROGRAM_PATH:
                    return _prog
                return _real_read_json(path, default)
            cd.oc.read_json = _rj
            cd.oc.now_local = lambda prog=None: datetime(2026, 6, 14, 9, 0)
            cd.oc.halt_active = lambda: False
            cd._due_today = lambda day, prog: True
            spawned = []
            cd._spawn_day = lambda being, day, dl, mn: (spawned.append(being)
                                                        or "STARTED")
            oc.set_pause(b)
            cd._schedule({"beings": {}})
            check("scheduler: paused being NOT spawned",
                  spawned == [], f"spawned={spawned}")
            oc.clear_pause(b)
            cd._schedule({"beings": {}})
            check("scheduler: un-paused being spawned",
                  spawned == [b], f"spawned={spawned}")
        finally:
            cd.oc.read_json = save["read_json"]
            cd.oc.now_local = save["now_local"]
            cd.oc.halt_active = save["halt"]
            cd._due_today = save["due"]
            cd._spawn_day = save["spawn"]
    finally:
        oc.clear_pause(b)
        oc.clear_floor(b)
        for _k, _v in _saved.items():
            setattr(oc, _k, _v)
        tmp.cleanup()


# Synthetic only. Never a real note, opening, or being name.
_R06_INTENTION = "R06-INTENTION-SENTINEL"
_R06_OPENING = "R06-OPENING-SENTINEL"
_R06_MAIL = "R06-MAIL-SENTINEL"


def _test_plan_stays_off_the_command_line() -> None:
    """R06: a day's private plan and mail note must not ride the process
    arguments or the environment. They travel on an inherited descriptor the
    parent finishes writing before the child exists, so a plan larger than a
    pipe buffer cannot block the session_control lock. An older runtime that
    still expects --day-json must fail closed (it does not know --plan-fd)
    without the plan appearing in that error."""
    import argparse
    import io
    import threading
    from contextlib import redirect_stderr, redirect_stdout

    being = "hearth-probe-r06"
    # Larger than a 64 KiB pipe buffer, still far under any honest cap, so a
    # pipe write with no reader would block and this test's 3s join would fail.
    # On the old argv path it returns at once with the sentinel on the command
    # line — the assertion fails, the test does not hang.
    opening = _R06_OPENING + ("q" * 70000)
    day = {
        "enabled": True,
        "model": "ollama/synthetic-r06",
        "daily_turn_cap": 4,
        "intention": _R06_INTENTION,
        "opening_message": opening,
        "pause_message": "pause-r06",
        "intention_label": "label-r06",
    }
    sentinels = (_R06_INTENTION, _R06_OPENING, _R06_MAIL)
    captured: dict = {}

    def _popen(argv, **kw):
        captured["argv"] = [str(a) for a in argv]
        captured["env"] = kw.get("env")
        captured["stdin"] = kw.get("stdin")
        captured["pass_fds"] = tuple(kw.get("pass_fds") or ())
        fds = captured["pass_fds"]
        if fds:
            fd = fds[0]
            try:
                captured["link"] = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                captured["link"] = ""
            try:
                captured["mode"] = os.fstat(fd).st_mode & 0o777
            except OSError:
                captured["mode"] = None
            blob = b""
            while len(blob) < 300000:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                blob += chunk
            captured["payload"] = blob
            try:
                os.lseek(fd, 0, os.SEEK_SET)
            except OSError:
                pass
        return _FakeProc()

    saved = {
        "halt": cd.oc.halt_active,
        "manual": cd._manual_session_live,
        "popen": cd.subprocess.Popen,
        "runlogs": cd.RUNLOGS_DIR,
        "scpath": cd._session_control_path,
        "pidalive": cd._pid_alive,
    }
    tmp = tempfile.TemporaryDirectory()
    cd.RUNLOGS_DIR = Path(tmp.name)
    cd._session_control_path = lambda b: Path(tmp.name) / f"{b}__sc.json"
    cd.oc.halt_active = lambda: False
    cd._manual_session_live = lambda b: False
    cd._pid_alive = lambda pid: False
    cd.subprocess.Popen = _popen
    cd._children.clear()
    box: dict = {}

    def _go():
        try:
            box["r"] = cd._spawn_day(being, day, "2026-10-10", _R06_MAIL)
        except Exception as e:  # noqa: BLE001 — the assertion reports the type
            box["err"] = type(e).__name__

    try:
        worker = threading.Thread(target=_go, daemon=True)
        worker.start()
        worker.join(3.0)
        argv = captured.get("argv") or []
        env = captured.get("env") or {}
        env_blob = ""
        if isinstance(env, dict):
            env_blob = "\n".join(f"{k}={v}" for k, v in env.items())
        elif env is not None:
            env_blob = str(env)
        joined = "\n".join(argv)
        leaked = any(s in joined or s in env_blob for s in sentinels)
        check("R06 private plan text is not on the command line or in the "
              "environment",
              not leaked and "--day-json" not in argv and "--mail-note" not in argv
              and "--being" in argv and "--date" in argv
              and "--spawned-at" in argv,
              f"leaked={leaked} day_json={'--day-json' in argv} "
              f"mail_note={'--mail-note' in argv} "
              f"routing={'--being' in argv and '--date' in argv and '--spawned-at' in argv}")
        check("R06 spawn returns without a reader (no pipe-under-lock block)",
              not worker.is_alive() and box.get("r") == "STARTED"
              and box.get("err") is None,
              f"alive={worker.is_alive()} r={box.get('r')} err={box.get('err')}")
        link = captured.get("link") or ""
        check("R06 the plan rides an owner-only descriptor, not a named file "
              "or the environment",
              bool(captured.get("pass_fds"))
              and captured.get("stdin") is subprocess.DEVNULL
              and captured.get("mode") == 0o600
              and not any(s in link for s in sentinels)
              and "hearth-day-plan" in link,
              f"fds={len(captured.get('pass_fds') or ())} "
              f"mode={captured.get('mode')} named={('hearth-day-plan' in link)}")
        decode = getattr(cd.oc, "decode_day_plan", None)
        payload = captured.get("payload")
        identical = False
        if decode is not None and isinstance(payload, bytes):
            try:
                got_day, got_mail = decode(payload)
                identical = got_day == day and got_mail == _R06_MAIL
            except Exception:  # noqa: BLE001 — reported as not identical
                identical = False
        check("R06 the descriptor carries the identical plan and mail note",
              identical, f"decoded={decode is not None} bytes={isinstance(payload, (bytes, bytearray))}")
        closed = False
        fds = captured.get("pass_fds") or ()
        if fds:
            try:
                os.fstat(fds[0])
            except OSError:
                closed = True
        check("R06 the parent closes its plan descriptor after launch",
              closed, f"had_fd={bool(fds)}")
        # Reverse restart window: an older runtime's parser does not know
        # --plan-fd. It must refuse, and the refusal text must not contain
        # the plan (it was never on argv).
        old = argparse.ArgumentParser(prog="day_runtime.py")
        old.add_argument("--being", required=True)
        old.add_argument("--day-json", default=None)
        old.add_argument("--date", required=True)
        old.add_argument("--spawned-at", default=None)
        old.add_argument("--mail-note", default=None)
        err_buf = io.StringIO()
        refused = False
        try:
            with redirect_stderr(err_buf):
                old.parse_args(argv[2:])
        except SystemExit:
            refused = True
        err_text = err_buf.getvalue()
        check("R06 an older runtime refuses the new launch without the plan "
              "in the error",
              refused and not any(s in err_text for s in sentinels)
              and "--plan-fd" in err_text,
              f"refused={refused} plan_fd_named={'--plan-fd' in err_text} "
              f"leaked={any(s in err_text for s in sentinels)}")
        # The descriptor must actually cross exec. A same-process mock cannot
        # show that. The child compares bytes and prints only MATCH or MISMATCH.
        opener = getattr(cd.oc, "open_day_plan_fd", None)
        encode = getattr(cd.oc, "encode_day_plan", None)
        if opener is None or encode is None:
            check("R06 a real child receives the identical plan off argv",
                  False, "plan channel missing")
        else:
            handoff = opener(day, _R06_MAIL)
            expected = encode(day, _R06_MAIL)
            expect_path = Path(tmp.name) / "expect.bin"
            expect_path.write_bytes(expected)
            child = saved["popen"](
                [sys.executable, "-c",
                 "import os,sys\n"
                 "fd=int(sys.argv[1])\n"
                 "data=b''\n"
                 "while len(data)<300000:\n"
                 "  c=os.read(fd,65536)\n"
                 "  if not c: break\n"
                 "  data+=c\n"
                 "os.close(fd)\n"
                 "want=open(sys.argv[2],'rb').read()\n"
                 "sys.stdout.buffer.write(b'MATCH' if data==want else b'MISMATCH')\n",
                 str(handoff), str(expect_path)],
                pass_fds=(handoff,),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            os.close(handoff)
            try:
                out, err = child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                out, err = child.communicate()
            # The child's command line was only the fd number and a temp path.
            child_argv = " ".join(child.args) if isinstance(child.args, list) else ""
            check("R06 a real child receives the identical plan off argv",
                  out == b"MATCH" and child.returncode == 0
                  and not any(s in child_argv for s in sentinels)
                  and not any(s.encode() in err for s in sentinels),
                  f"rc={child.returncode} out={out!r} err_leaked="
                  f"{any(s.encode() in err for s in sentinels)}")
        # A plan over the bound is not spawned and is not written into the log.
        cap = getattr(cd.oc, "DAY_PLAN_PAYLOAD_MAX_BYTES", None)
        if cap is None:
            check("R06 an oversized plan is not spawned and is not logged",
                  False, "no bound")
        else:
            saved_cap = cd.oc.DAY_PLAN_PAYLOAD_MAX_BYTES
            cd.oc.DAY_PLAN_PAYLOAD_MAX_BYTES = 64
            popped = []
            cd.subprocess.Popen = lambda *a, **k: popped.append(a) or _FakeProc()
            cd._children.clear()
            log_buf = io.StringIO()
            try:
                with redirect_stdout(log_buf):
                    huge = cd._spawn_day(
                        being, {"intention": "Z" * 80}, "2026-10-10", "")
            finally:
                cd.oc.DAY_PLAN_PAYLOAD_MAX_BYTES = saved_cap
            logged = log_buf.getvalue()
            check("R06 an oversized plan is not spawned and is not logged",
                  huge == "LAUNCH_FAILED" and popped == [] and "Z" * 80 not in logged,
                  f"r={huge} popen={len(popped)} logged_body={'Z' * 8 in logged}")
    finally:
        cd.oc.halt_active = saved["halt"]
        cd._manual_session_live = saved["manual"]
        cd.subprocess.Popen = saved["popen"]
        cd.RUNLOGS_DIR = saved["runlogs"]
        cd._session_control_path = saved["scpath"]
        cd._pid_alive = saved["pidalive"]
        cd._children.clear()
        tmp.cleanup()


# The sentence a refused launch must make visible. Fixed text only — never a
# plan, an argument list, or an error body.
_REFUSED_LAUNCH_LINE = (
    "this day's launch was refused before it could report how it finished")


class _ExitedProc:
    def __init__(self, pid, rc):
        self.pid = pid
        self.returncode = rc

    def poll(self):
        return self.returncode


def _test_refused_launch_does_not_read_as_an_earlier_day() -> None:
    """A launch that exits before it starts must not read as an earlier
    successful day. Starts from a completed same-date day, then the old
    parser's code-2 exit: public status and the console log must describe
    this failed launch, and the once-per-day bookkeeping is not retried."""
    import json as _json
    from datetime import timezone as _tz

    import orchestra_router as r
    import warnings_ledger as wl

    being = "hearth-probe-refused"
    date = "2026-10-10"
    summary = "Synthetic earlier success."
    old_ended = "2026-10-10T08:00:00+00:00"
    refusal = "unrecognized arguments: --plan-fd 7"
    pid = 424242
    other_pid = 535353

    def _public(written):
        beings = (written[-1] if written else {}).get("beings", {})
        return beings.get(being, {})

    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    beings = root / "beings"
    mem = beings / being / "Memory"
    mem.mkdir(parents=True)
    scp = mem / "session_control.json"
    runlogs = root / "runlogs"
    runlogs.mkdir()
    prog_path = root / "program.json"
    prog_path.write_text(_json.dumps({
        "schema_version": 2, "timezone": "UTC", "armed": False,
        "days": {being: {"enabled": True, "model": "ollama/synthetic"}},
    }), encoding="utf-8")
    written: list[dict] = []
    saved = {
        "beings": cd.oc.BEINGS_ROOT,
        "program": cd.oc.PROGRAM_PATH,
        "read_json": cd.oc.read_json,
        "write_state": cd.oc.write_state,
        "now_local": cd.oc.now_local,
        "ledger": cd.oc.ledger_total,
        "floor": cd.oc.floor_active,
        "pause": cd.oc.pause_active,
        "halt": cd.oc.halt_active,
        "scpath": cd._session_control_path,
        "runlogs": cd.RUNLOGS_DIR,
        "router_runlogs": r.RUNLOGS_DIR,
        "children": dict(cd._children),
    }
    cd.oc.BEINGS_ROOT = beings
    cd.oc.PROGRAM_PATH = prog_path
    cd.oc.write_state = lambda st: written.append(st)
    cd.oc.now_local = lambda prog=None: datetime(2026, 10, 10, 15, 0,
                                                 tzinfo=_tz.utc)
    cd.oc.ledger_total = lambda b, d: {"turns": 0, "total_tokens": 0,
                                       "cost_usd": 0.0}
    cd.oc.floor_active = lambda b: False
    cd.oc.pause_active = lambda b: False
    cd.oc.halt_active = lambda: False
    cd._session_control_path = lambda b: beings / b / "Memory" / "session_control.json"
    cd.RUNLOGS_DIR = runlogs
    r.RUNLOGS_DIR = runlogs

    def _seed(claim_pid, ended_by="complete"):
        cd.oc.atomic_write_json(scp, {
            "date": date,
            "phase": "ended",
            "ended_by": ended_by,
            "ended_at": old_ended,
            "day_summary": summary,
            "day_run_pid": claim_pid,
            "day_claim_created_at": "2026-10-10T08:00:00+00:00",
            "session_id": "sess-synthetic-1",
            "stop_requested": True,
            "session_pid": 717171,
        })

    def _reap(claim_pid, child_pid, rc):
        cd._children.clear()
        cd._children[being] = cd.Child(
            being, _ExitedProc(child_pid, rc), date, None)
        cd._reap_children()

    try:
        # A claim that is not this child's must be left alone.
        _seed(other_pid)
        before = wl.snapshot()
        before_n = next((w.get("count", 0) for w in before
                         if w.get("name") == "day_launch_refused"), 0)
        _reap(other_pid, pid, 2)
        left = cd.oc.read_json(scp, {})
        check("a code-2 exit whose claim pid does not match does not rewrite "
              "the earlier day",
              left.get("ended_by") == "complete"
              and left.get("day_summary") == summary
              and left.get("day_run_pid") == other_pid
              and left.get("session_id") == "sess-synthetic-1",
              f"ended_by={left.get('ended_by')} pid={left.get('day_run_pid')}")

        # A clean exit keeps the day's own end.
        _seed(pid)
        _reap(pid, pid, 0)
        clean = cd.oc.read_json(scp, {})
        check("a zero exit does not rewrite a finished day as an error",
              clean.get("ended_by") == "complete"
              and clean.get("day_summary") == summary
              and clean.get("ended_at") == old_ended
              and "day_run_pid" not in clean
              and clean.get("session_id") == "sess-synthetic-1"
              and clean.get("stop_requested") is True,
              f"ended_by={clean.get('ended_by')} summary={clean.get('day_summary')!r}")

        # The reviewer's case: completed same-date day, then code 2.
        _seed(pid)
        run_dir = runlogs / being
        run_dir.mkdir()
        earlier = run_dir / f"{date}__run-earlier.log"
        earlier.write_text("earlier per-run success\n", encoding="utf-8")
        os.utime(earlier, (1, 1))
        flat = runlogs / f"{being}__{date}.log"
        flat.write_text(refusal + "\n", encoding="utf-8")
        os.utime(flat, (1, 1))
        _reap(pid, pid, 2)
        disk = cd.oc.read_json(scp, {})
        written.clear()
        cd._assemble_state({"beings": {being: {"last_woken_date": date}}})
        pub = _public(written)
        tail = r._tail_runlog(being, date)
        joined = "\n".join(tail)
        after = wl.snapshot()
        noted = next((w for w in after if w.get("name") == "day_launch_refused"),
                     None)
        msg = (noted or {}).get("last_message") or ""
        check("a refused launch does not read as an earlier successful day",
              pub.get("running") is False
              and pub.get("phase") == "ended"
              and pub.get("ended_by") == "error"
              and not (pub.get("day_summary") or "").strip()
              and pub.get("ended_at") != old_ended
              and pub.get("last_woken_date") == date
              and disk.get("session_id") == "sess-synthetic-1"
              and disk.get("stop_requested") is True
              and disk.get("session_pid") == 717171
              and "day_run_pid" not in disk,
              f"running={pub.get('running')} phase={pub.get('phase')} "
              f"ended_by={pub.get('ended_by')} summary={pub.get('day_summary')!r} "
              f"ended_at={pub.get('ended_at')} "
              f"last_woken={pub.get('last_woken_date')}")
        check("a refused launch's diagnostic is what the console log shows",
              _REFUSED_LAUNCH_LINE in joined
              and "earlier per-run success" not in joined
              and summary not in joined,
              f"tail={tail}")
        check("a refused launch warns once, without the plan or the error body",
              noted is not None and noted.get("count") == before_n + 1
              and summary not in msg and refusal not in msg
              and "plan-fd" not in msg and "--" not in msg,
              f"count={None if noted is None else noted.get('count')} "
              f"before={before_n} msg={msg!r}")

        # A later start must not stay stuck on the refusal capture.
        saved_popen = cd.subprocess.Popen
        saved_halt = cd.oc.halt_active
        saved_manual = cd._manual_session_live
        saved_alive = cd._pid_alive
        cd.oc.halt_active = lambda: False
        cd._manual_session_live = lambda b: False
        cd._pid_alive = lambda p: False
        cd.subprocess.Popen = lambda *a, **k: _FakeProc()
        cd._children.clear()
        try:
            started = cd._spawn_day(
                being, {"enabled": True, "model": "ollama/synthetic"}, date, "")
        finally:
            cd.subprocess.Popen = saved_popen
            cd.oc.halt_active = saved_halt
            cd._manual_session_live = saved_manual
            cd._pid_alive = saved_alive
            cd._children.clear()
        check("a later start shows the structured log again, not the refusal",
              started == "STARTED"
              and "earlier per-run success" in "\n".join(r._tail_runlog(being, date)),
              f"started={started} tail={r._tail_runlog(being, date)}")

        # No refusal mark: a newer flat capture still loses to the per-run log.
        mark = run_dir / f"{date}__launch-refused"
        if mark.exists():
            mark.unlink()
        os.utime(flat, None)
        check("without a refusal mark the structured log stays preferred",
              r._tail_runlog(being, date) == ["earlier per-run success"],
              f"tail={r._tail_runlog(being, date)}")
    finally:
        cd.oc.BEINGS_ROOT = saved["beings"]
        cd.oc.PROGRAM_PATH = saved["program"]
        cd.oc.read_json = saved["read_json"]
        cd.oc.write_state = saved["write_state"]
        cd.oc.now_local = saved["now_local"]
        cd.oc.ledger_total = saved["ledger"]
        cd.oc.floor_active = saved["floor"]
        cd.oc.pause_active = saved["pause"]
        cd.oc.halt_active = saved["halt"]
        cd._session_control_path = saved["scpath"]
        cd.RUNLOGS_DIR = saved["runlogs"]
        r.RUNLOGS_DIR = saved["router_runlogs"]
        cd._children.clear()
        cd._children.update(saved["children"])
        tmp.cleanup()


def _refusal_marks(runlogs: Path, being: str, date: str) -> list[Path]:
    run_dir = runlogs / being
    if not run_dir.is_dir():
        return []
    return sorted(
        p for p in run_dir.iterdir()
        if p.is_file() and p.name.startswith(date + "__")
        and "launch-refused" in p.name)


class _RefusalHome:
    """A temp Orchestra home for one refused-launch reproduction."""

    def __init__(self, being: str, date: str = "2026-10-10") -> None:
        import json as _json
        from datetime import timezone as _tz

        import orchestra_router as r
        import warnings_ledger as wl

        self.being = being
        self.date = date
        self.r = r
        self.wl = wl
        self.written: list[dict] = []
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.beings = root / "beings"
        self.mem = self.beings / being / "Memory"
        self.mem.mkdir(parents=True)
        self.scp = self.mem / "session_control.json"
        self.runlogs = root / "runlogs"
        self.runlogs.mkdir()
        self.prog_path = root / "program.json"
        self.prog_path.write_text(_json.dumps({
            "schema_version": 2, "timezone": "UTC", "armed": False,
            "days": {being: {"enabled": True, "model": "ollama/synthetic"}},
        }), encoding="utf-8")
        self.saved = {
            "beings": cd.oc.BEINGS_ROOT,
            "program": cd.oc.PROGRAM_PATH,
            "write_state": cd.oc.write_state,
            "now_local": cd.oc.now_local,
            "ledger": cd.oc.ledger_total,
            "floor": cd.oc.floor_active,
            "pause": cd.oc.pause_active,
            "halt": cd.oc.halt_active,
            "scpath": cd._session_control_path,
            "runlogs": cd.RUNLOGS_DIR,
            "router_runlogs": r.RUNLOGS_DIR,
            "pidalive": cd._pid_alive,
            "spawn": cd._spawn_day,
            "children": dict(cd._children),
        }
        self.spawns: list = []
        cd.oc.BEINGS_ROOT = self.beings
        cd.oc.PROGRAM_PATH = self.prog_path
        cd.oc.write_state = lambda st: self.written.append(st)
        cd.oc.now_local = lambda prog=None: datetime(
            2026, 10, 10, 15, 0, tzinfo=_tz.utc)
        cd.oc.ledger_total = lambda b, d: {
            "turns": 0, "total_tokens": 0, "cost_usd": 0.0}
        cd.oc.floor_active = lambda b: False
        cd.oc.pause_active = lambda b: False
        cd.oc.halt_active = lambda: False
        cd._session_control_path = (
            lambda b: self.beings / b / "Memory" / "session_control.json")
        cd.RUNLOGS_DIR = self.runlogs
        r.RUNLOGS_DIR = self.runlogs
        cd._pid_alive = lambda p: False
        cd._spawn_day = lambda *a, **k: self.spawns.append(a) or "STARTED"
        cd._children.clear()

    def seed(self, claim_pid, identity, *, ended_by="complete",
             ended_at="2026-10-10T08:00:00+00:00",
             summary="Synthetic earlier success.", extra=None) -> None:
        data = {
            "date": self.date,
            "phase": "ended",
            "ended_by": ended_by,
            "ended_at": ended_at,
            "day_summary": summary,
            "day_run_pid": claim_pid,
            "day_claim_created_at": identity,
            "day_launch_identity": identity,
            "day_launch_date": self.date,
            "session_id": "sess-synthetic-1",
            "stop_requested": True,
            "session_pid": 717171,
        }
        if extra:
            data.update(extra)
        cd.oc.atomic_write_json(self.scp, data)

    def close(self) -> None:
        cd.oc.BEINGS_ROOT = self.saved["beings"]
        cd.oc.PROGRAM_PATH = self.saved["program"]
        cd.oc.write_state = self.saved["write_state"]
        cd.oc.now_local = self.saved["now_local"]
        cd.oc.ledger_total = self.saved["ledger"]
        cd.oc.floor_active = self.saved["floor"]
        cd.oc.pause_active = self.saved["pause"]
        cd.oc.halt_active = self.saved["halt"]
        cd._session_control_path = self.saved["scpath"]
        cd.RUNLOGS_DIR = self.saved["runlogs"]
        self.r.RUNLOGS_DIR = self.saved["router_runlogs"]
        cd._pid_alive = self.saved["pidalive"]
        cd._spawn_day = self.saved["spawn"]
        cd._children.clear()
        cd._children.update(self.saved["children"])
        self.tmp.cleanup()

    def public(self) -> dict:
        self.written.clear()
        cd._assemble_state(
            {"beings": {self.being: {"last_woken_date": self.date}}})
        beings = (self.written[-1] if self.written else {}).get("beings", {})
        return beings.get(self.being, {})


def _test_refused_cleanup_does_not_abort_a_newer_session() -> None:
    """M1: B3's merge, then day cleanup, then B3's read-back. Cleanup must
    not stamp an error over the Session's end fields. The day's own refusal
    is still what the console shows."""
    import json as _json

    from run_session import merge_session_control

    being = "hearth-probe-refuse-m1"
    date = "2026-10-10"
    summary = "Synthetic earlier success."
    identity = "2026-10-10T14:00:00+00:00"
    pid = 424242
    new_session = "sess-newer-1"
    child_state = {
        "model": "ollama/synthetic",
        "current_model": "ollama/synthetic",
        "turn_budget": 4,
        "current_turn": None,
        "current_segment_index": None,
        "current_role": "",
        "current_label": "",
        "current_phase": None,
        "model_swap_failed": None,
        "ended_at": None,
        "ended_by": None,
        "turns_used": None,
    }
    home = _RefusalHome(being, date)
    try:
        home.seed(pid, identity, summary=summary)
        merged = merge_session_control(home.scp, {
            "session_id": new_session,
            "session_pid": 818181,
            "started_at": "2026-10-10T15:01:00+00:00",
            "started_by": "/api/session/start",
            "stop_requested": False,
        })
        b3 = merge_session_control(
            home.scp, child_state, expect_session_id=new_session)
        cd._children[being] = cd.Child(
            being, _ExitedProc(pid, 2), date, None)
        cd._reap_children()
        readback = _json.loads(home.scp.read_text(encoding="utf-8"))
        predicate = all(readback.get(k) == v for k, v in child_state.items())
        pub = home.public()
        check("a refused day's cleanup does not fail a newer Session's "
              "read-back",
              merged and b3 and predicate
              and readback.get("session_id") == new_session
              and readback.get("ended_by") is None
              and readback.get("ended_at") is None
              and readback.get("session_pid") == 818181
              and home.spawns == [],
              f"merged={merged} b3={b3} predicate={predicate} "
              f"ended_by={readback.get('ended_by')!r} "
              f"ended_at={readback.get('ended_at')!r} "
              f"session_id={readback.get('session_id')!r}")
        check("that same cleanup still ends the refused day as an error",
              pub.get("running") is False
              and pub.get("phase") == "ended"
              and pub.get("ended_by") == "error"
              and not (pub.get("day_summary") or "").strip()
              and pub.get("ended_at") != "2026-10-10T08:00:00+00:00"
              and summary not in (pub.get("day_summary") or ""),
              f"running={pub.get('running')} phase={pub.get('phase')} "
              f"ended_by={pub.get('ended_by')} "
              f"summary={pub.get('day_summary')!r} "
              f"ended_at={pub.get('ended_at')}")
    finally:
        home.close()


def _test_failed_cleanup_retries_the_refusal() -> None:
    """M2: one failed lock acquire must not drop the refused child. The next
    reap still publishes the refusal. The scheduler is not asked to retry."""
    import warnings_ledger as wl
    from contextlib import contextmanager

    being = "hearth-probe-refuse-m2"
    date = "2026-10-10"
    summary = "Synthetic earlier success."
    identity = "2026-10-10T14:00:00+00:00"
    pid = 424243
    home = _RefusalHome(being, date)
    real_lock = cd.file_lock.locked_file
    fails = {"left": 1}

    @contextmanager
    def _fail_once(target, *args, **kwargs):
        if fails["left"] > 0:
            fails["left"] -= 1
            raise cd.file_lock.LockUnavailable("synthetic")
        with real_lock(target, *args, **kwargs):
            yield True

    try:
        home.seed(pid, identity, summary=summary)
        before = wl.snapshot()
        before_n = next((w.get("count", 0) for w in before
                         if w.get("name") == "day_launch_refused"), 0)
        cd.file_lock.locked_file = _fail_once
        cd._children[being] = cd.Child(
            being, _ExitedProc(pid, 2), date, None)
        cd._reap_children()
        held = being in cd._children
        disk = cd.oc.read_json(home.scp, {})
        cd.file_lock.locked_file = real_lock
        cd._reap_children()
        after = wl.snapshot()
        noted = next((w for w in after
                      if w.get("name") == "day_launch_refused"), None)
        msg = (noted or {}).get("last_message") or ""
        pub = home.public()
        marks = _refusal_marks(home.runlogs, being, date)
        check("a failed cleanup keeps the refused launch for the next reap",
              held and disk.get("ended_by") == "complete"
              and disk.get("day_summary") == summary
              and disk.get("day_run_pid") == pid,
              f"held={held} ended_by={disk.get('ended_by')} "
              f"pid={disk.get('day_run_pid')}")
        check("the next reap publishes the refusal and does not respawn",
              being not in cd._children
              and pub.get("ended_by") == "error"
              and not (pub.get("day_summary") or "").strip()
              and pub.get("last_woken_date") == date
              and marks
              and noted is not None and noted.get("count", 0) >= before_n + 1
              and summary not in msg and "--" not in msg
              and home.spawns == [],
              f"children={being in cd._children} "
              f"ended_by={pub.get('ended_by')} "
              f"summary={pub.get('day_summary')!r} marks={len(marks)} "
              f"warnings={None if noted is None else noted.get('count')} "
              f"spawns={len(home.spawns)}")
    finally:
        cd.file_lock.locked_file = real_lock
        home.close()


def _test_restart_before_reap_does_not_resurrect_an_earlier_day() -> None:
    """M3: a Conductor that died before reap has no child handle. A dead
    claim that never published its own outcome must not read as the earlier
    success. An outcome that generation stamped with its own identity is
    kept. A timestamp is not that stamp."""
    import warnings_ledger as wl

    being = "hearth-probe-refuse-m3"
    date = "2026-10-10"
    summary = "Synthetic earlier success."
    old_ended = "2026-10-10T08:00:00+00:00"
    identity = "2026-10-10T14:00:00+00:00"
    pid = 424244
    home = _RefusalHome(being, date)
    try:
        home.seed(pid, identity, summary=summary, ended_at=old_ended)
        before = wl.snapshot()
        before_n = next((w.get("count", 0) for w in before
                         if w.get("name") == "day_launch_refused"), 0)
        cd._children.clear()
        cd._reap_children()
        pub = home.public()
        marks = _refusal_marks(home.runlogs, being, date)
        after = wl.snapshot()
        noted = next((w for w in after
                      if w.get("name") == "day_launch_refused"), None)
        disk = cd.oc.read_json(home.scp, {})
        check("a restart before reap does not resurrect the earlier day",
              pub.get("running") is False
              and pub.get("phase") == "ended"
              and pub.get("ended_by") == "error"
              and not (pub.get("day_summary") or "").strip()
              and pub.get("ended_at") != old_ended
              and pub.get("last_woken_date") == date
              and marks
              and noted is not None and noted.get("count", 0) >= before_n + 1
              and "day_run_pid" not in disk
              and home.spawns == [],
              f"running={pub.get('running')} phase={pub.get('phase')} "
              f"ended_by={pub.get('ended_by')} "
              f"summary={pub.get('day_summary')!r} "
              f"ended_at={pub.get('ended_at')} marks={len(marks)} "
              f"spawns={len(home.spawns)}")

        home.seed(pid, identity, summary=summary,
                  ended_at="2026-10-10T14:05:00+00:00",
                  extra={"day_outcome_identity": identity})
        for mark in _refusal_marks(home.runlogs, being, date):
            mark.unlink()
        cd._children.clear()
        cd._reap_children()
        kept = home.public()
        check("a generation that published its own end is not rewritten",
              kept.get("ended_by") == "complete"
              and kept.get("day_summary") == summary
              and not _refusal_marks(home.runlogs, being, date)
              and home.spawns == [],
              f"ended_by={kept.get('ended_by')} "
              f"summary={kept.get('day_summary')!r} "
              f"marks={len(_refusal_marks(home.runlogs, being, date))}")
    finally:
        home.close()


def _test_earlier_log_is_not_this_launch() -> None:
    """M4: a same-date log modified just before this launch, or stamped in
    the future, is not this launch's log. The refusal record is."""
    from datetime import timezone as _tz

    being = "hearth-probe-refuse-m4"
    date = "2026-10-10"
    identity = "2026-10-10T14:00:00+00:00"
    pid = 424245
    home = _RefusalHome(being, date)
    try:
        home.seed(pid, identity)
        run_dir = home.runlogs / being
        run_dir.mkdir()
        earlier = run_dir / f"{date}__run-earlier.log"
        earlier.write_text("earlier per-run success\n", encoding="utf-8")
        os.utime(earlier, (999.5, 999.5))
        child = cd.Child(being, _ExitedProc(pid, 2), date, None)
        child.started_at = datetime.fromtimestamp(
            1000, tz=_tz.utc).isoformat()
        cd._children[being] = child
        cd._reap_children()
        tail = home.r._tail_runlog(being, date)
        joined = "\n".join(tail)
        marks = _refusal_marks(home.runlogs, being, date)
        check("a subsecond-earlier log is not this refused launch's log",
              _REFUSED_LAUNCH_LINE in joined
              and "earlier per-run success" not in joined
              and marks,
              f"tail={tail} marks={len(marks)}")

        home.seed(pid, "2026-10-10T16:00:00+00:00")
        for mark in list(marks):
            mark.unlink()
        os.utime(earlier, (time.time() + 10000, time.time() + 10000))
        cd._children[being] = cd.Child(
            being, _ExitedProc(pid, 2), date, None)
        cd._reap_children()
        tail2 = home.r._tail_runlog(being, date)
        joined2 = "\n".join(tail2)
        check("a future-stamped earlier log is not this refused launch's log",
              _REFUSED_LAUNCH_LINE in joined2
              and "earlier per-run success" not in joined2
              and _refusal_marks(home.runlogs, being, date),
              f"tail={tail2}")
    finally:
        home.close()


def _test_session_end_is_not_this_launch_outcome() -> None:
    """M1: a Session that finishes after a refused launch is not that launch's
    outcome. Restart with no child must record the refusal, and the card must
    not show the Session's end with the earlier day's summary."""
    from run_session import merge_session_control

    being = "hearth-probe-refuse-sess"
    date = "2026-10-10"
    summary = "Synthetic earlier success."
    identity = "2026-10-10T14:00:00+00:00"
    pid = 424246
    home = _RefusalHome(being, date)
    try:
        home.seed(pid, identity, summary=summary,
                  ended_at="2026-10-10T08:00:00+00:00",
                  extra={"day_launch_identity": identity,
                         "day_launch_date": date})
        merged = merge_session_control(home.scp, {
            "ended_at": "2026-10-10T14:30:00+00:00",
            "ended_by": "turn_budget",
            "turns_used": 4,
        })
        cd._children.clear()
        cd._reap_children()
        pub = home.public()
        disk = cd.oc.read_json(home.scp, {})
        marks = _refusal_marks(home.runlogs, being, date)
        check("a Session end is not this refused launch's outcome",
              merged and pub.get("ended_by") == "error"
              and pub.get("phase") == "ended"
              and not (pub.get("day_summary") or "").strip()
              and disk.get("ended_by") == "turn_budget"
              and marks and home.spawns == [],
              f"ended_by={pub.get('ended_by')}; "
              f"day_summary={pub.get('day_summary')!r}; marks={len(marks)}")
    finally:
        home.close()


def _test_seed_is_not_this_launch_outcome() -> None:
    """M1: a startup seed is not a final outcome. Recovery must not keep the
    previous complete result just because seeded_at is after the claim."""
    import day_runtime as dr

    being = "hearth-probe-refuse-seed"
    date = "2026-10-10"
    summary = "Synthetic earlier success."
    identity = "2026-10-10T14:00:00+00:00"
    pid = 424247
    home = _RefusalHome(being, date)
    try:
        home.seed(pid, identity, summary=summary,
                  ended_at="2026-10-10T08:00:00+00:00",
                  extra={"day_launch_identity": identity,
                         "day_launch_date": date})
        dr._seed_session_control(being, date, "run-synthetic",
                                 boundary=identity, beings_root=home.beings)
        seeded = cd.oc.read_json(home.scp, {})
        cd._children.clear()
        cd._reap_children()
        pub = home.public()
        marks = _refusal_marks(home.runlogs, being, date)
        check("a seed is not this refused launch's outcome",
              seeded.get("phase") == "arrival"
              and seeded.get("day_outcome_identity") != identity
              and pub.get("ended_by") == "error"
              and pub.get("phase") == "ended"
              and not (pub.get("day_summary") or "").strip()
              and marks and home.spawns == [],
              f"ended_by={pub.get('ended_by')}; phase={pub.get('phase')}; "
              f"day_summary={pub.get('day_summary')!r}; marks={len(marks)}")

        home.seed(os.getpid(), identity, summary="Synthetic newer success.",
                  extra={"day_launch_identity": identity,
                         "day_launch_date": date,
                         "day_claim_created_at": identity})
        dr._publish_status(being, home.beings, phase="ended",
                           ended_by="complete",
                           ended_at="2026-10-10T14:05:00+00:00",
                           day_summary="Synthetic newer success.",
                           launch_identity=identity)
        stamped = cd.oc.read_json(home.scp, {})
        check("a final outcome carries this launch's identity",
              stamped.get("day_outcome_identity") == identity
              and stamped.get("ended_by") == "complete",
              f"outcome={stamped.get('day_outcome_identity')!r} "
              f"ended_by={stamped.get('ended_by')}")
    finally:
        home.close()


def _finish_newer_day(home, being, date, summary) -> None:
    disk = cd.oc.read_json(home.scp, {})
    ident = disk.get("day_claim_created_at")
    disk["ended_by"] = "complete"
    disk["ended_at"] = "2099-01-01T00:00:00+00:00"
    disk["day_summary"] = summary
    disk["phase"] = "ended"
    disk["day_outcome_identity"] = ident
    cd.oc.atomic_write_json(home.scp, disk)
    run_dir = home.runlogs / being
    run_dir.mkdir(exist_ok=True)
    (run_dir / f"{date}__run-newer.log").write_text(
        summary + "\n", encoding="utf-8")
    cd._children.clear()
    cd._reap_children()


def _test_crash_before_clear_does_not_show_an_older_refusal() -> None:
    """M2: the claim is saved, then the Conductor dies before it deletes the
    older refusal record. A later day that finishes must not read as refused."""
    being = "hearth-probe-refuse-crash"
    date = "2026-10-10"
    summary = "Synthetic newer success."
    old_id = "2026-10-10T12:00:00+00:00"
    home = _RefusalHome(being, date)
    saved_clear = cd._clear_refused_launch
    saved_popen = cd.subprocess.Popen
    try:
        cd._write_refusal_record(being, date, old_id)
        cd._spawn_day = home.saved["spawn"]
        cd.subprocess.Popen = lambda *a, **k: _FakeProc()
        cd._manual_session_live = lambda b: False

        def _crash(*_a, **_k):
            raise RuntimeError("crash before clear")

        cd._clear_refused_launch = _crash
        crashed = False
        try:
            cd._spawn_day(being, {"enabled": True}, date, "")
        except RuntimeError:
            crashed = True
        disk = cd.oc.read_json(home.scp, {})
        check("the launch identity is saved with the claim, before cleanup",
              crashed and disk.get("day_launch_identity")
              and disk.get("day_launch_date") == date
              and disk.get("day_run_pid") == _FakeProc.pid
              and _refusal_marks(home.runlogs, being, date),
              f"crashed={crashed} ident={disk.get('day_launch_identity')!r} "
              f"date={disk.get('day_launch_date')!r} "
              f"pid={disk.get('day_run_pid')} "
              f"marks={len(_refusal_marks(home.runlogs, being, date))}")
        cd._clear_refused_launch = saved_clear
        _finish_newer_day(home, being, date, summary)
        pub = home.public()
        tail = "\n".join(home.r._tail_runlog(being, date))
        check("a later success is not the older refusal the cleanup missed",
              pub.get("ended_by") == "complete"
              and pub.get("day_summary") == summary
              and _REFUSED_LAUNCH_LINE not in tail
              and summary in tail,
              f"ended_by={pub.get('ended_by')} "
              f"summary={pub.get('day_summary')!r} tail={tail!r}")
    finally:
        cd._clear_refused_launch = saved_clear
        cd.subprocess.Popen = saved_popen
        home.close()


def _test_unlink_failure_does_not_keep_an_old_refusal() -> None:
    """M2: deleting the older record fails. Restart after the newer day
    finishes must still show that day, not the record that could not be
    removed."""
    being = "hearth-probe-refuse-unlink"
    date = "2026-10-10"
    summary = "Synthetic newer success."
    old_id = "2026-10-10T12:00:00+00:00"
    home = _RefusalHome(being, date)
    saved_popen = cd.subprocess.Popen
    real_unlink = Path.unlink

    def _unlink(self, *a, **k):
        if "launch-refused" in self.name:
            raise OSError("synthetic unlink")
        return real_unlink(self, *a, **k)

    try:
        cd._write_refusal_record(being, date, old_id)
        cd._spawn_day = home.saved["spawn"]
        cd.subprocess.Popen = lambda *a, **k: _FakeProc()
        cd._manual_session_live = lambda b: False
        Path.unlink = _unlink
        started = cd._spawn_day(being, {"enabled": True}, date, "")
        Path.unlink = real_unlink
        kept = _refusal_marks(home.runlogs, being, date)
        _finish_newer_day(home, being, date, summary)
        pub = home.public()
        tail = "\n".join(home.r._tail_runlog(being, date))
        check("an unlink failure does not make a later success look refused",
              started == "STARTED" and kept
              and pub.get("ended_by") == "complete"
              and pub.get("day_summary") == summary
              and _REFUSED_LAUNCH_LINE not in tail
              and summary in tail,
              f"started={started} marks={len(kept)} "
              f"ended_by={pub.get('ended_by')} "
              f"summary={pub.get('day_summary')!r} tail={tail!r}")
    finally:
        Path.unlink = real_unlink
        cd.subprocess.Popen = saved_popen
        home.close()


def _test_previous_day_end_does_not_hide_todays_refusal() -> None:
    """M3: yesterday's day ended after midnight. Today's refused launch is
    recorded under today. The card must use that requested date, not
    yesterday's ledger date."""
    from datetime import timezone as _tz

    being = "hearth-probe-refuse-midnight"
    yesterday = "2026-10-09"
    today = "2026-10-10"
    summary = "Synthetic earlier success."
    identity = "2026-10-10T00:10:00+00:00"
    pid = 424248
    home = _RefusalHome(being, yesterday)
    try:
        cd.oc.now_local = lambda prog=None: datetime(
            2026, 10, 10, 0, 10, tzinfo=_tz.utc)
        home.seed(pid, identity, summary=summary,
                  ended_at="2026-10-10T00:05:00+00:00")
        run_dir = home.runlogs / being
        run_dir.mkdir()
        (run_dir / f"{yesterday}__run-earlier.log").write_text(
            summary + "\n", encoding="utf-8")
        cd._children[being] = cd.Child(
            being, _ExitedProc(pid, 2), today, None)
        cd._reap_children()
        pub = home.public()
        asked = pub.get("day_date") or ""
        tail = "\n".join(home.r._tail_runlog(being, asked))
        marks = _refusal_marks(home.runlogs, being, today)
        check("yesterday's end does not hide today's refused launch",
              pub.get("ended_by") == "error"
              and asked == today
              and not (pub.get("day_summary") or "").strip()
              and marks
              and _REFUSED_LAUNCH_LINE in tail
              and summary not in tail,
              f"ended_by={pub.get('ended_by')}; day_date={asked}; "
              f"day_summary={pub.get('day_summary')!r}")
    finally:
        home.close()


def _test_same_pid_different_identity_is_not_this_launch() -> None:
    """A reused pid is not the same launch. Cleanup of the older identity
    must not release the newer claim, and the older record must not be the
    card or the log."""
    being = "hearth-probe-refuse-pid"
    date = "2026-10-10"
    summary = "Synthetic newer success."
    old_id = "2026-10-10T14:00:00+00:00"
    new_id = "2026-10-10T16:00:00+00:00"
    pid = 424249
    home = _RefusalHome(being, date)
    try:
        cd._write_refusal_record(being, date, old_id)
        home.seed(pid, new_id, summary=summary,
                  ended_at="2026-10-10T16:05:00+00:00",
                  extra={"day_launch_identity": new_id,
                         "day_launch_date": date,
                         "day_outcome_identity": new_id})
        cd._children[being] = cd.Child(
            being, _ExitedProc(pid, 2), date, None, old_id)
        cd._reap_children()
        disk = cd.oc.read_json(home.scp, {})
        run_dir = home.runlogs / being
        (run_dir / f"{date}__run-newer.log").write_text(
            summary + "\n", encoding="utf-8")
        pub = home.public()
        tail = "\n".join(home.r._tail_runlog(being, date))
        check("the same pid with a different identity does not own this launch",
              disk.get("day_run_pid") == pid
              and disk.get("day_claim_created_at") == new_id
              and disk.get("day_launch_identity") == new_id
              and pub.get("ended_by") == "complete"
              and pub.get("day_summary") == summary
              and _REFUSED_LAUNCH_LINE not in tail
              and summary in tail,
              f"pid={disk.get('day_run_pid')} "
              f"claim={disk.get('day_claim_created_at')!r} "
              f"ended_by={pub.get('ended_by')} "
              f"summary={pub.get('day_summary')!r} tail={tail!r}")
    finally:
        home.close()


def _test_manual_runtime_does_not_finish_a_refused_launch() -> None:
    """A manual day, started while the Conductor is down, must not publish
    its finish under a dead scheduled launch's identity. Restart then records
    that launch's refusal, not the manual stop."""
    import day_runtime as dr
    import being_config
    import model_swap
    import turn_lease

    being = "hearth-probe-refuse-manual"
    date = "2026-10-10"
    summary = "Synthetic earlier success."
    identity = "2026-10-10T14:00:00+00:00"
    manual_at = "2026-10-10T14:05:00+00:00"
    pid = 424250
    home = _RefusalHome(being, date)
    paid: list = []

    def _no_turn(*_a, **_k):
        paid.append("turn")
        raise RuntimeError("paid")

    saved = {
        "load": being_config.load,
        "capability": being_config.capability,
        "agent_id_for": being_config.agent_id_for,
        "handle_of": model_swap._handle_of,
        "do_turn": dr.do_turn,
        "sig": dr._install_signal_handlers,
        "runlog": dr._runlog,
        "stop": dr._STOP.get("requested"),
        "tl": turn_lease.LEASES_DIR,
        "oc_tl": dr.oc.LEASES_DIR,
    }

    class _NS:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    try:
        home.seed(pid, identity, summary=summary,
                  extra={"stop_requested": True,
                         "stop_requested_at": "2026-10-10T14:01:00+00:00"})
        being_config.load = lambda b: {"agent_id": "agent-fake",
                                       "status": "active"}
        being_config.capability = lambda b, name, default=False: True
        being_config.agent_id_for = lambda b: "agent-fake"
        model_swap._handle_of = lambda cfg: "ollama/synthetic"
        dr.do_turn = _no_turn
        dr._install_signal_handlers = lambda: None
        dr._runlog = lambda *_a, **_k: None
        dr._STOP["requested"] = False
        leases = Path(home.tmp.name) / "leases"
        turn_lease.LEASES_DIR = leases
        dr.oc.LEASES_DIR = leases
        client = _NS(agents=_NS(
            retrieve=lambda agent_id: _NS(
                llm_config=_NS(model="ollama/synthetic"))))
        result, err = {}, None
        try:
            result = dr.run_day(client, being, {}, date,
                                beings_root=home.beings, dry_run=False,
                                spawned_at=manual_at)
        except Exception as e:  # noqa: BLE001 — the failure is the observation
            err = type(e).__name__
        published = cd.oc.read_json(home.scp, {})
        cd._children.clear()
        cd._reap_children()
        disk = cd.oc.read_json(home.scp, {})
        pub = home.public()
        marks = _refusal_marks(home.runlogs, being, date)
        check("a manual day does not finish a refused scheduled launch",
              err is None
              and result.get("ended_by") == "stopped"
              and paid == []
              and os.getpid() != pid
              and published.get("day_outcome_identity") != identity
              and pub.get("ended_by") == "error"
              and not (pub.get("day_summary") or "").strip()
              and marks
              and "day_run_pid" not in disk
              and summary not in (pub.get("day_summary") or ""),
              f"err={err} ended_by={result.get('ended_by')} paid={paid} "
              f"outcome={published.get('day_outcome_identity')!r} "
              f"card={pub.get('ended_by')} "
              f"summary={pub.get('day_summary')!r} marks={len(marks)} "
              f"claim={disk.get('day_run_pid')}")
    finally:
        being_config.load = saved["load"]
        being_config.capability = saved["capability"]
        being_config.agent_id_for = saved["agent_id_for"]
        model_swap._handle_of = saved["handle_of"]
        dr.do_turn = saved["do_turn"]
        dr._install_signal_handlers = saved["sig"]
        dr._runlog = saved["runlog"]
        dr._STOP["requested"] = saved["stop"]
        turn_lease.LEASES_DIR = saved["tl"]
        dr.oc.LEASES_DIR = saved["oc_tl"]
        home.close()


def _test_publisher_does_not_borrow_a_different_identity() -> None:
    """A final publisher with its own different identity must not stamp the
    disk claim. Restart then records the refusal, not that finish."""
    import day_runtime as dr

    being = "hearth-probe-refuse-pubid"
    date = "2026-10-10"
    summary = "Synthetic manual finish."
    identity = "2026-10-10T14:00:00+00:00"
    other = "2026-10-10T14:05:00+00:00"
    pid = 424251
    home = _RefusalHome(being, date)
    try:
        home.seed(pid, identity, summary="Synthetic earlier success.",
                  extra={"day_launch_identity": identity,
                         "day_launch_date": date})
        dr._publish_status(being, home.beings, phase="ended",
                           ended_by="complete", ended_at=other,
                           day_summary=summary, launch_identity=other)
        stamped = cd.oc.read_json(home.scp, {})
        cd._children.clear()
        cd._reap_children()
        pub = home.public()
        marks = _refusal_marks(home.runlogs, being, date)
        check("a different identity does not publish this launch's outcome",
              os.getpid() != pid
              and stamped.get("day_outcome_identity") != identity
              and stamped.get("ended_by") == "complete"
              and pub.get("ended_by") == "error"
              and not (pub.get("day_summary") or "").strip()
              and marks
              and summary not in (pub.get("day_summary") or ""),
              f"outcome={stamped.get('day_outcome_identity')!r} "
              f"card={pub.get('ended_by')} "
              f"summary={pub.get('day_summary')!r} marks={len(marks)}")
    finally:
        home.close()


def _test_a_wake_time_already_past_is_not_started_on_open() -> None:
    """O3-02 (final readiness review, 2026-10-11): opening the Orchestra at
    3 pm started, within seconds and all together, every day whose wake time
    had already passed; so did saving such a wake time while it was open. A
    wake time is now started only if it arrived AFTER the Orchestra was opened
    and after that day's wake time was last set. All paths are a tempdir."""
    import json
    from datetime import timezone
    from unittest import mock
    import orchestra_common as oc
    import orchestra_router as r

    print("\n-- O3-02: a wake time already past is not started on open --")
    utc = timezone.utc

    def at(day, hh, mm=0):
        return datetime(2026, 10, day, hh, mm, tzinfo=utc)

    def due(now, wake, armed_at=None, set_at=None):
        prog = {"timezone": "UTC"}
        if armed_at is not None:
            prog["armed_at"] = armed_at
        day = {"wake": wake}
        if set_at is not None:
            day["wake_set_at"] = set_at
        with mock.patch.object(cd.oc, "now_local", lambda prog=None: now):
            return cd._due_today(day, prog)

    check("O3-02 opened at 14:59 with a 09:00 wake: NOT started at 15:00 "
          "(it had already passed when the Orchestra was opened)",
          due(at(12, 15), "09:00", armed_at=at(12, 14, 59).isoformat()) is False)
    check("O3-02 opened at 08:00: the 09:00 wake starts at 09:00, and still "
          "counts as due later that day (a held or paused day is not lost)",
          due(at(12, 9), "09:00", armed_at=at(12, 8).isoformat()) is True
          and due(at(12, 15), "09:00", armed_at=at(12, 8).isoformat()) is True
          and due(at(12, 8, 59), "09:00", armed_at=at(12, 8).isoformat()) is False)
    check("O3-02 the day after opening, the wake time starts as scheduled",
          due(at(13, 9), "09:00", armed_at=at(12, 15).isoformat()) is True)
    check("O3-02 a wake time SAVED after it passed (the Orchestra already "
          "open) is not started that day; one saved for later today is",
          due(at(12, 15), "09:00", armed_at=at(11, 8).isoformat(),
              set_at=at(12, 14).isoformat()) is False
          and due(at(12, 16), "16:00", armed_at=at(11, 8).isoformat(),
                  set_at=at(12, 14).isoformat()) is True
          and due(at(13, 9), "09:00", armed_at=at(11, 8).isoformat(),
                  set_at=at(12, 14).isoformat()) is True)
    naive_ok = True
    try:
        with mock.patch.object(cd.oc, "now_local",
                               lambda prog=None: datetime(2026, 10, 12, 15, 0)):
            naive = cd._due_today({"wake": "09:00"},
                                  {"armed_at": at(12, 14).isoformat()})
    except Exception:  # noqa: BLE001
        naive_ok, naive = False, None
    check("O3-02 a program with no stamps (written before this rule), or "
          "stamps that cannot be read, holds nothing back — and never raises",
          due(at(12, 15), "09:00") is True
          and due(at(12, 15), "09:00", armed_at="not-a-time",
                  set_at="") is True
          and naive_ok and naive is True, f"naive_ok={naive_ok}")

    with tempfile.TemporaryDirectory() as td:
        prog_path = Path(td) / "program.json"
        with mock.patch.object(oc, "PROGRAM_PATH", prog_path):
            oc.atomic_write_json(prog_path, {
                "schema_version": 2, "armed": False, "timezone": "UTC",
                "days": {"hearth-probe-a": {"wake": "09:00"}}})
            before = oc.utc_now()
            cd._persist_armed(True)
            opened = json.loads(prog_path.read_text())
            stamp = opened.get("armed_at")
            cd._persist_armed(False)
            closed = json.loads(prog_path.read_text())
            cd._persist_armed(True)
            r._persist_armed_direct(False)
            closed_direct = json.loads(prog_path.read_text())
        try:
            stamped_now = (datetime.fromisoformat(stamp) >= before)
        except (TypeError, ValueError):
            stamped_now = False
        check("O3-02 opening records WHEN (program.armed_at); closing — by "
              "the Conductor or directly by the console's Close — removes it; "
              "the rest of the program is kept",
              opened.get("armed") is True and stamped_now
              and closed.get("armed") is False and "armed_at" not in closed
              and closed_direct.get("armed") is False
              and "armed_at" not in closed_direct
              and closed_direct.get("days") == {
                  "hearth-probe-a": {"wake": "09:00"}},
              f"opened={opened} closed={closed} direct={closed_direct}")

    # the save path: stamps are the Hearth's, never the request body's.
    existing = {"armed": True, "armed_at": "2026-10-11T08:00:00+00:00", "days": {
        "hearth-probe-a": {"wake": "09:00", "enabled": True,
                           "wake_set_at": "2026-10-01T00:00:00+00:00"},
        "hearth-probe-b": {"wake": "09:00", "enabled": True,
                           "wake_set_at": "2026-10-01T00:00:00+00:00"},
        "hearth-probe-c": {"wake": "10:00", "enabled": False,
                           "wake_set_at": "2026-10-01T00:00:00+00:00"},
        "hearth-probe-e": {"wake": "09:00"}}}
    doc = {"armed_at": "1999-01-01T00:00:00+00:00", "days": {
        "hearth-probe-a": {"wake": "09:00", "enabled": True, "model": "x"},
        "hearth-probe-b": {"wake": "07:30", "enabled": True,
                           "wake_set_at": "1999-01-01T00:00:00+00:00"},
        "hearth-probe-c": {"wake": "10:00", "enabled": True},
        "hearth-probe-d": {"wake": "09:00"},
        "hearth-probe-e": {"wake": "09:00",
                           "wake_set_at": "1999-01-01T00:00:00+00:00"}}}
    t0 = oc.utc_now()
    oc.carry_schedule_stamps(doc, existing)

    def _fresh(name):
        try:
            return datetime.fromisoformat(doc["days"][name]["wake_set_at"]) >= t0
        except (KeyError, TypeError, ValueError):
            return False

    check("O3-02 a save keeps the opening time from disk (never the body's), "
          "keeps an unchanged day's stamp, and stamps NOW a day whose wake "
          "time changed, that was switched on, or that is new",
          doc.get("armed_at") == "2026-10-11T08:00:00+00:00"
          and doc["days"]["hearth-probe-a"]["wake_set_at"]
          == "2026-10-01T00:00:00+00:00"
          and _fresh("hearth-probe-b") and _fresh("hearth-probe-c")
          and _fresh("hearth-probe-d")
          and "wake_set_at" not in doc["days"]["hearth-probe-e"],
          f"doc={doc}")
    doc2 = {"armed_at": "1999-01-01T00:00:00+00:00", "days": {}}
    oc.carry_schedule_stamps(doc2, {"armed": False})
    check("O3-02 a save over a closed Orchestra carries no opening time",
          "armed_at" not in doc2, f"doc2={doc2}")

    # the scheduler: opened after both wake times -> nothing starts by itself;
    # an explicit Start still does.
    save = {k: getattr(cd.oc, k) for k in (
        "read_json", "now_local", "halt_active", "day_should_wait",
        "drain_commands", "mark_processed")}
    save_spawn = cd._spawn_day
    try:
        prog = {"armed": True, "timezone": "UTC",
                "armed_at": at(12, 15).isoformat(),
                "days": {"hearth-probe-a": {"enabled": True, "wake": "09:00"},
                         "hearth-probe-b": {"enabled": True, "wake": "09:30"},
                         "hearth-probe-c": {"enabled": True, "wake": "16:00"}}}
        real_read = save["read_json"]
        cd.oc.read_json = lambda path, default=None: (
            prog if path == cd.oc.PROGRAM_PATH else real_read(path, default))
        cd.oc.halt_active = lambda: False
        cd.oc.day_should_wait = lambda b: False
        spawned: list = []
        cd._spawn_day = lambda being, day, dl, mn: (spawned.append(being)
                                                    or "STARTED")
        _reset()
        cd.oc.now_local = lambda prog=None: at(12, 15, 0)
        cd._schedule({"beings": {}})
        at_open = list(spawned)
        cd.oc.now_local = lambda prog=None: at(12, 16, 0)
        cd._schedule({"beings": {}})
        at_four = list(spawned)
        spawned.clear()
        cd.oc.now_local = lambda prog=None: at(13, 9, 30)
        cd._schedule({"beings": {}})
        next_day = sorted(spawned)
        spawned.clear()
        cd.oc.now_local = lambda prog=None: at(12, 15, 0)
        cd.oc.drain_commands = lambda: [
            (Path("c1"), {"action": "start_now", "being": "hearth-probe-a"})]
        cd.oc.mark_processed = lambda path: None
        cd._handle_commands({"beings": {}})
        check("O3-02 scheduler: opened at 15:00 with 09:00 and 09:30 wakes — "
              "NOTHING starts on open; the 16:00 wake starts at 16:00; both "
              "morning wakes start the next day",
              at_open == [] and at_four == ["hearth-probe-c"]
              and next_day == ["hearth-probe-a", "hearth-probe-b"],
              f"at_open={at_open} at_four={at_four} next_day={next_day}")
        check("O3-02 an explicit Start still starts a day whose wake time "
              "has passed", spawned == ["hearth-probe-a"], f"spawned={spawned}")
    finally:
        for k, v in save.items():
            setattr(cd.oc, k, v)
        cd._spawn_day = save_spawn
        _reset()


def _test_start_deferred() -> None:
    """A Start pressed while the being was in the Lounge, or paused, is
    told on the day's card and cleared when the day starts."""
    import json
    from datetime import timedelta, timezone
    import orchestra_common as oc

    print("\n-- a Start that was not acted on is said on the card --")
    being = "hearth-probe-floor"
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    homes = root / "beings"
    (homes / being / "Memory").mkdir(parents=True)
    orch = {
        "ORCHESTRA_ROOT": root / "orch",
        "PROGRAM_PATH": root / "orch" / "program.json",
        "STATE_PATH": root / "orch" / "state.json",
        "COMMANDS_DIR": root / "orch" / "commands",
        "PROCESSED_DIR": root / "orch" / "commands" / "processed",
        "FLOOR_DIR": root / "orch" / "floor",
        "PAUSES_DIR": root / "orch" / "pauses",
        "LEDGER_DIR": root / "orch" / "ledger",
        "LEASES_DIR": root / "orch" / "leases",
        "PRICES_PATH": root / "orch" / "prices.json",
        "HALT_PATH": root / "orch" / "HALT",
        "BEINGS_ROOT": homes,
    }
    saved = {k: getattr(oc, k) for k in orch}
    saved_spawn = cd._spawn_day
    saved_drain = cd.oc.drain_commands
    saved_mark = cd.oc.mark_processed
    cd._deferred.clear()
    cd._held.clear()
    try:
        for k, v in orch.items():
            setattr(oc, k, v)
        oc.ensure_dirs()
        prog = {"schema_version": 2, "armed": False, "timezone": "UTC",
                "days": {being: {"enabled": True, "model": "openai/gpt-4o"}}}
        (orch["PROGRAM_PATH"]).write_text(json.dumps(prog), encoding="utf-8")
        exp = (oc.utc_now() + timedelta(minutes=5)).replace(
            second=0, microsecond=0)
        oc.atomic_write_json(oc._floor_path(being), {
            "holder": "lounge", "expires_at": exp.isoformat(),
            "set_at": oc.iso(oc.utc_now()),
        })
        spawned: list = []
        cd._spawn_day = lambda *a, **k: spawned.append(a) or "STARTED"
        cd.oc.drain_commands = lambda: [
            (Path("c-floor"), {"action": "start_now", "being": being})]
        cd.oc.mark_processed = lambda p: None
        cd._handle_commands({"beings": {}})
        check("start_now on a live Lounge floor does not start the day",
              spawned == [] and being in cd._deferred
              and cd._deferred[being].get("how") == "floor",
              f"spawned={spawned} deferred={cd._deferred}")
        cd._assemble_state({"beings": {}})
        pub = json.loads(orch["STATE_PATH"].read_text(encoding="utf-8"))
        held = pub["beings"][being].get("held")
        clock = exp.astimezone(timezone.utc).strftime("%H:%M")
        check("the card's held line names the Lounge and when to press "
              "Start again",
              held == {"how": "floor", "by": "start", "other": being,
                       "until": clock},
              f"held={held} clock={clock}")
        later = (exp + timedelta(minutes=4)).replace(second=0, microsecond=0)
        oc.atomic_write_json(oc._floor_path(being), {
            "holder": "lounge", "expires_at": later.isoformat(),
            "set_at": oc.iso(oc.utc_now()),
        })
        cd._assemble_state({"beings": {}})
        pub = json.loads(orch["STATE_PATH"].read_text(encoding="utf-8"))
        held = pub["beings"][being].get("held")
        later_clock = later.astimezone(timezone.utc).strftime("%H:%M")
        check("a longer Lounge floor moves the card's again-after time",
              isinstance(held, dict) and held.get("until") == later_clock
              and held.get("until") != clock and held.get("how") == "floor",
              f"held={held} was={clock} now={later_clock}")
        saved_prog = json.loads(orch["PROGRAM_PATH"].read_text(encoding="utf-8"))
        empty = dict(saved_prog)
        empty["days"] = {}
        orch["PROGRAM_PATH"].write_text(json.dumps(empty), encoding="utf-8")
        cd._assemble_state({"beings": {}})
        orch["PROGRAM_PATH"].write_text(json.dumps(saved_prog), encoding="utf-8")
        cd._assemble_state({"beings": {}})
        pub = json.loads(orch["STATE_PATH"].read_text(encoding="utf-8"))
        check("removing the program entry forgets the notice, so putting "
              "the name back does not resurrect it",
              being not in cd._deferred
              and pub["beings"][being].get("held") is None,
              f"deferred={cd._deferred} held={pub['beings'][being].get('held')}")
        oc.clear_floor(being)
        cd._assemble_state({"beings": {}})
        pub = json.loads(orch["STATE_PATH"].read_text(encoding="utf-8"))
        check("the notice is gone once the Lounge wait has ended",
              pub["beings"][being].get("held") is None
              and being not in cd._deferred,
              f"held={pub['beings'][being].get('held')}")
        pause_exp = (oc.utc_now() + timedelta(hours=2)).replace(
            second=0, microsecond=0)
        oc.atomic_write_json(oc._pause_path(being), {
            "holder": "steward", "expires_at": pause_exp.isoformat(),
            "set_at": oc.iso(oc.utc_now()),
        })
        cd.oc.drain_commands = lambda: [
            (Path("c-pause"), {"action": "start_now", "being": being})]
        cd._handle_commands({"beings": {}})
        cd._assemble_state({"beings": {}})
        pub = json.loads(orch["STATE_PATH"].read_text(encoding="utf-8"))
        held = pub["beings"][being].get("held")
        pause_clock = pause_exp.astimezone(timezone.utc).strftime("%H:%M")
        check("a paused Start is said in its own words, not the Lounge's",
              held == {"how": "paused", "by": "start", "other": being,
                       "until": pause_clock},
              f"held={held}")
        cd.oc.drain_commands = lambda: [
            (Path("c-go"), {"action": "start_now", "being": being})]
        oc.clear_pause(being)
        cd._handle_commands({"beings": {}})
        check("once the day does start, the notice is cleared",
              spawned == [True] or len(spawned) == 1
              and being not in cd._deferred,
              f"spawned={len(spawned)} deferred={cd._deferred}")
    finally:
        for k, v in saved.items():
            setattr(oc, k, v)
        cd._spawn_day = saved_spawn
        cd.oc.drain_commands = saved_drain
        cd.oc.mark_processed = saved_mark
        cd._deferred.clear()
        cd._held.clear()
        tmp.cleanup()


def _test_one_local_model_at_a_time() -> None:
    """K-S1 / O3-05 (final readiness review, 2026-10-11): nothing stopped two
    due beings starting together on two different local models, or a day
    switching the model server under another being's turn. The spawn gate now
    holds a local-body day while ANOTHER being has a day running, or a turn in
    flight, on a DIFFERENT local body. A private house: tempdir manifests,
    program, session_control, leases and runlogs; no process is started."""
    import contextlib
    import json
    from datetime import timezone
    from unittest import mock
    import being_config
    import turn_lease
    import yaml

    print("\n-- K-S1: one local model at a time --")
    LLAMA_A = "openai-proxy/ks1-body-a"
    LLAMA_B = "openai-proxy/ks1-body-b"
    OLLAMA = "ollama/ks1-small"
    API = "anthropic/ks1-api"
    ash, elm, oak = "hearth-probe-ash", "hearth-probe-elm", "hearth-probe-oak"

    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        root = Path(td)
        beings, leases = root / "beings", root / "leases"
        beings.mkdir()
        prog_path = root / "program.json"
        written: list = []
        popens: list = []

        def _manifest(being, model=None):
            doc = {"schema_version": 1, "status": "active", "name": being}
            if model:
                doc["runtime"] = {"model": model}
            (beings / f"{being}.yaml").write_text(yaml.safe_dump(doc),
                                                  encoding="utf-8")

        def _program(days, armed=True):
            prog_path.write_text(json.dumps({
                "schema_version": 2, "timezone": "UTC", "armed": armed,
                "days": days}), encoding="utf-8")

        def _fake_popen(argv, **kw):
            popens.append(argv)
            return _FakeProc()

        for target, name, value in (
                (cd, "_local_model_conflict", _REAL_LOCAL_GATE),
                (being_config, "BEINGS_ROOT", beings),
                (cd.oc, "BEINGS_ROOT", beings),
                (cd.oc, "PROGRAM_PATH", prog_path),
                (cd.oc, "LEASES_DIR", leases),
                (turn_lease, "LEASES_DIR", leases),
                (cd, "RUNLOGS_DIR", root / "runlogs"),
                (cd, "_manual_session_live", lambda b: False),
                (cd, "_pid_alive", lambda pid: False),
                (cd.subprocess, "Popen", _fake_popen),
                (cd.oc, "halt_active", lambda: False),
                (cd.oc, "day_should_wait", lambda b: False),
                (cd.oc, "floor_active", lambda b: False),
                (cd.oc, "pause_active", lambda b: False),
                (cd.oc, "ledger_total", lambda b, d: {
                    "turns": 0, "total_tokens": 0, "cost_usd": 0.0}),
                (cd.oc, "write_state", lambda state: written.append(state)),
                (cd.oc, "now_local", lambda prog=None: datetime(
                    2026, 10, 12, 9, 0, tzinfo=timezone.utc))):
            st.enter_context(mock.patch.object(target, name, value))
        _reset()
        cd._held.clear()
        gate = cd._local_model_conflict

        def _awake(being):
            cd._children[being] = cd.Child(being, _FakeProc(), "2026-10-12", None)

        try:
            # ---- the read itself -------------------------------------------
            for b in (ash, elm, oak):
                _manifest(b)
            _program({ash: {"model": LLAMA_A}, elm: {"model": LLAMA_B},
                      oak: {"model": API}})
            check("K-S1 nobody else busy: a local-model day is not held",
                  gate(elm, {"model": LLAMA_B}) is None)
            _awake(ash)
            got = gate(elm, {"model": LLAMA_B})
            check("K-S1 another being's day is RUNNING on a different local "
                  "model: held, naming who and which model",
                  got == {"other": ash, "model": LLAMA_A, "how": "day"},
                  f"got={got}")
            check("K-S1 the SAME local model on both sides is no conflict "
                  "(one server serves both); a day on an API model is never "
                  "held; an API day running holds nobody",
                  gate(elm, {"model": LLAMA_A}) is None
                  and gate(oak, {"model": API}) is None
                  and (cd._children.clear() or _awake(oak) or True)
                  and gate(elm, {"model": LLAMA_B}) is None)
            cd._children.clear()
            _manifest(elm, LLAMA_B)
            _awake(ash)
            got = gate(elm, {"enabled": True})
            check("K-S1 a day plan that names no model is judged by the model "
                  "the being was last recorded on",
                  got == {"other": ash, "model": LLAMA_A, "how": "day"},
                  f"got={got}")
            cd._children.clear()
            _manifest(elm)

            # a turn in flight (the Lounge, say): the other being's lease is
            # held and the manifest records which local body it is on.
            _manifest(oak, OLLAMA)
            with turn_lease.turn_lease(oak, "test-lounge"):
                got = gate(elm, {"model": LLAMA_B})
                same = gate(elm, {"model": OLLAMA})
                _manifest(oak)          # the model was never recorded
                unknown = gate(elm, {"model": LLAMA_B})
                _manifest(oak, OLLAMA)
            after = gate(elm, {"model": LLAMA_B})
            check("K-S1 another being MID-TURN on a different local model "
                  "(its turn lease is held): held; released when the turn is "
                  "over",
                  got == {"other": oak, "model": OLLAMA, "how": "turn"}
                  and same is None and after is None,
                  f"got={got} same={same} after={after}")
            check("K-S1 the stated limit: a being whose model was never "
                  "recorded cannot be held against", unknown is None,
                  f"unknown={unknown}")
            _manifest(oak)

            # ---- the spawn gate --------------------------------------------
            _awake(ash)
            res = cd._spawn_day(elm, {"model": LLAMA_B}, "2026-10-12", "")
            scp = cd.oc.read_json(cd._session_control_path(elm), {})
            check("K-S1 _spawn_day HOLDS the day: no process, no claim, the "
                  "reason kept for the card",
                  res == "HELD_LOCAL_MODEL" and popens == []
                  and elm not in cd._children and "day_run_pid" not in scp
                  and cd._held.get(elm) == {"other": ash, "model": LLAMA_A,
                                            "how": "day", "by": "schedule"},
                  f"res={res} popens={len(popens)} held={cd._held}")
            cd._children.clear()
            cd._held.clear()

            # ---- two due beings in ONE tick, two local bodies ---------------
            _program({ash: {"enabled": True, "wake": "09:00", "model": LLAMA_A},
                      elm: {"enabled": True, "wake": "09:00", "model": LLAMA_B}})
            state = cd._schedule({"beings": {}})
            started = sorted(cd._children)
            woken = {b: v.get("last_woken_date")
                     for b, v in state["beings"].items()}
            check("K-S1 two beings due together on two different local "
                  "models: ONE starts, the other is held and NOT marked woken "
                  "(so the next tick tries again)",
                  started == [ash] and len(popens) == 1
                  and woken == {ash: "2026-10-12", elm: None}
                  and cd._held.get(elm, {}).get("other") == ash,
                  f"started={started} popens={len(popens)} woken={woken} "
                  f"held={cd._held}")
            state = cd._schedule(state)
            check("K-S1 ... still held on the next tick while that day runs",
                  sorted(cd._children) == [ash] and len(popens) == 1,
                  f"children={sorted(cd._children)} popens={len(popens)}")
            state = cd._assemble_state(state)
            pub = written[-1]["beings"]
            check("K-S1 the reason is PUBLISHED on the held being's card "
                  "(names and a model handle only) and on no one else's",
                  pub[elm].get("held") == {"other": ash, "model": LLAMA_A,
                                           "how": "day", "by": "schedule"}
                  and pub[ash].get("held") is None
                  and pub[elm].get("running") is False,
                  f"elm={pub[elm].get('held')} ash={pub[ash].get('held')}")
            cd._children.clear()               # ash's day has ended
            state = cd._schedule(state)
            state = cd._assemble_state(state)
            pub = written[-1]["beings"]
            check("K-S1 when that day ends, the held day starts by itself on "
                  "the next tick and the reason is gone",
                  sorted(cd._children) == [elm] and len(popens) == 2
                  and state["beings"][elm].get("last_woken_date") == "2026-10-12"
                  and pub[elm].get("held") is None and elm not in cd._held,
                  f"children={sorted(cd._children)} popens={len(popens)} "
                  f"held={pub[elm].get('held')}")

            # ---- an explicit Start is held too, and says so -----------------
            cd._children.clear()
            cd._held.clear()
            popens.clear()
            _awake(ash)
            _program({ash: {"enabled": True, "model": LLAMA_A},
                      elm: {"enabled": True, "model": LLAMA_B}}, armed=False)
            with mock.patch.object(cd.oc, "drain_commands", lambda: [
                    (Path("c1"), {"action": "start_now", "being": elm})]), \
                    mock.patch.object(cd.oc, "mark_processed", lambda p: None):
                state = cd._handle_commands({"beings": {}})
            state = cd._assemble_state(state)
            pub = written[-1]["beings"]
            check("K-S1 an explicit Start on a conflicting local model is "
                  "held as well (no process), marked as a Start's hold, and "
                  "shown even with the Orchestra closed",
                  popens == [] and elm not in cd._children
                  and pub[elm].get("held") == {"other": ash, "model": LLAMA_A,
                                               "how": "day", "by": "start"},
                  f"popens={len(popens)} held={pub[elm].get('held')}")
            cd._children.clear()
            cd._assemble_state(state)
            check("K-S1 ... and the note goes when the conflict does",
                  written[-1]["beings"][elm].get("held") is None
                  and cd._held == {}, f"held={cd._held}")

            # A live Session on a different local body is a hold, the same
            # as a live day. Same body is allowed. An API model is never held.
            cd._children.clear()
            cd._held.clear()
            popens.clear()
            _manifest(ash)
            _manifest(elm)
            proc = root / "proc"
            spid = 4343
            (proc / str(spid)).mkdir(parents=True)
            (proc / str(spid) / "cmdline").write_bytes(
                b"\0".join([b"python3", b"/x/scripts/run_session.py",
                            b"--being", ash.encode()]) + b"\0")
            (beings / ash / "Memory").mkdir(parents=True, exist_ok=True)
            (beings / ash / "Memory" / "session_control.json").write_text(
                json.dumps({"session_pid": spid, "current_model": LLAMA_A,
                            "model": API}), encoding="utf-8")
            with mock.patch.object(cd.oc, "_PROC_ROOT", proc):
                got = gate(elm, {"model": LLAMA_B})
                same = gate(elm, {"model": LLAMA_A})
                api_day = gate(oak, {"model": API})
                own = gate(ash, {"model": LLAMA_B})
                words = cd.model_switch_refusal(elm, LLAMA_B)
                res = cd._spawn_day(elm, {"model": LLAMA_B}, "2026-10-12", "")
                (proc / str(spid) / "cmdline").write_bytes(
                    b"python3\0/x/server.py\0")
                gone = gate(elm, {"model": LLAMA_B})
            check("K-S1 another being's Session is live on a different local "
                  "model: held, naming who and which model (the published "
                  "one, not the home model)",
                  got == {"other": ash, "model": LLAMA_A, "how": "session"},
                  f"got={got}")
            check("K-S1 the same local body as that Session is no conflict; "
                  "an API day is never held; a being's own Session is not "
                  "held against it",
                  same is None and api_day is None and own is None,
                  f"same={same} api={api_day} own={own}")
            check("K-S1 the refusal names that being and Stop on the Sessions "
                  "page, and stays short enough for the Well-Being Center",
                  isinstance(words, str) and words.startswith(f"{ash}'s Session")
                  and LLAMA_A in words and "Stop that Session on the Sessions "
                  "page" in words and len(words) <= 200,
                  f"words={words!r} len={len(words) if isinstance(words, str) else None}")
            check("K-S1 _spawn_day HOLDS for a live Session: no process, the "
                  "card reason says session",
                  res == "HELD_LOCAL_MODEL" and popens == []
                  and cd._held.get(elm, {}).get("how") == "session"
                  and cd._held.get(elm, {}).get("other") == ash,
                  f"res={res} popens={len(popens)} held={cd._held.get(elm)}")
            check("K-S1 a recorded number that is no longer a Session runner "
                  "holds nothing",
                  gone is None, f"gone={gone}")
            cd._children.clear()
            cd._held.clear()
        finally:
            _reset()
            cd._held.clear()


def _test_a_held_day_past_its_wake_drops_the_promise() -> None:
    """OD4 / I: a scheduled hold whose wake was re-saved to a time already
    past must not keep promising that the day starts on its own."""
    import contextlib
    import json
    from datetime import timezone
    from unittest import mock
    import being_config

    print("\n-- OD4: a held day past its wake drops the card promise --")
    ash, elm = "hearth-probe-ash", "hearth-probe-elm"
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        root = Path(td)
        beings = root / "beings"
        beings.mkdir()
        prog_path = root / "program.json"
        written: list = []
        for name in (ash, elm):
            (beings / f"{name}.yaml").write_text("schema_version: 1\n",
                                                 encoding="utf-8")
        now = datetime(2026, 10, 12, 15, 0, tzinfo=timezone.utc)
        for target, name, value in (
                (cd, "_local_model_conflict",
                 lambda b, day: {"other": ash, "model": "openai-proxy/x",
                                 "how": "day"}),
                (being_config, "BEINGS_ROOT", beings),
                (cd.oc, "BEINGS_ROOT", beings),
                (cd.oc, "PROGRAM_PATH", prog_path),
                (cd.oc, "ledger_total", lambda b, d: {
                    "turns": 0, "total_tokens": 0, "cost_usd": 0.0}),
                (cd.oc, "write_state", lambda state: written.append(state)),
                (cd.oc, "now_local", lambda prog=None: now),
                (cd.oc, "floor_active", lambda b: False),
                (cd.oc, "pause_active", lambda b: False)):
            st.enter_context(mock.patch.object(target, name, value))
        try:
            _reset()
            cd._held.clear()
            cd._held[elm] = {"other": ash, "model": "openai-proxy/x",
                             "how": "day", "by": "schedule"}
            prog_path.write_text(json.dumps({
                "schema_version": 2, "timezone": "UTC", "armed": True,
                "armed_at": "2026-10-12T08:00:00+00:00",
                "days": {elm: {"enabled": True, "wake": "09:00",
                               "model": "openai-proxy/y",
                               "wake_set_at": "2026-10-12T15:00:00+00:00"},
                         ash: {"model": "openai-proxy/x"}}}), encoding="utf-8")
            state = cd._assemble_state({"beings": {}})
            dropped = written[-1]["beings"][elm].get("held")
            check("OD4 a held day whose wake was re-saved after it passed "
                  "drops the promise (the scheduler will not start it)",
                  elm not in cd._held and dropped is None,
                  f"held={cd._held} card={dropped}")
            cd._held[elm] = {"other": ash, "model": "openai-proxy/x",
                             "how": "day", "by": "schedule"}
            prog = json.loads(prog_path.read_text(encoding="utf-8"))
            prog["days"][elm]["wake_set_at"] = "2026-10-12T08:00:00+00:00"
            prog_path.write_text(json.dumps(prog), encoding="utf-8")
            cd._assemble_state(state)
            kept = written[-1]["beings"][elm].get("held")
            check("OD4 a held day that is still due keeps the promise",
                  (kept or {}).get("other") == ash,
                  f"held={kept}")
        finally:
            _reset()
            cd._held.clear()


def _test_a_dropped_hold_says_the_day_did_not_start() -> None:
    """A scheduled hold dropped because the day is no longer due leaves
    one line the card can show: who held the local model, and that Start
    their day will start it now."""
    import contextlib
    import json
    from datetime import timezone
    from unittest import mock
    import being_config

    print("\n-- a dropped scheduled hold says the day did not start --")
    ash, elm = "hearth-probe-ash", "hearth-probe-elm"
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        root = Path(td)
        beings = root / "beings"
        beings.mkdir()
        prog_path = root / "program.json"
        written: list = []
        for name in (ash, elm):
            (beings / f"{name}.yaml").write_text("schema_version: 1\n",
                                                 encoding="utf-8")
        now = datetime(2026, 10, 12, 15, 0, tzinfo=timezone.utc)
        for target, name, value in (
                (cd, "_local_model_conflict",
                 lambda b, day: {"other": ash, "model": "openai-proxy/x",
                                 "how": "session"}),
                (being_config, "BEINGS_ROOT", beings),
                (cd.oc, "BEINGS_ROOT", beings),
                (cd.oc, "PROGRAM_PATH", prog_path),
                (cd.oc, "ledger_total", lambda b, d: {
                    "turns": 0, "total_tokens": 0, "cost_usd": 0.0}),
                (cd.oc, "write_state", lambda state: written.append(state)),
                (cd.oc, "now_local", lambda prog=None: now),
                (cd.oc, "floor_active", lambda b: False),
                (cd.oc, "pause_active", lambda b: False)):
            st.enter_context(mock.patch.object(target, name, value))
        try:
            _reset()
            cd._held.clear()
            cd._missed.clear()
            cd._held[elm] = {"other": ash, "model": "openai-proxy/x",
                             "how": "session", "by": "schedule"}
            prog_path.write_text(json.dumps({
                "schema_version": 2, "timezone": "UTC", "armed": True,
                "armed_at": "2026-10-12T08:00:00+00:00",
                "days": {elm: {"enabled": True, "wake": "09:00",
                               "model": "openai-proxy/y",
                               "wake_set_at": "2026-10-12T15:00:00+00:00"},
                         ash: {"model": "openai-proxy/x"}}}), encoding="utf-8")
            cd._assemble_state({"beings": {}})
            card = written[-1]["beings"][elm]
            check("a scheduled hold dropped because the day is no longer "
                  "due names who held the local model, as a Session",
                  elm not in cd._held and card.get("held") is None
                  and card.get("missed") == {"other": ash, "how": "session"},
                  f"held={card.get('held')} missed={card.get('missed')}")
            cd._held[elm] = {"other": ash, "model": "openai-proxy/x",
                             "how": "day", "by": "schedule"}
            prog = json.loads(prog_path.read_text(encoding="utf-8"))
            prog["days"][elm]["wake_set_at"] = "2026-10-12T08:00:00+00:00"
            prog_path.write_text(json.dumps(prog), encoding="utf-8")
            cd._assemble_state({"beings": {}})
            kept = written[-1]["beings"][elm]
            check("a held day that is still due keeps the hold and does "
                  "not say the day did not start",
                  (kept.get("held") or {}).get("other") == ash
                  and kept.get("missed") is None,
                  f"held={kept.get('held')} missed={kept.get('missed')}")
        finally:
            _reset()
            cd._held.clear()
            cd._missed.clear()


def _test_a_reused_claim_number_is_a_stale_claim() -> None:
    """Kimi N3 (2026-10-11): the Conductor called a day live when its claim's
    NUMBER existed. After a hard stop the claim stays behind; once another
    program was given that number the day read live for ever — every model
    switch for the being was refused with "stop the day", and the dead-claim
    sweep never released it. The claim is now read as the Session start reads
    it (orchestra_common.day_claim_live): the process must be this being's
    day runner. The number used is THIS test's own — it exists, and it is
    not a day runner — under a private /proc; nothing is signalled."""
    import contextlib
    import json
    from unittest import mock

    print("\n-- Kimi N3: a reused claim number is a stale claim --")
    being, pid = "hearth-probe-unit", os.getpid()
    launch = "2026-10-05T09:00:00+00:00"
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        root = Path(td)
        proc = root / "proc"
        (proc / str(pid)).mkdir(parents=True)

        def _holds(argv):
            (proc / str(pid) / "cmdline").write_bytes(
                b"".join(a.encode() + b"\0" for a in argv))

        def _scp(b):
            return root / f"{b}__sc.json"

        def _claim():
            _scp(being).write_text(json.dumps({
                "date": "2026-10-05", "day_run_pid": pid,
                "day_claim_created_at": launch,
                "day_outcome_identity": launch}), encoding="utf-8")

        for target, name, value in (
                (cd, "_session_control_path", _scp),
                (cd.oc, "_PROC_ROOT", proc),
                (cd.oc, "PROGRAM_PATH", root / "program.json"),
                (cd.oc, "BEINGS_ROOT", root / "beings")):
            st.enter_context(mock.patch.object(target, name, value))
        try:
            _reset()
            _claim()
            _holds(_runner_argv(being))
            live = (cd._day_is_live(being),
                    cd.model_switch_refusal(being, "anthropic/n3-api"))
            cd._reconcile_one_dead_claim(being)
            check("N3 a claim whose process IS the being's day runner: the "
                  "day is live, a model switch is refused, the claim is kept",
                  live[0] is True and isinstance(live[1], str)
                  and json.loads(_scp(being).read_text()).get("day_run_pid")
                  == pid, f"live={live}")
            _holds(_runner_argv("hearth-probe-other"))
            other = cd._day_is_live(being)
            _holds(_OTHER_ARGV)
            stale = (cd._day_is_live(being),
                     cd.model_switch_refusal(being, "anthropic/n3-api"),
                     cd._live_days([being]))
            check("N3 the same number held by another program, or by another "
                  "being's day runner: no day is live, and a model switch is "
                  "not refused",
                  other is False and stale == (False, None, []),
                  f"other={other} stale={stale}")
            cd._reconcile_one_dead_claim(being)
            left = json.loads(_scp(being).read_text())
            check("N3 the dead-claim sweep releases a claim whose number was "
                  "reused (it used to keep it for as long as the number was "
                  "in use)",
                  "day_run_pid" not in left
                  and "day_claim_created_at" not in left, f"left={left}")
            check("N3 a number beyond any pid, and a boolean, are no claim",
                  cd.oc.day_claim_live({"day_run_pid": 10 ** 400}, being)
                  is False
                  and cd.oc.day_claim_live({"day_run_pid": True}, being)
                  is False)
        finally:
            _reset()


def _test_session_is_looked_for_again_under_the_lock() -> None:
    """Kimi M1 (2026-10-11): _spawn_day looked for a live Session BEFORE it
    took the session_control lock and looked again, under the lock, only for
    a day. A Session that started in between (its start publishes
    session_pid under that same lock) was not seen, and a day was spawned
    beside it. The look is now repeated under the lock, by the recorded
    session_pid and that process's argv — no pgrep. A private /proc; no
    process is started."""
    import contextlib
    import json
    from unittest import mock

    print("\n-- Kimi M1: a Session is looked for again under the lock --")
    being, other = "hearth-probe-unit", "hearth-probe-other"
    day = {"enabled": True, "model": "anthropic/m1-api"}
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        root = Path(td)
        proc = root / "proc"
        popens = []
        looks = []

        def _runner(pid, who, script="run_session.py"):
            (proc / str(pid)).mkdir(parents=True, exist_ok=True)
            (proc / str(pid) / "cmdline").write_bytes(b"\x00".join(
                [b"python3", b"/x/scripts/" + script.encode(),
                 b"--being", who.encode()]) + b"\x00")

        def _scp(b):
            return root / f"{b}__sc.json"

        def _first_look_then_a_session_starts(b):
            # the unlocked look finds nothing; the Session lands right after
            looks.append(b)
            found = _REAL_SESSION_LOOK(b)
            _runner(5151, b)
            _scp(b).write_text(json.dumps({"session_pid": 5151}),
                               encoding="utf-8")
            return found

        for target, name, value in (
                (cd, "_session_control_path", _scp),
                (cd, "RUNLOGS_DIR", root / "runlogs"),
                (cd.oc, "_PROC_ROOT", proc),
                (cd.oc, "halt_active", lambda: False),
                (cd, "_pid_alive", lambda pid: False),
                (cd.subprocess, "Popen",
                 lambda argv, **kw: (popens.append(argv), _FakeProc())[1])):
            st.enter_context(mock.patch.object(target, name, value))
        try:
            _reset()
            with mock.patch.object(cd, "_manual_session_live",
                                   _first_look_then_a_session_starts):
                r = cd._spawn_day(being, day, "2026-10-12", "")
            check("M1 a Session that starts between the first look and the "
                  "lock is seen under the lock: no day is spawned, no claim "
                  "is written",
                  r == "MANUAL_SESSION_LIVE" and popens == []
                  and looks == [being] and being not in cd._children
                  and "day_run_pid" not in json.loads(_scp(being).read_text()),
                  f"r={r} popens={len(popens)}")

            # The look itself: the recorded pid and its argv, nothing wider.
            check("M1 the first (unlocked) look reads the same record: a live "
                  "runner for this being under the recorded pid is a Session",
                  _REAL_SESSION_LOOK(being) is True)
            _runner(6161, other)
            _scp(being).write_text(json.dumps({"session_pid": 6161}),
                                   encoding="utf-8")
            a = _REAL_SESSION_LOOK(being)
            _runner(6161, being, script="something_else.py")
            b_ = _REAL_SESSION_LOOK(being)
            _scp(being).write_text(json.dumps({"session_pid": 7171}),
                                   encoding="utf-8")
            c = _REAL_SESSION_LOOK(being)
            _scp(being).write_text(json.dumps({"session_pid": True}),
                                   encoding="utf-8")
            d = _REAL_SESSION_LOOK(being)
            check("M1 another being's runner, a reused pid running something "
                  "else, a pid that is gone and a malformed pid are NOT this "
                  "being's Session",
                  (a, b_, c, d) == (False, False, False, False),
                  f"{(a, b_, c, d)}")
            _runner(8181, being)        # alive, but NOT the recorded pid
            _scp(being).write_text(json.dumps({}), encoding="utf-8")
            _reset()
            r = cd._spawn_day(being, day, "2026-10-12", "")
            check("M1 a runner process that session_control does not record "
                  "(the old pgrep text match would have deferred the day) "
                  "does not hold the day back",
                  r == "STARTED" and len(popens) == 1, f"r={r}")
            # M1 residual: a record that is there but cannot be read.
            for label, raw in (("not JSON", "{ torn"), ("not an object", "[]")):
                _reset()
                popens.clear()
                _scp(being).write_text(raw, encoding="utf-8")
                r = cd._spawn_day(being, day, "2026-10-12", "")
                check(f"M1 a session record that is there but unreadable "
                      f"({label}) is not 'no Session': the day is held, "
                      "nothing is spawned and the file is left as it was",
                      r == "SESSION_RECORD_UNREADABLE" and popens == []
                      and being not in cd._children
                      and _scp(being).read_text(encoding="utf-8") == raw,
                      f"r={r} popens={len(popens)}")
            _reset()
            popens.clear()
            _scp(being).unlink()
            r = cd._spawn_day(being, day, "2026-10-12", "")
            check("M1 ... while NO session record at all is still a first "
                  "day: it starts", r == "STARTED" and len(popens) == 1,
                  f"r={r}")
            src = (HERE / "conductor.py").read_text(encoding="utf-8")
            check("M1 the pgrep text match is gone from the conductor",
                  "pgrep" not in src)
        finally:
            _reset()


def _test_a_failed_claim_write_is_noted_and_written_again() -> None:
    """D4 (2026-10-11): the durable day claim is written after the child is
    started. When that write failed the day ran guarded only inside this
    process, with one log line: nothing on House Vitals, nothing wrote the
    claim later, and a Conductor restart that day could start a second day.
    The failure is now a House Vitals warning and the regular pass writes the
    claim again for the live child. A private /proc; no process is started."""
    import contextlib
    import json
    from unittest import mock
    import warnings_ledger as wl

    print("\n-- D4: a failed day-claim write is noted and written again --")
    being = "hearth-probe-unit"
    day = {"enabled": True, "model": "anthropic/d4-api"}
    date = "2026-10-12"

    class _Proc:
        def __init__(self, pid):
            self.pid = pid
            self.returncode = None

        def poll(self):
            return self.returncode

    def _noted() -> int:
        return next((w.get("count", 0) for w in wl.snapshot()
                     if w.get("name") == "day_claim_write_failed"), 0)

    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        root = Path(td)
        proc = root / "proc"
        proc.mkdir()
        popens = []
        fail = {"on": True}
        real_write = cd.oc.atomic_write_json

        def _scp(b):
            return root / f"{b}__sc.json"

        def _runner(pid, who):
            (proc / str(pid)).mkdir(parents=True, exist_ok=True)
            (proc / str(pid) / "cmdline").write_bytes(b"\x00".join(
                [b"python3", b"/x/scripts/day_runtime.py",
                 b"--being", who.encode()]) + b"\x00")

        def _write(path, data, *a, **k):
            if fail["on"] and Path(path) == _scp(being):
                raise OSError("simulated: the claim cannot be written")
            return real_write(path, data, *a, **k)

        def _popen(argv, **kw):
            popens.append(argv)
            return _Proc(4242)

        def _disk():
            try:
                return json.loads(_scp(being).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}

        for target, name, value in (
                (cd, "_session_control_path", _scp),
                (cd, "RUNLOGS_DIR", root / "runlogs"),
                (cd.oc, "_PROC_ROOT", proc),
                (cd.oc, "PROGRAM_PATH", root / "program.json"),
                (cd.oc, "halt_active", lambda: False),
                (cd.oc, "atomic_write_json", _write),
                (cd, "_manual_session_live", lambda b: False),
                (cd.subprocess, "Popen", _popen)):
            st.enter_context(mock.patch.object(target, name, value))
        try:
            _reset()
            before = _noted()
            r = cd._spawn_day(being, day, date, "")
            child = cd._children.get(being)
            check("D4 the claim write fails after the start: the day still "
                  "starts, the claim is owed, and House Vitals is told once",
                  r == "STARTED" and child is not None
                  and child.claim_owed is True
                  and "day_run_pid" not in _disk()
                  and _noted() == before + 1,
                  f"r={r} owed={getattr(child, 'claim_owed', None)} "
                  f"noted={_noted() - before}")

            cd._reap_children()
            check("D4 a pass on which the write fails again keeps the day and "
                  "keeps the claim owed (no second warning each pass)",
                  cd._children.get(being) is child and child.claim_owed is True
                  and "day_run_pid" not in _disk() and _noted() == before + 1)

            fail["on"] = False
            cd._reap_children()
            disk = _disk()
            check("D4 the next pass writes the claim: the same pid, creation "
                  "instant, launch identity and date the start meant to write",
                  child.claim_owed is False
                  and disk.get("day_run_pid") == 4242
                  and disk.get("day_claim_created_at") == child.identity
                  and disk.get("day_launch_identity") == child.identity
                  and disk.get("day_launch_date") == date
                  and isinstance(child.identity, str) and child.identity,
                  f"owed={child.claim_owed} keys={sorted(disk)}")

            # A Conductor restart that day: no child handle, the runner lives.
            _runner(4242, being)
            cd._children.clear()
            r = cd._spawn_day(being, day, date, "")
            check("D4 after a Conductor restart the written claim stops a "
                  "second day for the same being",
                  r == "ALREADY_RUNNING" and len(popens) == 1,
                  f"r={r} popens={len(popens)}")

            # Never over another live day runner's claim.
            other_claim = {"day_run_pid": 9191,
                           "day_claim_created_at": "2026-10-12T09:00:00+00:00"}
            _runner(9191, being)
            real_write(_scp(being), dict(other_claim))
            owed = _Proc(4343)
            c = cd.Child(being, owed, date, None, "2026-10-12T10:00:00+00:00")
            c.claim_owed = True
            cd._children[being] = c
            cd._reap_children()
            check("D4 a claim held by another live day runner is never "
                  "written over",
                  _disk() == other_claim and c.claim_owed is True,
                  f"disk_pid={_disk().get('day_run_pid')}")

            # A record that cannot be read is left exactly as it is.
            raw = "{ torn"
            _scp(being).write_text(raw, encoding="utf-8")
            cd._reap_children()
            check("D4 a session record that cannot be read is left as it is",
                  _scp(being).read_text(encoding="utf-8") == raw
                  and c.claim_owed is True)

            # A child that has exited is settled by the reap, not re-stamped.
            _scp(being).unlink()
            owed.returncode = 0
            cd._reap_children()
            check("D4 a child that has exited gets no claim written for it",
                  "day_run_pid" not in _disk() and being not in cd._children,
                  f"keys={sorted(_disk())}")

            # The ordinary start (the write works) owes nothing and notes nothing.
            _reset()
            (proc / "4242" / "cmdline").unlink()
            n0 = _noted()
            r = cd._spawn_day(being, day, date, "")
            check("D4 an ordinary start owes no claim and adds no warning",
                  r == "STARTED" and cd._children[being].claim_owed is False
                  and _disk().get("day_run_pid") == 4242 and _noted() == n0,
                  f"r={r}")

            # B5a: the claim write failed and the child has already exited.
            # last_woken_date was consumed; the Steward must still be told.
            _reset()
            fail["on"] = True
            cd._spawn_day(being, day, date, "")
            child = cd._children[being]
            child.proc.returncode = 1
            refused_before = next((w.get("count", 0) for w in wl.snapshot()
                                   if w.get("name") == "day_launch_refused"), 0)
            cd._reap_children()
            records = list((root / "runlogs" / being).glob(
                f"{date}__*__launch-refused"))
            refused_after = next((w.get("count", 0) for w in wl.snapshot()
                                  if w.get("name") == "day_launch_refused"), 0)
            check("B5a an owed claim whose child has already exited is noted "
                  "where the Steward sees it (a refusal record and a House "
                  "Vitals note), not dropped with nothing said",
                  len(records) == 1 and refused_after == refused_before + 1,
                  f"records={len(records)} noted={refused_after - refused_before}")
        finally:
            _reset()


if __name__ == "__main__":
    raise SystemExit(main())
