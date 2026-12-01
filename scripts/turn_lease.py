#!/usr/bin/env python3
"""turn_lease.py — the cross-process per-being turn lease, standalone.

This is the home of the Hearth's **turn lease**: a cross-process generalization
of server.py's per-agent asyncio lock, so the invariant "one active request per
agent" (AGENTS.md §2 rule #5) holds across the Lounge, Telegram, Sessions, Hands
AND the Conductor. It is an OS advisory lock (fcntl.flock) on a per-being file,
so a crashed holder is released by the kernel and can never deadlock a being.

It was extracted from orchestra_common (which now re-exports these names
unchanged, so the Lounge / Sessions / proxy / Conductor keep calling
oc.turn_lease / oc.lease_busy / oc.LeaseBusy exactly as before). The point of the
extraction is a dependency-light seam: a small, stdlib-only CLI such as
being_lifecycle.py can take the SAME lease — the SAME file, the SAME flock — to
guard a destructive mutation against a mid-turn being, WITHOUT importing the
whole Orchestra foundation.

Safety floor (AGENTS.md §2): the only thing this module writes is a best-effort
holder hint (holder label, pid, timestamp) into the lock file — never a raw
agent/block id, secret, or transcript text. The flock itself is the source of
truth; the sidecar is for status display only.

A free flock is not proof the being is idle (OCT-02). The kernel releases it
when its holder dies, but a Letta run outlives the Hearth process that started
it. So after winning the flock, turn_lease also asks the turn store whether the
being has an UNRESOLVED turn — dispatched, its run never seen to end — and
refuses with LeaseUnresolved if so. That one seam covers every surface that
takes the lease. Only the reconciler, which settles such turns from Letta's
run evidence, passes allow_unresolved=True.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

# Canonical lease directory — the single source of truth for the lease file
# location (orchestra_common imports LEASES_DIR from here so there is exactly one
# definition, and every lease-taker derives the same path).
LEASES_DIR = Path("/mnt/vault/orchestra/leases")

# How long a blocking acquire waits for a busy lease before giving up. The
# day-runner uses blocking=True so a momentary human turn doesn't make it drop a
# movement; request-serving surfaces use blocking=False for a fast refusal.
LEASE_WAIT_TIMEOUT_S = 90.0

# Mirrors orchestra_common.safe_being_name: the lease filename is derived from a
# bare being name only (no '..', no separators). Both validators must agree on
# the filename — but since EVERY lease-taker now derives the path through this
# module (orchestra_common re-exports turn_lease/lease_busy/_lease_path), the
# lease file can never drift even if the two regexes ever diverged.
_BEING_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _safe_being_name(being: str) -> str:
    name = (being or "").strip()
    if not name or ".." in name or "/" in name or not _BEING_NAME_RE.match(name):
        raise ValueError(f"invalid being name: {being!r}")
    return name


# The Hearth's turn store (scripts/turn_store.py) — the same env override and
# default server.py and probe_lifecycle use, read at call time.
TURN_STORE_DEFAULT = Path("/mnt/vault/services/hearth-state/turns.sqlite3")


def turn_store_path() -> Path:
    raw = os.environ.get("HEARTH_TURN_STORE", "").strip()
    return Path(raw) if raw else TURN_STORE_DEFAULT


class LeaseBusy(Exception):
    """Raised when the per-being turn lease is held by another surface."""


class LeaseUnresolved(LeaseBusy):
    """The flock was free, but the being has a turn whose Letta run nobody has
    seen end — its Hearth owner died or lost the stream mid-run. Starting new
    work now could overlap that run. A LeaseBusy subclass, so every existing
    `except LeaseBusy` refuses safely; the converse door answers it with its
    own `turn_unresolved` 409 and wakes the reconciler."""

    def __init__(self, being: str, count: int):
        self.being = being
        self.count = count
        super().__init__(
            f"{being} is busy — the house is checking {count} interrupted "
            "operation(s); nothing new was started")


def unresolved_turns(being: str) -> int:
    """How many of `being`'s turns are unresolved in the turn store (read-only).
    0 when no store exists yet. Raises turn_store.TurnStoreUnreadable when the
    store cannot be read — never reports 0 for "could not look"."""
    from turn_store import unresolved_count   # stdlib-only sibling module
    return unresolved_count(turn_store_path(), _safe_being_name(being))


class LeaseHandle:
    """What `turn_lease` yields: the held descriptor and its path. Callers that
    only need the lease ignore it (`with turn_lease(...):`). A holder that must
    run a subprocess which would otherwise take this same lease (move-in's equip
    step) passes `fd` down with `pass_fds`, and the child enters
    `inherited_turn_lease` on it. Valid only inside the `with` block."""
    __slots__ = ("fd", "path")

    def __init__(self, fd: int, path: Path):
        self.fd = fd
        self.path = path


def _lease_path(being: str) -> Path:
    return LEASES_DIR / f"{_safe_being_name(being)}.lease"


@contextmanager
def turn_lease(being: str, holder: str, *, blocking: bool = False,
               timeout_s: float = LEASE_WAIT_TIMEOUT_S,
               poll_s: float = 0.5,
               allow_unresolved: bool = False) -> Iterator[LeaseHandle]:
    """Hold the per-being turn lease for the body of the `with` block.

    This is the cross-process form of server.py's per-agent asyncio lock. It is
    held ONLY around an active streaming turn (or, now, around a destructive
    lifecycle mutation), by whichever surface is running that turn (Lounge /
    Telegram / Sessions / Hands / Conductor / being_lifecycle). Because it is an
    OS advisory lock (fcntl.flock) on a file descriptor, the kernel releases it
    automatically if the holder process dies — so a crash can never deadlock a
    being.

      blocking=False (default): raise LeaseBusy immediately if held — the
        request-serving surfaces (Lounge) want a fast 409, never a hang.
      blocking=True: wait up to timeout_s, polling — the day-runner uses this so
        a momentary human turn doesn't make it drop a movement.

    Winning the flock is not enough (OCT-02): if the turn store records an
    unresolved turn for this being — dispatched, its Letta run never seen to
    end — the lease is refused with LeaseUnresolved (a LeaseBusy), after
    releasing the flock. A blocking caller keeps polling until its deadline,
    never holding the flock between polls, so the reconciler can get in and
    settle the turn. allow_unresolved=True skips the check: the reconciler
    only. An unreadable store raises turn_store.TurnStoreUnreadable (flock
    released): it cannot be proven that nothing is still running.

    `holder` is recorded in a best-effort sidecar for status display only; the
    flock itself is the source of truth. Yields a LeaseHandle (see there).
    """
    being = _safe_being_name(being)
    LEASES_DIR.mkdir(parents=True, exist_ok=True)
    path = _lease_path(being)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o664)
    acquired = False
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                if not blocking or time.monotonic() >= deadline:
                    raise LeaseBusy(f"turn lease busy for {being}")
                time.sleep(poll_s)
                continue
            # The flock is ours; the lease is ours only if no turn of this being
            # is still unresolved upstream. Any failure to establish that lets
            # the flock go before propagating.
            try:
                pending = 0 if allow_unresolved else unresolved_turns(being)
            except BaseException:
                fcntl.flock(fd, fcntl.LOCK_UN)
                raise
            if not pending:
                acquired = True
                break
            fcntl.flock(fd, fcntl.LOCK_UN)
            if not blocking or time.monotonic() >= deadline:
                raise LeaseUnresolved(being, pending)
            time.sleep(poll_s)
        # Best-effort holder hint (truncated; never holds anything sensitive).
        try:
            os.ftruncate(fd, 0)
            os.write(fd, json.dumps({
                "holder": holder, "pid": os.getpid(),
                "since": datetime.now(timezone.utc).isoformat(),
            }).encode("utf-8"))
            os.fsync(fd)
        except OSError:
            pass
        yield LeaseHandle(fd, path)
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


@contextmanager
def inherited_turn_lease(being: str, fd: int) -> Iterator[None]:
    """Run under a turn lease that the CALLING process holds and passed down as an
    inherited descriptor (subprocess `pass_fds`), instead of taking it anew. For a
    child the holder must run mid-lease: move-in holds the being's lease across the
    arrival and runs apply_capabilities.py inside it, where a fresh `turn_lease`
    would refuse the being as mid-turn.

    Never a skip — the descriptor has to pass four checks:
      * it is this being's lease file (same device + inode as the lease path);
      * the holder record in that file (read through the descriptor itself)
        names this process or its parent. Checked before any flock, this turns
        away a descriptor passed by a process the record does not name — e.g. a
        hand-run with a stray descriptor, which the next two checks alone could
        let ACQUIRE the lock if the holder let go in between (review 2026-09-30);
      * the lease is held (a fresh probe finds it busy);
      * flock on the descriptor succeeds — which, while the lease is held, it
        does only for the open file description that holds the lock. A fresh
        descriptor on the path gets LeaseBusy; so does a free lease.
    What this establishes on the one real path — move-in passes the descriptor
    it holds and waits on the child — is that the child runs under its parent's
    hold. It is NOT a proof that an arbitrary descriptor is the holder: the
    record is a hint the holder writes (it outlives the release), so a record
    naming this process or its parent, plus a holder letting go between the busy
    probe and the flock, would still let a non-holder descriptor take the lock.
    Pass only a descriptor you hold, and wait for the child.
    The lock is NOT released on exit: it belongs to the passer's open file
    description, and unlocking here would release it for the passer too.
    """
    being = _safe_being_name(being)
    try:
        st_fd = os.fstat(fd)
        st_path = os.stat(_lease_path(being))
    except OSError as e:
        raise LeaseBusy(f"descriptor {fd} is not a usable turn lease for {being} "
                        f"({type(e).__name__})")
    if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
        raise LeaseBusy(f"descriptor {fd} is not {being}'s turn lease")
    try:   # pread: never moves the file offset this descriptor shares with its passer
        record = json.loads(os.pread(fd, 4096, 0) or b"{}")
    except (OSError, ValueError):
        record = {}
    if not isinstance(record, dict) or \
            record.get("pid") not in (os.getpid(), os.getppid()):
        raise LeaseBusy(f"{being}'s turn lease is not held by this process or its "
                        "parent — nothing to inherit")
    if not lease_busy(being):
        raise LeaseBusy(f"{being}'s turn lease is not held — nothing to inherit")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            raise
        raise LeaseBusy(f"turn lease busy for {being} (held, but not through "
                        f"descriptor {fd})")
    yield


def lease_busy(being: str) -> bool:
    """Non-destructive probe: is the turn lease currently held by someone?"""
    being = _safe_being_name(being)
    path = _lease_path(being)
    if not path.exists():
        return False
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
