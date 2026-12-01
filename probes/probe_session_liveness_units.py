#!/usr/bin/env python3
"""Session liveness / status-honesty units (BUG-55, BUG-56).

Hermetic: imports server and drives _runner_running_for / session_status with
the session-control read and the /proc cmdline read faked. No live processes,
no Letta, no pgrep. Run: .venv/bin/python probes/probe_session_liveness_units.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import server  # noqa: E402 — lazy Letta client; the helpers here are pure

_results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def run() -> None:
    # ── BUG-56: _runner_running_for keys on the recorded pid + an argv-PAIR
    #    match, so a "--being B" buried in another being's --prompt never marks
    #    B running (the old pgrep -f matched the whole cmdline incl. the prompt).
    fake_argv = [b"python3", b"/x/run_session.py", b"--being", b"A",
                 b"--prompt", b"do the thing --being B inside the prompt"]
    with mock.patch.object(server, "_read_session_control",
                           lambda being: {"session_pid": 4242}), \
         mock.patch.object(server, "_read_proc_cmdline", create=True,
                           return_value=fake_argv):
        a = server._runner_running_for("A")
        b = server._runner_running_for("B")
    check("BUG-56 --being A (real argv pair) -> running", a is True, f"a={a}")
    check("BUG-56 --being B (only inside --prompt) -> NOT running", b is False, f"b={b}")

    with mock.patch.object(server, "_read_session_control",
                           lambda being: {"session_pid": 4242}), \
         mock.patch.object(server, "_read_proc_cmdline", create=True, return_value=None):
        check("BUG-56 dead pid -> not running",
              server._runner_running_for("A") is False)
    with mock.patch.object(server, "_read_session_control", lambda being: {}):
        check("BUG-56 no recorded pid -> not running",
              server._runner_running_for("A") is False)
    with mock.patch.object(server, "_read_session_control",
                           lambda being: {"session_pid": 4242}), \
         mock.patch.object(server, "_read_proc_cmdline", create=True,
                           return_value=[b"python3", b"/x/other.py", b"--being", b"A"]):
        check("BUG-56 recycled pid (not run_session.py) -> not running",
              server._runner_running_for("A") is False)

    # ── BUG-55: a runner that crashed DURING handoff (current_phase=handoff, no
    #    ended_at, running False) must read 'idle', not 'handoff' forever.
    with mock.patch.object(server, "_read_session_control",
                           lambda being: {"current_phase": "handoff"}), \
         mock.patch.object(server, "_runner_running_for", lambda being: False):
        st = asyncio.run(server.session_status("anya"))
    check("BUG-55 dead runner mid-handoff -> idle (not handoff forever)",
          st.get("current_phase") == "idle", f"phase={st.get('current_phase')}")
    with mock.patch.object(server, "_read_session_control",
                           lambda being: {"current_phase": "handoff"}), \
         mock.patch.object(server, "_runner_running_for", lambda being: True):
        st2 = asyncio.run(server.session_status("anya"))
    check("BUG-55 LIVE handoff still reads handoff (control)",
          st2.get("current_phase") == "handoff", f"phase={st2.get('current_phase')}")


def main() -> int:
    print("Probe — session liveness / status honesty (BUG-55, BUG-56)")
    run()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{total} checks passed" if passed == total
          else f"{passed}/{total} passed — {total - passed} FAILED")
    print("=" * 60)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
