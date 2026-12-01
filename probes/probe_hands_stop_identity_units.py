#!/usr/bin/env python3
"""GPT-NEW-002 — Hands Stop must verify process identity before signaling.

The durable Hands record stores a PID; if that PID is later reused by an
unrelated `core` process, a naive Stop (os.killpg on the bare PID) signals the
wrong process group. The fix persists an un-fakeable process identity at launch
(pid + /proc start-time) and verifies it (start-time + cage cmdline) before EVER
calling killpg — mirroring the Sessions _read_proc_cmdline / _runner_running_for
identity check. The active/stale determination is upgraded the same way, so a
reused PID never reads as active.

HERMETIC + SAFE: os.killpg / os.getpgid are FAKED (a recorded call, never a real
signal) and the /proc reads are faked. No live beings, no real process is ever
signaled. Registered in SAFE_OFFLINE_TESTS (the suite is isolation-safe since
GPT-NEW-017).

R2-011 additions: launch-time identity capture must be PROVEN before a running
record is published (an unprovable-but-live child fails the launch), and Stop
proves the pid still leads its own process group immediately before killpg.

Red on current code (Stop trusts the bare PID; the active-check is os.kill(pid,0)
liveness); green after the fix. Green-only helpers are getattr-guarded so this
probe records a clean FAIL on current code instead of crashing.
"""
from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import server            # noqa: E402  import-safe: constructs client, no network
import manage_router     # noqa: E402

_results: list[tuple[str, bool, str]] = []
_MISSING = object()

BEING = "w2-hands"
CAGE = str(REPO / "scripts" / "hands_cage.py")


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {case}" + (f" — {detail}" if detail else ""))


def _cage_cmdline(being: str) -> list[bytes]:
    """The real Hands cage argv shape: …/hands_cage.py --being <being> … ."""
    return [b"/usr/bin/python", CAGE.encode(), b"--being", being.encode(),
            b"--timeout", b"900", b"--", b"letta-code"]


class _ProcWorld:
    """Model one coherent /proc + kill world for the duration of a `with`:
    fake the identity seams (green) AND the signaling seams (both versions),
    recording every killpg instead of ever signaling. Restores all on exit.

    `pgid_of` defaults to the launch shape (start_new_session=True: every pid
    leads its own group) so the R2-011 pgid gate passes; pass a different
    mapping to model a reused pid living inside another group."""

    def __init__(self, *, starttime, cmdline, pgid_of=None):
        self._starttime = starttime      # int | None — what /proc/<pid>/stat says
        self._cmdline = cmdline           # list[bytes] | None — /proc/<pid>/cmdline
        self._pgid_of = pgid_of or (lambda pid: pid)
        self.killpg_calls: list = []
        self._saved: dict = {}

    def __enter__(self):
        # Green identity seams (setattr also creates them on current code, where
        # they are inert — the red path never calls them).
        self._saved["st"] = getattr(manage_router, "_read_proc_starttime", _MISSING)
        self._saved["cl"] = getattr(manage_router, "_read_proc_cmdline", _MISSING)
        manage_router._read_proc_starttime = lambda pid: self._starttime
        manage_router._read_proc_cmdline = lambda pid: self._cmdline
        # Signaling seams — FAKED. server + manage_router share the one os module.
        self._saved["killpg"] = os.killpg
        self._saved["getpgid"] = os.getpgid
        os.getpgid = self._pgid_of
        os.killpg = lambda pgid, sig: self.killpg_calls.append((pgid, sig))
        return self

    def __exit__(self, *exc):
        for name in ("_read_proc_starttime", "_read_proc_cmdline"):
            saved = self._saved["st" if name.endswith("starttime") else "cl"]
            if saved is _MISSING:
                if hasattr(manage_router, name):
                    delattr(manage_router, name)
            else:
                setattr(manage_router, name, saved)
        os.killpg = self._saved["killpg"]
        os.getpgid = self._saved["getpgid"]
        return False


def _run_stop(control: dict, *, starttime, cmdline):
    """Drive server.hands_stop(BEING) against a synthetic control record inside a
    faked proc-world. Returns (result, killpg_calls, writes)."""
    writes: list = []
    saved_read = server.read_hands_control
    saved_write = server._write_hands_record
    server.read_hands_control = lambda being, *a, **k: dict(control)
    server._write_hands_record = (
        lambda being, run_id, record: writes.append((run_id, dict(record))))
    try:
        with _ProcWorld(starttime=starttime, cmdline=cmdline) as w:
            result = asyncio.run(server.hands_stop(BEING))
        return result, w.killpg_calls, writes
    finally:
        server.read_hands_control = saved_read
        server._write_hands_record = saved_write


def _result_status(result):
    """('dict', status_field) for a normal return; ('http', code) for a
    JSONResponse (the current-code 'nothing active' 409)."""
    if isinstance(result, dict):
        return ("dict", result.get("status"))
    return ("http", getattr(result, "status_code", None))


