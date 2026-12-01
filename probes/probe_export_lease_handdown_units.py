#!/usr/bin/env python3
"""Probe — P2-S7 fix round 2: the export's turn lease is handed DOWN to the export
script (hermetic: real flocks in a temp lease directory; Letta, the being's config
and the Hearth's .env.letta are stand-ins; no network, no vault writes).

Codex's confirming review (MEDIUM): the export held the being's turn lease only in
the Hearth process. If the Hearth died mid-export, its flock was released while the
export script kept reading history and replacing the archive — another surface could
take the lease at once, and a restarted Hearth could admit a second export. Now the
Hearth passes its held lease down (pass_fds + --lease-fd, the move-in →
apply_capabilities.py pattern), the script confirms it with
turn_lease.inherited_turn_lease BEFORE it reads any history and holds it through the
atomic replace, and the Hearth waits for — or kills and reaps — the script before it
lets go of its own hold.

  E1  parent death: a synthetic parent runs the REAL server._export_job; its child is
      the REAL export script (Letta stubbed, held mid-read). Kill ONLY the parent: a
      second acquisition stays refused while the child lives; the child finishes,
      still holding the lease at its atomic replace; once it exits the lease is free.
  E2  timeout: the export script never finishes; the Hearth kills and reaps it at the
      timeout, answers "export timed out", writes no archive, and the lease is free at
      once (a reacquisition succeeds).
  E3  export_chat_history.py --lease-fd, in-process: with the held lease it confirms
      the inheritance before the history read, and the lease is held at the replace;
      a descriptor that is not the held lease is refused (rc 2, no history read, no
      archive); without --lease-fd the script runs exactly as before (control).
  E4  the Well-Being Center's own "Export chat history" route (manage_router; closure
      audit 2026-10-09, "WBC chat export lease") hands its lease down the same way:
      driven end to end, its child is the REAL export script (Letta stubbed), which
      confirms the route's descriptor and still holds the lease at its atomic replace;
      the route answers 201 and the lease is free afterwards; a descriptor that is not
      the held lease makes the real script refuse, and the route answers 422.

Run:  .venv/bin/python probes/probe_export_lease_handdown_units.py
"""
from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import yaml

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE / "fixtures"))

import turn_lease  # noqa: E402

LEASES = Path(tempfile.mkdtemp(prefix="hearth-test-export-leases-"))
turn_lease.LEASES_DIR = LEASES          # the REAL flock, never the vault's lease dir
atexit.register(shutil.rmtree, LEASES, True)
_STATE = Path(tempfile.mkdtemp(prefix="hearth-test-export-state-"))
atexit.register(shutil.rmtree, _STATE, True)
# The lease's unresolved-turn check reads this store; a missing file reads as none.
os.environ["HEARTH_TURN_STORE"] = str(_STATE / "turns.sqlite3")

from hermetic_env import synthetic_env_files  # noqa: E402

