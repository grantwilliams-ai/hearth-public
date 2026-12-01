#!/usr/bin/env python3
"""Probe — fail-closed (strict) file_lock units (R2-004 / GPT-5.6, 2026-07-15).

Hermetic + DETERMINISTIC: contention is created by holding the sibling-dotfile
flock from an INDEPENDENT fd (not via file_lock, so the re-entry guard doesn't see
it) — never by relying on timing. All writes land in a TMP dir; no /mnt/vault, no
live services. server + run_session are imported in-process (as test_health_timeout
already does) to prove the real caller mapping and the runner soft-catch.

Grant's ruling (the split this proves): a BEING's own tools stay fail-OPEN (their
inline stop_session / daybook_note copies — the continuity floor); host-side CONFIG
writes (manifest / program.json / session_control) fail CLOSED — an honest,
retryable refusal beats silently losing a field.

Cases:
  L1 strict acquire under held contention RAISES LockUnavailable, target BYTE-UNCHANGED
  L2 strict acquire when the lock is FREE succeeds and the body's write lands
  L3 default (fail-open) acquire under the SAME contention does NOT raise — runs unlocked
  L4 same-thread re-entry raises IMMEDIATELY (<1s, not a 10s wait) in BOTH modes
  L5 LockUnavailable subclasses Exception but NOT OSError/RuntimeError (narrow handlers won't swallow it)
  W1 being_config.write_manifest_locked (manifest) — contention RAISES, manifest byte-unchanged
  W2 being_config.delete_manifest_locked (manifest) — contention RAISES, manifest still present
  W3 being_config.mutate_manifest (manifest) — contention RAISES, manifest byte-unchanged
  R1 run_session.merge_session_control (runner) — contention does NOT raise (soft-catch), no clobber
  R2 run_session.write_turn_state (runner) — contention does NOT raise (soft-catch), no clobber
  C1 server._lock_unavailable_handler maps LockUnavailable -> 409 busy, never a 500, no raw detail leaked
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import file_lock          # noqa: E402
import being_config       # noqa: E402
import run_session        # noqa: E402
import server             # noqa: E402

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


@contextlib.contextmanager
def _hold(target: Path):
    """Hold target's sibling-dotfile flock from an INDEPENDENT fd — deterministic
    contention that file_lock's thread-local re-entry guard cannot see (so a strict
    acquire genuinely contends and times out rather than being flagged re-entrant)."""
    lp = file_lock.lock_path_for(target)
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_RDWR | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="hearth-file-lock-strict-"))
    try:
        # ── L1 — strict RAISES under contention; target byte-unchanged ───────
        f = root / "cfg.json"
        f.write_bytes(b'{"k": 1}')
        with _hold(f):
            raised = False
            try:
                with file_lock.locked_file(f, strict=True, timeout_s=0.25):
                    f.write_bytes(b'{"k": 999}')   # must NEVER run
            except file_lock.LockUnavailable:
                raised = True
            check("L1 strict RAISES under held contention", raised)
            check("L1 target left BYTE-UNCHANGED", f.read_bytes() == b'{"k": 1}',
                  f.read_bytes().decode())

        # ── L2 — strict succeeds when the lock is free (control) ─────────────
        f2 = root / "free.json"
        f2.write_bytes(b"A")
        got = None
        with file_lock.locked_file(f2, strict=True, timeout_s=0.25) as ok:
            got = ok
            f2.write_bytes(b"B")
        check("L2 strict yields True when the lock is free", got is True)
        check("L2 body ran (write landed)", f2.read_bytes() == b"B")

        # ── L3 — default fail-open does NOT raise; runs unlocked ─────────────
        f3 = root / "open.json"
        f3.write_bytes(b"X")
        with _hold(f3):
            raised = False
            yielded = None
            try:
                with file_lock.locked_file(f3, timeout_s=0.25) as ok:
                    yielded = ok
                    f3.write_bytes(b"Y")           # fail-open: proceeds unlocked
            except file_lock.LockUnavailable:
                raised = True
            check("L3 fail-open does NOT raise under contention", not raised)
            check("L3 fail-open yielded False (ran unlocked)", yielded is False)
            check("L3 kept-open surface still writes", f3.read_bytes() == b"Y")

        # ── L4 — re-entry raises IMMEDIATELY in both modes ───────────────────
        f4 = root / "reentry.json"
        f4.write_bytes(b"{}")
        with file_lock.locked_file(f4):            # hold via the primitive (key tracked)
            t0 = time.monotonic()
            rs = False
            try:
                with file_lock.locked_file(f4, strict=True):
                    pass
            except file_lock.LockUnavailable:
                rs = True
            dt_s = time.monotonic() - t0
            t1 = time.monotonic()
            rd = False
            try:
                with file_lock.locked_file(f4):    # default mode re-entry raises too
                    pass
            except file_lock.LockUnavailable:
                rd = True
            dt_d = time.monotonic() - t1
        check("L4 re-entry raises in strict mode", rs)
        check("L4 re-entry raises in default mode too", rd)
        check("L4 re-entry is IMMEDIATE, not a ~10s timeout",
              dt_s < 1.0 and dt_d < 1.0, f"strict={dt_s:.4f}s default={dt_d:.4f}s")

        # ── L5 — base-class design that keeps the caller mapping honest ──────
        check("L5 LockUnavailable IS an Exception", issubclass(file_lock.LockUnavailable, Exception))
        check("L5 NOT an OSError (narrow except tuples won't swallow it)",
              not issubclass(file_lock.LockUnavailable, OSError))
        check("L5 NOT a RuntimeError (the manage_router 500 tuple won't catch it)",
              not issubclass(file_lock.LockUnavailable, RuntimeError))

        # ── L6 — two DIFFERENT threads on one lock is honest CONTENTION, NOT
        #         re-entry: flock is per-open-file-description, so thread B waits
        #         then raises a TIMEOUT LockUnavailable (-> honest 409), never the
        #         "re-entrant" error (which is same-thread only). ────────────────
        f6 = root / "twothread.json"
        f6.write_bytes(b"{}")
        holder_has_lock = threading.Event()
        release_holder = threading.Event()

        def _holder():
            # Hold via the real primitive so the key lands in THIS thread's local.
            with file_lock.locked_file(f6):
                holder_has_lock.set()
                release_holder.wait(2.0)

        t = threading.Thread(target=_holder, daemon=True)
        t.start()
        holder_has_lock.wait(2.0)
        err_msg = ""
        try:
            with file_lock.locked_file(f6, strict=True, timeout_s=0.25):
                pass
        except file_lock.LockUnavailable as e:
            err_msg = str(e)
        release_holder.set()
        t.join(2.0)
        check("L6 two-thread contention RAISES a timeout LockUnavailable",
              "could not acquire" in err_msg, err_msg)
        check("L6 two-thread contention is NOT flagged as re-entry (honest 409)",
              "re-entrant" not in err_msg, err_msg)

        # ── W/R — real host writers, with a short timeout so contention is fast ─
        _orig_lf = file_lock.locked_file

        def _short_lf(*a, **k):
            k.setdefault("timeout_s", 0.25)
            return _orig_lf(*a, **k)

        file_lock.locked_file = _short_lf
        try:
            broot = root / "beings"
            broot.mkdir()
            mpath = broot / "alice.yaml"
            mpath.write_text("schema_version: 1\nagent_id: keep\nstatus: active\n")
            sentinel = mpath.read_bytes()

            # W1 write_manifest_locked
            with _hold(mpath):
                raised = False
                try:
                    being_config.write_manifest_locked(
                        "alice", {"schema_version": 1, "agent_id": "NEW"}, root=broot)
                except file_lock.LockUnavailable:
                    raised = True
                check("W1 write_manifest_locked RAISES under contention", raised)
                check("W1 manifest BYTE-UNCHANGED", mpath.read_bytes() == sentinel)

            # W2 delete_manifest_locked
            with _hold(mpath):
                raised = False
                try:
                    being_config.delete_manifest_locked("alice", root=broot)
                except file_lock.LockUnavailable:
                    raised = True
                check("W2 delete_manifest_locked RAISES under contention", raised)
                check("W2 manifest still present (delete refused, unchanged)",
                      mpath.exists() and mpath.read_bytes() == sentinel)

            # W3 mutate_manifest
            with _hold(mpath):
                raised = False

                def _mut(d):
                    d["added"] = True

                try:
                    being_config.mutate_manifest("alice", _mut, root=broot)
                except file_lock.LockUnavailable:
                    raised = True
                check("W3 mutate_manifest RAISES under contention", raised)
                check("W3 manifest BYTE-UNCHANGED", mpath.read_bytes() == sentinel)

            # R1 run_session.merge_session_control — SOFT-catch (continuity floor)
            scp = broot / "bob" / "Memory" / "session_control.json"
            scp.parent.mkdir(parents=True)
            scp.write_text('{"session_id": "s1", "stop_requested": true}')
            sc_sent = scp.read_bytes()
            with _hold(scp):
                raised = False
                try:
                    run_session.merge_session_control(scp, {"current_phase": "handoff"})
                except file_lock.LockUnavailable:
                    raised = True
                check("R1 runner merge does NOT raise (soft-catch — no session crash)", not raised)
                check("R1 session_control unchanged (skipped, stop_requested not clobbered)",
                      scp.read_bytes() == sc_sent)

            # R2 run_session.write_turn_state — SOFT-catch
            with _hold(scp):
                raised = False
                try:
                    run_session.write_turn_state(scp, 3, 10, "model-x", 0, None)
                except file_lock.LockUnavailable:
                    raised = True
                check("R2 runner turn-state does NOT raise (soft-catch)", not raised)
                check("R2 session_control unchanged", scp.read_bytes() == sc_sent)

            # S1 — a refused STOP is escalated, never silently dropped: the writer
            # records it on House Vitals AND re-raises so the caller surfaces it.
            import orchestra_router
            import orchestra_common as _oc
            import warnings_ledger
            # Put the folder this file was given back afterwards — never unset it:
            # unset is the live /mnt/vault/orchestra/warnings (INSTRUMENTS-07).
            _warnings_dir_at_start = os.environ["HEARTH_WARNINGS_DIR"]
            os.environ["HEARTH_WARNINGS_DIR"] = str(root / "warnings")
            sroot = broot / "orch"
            sscp = sroot / "wave5" / "Memory" / "session_control.json"
            sscp.parent.mkdir(parents=True)
            sscp.write_text('{"session_id": "s1", "stop_requested": false}')
            _orig_broot = _oc.BEINGS_ROOT
            _oc.BEINGS_ROOT = sroot
            try:
                with _hold(sscp):
                    raised = False
                    try:
                        orchestra_router._request_stop_direct("wave5")
                    except file_lock.LockUnavailable:
                        raised = True
                    check("S1 refused console stop RE-RAISES (surfaced, not dropped)", raised)
                    snap = warnings_ledger.snapshot()
                    check("S1 refused stop recorded on House Vitals",
                          any(r.get("name") == "session_stop_refused" for r in snap),
                          str(snap))
            finally:
                _oc.BEINGS_ROOT = _orig_broot
                os.environ["HEARTH_WARNINGS_DIR"] = _warnings_dir_at_start
        finally:
            file_lock.locked_file = _orig_lf

        # ── C1 — central caller mapping: LockUnavailable -> 409, never 500 ───
        class _Req:
            method = "POST"

            class url:
                path = "/api/manage/beings/alice/settings"

        exc = file_lock.LockUnavailable(
            "could not acquire the lock for alice.yaml within 10s — another writer holds it")
        resp = asyncio.run(server._lock_unavailable_handler(_Req(), exc))
        check("C1 handler maps to 409 (not 500)", resp.status_code == 409,
              str(resp.status_code))
        body = json.loads(bytes(resp.body).decode())
        check("C1 truthful busy response the Steward can act on",
              body.get("error") == "busy" and "try again" in body.get("detail", "").lower(),
              str(body))
        check("C1 no raw lock detail / filename leaked to the client",
              ".yaml" not in body.get("detail", "") and "lock" not in body.get("detail", "").lower(),
              str(body))

    finally:
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} file_lock-strict check(s) failed")
        return 1
    print("PASS — all fail-closed file_lock checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