# ── Part A — the identity helpers (green-only; getattr-guarded) ──────────────
def run_helper_block() -> None:
    parse = getattr(manage_router, "_parse_proc_starttime", None)
    if parse is None:
        _record("A1 _parse_proc_starttime extracts field 22 despite ')'+spaces "
                "in comm", False, "helper absent (pre-fix)")
    else:
        # A /proc/<pid>/stat line whose comm (field 2) carries spaces AND parens.
        # Fields after the LAST ')' are: state(3) ppid(4) … starttime(22) …
        crafted = (b"4242 (na)sty (comm) proc) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 "
                   b"20 0 1 0 987654 0 0")
        _record("A1 _parse_proc_starttime extracts field 22 despite ')'+spaces "
                "in comm", parse(crafted) == 987654, f"got {parse(crafted)!r}")
        _record("A1b garbage stat line -> None (never a bogus starttime)",
                parse(b"not a stat line") is None, "None")

    ours = getattr(manage_router, "_hands_proc_is_ours", None)
    if ours is None:
        _record("A2 _hands_proc_is_ours: match True / reuse+mismatch False",
                False, "helper absent (pre-fix)")
        return
    with _ProcWorld(starttime=111, cmdline=_cage_cmdline(BEING)):
        _record("A2 matching (pid,starttime,cage cmdline) -> ours",
                ours(4242, 111, BEING) is True, "True")
    with _ProcWorld(starttime=222, cmdline=_cage_cmdline(BEING)):
        _record("A2b reused PID (starttime mismatch) -> NOT ours",
                ours(4242, 111, BEING) is False, "False")
    with _ProcWorld(starttime=111, cmdline=[b"python", b"something_else.py"]):
        _record("A2c right starttime, wrong cmdline -> NOT ours",
                ours(4242, 111, BEING) is False, "False")
    with _ProcWorld(starttime=111, cmdline=_cage_cmdline("other-being")):
        _record("A2d cage cmdline for a DIFFERENT being -> NOT ours",
                ours(4242, 111, BEING) is False, "False")
    with _ProcWorld(starttime=None, cmdline=None):
        _record("A2e /proc gone (starttime None) -> NOT ours",
                ours(4242, 111, BEING) is False, "False")
        _record("A2f absent expected identity (starttime None) -> NOT ours",
                ours(4242, None, BEING) is False, "False")


# ── Part B — hands_stop decisions + active/stale identity-awareness ──────────
def run_stop_block() -> None:
    self_pid = os.getpid()          # a real, live pid (so current os.kill(pid,0)
    dead_pid = 2_000_000_000        # reads it "alive"); an implausible dead pid.
    cage = _cage_cmdline(BEING)

    # ── Case 4 (control): happy path — matching identity DOES signal. R2-011:
    # the pid is proven to lead its own group first, then the GROUP IS THE PID
    # (killpg(pid), not killpg(getpgid(pid))). ─────────
    ctl = {"status": "running", "run_id": "R1", "pid": self_pid,
           "proc_starttime": 111, "being": BEING}
    result, killpg, writes = _run_stop(ctl, starttime=111, cmdline=cage)
    _record("C4 happy path signals SIGTERM on the pid-led group directly",
            killpg == [(self_pid, signal.SIGTERM)],
            f"killpg={killpg}")

    # ── Case 6 (R2-011): identity matches but the pid no longer leads its own
    # process group (a reused pid inside ANOTHER group) -> Stop REFUSES.
    # RED on pre-fix code: killpg(getpgid(pid)) signals the foreign group. ────
    ctl = {"status": "running", "run_id": "R1", "pid": self_pid,
           "proc_starttime": 111, "being": BEING}
    writes6: list = []
    saved_read = server.read_hands_control
    saved_write = server._write_hands_record
    server.read_hands_control = lambda being, *a, **k: dict(ctl)
    server._write_hands_record = (
        lambda being, run_id, record: writes6.append((run_id, dict(record))))
    try:
        with _ProcWorld(starttime=111, cmdline=cage,
                        pgid_of=lambda pid: 700000 + pid) as w6:
            result6 = asyncio.run(server.hands_stop(BEING))
    finally:
        server.read_hands_control = saved_read
        server._write_hands_record = saved_write
    kind6, status6 = _result_status(result6)
    _record("C6 R2-011: pid not leading its own group -> Stop refuses to signal",
            w6.killpg_calls == [] and kind6 == "dict" and status6 == "stale",
            f"killpg={w6.killpg_calls} result={kind6}:{status6}")

    # ── Case 1 (critical): reused PID — alive but a DIFFERENT process ────────
    ctl = {"status": "running", "run_id": "R1", "pid": self_pid,
           "proc_starttime": 111, "being": BEING}
    result, killpg, writes = _run_stop(ctl, starttime=999, cmdline=cage)
    _record("C1a reused PID -> Stop does NOT signal", killpg == [],
            f"killpg={killpg}")
    kind, status = _result_status(result)
    _record("C1b reused PID -> honest stale result (not 'stopped')",
            kind == "dict" and status == "stale", f"result={kind}:{status}")
    # C1c — the active/stale check must read a reused-PID record as NOT active.
    with _ProcWorld(starttime=999, cmdline=cage):
        active = manage_router.hands_active_from_control(ctl)
        stale = manage_router.hands_is_stale(ctl)
    _record("C1c reused PID -> hands_active_from_control False AND is_stale True",
            active is False and stale is True, f"active={active} stale={stale}")

    # ── Case 2: missing run_id -> refuse to signal (identity would match) ────
    ctl = {"status": "running", "pid": self_pid,
           "proc_starttime": 111, "being": BEING}   # no run_id
    result, killpg, writes = _run_stop(ctl, starttime=111, cmdline=cage)
    kind, status = _result_status(result)
    _record("C2 missing run_id -> Stop refuses to signal",
            killpg == [] and kind == "dict" and status == "stale",
            f"killpg={killpg} result={kind}:{status}")

    # ── Case 3: process gone (/proc absent) -> no signal, honest stale ───────
    ctl = {"status": "running", "run_id": "R1", "pid": dead_pid,
           "proc_starttime": 111, "being": BEING}
    result, killpg, writes = _run_stop(ctl, starttime=None, cmdline=None)
    kind, status = _result_status(result)
    _record("C3a process gone -> Stop does NOT signal", killpg == [],
            f"killpg={killpg}")
    _record("C3b process gone -> honest stale result + terminal record written",
            kind == "dict" and status == "stale"
            and any(r.get("status") == "stale" for _, r in writes),
            f"result={kind}:{status} writes={len(writes)}")

    # ── Control: a genuinely-live matching record still reads active ─────────
    ctl = {"status": "running", "run_id": "R1", "pid": self_pid,
           "proc_starttime": 111, "being": BEING}
    with _ProcWorld(starttime=111, cmdline=cage):
        active = manage_router.hands_active_from_control(ctl)
    _record("C5 genuinely-live matching record still reads active",
            active is True, f"active={active}")