with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402 — lazy Letta client; never called here
import being_config  # noqa: E402
import export_chat_history as ech  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def _record(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


# The REAL export script, as the Hearth's child: its config, its Letta client and the
# .env.letta read are stand-ins; the history read waits for a gate file, so the test
# decides when the export may finish. It writes plain markers for the test to read.
CHILD = textwrap.dedent('''
    import io, os, sys, time
    from datetime import datetime, timezone
    from pathlib import Path
    from types import SimpleNamespace as NS
    scripts, leases, beings, gate, marks = sys.argv[1:6]
    sys.path.insert(0, scripts)
    import turn_lease
    turn_lease.LEASES_DIR = Path(leases)
    import being_config
    import export_chat_history as ech
    being_config.BEINGS_ROOT = Path(beings)
    ech.BEINGS_ROOT = Path(beings)
    ech.load_env = lambda: {"LETTA_BASE_URL": "http://127.0.0.1:9",
                            "LETTA_SERVER_PASSWORD": "synthetic"}

    def mark(name, text=None):
        Path(marks, name).write_text(str(os.getpid()) if text is None else text)

    class _Messages:
        def list(self, **kw):
            mark("fetching")
            end = time.monotonic() + 60
            while not Path(gate).exists() and time.monotonic() < end:
                time.sleep(0.02)
            when = datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc)
            return [NS(id="message-e-1", message_type="user_message",
                       content="hello", date=when),
                    NS(id="message-e-2", message_type="assistant_message",
                       content="hi", date=when)]

    class _Letta:
        def __init__(self, base_url=None, api_key=None):
            self.conversations = NS(messages=_Messages())

    ech.Letta = _Letta
    being = sys.argv[sys.argv.index("--being") + 1]
    _real_inherited = turn_lease.inherited_turn_lease

    import contextlib

    @contextlib.contextmanager
    def _inherited(b, fd):
        with _real_inherited(b, fd):        # the real check, unchanged
            mark("inherited", str(fd))      # ...and the descriptor it confirmed
            yield

    turn_lease.inherited_turn_lease = _inherited
    _real_replace = os.replace

    def _replace(src, dst):
        mark("replace-held", str(turn_lease.lease_busy(being)))
        return _real_replace(src, dst)

    os.replace = _replace
    sys.stdout, sys.stderr = io.StringIO(), io.StringIO()
    sys.argv = ["export_chat_history.py"] + sys.argv[6:]
    rc = ech.entry()
    mark("exited", str(rc))
    sys.exit(rc)
''')

# A synthetic Hearth: it runs the REAL server._export_job (lease, hand-down, wait).
PARENT = textwrap.dedent('''
    import json, os, sys
    from pathlib import Path
    repo, leases, being, child_argv, marks = sys.argv[1:6]
    sys.path.insert(0, str(Path(repo) / "scripts"))
    sys.path.insert(0, repo)
    sys.path.insert(0, str(Path(repo) / "probes" / "fixtures"))
    import turn_lease
    turn_lease.LEASES_DIR = Path(leases)
    from hermetic_env import synthetic_env_files
    with synthetic_env_files(Path(repo)):
        import server
    Path(marks, "parent").write_text(str(os.getpid()))
    rc, _out, _err = server._export_job(being, json.loads(child_argv))
    Path(marks, "parent-done").write_text(str(rc))
''')


def _world(tmp: Path, being: str) -> NS:
    beings = tmp / "beings"
    (beings / being / "Memory").mkdir(parents=True)
    (beings / f"{being}.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "status": "active", "agent_id": "agent-synthetic-export",
        "primary_conversation": {"mode": "implicit"}}), encoding="utf-8")
    marks = tmp / "marks"
    marks.mkdir()
    return NS(beings=beings, marks=marks, gate=tmp / "gate",
              archive=beings / being / "Memory" / f"{being}_Archive_FULL.md")


def _child_argv(w: NS, being: str) -> list[str]:
    return [sys.executable, "-c", CHILD, str(REPO / "scripts"), str(LEASES),
            str(w.beings), str(w.gate), str(w.marks),
            "--being", being, "--all", "--output", f"{being}_Archive_FULL.md",
            "--force"]


def _wait_for(cond, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _refused(being: str) -> bool:
    """Would a second surface's lease attempt be refused right now?"""
    try:
        with turn_lease.turn_lease(being, "lounge", blocking=False):
            return False
    except turn_lease.LeaseBusy:
        return True


# ── E1 — the parent dies mid-export; the child keeps the lease ───────────────
def run_parent_death() -> None:
    being = "export-handdown-e1"
    with tempfile.TemporaryDirectory() as td:
        w = _world(Path(td), being)
        parent = subprocess.Popen(
            [sys.executable, "-c", PARENT, str(REPO), str(LEASES), being,
             json.dumps(_child_argv(w, being)), str(w.marks)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        out: dict = {}
        try:
            out["fetching"] = _wait_for((w.marks / "fetching").exists, 60)
            out["held_before"] = turn_lease.lease_busy(being)
            parent.kill()                               # ONLY the parent dies
            parent.wait(timeout=30)
            child_pid = int((w.marks / "fetching").read_text() or "0")
            out["child_alive"] = (bool(child_pid) and _alive(child_pid)
                                  and not (w.marks / "exited").exists())
            out["refused_after_parent_death"] = _refused(being)
            w.gate.write_text("go")                     # the history read returns
            out["child_exited"] = _wait_for((w.marks / "exited").exists, 60)
            out["child_rc"] = ((w.marks / "exited").read_text()
                               if out["child_exited"] else None)
            out["replace_held"] = ((w.marks / "replace-held").read_text()
                                   if (w.marks / "replace-held").exists() else None)
            out["archive"] = w.archive.is_file()
            out["free_after_child"] = _wait_for(lambda: not _refused(being), 15)
        finally:
            w.gate.write_text("go")                     # never leave a child waiting
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=30)
            _wait_for((w.marks / "exited").exists, 30)
    _record("E1a the export child reached its history read under the parent's hold",
            out.get("fetching") and out.get("held_before") is True, f"out={out}")
    _record("E1b after ONLY the parent is killed, the child lives on and a second "
            "acquisition stays REFUSED",
            out.get("child_alive") is True
            and out.get("refused_after_parent_death") is True, f"out={out}")
    _record("E1c the orphaned child finishes the export, still holding the lease at its "
            "atomic replace",
            out.get("child_rc") == "0" and out.get("archive") is True
            and out.get("replace_held") == "True", f"out={out}")
    _record("E1d once the child has exited, the lease is free again",
            out.get("free_after_child") is True, f"out={out}")


# ── E2 — the export times out: killed, reaped, lease free ────────────────────
def run_timeout() -> None:
    being = "export-handdown-e2"
    out: dict = {}
    with tempfile.TemporaryDirectory() as td:
        w = _world(Path(td), being)
        try:
            with mock.patch.object(server, "EXPORT_TIMEOUT_S", 2.0):
                t0 = time.monotonic()
                rc, _stdout, stderr = server._export_job(being, _child_argv(w, being))
                out["took_s"] = round(time.monotonic() - t0, 2)
            out["answer"] = (rc, stderr)
            child_pid = (int((w.marks / "fetching").read_text() or "0")
                         if (w.marks / "fetching").exists() else 0)
            out["child_started"] = bool(child_pid)
            out["child_gone"] = bool(child_pid) and not _alive(child_pid)
            out["child_finished_itself"] = (w.marks / "exited").exists()
            out["archive"] = w.archive.is_file()
            out["reacquired"] = not _refused(being)
        except Exception as e:  # noqa: BLE001 — the failure IS the observation
            out["error"] = f"{type(e).__name__}: {e}"
        finally:
            w.gate.write_text("go")
    _record("E2a an export that never finishes is killed AND reaped at the timeout "
            "('export timed out', no archive)",
            out.get("answer") == (-1, "export timed out")
            and out.get("child_started") and out.get("child_gone")
            and not out.get("child_finished_itself") and out.get("archive") is False,
            f"out={out}")
    _record("E2b ...and only then is the lease let go: a reacquisition succeeds at once",
            out.get("reacquired") is True, f"out={out}")


# ── E3 — export_chat_history.py --lease-fd, in-process ───────────────────────
def run_script_lease_fd() -> None:
    being = "export-handdown-e3"
    events: list = []
    when = datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc)

    class _Messages:
        def list(self, **kw):
            events.append(("fetch", turn_lease.lease_busy(being)))
            return [NS(id="message-e3-1", message_type="user_message",
                       content="hello", date=when)]

    class _Letta:
        def __init__(self, base_url=None, api_key=None):
            self.conversations = NS(messages=_Messages())

    real_inherited = turn_lease.inherited_turn_lease

    @contextlib.contextmanager
    def _recording(b, fd):
        with real_inherited(b, fd):
            events.append(("inherited", b))
            yield

    real_replace = os.replace

    def _replace(src, dst):
        events.append(("replace", turn_lease.lease_busy(being)))
        return real_replace(src, dst)

    def run(w: NS, argv: list[str]):
        events.clear()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ech, "BEINGS_ROOT", w.beings), \
                mock.patch.object(being_config, "BEINGS_ROOT", w.beings), \
                mock.patch.object(ech, "load_env", lambda: {
                    "LETTA_BASE_URL": "http://127.0.0.1:9",
                    "LETTA_SERVER_PASSWORD": "synthetic"}), \
                mock.patch.object(ech, "Letta", _Letta), \
                mock.patch.object(turn_lease, "inherited_turn_lease", _recording), \
                mock.patch.object(ech.os, "replace", _replace), \
                mock.patch.object(sys, "argv", ["export_chat_history.py"] + argv), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = ech.main()
            except SystemExit as e:
                rc = e.code
        return rc, err.getvalue(), list(events)

    with tempfile.TemporaryDirectory() as td:
        w = _world(Path(td), being)
        base = ["--being", being, "--all", "--output", f"{being}_Archive_FULL.md",
                "--force"]
        try:
            with turn_lease.turn_lease(being, "export", blocking=False) as h:
                rc_a, err_a, ev_a = run(w, base + ["--lease-fd", str(h.fd)])
                archive_a = w.archive.is_file()
                held_after_a = turn_lease.lease_busy(being)
                if archive_a:
                    w.archive.unlink()
                other = os.open(str(LEASES / "export-handdown-other.lease"),
                                os.O_RDWR | os.O_CREAT, 0o664)
                try:
                    rc_b, err_b, ev_b = run(w, base + ["--lease-fd", str(other)])
                finally:
                    os.close(other)
                archive_b = w.archive.is_file()
            rc_c, err_c, ev_c = run(w, base)            # no lease, no --lease-fd
            archive_c = w.archive.is_file()
        except Exception as e:  # noqa: BLE001
            _record("E3 export_chat_history.py --lease-fd", False,
                    f"{type(e).__name__}: {e}")
            return
    kinds_a = [k for k, _v in ev_a]
    _record("E3a with the held lease: the inheritance is confirmed BEFORE the history "
            "read, the lease is held at the read and at the atomic replace, the "
            "archive is written, and the caller still holds the lease after",
            rc_a == 0 and kinds_a == ["inherited", "fetch", "replace"]
            and all(v is True for k, v in ev_a if k in ("fetch", "replace"))
            and archive_a and held_after_a,
            f"rc={rc_a} events={ev_a} archive={archive_a} err={err_a.strip()[:160]!r}")
    _record("E3b a descriptor that is not the held lease is refused: rc 2, no history "
            "read, no archive",
            rc_b == 2 and "could not be confirmed" in err_b
            and not any(k == "fetch" for k, _v in ev_b) and not archive_b,
            f"rc={rc_b} events={ev_b} err={err_b.strip()[:160]!r}")
    _record("E3c control: without --lease-fd the script runs exactly as before "
            "(no inheritance, archive written)",
            rc_c == 0 and not any(k == "inherited" for k, _v in ev_c) and archive_c,
            f"rc={rc_c} events={ev_c} err={err_c.strip()[:160]!r}")


