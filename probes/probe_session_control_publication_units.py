#!/usr/bin/env python3
"""GPT-NEW-004 — the Session launcher (server) and runner (run_session) must not
overwrite each other's session_control.json fields.

Current code full-REPLACES the file from BOTH sides: the parent publishes
{session_id, session_pid, …} then the child re-generates ANOTHER session_id and
full-replaces (dropping session_pid → the runner looks dead); finalization
full-replaces too (dropping session_pid and clobbering a concurrent stop). The
fix routes all three through the EXISTING file_lock read→merge→write, with
disjoint field ownership, and clears session_pid ONLY at finalization.

HERMETIC: drives the real writers on a TEMP session_control.json (server's path
is redirected to it). No live beings, no Letta, no processes. Registered in
SAFE_OFFLINE_TESTS. The writers flip behaviour on the fix marker
(server._merge_session_control_rmw): current code = full-replace (RED); fixed =
locked merge (GREEN).

R2-007 additions (e)-(h): the day_runtime seed is a locked MERGE that preserves
foreign fields while still clearing the stale stop; runner merges carry an
expect_session_id ownership guard (a foreign-owned file is left byte-intact, so
a stale runner can never clear the live session's pid); and server-side
_locked_session_start makes running-check → spawn → publish atomic under ONE
session_control lock (two concurrent starts spawn exactly once — proven with
real threads on the real flock).

HR-006 additions (e2)-(e5): the seed's stale-stop clear is FRESHNESS-GATED on
a day-start boundary — a stop stamped at/after the boundary was pressed while
this very day was starting and SURVIVES the seed; a stop stamped before it, or
one with a missing/unparseable stop_requested_at (every real stop writer
stamps it), is the leftover shape R2-007's kept contract clears.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import server         # noqa: E402 — lazy Letta client; the writers here are pure
import run_session    # noqa: E402

_results: list[tuple[str, bool, str]] = []
BEING = "hearth-probe-sc"
PID = 424242

# Field ownership the fix establishes ----------------------------------------
PARENT = {                          # server launch-publish owns these
    "session_id": "sid-parent",
    "session_pid": PID,
    "being": BEING,
    "schedule": [{"model": "m1", "turns": 2}],
    "opening_prompt": "hi",
    "audio": False,
    "started_at": "2026-07-13T00:00:00+00:00",
    "started_by": "/api/session/start",
    "stop_requested": False,
    "stop_requested_at": None,
    "stop_requested_by": None,
    "stop_reason": None,
}
CHILD = {                           # runner B3 startup owns these (resets runtime)
    "model": "m1",
    "current_model": "m1",
    "turn_budget": 2,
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
FINAL = {                           # runner E2 finalization owns these
    "ended_at": "2026-07-13T01:00:00+00:00",
    "ended_by": "complete",
    "turns_used": 2,
    "current_model": "m1",
    "model": "m1",
    "turn_budget": 2,
    "session_pid": None,            # cleared ONLY here (verified finalization)
}
STOP = {                            # Steward stop (a locked merge, correct today)
    "stop_requested": True,
    "stop_requested_at": "2026-07-13T00:30:00+00:00",
    "stop_requested_by": "steward",
    "stop_reason": "",
}

FIXED = hasattr(server, "_merge_session_control_rmw")


def check(name, ok, detail=""):
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _read(scp: Path) -> dict:
    return json.loads(scp.read_text(encoding="utf-8")) if scp.is_file() else {}


def parent_write(fields: dict) -> None:
    """The launcher's publish. FIXED = locked merge; current = full-replace."""
    if FIXED:
        server._merge_session_control_rmw(BEING, dict(fields))
    else:
        server._write_session_control_atomic(BEING, dict(fields))


def child_write(scp: Path, fields: dict) -> None:
    """The runner's B3/E2 write. FIXED = locked merge; current = full-replace."""
    if FIXED:
        run_session.merge_session_control(scp, dict(fields))
    else:
        run_session.atomic_write_json(scp, dict(fields))


