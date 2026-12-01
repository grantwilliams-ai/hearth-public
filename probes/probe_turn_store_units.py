#!/usr/bin/env python3
"""Synthetic durable turn-id, concurrency, stale, and cleanup checks."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

from turn_store import TurnStore  # noqa: E402

failures: list[str] = []


def check(name: str, condition: bool) -> None:
    print(f"  [{'PASS' if condition else 'FAIL'}] {name}")
    if not condition:
        failures.append(name)


def worker(path: str, gate, queue) -> None:
    store = TurnStore(Path(path), stale_after_s=60)
    gate.wait()
    queue.put(store.claim("fixture", "implicit", "turn-race", "hash-a").outcome)


def different_key_worker(path: str, turn_id: str, gate, queue) -> None:
    store = TurnStore(Path(path), stale_after_s=60)
    gate.wait()
    queue.put(store.claim("fixture", "implicit", turn_id, "hash-different").outcome)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "private" / "turns.sqlite3"
        store = TurnStore(path, stale_after_s=1)
        first = store.claim("fixture", "implicit", "turn-1", "hash-a")
        duplicate = store.claim("fixture", "implicit", "turn-1", "hash-a")
        conflict = store.claim("fixture", "implicit", "turn-1", "hash-b")
        check("first submission atomically claims in_progress",
              first.outcome == "claimed" and first.state == "in_progress")
        check("same in-progress turn does not dispatch again",
              duplicate.outcome == "existing" and duplicate.state == "in_progress")
        check("same turn ID with different text hash conflicts",
              conflict.outcome == "conflict")

        store.finish("fixture", "implicit", "turn-1", state="completed",
                     safe_status="completed", message_ids=["message-1"],
                     final_text="canonical synthetic reply")
        completed = store.claim("fixture", "implicit", "turn-1", "hash-a")
        check("completed duplicate returns the existing canonical result",
              completed.outcome == "completed"
              and completed.final_text == "canonical synthetic reply")
        try:
            primary_change_status = store.status_for_turn_id("fixture", "turn-1")
            primary_change_safe = (
                primary_change_status is not None
                and primary_change_status["conversation_key"] == "implicit"
                and primary_change_status["state"] == "completed")
        except AttributeError:
            primary_change_safe = False
        check("status reconciliation remains bound to the original conversation key",
              primary_change_safe)

        ctx = multiprocessing.get_context("fork")
        gate, queue = ctx.Event(), ctx.Queue()
        procs = [ctx.Process(target=worker, args=(str(path), gate, queue))
                 for _ in range(2)]
        for proc in procs:
            proc.start()
        gate.set()
        outcomes = [queue.get(timeout=10) for _ in procs]
        for proc in procs:
            proc.join(10)
        check("two processes sharing one turn ID produce exactly one claim",
              sorted(outcomes) == ["claimed", "existing"]
              and all(p.exitcode == 0 for p in procs))

        gate, queue = ctx.Event(), ctx.Queue()
        procs = [ctx.Process(target=different_key_worker,
                             args=(str(path), f"turn-different-{n}", gate, queue))
                 for n in range(2)]
        for proc in procs:
            proc.start()
        gate.set()
        outcomes = [queue.get(timeout=10) for _ in procs]
        for proc in procs:
            proc.join(10)
        check("two processes with different turn IDs both claim independently",
              outcomes == ["claimed", "claimed"] and all(p.exitcode == 0 for p in procs))

        store.claim("fixture", "implicit", "turn-stale", "hash-stale")
        with sqlite3.connect(path) as db:
            db.execute("UPDATE turns SET updated_at=? WHERE turn_id='turn-stale'",
                       (time.time() - 10,))
        stale = store.status("fixture", "implicit", "turn-stale")
        check("stale in-progress becomes uncertain and never reclaims",
              stale["state"] == "uncertain"
              and store.claim("fixture", "implicit", "turn-stale", "hash-stale").outcome
              == "existing")
        try:
            store.finish("fixture", "implicit", "turn-stale", state="completed",
                         safe_status="completed", message_ids=["message-stale"],
                         final_text="late verified synthetic reply")
            stale_completed = store.status("fixture", "implicit", "turn-stale")
            stale_owner_completed = (
                stale_completed["state"] == "completed"
                and stale_completed["final_text"] == "late verified synthetic reply")
        except RuntimeError:
            stale_owner_completed = False
        check("a verified owner may complete after stale reconciliation without replay",
              stale_owner_completed)

        # A refusal that dispatched NOTHING must leave the turn replayable.
        released = store.release("fixture", "implicit", "turn-refused")
        check("releasing an unknown turn is a no-op, never an error",
              released is False)
        store.claim("fixture", "implicit", "turn-refused", "hash-refused")
        check("release drops the claim for an undispatched turn",
              store.release("fixture", "implicit", "turn-refused") is True
              and store.status("fixture", "implicit", "turn-refused") is None)
        retried = store.claim("fixture", "implicit", "turn-refused", "hash-refused")
        check("the same turn ID reclaims cleanly after a release",
              retried.outcome == "claimed" and retried.state == "in_progress")
        store.finish("fixture", "implicit", "turn-refused", state="completed",
                     safe_status="completed", message_ids=["message-refused"],
                     final_text="reply after the retry")
        check("release never erases a terminal result",
              store.release("fixture", "implicit", "turn-refused") is False
              and (store.status("fixture", "implicit", "turn-refused") or {}).get("state")
              == "completed")

        store.claim("fixture", "implicit", "turn-active", "hash-active")
        with sqlite3.connect(path) as db:
            db.execute("UPDATE turns SET updated_at=? WHERE turn_id='turn-1'",
                       (time.time() - 100,))
        removed = store.cleanup(terminal_before=time.time() - 50)
        check("cleanup removes eligible terminal rows but preserves active rows",
              removed == 1
              and store.status("fixture", "implicit", "turn-active")["state"]
              == "in_progress")
        store.claim("fixture", "implicit", "turn-reconcilable", "hash-reconcilable")
        with sqlite3.connect(path) as db:
            db.execute("UPDATE turns SET updated_at=? WHERE turn_id='turn-reconcilable'",
                       (time.time() - 10,))
        store.status("fixture", "implicit", "turn-reconcilable")
        store.cleanup(terminal_before=time.time() + 1)
        check("cleanup never removes an uncertain record that may still reconcile",
              (store.status("fixture", "implicit", "turn-reconcilable") or {}).get("state")
              == "uncertain")
        store.claim("other-fixture", "implicit", "turn-other", "hash-other")
        removed = store.delete_being("fixture")
        check("lifecycle purge removes only the deleted entity's turn rows",
              removed > 0
              and store.status("fixture", "implicit", "turn-reconcilable") is None
              and store.status("other-fixture", "implicit", "turn-other") is not None)
        store.claim("fixture", "implicit", "turn-expired", "hash-expired")
        store.finish("fixture", "implicit", "turn-expired", state="completed",
                     safe_status="completed", message_ids=["message-expired"],
                     final_text="expired synthetic reply")
        with sqlite3.connect(path) as db:
            db.execute("UPDATE turns SET updated_at=? WHERE turn_id='turn-expired'",
                       (time.time() - 31 * 24 * 60 * 60,))
        reopened = TurnStore(path, stale_after_s=1)
        check("store initialization expires completed final text after 30 days",
              reopened.status("fixture", "implicit", "turn-expired") is None)
        check("turn database and parent permissions are restrictive",
              os.stat(path).st_mode & 0o777 == 0o600
              and os.stat(path.parent).st_mode & 0o777 == 0o700)
        check("request text is never stored in the durable database",
              b"private request fixture" not in path.read_bytes())

    receipt_checks()

    print(f"\n{len(failures)} FAILED" if failures else "\nALL PASS")
    return 1 if failures else 0


# The turns table exactly as every store before OCT-02 created it, and the
# positional insert the pre-restart server still runs against the live file.
LEGACY_SCHEMA = """
    CREATE TABLE turns (
        being TEXT NOT NULL, conversation_key TEXT NOT NULL, turn_id TEXT NOT NULL,
        request_hash TEXT NOT NULL, state TEXT NOT NULL, safe_status TEXT NOT NULL,
        message_ids TEXT, final_text TEXT, created_at REAL NOT NULL,
        updated_at REAL NOT NULL, PRIMARY KEY (being, conversation_key, turn_id))
