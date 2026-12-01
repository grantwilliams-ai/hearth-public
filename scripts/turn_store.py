"""Crash-safe application-owned idempotency records for canonical Hearth turns.

OCT-02 adds a dispatch RECEIPT per turn, so a Hearth that dies mid-turn leaves
evidence a restarted Hearth can reconcile through Letta's runs API instead of
admitting new work on top of a remote run that is still executing:

Hands plain writes also use these same tables and the same unresolved rule.
Their receipt records mutation kind, hashed fields and a check deadline, never
a generation run id. Dispatch intent is atomic with their turn row; a lost
answer or a crash in the record/send gap keeps common admission closed.

A manual compaction uses the same receipt (kind "compaction"). Its fields are
already content-free digests of the live message ids, not a message body and
not a generation run. A returned call is settled at once; a lost answer stays
unresolved until Letta's buffer proves the summary landed, or a Letta start
after abandonment shows the call cannot still be rewriting.

An unfinished Sleeptime setup uses the same receipt (kind "sleeptime"). Its
fields are kept as written, not hashed: the phase, the profile name and, once
a worker has been seen, that worker's Letta agent id and its own private
block ids. Those ids are what a later pass needs to finish a teardown and
prove the worker gone (a 404 by id), after a crash or a failed delete. While
a block is being attached to the being (Letta hands it to the worker too) the
record is in an "attach" phase and also names that one block's id, so a later
pass can tell whether the attach landed. No block value and no being content
is kept. Only sleeptime_manager settles it.

  * owner_pid      the process that claimed (then dispatched) the turn;
  * dispatched_at  stamped immediately BEFORE the generation POST — NULL means
                   nothing was ever sent upstream, so the claim is safe to drop;
  * run_id         the Letta run, from the first stream event that carries it;
  * settled_at     when the remote run was known to have ended: the owner saw
                   the run's own stop reason, or the reconciler proved the run
                   terminal. A dispatched turn with no settled_at is UNRESOLVED.

The receipt lives in its own table, never as new columns on `turns`: the server
that is running when this lands inserts into `turns` positionally with exactly
ten values, and an added column would make every one of its claims fail the
moment any newer process (a probe teardown, say) opened the shared file before
the restart. A side table is invisible to that code. A turn with no receipt row
predates OCT-02 (or was written by pre-OCT-02 code): nothing about its dispatch
is known. If it is still in progress or uncertain it is UNKNOWN DISPATCH — the
old Hearth may have died mid-prefill with Letta still running it — so it counts
as unresolved exactly like a dispatched, unsettled receipt, until positive
evidence (or the Steward's deliberate --cancel-stuck) settles it. Only a receipt
whose dispatched_at is NULL proves a claim was never sent. Old rows keep the old
stale rule for display; age never clears them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path


TERMINAL_STATES = frozenset({"completed", "failed", "uncertain"})
DEFAULT_FINAL_TEXT_RETENTION_S = 30 * 24 * 60 * 60

# A turn whose remote run may still be executing: dispatched and never seen to
# end, or an open row with no receipt at all (pre-OCT-02: unknown dispatch).
# The ONE definition of "unresolved" — TurnStore.unresolved and the lease's
# read-only unresolved_count share it.
_UNRESOLVED_FROM = (
    "FROM turns t LEFT JOIN turn_receipts r ON r.being=t.being "
    "AND r.conversation_key=t.conversation_key AND r.turn_id=t.turn_id "
    "WHERE t.state IN ('in_progress','uncertain') "
    "AND (r.turn_id IS NULL "
    "OR (r.dispatched_at IS NOT NULL AND r.settled_at IS NULL))"
)
# The same question on a store written before the receipts table existed:
# every open row is unknown dispatch.
_PRE_RECEIPT_UNRESOLVED_FROM = (
    "FROM turns t WHERE t.state IN ('in_progress','uncertain')"
)
# A turn whose remote run has ENDED but whose answer was not recovered (the
# owner saw the run's stop reason, then lost the reply — a stream error on the
# trailing usage event, a failed read-back). It never blocks admission; the
# reconciler recovers its answer for that same turn id.
_RECOVERABLE_FROM = (
    "FROM turns t JOIN turn_receipts r ON r.being=t.being "
    "AND r.conversation_key=t.conversation_key AND r.turn_id=t.turn_id "
    "WHERE t.state='uncertain' AND r.dispatched_at IS NOT NULL "
    "AND r.settled_at IS NOT NULL AND r.recovered_at IS NULL"
)
# Receipt columns added after the table's first revision (added in place).
_RECEIPT_COLUMNS = (
    ("conversation_target", "TEXT"),
    ("dispatch_hash", "TEXT"),
    ("recovered_at", "REAL"),
    ("owner_id", "TEXT"),
    ("mutation_kind", "TEXT"),
    ("mutation_hashes", "TEXT"),
    ("mutation_deadline", "REAL"),
    ("mutation_attention", "TEXT"),
    # The agent's persisted update stamp read under the lease just before the
    # send, and whether every field to be sent already matched then (1/0). NULL
    # = no pre-send image: such a write is never auto-completed.
    ("mutation_pre_updated", "REAL"),
    ("mutation_pre_matched", "INTEGER"),
    # Immutable boundary AFTER the sender lost every ability to dispatch.
    # A restart after intent but before this boundary may accept the write.
    ("mutation_abandoned_at", "REAL"),
)

# A deadline bounds automatic checking; it is NEVER evidence a write ended.
MUTATION_SETTLE_S = 120.0


def mutation_field_hash(value) -> str:
    """Canonical JSON identity, without persisting a private field's value."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


def compaction_evidence(message_ids) -> dict:
    """Content-free pre-image of the live buffer, for a compaction receipt.

    Hashes of the ordered ids and of the most recent three, plus the count.
    No id, no message text. The reconciler recomputes the same hashes.
    """
    ids = [str(i) for i in (message_ids or [])]
    return {
        "id_hashes": [mutation_field_hash(i) for i in ids],
        "recent_hashes": [mutation_field_hash(i) for i in ids[-3:]],
        "live_count": len(ids),
    }


