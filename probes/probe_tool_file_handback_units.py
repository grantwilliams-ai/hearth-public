#!/usr/bin/env python3
"""probe_tool_file_handback_units — O5-01: stop_session hands its lock file back.

HERMETIC: renders the real tool body, points its fixed home path at a temp
folder and runs it. No Letta, no network, no vault.

stop_session creates Memory/.session_control.json.lock inside the Letta
container (root); the host writers (scripts/file_lock.py) open that same file
for writing and fail closed if they cannot. The tool now hands the lock file to
the Memory folder's owner, the way the image ledger lock does, and stays
fail-open (a refused hand-back never loses the stop).

Run: .venv/bin/python3 probes/probe_tool_file_handback_units.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import register_stop_session_tool as rss  # noqa: E402

_checks = 0
_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _checks, _fails
    _checks += 1
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def _tool(home: Path):
    src = rss.render_source(rss.stop_session, being="tbeing", being_ident="tbeing")
    assert "/mnt/vault/beings/tbeing" in src
    src = src.replace("/mnt/vault/beings/tbeing", str(home))
    ns: dict = {}
    exec(compile(src, "<stop_session_tool>", "exec"), ns)
    return ns["stop_session_tbeing"]


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        home = root / "s1"
        (home / "Memory").mkdir(parents=True)
        tool = _tool(home)
        owner = os.stat(home / "Memory")
        calls: list[tuple] = []
        real_fchown = os.fchown

        def spy(fd, uid, gid):
            calls.append((uid, gid))
            return real_fchown(fd, uid, gid)

        with mock.patch.object(os, "fchown", spy):
            out = tool("done for today")
        lock = home / "Memory" / ".session_control.json.lock"
        written = json.loads((home / "Memory" / "session_control.json").read_text())
        check("S01 the stop is written", out.startswith("stop requested")
              and written.get("stop_requested") is True, out)
        check("S02 the lock file was handed to the Memory folder's owner and is group-writable",
              lock.is_file() and (owner.st_uid, owner.st_gid) in calls
              and (lock.stat().st_mode & 0o777) == 0o664, f"calls={calls}")

        # fail-open: a refused hand-back must not lose the stop.
        home = root / "s2"
        (home / "Memory").mkdir(parents=True)
        tool = _tool(home)
        with mock.patch.object(os, "fchown", side_effect=PermissionError("no")):
            out = tool("again")
        written = json.loads((home / "Memory" / "session_control.json").read_text())
        check("S03 a refused hand-back still writes the stop (fail-open)",
              out.startswith("stop requested") and written.get("stop_requested") is True, out)

    print()
    if _fails:
        print(f"FAIL — {_fails} of {_checks} hand-back check(s) failed")
        return 1
    print(f"PASS — all {_checks} hand-back checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
