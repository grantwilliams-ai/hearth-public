#!/usr/bin/env python3
"""file_lock.py — a sibling-dotfile advisory lock around a read-modify-write.

The Hearth has a handful of small shared-state files that more than one surface
merges into — most importantly a being's session_control.json (the day-runner's
status publisher, the Sessions runner's phase merge, the four stop-writers, and
the being's own stop_session tool) and its .runtime/daybook.md (the host append
lifecycle vs the being's daybook_note tool). Each writer does a
read → merge → atomic-write. Atomic replace protects a *reader* from a torn
file, but it does NOT stop two RMW spans from interleaving: both read the old
state, both merge their own fields, and whoever writes last silently drops the
other's change (a lost stop_requested; a lost daybook line — BUG-14 / BUG-20).

This module serializes those spans with an OS advisory lock (fcntl.flock) on a
sibling dotfile — <dir>/.<name>.lock — held from BEFORE the read until AFTER the
write. The SAME lock is taken by the host helpers here AND, inline (stdlib-only,
because they run in Letta's tool sandbox), by the being-facing tool bodies; the
beings tree is bind-mounted into the Letta container at the identical path
(docker-compose.letta.yml), so the flock resolves to one host inode and
coordinates across the boundary.

Advisory flock, so a crashed holder is released by the kernel — a lock can never
deadlock a being. The wait is bounded (default 10s — the guarded span is a
microsecond read-merge-write, never a turn).

TWO failure postures, chosen per call (R2-004 / GPT-5.6 re-review, 2026-07-15):

  - **fail-open (default, strict=False)** — on a timeout, a lock-file open error,
    or an unexpected flock error, the body runs UNLOCKED rather than lose the
    write. This is the AGENTS.md §2 continuity floor: a being's own tools (their
    inline stop_session / daybook_note copies) and the host mirror of a continuity
    write (the daybook append) must never have a stop or a journal line refused
    because a lock momentarily could not be taken. Never worse than before.

  - **fail-closed (strict=True)** — on the SAME conditions, raise LockUnavailable
    WITHOUT touching the target. For host-side CONFIG writes — a being's manifest
    (being_config), the Orchestra program.json, and the host session_control
    writers — nobody's continuity depends on the write finishing inside the 10s
    bound, and silently losing a field (a dropped manifest key, a lost armed flag,
    a clobbered stop_requested) is worse than an honest, retryable refusal the
    Steward can act on. The split honors the rule's INTENT — protect a being's
    continuity, not host paperwork — not merely its letter. Callers map
    LockUnavailable to a truthful busy/conflict response (a 409), never a partial
    write and never an opaque 500.

Same-process re-entry is a programming error in BOTH modes: a nested acquire of
the SAME lock on the SAME thread would (via a fresh fd) self-contend and — before
this — self-wait the whole timeout and then run UNLOCKED, a self-deadlock bug
masquerading as a timeout. It now raises LockUnavailable IMMEDIATELY.

The lock file itself holds nothing (0-byte); it is never broadcast, and carries
no agent/block id, secret, or transcript text. This is a DIFFERENT primitive
from turn_lease.py (which guards a whole streaming turn, request-scoped, and
raises LeaseBusy on contention); this one guards a single file's RMW span.

LOCK HIERARCHY (R2-001) — the Hearth has THREE cooperating per-being locks that
NEST. They must always be acquired OUTERMOST-FIRST; nothing may take them in
reverse. Canonical order (outer -> inner):

  1. LIFECYCLE lock  — being_config.lifecycle_lock(name, root) -> this module's
     locked_file(<root>/name, strict, timeout 120s). Keyed on <root>/.<name>.lock.
     Held by every CREATOR/DESTROYER of a being's home+manifest (provisioner,
     move-in, being_lifecycle/probe_lifecycle teardown, restore-proof) across the
     WHOLE create/destroy. The outermost lock.
  2. TURN LEASE      — turn_lease.py (flock on <name>.lease, raises LeaseBusy).
     In being_lifecycle.cmd_delete it is taken INSIDE the lifecycle lock (the
     lifecycle lock is OUTER, the turn lease INNER) so a teardown both excludes a
     concurrent creator AND excludes a mid-turn. The Transporter's move-in takes
     it the same way (inside its lifecycle lock and station guard, 2026-09-30),
     because it registers the being BEFORE its last steps and must keep turns
     out until they are done; the provisioner writes its manifest last and does
     not take it.
  3. MANIFEST / session_control RMW lock — this module's locked_file on
     <root>/.<name>.yaml.lock (and the session_control sibling). The INNERMOST
     lock: a manifest write nested inside a lifecycle-lock span is a DIFFERENT
     path, so the per-path re-entry guard above does not fire. Never take the
     lifecycle lock (or the turn lease) while holding this one.

Deliberate safety property: because all three are strict-WITH-TIMEOUT (the RMW
locks raise LockUnavailable; the turn lease raises LeaseBusy), an accidental
ordering inversion degrades to an honest, retryable refusal — NOT a permanent
hang. That is designed-in defense, not luck. (being_config.lifecycle_lock points
back here for this hierarchy.)
"""