def _hex64(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


def _valid_compaction_fields(fields) -> bool:
    if not isinstance(fields, dict) or set(fields) != {
            "id_hashes", "recent_hashes", "live_count"}:
        return False
    ids, recent = fields["id_hashes"], fields["recent_hashes"]
    count = fields["live_count"]
    if (not isinstance(ids, list) or not isinstance(recent, list)
            or isinstance(count, bool) or not isinstance(count, int)):
        return False
    if count != len(ids) or count < 0 or len(recent) > 3:
        return False
    return all(_hex64(v) for v in ids) and all(_hex64(v) for v in recent)


_SLEEPTIME_PHASES = ("create", "fence", "attach")
_SLEEPTIME_PROFILE = re.compile(r"[a-z_]{1,32}")
_LETTA_ID = re.compile(r"[A-Za-z0-9_-]{1,96}")


def _valid_sleeptime_fields(fields) -> bool:
    """A Sleeptime setup record: phase, profile, worker id (or None) and the
    worker's private block ids. The attach phase (a block being attached to
    the being, which Letta hands to the worker too) also names that one
    block's id, and only that phase may. Ids only — never a value."""
    base = {"phase", "profile", "worker", "private_blocks"}
    if not isinstance(fields, dict) or fields.get("phase") not in _SLEEPTIME_PHASES:
        return False
    if fields["phase"] == "attach":
        attaching = fields.get("attaching")
        if set(fields) != base | {"attaching"} or not (
                isinstance(attaching, str) and _LETTA_ID.fullmatch(attaching)):
            return False
    elif set(fields) != base:
        return False
    profile, worker, blocks = (fields["profile"], fields["worker"],
                               fields["private_blocks"])
    if not isinstance(profile, str) or not _SLEEPTIME_PROFILE.fullmatch(profile):
        return False
    if worker is not None and not (isinstance(worker, str)
                                   and _LETTA_ID.fullmatch(worker)):
        return False
    return (isinstance(blocks, list) and len(blocks) <= 32
            and all(isinstance(b, str) and _LETTA_ID.fullmatch(b) for b in blocks))


def stamp_epoch(value) -> float | None:
    """An agent's update stamp (a datetime, or Letta's ISO text) as epoch
    seconds; a naive stamp is UTC. None when it is missing or unreadable."""
    from datetime import datetime, timezone
    if value is None:
        return None
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def agent_fields_match(data: dict, expected: dict) -> bool:
    """True only when EVERY field a PATCH carried is present in the agent row
    `data` with the recorded hash. Anything missing or unreadable is False, and
    so is an empty `expected` (a vacuous match proves nothing)."""
    if not expected or not isinstance(data, dict):
        return False
    for field, digest in expected.items():
        if field == "tool_ids":
            tools = data.get("tools")
            if not isinstance(tools, list):
                return False
            value = [t.get("id") if isinstance(t, dict) else getattr(t, "id", None)
                     for t in tools]
            # PATCH policy accepts a set; receipt order follows the sent body,
            # so a differently ordered answer stays conservative.
        elif field not in data:
            return False
        else:
            value = data[field]
        if mutation_field_hash(value) != digest:
            return False
    return True


def dispatch_hash(text: str) -> str:
    """The identity of a dispatched user text: its SHA-256, never the text."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def _start_time(pid: int) -> str | None:
    """The process's start time in clock ticks since boot (/proc/<pid>/stat
    field 22), or None when no such process exists."""
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text()
    except (OSError, ValueError):
        return None
    fields = stat.rsplit(")", 1)[-1].split()   # after "(comm)", which may hold spaces
    return fields[19] if len(fields) > 19 else None


def process_identity(pid: int | None = None) -> str | None:
    """This process INSTANCE — boot id, pid and start time — so a pid reused by
    another process, or the same pid after a reboot, is never taken for it.
    None where /proc cannot tell (owner_alive then falls back to the pid)."""
    pid = os.getpid() if pid is None else int(pid)
    boot, start = _boot_id(), _start_time(pid)
    if not boot or not start:
        return None
    return f"{boot}:{pid}:{start}"


def owner_alive(owner_id: str | None, owner_pid: int | None) -> bool:
    """Is the process instance that claimed a turn still running? Conservative
    where it cannot tell: an unreadable record counts as alive."""
    if owner_id:
        try:
            boot, pid, start = owner_id.split(":")
            pid_n = int(pid)
        except ValueError:
            return True
        if boot != _boot_id():
            return False                  # a reboot since: that instance is gone
        return _start_time(pid_n) == start  # gone, or the pid now belongs to another
    if not owner_pid or owner_pid <= 0:
        return False
    try:
        os.kill(int(owner_pid), 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class TurnStoreUnreadable(RuntimeError):
    """The turn store exists but could not be read, so it cannot be proven that a
    being has no unresolved remote turn. Callers must refuse, never proceed."""


@dataclass(frozen=True)
class Claim:
    outcome: str
    state: str
    final_text: str | None = None
    safe_status: str | None = None


@dataclass(frozen=True)
class UnresolvedTurn:
    """Receipt metadata for one unresolved turn — never request or reply text.
    run_id is a raw Letta id: for the reconciler's API calls only, never logged
    or returned to a client."""
    being: str
    conversation_key: str
    turn_id: str
    state: str
    dispatched_at: float          # a legacy row: its claim time (a lower bound)
    run_id: str | None
    owner_pid: int | None
    legacy: bool = False          # no receipt at all: written by pre-OCT-02 code
    request_hash: str | None = None
    conversation_target: str | None = None   # "implicit" | a conversation id | None
    dispatch_hash: str | None = None
    mutation_kind: str | None = None
    mutation_hashes: str | None = None
    mutation_deadline: float | None = None
    mutation_attention: str | None = None
    mutation_pre_updated: float | None = None
    mutation_pre_matched: int | None = None
    mutation_abandoned_at: float | None = None


@dataclass(frozen=True)
class UndispatchedClaim:
    being: str
    conversation_key: str
    turn_id: str
    owner_pid: int | None
    owner_id: str | None = None   # the claiming process INSTANCE (process_identity)


def unresolved_count(path: Path, being: str) -> int:
    """How many of `being`'s turns are unresolved, read-only, for the turn lease.

    Never creates or migrates anything. A missing store (a fresh host) reads as
    0; a store written before the receipts table existed counts every open row
    as unknown dispatch. Any other read failure raises TurnStoreUnreadable —
    "could not look" is not "none".
    """
    path = Path(path)
    if not path.exists():
        return 0
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True,
                             timeout=15)
    except sqlite3.Error as e:
        raise TurnStoreUnreadable(
            f"turn store could not be opened ({type(e).__name__})") from None
    try:
        try:
            db.execute("PRAGMA busy_timeout=15000")
            try:
                row = db.execute(f"SELECT COUNT(*) {_UNRESOLVED_FROM} AND t.being=?",
                                 (being,)).fetchone()
            except sqlite3.OperationalError as e:
                if "no such table: turn_receipts" not in str(e):
                    raise
                row = db.execute(
                    f"SELECT COUNT(*) {_PRE_RECEIPT_UNRESOLVED_FROM} AND t.being=?",
                    (being,)).fetchone()
        except sqlite3.OperationalError as e:
            if "no such table: turns" in str(e):
                return 0
            raise TurnStoreUnreadable(
                f"turn store could not be read ({type(e).__name__})") from None
        except sqlite3.Error as e:
            raise TurnStoreUnreadable(
                f"turn store could not be read ({type(e).__name__})") from None
        return int(row[0])
    finally:
        db.close()


def _record_tables(db: sqlite3.Connection) -> tuple[bool, bool]:
    """(the store has a `turns` table, it has a `turn_receipts` table) — the
    store's shape, for the two functions below that work on it WITHOUT opening
    a TurnStore.

    The Hearth writes three shapes: no tables yet (a new, empty file), `turns`
    alone (written before the receipts table existed), and both. Receipts with
    NO turns table is none of them — an incomplete restore or a damaged file —
    and its surviving receipts must never read as "no records". That shape
    raises TurnStoreUnreadable instead of answering.
    """
    names = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('turns','turn_receipts')")}
    has_turns, has_receipts = "turns" in names, "turn_receipts" in names
    if has_receipts and not has_turns:
        raise TurnStoreUnreadable(
            "turn store is incomplete (receipts, but no turns table)")
    return has_turns, has_receipts


def record_counts(path: Path) -> dict[str, int]:
    """{name: how many turn records the store holds for it} — STRICTLY read-only,
    for a lifecycle dry run and the residue report.

    Opening a TurnStore creates the file, migrates it, restricts its folder and
    deletes expired rows; none of that may happen for a look. So the file is
    opened mode=ro: nothing is created, written, cleaned up or recovered. A
    name's count is its rows in `turns` plus any receipts whose turn row is
    gone (purge_being removes both, and reports this same number). A missing
    store, or one with no tables yet, reads as {}; a store written before the
    receipts table existed counts its turn rows. Anything else raises
    TurnStoreUnreadable — a file that cannot be read, and a store holding
    receipts but no turns table (_record_tables): "could not look" is not
    "none". Names and integers only: never a turn id, a conversation key or any
    text.
    """
    path = Path(path)
    if not path.exists():
        return {}
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                             timeout=15)
    except sqlite3.Error as e:
        raise TurnStoreUnreadable(
            f"turn store could not be opened ({type(e).__name__})") from None
    counts: dict[str, int] = {}
    try:
        try:
            db.execute("PRAGMA busy_timeout=15000")
            has_turns, has_receipts = _record_tables(db)
            rows: list = []
            if has_turns:
                rows = db.execute(
                    "SELECT being, COUNT(*) FROM turns GROUP BY being").fetchall()
            if has_receipts:
                rows += db.execute(
                    "SELECT r.being, COUNT(*) FROM turn_receipts r "
                    "WHERE NOT EXISTS (SELECT 1 FROM turns t WHERE t.being=r.being "
                    "AND t.conversation_key=r.conversation_key "
                    "AND t.turn_id=r.turn_id) GROUP BY r.being").fetchall()
        except sqlite3.Error as e:
            raise TurnStoreUnreadable(
                f"turn store could not be read ({type(e).__name__})") from None
        for being, n in rows:
            counts[str(being)] = counts.get(str(being), 0) + int(n)
        return counts
    finally:
        db.close()


def purge_being(path: Path, being: str) -> int:
    """Remove every turn record the store holds for ONE name, and nothing else —
    for a lifecycle delete (a prepared home or a probe). Returns how many.

    Deliberately not a TurnStore: opening one creates the file, migrates it and
    runs the retention sweep over EVERY name's records (cleanup: expired finished
    rows, and every receipt whose turn row is gone). A delete holds only its own
    name's lease, so it may change only that name's records — and a sweep that
    ran first would also remove some of this name's records before they were
    counted, making the reported number false. So the existing file is opened as
    it is (mode=rw: never created, never initialised, never migrated), and ONE
    transaction counts and then deletes `being`'s records.

    The count is the one record_counts gives a dry run: the name's rows in
    `turns` plus its receipts whose turn row is gone. A missing store, or one
    with no tables yet, is 0 and is left exactly as found; a store written
    before the receipts table existed loses its turn rows only. A store holding
    receipts but no turns table is refused (TurnStoreUnreadable, as the count
    refuses it): nothing is written into a store whose shape is not one the
    Hearth writes. Any failure propagates — that refusal, or the sqlite3 error
    it is — with nothing removed (closing the connection discards the open
    transaction): the caller names it and leaves the rows where they are.
    """
    path = Path(path)
    if not path.exists():
        return 0
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True,
                         timeout=15, isolation_level=None)
    try:
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        has_turns, has_receipts = _record_tables(db)
        removed = 0
        if has_turns:
            removed = int(db.execute(
                "SELECT COUNT(*) FROM turns WHERE being=?", (being,)).fetchone()[0])
            if has_receipts:
                removed += int(db.execute(
                    "SELECT COUNT(*) FROM turn_receipts r WHERE r.being=? "
                    "AND NOT EXISTS (SELECT 1 FROM turns t WHERE t.being=r.being "
                    "AND t.conversation_key=r.conversation_key "
                    "AND t.turn_id=r.turn_id)", (being,)).fetchone()[0])
                db.execute("DELETE FROM turn_receipts WHERE being=?", (being,))
            db.execute("DELETE FROM turns WHERE being=?", (being,))
        db.execute("COMMIT")
        return removed
    finally:
        db.close()


class TurnStore:
    """Small SQLite owner. No method logs or returns request text."""

    def __init__(self, path: Path, *, stale_after_s: int = 900,
                 final_text_retention_s: int = DEFAULT_FINAL_TEXT_RETENTION_S) -> None:
        self.path = Path(path)
        self.stale_after_s = max(1, int(stale_after_s))
        self.final_text_retention_s = max(1, int(final_text_retention_s))
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        self._initialize()
        self.cleanup(terminal_before=time.time() - self.final_text_retention_s)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def begin_mutation(self, being: str, *, kind: str, fields: dict,
                       pre_updated_at: float | None = None,
                       pre_matched: bool | None = None) -> tuple:
        """Under the held lease, atomically record dispatch INTENT before sending.

        The record/transport gap is ambiguous after a crash, just like a lost
        answer. No generation run or request content is invented or retained.
        Call synchronously at the final await-free dispatch boundary: cancelling
        a queued waiter must not leave a background record writer behind.

        pre_updated_at / pre_matched: the agent's persisted update stamp and
        whether every sent field already matched, read under the lease just
        before this call. Without both, nothing can later prove the write
        landed, so it is never auto-completed.
        """
        if kind == "compaction":
            if not _valid_compaction_fields(fields):
                raise ValueError("unsupported mutation")
            hashes = json.dumps(fields, sort_keys=True)
        # "sleeptime": an unfinished Sleeptime setup (sleeptime_manager.SetupHold)
        # — the worker it creates may exist with every being block; settled
        # only by sleeptime_manager from Letta's state, never by the generic
        # reconciler. Its fields are kept as written (ids, never a value).
        elif kind == "sleeptime":
            if not _valid_sleeptime_fields(fields):
                raise ValueError("unsupported mutation")
            hashes = json.dumps(fields, sort_keys=True)
        elif kind not in ("patch", "recompile") or not isinstance(fields, dict):
            raise ValueError("unsupported mutation")
        else:
            hashes = json.dumps({k: mutation_field_hash(v) for k, v in fields.items()},
                                sort_keys=True)
        now = time.time()
        key = (being, "mutation:" + kind, str(uuid.uuid4()))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (*key, mutation_field_hash(hashes), "in_progress",
                        "mutation_pending", None, None, now, now))
            db.execute(
                "INSERT INTO turn_receipts (being,conversation_key,turn_id,"
                "owner_pid,owner_id,dispatched_at,created_at,mutation_kind,"
                "mutation_hashes,mutation_deadline,mutation_pre_updated,"
                "mutation_pre_matched) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (*key, os.getpid(), process_identity(), now, now, kind, hashes,
                 now + MUTATION_SETTLE_S,
                 None if pre_updated_at is None or pre_matched is None
                 else float(pre_updated_at),
                 None if pre_updated_at is None or pre_matched is None
                 else int(bool(pre_matched))))
            db.execute("COMMIT")
        return key

    def abandon_mutation(self, being: str, conversation_key: str, turn_id: str) -> bool:
        """Stamp once, only AFTER the transport ended; never infer from intent."""
        with self._connect() as db:
            return db.execute(
                "UPDATE turn_receipts SET mutation_abandoned_at=? "
                "WHERE being=? AND conversation_key=? AND turn_id=? "
                "AND mutation_kind IS NOT NULL AND settled_at IS NULL "
                "AND mutation_abandoned_at IS NULL",
                (time.time(), being, conversation_key, turn_id)).rowcount == 1

    def abandon_orphaned_mutations(self, being: str | None = None) -> int:
        """Startup/recovery: dead senders cannot dispatch; stamp NOW, not death
        or intent time. Keep live/unknown owners and existing stamps unchanged.
        With `being`, only that being's receipts are looked at — a pass that
        holds one being's lease writes no other being's rows; the house-wide
        sweep (no name) is for startup."""
        sql = ("SELECT being,conversation_key,turn_id,owner_id,owner_pid "
               "FROM turn_receipts WHERE mutation_kind IS NOT NULL "
               "AND settled_at IS NULL AND mutation_abandoned_at IS NULL")
        args: tuple = ()
        if being is not None:
            sql += " AND being=?"
            args = (being,)
        with self._connect() as db:
            rows = db.execute(sql, args).fetchall()
        count = 0
        for row in rows:
            if not owner_alive(row["owner_id"], row["owner_pid"]):
                count += self.abandon_mutation(row["being"], row["conversation_key"],
                                               row["turn_id"])
        return count

    def settle_mutation(self, being: str, conversation_key: str, turn_id: str,
                        *, completed: bool, unknown: bool = False) -> bool:
        """A normal answer, proven non-connection, or verified state settles it."""
        if not conversation_key.startswith("mutation:"):
            raise ValueError("mutation receipt required")
        return self.resolve(being, conversation_key, turn_id,
                            state="uncertain" if unknown else
                            ("completed" if completed else "failed"),
                            safe_status="mutation_uncertain" if unknown else
                            ("mutation_completed" if completed else "mutation_not_applied"))

    def mutation_needs_attention(self, row, reason: str) -> None:
        """Keep admission closed; expose a content-free, bounded-check outcome."""
        if reason not in ("unproven", "unreachable"):
            raise ValueError("unsupported mutation attention reason")
        with self._connect() as db:
            db.execute("UPDATE turn_receipts SET mutation_attention=? "
                       "WHERE being=? AND conversation_key=? AND turn_id=? "
                       "AND mutation_kind IS NOT NULL AND settled_at IS NULL",
                       (reason, row.being, row.conversation_key, row.turn_id))

    def _initialize(self) -> None:
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS turns (
                    being TEXT NOT NULL,
                    conversation_key TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL,
                    state TEXT NOT NULL,
                    safe_status TEXT NOT NULL,
                    message_ids TEXT,
                    final_text TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (being, conversation_key, turn_id)
                )
            """)
            # OCT-02 receipts: additive, a separate table (see the module doc).
            db.execute("""
                CREATE TABLE IF NOT EXISTS turn_receipts (
                    being TEXT NOT NULL,
                    conversation_key TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    owner_pid INTEGER,
                    dispatched_at REAL,
                    run_id TEXT,
                    settled_at REAL,
                    created_at REAL NOT NULL,
                    conversation_target TEXT,
                    dispatch_hash TEXT,
                    recovered_at REAL,
                    owner_id TEXT,
                    PRIMARY KEY (being, conversation_key, turn_id)
                )
            """)
            # The receipts table is OCT-02's own (never the shared ten-column
            # `turns`): a column added in a later revision is added in place.
            # Two openers of a store that still lacks a column (a new store, or
            # the first opens after an upgrade) both saw it missing and both
            # added it; the second failed with "duplicate column name" and its
            # turn with it. Only when something is missing: take the write
            # lock, look again under it, add what is still missing. A store
            # that is up to date is opened without the lock, as before.
            def _missing() -> list:
                have = {r[1] for r in db.execute("PRAGMA table_info(turn_receipts)")}
                return [(c, d) for c, d in _RECEIPT_COLUMNS if c not in have]

            if _missing():
                db.execute("BEGIN IMMEDIATE")
                for column, decl in _missing():
                    db.execute(f"ALTER TABLE turn_receipts ADD COLUMN {column} {decl}")
                db.execute("COMMIT")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _awaits_reconciliation(db: sqlite3.Connection, being: str,
                               conversation_key: str, turn_id: str) -> bool:
        """True while a dispatched turn's remote run has not been seen to end.
        Such a turn is the reconciler's to settle from run evidence; its age is
        not evidence (a slow local prefill outlives any stale cutoff)."""
        receipt = db.execute(
            "SELECT dispatched_at, settled_at FROM turn_receipts "
            "WHERE being=? AND conversation_key=? AND turn_id=?",
            (being, conversation_key, turn_id),
        ).fetchone()
        return (receipt is not None and receipt["dispatched_at"] is not None
                and receipt["settled_at"] is None)

    def _is_stale(self, db: sqlite3.Connection, row: sqlite3.Row, now: float) -> bool:
        return (row["state"] == "in_progress"
                and now - row["updated_at"] >= self.stale_after_s
                and not self._awaits_reconciliation(
                    db, row["being"], row["conversation_key"], row["turn_id"]))

    def claim(self, being: str, conversation_key: str, turn_id: str,
              request_hash: str) -> Claim:
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM turns WHERE being=? AND conversation_key=? AND turn_id=?",
                (being, conversation_key, turn_id),
            ).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (being, conversation_key, turn_id, request_hash, "in_progress",
                     "turn_in_progress", None, None, now, now),
                )
                # The receipt starts undispatched: until mark_dispatched stamps
                # it, nothing about this turn has been sent anywhere. REPLACE
                # clears a stray receipt whose turns row no longer exists.
                db.execute(
                    "INSERT OR REPLACE INTO turn_receipts (being, conversation_key, "
                    "turn_id, owner_pid, dispatched_at, run_id, settled_at, created_at, "
                    "owner_id) VALUES (?,?,?,?,NULL,NULL,NULL,?,?)",
                    (being, conversation_key, turn_id, os.getpid(), now,
                     process_identity()),
                )
                db.execute("COMMIT")
                return Claim("claimed", "in_progress", safe_status="turn_in_progress")
            if row["request_hash"] != request_hash:
                db.execute("COMMIT")
                return Claim("conflict", row["state"], safe_status="turn_id_conflict")
            state = row["state"]
            if self._is_stale(db, row, now):
                state = "uncertain"
                db.execute(
                    "UPDATE turns SET state='uncertain', safe_status='turn_uncertain', "
                    "updated_at=? WHERE being=? AND conversation_key=? AND turn_id=?",
                    (now, being, conversation_key, turn_id),
                )
            db.execute("COMMIT")
            outcome = "completed" if state == "completed" else "existing"
            return Claim(outcome, state, row["final_text"],
                         "completed" if state == "completed" else
                         ("turn_in_progress" if state == "in_progress" else
                          ("turn_failed" if state == "failed" else "turn_uncertain")))

    def mark_dispatched(self, being: str, conversation_key: str, turn_id: str, *,
                        owner_pid: int, conversation_target: str | None = None,
                        dispatch_hash: str | None = None) -> None:
        """Stamp the receipt immediately BEFORE the generation POST.

        conversation_target: where the turn goes — "implicit" (the agent's own
        conversation) or the Letta conversation id of a profile thread. With
        dispatch_hash (dispatch_hash() of exactly the user text sent) it is the
        turn's IDENTITY: recovery adopts an unrecorded run only when that run is
        in this conversation and carries this text — never for being nearby.

        Raises (and the caller must then NOT dispatch) unless this exact turn is
        claimed, still in progress, and not already stamped: a turn is sent at
        most once, and only under a durable record that it may have been.
        """
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                "UPDATE turn_receipts SET dispatched_at=?, owner_pid=?, owner_id=?, "
                "conversation_target=?, dispatch_hash=? "
                "WHERE being=? AND conversation_key=? AND turn_id=? "
                "AND dispatched_at IS NULL AND EXISTS (SELECT 1 FROM turns t "
                "WHERE t.being=turn_receipts.being "
                "AND t.conversation_key=turn_receipts.conversation_key "
                "AND t.turn_id=turn_receipts.turn_id AND t.state='in_progress')",
                (now, int(owner_pid), process_identity(int(owner_pid)),
                 conversation_target, dispatch_hash, being, conversation_key, turn_id),
            )
            db.execute("COMMIT")
            if cur.rowcount != 1:
                raise RuntimeError("turn record was not claimable for dispatch")

    @staticmethod
    def _run_id_held_elsewhere(db, run_id: str | None, being: str,
                               conversation_key: str, turn_id: str) -> bool:
        """Inside a write transaction: is this Letta run already the recorded run
        of ANOTHER turn? A run is the result of one turn at most (Codex round 2,
        finding 4); BEGIN IMMEDIATE serialises writers, so two concurrent passes
        can never both assign it."""
        if not run_id:
            return False
        return db.execute(
            "SELECT 1 FROM turn_receipts WHERE run_id=? AND NOT (being=? AND "
            "conversation_key=? AND turn_id=?) LIMIT 1",
            (str(run_id), being, conversation_key, turn_id)).fetchone() is not None

    def record_run_id(self, being: str, conversation_key: str, turn_id: str,
                      run_id: str) -> bool:
        """Record the Letta run behind a dispatched turn. First one wins; a run
        another turn already holds is refused."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._run_id_held_elsewhere(db, run_id, being, conversation_key,
                                           turn_id):
                db.execute("COMMIT")
                return False
            cur = db.execute(
                "UPDATE turn_receipts SET run_id=? WHERE being=? AND conversation_key=? "
                "AND turn_id=? AND run_id IS NULL AND dispatched_at IS NOT NULL",
                (str(run_id), being, conversation_key, turn_id),
            )
            db.execute("COMMIT")
            return cur.rowcount == 1

    def finish(self, being: str, conversation_key: str, turn_id: str, *,
               state: str, safe_status: str, message_ids: list[str] | None = None,
               final_text: str | None = None, never_reached: bool = False,
               run_ended: bool = False, refused: bool = False) -> None:
        """The live owner's terminal write.

        run_ended: the owner saw the run's own stop reason, so nothing more runs
        upstream for this turn. A completed turn is always settled. A dispatched
        turn finished without that evidence (the stream broke) stays UNRESOLVED
        for the reconciler: its remote run may still be executing.
        never_reached (OCT-01): the POST provably never reached Letta, so the
        turn is failed and no run exists — its receipt is settled as well.
        refused (OCT-02 ruling H1): Letta answered the POST with a refusal (a 4xx
        other than 408/429) before any stream event, so no run of ours exists —
        failed and settled, with the same owner-scoped proof as never_reached.
        """
        if state not in TERMINAL_STATES:
            raise ValueError("terminal turn state required")
        proof = never_reached or refused
        if proof and state != "failed":
            raise ValueError("never_reached/refused can only finish a turn as failed")
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # A stale record is never replayable, but its original owner may still
            # prove completion through persisted read-back after a long turn, or
            # prove that no run of ours exists (never_reached, OCT-01: the POST
            # never reached Letta; refused, H1: Letta declined it), so a status
            # poll that aged the row to uncertain cannot strand it there.
            active_states = "('in_progress','uncertain')" \
                if state == "completed" or proof else "('in_progress')"
            cur = db.execute(
                "UPDATE turns SET state=?, safe_status=?, message_ids=?, final_text=?, "
                "updated_at=? WHERE being=? AND conversation_key=? AND turn_id=? "
                f"AND state IN {active_states}",
                (state, safe_status, json.dumps(message_ids or []), final_text, now,
                 being, conversation_key, turn_id),
            )
            if cur.rowcount == 1 and (state == "completed" or run_ended or proof):
                db.execute(
                    "UPDATE turn_receipts SET settled_at=? WHERE being=? "
                    "AND conversation_key=? AND turn_id=? AND settled_at IS NULL",
                    (now, being, conversation_key, turn_id),
                )
            if cur.rowcount == 1 and state in ("completed", "failed"):
                # The result is concluded: the answer is recorded, or there is
                # none. An `uncertain` finish leaves it for the reconciler.
                db.execute(
                    "UPDATE turn_receipts SET recovered_at=? WHERE being=? "
                    "AND conversation_key=? AND turn_id=? AND recovered_at IS NULL",
                    (now, being, conversation_key, turn_id),
                )
            db.execute("COMMIT")
            if cur.rowcount != 1:
                raise RuntimeError("turn record was not active")

    def resolve(self, being: str, conversation_key: str, turn_id: str, *,
                state: str, safe_status: str, message_ids: list[str] | None = None,
                final_text: str | None = None, run_id: str | None = None,
                recovered: bool = True) -> bool:
        """The reconciler's (or the Steward's) terminal write, from evidence.

        Only an UNRESOLVED turn — dispatched with its run never seen to end, or
        a legacy open row of unknown dispatch — is touched, in one transaction
        with the receipt's settlement, so two passes can never both resolve it.
        A legacy row gains a settled receipt (its claim time standing in for the
        unknown dispatch time). Returns False when there was nothing to resolve,
        or when `run_id` is already another turn's run (nothing is written).
        recovered=False (Codex round 3, finding 4): the run ENDED but its answer
        could not be read to a verified end — settle the remote end (the being is
        free) and leave the answer RECOVERABLE, the run id retained, for a later
        pass.
        """
        if state not in TERMINAL_STATES:
            raise ValueError("terminal turn state required")
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                f"SELECT t.created_at {_UNRESOLVED_FROM} AND t.being=? "
                "AND t.conversation_key=? AND t.turn_id=?",
                (being, conversation_key, turn_id),
            ).fetchone()
            if row is None or self._run_id_held_elsewhere(
                    db, run_id, being, conversation_key, turn_id):
                db.execute("COMMIT")
                return False
            db.execute(
                "UPDATE turns SET state=?, safe_status=?, message_ids=?, final_text=?, "
                "updated_at=? WHERE being=? AND conversation_key=? AND turn_id=?",
                (state, safe_status, json.dumps(message_ids or []), final_text, now,
                 being, conversation_key, turn_id),
            )
            db.execute(
                "INSERT INTO turn_receipts (being, conversation_key, turn_id, "
                "owner_pid, dispatched_at, run_id, settled_at, created_at, "
                "recovered_at) VALUES (?,?,?,NULL,?,?,?,?,?) "
                "ON CONFLICT(being, conversation_key, turn_id) DO UPDATE SET "
                "settled_at=excluded.settled_at, "
                "recovered_at=excluded.recovered_at, "
                "run_id=COALESCE(turn_receipts.run_id, excluded.run_id)",
                (being, conversation_key, turn_id, float(row["created_at"]), run_id,
                 now, now, now if recovered else None),
            )
            db.execute("COMMIT")
            return True

    def unresolved(self, being: str | None = None) -> list[UnresolvedTurn]:
        """Turns whose remote work may still be executing: dispatched and never
        seen to end, plus legacy open rows of unknown dispatch."""
        sql = (f"SELECT t.being, t.conversation_key, t.turn_id, t.state, "
               f"t.created_at, t.request_hash, r.turn_id AS receipt, "
               f"r.dispatched_at, r.run_id, r.owner_pid, r.conversation_target, "
               f"r.dispatch_hash, r.mutation_kind, r.mutation_hashes, "
               f"r.mutation_deadline, r.mutation_attention, "
               f"r.mutation_pre_updated, r.mutation_pre_matched, "
               f"r.mutation_abandoned_at {_UNRESOLVED_FROM}")
        args: tuple = ()
        if being is not None:
            sql += " AND t.being=?"
            args = (being,)
        with self._connect() as db:
            rows = db.execute(sql + " ORDER BY t.created_at", args).fetchall()
        out: list[UnresolvedTurn] = []
        for r in rows:
            legacy = r["receipt"] is None
            out.append(UnresolvedTurn(
                r["being"], r["conversation_key"], r["turn_id"], r["state"],
                float(r["created_at"] if legacy else r["dispatched_at"]),
                r["run_id"], r["owner_pid"], legacy=legacy,
                request_hash=r["request_hash"],
                conversation_target=r["conversation_target"],
                dispatch_hash=r["dispatch_hash"],
                mutation_kind=r["mutation_kind"],
                mutation_hashes=r["mutation_hashes"],
                mutation_deadline=r["mutation_deadline"],
                mutation_attention=r["mutation_attention"],
                mutation_pre_updated=r["mutation_pre_updated"],
                mutation_pre_matched=r["mutation_pre_matched"],
                mutation_abandoned_at=r["mutation_abandoned_at"]))
        return out

    def recoverable(self, being: str | None = None) -> list[UnresolvedTurn]:
        """Turns whose remote run ENDED but whose answer was not recovered.
        They never block admission; the reconciler recovers the answer."""
        sql = (f"SELECT t.being, t.conversation_key, t.turn_id, t.state, "
               f"t.request_hash, r.dispatched_at, r.run_id, r.owner_pid, "
               f"r.conversation_target, r.dispatch_hash {_RECOVERABLE_FROM}")
        args: tuple = ()
        if being is not None:
            sql += " AND t.being=?"
            args = (being,)
        with self._connect() as db:
            rows = db.execute(sql + " ORDER BY r.dispatched_at", args).fetchall()
        return [UnresolvedTurn(
            r["being"], r["conversation_key"], r["turn_id"], r["state"],
            float(r["dispatched_at"]), r["run_id"], r["owner_pid"],
            request_hash=r["request_hash"],
            conversation_target=r["conversation_target"],
            dispatch_hash=r["dispatch_hash"]) for r in rows]

    def recover(self, being: str, conversation_key: str, turn_id: str, *,
                state: str, safe_status: str, message_ids: list[str] | None = None,
                final_text: str | None = None, run_id: str | None = None) -> bool:
        """Record the recovered result of an ended-but-unrecovered turn, from
        Letta run evidence. Conditional (one transaction), so two passes never
        both write it; returns False when there was nothing to recover, or when
        `run_id` is already another turn's run (nothing is written)."""
        if state not in TERMINAL_STATES:
            raise ValueError("terminal turn state required")
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                f"SELECT t.turn_id {_RECOVERABLE_FROM} AND t.being=? "
                "AND t.conversation_key=? AND t.turn_id=?",
                (being, conversation_key, turn_id),
            ).fetchone()
            if row is None or self._run_id_held_elsewhere(
                    db, run_id, being, conversation_key, turn_id):
                db.execute("COMMIT")
                return False
            db.execute(
                "UPDATE turns SET state=?, safe_status=?, message_ids=?, final_text=?, "
                "updated_at=? WHERE being=? AND conversation_key=? AND turn_id=?",
                (state, safe_status, json.dumps(message_ids or []), final_text, now,
                 being, conversation_key, turn_id),
            )
            db.execute(
                "UPDATE turn_receipts SET recovered_at=?, run_id=COALESCE(run_id, ?) "
                "WHERE being=? AND conversation_key=? AND turn_id=?",
                (now, run_id, being, conversation_key, turn_id),
            )
            db.execute("COMMIT")
            return True

    def unresolved_counts(self) -> dict[str, int]:
        """{being name: unresolved turn count} — names and integers only."""
        with self._connect() as db:
            rows = db.execute(
                f"SELECT t.being AS being, COUNT(*) AS n {_UNRESOLVED_FROM} "
                "GROUP BY t.being").fetchall()
        return {r["being"]: int(r["n"]) for r in rows}

    def known_run_ids(self, being: str) -> set[str]:
        """Every run id recorded for this being's turns (the reconciler excludes
        them when it has to find an unrecorded run by time)."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT run_id FROM turn_receipts WHERE being=? AND run_id IS NOT NULL",
                (being,)).fetchall()
        return {r["run_id"] for r in rows}

    def undispatched_claims(self) -> list[UndispatchedClaim]:
        """Open claims whose receipt proves nothing was ever sent upstream."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT t.being, t.conversation_key, t.turn_id, r.owner_pid, "
                "r.owner_id FROM turns t JOIN turn_receipts r ON r.being=t.being "
                "AND r.conversation_key=t.conversation_key AND r.turn_id=t.turn_id "
                "WHERE t.state IN ('in_progress','uncertain') "
                "AND r.dispatched_at IS NULL").fetchall()
        return [UndispatchedClaim(r["being"], r["conversation_key"], r["turn_id"],
                                  r["owner_pid"], r["owner_id"]) for r in rows]

    def drop_undispatched(self, being: str, conversation_key: str,
                          turn_id: str) -> bool:
        """Drop a claim whose receipt proves it was never dispatched — e.g. one
        whose owner process died before sending. The turn id becomes claimable
        again. A dispatched or receipt-less turn is never dropped."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                "DELETE FROM turns WHERE being=? AND conversation_key=? AND turn_id=? "
                "AND state IN ('in_progress','uncertain') AND EXISTS (SELECT 1 FROM "
                "turn_receipts r WHERE r.being=turns.being "
                "AND r.conversation_key=turns.conversation_key "
                "AND r.turn_id=turns.turn_id AND r.dispatched_at IS NULL)",
                (being, conversation_key, turn_id),
            )
            if cur.rowcount == 1:
                db.execute(
                    "DELETE FROM turn_receipts WHERE being=? AND conversation_key=? "
                    "AND turn_id=?", (being, conversation_key, turn_id))
            db.execute("COMMIT")
            return cur.rowcount == 1

    def release(self, being: str, conversation_key: str, turn_id: str) -> bool:
        """Drop the claim for a turn that was never dispatched to the model.

        A refusal that sends NOTHING upstream — the being is mid-turn, an
        autonomous day holds the lease, the lease is unprovable, parking an
        oversized document failed — is transient. Recording it terminal burns
        the turn_id forever, so a client that retries the same turn (the
        Telegram bridge does, by contract) can never succeed. Only an
        `in_progress` row is dropped, so a terminal result can never be erased,
        and only one whose receipt PROVES it was never dispatched (OCT-02) — a
        dispatched turn, or a legacy row of unknown dispatch, is never dropped.
        """
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                "DELETE FROM turns WHERE being=? AND conversation_key=? AND turn_id=? "
                "AND state='in_progress' AND EXISTS (SELECT 1 FROM turn_receipts r "
                "WHERE r.being=turns.being AND r.conversation_key=turns.conversation_key "
                "AND r.turn_id=turns.turn_id AND r.dispatched_at IS NULL)",
                (being, conversation_key, turn_id),
            )
            if cur.rowcount == 1:
                db.execute(
                    "DELETE FROM turn_receipts WHERE being=? AND conversation_key=? "
                    "AND turn_id=?", (being, conversation_key, turn_id))
            db.execute("COMMIT")
            return cur.rowcount == 1

    def status(self, being: str, conversation_key: str, turn_id: str) -> dict | None:
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM turns WHERE being=? AND conversation_key=? AND turn_id=?",
                (being, conversation_key, turn_id),
            ).fetchone()
            if row is None:
                db.execute("COMMIT")
                return None
            state = row["state"]
            status = row["safe_status"]
            if self._is_stale(db, row, now):
                state, status = "uncertain", "turn_uncertain"
                db.execute(
                    "UPDATE turns SET state=?, safe_status=?, updated_at=? "
                    "WHERE being=? AND conversation_key=? AND turn_id=?",
                    (state, status, now, being, conversation_key, turn_id),
                )
            db.execute("COMMIT")
        return {"state": state, "status": status,
                "final_text": row["final_text"] if state == "completed" else None}

    def status_for_turn_id(self, being: str, turn_id: str) -> dict | None:
        """Find one turn without consulting mutable conversation configuration.

        A reused UUID across two conversation keys is ambiguous and therefore never
        reconciled as success. Normal browser UUIDs identify exactly one row.
        """
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT * FROM turns WHERE being=? AND turn_id=?",
                (being, turn_id),
            ).fetchall()
            if len(rows) != 1:
                db.execute("COMMIT")
                return None
            row = rows[0]
            state = row["state"]
            status = row["safe_status"]
            if self._is_stale(db, row, now):
                state, status = "uncertain", "turn_uncertain"
                db.execute(
                    "UPDATE turns SET state=?, safe_status=?, updated_at=? "
                    "WHERE being=? AND conversation_key=? AND turn_id=?",
                    (state, status, now, being, row["conversation_key"], turn_id),
                )
            db.execute("COMMIT")
        return {"conversation_key": row["conversation_key"], "state": state,
                "status": status,
                "final_text": row["final_text"] if state == "completed" else None}

    def cleanup(self, *, terminal_before: float) -> int:
        """Delete expired completed/failed records, never reconcilable uncertainty.
        Receipts whose turn row is gone go with them."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                "DELETE FROM turns WHERE state IN ('completed','failed') "
                "AND updated_at < ?", (float(terminal_before),),
            )
            db.execute(
                "DELETE FROM turn_receipts WHERE NOT EXISTS (SELECT 1 FROM turns t "
                "WHERE t.being=turn_receipts.being "
                "AND t.conversation_key=turn_receipts.conversation_key "
                "AND t.turn_id=turn_receipts.turn_id)")
            db.execute("COMMIT")
            return cur.rowcount

    def delete_being(self, being: str) -> int:
        """Delete every idempotency record for an entity after lifecycle removal."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("DELETE FROM turns WHERE being=?", (being,))
            db.execute("DELETE FROM turn_receipts WHERE being=?", (being,))
            db.execute("COMMIT")
            return cur.rowcount


# Turns that are not converse turns carry this conversation key prefix
# ("producer:hands", "producer:session", "producer:day").
PRODUCER_KEY_PREFIX = "producer:"


def is_producer_key(conversation_key: str) -> bool:
    return (conversation_key or "").startswith(PRODUCER_KEY_PREFIX)


# Letta 0.16.8's own map from a stop reason to its run's status
# (letta/schemas/letta_stop_reason.py, StopReasonType.run_status): ONLY these
# end a run `completed`. Every other value — error, llm_api_error,
# invalid_llm_response, invalid_tool_call, no_tool_call, max_tokens_exceeded,
# context_window_overflow_in_system_prompt, insufficient_credits (failed),
# cancelled, or one this code does not know — never completes a turn, on any
# door, whatever assistant text came before it (OCT-02 post-landing, finding
# 1). The reconciler reads the same status from Letta's run record.
LETTA_COMPLETED_STOP_REASONS = frozenset({
    "end_turn", "max_steps", "tool_rule", "requires_approval"})


def stop_completes(reason) -> bool:
    """True only for a stop reason Letta records as a COMPLETED run."""
    return isinstance(reason, str) and reason in LETTA_COMPLETED_STOP_REASONS


class ProducerReceipt:
    """Durable dispatch and terminal evidence for a generation that has no Hearth
    turn id of its own — a Hands request through the proxy, a Session turn, an
    autonomous-day turn — kept in the SAME store under the SAME being key as a
    converse turn's receipt. The turn lease therefore refuses the being while
    that run's end is unknown, whichever process sent it and whether or not that
    process survives. Use it while holding the being's turn lease:

        receipt = ProducerReceipt(store, being, kind="session",
                                  conversation_target="implicit",
                                  dispatch_text=content)
        receipt.dispatched()            # immediately BEFORE the generation POST
        for event in stream:
            receipt.saw(event)          # every event, in order (pings included)
        receipt.finish()                # or finish(error=..., never_reached=...)

    A process that dies anywhere after dispatched() leaves the turn unresolved
    for the Hearth's reconciler. No reply text is ever stored for these turns:
    nobody replays them by turn id.
    """

    def __init__(self, store: TurnStore, being: str, *, kind: str,
                 conversation_target: str | None, dispatch_text: str):
        self.store = store
        self.being = being
        self.conversation_key = PRODUCER_KEY_PREFIX + kind
        self.turn_id = f"{kind}-{uuid.uuid4()}"
        self.conversation_target = conversation_target
        self.dispatch_hash = dispatch_hash(dispatch_text)
        self.run_id: str | None = None
        self.stop_seen = False
        self.stop_completed = False   # every stop seen ended a COMPLETED run
        self.error_seen = False       # the stream conveyed an error as an event
        self.events_seen = False
        self._sent = False
        # What finish() durably recorded: "released", "failed", "completed" or
        # "uncertain". None until then — and still None if that write failed.
        self.outcome: str | None = None
        claim = store.claim(being, self.conversation_key, self.turn_id,
                            self.dispatch_hash)
        if claim.outcome != "claimed":
            raise RuntimeError("producer receipt could not be claimed")

    def dispatched(self) -> None:
        """Stamp the receipt; raises (and the caller must not send) on failure."""
        self.store.mark_dispatched(
            self.being, self.conversation_key, self.turn_id, owner_pid=os.getpid(),
            conversation_target=self.conversation_target,
            dispatch_hash=self.dispatch_hash)
        self._sent = True

    def saw(self, event) -> None:
        """Note one SDK stream event: the first run id, the run's own stop and
        its value, and an error the stream conveys as an event — Letta's
        error_message, which the SDK yields rather than raises."""
        self.events_seen = True
        if self.run_id is None:
            rid = getattr(event, "run_id", None)
            if isinstance(rid, str) and rid:
                self.note_run_id(rid)
        message_type = getattr(event, "message_type", None)
        if message_type == "stop_reason":
            self.saw_stop(getattr(event, "stop_reason", None))
        elif message_type == "error_message":
            self.saw_error()

    def saw_stop(self, reason) -> None:
        """The run's own stop event, with its value as sent. Only a value Letta
        records as a COMPLETED run can complete the turn, and every stop seen
        must be one (stop_completes)."""
        completes = stop_completes(reason)
        self.stop_completed = completes and (self.stop_completed
                                             or not self.stop_seen)
        self.stop_seen = True

    def saw_error(self) -> None:
        """An error the stream conveyed as an EVENT — content-free: the fact,
        never its text."""
        self.error_seen = True

    def note_run_id(self, run_id: str) -> None:
        if self.run_id is not None:
            return
        self.run_id = run_id
        try:
            self.store.record_run_id(self.being, self.conversation_key,
                                     self.turn_id, run_id)
        except Exception:
            pass   # the reconciler can still identify the run by its text

    def failed(self, exc: BaseException, *, never_reached: bool = False,
               refused: bool = False) -> None:
        """finish() for a generation that raised. Both proofs are the CALLER's,
        from letta_dispatcher (this stdlib module never classifies an error
        itself): never_reached (OCT-01) — the POST never left; refused (H1) —
        Letta answered it with a refusal, a 4xx other than 408/429. Either
        counts only before any stream event. Anything else stays unresolved."""
        self.finish(exc, never_reached=bool(never_reached) and not self.events_seen,
                    refused=bool(refused) and not self.events_seen)

    def finish(self, error: BaseException | None = None, *,
               never_reached: bool = False, refused: bool = False) -> None:
        """Record how the generation ended. Never raises.

        * never sent (dispatched() never stamped)  -> the claim is dropped;
        * never_reached (the POST provably never left) -> failed, settled;
        * refused (Letta declined the POST before any stream event: a 4xx
          other than 408/429, so no run of ours exists) -> failed, settled;
        * the stream drained without an error AND the run's own stop event was
          seen, with a value Letta records as a COMPLETED run, AND no error
          event -> completed: the run's output ended, and the producer consumed
          its own result;
        * an error the stream conveyed as an EVENT (Letta's error_message; on
          the Hands wire, any frame the relay filter recognizes as an error),
          or a stop whose value Letta records as a failed or cancelled run
          (post-landing, finding 1) -> uncertain and UNRESOLVED: the run ended
          badly or its end is unproven, and the reconciler settles it from
          Letta's own record (failed / cancelled before any text is read);
        * a clean end WITHOUT the stop event (Codex round 2) -> uncertain and
          UNRESOLVED: a response that simply ends proves nothing about the run;
        * ANY error (an idle timeout, a break, a cancellation) -> uncertain and
          UNRESOLVED, even after a stop event (Grok G1): the reconciler confirms
          from Letta's own record that the run ended.

        `outcome` then names what was durably recorded — "released" (never
        sent: the claim dropped), "failed", "completed" or "uncertain" — so the
        producer can tell a settled turn ("released", "failed", "completed")
        from one the turn lease will refuse the being over. It stays None when
        the record could not be written: that turn is unresolved too, exactly
        as if its owner had died.
        """
        try:
            key = (self.being, self.conversation_key, self.turn_id)
            if not self._sent:
                self.store.release(*key)
                outcome = "released"
            elif never_reached:
                self.store.finish(*key, state="failed", safe_status="turn_failed",
                                  never_reached=True)
                outcome = "failed"
            elif refused:
                self.store.finish(*key, state="failed", safe_status="turn_failed",
                                  refused=True)
                outcome = "failed"
            elif (error is None and self.stop_seen and self.stop_completed
                    and not self.error_seen):
                self.store.finish(*key, state="completed", safe_status="completed")
                outcome = "completed"
            else:
                self.store.finish(*key, state="uncertain",
                                  safe_status="turn_uncertain")
                outcome = "uncertain"
            self.outcome = outcome
        except Exception:
            pass