def run() -> None:
    tmp = tempfile.TemporaryDirectory()
    scp = Path(tmp.name) / "session_control.json"
    live_argv = [b"python3", b"/x/run_session.py", b"--being", BEING.encode()]
    try:
        # Redirect server's session-control path to the temp file for the run.
        with mock.patch.object(server, "_session_control_path", lambda being: scp):
            # ── (a) parent-first then child ─────────────────────────────────
            scp.unlink(missing_ok=True)
            parent_write(PARENT)
            child_write(scp, CHILD)
            d = _read(scp)
            check("(a) parent-first: session_pid survives child startup",
                  d.get("session_pid") == PID, f"pid={d.get('session_pid')}")
            check("(a) parent-first: exactly one session_id (parent's)",
                  d.get("session_id") == "sid-parent", f"sid={d.get('session_id')}")
            check("(a) parent-first: child runtime fields present",
                  d.get("turn_budget") == 2 and d.get("current_model") == "m1",
                  f"turn_budget={d.get('turn_budget')} model={d.get('current_model')}")
            with mock.patch.object(server, "_read_proc_cmdline", create=True,
                                   return_value=live_argv):
                alive = server._runner_running_for(BEING)
            check("(a2) _runner_running_for reads alive (session_pid preserved)",
                  alive is True, f"alive={alive}")

            # ── (b) child-first then parent ─────────────────────────────────
            scp.unlink(missing_ok=True)
            child_write(scp, CHILD)
            parent_write(PARENT)
            d = _read(scp)
            check("(b) child-first: child runtime fields survive parent publish",
                  d.get("turn_budget") == 2 and d.get("current_model") == "m1",
                  f"turn_budget={d.get('turn_budget')} model={d.get('current_model')}")
            check("(b) child-first: exactly one session_id (parent's)",
                  d.get("session_id") == "sid-parent", f"sid={d.get('session_id')}")
            check("(b) child-first: session_pid present",
                  d.get("session_pid") == PID, f"pid={d.get('session_pid')}")

            # ── (c) stop set BETWEEN parent and child ───────────────────────
            scp.unlink(missing_ok=True)
            parent_write(PARENT)
            run_session.merge_session_control(scp, dict(STOP))  # Steward stop
            child_write(scp, CHILD)
            d = _read(scp)
            check("(c) stop set mid-start survives child startup (not lost)",
                  d.get("stop_requested") is True,
                  f"stop_requested={d.get('stop_requested')}")

            # ── (d) session_pid cleared ONLY at finalization ────────────────
            scp.unlink(missing_ok=True)
            parent_write(PARENT)
            child_write(scp, CHILD)
            check("(d) session_pid present after start",
                  _read(scp).get("session_pid") == PID,
                  f"pid={_read(scp).get('session_pid')}")
            run_session.write_turn_state(scp, 1, 2, "m1", 0,
                                         {"role": "user", "label": ""})
            check("(d) intermediate turn-state write preserves session_pid",
                  _read(scp).get("session_pid") == PID,
                  f"pid={_read(scp).get('session_pid')}")
            child_write(scp, FINAL)
            check("(d) finalization clears session_pid (None)",
                  _read(scp).get("session_pid") is None,
                  f"pid={_read(scp).get('session_pid')}")

            # ═══ R2-007 + HR-006 ═══
            # ── (e) the DAY seed is a locked merge that preserves foreign
            #        fields while still clearing the STALE stop. HR-006: this
            #        fixture's stop carries NO stop_requested_at — the legacy /
            #        leftover shape (every real stop writer stamps it), so the
            #        clear-assert here is explicitly the STALE case, not a
            #        freshness-blind pin ──
            import day_runtime as dr
            beings_root = Path(tmp.name) / "beings"
            dscp = beings_root / BEING / "Memory" / "session_control.json"
            dscp.parent.mkdir(parents=True, exist_ok=True)
            BOUNDARY = "2026-07-16T08:00:00+00:00"   # the day-start instant

            def day_seed(boundary):
                """The seed under test. Pre-HR-006 code has no boundary kwarg —
                fall back to the old signature so the RED run still exercises
                the freshness-blind clear (the (e2) check then FAILS, which IS
                the finding)."""
                try:
                    dr._seed_session_control(BEING, "2026-07-16", "run-1",
                                             boundary=boundary,
                                             beings_root=beings_root)
                except TypeError:
                    dr._seed_session_control(BEING, "2026-07-16", "run-1",
                                             beings_root=beings_root)

            run_session.atomic_write_json(dscp, {
                "session_id": "sid-old", "session_pid": PID,
                "stop_requested": True, "custom_field": "kept"})
            day_seed(BOUNDARY)
            d = _read(dscp)
            check("(e) R2-007 day seed preserves session_pid (merge, not "
                  "replace)", d.get("session_pid") == PID,
                  f"pid={d.get('session_pid')}")
            check("(e) R2-007 day seed preserves unrelated fields",
                  d.get("custom_field") == "kept",
                  f"custom_field={d.get('custom_field')}")
            check("(e) R2-007 day seed still clears the STALE stop + writes "
                  "its fields",
                  d.get("stop_requested") is False
                  and d.get("day_run_id") == "run-1"
                  and d.get("phase") == "arrival",
                  f"stop={d.get('stop_requested')} run={d.get('day_run_id')}")

            # ── (e2) HR-006: a stop stamped AT/AFTER the boundary is FRESH —
            #        pressed while this very day was starting — and must
            #        SURVIVE the seed, which still writes its runtime fields ──
            run_session.atomic_write_json(dscp, {
                "session_id": "sid-old", "session_pid": PID,
                "stop_requested": True,
                "stop_requested_at": "2026-07-16T08:00:05+00:00",  # > boundary
                "stop_requested_by": "steward"})
            day_seed(BOUNDARY)
            d = _read(dscp)
            check("(e2) HR-006 fresh stop (stamped >= boundary) SURVIVES the "
                  "seed",
                  d.get("stop_requested") is True
                  and d.get("stop_requested_at") == "2026-07-16T08:00:05+00:00"
                  and d.get("stop_requested_by") == "steward",
                  f"stop={d.get('stop_requested')} "
                  f"at={d.get('stop_requested_at')}")
            check("(e2) HR-006 runtime fields still land beside the kept stop",
                  d.get("day_run_id") == "run-1"
                  and d.get("phase") == "arrival"
                  and bool(d.get("seeded_at")),
                  f"run={d.get('day_run_id')} phase={d.get('phase')}")

            # ── (e3) a stop stamped BEFORE the boundary is a leftover from an
            #        earlier day → cleared (the KEPT R2-007 stale contract —
            #        pinned so the fix can't over-rotate) ──
            run_session.atomic_write_json(dscp, {
                "stop_requested": True,
                "stop_requested_at": "2026-07-15T22:00:00+00:00",  # < boundary
                "stop_requested_by": "steward"})
            day_seed(BOUNDARY)
            d = _read(dscp)
            check("(e3) HR-006 stale stop (stamped < boundary) still cleared",
                  d.get("stop_requested") is False
                  and d.get("day_run_id") == "run-1",
                  f"stop={d.get('stop_requested')}")

            # ── (e4) stop_requested=True with NO stop_requested_at: all three
            #        real stop writers stamp it, so an unstamped True is the
            #        legacy stale shape → cleared ──
            run_session.atomic_write_json(dscp, {"stop_requested": True})
            day_seed(BOUNDARY)
            d = _read(dscp)
            check("(e4) HR-006 unstamped stop (no stop_requested_at) cleared",
                  d.get("stop_requested") is False,
                  f"stop={d.get('stop_requested')}")

            # ── (e5) an unparseable stop_requested_at is the same garbled /
            #        legacy shape → cleared (the fix's decided behaviour) ──
            run_session.atomic_write_json(dscp, {
                "stop_requested": True,
                "stop_requested_at": "not-a-timestamp"})
            day_seed(BOUNDARY)
            d = _read(dscp)
            check("(e5) HR-006 unparseable stop_requested_at cleared",
                  d.get("stop_requested") is False,
                  f"stop={d.get('stop_requested')}")

            # ── (f) ownership guard: a foreign-owned file is left intact ──
            scp.unlink(missing_ok=True)
            run_session.atomic_write_json(scp, {"session_id": "sid-other",
                                                "session_pid": 777})
            try:
                wrote = run_session.merge_session_control(
                    scp, {"current_phase": "handoff"},
                    expect_session_id="sid-mine")
                d = _read(scp)
                check("(f) R2-007 merge with a foreign owner is SKIPPED "
                      "(file intact)",
                      wrote is False and "current_phase" not in d,
                      f"wrote={wrote} phase={d.get('current_phase')}")
                wrote2 = run_session.merge_session_control(
                    scp, {"current_phase": "handoff"},
                    expect_session_id="sid-other")
                check("(f) R2-007 merge with the OWNING id writes",
                      wrote2 is True
                      and _read(scp).get("current_phase") == "handoff",
                      f"wrote={wrote2}")
            except TypeError as e:
                check("(f) R2-007 merge with a foreign owner is SKIPPED "
                      "(file intact)", False, f"no ownership kwarg: {e}")
                check("(f) R2-007 merge with the OWNING id writes", False,
                      "no ownership kwarg")

            # ── (g) a stale runner's finalization can't clear the LIVE
            #        session's pid ──
            scp.unlink(missing_ok=True)
            run_session.atomic_write_json(scp, {"session_id": "sid-live",
                                                "session_pid": 888})
            try:
                run_session.merge_session_control(
                    scp, dict(FINAL), expect_session_id="sid-stale")
            except TypeError:
                pass
            d = _read(scp)
            check("(g) R2-007 stale finalization leaves the live pid intact",
                  d.get("session_pid") == 888 and "ended_by" not in d,
                  f"pid={d.get('session_pid')} ended_by={d.get('ended_by')}")

            # ── (h) atomic start: check → spawn → publish under ONE lock ──
            locked_start = getattr(server, "_locked_session_start", None)
            if locked_start is None:
                check("(h) R2-007 second start refuses while the first runs",
                      False, "helper absent (pre-fix)")
                check("(h) R2-007 concurrent starts spawn exactly once",
                      False, "helper absent (pre-fix)")
            else:
                import threading
                from types import SimpleNamespace as NS

                def _file_runner_running(being):
                    return _read(scp).get("session_pid") is not None

                with mock.patch.object(server, "_runner_running_for",
                                       _file_runner_running):
                    # sequential: the second start sees the first's pid.
                    scp.unlink(missing_ok=True)
                    spawned = []

                    def _spawn():
                        spawned.append(1)
                        return NS(pid=9101)
                    p1 = locked_start(BEING, _spawn, {"session_id": "s-1"})
                    p2 = locked_start(BEING, _spawn, {"session_id": "s-2"})
                    check("(h) R2-007 second start refuses while the first "
                          "runs",
                          p1 is not None and p2 is None and len(spawned) == 1
                          and _read(scp).get("session_id") == "s-1",
                          f"p1={p1} p2={p2} spawned={len(spawned)}")

                    # concurrent: two threads race the REAL lock; the loser
                    # blocks, re-checks, and refuses.
                    scp.unlink(missing_ok=True)
                    spawned.clear()
                    results = []

                    def _slow_spawn():
                        spawned.append(1)
                        import time as _t
                        _t.sleep(0.2)   # widen the window while HOLDING the lock
                        return NS(pid=9102)

                    def _go(sid):
                        results.append(
                            locked_start(BEING, _slow_spawn,
                                         {"session_id": sid}))
                    t1 = threading.Thread(target=_go, args=("s-a",))
                    t2 = threading.Thread(target=_go, args=("s-b",))
                    t1.start(); t2.start(); t1.join(); t2.join()
                    procs = [r for r in results if r is not None]
                    check("(h) R2-007 concurrent starts spawn exactly once",
                          len(spawned) == 1 and len(procs) == 1
                          and results.count(None) == 1,
                          f"spawned={len(spawned)} results={results}")
    finally:
        tmp.cleanup()