from __future__ import annotations

import errno
import fcntl
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Union

# Bounded wait for the RMW lock. The guarded span is a tiny read-merge-write, so
# contention clears in microseconds; the timeout only exists so a wedged holder
# (which the kernel would anyway release on death) can never make a writer hang.
RMW_LOCK_TIMEOUT_S = 10.0


class LockUnavailable(Exception):
    """Raised by locked_file(strict=True) — or on same-process re-entry in EITHER
    mode — when the advisory lock could not be taken (timeout, lock-file open
    failure, unexpected flock error, or a re-entrant acquire). The guarded target
    is left BYTE-UNCHANGED: a strict caller must not run its read-modify-write
    without the lock.

    Deliberately subclasses Exception directly, NOT OSError/RuntimeError, so the
    narrow `except (OSError, RuntimeError, ...)` handlers that already wrap
    manifest writes do not silently swallow it (or turn it into a 500) — it
    propagates to the callers that map it to a truthful, retryable 409."""


# Same-thread re-entry guard. flock is per-open-file-description, so a nested
# acquire from the same call stack opens a second fd and self-contends; tracking
# the held lock paths per thread lets us detect that immediately. Thread-local so
# two genuinely-different threads locking the same path still contend normally
# (that is real contention, not re-entry).
_reentry = threading.local()


def _held_paths() -> set:
    paths = getattr(_reentry, "paths", None)
    if paths is None:
        paths = set()
        _reentry.paths = paths
    return paths


def lock_path_for(target: Union[str, Path]) -> Path:
    """The sibling dotfile that guards `target`: <dir>/.<name>.lock."""
    p = Path(target)
    return p.parent / f".{p.name}.lock"


@contextmanager
def locked_file(target: Union[str, Path], *,
                timeout_s: float = RMW_LOCK_TIMEOUT_S,
                poll_s: float = 0.05,
                strict: bool = False) -> Iterator[bool]:
    """Hold an exclusive advisory lock on target's sibling dotfile for the body.

    Yields True if the lock was acquired, False if the body is running unlocked
    (the fail-open fallback on timeout or a lock-file error). Callers need not
    branch on it — the guarantee is only that the common path is serialized.

    strict=True (fail-closed): instead of yielding False, raise LockUnavailable
    on a timeout, a lock-file open failure, or an unexpected flock error — WITHOUT
    running the body, so the target is left byte-unchanged. For host-side config
    writes where silently losing a field is worse than an honest, retryable
    refusal (see the module docstring).

    Same-thread re-entry on the same target raises LockUnavailable IMMEDIATELY in
    BOTH modes — a nested acquire is a programming error, not real contention.
    """
    lock_file = lock_path_for(target)
    key = os.path.abspath(os.fspath(lock_file))
    held = _held_paths()
    if key in held:
        # A nested acquire of this same lock on this thread: before, it would
        # self-wait the full timeout and then run unlocked. Surface the bug now.
        raise LockUnavailable(
            f"re-entrant acquire of {lock_file.name} on the same thread — a nested "
            "locked_file() on one target self-deadlocks; refusing without touching "
            "the target")
    fd = None
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o664)
    except OSError as e:
        # Can't even open the lock file.
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if strict:
            raise LockUnavailable(
                f"could not open the lock file for {Path(target).name} "
                f"({type(e).__name__}) — refusing the write") from e
        yield False  # fail-open: never block a write on the lock file itself
        return

    acquired = False
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    if time.monotonic() >= deadline:
                        break  # contended past the timeout
                    time.sleep(poll_s)
                    continue
                # unexpected lock error (e.g. ENOLCK)
                if strict:
                    raise LockUnavailable(
                        f"unexpected lock error acquiring {Path(target).name} "
                        f"({type(e).__name__}) — refusing the write") from e
                break  # fail-open
        if not acquired and strict:
            raise LockUnavailable(
                f"could not acquire the lock for {Path(target).name} within "
                f"{timeout_s:g}s — another writer holds it; refusing the write")
        held.add(key)
        yield acquired
    finally:
        held.discard(key)
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass
