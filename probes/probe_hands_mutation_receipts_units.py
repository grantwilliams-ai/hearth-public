#!/usr/bin/env python3
"""Hermetic Hands mutation receipts: private store, synthetic read-only Letta."""
from __future__ import annotations

import contextlib
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import turn_lease
import turn_reconcile
import turn_store


class MutationReceipts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state" / "turns.sqlite3"
        self.store = turn_store.TurnStore(self.path)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.dict(os.environ, {
            "HEARTH_TURN_STORE": str(self.path)}))
        self.stack.enter_context(mock.patch.object(
            turn_lease, "LEASES_DIR", Path(self.tmp.name) / "leases"))
        self.current = {"description": "synthetic new value"}
        self.reads = []
        self.letta = SimpleNamespace(agents=SimpleNamespace(retrieve=self.retrieve))

    def retrieve(self, agent, **kwargs):
        self.reads.append(kwargs)
        return SimpleNamespace(**self.current,
            updated_at=datetime.now(timezone.utc))

    def begin(self, kind="patch", fields=None, pre="changed"):
        """pre: what the proxy stored under the lease before dispatch —
        "changed" (the agent differed, old stamp), "noop" (already matched),
        None (no pre-send image: a crash before the read, or an unreadable one)."""
        self.assertTrue(hasattr(self.store, "begin_mutation"),
                        "dispatch intent must be durable before a Hands write")
        extra = {}
        if pre == "changed":
            extra = {"pre_updated_at": 1.0, "pre_matched": False}
        elif pre == "noop":
            extra = {"pre_updated_at": 1.0, "pre_matched": True}
        return self.store.begin_mutation(
            "fixture", kind=kind,
            fields={"description": "synthetic new value"} if fields is None else fields,
            **extra)

    def finish(self, **kw):
        kw.setdefault("letta", self.letta)
        kw.setdefault("resolve_agent_id", lambda _: "synthetic-agent")
        return turn_reconcile.finish_checking("fixture", store=self.store, **kw)

    def row_state(self):
        with self.store._connect() as db:
            return tuple(db.execute("SELECT state,safe_status FROM turns").fetchone())

    def reconcile(self):
        return turn_reconcile.Reconciler(
            store=self.store, letta=self.letta,
            resolve_agent_id=lambda _: "synthetic-agent").reconcile_being("fixture")

    def refused(self):
        with self.assertRaises(turn_lease.LeaseBusy):
            with turn_lease.turn_lease("fixture", "session"):
                pass

    def admitted(self):
        with turn_lease.turn_lease("fixture", "session"):
            pass

    def test_remote_continues_after_lost_answer(self):
        self.begin()
        self.current["description"] = "synthetic old value"
        self.refused()
        self.assertEqual(self.reconcile().remaining, 1)
        self.refused()
        self.current["description"] = "synthetic new value"
        self.assertEqual(self.reconcile().remaining, 0)
        self.admitted()

    def test_finish_while_remote_is_running_keeps_every_channel_closed(self):
        for kind in ("patch", "recompile"):
            with self.subTest(kind=kind):
                key = self.begin(kind=kind)
                self.current["description"] = "synthetic old value"
                result = self.finish()
                self.assertEqual(result.result, "unproven",
                                 "a reachable read is not remote completion")
                self.refused()
                self.store.settle_mutation(*key, completed=False, unknown=True)

    def test_concurrent_sweep_cannot_make_finish_claim_unproven_success(self):
        key = self.begin(kind="recompile", fields={})
        def concurrent_result(*args):
            self.store.settle_mutation(*key, completed=False, unknown=True)
            return turn_reconcile._Verdict("unproven")
        with mock.patch.object(turn_reconcile.Reconciler, "_evaluate_mutation",
                               side_effect=concurrent_result):
            result = self.finish()
        self.assertNotEqual(result.result, "settled",
                            "another checker clearing the pause is not proof of success")
        self.assertNotIn("went through", result.message)
        self.admitted()

    def test_abandonment_is_durable_immutable_and_later_than_dispatch(self):
        key = self.begin(kind="recompile", fields={})
        self.assertTrue(hasattr(self.store, "abandon_mutation"),
                        "record when the sender can no longer dispatch")
        dispatch = self.store.unresolved("fixture")[0].dispatched_at
        with mock.patch.object(turn_store.time, "time", return_value=dispatch + 10):
            self.store.abandon_mutation(*key)
        with mock.patch.object(turn_store.time, "time", return_value=dispatch + 20):
            self.store.abandon_mutation(*key)
        reopened = turn_store.TurnStore(self.path)
        self.assertEqual(reopened.unresolved("fixture")[0].mutation_abandoned_at,
                         dispatch + 10)

    def test_restart_before_acceptance_stays_closed_after_abandonment(self):
        key = self.begin(kind="recompile", fields={})
        dispatch = self.store.unresolved("fixture")[0].dispatched_at
        judge = turn_reconcile.Reconciler(store=self.store, letta=self.letta,
            resolve_agent_id=lambda _: "synthetic-agent",
            letta_started_at=lambda: dispatch + 5)
        self.assertEqual(judge.reconcile_being("fixture").remaining, 1,
                         "restart after intent can accept the pending write")
        with mock.patch.object(turn_store.time, "time", return_value=dispatch + 10):
            self.store.abandon_mutation(*key)
        self.assertEqual(judge.reconcile_being("fixture").remaining, 1)
        result = self.finish(letta_started_at=lambda: dispatch + 5)
        self.assertEqual(result.result, "unproven")
        self.refused()

    def test_restart_after_abandonment_releases_uncertain_through_same_check(self):
        key = self.begin(kind="recompile", fields={})
        self.assertTrue(hasattr(self.store, "abandon_mutation"),
                        "recovery needs the post-transport boundary")
        self.store.abandon_mutation(*key)
        abandoned = self.store.unresolved("fixture")[0].mutation_abandoned_at
        self.assertEqual(self.finish(letta_started_at=lambda: abandoned).result, "unproven")
        self.refused()
        result = self.finish(letta_started_at=lambda: abandoned + 1)
        self.assertEqual(result.result, "released")
        self.assertEqual(self.row_state(), ("uncertain", "mutation_uncertain"))
        self.admitted()

    def test_one_beings_pass_never_stamps_another_beings_receipt(self):
        # Kimi LOW: a per-being reconcile or Finish checking holds only that
        # being's lease, so it must not write a neighbour's rows.
        self.begin(kind="recompile", fields={})
        self.store.begin_mutation("neighbour", kind="recompile", fields={})

        def stamp(name):
            return self.store.unresolved(name)[0].mutation_abandoned_at

        with mock.patch.object(turn_store, "owner_alive", return_value=False):
            self.reconcile()
            self.assertIsNotNone(stamp("fixture"))
            self.assertIsNone(stamp("neighbour"),
                              "the fixture's reconcile pass stamped the neighbour")
            self.finish()
            self.assertIsNone(stamp("neighbour"),
                              "the fixture's Finish checking stamped the neighbour")
            # The house-wide sweep (startup) still reaches everyone.
            self.assertEqual(self.store.abandon_orphaned_mutations(), 1)
            self.assertIsNotNone(stamp("neighbour"))

    def test_startup_stamps_dead_owner_now_once_never_dispatch_time(self):
        self.begin(kind="recompile", fields={})
        self.assertTrue(hasattr(self.store, "abandon_orphaned_mutations"),
                        "startup must stamp dead senders conservatively")
        dispatch = self.store.unresolved("fixture")[0].dispatched_at
        with mock.patch.object(turn_store, "owner_alive", return_value=True):
            self.assertEqual(self.store.abandon_orphaned_mutations(), 0)
        with mock.patch.object(turn_store, "owner_alive", return_value=False), \
             mock.patch.object(turn_store.time, "time", return_value=dispatch + 10):
            self.assertEqual(self.store.abandon_orphaned_mutations(), 1)
        with mock.patch.object(turn_store, "owner_alive", return_value=False), \
             mock.patch.object(turn_store.time, "time", return_value=dispatch + 20):
            self.assertEqual(self.store.abandon_orphaned_mutations(), 0)
        self.assertEqual(self.store.unresolved("fixture")[0].mutation_abandoned_at, dispatch + 10)
        self.assertEqual(self.finish(letta_started_at=lambda: dispatch + 5).result, "unproven")
        self.refused()
        self.assertEqual(self.finish(letta_started_at=lambda: dispatch + 11).result, "released")
        self.admitted()

    def test_trickling_preimage_cancelled_request_releases_without_dispatch(self):
        import test_letta_proxy_spine as spine

        async def direct_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        async def scenario():
            entered = asyncio.Event()
            gate = asyncio.Event()
            ended = asyncio.Event()
            class Client(spine.PlainRouteClient):
                async def get(self, url, headers=None):
                    if url.split("?", 1)[0].endswith(f"/v1/agents/{spine.AGENT}"):
                        entered.set()
                        try:
                            while not gate.is_set():
                                await asyncio.sleep(.005)  # bytes inside the inactivity budget
                        finally:
                            ended.set()
                    return await super().get(url, headers=headers)
            with mock.patch.object(spine.letta_proxy.httpx, "AsyncClient", Client), \
                 mock.patch.object(asyncio, "to_thread", direct_thread), \
                 mock.patch.object(spine.letta_proxy, "_PRE_IMAGE_DEADLINE_S", .03, create=True), \
                 spine._plain_owners() as owners:
                app, locks, lease, *_ = spine._setup_run()
                d = spine.Driver(app, method="PATCH", path=f"/v1/agents/{spine.AGENT}",
                    payload=b'{"description":"synthetic new value"}').start()
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    d.task.cancel()
                    await asyncio.gather(d.task, return_exceptions=True)
                    await asyncio.wait(owners, timeout=.15)
                    self.assertTrue(ended.is_set(), "whole pre-image read must expire")
                    self.assertFalse(locks[spine.AGENT].locked())
                    self.assertEqual(lease.enters, lease.exits)
                    self.assertEqual(spine._CUR.get("plain", []), [])
                    self.assertEqual(self.store.unresolved(spine.NAME), [])
                finally:
                    gate.set()
                    await asyncio.wait(owners, timeout=2)
        asyncio.run(scenario())

    def test_restart_keeps_exclusion(self):
        self.begin()
        self.store = turn_store.TurnStore(self.path)
        code = """import sys; from pathlib import Path
sys.path.insert(0, sys.argv[1]); import turn_lease
turn_lease.LEASES_DIR=Path(sys.argv[2])
try:
    with turn_lease.turn_lease('fixture','telegram'): pass
except turn_lease.LeaseBusy: print('REFUSED')
else: print('ADMITTED')
"""
        result = subprocess.run([sys.executable, "-c", code,
            str(Path(turn_lease.__file__).parent), str(turn_lease.LEASES_DIR)],
            env=os.environ.copy(), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "REFUSED")
        self.assertEqual(self.reconcile().remaining, 0)
        self.admitted()

    def test_writer_process_dies_with_unresolved_receipt(self):
        self.assertTrue(hasattr(self.store, "begin_mutation"),
                        "dispatch intent must be durable before a Hands write")
        code = """import os,sys; from pathlib import Path
sys.path.insert(0, sys.argv[1]); from turn_store import TurnStore
TurnStore(Path(sys.argv[2])).begin_mutation('fixture',kind='patch',fields={'description':'synthetic new value'})
os._exit(0)
"""
        result = subprocess.run([sys.executable, "-c", code,
            str(Path(turn_store.__file__).parent), str(self.path)],
            env=os.environ.copy(), capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.store = turn_store.TurnStore(self.path)
        self.refused()
        # Finding 3: the agent already has the value and a fresh stamp, but no
        # pre-send image was stored — a write that may never have been sent (or
        # a no-op still in flight) is NOT a completed write.
        self.assertEqual(self.reconcile().remaining, 1)
        self.refused()
        # Startup stamped the dead sender NOW. A prior Letta restart cannot
        # prove non-execution; the later restart is the working exit.
        abandoned = self.store.unresolved("fixture")[0].mutation_abandoned_at
        self.assertIsNotNone(abandoned)
        self.assertEqual(self.finish().result, "unproven")
        result = self.finish(letta_started_at=lambda: abandoned + 1)
        self.assertEqual(result.result, "released")
        self.admitted()

    def test_missing_manifest_still_surfaces_attention(self):
        self.begin()
        with mock.patch.object(turn_reconcile.time, "time", return_value=time.time()+1000):
            report = turn_reconcile.Reconciler(store=self.store, letta=self.letta,
                resolve_agent_id=lambda _: None).reconcile_being("fixture")
        self.assertEqual(report.attention, 1)
        self.refused()

    def test_crash_between_record_and_dispatch_does_not_fake_completion(self):
        self.begin()
        self.current["description"] = "synthetic old value"
        self.store = turn_store.TurnStore(self.path)
        self.refused()
        with mock.patch.object(turn_reconcile.time, "time", return_value=time.time()+1000):
            report = self.reconcile()
        self.assertEqual(report.remaining, 1)
        self.assertEqual(report.attention, 1)
        self.assertIn("needs attention", " ".join(turn_reconcile.status_lines(self.store)))

    def test_settle_requires_all_fields_and_fresh_commit(self):
        self.begin(fields={"description": "synthetic new value", "name": "fixture"})
        self.assertEqual(self.reconcile().remaining, 1)
        self.current["name"] = "fixture"
        old = SimpleNamespace(**self.current,
                              updated_at=datetime.fromtimestamp(1, timezone.utc))
        with mock.patch.object(self.letta.agents, "retrieve", return_value=old):
            self.assertEqual(self.reconcile().remaining, 1)
        self.assertEqual(self.reconcile().remaining, 0)
        self.assertTrue(all(k["timeout"] <= 15 for k in self.reads))

    def test_timeout_becomes_visible_and_stays_refused(self):
        self.begin()
        self.current["description"] = "synthetic old value"
        with mock.patch.object(turn_reconcile.time, "time", return_value=time.time()+1000):
            self.assertEqual(self.reconcile().attention, 1)
        self.refused()
        self.assertIn("Finish checking", " ".join(turn_reconcile.status_lines(self.store)))

    def test_unreachable_never_clears_record(self):
        self.begin()
        with mock.patch.object(self.letta.agents, "retrieve", side_effect=OSError("private sentinel")):
            report = self.reconcile()
        self.assertEqual(report.unreachable, 1)
        self.assertEqual(report.remaining, 1)
        self.refused()
        self.assertNotIn("private sentinel", " ".join(turn_reconcile.status_lines(self.store)))

    def test_recompile_deadline_is_not_completion(self):
        self.begin(kind="recompile", fields={})
        self.assertEqual(self.reconcile().remaining, 1)
        with mock.patch.object(turn_reconcile.time, "time", return_value=time.time()+1000):
            self.assertEqual(self.reconcile().attention, 1)
        self.refused()
        self.assertFalse(hasattr(self.letta, "runs"), "no run lookup for plain writes")

    def test_normal_answer_resolves_each_kind(self):
        for kind in ("patch", "recompile"):
            key = self.begin(kind=kind, fields={})
            self.store.settle_mutation(*key, completed=True)
            self.assertEqual(self.store.unresolved("fixture"), [])
            self.admitted()

    def test_connection_never_opened_is_safe_to_resolve(self):
        key = self.begin()
        self.store.settle_mutation(*key, completed=False)
        self.admitted()

    def test_empty_patch_does_not_settle_from_vacuous_match(self):
        self.begin(fields={})
        self.assertEqual(self.reconcile().remaining, 1)
        self.refused()

    def test_content_never_stored_as_plaintext(self):
        self.begin()
        self.assertNotIn(b"synthetic new value", self.path.read_bytes())
        row = self.store.unresolved("fixture")[0]
        self.assertIsNone(row.run_id)
        self.assertEqual(row.mutation_kind, "patch")

    def test_live_owner_not_read_or_settled(self):
        with turn_lease.turn_lease("fixture", "hands"):
            self.begin()
            self.assertTrue(self.reconcile().lease_busy)
            self.assertEqual(self.reads, [])

    def test_generation_reconciler_cannot_cancel_mutation(self):
        self.begin(kind="recompile", fields={})
        code, lines = turn_reconcile.cancel_stuck("fixture", "fixture",
            store=self.store, letta=self.letta,
            resolve_agent_id=lambda _: "synthetic-agent")
        self.assertNotEqual(code, 0)
        self.assertIn("Hands change", " ".join(lines))
        self.refused()

    def test_finish_checking_waits_for_owner_and_letta(self):
        key = self.begin(kind="recompile", fields={})
        with turn_lease.turn_lease("fixture", "hands", allow_unresolved=True):
            result = self.finish()
            self.assertEqual(result.result, "busy")
            self.assertEqual(self.reads, [])
        with mock.patch.object(self.letta.agents, "retrieve", side_effect=OSError("sentinel")):
            result = self.finish()
            self.assertEqual(result.result, "unreachable")
            self.assertNotIn("sentinel", result.message)
        self.refused()                       # an unreadable Letta releases nothing
        result = self.finish()
        self.assertEqual(result.result, "unproven")
        self.refused()
        self.store.abandon_mutation(*key)
        result = self.finish(letta_started_at=lambda: time.time() + 1)
        self.assertEqual(result.result, "released")
        self.admitted()
        self.assertEqual(self.row_state(), ("uncertain", "mutation_uncertain"))

    def test_finish_checking_says_plainly_what_it_found(self):
        key = self.begin(kind="recompile", fields={})
        result = self.finish()
        self.assertEqual(result.result, "unproven")
        self.assertIn("still cannot be confirmed", result.message)
        self.assertIn("restart Letta and then press Finish checking", result.message)
        self.refused()
        self.store.abandon_mutation(*key)
        result = self.finish(letta_started_at=lambda: time.time() + 1)
        self.assertEqual(result.code, 0)
        text = result.message
        for words in ("could not be confirmed", "released", "settings"):
            self.assertIn(words, text)
        self.assertIn("Letta restarted", text)
        self.assertNotIn("synthetic-agent", text)
        # A change that IS proven settles as such, and says so.
        self.store.begin_mutation(
            "fixture", kind="patch", fields={"description": "synthetic new value"},
            pre_updated_at=1.0, pre_matched=False)
        result = self.finish()
        self.assertEqual(result.result, "settled")
        self.assertIn("went through", result.message)
        with self.store._connect() as db:
            safe = [r[0] for r in db.execute("SELECT safe_status FROM turns")]
        self.assertIn("mutation_completed", safe)
        self.admitted()

    def test_finish_checking_nothing_pending_and_no_write(self):
        self.assertEqual(self.finish().result, "nothing")
        self.begin(kind="recompile", fields={})
        self.assertFalse(hasattr(self.letta, "runs"))
        self.assertFalse(hasattr(self.letta.agents, "update"))   # reads only
        self.assertEqual(self.finish().result, "unproven")
        self.refused()

    def test_letta_restart_alone_settles_on_the_sweep(self):
        key = self.begin(kind="recompile", fields={})
        self.store.abandon_mutation(*key)
        abandoned = self.store.unresolved("fixture")[0].mutation_abandoned_at

        def sweep(started):
            return turn_reconcile.Reconciler(
                store=self.store, letta=self.letta,
                resolve_agent_id=lambda _: "synthetic-agent",
                letta_started_at=lambda: started).reconcile_being("fixture")
        for started in (None, abandoned - 60, abandoned):
            self.assertEqual(sweep(started).remaining, 1)
            self.refused()
        report = sweep(abandoned + 5)   # strictly after the sender lost dispatch ability
        self.assertEqual(report.remaining, 0)
        self.admitted()
        # never success; a rebuild's end is not proven by a restart
        self.assertEqual(self.row_state(), ("uncertain", "mutation_uncertain"))

    def test_restart_of_letta_needs_a_readable_answer_first(self):
        key = self.begin(kind="recompile", fields={})
        self.store.abandon_mutation(*key)
        abandoned = self.store.unresolved("fixture")[0].mutation_abandoned_at
        with mock.patch.object(self.letta.agents, "retrieve", side_effect=OSError("down")):
            report = turn_reconcile.Reconciler(
                store=self.store, letta=self.letta,
                resolve_agent_id=lambda _: "synthetic-agent",
                letta_started_at=lambda: abandoned + 5).reconcile_being("fixture")
        self.assertEqual(report.remaining, 1)

    def test_unreadable_process_start_is_quiet(self):
        def boom():
            raise RuntimeError("no docker")
        self.begin(kind="recompile", fields={})
        report = turn_reconcile.Reconciler(
            store=self.store, letta=self.letta,
            resolve_agent_id=lambda _: "synthetic-agent",
            letta_started_at=boom).reconcile_being("fixture")
        self.assertEqual(report.remaining, 1)

    def test_four_hung_reads_cannot_block_recovery(self):
        key = self.begin(kind="recompile", fields={})
        self.store.abandon_mutation(*key)
        gate = threading.Event()
        self.addCleanup(gate.set)
        calls = []

        def retrieve(*args, **kwargs):
            calls.append(1)
            if len(calls) <= 4:
                gate.wait(10)            # a trickling answer that ignores timeout=
            return self.retrieve(*args, **kwargs)
        with mock.patch.object(self.letta.agents, "retrieve", side_effect=retrieve), \
             mock.patch.object(turn_reconcile, "READ_TIMEOUT_S", .05):
            for _ in range(4):
                self.assertEqual(self.reconcile().unreachable, 1)
            started = time.monotonic()
            result = self.finish(letta_started_at=lambda: time.time() + 1)
            elapsed = time.monotonic() - started
        self.assertEqual(result.result, "released", result.message)
        self.assertLess(elapsed, 1.0)
        self.admitted()
        gate.set()
        time.sleep(.1)               # the late releases are ignored (no over-release)
        self.assertEqual(turn_reconcile._MUTATION_READ_SLOTS._value, 4)

    def test_late_slot_release_is_ignored(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def hang(*args, **kwargs):
            gate.wait(10)
            return self.retrieve(*args, **kwargs)
        with mock.patch.object(self.letta.agents, "retrieve", side_effect=hang), \
             mock.patch.object(turn_reconcile, "READ_TIMEOUT_S", .02):
            for _ in range(6):           # more than the slot count: none sticks
                with self.assertRaisesRegex(TimeoutError, "deadline"):   # never "capacity busy"
                    turn_reconcile._read_mutation_agent(self.letta, "synthetic-agent")
        gate.set()
        time.sleep(.1)
        self.assertEqual(turn_reconcile._MUTATION_READ_SLOTS._value, 4)

    def test_noop_patch_never_auto_completes(self):
        # The fields already matched when the write was recorded: a fresh stamp
        # from anything else (sleeptime, a finished turn) proves nothing.
        self.begin(pre="noop")
        self.assertEqual(self.reconcile().remaining, 1)
        self.refused()

    def test_stamp_must_move_past_the_preimage(self):
        self.store.begin_mutation(
            "fixture", kind="patch", fields={"description": "synthetic new value"},
            pre_updated_at=time.time() + 100, pre_matched=False)
        self.assertEqual(self.reconcile().remaining, 1)     # stamp is BEHIND the image
        self.refused()

    def test_poolTimeout_and_writeerror_stay_unresolved(self):
        import test_letta_proxy_spine as spine

        async def direct_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        async def scenario():
            for error in (spine.httpx.PoolTimeout("x"), spine.httpx.WriteError("x")):
                class FailingClient(spine.PlainRouteClient):
                    async def request(self, method, url, content=None, headers=None):
                        raise error
                with mock.patch.object(spine.letta_proxy.httpx, "AsyncClient", FailingClient), \
                     mock.patch.object(asyncio, "to_thread", direct_thread):
                    app, *_ = spine._setup_run()
                    d = spine.Driver(app, method="POST",
                                     path=f"/v1/agents/{spine.AGENT}/recompile",
                                     payload=b"{}").start()
                    await asyncio.wait_for(d.task, 5)
                    self.assertEqual(d.status, 502)
                    rows = self.store.unresolved(spine.NAME)
                    self.assertEqual(len(rows), 1, type(error).__name__)
                    self.store.settle_mutation(rows[0].being, rows[0].conversation_key,
                                               rows[0].turn_id, completed=False, unknown=True)
        asyncio.run(scenario())

    def test_proxy_stores_the_pre_send_image_before_dispatch(self):
        import test_letta_proxy_spine as spine

        async def direct_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        async def scenario(current, readable):
            class Client(spine.PlainRouteClient):
                async def get(self, url, headers=None):
                    if url.split("?", 1)[0].endswith(f"/v1/agents/{spine.AGENT}"):
                        if not readable:
                            return spine.types.SimpleNamespace(status_code=500, json=lambda: {})
                        return spine.types.SimpleNamespace(
                            status_code=200, json=lambda: {
                                "id": spine.AGENT, "description": current,
                                "updated_at": "2026-10-09T12:00:00Z"})
                    return await super().get(url, headers=headers)

                async def request(self, method, url, content=None, headers=None):
                    raise spine.httpx.ReadTimeout("lost")
            with mock.patch.object(spine.letta_proxy.httpx, "AsyncClient", Client), \
                 mock.patch.object(asyncio, "to_thread", direct_thread):
                app, *_ = spine._setup_run()
                d = spine.Driver(app, method="PATCH", path=f"/v1/agents/{spine.AGENT}",
                                 payload=b'{"description": "synthetic new value"}').start()
                await asyncio.wait_for(d.task, 5)
            row = self.store.unresolved(spine.NAME)[0]
            self.store.settle_mutation(row.being, row.conversation_key, row.turn_id,
                                       completed=False, unknown=True)
            return row

        stamp = datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc).timestamp()
        differs = asyncio.run(scenario("synthetic old value", True))
        self.assertEqual((differs.mutation_pre_updated, differs.mutation_pre_matched), (stamp, 0))
        same = asyncio.run(scenario("synthetic new value", True))
        self.assertEqual((same.mutation_pre_updated, same.mutation_pre_matched), (stamp, 1))
        unread = asyncio.run(scenario("synthetic old value", False))
        self.assertEqual((unread.mutation_pre_updated, unread.mutation_pre_matched), (None, None))

    def test_missing_agent_warning_names_a_working_exit(self):
        self.begin(kind="recompile", fields={})
        turn_reconcile._UNRESOLVABLE_NOTED.discard("fixture")
        with self.assertLogs("hearth.turn_reconcile", "WARNING") as logs:
            turn_reconcile.Reconciler(store=self.store, letta=self.letta,
                resolve_agent_id=lambda _: None).reconcile_being("fixture")
        said = " ".join(logs.output)
        self.assertIn("--settle-mutations", said)
        self.assertIn("--no-being", said)
        self.assertNotIn("--cancel-stuck", said)

    def test_no_being_acknowledgement_settles_a_name_the_house_lost(self):
        key = self.begin(kind="recompile", fields={})

        def gone(_):
            return None
        refused = self.finish(resolve_agent_id=gone)
        self.assertNotEqual(refused.code, 0)
        self.assertIn("--no-being", refused.message)
        self.refused()
        still = self.finish(resolve_agent_id=gone, no_being=True, agent_exists=lambda _: True)
        self.assertNotEqual(still.code, 0)
        self.refused()
        down = mock.Mock(side_effect=OSError("down"))
        self.assertNotEqual(self.finish(resolve_agent_id=gone, no_being=True,
                                        agent_exists=down).code, 0)
        self.refused()
        ok = self.finish(resolve_agent_id=gone, no_being=True, agent_exists=lambda _: False)
        self.assertEqual(ok.result, "unproven")
        self.refused()
        self.store.abandon_mutation(*key)
        ok = self.finish(resolve_agent_id=gone, no_being=True, agent_exists=lambda _: False,
                         letta_started_at=lambda: time.time() + 1)
        self.assertEqual(ok.code, 0)
        self.admitted()

    def test_plain_visible_notice_and_one_action(self):
        self.begin(kind="recompile", fields={})
        self.assertTrue(hasattr(turn_reconcile, "mutation_notice"),
                        "Steward must see the interrupted change and its recovery action")
        pending = turn_reconcile.mutation_notice(self.store, "fixture")
        self.assertIsNone(pending["action"])          # the house is still checking
        self.assertIn("busy", pending["message"])
        self.assertNotIn("press Finish checking", pending["message"])
        self.assertIn("a Finish checking button appears", pending["message"])
        with mock.patch.object(turn_reconcile.time, "time", return_value=time.time()+1000):
            self.reconcile()
        notice = turn_reconcile.mutation_notice(self.store, "fixture")
        self.assertEqual(notice["action"], "Finish checking")
        self.assertIn("needs attention", notice["message"])
        self.assertIn("Finish checking", notice["message"])
        self.assertIn("clears by itself when the change can be confirmed", notice["message"])
        self.assertIn("restart Letta and then press Finish checking", notice["message"])
        self.assertNotIn("synthetic-agent", json.dumps(notice))

    def test_the_sentence_the_steward_is_shown_really_releases_the_being(self):
        # The exact shown sequence works; Finish checking before it stays shut.
        key = self.begin(kind="recompile", fields={})
        self.store.abandon_mutation(*key)
        with mock.patch.object(turn_reconcile.time, "time", return_value=time.time()+1000):
            self.reconcile()
        self.refused()
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from hermetic_env import synthetic_env_files
        with synthetic_env_files(Path(__file__).resolve().parents[1]):
            import server
        with mock.patch.object(server, "_turn_store", return_value=self.store), \
             mock.patch.object(server, "client", self.letta), \
             mock.patch.object(server.being_config, "agent_id_for", lambda _: "synthetic-agent"), \
             mock.patch.object(turn_reconcile, "docker_letta_started_at", return_value=None) as started:
            shown = json.loads(server._turn_unresolved_409("fixture").body)["message"]
            self.assertIn("Finish checking", shown)
            self.assertIn("Lounge", shown)
            self.assertIn("restart Letta and then press Finish checking", shown)
            self.assertTrue(hasattr(server, "finish_pending_change"),
                            "the named action needs a control the Steward can reach")
            answer = asyncio.run(server.finish_pending_change(
                server.FinishCheckingRequest(being="fixture")))
            self.assertEqual(answer["result"], "unproven")
            self.refused()
            started.return_value = time.time() + 1
            answer = asyncio.run(server.finish_pending_change(
                server.FinishCheckingRequest(being="fixture")))
        self.assertEqual(answer["result"], "released")
        self.assertIn("settings", answer["message"])
        self.admitted()

    def test_notice_reaches_actual_lounge_refusal(self):
        self.begin(kind="recompile", fields={})
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from hermetic_env import synthetic_env_files
        with synthetic_env_files(Path(__file__).resolve().parents[1]):
            import server
        with mock.patch.object(server, "_turn_store", return_value=self.store):
            response = server._turn_unresolved_409("fixture")
        self.assertIn("Hands change", json.loads(response.body)["message"])

    def test_reads_refusals_and_queued_cancellation_write_no_receipt(self):
        self.assertTrue(hasattr(self.store, "begin_mutation"),
                        "dispatch intent must be durable before a Hands write")
        import test_letta_proxy_spine as spine

        async def direct_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        class ReadClient(spine.PlainRouteClient):
            async def get(self, url, headers=None):
                return spine.httpx.Response(200, json={"id": spine.AGENT, "name": spine.NAME},
                                            request=spine.httpx.Request("GET", url))

        async def scenario():
            with mock.patch.object(spine.letta_proxy.httpx, "AsyncClient", ReadClient), \
                 mock.patch.object(asyncio, "to_thread", direct_thread), \
                 mock.patch.object(turn_store.TurnStore, "begin_mutation", wraps=self.store.begin_mutation) as writes:
                for method, path, payload, query in (
                    ("GET", f"/v1/agents/{spine.AGENT}", b"", ""),
                    ("PATCH", f"/v1/agents/{spine.AGENT}", b'{"system":"synthetic refuse"}', ""),
                    ("POST", f"/v1/agents/{spine.AGENT}/recompile", b"{}", "dry_run=true")):
                    app, *_ = spine._setup_run()
                    d = spine.Driver(app, method=method, path=path, payload=payload, query=query).start()
                    await asyncio.wait_for(d.task, 5)
                    self.assertIn(d.status, (200, 403))
                app, _, _, _, tokens = spine._setup_run()
                tokens.clear()
                # H4R2: the shared driver now sends recompiles as the Steward; this case is
                # about a RUN's token whose run is over, so it names that token.
                d = spine.Driver(app, method="POST", path=f"/v1/agents/{spine.AGENT}/recompile", payload=b"{}",
                                 token=spine.TOKEN).start()
                await asyncio.wait_for(d.task, 5)
                self.assertEqual(d.status, 405)
                for method, path, _ in spine._PLAIN_ROUTES:
                    app, locks, _, _, _ = spine._setup_run()
                    await locks[spine.AGENT].acquire()
                    with spine._plain_owners() as owners:
                        d = spine.Driver(app, method=method, path=path, payload=b"{}").start()
                        self.assertTrue(await spine.poll(lambda: len(owners) == 1))
                        d.task.cancel()
                        await asyncio.gather(d.task, return_exceptions=True)
                        locks[spine.AGENT].release()
                        await asyncio.gather(*owners, return_exceptions=True)
                self.assertEqual(writes.call_count, 0)
                self.assertEqual(turn_store.record_counts(self.path), {})

        asyncio.run(scenario())

    def test_failed_record_refuses_before_transport(self):
        self.assertTrue(hasattr(self.store, "begin_mutation"),
                        "dispatch intent must be durable before a Hands write")
        import test_letta_proxy_spine as spine
        async def direct_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)
        async def scenario():
            with mock.patch.object(spine.letta_proxy.httpx, "AsyncClient", spine.PlainRouteClient), \
                 mock.patch.object(asyncio, "to_thread", direct_thread), \
                 mock.patch.object(turn_store.TurnStore, "begin_mutation", side_effect=OSError("private failure")):
                for method, path, _ in spine._PLAIN_ROUTES:
                    app, locks, lease, *_ = spine._setup_run()
                    d = spine.Driver(app, method=method, path=path, payload=b"{}").start()
                    await asyncio.wait_for(d.task, 5)
                    self.assertEqual(d.status, 503)
                    self.assertEqual(spine._CUR.get("plain", []), [])
                    self.assertFalse(locks[spine.AGENT].locked())
                    self.assertEqual(lease.enters, lease.exits)
                    self.assertNotIn(b"private failure", b"".join(d.chunks))
        asyncio.run(scenario())

    def test_http_error_answer_does_not_fake_completion(self):
        self.assertTrue(hasattr(self.store, "begin_mutation"),
                        "dispatch intent must be durable before a Hands write")
        import test_letta_proxy_spine as spine
        async def direct_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)
        async def scenario():
            for status in (400, 429, 500):
                class ErrorClient(spine.PlainRouteClient):
                    async def request(self, method, url, content=None, headers=None):
                        return spine.httpx.Response(status, json={"detail": "synthetic"},
                                                   request=spine.httpx.Request(method, url))
                with mock.patch.object(spine.letta_proxy.httpx, "AsyncClient", ErrorClient), \
                     mock.patch.object(asyncio, "to_thread", direct_thread):
                    app, *_ = spine._setup_run()
                    d = spine.Driver(app, method="POST", path=f"/v1/agents/{spine.AGENT}/recompile", payload=b"{}").start()
                    await asyncio.wait_for(d.task, 5)
                    self.assertEqual(d.status, status)
                    rows = self.store.unresolved(spine.NAME)
                    self.assertEqual(len(rows), 0 if status == 400 else 1)
                    for row in rows:
                        self.store.settle_mutation(row.being, row.conversation_key,
                                                   row.turn_id, completed=False, unknown=True)
        asyncio.run(scenario())

    def test_settle_read_has_wall_clock_bound_and_discards_late_result(self):
        self.begin()
        release = threading.Event()
        finished = threading.Event()
        def slow_read(*args, **kwargs):
            release.wait(.3)
            finished.set()
            return self.retrieve(*args, **kwargs)
        with mock.patch.object(self.letta.agents, "retrieve", side_effect=slow_read), \
             mock.patch.object(turn_reconcile, "READ_TIMEOUT_S", .02):
            started = time.monotonic()
            report = self.reconcile()
            elapsed = time.monotonic() - started
        release.set()
        finished.wait(1)
        self.assertLess(elapsed, .15, "a trickling or stalled read must not pin recovery")
        self.assertEqual(report.remaining, 1)
        self.assertEqual(report.unreachable, 1)
        self.refused()


if __name__ == "__main__":
    unittest.main()