def run_b7() -> None:
    """B7 — a refused/lost session start unlinks the empty session_run_<id>.log;
    a real start KEEPS it (the child owns the inherited fd). Drives the real
    server.session_start coroutine with a fake _locked_session_start; every
    dependency points at a temp Memory dir."""
    import asyncio
    import file_lock
    from types import SimpleNamespace

    def _drive(locked_start_impl):
        with tempfile.TemporaryDirectory() as td:
            memory = Path(td) / "Memory"
            memory.mkdir(parents=True, exist_ok=True)

            def _resolve(being, room, *parts):
                return memory.joinpath(*parts)

            req = server.SessionStartRequest(
                being="hearth-probe-b7",
                schedule=[{"model": "m", "turns": 1}],
                opening_prompt="hi", audio=False)
            with mock.patch.object(server, "_safe_being_name", lambda b: True), \
                 mock.patch.object(server.being_config, "resolve_within", _resolve), \
                 mock.patch.object(server.being_config, "load",
                                   lambda b: {"status": "active"}), \
                 mock.patch.object(server.being_config, "capability",
                                   lambda b, c, default=False: True), \
                 mock.patch.object(server, "_runner_running_for", lambda b: False), \
                 mock.patch.object(server.oc, "lease_busy", lambda b: False), \
                 mock.patch.object(server, "_locked_session_start",
                                   locked_start_impl):
                try:
                    rv = asyncio.run(server.session_start(req))
                    outcome = ("ok", getattr(rv, "status_code", 200))
                except server.HTTPException as e:
                    outcome = ("http", e.status_code)
                except file_lock.LockUnavailable:
                    outcome = ("lock", None)
                except BaseException as e:  # noqa: BLE001
                    outcome = ("raised", type(e).__name__)
            leftover = sorted(p.name for p in memory.glob("session_run_*.log"))
            return outcome, leftover

    def _raise_lock(being, spawn, fields):
        raise file_lock.LockUnavailable("busy")

    outcome, leftover = _drive(_raise_lock)
    check("B7 strict-lock refusal re-raises LockUnavailable, no orphan log",
          outcome == ("lock", None) and leftover == [],
          f"{outcome} leftover={leftover}")

    def _raise_os(being, spawn, fields):
        raise OSError("boom")

    outcome, leftover = _drive(_raise_os)
    check("B7 OSError launch failure -> 500, no orphan log",
          outcome == ("http", 500) and leftover == [],
          f"{outcome} leftover={leftover}")

    def _return_none(being, spawn, fields):
        return None

    outcome, leftover = _drive(_return_none)
    check("B7 lost re-check -> 409, no orphan log (regression)",
          outcome == ("ok", 409) and leftover == [],
          f"{outcome} leftover={leftover}")

    def _return_proc(being, spawn, fields):
        return SimpleNamespace(pid=4242)

    outcome, leftover = _drive(_return_proc)
    check("B7 a successful start KEEPS the run log (child owns the fd)",
          outcome == ("ok", 200) and len(leftover) == 1,
          f"{outcome} leftover={leftover}")