# ── E4 — the WBC route hands its lease down to the REAL export script ────────
def run_wbc_route() -> None:
    import manage_router  # noqa: E402 — already loaded by server
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    real_run = subprocess.run

    class _Letta:               # the route's reachability read, nothing else
        agents = NS(retrieve=lambda agent_id=None: object())

    def drive(being: str, w: NS, wrong_fd: bool):
        """POST the WBC export for `being`. The route's own argv is run as it
        built it — every flag, --lease-fd and pass_fds included — with only the
        program swapped for CHILD (the real script's entry() over a stub
        Letta). wrong_fd: the descriptor named is another file's, not the
        held lease's."""
        seen: dict = {}

        def _run(argv, **kw):
            flags = list(argv[2:])
            seen["flags"] = list(flags)
            seen["pass_fds"] = tuple(kw.get("pass_fds") or ())
            other = None
            if wrong_fd and "--lease-fd" in flags:
                other = os.open(str(LEASES / "export-handdown-other.lease"),
                                os.O_RDWR | os.O_CREAT, 0o664)
                flags[flags.index("--lease-fd") + 1] = str(other)
                kw = dict(kw, pass_fds=(other,))
            try:
                return real_run(
                    [sys.executable, "-c", CHILD, str(REPO / "scripts"),
                     str(LEASES), str(w.beings), str(w.gate), str(w.marks)]
                    + flags, **kw)
            finally:
                if other is not None:
                    os.close(other)

        bundle = NS(lease_busy=turn_lease.lease_busy,
                    turn_lease=turn_lease.turn_lease,
                    LeaseBusy=turn_lease.LeaseBusy)
        with mock.patch.object(being_config, "BEINGS_ROOT", w.beings), \
                mock.patch.object(manage_router.render_orientation,
                                  "refresh_continuity", lambda name: None), \
                mock.patch.object(manage_router.subprocess, "run", _run):
            router = manage_router.create_manage_router(
                client=_Letta(), get_lock=None, lease=bundle,
                beings_root=w.beings, probes_root=w.beings.parent / "probes",
                backups_root=w.beings.parent / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            r = TestClient(app, raise_server_exceptions=False).post(
                f"/api/manage/agents/{being}/chat-history-export/apply")
        return r, seen

    def mark(w: NS, name: str):
        p = w.marks / name
        return p.read_text() if p.exists() else None

    out: dict = {}
    try:
        being = "export-handdown-e4"
        with tempfile.TemporaryDirectory() as td:
            w = _world(Path(td), being)
            w.gate.write_text("go")             # the history read returns at once
            r, seen = drive(being, w, wrong_fd=False)
            flags = seen.get("flags", [])
            fd = (flags[flags.index("--lease-fd") + 1]
                  if "--lease-fd" in flags else None)
            archives = sorted(p.name for p in (w.beings / being / "Memory").glob("*.md"))
            out.update(status=r.status_code, body=r.text[:200], flags=flags,
                       fd_passed=(fd is not None
                                  and int(fd) in seen.get("pass_fds", ())),
                       confirmed=(fd is not None and mark(w, "inherited") == fd),
                       child_rc=mark(w, "exited"),
                       replace_held=mark(w, "replace-held"), archives=archives,
                       free_after=not _refused(being))
        being = "export-handdown-e4b"
        with tempfile.TemporaryDirectory() as td:
            w = _world(Path(td), being)
            w.gate.write_text("go")
            r, seen = drive(being, w, wrong_fd=True)
            out.update(wrong_status=r.status_code, wrong_body=r.text[:200],
                       wrong_child_rc=mark(w, "exited"),
                       wrong_fetched=(w.marks / "fetching").exists(),
                       wrong_archives=sorted(
                           p.name for p in (w.beings / being / "Memory").glob("*.md")),
                       wrong_free_after=not _refused(being))
    except Exception as e:  # noqa: BLE001 — the failure IS the observation
        out["error"] = f"{type(e).__name__}: {e}"
    _record("E4a the WBC route, end to end: the REAL export script confirms the very "
            "descriptor the route named (turn_lease.inherited_turn_lease, exit 0), "
            "the lease is held at its atomic replace, the dated archive is written, "
            "and the route answers 201",
            out.get("status") == 201 and out.get("child_rc") == "0"
            and out.get("confirmed") is True
            and out.get("replace_held") == "True" and len(out.get("archives", [])) == 1,
            f"out={ {k: v for k, v in out.items() if not k.startswith('wrong')} }")
    _record("E4b the route's argv names the descriptor it passes (--lease-fd in "
            "pass_fds) and carries no --agent-id; the lease is free afterwards",
            out.get("fd_passed") is True and "--agent-id" not in out.get("flags", [])
            and out.get("free_after") is True,
            f"flags={out.get('flags')} fd_passed={out.get('fd_passed')} "
            f"free_after={out.get('free_after')}")
    _record("E4c a descriptor that is not the held lease: the real script refuses "
            "before any history read (it dies, no archive), the route answers 422 "
            "\"refused\", and the lease is free afterwards",
            out.get("wrong_status") == 422
            and '"status":"refused"' in str(out.get("wrong_body"))
            and out.get("wrong_child_rc") is None
            and out.get("wrong_fetched") is False
            and out.get("wrong_archives") == [] and out.get("wrong_free_after") is True,
            f"out={ {k: v for k, v in out.items() if k.startswith('wrong') or k == 'error'} }")


def main() -> int:
    print("Probe — P2-S7 fix round 2: the export's turn lease is handed down")
    _record("E0 server was imported against the synthetic .env.letta (the real file "
            "never read)", _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked,
            f"served={_ENV_FIXTURE.served} blocked={_ENV_FIXTURE.blocked}")
    run_parent_death()
    run_timeout()
    run_script_lease_fd()
    run_wbc_route()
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