# ── Part D — R2-011 launch-time identity capture + pgid gate (getattr-guarded) ─
def run_launch_identity_block() -> None:
    cap = getattr(manage_router, "hands_capture_launch_identity", None)
    if cap is None:
        _record("D1 launch identity capture helper exists", False,
                "helper absent (pre-fix)")
    else:
        # D1: captured first try -> (st, alive).
        st, alive = cap(4242, lambda: True, read_starttime=lambda pid: 555,
                        sleep=lambda s: None)
        _record("D1 identity captured first try -> (starttime, alive)",
                st == 555 and alive is True, f"({st}, {alive})")
        # D2: captured on a retry while the child stays alive.
        reads = iter([None, None, 777])
        st, alive = cap(4242, lambda: True,
                        read_starttime=lambda pid: next(reads),
                        sleep=lambda s: None)
        _record("D2 identity captured on retry while alive",
                st == 777 and alive is True, f"({st}, {alive})")
        # D3: NEVER captured while the child is alive -> (None, True): the
        # caller must terminate the child and fail the launch, never publish.
        st, alive = cap(4242, lambda: True, read_starttime=lambda pid: None,
                        sleep=lambda s: None)
        _record("D3 unprovable identity on a LIVE child -> (None, True) "
                "(caller fails the launch)",
                st is None and alive is True, f"({st}, {alive})")
        # D4: the child died before capture -> (None, False): the monitor
        # finalizes honestly; no running record is published.
        st, alive = cap(4242, lambda: False, read_starttime=lambda pid: None,
                        sleep=lambda s: None)
        _record("D4 child dead before capture -> (None, False)",
                st is None and alive is False, f"({st}, {alive})")

    leads = getattr(manage_router, "pid_leads_own_group", None)
    if leads is None:
        _record("D5 pid_leads_own_group gate exists", False,
                "helper absent (pre-fix)")
        return
    _record("D5a pid leading its own group -> True",
            leads(4242, getpgid=lambda pid: pid) is True, "True")
    _record("D5b pid inside ANOTHER group -> False",
            leads(4242, getpgid=lambda pid: 1) is False, "False")

    def _gone(pid):
        raise ProcessLookupError
    _record("D5c pid gone (ProcessLookupError) -> False",
            leads(4242, getpgid=_gone) is False, "False")
    _record("D5d non-int pid -> False",
            leads(None, getpgid=lambda pid: pid) is False, "False")


def main() -> int:
    print("Probe — Hands Stop process identity (GPT-NEW-002 + R2-011)")
    run_helper_block()
    run_stop_block()
    run_launch_identity_block()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print()
    if passed == total:
        print(f"ALL {total} CHECKS PASSED")
        return 0
    print(f"{passed}/{total} passed — {total - passed} FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