def run_o309() -> None:
    """O3-09 — while the being's autonomous day runs, /api/session/start
    refuses up front with the runner's own words, spawns nothing, and never
    resets the Stop that was pressed for the day. A stale day claim (the
    process is gone) does not block."""
    import asyncio
    from types import SimpleNamespace

    DAY_PID = 31337
    DAY_STOP = {"stop_requested": True,
                "stop_requested_at": "2026-10-11T08:00:00+00:00",
                "stop_requested_by": "console", "stop_reason": None}

    def _fake_proc(root: Path, live: bool) -> None:
        if live:
            d = root / str(DAY_PID)
            d.mkdir(parents=True, exist_ok=True)
            (d / "cmdline").write_bytes(
                b"python3\0/x/scripts/day_runtime.py\0--being\0"
                + BEING.encode() + b"\0")

    # -- the locked start itself -------------------------------------------
    for live in (True, False):
        with tempfile.TemporaryDirectory() as td:
            scp = Path(td) / "session_control.json"
            proc_root = Path(td) / "proc"
            proc_root.mkdir()
            _fake_proc(proc_root, live)
            run_session.atomic_write_json(
                scp, dict(DAY_STOP, day_run_pid=DAY_PID))
            before = scp.read_bytes()
            spawned = []

            def _spawn():
                spawned.append(1)
                return SimpleNamespace(pid=9301)
            with mock.patch.object(server, "_session_control_path",
                                   lambda being: scp), \
                 mock.patch.object(server, "_runner_running_for",
                                   lambda b: False), \
                 mock.patch.object(run_session.oc, "_PROC_ROOT", proc_root):
                rv = server._locked_session_start(
                    BEING, _spawn, {"session_id": "s-day",
                                    "stop_requested": False,
                                    "stop_requested_at": None,
                                    "stop_requested_by": None})
            if live:
                check("O3-09 (a) locked start refuses while the day runs: "
                      "nothing spawned",
                      rv == "day_running" and not spawned,
                      f"rv={rv!r} spawned={len(spawned)}")
                check("O3-09 (b) the day's Stop is left exactly as it was",
                      scp.read_bytes() == before
                      and _read(scp).get("stop_requested") is True)
            else:
                check("O3-09 (c) a stale day claim (process gone) does not "
                      "block a Session",
                      getattr(rv, "pid", None) == 9301 and len(spawned) == 1
                      and _read(scp).get("session_id") == "s-day",
                      f"rv={rv!r}")

    # -- Kimi L10: a record that is there but unreadable is not "no day" ----
    for what, raw in (("not JSON", b'{"day_run_pid": 31337, "stop_req'),
                      ("JSON but not an object", b'[1, 2]'),
                      ("empty", b'')):
        with tempfile.TemporaryDirectory() as td:
            scp = Path(td) / "session_control.json"
            scp.write_bytes(raw)
            spawned = []
            with mock.patch.object(server, "_session_control_path",
                                   lambda being: scp), \
                 mock.patch.object(server, "_runner_running_for",
                                   lambda b: False):
                rv = server._locked_session_start(
                    BEING, lambda: spawned.append(1) or SimpleNamespace(pid=1),
                    {"session_id": "s-x", "stop_requested": False})
            check(f"L10 locked start, record {what}: refused as unknown — "
                  "nothing spawned, the file left byte for byte as it was",
                  rv == "control_unreadable" and not spawned
                  and scp.read_bytes() == raw, f"rv={rv!r}")
    with tempfile.TemporaryDirectory() as td:
        absent = Path(td) / "session_control.json"
        check("L10 an ABSENT record is a first session, not an unreadable one; "
              "a readable one is not unreadable",
              run_session.control_unreadable(absent) is False
              and (absent.write_text("{}") and
                   run_session.control_unreadable(absent)) is False)
    words = run_session.control_unreadable_words(BEING)
    check("L10 the words are plain, say nothing was started and name the way "
          "forward",
          "cannot be read" in words and "No Session was started" in words
          and "move it out of the folder" in words and "/" not in words, words)

    # -- the route -----------------------------------------------------------
    def _drive(live: bool, locked_start_impl):
        with tempfile.TemporaryDirectory() as td:
            memory = Path(td) / "Memory"
            memory.mkdir(parents=True, exist_ok=True)
            proc_root = Path(td) / "proc"
            proc_root.mkdir()
            _fake_proc(proc_root, live)
            scp = memory / "session_control.json"
            run_session.atomic_write_json(
                scp, dict(DAY_STOP, day_run_pid=DAY_PID))
            before = scp.read_bytes()
            calls = {"lease": 0, "locked": 0}

            def _lease(b):
                calls["lease"] += 1
                return live          # a day mid-turn holds the lease

            def _locked(being, spawn, fields):
                calls["locked"] += 1
                return locked_start_impl(being, spawn, fields)

            req = server.SessionStartRequest(
                being=BEING, schedule=[{"model": "m", "turns": 1}],
                opening_prompt="hi", audio=False)
            with mock.patch.object(server, "_safe_being_name", lambda b: True), \
                 mock.patch.object(server.being_config, "resolve_within",
                                   lambda being, room, *parts:
                                   memory.joinpath(*parts)), \
                 mock.patch.object(server.being_config, "load",
                                   lambda b: {"status": "active"}), \
                 mock.patch.object(server.being_config, "capability",
                                   lambda b, c, default=False: True), \
                 mock.patch.object(server, "_runner_running_for",
                                   lambda b: False), \
                 mock.patch.object(server.oc, "lease_busy", _lease), \
                 mock.patch.object(server, "_turn_unresolved_now",
                                   lambda b: False), \
                 mock.patch.object(run_session.oc, "_PROC_ROOT", proc_root), \
                 mock.patch.object(server, "_locked_session_start", _locked):
                rv = asyncio.run(server.session_start(req))
            body = (json.loads(bytes(rv.body))
                    if hasattr(rv, "body") else rv)
            return (getattr(rv, "status_code", 200), body, calls,
                    scp.read_bytes() == before,
                    sorted(x.name for x in memory.glob("session_run_*.log")))

    status, body, calls, same, logs = _drive(
        True, lambda b, s, f: SimpleNamespace(pid=1))
    check("O3-09 (d) the route answers 409 day_running with the runner's "
          "words, before the lease check and before any start",
          status == 409 and body.get("error") == "day_running"
          and body.get("message") == run_session.day_running_words(BEING)
          and calls == {"lease": 0, "locked": 0} and same and logs == [],
          f"status={status} body={body} calls={calls} logs={logs}")

    words = run_session.day_running_words(BEING)
    check("L9 the refusal's words are true while a stopped day runs its "
          "closing turn too: they do not only say 'stop the day first' "
          "(the Steward may already have), they say a stopped day still has "
          "its closing turn to finish (Kimi L9)",
          "Stop the day from the Orchestra first" not in words
          and "a day that has been stopped still has its closing turn to "
              "finish" in words and words.startswith(f"{BEING}'s autonomous "
              "day is running"), words)

    # the day begins between the fast check and the lock: the locked start
    # reports it, the route answers the same 409 and leaves no empty log.
    status, body, calls, same, logs = _drive(
        False, lambda b, s, f: server._SESSION_REFUSED_DAY_RUNNING)
    check("O3-09 (e) a day seen only under the lock -> the same 409, no "
          "orphan run log",
          status == 409 and body.get("error") == "day_running"
          and calls["locked"] == 1 and logs == [],
          f"status={status} body={body} calls={calls} logs={logs}")


    status, body, calls, same, logs = _drive(
        False, lambda b, s, f: server._SESSION_REFUSED_UNREADABLE)
    check("L10 the route answers an unreadable record with a 409 carrying "
          "the plain words, and leaves no orphan run log",
          status == 409 and body.get("error") == "session_control_unreadable"
          and body.get("message") == run_session.control_unreadable_words(BEING)
          and logs == [], f"status={status} body={body} logs={logs}")


def main() -> int:
    print(f"Probe — session control publication (GPT-NEW-004) [FIXED={FIXED}]")
    run()
    run_b7()
    run_o309()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{total} checks passed" if passed == total
          else f"{passed}/{total} passed — {total - passed} FAILED")
    print("=" * 60)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