"""
LEGACY_INSERT = "INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)"


def subprocess_dead_pid() -> int:
    """A pid that is certainly not running: a child that has already exited."""
    import subprocess
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def receipt_checks() -> None:
    """OCT-02: the dispatch receipt (owner pid, dispatched_at, run id, settled)."""
    import turn_store as ts_mod

    with tempfile.TemporaryDirectory() as td:
        # R1 — a store created by the pre-OCT-02 code keeps working, both ways.
        path = Path(td) / "legacy" / "turns.sqlite3"
        path.parent.mkdir(mode=0o700)
        now = time.time()
        with sqlite3.connect(path) as db:
            db.execute(LEGACY_SCHEMA)
            db.execute(LEGACY_INSERT, ("fixture", "implicit", "legacy-done", "h", "completed",
                                       "completed", "[]", "legacy synthetic reply", now, now))
            db.execute(LEGACY_INSERT, ("fixture", "implicit", "legacy-open", "h", "in_progress",
                                       "turn_in_progress", None, None, now, now))
        # The old Hearth crashed mid-prefill: its in_progress row has no receipt.
        # Whether it reached Letta is UNKNOWN, so it is not safe to admit on top.
        check("R1a a pre-OCT-02 store's in-progress row counts as unknown dispatch",
              ts_mod.unresolved_count(path, "fixture") == 1)
        terminal_only = Path(td) / "legacy-terminal" / "turns.sqlite3"
        terminal_only.parent.mkdir(mode=0o700)
        with sqlite3.connect(terminal_only) as db:
            db.execute(LEGACY_SCHEMA)
            db.execute(LEGACY_INSERT, ("fixture", "implicit", "old-done", "h", "completed",
                                       "completed", "[]", "an old reply", now, now))
            db.execute(LEGACY_INSERT, ("fixture", "implicit", "old-failed", "h", "failed",
                                       "turn_failed", "[]", None, now, now))
        check("R1g a pre-OCT-02 store with only terminal rows has nothing unresolved",
              ts_mod.unresolved_count(terminal_only, "fixture") == 0)
        store = TurnStore(path, stale_after_s=60)
        done = store.status("fixture", "implicit", "legacy-done") or {}
        check("R1b opening an existing store keeps its old rows readable",
              done.get("state") == "completed"
              and done.get("final_text") == "legacy synthetic reply"
              and (store.status("fixture", "implicit", "legacy-open") or {}).get("state")
              == "in_progress")
        try:
            with sqlite3.connect(path) as db:
                db.execute(LEGACY_INSERT, ("fixture", "implicit", "legacy-after", "h",
                                           "in_progress", "turn_in_progress", None, None,
                                           now, now))
            legacy_insert_ok = True
        except sqlite3.Error:
            legacy_insert_ok = False
        check("R1c the migration is additive: the old server's positional insert still works",
              legacy_insert_ok)
        legacy_rows = store.unresolved("fixture")
        check("R1d legacy in-progress rows (no receipt) are unresolved: unknown dispatch",
              {r.turn_id for r in legacy_rows} == {"legacy-open", "legacy-after"}
              and all(getattr(r, "legacy", False) for r in legacy_rows)
              and store.unresolved_counts() == {"fixture": 2}
              and ts_mod.unresolved_count(path, "fixture") == 2)
        check("R1e release never drops a legacy row (it may have been dispatched)",
              store.release("fixture", "implicit", "legacy-open") is False
              and (store.status("fixture", "implicit", "legacy-open") or {}).get("state")
              == "in_progress")
        settled = store.resolve("fixture", "implicit", "legacy-open", state="failed",
                                safe_status="turn_failed")
        check("R1f positive evidence settles a legacy row; the other stays unresolved",
              settled is True
              and {r.turn_id for r in store.unresolved("fixture")} == {"legacy-after"}
              and (store.status("fixture", "implicit", "legacy-open") or {}).get("state")
              == "failed")

        # R2 — claim → receipt; dispatch stamp; first run id wins.
        path = Path(td) / "fresh" / "turns.sqlite3"
        store = TurnStore(path, stale_after_s=1)
        store.claim("fixture", "implicit", "r-1", "hash-r1")
        check("R2a a claim alone (nothing sent) is not unresolved",
              store.unresolved("fixture") == [])
        store.mark_dispatched("fixture", "implicit", "r-1", owner_pid=424242)
        rows = store.unresolved("fixture")
        check("R2b once stamped dispatched the turn is unresolved with its owner pid",
              len(rows) == 1 and rows[0].turn_id == "r-1" and rows[0].state == "in_progress"
              and rows[0].owner_pid == 424242 and rows[0].run_id is None
              and isinstance(rows[0].dispatched_at, float))
        first = store.record_run_id("fixture", "implicit", "r-1", "run-synthetic-1")
        second = store.record_run_id("fixture", "implicit", "r-1", "run-synthetic-2")
        check("R2c the first run id recorded wins; a later one is ignored",
              first is True and second is False
              and store.unresolved("fixture")[0].run_id == "run-synthetic-1")
        try:
            store.mark_dispatched("fixture", "implicit", "r-1", owner_pid=1)
            double_stamp = True
        except RuntimeError:
            double_stamp = False
        check("R2d a turn is stamped dispatched exactly once", double_stamp is False)
        try:
            store.mark_dispatched("fixture", "implicit", "never-claimed", owner_pid=1)
            unclaimed_stamp = True
        except RuntimeError:
            unclaimed_stamp = False
        check("R2e an unclaimed turn can never be stamped dispatched", unclaimed_stamp is False)

        # R3 — release can never erase a dispatched turn.
        check("R3 release refuses a dispatched turn (its remote run may exist)",
              store.release("fixture", "implicit", "r-1") is False
              and (store.status("fixture", "implicit", "r-1") or {}).get("state")
              == "in_progress")

        # R4 — the owner's terminal write, with and without having seen the end.
        for tid in ("r-4a", "r-4b", "r-4c"):
            store.claim("fixture", "implicit", tid, "hash-" + tid)
            store.mark_dispatched("fixture", "implicit", tid, owner_pid=os.getpid())
        store.finish("fixture", "implicit", "r-4a", state="uncertain",
                     safe_status="turn_uncertain")
        store.finish("fixture", "implicit", "r-4b", state="uncertain",
                     safe_status="turn_uncertain", run_ended=True)
        store.finish("fixture", "implicit", "r-4c", state="completed",
                     safe_status="completed", message_ids=["m"], final_text="done")
        open_ids = {r.turn_id for r in store.unresolved("fixture")}
        check("R4a uncertain without having seen the run end stays unresolved",
              "r-4a" in open_ids)
        check("R4b uncertain after the run was seen to end is settled",
              "r-4b" not in open_ids)
        check("R4c a completed turn is settled", "r-4c" not in open_ids)

        # R5 — age is not evidence: no stale flip while the remote run is unresolved.
        with sqlite3.connect(path) as db:
            db.execute("UPDATE turns SET updated_at=? WHERE turn_id='r-1'",
                       (time.time() - 10,))
        aged = store.status("fixture", "implicit", "r-1") or {}
        aged_claim = store.claim("fixture", "implicit", "r-1", "hash-r1")
        by_id = store.status_for_turn_id("fixture", "r-1") or {}
        check("R5a an unresolved dispatched turn past the stale age still reads in progress",
              aged.get("state") == "in_progress" and by_id.get("state") == "in_progress"
              and aged_claim.outcome == "existing" and aged_claim.state == "in_progress")
        store.claim("fixture", "implicit", "r-5-undispatched", "hash-r5")
        with sqlite3.connect(path) as db:
            db.execute("UPDATE turns SET updated_at=? WHERE turn_id='r-5-undispatched'",
                       (time.time() - 10,))
        check("R5b the stale rule is unchanged for a turn that was never dispatched",
              (store.status("fixture", "implicit", "r-5-undispatched") or {}).get("state")
              == "uncertain")

        # R6 — the reconciler's write: conditional, idempotent, evidence-only.
        ok = store.resolve("fixture", "implicit", "r-1", state="completed",
                           safe_status="completed", message_ids=["m-1"],
                           final_text="recovered synthetic reply")
        again = store.resolve("fixture", "implicit", "r-1", state="failed",
                              safe_status="turn_failed")
        rec = store.status("fixture", "implicit", "r-1") or {}
        check("R6a resolve completes an unresolved turn with the original text, once",
              ok is True and again is False and rec.get("state") == "completed"
              and rec.get("final_text") == "recovered synthetic reply"
              and "r-1" not in {r.turn_id for r in store.unresolved("fixture")})
        check("R6b resolve moves an unsettled uncertain turn to a terminal state",
              store.resolve("fixture", "implicit", "r-4a", state="failed",
                            safe_status="turn_failed") is True
              and (store.status("fixture", "implicit", "r-4a") or {}).get("state")
              == "failed")
        store.claim("fixture", "implicit", "r-6c", "hash-r6c")
        check("R6c resolve refuses a turn that was never dispatched",
              store.resolve("fixture", "implicit", "r-6c", state="failed",
                            safe_status="turn_failed") is False)
        store.claim("fixture", "implicit", "r-6d", "hash-r6d")
        store.mark_dispatched("fixture", "implicit", "r-6d", owner_pid=7)
        store.resolve("fixture", "implicit", "r-6d", state="uncertain",
                      safe_status="turn_uncertain", run_id="run-synthetic-adopted")
        check("R6d resolve can adopt a run id found by the reconciler",
              "run-synthetic-adopted" in store.known_run_ids("fixture")
              and "r-6d" not in {r.turn_id for r in store.unresolved("fixture")})

        # R7/R8 — the names-only counts and the lease's read-only probe.
        store.claim("other", "implicit", "r-7", "hash-r7")
        store.mark_dispatched("other", "implicit", "r-7", owner_pid=7)
        check("R7 unresolved counts are being names and integers only",
              store.unresolved_counts() == {"other": 1})
        check("R8a the read-only probe agrees with the store",
              ts_mod.unresolved_count(path, "other") == 1
              and ts_mod.unresolved_count(path, "fixture") == 0)
        check("R8b a missing store file means nothing is unresolved",
              ts_mod.unresolved_count(Path(td) / "absent" / "turns.sqlite3", "x") == 0)
        junk = Path(td) / "junk.sqlite3"
        junk.write_bytes(b"this is not a database file" * 64)
        try:
            ts_mod.unresolved_count(junk, "x")
            junk_refused = False
        except ts_mod.TurnStoreUnreadable:
            junk_refused = True
        check("R8c an unreadable store raises (callers fail closed), never reads as zero",
              junk_refused)

        # R9 — lifecycle purge and retention clean receipts too.
        removed = store.delete_being("other")
        check("R9a deleting an entity's turns removes its receipts too",
              removed == 1 and store.unresolved_counts() == {}
              and ts_mod.unresolved_count(path, "other") == 0)
        with sqlite3.connect(path) as db:
            db.execute("UPDATE turns SET updated_at=? WHERE turn_id='r-4c'",
                       (time.time() - 100,))
        store.cleanup(terminal_before=time.time() - 50)
        with sqlite3.connect(path) as db:
            orphans = db.execute(
                "SELECT COUNT(*) FROM turn_receipts r WHERE NOT EXISTS (SELECT 1 FROM turns t "
                "WHERE t.being=r.being AND t.conversation_key=r.conversation_key "
                "AND t.turn_id=r.turn_id)").fetchone()[0]
        check("R9b retention cleanup leaves no orphan receipts", orphans == 0)

        # R10 — undispatched claims of a dead owner may be dropped (nothing was sent).
        store.claim("fixture", "implicit", "r-10", "hash-r10")
        listed = {(c.turn_id, c.owner_pid) for c in store.undispatched_claims()}
        check("R10a undispatched claims are listed with the claiming pid",
              ("r-10", os.getpid()) in listed
              and not any(t in ("legacy-open", "r-1") for t, _ in listed))
        check("R10b dropping an undispatched claim works and frees the turn id",
              store.drop_undispatched("fixture", "implicit", "r-10") is True
              and store.status("fixture", "implicit", "r-10") is None
              and store.claim("fixture", "implicit", "r-10", "hash-r10").outcome == "claimed")
        store.mark_dispatched("fixture", "implicit", "r-10", owner_pid=7)
        check("R10c a dispatched turn is never dropped",
              store.drop_undispatched("fixture", "implicit", "r-10") is False)
        # R12 — "the run ended" is not "the answer was recovered".
        for tid, kwargs in (("r-12a", {"state": "uncertain", "safe_status": "turn_uncertain",
                                       "run_ended": True}),
                            ("r-12b", {"state": "completed", "safe_status": "completed",
                                       "final_text": "done"})):
            store.claim("fixture", "implicit", tid, "hash-" + tid)
            store.mark_dispatched("fixture", "implicit", tid, owner_pid=7)
            store.finish("fixture", "implicit", tid, **kwargs)
        recov = {r.turn_id for r in store.recoverable("fixture")}
        unres = {r.turn_id for r in store.unresolved("fixture")}
        check("R12a an ended turn whose answer was lost is recoverable, never unresolved",
              "r-12a" in recov and "r-12a" not in unres)
        check("R12b a completed turn is neither recoverable nor unresolved",
              "r-12b" not in recov and "r-12b" not in unres)
        first12 = store.recover("fixture", "implicit", "r-12a", state="completed",
                                safe_status="completed", final_text="recovered reply")
        again12 = store.recover("fixture", "implicit", "r-12a", state="failed",
                                safe_status="turn_failed")
        check("R12c recover() writes the recovered answer once, then refuses",
              first12 is True and again12 is False
              and (store.status("fixture", "implicit", "r-12a") or {}).get("final_text")
              == "recovered reply"
              and "r-12a" not in {r.turn_id for r in store.recoverable("fixture")})

        # R13 — the producers' receipt (Hands / Session / day): same store, same
        # being key, the same rules about what proves a run ended.
        import types as _types

        def producer(kind="session"):
            return ts_mod.ProducerReceipt(store, "producer-fixture", kind=kind,
                                          conversation_target="implicit",
                                          dispatch_text="a synthetic prompt")

        def state_of(r):
            return (store.status(r.being, r.conversation_key, r.turn_id) or {}).get("state")

        def open_ids():
            return {u.turn_id for u in store.unresolved("producer-fixture")}

        never_sent = producer()
        never_sent.finish()
        check("R13a a producer turn that was never sent leaves no claim behind",
              state_of(never_sent) is None)
        unsent = producer()
        unsent.dispatched()
        unsent.finish(never_reached=True)
        refused = producer()
        refused.dispatched()
        refused.failed(type("Refused", (Exception,), {"status_code": 404})(),
                       refused=True)
        unclassified = producer()
        unclassified.dispatched()
        unclassified.failed(type("Refused", (Exception,), {"status_code": 404})())
        stopped = producer()
        stopped.dispatched()
        stopped.saw(_types.SimpleNamespace(message_type="ping", run_id="run-synthetic-p"))
        stopped.saw(_types.SimpleNamespace(message_type="stop_reason", stop_reason="end_turn"))
        stopped.finish()
        stop_then_break = producer()
        stop_then_break.dispatched()
        stop_then_break.saw(_types.SimpleNamespace(message_type="ping",
                                                   run_id="run-synthetic-p2"))
        stop_then_break.saw(_types.SimpleNamespace(message_type="stop_reason",
                                                   stop_reason="end_turn"))
        stop_then_break.finish(RuntimeError("a break after the run's own stop"))
        broken = producer()
        broken.dispatched()
        broken.saw(_types.SimpleNamespace(message_type="ping", run_id="run-synthetic-q"))
        broken.finish(RuntimeError("peer closed the stream"))
        server_err = producer()
        server_err.dispatched()
        server_err.saw(_types.SimpleNamespace(message_type="ping", run_id="run-synthetic-r"))
        server_err.failed(type("ServerError", (Exception,), {"status_code": 500})())
        check("R13b a POST that never left, or a request Letta refused (the caller's "
              "letta_refused proof: a 4xx before any event), is failed and settled",
              state_of(unsent) == "failed" and state_of(refused) == "failed"
              and not ({unsent.turn_id, refused.turn_id} & open_ids()))
        check("R13f the receipt never classifies a refusal itself: a status attribute "
              "without the caller's proof leaves the turn unresolved",
              unclassified.turn_id in open_ids())
        check("R13c the run's own stop reason settles it (completed, no text kept)",
              state_of(stopped) == "completed" and stopped.turn_id not in open_ids()
              and (store.status(stopped.being, stopped.conversation_key,
                                stopped.turn_id) or {}).get("final_text") is None)
        check("R13g an error after the stop reason stays unresolved: an error is "
              "never recorded completed (the reconciler confirms the run ended)",
              stop_then_break.turn_id in open_ids()
              and state_of(stop_then_break) == "uncertain")
        check("R13d a break before the stop reason, or a server error after events, "
              "stays unresolved with its run id",
              {broken.turn_id, server_err.turn_id} <= open_ids()
              and "run-synthetic-q" in store.known_run_ids("producer-fixture"))
        drained = producer()
        drained.dispatched()
        drained.saw(_types.SimpleNamespace(message_type="ping", run_id="run-synthetic-s"))
        drained.finish()
        check("R13e a stream that drained without an error but WITHOUT the run's stop "
              "event stays unresolved: a clean end proves nothing (Codex round 2)",
              state_of(drained) == "uncertain" and drained.turn_id in open_ids())
        clean = producer()
        clean.dispatched()
        clean.saw(_types.SimpleNamespace(message_type="ping", run_id="run-synthetic-t"))
        clean.saw(_types.SimpleNamespace(message_type="stop_reason",
                                         stop_reason="end_turn"))
        clean.finish()
        check("R13h a clean drain that saw the run's own stop event completes",
              state_of(clean) == "completed" and clean.turn_id not in open_ids())

        # OCT-02 post-landing, finding 1: a run's failure conveyed as stream
        # EVENTS — Letta's error_message (the SDK yields it, it does not raise)
        # or a stop whose value Letta records as a failed or cancelled run —
        # never completes the turn, whatever assistant text came before it.
        def streamed(*events):
            r = producer()
            r.dispatched()
            for event in events:
                r.saw(_types.SimpleNamespace(**event))
            r.finish()
            return r

        def stop_ev(value):
            return {"message_type": "stop_reason", "stop_reason": value}
        ping_ev = {"message_type": "ping", "run_id": "run-synthetic-u"}
        interim_ev = {"message_type": "assistant_message", "id": "m-u",
                      "content": "an interim sentence"}
        error_ev = {"message_type": "error_message", "error_type": "llm_error",
                    "message": "a synthetic upstream failure"}
        codex = streamed(ping_ev, interim_ev, error_ev, stop_ev("error"))
        check("R13i Codex's shape - interim text, an error_message event, a stop "
              "of `error`, a clean end - stays unresolved, never completed",
              state_of(codex) == "uncertain" and codex.turn_id in open_ids())
        err_then_end = streamed(ping_ev, error_ev, stop_ev("end_turn"))
        check("R13j an error_message event blocks completion even when the stop "
              "that follows says end_turn",
              state_of(err_then_end) == "uncertain"
              and err_then_end.turn_id in open_ids())
        not_completed = ("error", "llm_api_error", "invalid_llm_response",
                         "invalid_tool_call", "no_tool_call", "max_tokens_exceeded",
                         "context_window_overflow_in_system_prompt",
                         "insufficient_credits", "cancelled",
                         "a-value-letta-never-sends", "", None)
        left_open = {v: state_of(streamed(ping_ev, interim_ev, stop_ev(v)))
                     for v in not_completed}
        check("R13k a stop whose value Letta records as a failed or cancelled run "
              "(or a value it never sends, or none) stays unresolved",
              all(s == "uncertain" for s in left_open.values()))
        completes = {v: state_of(streamed(ping_ev, interim_ev, stop_ev(v)))
                     for v in ("end_turn", "max_steps", "tool_rule",
                               "requires_approval")}
        check("R13l each stop Letta records as a COMPLETED run completes the turn",
              all(s == "completed" for s in completes.values()))
        two = streamed(ping_ev, stop_ev("end_turn"), stop_ev("cancelled"))
        check("R13m every stop must agree: an end_turn then a cancelled stop stays "
              "unresolved", state_of(two) == "uncertain")
        later_ok = {first: state_of(streamed(ping_ev, interim_ev, stop_ev(first),
                                             stop_ev("end_turn")))
                    for first in ("error", "a-future-stop-reason")}
        check("R13o a later end_turn never clears an earlier error or unknown stop",
              all(s == "uncertain" for s in later_ok.values()))
        check("R13n the one classification is Letta 0.16.8's own run_status map "
              "(schemas/letta_stop_reason.py): completed = end_turn, max_steps, "
              "tool_rule, requires_approval",
              getattr(ts_mod, "LETTA_COMPLETED_STOP_REASONS", None) == frozenset(
                  {"end_turn", "max_steps", "tool_rule", "requires_approval"}))

        # R14 — a claimant is a process INSTANCE (boot id + pid + start time).
        me_id = ts_mod.process_identity()
        boot_now = ts_mod._boot_id()
        start_now = ts_mod._start_time(os.getpid())
        gone_pid = subprocess_dead_pid()
        check("R14a this live process instance is alive",
              me_id is not None and ts_mod.owner_alive(me_id, os.getpid()))
        check("R14b the same pid with a different start time (a reused pid) is not",
              not ts_mod.owner_alive(f"{boot_now}:{os.getpid()}:{int(start_now) + 7919}",
                                     os.getpid()))
        check("R14c the same pid and start time under another boot (a reboot) is not",
              not ts_mod.owner_alive(
                  f"00000000-0000-4000-8000-000000000000:{os.getpid()}:{start_now}",
                  os.getpid()))
        check("R14d with no instance record, a dead pid is gone and a live one counts",
              not ts_mod.owner_alive(None, gone_pid)
              and ts_mod.owner_alive(None, os.getpid()))
        check("R14e an unreadable instance record is treated as alive (never dropped)",
              ts_mod.owner_alive("not-an-instance-record", None))
        store.claim("fixture", "implicit", "r-14", "hash-r14")
        claim14 = next(c for c in store.undispatched_claims() if c.turn_id == "r-14")
        check("R14f a claim records its claimant's instance identity",
              claim14.owner_id == me_id and claim14.owner_pid == os.getpid())

        # R15 — `refused` is the owner's proof (H1): Letta declined the request,
        # so no run of ours exists. Like never_reached it may finish a row a
        # status poll has aged to uncertain, and it settles the receipt.
        for tid in ("r-15", "r-15-plain"):
            store.claim("fixture-r15", "implicit", tid, "hash-" + tid)
            store.mark_dispatched("fixture-r15", "implicit", tid, owner_pid=os.getpid())
        with sqlite3.connect(path) as db:
            db.execute("UPDATE turns SET state='uncertain' "
                       "WHERE turn_id IN ('r-15','r-15-plain')")
        store.finish("fixture-r15", "implicit", "r-15", state="failed",
                     safe_status="turn_failed", refused=True)
        try:
            store.finish("fixture-r15", "implicit", "r-15-plain", state="failed",
                         safe_status="turn_failed")
            plain_refused = False
        except RuntimeError:
            plain_refused = True
        try:
            store.finish("fixture-r15", "implicit", "r-15-plain", state="completed",
                         safe_status="completed", refused=True)
            wrong_state_ok = True
        except ValueError:
            wrong_state_ok = False
        open15 = {u.turn_id for u in store.unresolved("fixture-r15")}
        check("R15 refused (the owner's proof) finishes even an aged row as failed and "
              "settles it; without a proof an aged row is not the owner's to fail; "
              "refused never finishes a turn as anything but failed",
              (store.status("fixture-r15", "implicit", "r-15") or {}).get("state") == "failed"
              and "r-15" not in open15 and plain_refused and not wrong_state_ok)

        # R16 — a Letta run is the result of at most ONE turn, enforced in the
        # durable write itself (Codex round 2, finding 4), so neither a second
        # adoption in the same pass nor a concurrent pass can duplicate it.
        import threading as _threading
        b = "fixture-r16"
        for tid in ("r16-a", "r16-b", "r16-c", "r16-d", "r16-e"):
            store.claim(b, "implicit", tid, "hash-" + tid)
            store.mark_dispatched(b, "implicit", tid, owner_pid=os.getpid())
        store.finish(b, "implicit", "r16-e", state="uncertain",
                     safe_status="turn_uncertain", run_ended=True)   # recoverable
        first = store.resolve(b, "implicit", "r16-a", state="completed",
                              safe_status="completed", final_text="x",
                              run_id="run-r16-shared")
        second = store.resolve(b, "implicit", "r16-b", state="completed",
                               safe_status="completed", final_text="x",
                               run_id="run-r16-shared")
        recorded = store.record_run_id(b, "implicit", "r16-b", "run-r16-shared")
        recovered = store.recover(b, "implicit", "r16-e", state="completed",
                                  safe_status="completed", final_text="x",
                                  run_id="run-r16-shared")
        open16 = {u.turn_id for u in store.unresolved(b)}
        results: list = []
        gate = _threading.Barrier(2)

        def race(tid):
            gate.wait(timeout=5)
            results.append(store.resolve(b, "implicit", tid, state="completed",
                                         safe_status="completed", final_text="y",
                                         run_id="run-r16-raced"))
        racers = [_threading.Thread(target=race, args=(t,)) for t in ("r16-c", "r16-d")]
        for th in racers:
            th.start()
        for th in racers:
            th.join(timeout=10)
        check("R16 a run id is assigned to one turn only: a second resolve, record "
              "or recover with it is refused (the turn stays open), and of two racing "
              "resolves exactly one wins",
              first is True and second is False and recorded is False
              and recovered is False and "r16-b" in open16
              and sorted(results) == [False, True])

        # R11 — identity on the receipt: target + hash of the sent text, never text.
        store.claim("fixture", "implicit", "r-11", "hash-r11")
        store.mark_dispatched("fixture", "implicit", "r-11", owner_pid=7,
                              conversation_target="conv-synthetic",
                              dispatch_hash=ts_mod.dispatch_hash("a private sentence"))
        row11 = next(r for r in store.unresolved("fixture") if r.turn_id == "r-11")
        check("R11a the receipt records where the turn went and a hash of what was sent",
              row11.conversation_target == "conv-synthetic"
              and row11.dispatch_hash == ts_mod.dispatch_hash("a private sentence")
              and b"a private sentence" not in path.read_bytes())
        first_rev = Path(td) / "first-revision" / "turns.sqlite3"
        first_rev.parent.mkdir(mode=0o700)
        with sqlite3.connect(first_rev) as db:
            db.execute(LEGACY_SCHEMA)
            db.execute("CREATE TABLE turn_receipts (being TEXT NOT NULL, conversation_key "
                       "TEXT NOT NULL, turn_id TEXT NOT NULL, owner_pid INTEGER, "
                       "dispatched_at REAL, run_id TEXT, settled_at REAL, created_at REAL "
                       "NOT NULL, PRIMARY KEY (being, conversation_key, turn_id))")
            db.execute(LEGACY_INSERT, ("fixture", "implicit", "r-old", "h", "in_progress",
                                       "turn_in_progress", None, None, now, now))
            db.execute("INSERT INTO turn_receipts VALUES (?,?,?,?,?,?,?,?)",
                       ("fixture", "implicit", "r-old", 7, now, None, None, now))
        reopened_rev = TurnStore(first_rev)
        old_rows = reopened_rev.unresolved("fixture")
        check("R11b a first-revision receipts table gains the identity columns in place",
              [r.turn_id for r in old_rows] == ["r-old"]
              and old_rows[0].conversation_target is None
              and old_rows[0].dispatch_hash is None)
        # R11c: two openers of a store that still lacks the later columns. The
        # second opener looked, saw them missing, and then — after the first
        # had added them — added them again: "duplicate column name", and the
        # turn that opened the store failed with it (the AF1 flake in
        # scripts/test_day_runtime.py). Staged exactly, with no sleeps: this
        # opener is held right after its first look while "the other opener"
        # adds every column, then let go.
        import threading
        from unittest import mock
        race = Path(td) / "two-openers" / "turns.sqlite3"
        race.parent.mkdir(mode=0o700)
        with sqlite3.connect(race) as db:
            db.execute(LEGACY_SCHEMA)
            db.execute("CREATE TABLE turn_receipts (being TEXT NOT NULL, conversation_key "
                       "TEXT NOT NULL, turn_id TEXT NOT NULL, owner_pid INTEGER, "
                       "dispatched_at REAL, run_id TEXT, settled_at REAL, created_at REAL "
                       "NOT NULL, PRIMARY KEY (being, conversation_key, turn_id))")
        looked, go, opened = threading.Event(), threading.Event(), []

        class _HeldAfterFirstLook(tuple):
            def __iter__(self):
                if not looked.is_set():
                    looked.set()
                    go.wait(20)
                return super().__iter__()

        def _open() -> None:
            try:
                TurnStore(race)
                opened.append(None)
            except Exception as exc:  # noqa: BLE001 — the type is the finding
                opened.append(type(exc).__name__)

        columns = tuple(ts_mod._RECEIPT_COLUMNS)
        with mock.patch.object(ts_mod, "_RECEIPT_COLUMNS",
                               _HeldAfterFirstLook(columns)):
            opener = threading.Thread(target=_open, daemon=True)
            opener.start()
            held = looked.wait(20)
            with sqlite3.connect(race) as db:      # the other opener's work
                for column, decl in columns:
                    db.execute(f"ALTER TABLE turn_receipts ADD COLUMN {column} {decl}")
            go.set()
            opener.join(30)
        names = [r[1] for r in sqlite3.connect(race).execute(
            "PRAGMA table_info(turn_receipts)")]
        check("R11c two openers of a store that lacks the later columns: the "
              "second looks again under the write lock and opens cleanly "
              "(it failed with 'duplicate column name')",
              held and opened == [None]
              and all(names.count(c) == 1 for c, _ in columns))
        # R11d: the second look must happen WHILE the write lock is held. A
        # look hoisted above BEGIN IMMEDIATE lets the other opener finish.
        race2 = Path(td) / "locked-look" / "turns.sqlite3"
        race2.parent.mkdir(mode=0o700)
        with sqlite3.connect(race2) as db:
            db.execute(LEGACY_SCHEMA)
            db.execute("CREATE TABLE turn_receipts (being TEXT NOT NULL, conversation_key "
                       "TEXT NOT NULL, turn_id TEXT NOT NULL, owner_pid INTEGER, "
                       "dispatched_at REAL, run_id TEXT, settled_at REAL, created_at REAL "
                       "NOT NULL, PRIMARY KEY (being, conversation_key, turn_id))")
        looked2, go2 = threading.Event(), threading.Event()
        opened2: dict = {}

        class _StallSecondLook:
            def __init__(self, cols):
                self.cols = cols
                self.n = 0

            def __iter__(self):
                self.n += 1
                if self.n == 2:
                    looked2.set()
                    go2.wait(2)
                return iter(self.cols)

        def _open1() -> None:
            try:
                TurnStore(race2)
                opened2["o1"] = None
            except Exception as exc:  # noqa: BLE001
                opened2["o1"] = type(exc).__name__

        def _open2() -> None:
            try:
                TurnStore(race2)
                opened2["o2"] = None
            except Exception as exc:  # noqa: BLE001
                opened2["o2"] = type(exc).__name__

        with mock.patch.object(ts_mod, "_RECEIPT_COLUMNS",
                               _StallSecondLook(columns)):
            t1 = threading.Thread(target=_open1, daemon=True)
            t1.start()
            held2 = looked2.wait(2)
            t2 = threading.Thread(target=_open2, daemon=True)
            t2.start()
            t2.join(2)
            blocked = t2.is_alive()
            go2.set()
            t1.join(5)
            t2.join(5)
        names2 = [r[1] for r in sqlite3.connect(race2).execute(
            "PRAGMA table_info(turn_receipts)")]
        check("R11d the second look is held across the write lock: the other "
              "opener waits, then both open with each column once",
              held2 and blocked and opened2 == {"o1": None, "o2": None}
              and all(names2.count(c) == 1 for c, _ in columns))
        check("R10d the receipts table holds no request or reply text",
              b"recovered synthetic reply" not in b"".join(
                  str(tuple(r)).encode() for r in sqlite3.connect(path).execute(
                      "SELECT * FROM turn_receipts")))


if __name__ == "__main__":
    raise SystemExit(main())
