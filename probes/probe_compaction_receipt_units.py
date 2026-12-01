#!/usr/bin/env python3
"""Uncertain manual compaction keeps the door closed (GPT 6.1 Sol finding 2).

Hermetic: private turn store, synthetic Letta, no live house. A lost compact
answer must leave a durable receipt the next lease refuses. Bounded: each fake
raises or stops after one call.
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from letta_client import APIStatusError

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import turn_lease  # noqa: E402
import turn_reconcile  # noqa: E402
import turn_store  # noqa: E402
import being_config  # noqa: E402
import manage_router  # noqa: E402
import probe_lifecycle  # noqa: E402
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


BEING = "compact-receipt"
AGENT = "agent-synthetic-compact"


class _Lost(Exception):
    pass


def _unknown():
    err = _Lost("lost")
    err._hearth_write_outcome_unknown = True
    return err


def _status_error(code=500):
    request = httpx.Request("POST", "http://127.0.0.1/summarize")
    response = httpx.Response(code, request=request)
    err = APIStatusError("summarizer down", response=response, body=None)
    err._hearth_write_outcome_unknown = True
    return err


class CompactionReceipts(unittest.TestCase):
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
        self.calls = []
        self.ids = ["m1", "m2", "m3"]
        self.messages = []

    def evidence(self, ids=None):
        ids = list(self.ids if ids is None else ids)
        return {
            "id_hashes": [turn_store.mutation_field_hash(i) for i in ids],
            "recent_hashes": [turn_store.mutation_field_hash(i) for i in ids[-3:]],
            "live_count": len(ids),
        }

    def begin(self, ids=None):
        return self.store.begin_mutation(
            "fixture", kind="compaction", fields=self.evidence(ids))

    def refused(self, being="fixture"):
        with self.assertRaises(turn_lease.LeaseUnresolved):
            with turn_lease.turn_lease(being, "lounge"):
                pass

    def admitted(self, being="fixture"):
        with turn_lease.turn_lease(being, "lounge"):
            pass

    def letta(self, ids, summaries=()):
        self.messages = list(summaries)

        def retrieve(agent_id, **kwargs):
            return SimpleNamespace(message_ids=list(ids), updated_at=None)

        def list_messages(agent_id=None, **kwargs):
            self.assertLessEqual(kwargs.get("limit") or 0, 8)
            return list(self.messages)

        return SimpleNamespace(agents=SimpleNamespace(
            retrieve=retrieve,
            messages=SimpleNamespace(list=list_messages)))

    def reconcile(self, letta, *, started=None):
        return turn_reconcile.Reconciler(
            store=self.store, letta=letta,
            resolve_agent_id=lambda _: AGENT,
            letta_started_at=(lambda: started)).reconcile_being("fixture")

    def finish(self, letta, *, started=None):
        return turn_reconcile.finish_checking(
            "fixture", store=self.store, letta=letta,
            resolve_agent_id=lambda _: AGENT,
            letta_started_at=(lambda: started))

    def _client(self, compact):
        outer = self

        class _Messages:
            def list(self, agent_id=None, limit=None, conversation_id=None, order=None):
                rows = [{"id": i} for i in outer.ids]
                return rows[:limit] if limit else rows

            def compact(self, agent_id=None, timeout=None):
                outer.calls.append("compact")
                outer.compact_wait = timeout
                return compact()

        class _Agents:
            blocks = SimpleNamespace(list=lambda agent_id=None: [])
            messages = _Messages()

            def retrieve(self, agent_id=None):
                return SimpleNamespace(
                    message_ids=list(outer.ids),
                    llm_config=SimpleNamespace(model_dump=lambda: {"model": "m"}),
                    embedding_config=None, system="",
                    compaction_settings=None)

        return SimpleNamespace(agents=_Agents())

    def _drive(self, compact, *, lease=None, path=None, body=None):
        beings = Path(self.tmp.name) / "beings"
        beings.mkdir(parents=True, exist_ok=True)
        (beings / f"{BEING}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active",
            "agent_id": AGENT, "name": BEING}), encoding="utf-8")

        class _LeaseBusy(Exception):
            pass

        class _Lease:
            LeaseBusy = _LeaseBusy

            def lease_busy(self, name):
                return False

            @contextlib.contextmanager
            def turn_lease(self, name, holder, *, blocking=False, **kw):
                yield SimpleNamespace(fd=None)

        class _Lock:
            def locked(self):
                return False

            async def acquire(self):
                return None

            def release(self):
                return None

        with mock.patch.object(being_config, "BEINGS_ROOT", beings), \
                mock.patch.object(manage_router, "_snapshot_gate",
                                  lambda *a, **k: ("snap-1", None)), \
                mock.patch.object(being_config, "resolve_within",
                                  side_effect=OSError("no weather")):
            router = manage_router.create_manage_router(
                client=self._client(compact), get_lock=lambda aid: _Lock(),
                lease=lease or _Lease(), beings_root=beings,
                probes_root=Path(self.tmp.name) / "probes",
                backups_root=Path(self.tmp.name) / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            return TestClient(app).post(
                f"/api/manage/agents/{BEING}/" + (path or "compaction/manual/apply"),
                json=body or {"confirm_name": BEING,
                              "confirm_phrase": f"COMPACT-NOW {BEING}"})

    def test_lost_answer_keeps_every_channel_closed(self):
        resp = self._drive(lambda: (_ for _ in ()).throw(_unknown()))
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json().get("outcome"), "unknown")
        detail = resp.json().get("detail") or ""
        self.assertLessEqual(len(detail), 197)
        self.assertIn("Finish checking", detail)
        self.assertIn("read", detail.lower())
        self.assertEqual(self.calls, ["compact"])
        self.refused(BEING)
        self.assertNotIn(b"m1", self.path.read_bytes())

    def test_receipt_failure_sends_nothing(self):
        with mock.patch.object(turn_store.TurnStore, "begin_mutation",
                                side_effect=OSError("private")):
            resp = self._drive(lambda: SimpleNamespace(
                num_messages_before=3, num_messages_after=4, summary="S"))
        self.assertEqual(self.calls, [])
        self.assertIs(resp.json().get("applied"), False)
        self.admitted(BEING)

    def test_unsettled_success_says_work_stays_paused(self):
        calls = {"n": 0}

        def settle(self, *args, **kwargs):
            calls["n"] += 1
            raise OSError("busy")

        def compact():
            self.ids = ["s", "m1", "m2", "m3"]
            return SimpleNamespace(num_messages_before=3, num_messages_after=4,
                                   summary="S")

        with mock.patch.object(turn_store.TurnStore, "settle_mutation", settle):
            resp = self._drive(compact)
        self.assertEqual(resp.status_code, 200, resp.text)
        warning = resp.json().get("warning") or ""
        self.assertIn("paused", warning.lower())
        self.assertEqual(calls["n"], 2)
        self.refused(BEING)

    def test_returned_compact_does_not_stay_open(self):
        def compact():
            self.ids = ["s1", "m1", "m2", "m3"]
            return SimpleNamespace(num_messages_before=3, num_messages_after=4,
                                   summary="S")
        resp = self._drive(compact)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json().get("applied"), True)
        self.admitted(BEING)
        # O4-07: the one compact call carries its own long, bounded wait (the
        # SDK's 60 s default made "could not tell" the normal result on a
        # large context), and the installed SDK takes that argument.
        import inspect
        from letta_client.resources.agents.messages import MessagesResource
        self.assertEqual(self.compact_wait, manage_router.MANUAL_COMPACT_WAIT_S)
        self.assertTrue(300 <= manage_router.MANUAL_COMPACT_WAIT_S <= 900)
        self.assertIn("timeout", inspect.signature(MessagesResource.compact).parameters)

    def test_received_error_does_not_pause(self):
        resp = self._drive(lambda: (_ for _ in ()).throw(_status_error(500)))
        body = resp.json()
        self.assertEqual(resp.status_code, 500)
        self.assertIs(body.get("applied"), False)
        self.assertNotIn("paused", (body.get("detail") or "").lower())
        self.admitted(BEING)

    def test_received_error_with_a_changed_buffer_does_not_pause(self):
        def compact():
            self.ids = ["s", "m2", "m3"]
            raise _status_error(400)
        resp = self._drive(compact)
        body = resp.json()
        self.assertIs(body.get("applied"), None)
        self.assertIn("not paused", (body.get("detail") or "").lower())
        self.assertNotIn("stays paused", (body.get("detail") or "").lower())
        self.assertNotIn("went through", (body.get("detail") or "").lower())
        self.admitted(BEING)

    def test_known_refusal_does_not_pause(self):
        resp = self._drive(lambda: (_ for _ in ()).throw(ValueError("refused")))
        self.assertIs(resp.json().get("applied"), False)
        self.admitted(BEING)

    def test_summary_proof_clears_without_a_restart(self):
        self.begin(["a", "b", "c", "d", "e"])
        row = self.store.unresolved("fixture")[0]
        self.store.abandon_mutation(row.being, row.conversation_key, row.turn_id)
        letta = self.letta(["s", "c", "d", "e"])
        self.assertEqual(self.reconcile(letta).remaining, 0)
        self.admitted()

    def test_unrelated_summary_does_not_reopen(self):
        # Sol finding 1: an old stored summary plus an appended non-summary
        # message is not this compaction. The door stays closed.
        self.begin()
        row = self.store.unresolved("fixture")[0]
        self.store.abandon_mutation(row.being, row.conversation_key, row.turn_id)
        letta = self.letta(
            ["m1", "m2", "m3", "appended-not-a-summary"],
            summaries=[SimpleNamespace(id="old-stored-summary",
                                       message_type="summary_message")])
        report = self.reconcile(letta)
        self.assertEqual(report.remaining, 1)
        self.refused()

    def test_shrunk_buffer_clears_without_a_summary_type(self):
        # 0.16.8 stores the summary as user_message. A finished compaction
        # shrinks the live buffer and puts the new id ahead of the kept tail.
        self.begin(["a", "b", "c", "d", "e"])
        row = self.store.unresolved("fixture")[0]
        self.store.abandon_mutation(row.being, row.conversation_key, row.turn_id)
        calls = []

        def list_messages(agent_id=None, **kwargs):
            calls.append(kwargs)
            raise AssertionError("summary list is not this compaction")

        letta = self.letta(["s", "c", "d", "e"])
        letta.agents.messages.list = list_messages
        self.assertEqual(self.reconcile(letta).remaining, 0)
        self.assertEqual(calls, [])
        self.admitted()

    def test_unchanged_buffer_stays_closed_until_letta_restarts(self):
        self.begin()
        row = self.store.unresolved("fixture")[0]
        self.store.abandon_mutation(row.being, row.conversation_key, row.turn_id)
        letta = self.letta(["m1", "m2", "m3"])
        self.assertEqual(self.reconcile(letta).remaining, 1)
        self.refused()
        result = self.finish(letta)
        self.assertEqual(result.result, "unproven")
        self.refused()
        started = time_after_abandon()
        self.assertEqual(self.reconcile(letta, started=started).remaining, 0)
        self.admitted()

    def test_finish_checking_sees_a_proven_buffer_without_a_restart(self):
        self.begin(["a", "b", "c", "d", "e"])
        row = self.store.unresolved("fixture")[0]
        self.store.abandon_mutation(row.being, row.conversation_key, row.turn_id)
        letta = self.letta(["s", "c", "d", "e"])
        result = self.finish(letta)
        self.assertEqual(result.result, "settled")
        self.assertIn("went through", result.message)
        self.admitted()

    def test_finish_checking_after_restart_clears_an_ambiguous_buffer(self):
        self.begin()
        row = self.store.unresolved("fixture")[0]
        self.store.abandon_mutation(row.being, row.conversation_key, row.turn_id)
        letta = self.letta(["m1", "m2", "other"])
        self.assertEqual(self.finish(letta).result, "unproven")
        self.refused()
        result = self.finish(letta, started=time_after_abandon())
        self.assertEqual(result.result, "released")
        self.assertNotIn("went through", result.message)
        self.assertIn("conversation", result.message)
        self.assertNotIn("settings", result.message)
        self.admitted()

    def test_survives_a_restart(self):
        code = """import sys; from pathlib import Path
sys.path.insert(0, sys.argv[1]); from turn_store import TurnStore, mutation_field_hash
ids = ["m1", "m2", "m3"]
TurnStore(Path(sys.argv[2])).begin_mutation("fixture", kind="compaction", fields={
    "id_hashes": [mutation_field_hash(i) for i in ids],
    "recent_hashes": [mutation_field_hash(i) for i in ids],
    "live_count": 3})
"""
        wrote = subprocess.run(
            [sys.executable, "-c", code,
             str(Path(turn_store.__file__).parent), str(self.path)],
            env=os.environ.copy(), capture_output=True, text=True, timeout=20)
        self.assertEqual(wrote.returncode, 0, wrote.stderr)
        ask = """import sys; from pathlib import Path
sys.path.insert(0, sys.argv[1]); import turn_lease
turn_lease.LEASES_DIR = Path(sys.argv[2])
try:
    with turn_lease.turn_lease("fixture", "lounge"):
        pass
except turn_lease.LeaseUnresolved:
    print("REFUSED")
else:
    print("ADMITTED")
"""
        asked = subprocess.run(
            [sys.executable, "-c", ask,
             str(Path(turn_lease.__file__).parent),
             str(turn_lease.LEASES_DIR)],
            env=os.environ.copy(), capture_output=True, text=True, timeout=20)
        self.assertEqual(asked.returncode, 0, asked.stderr)
        self.assertEqual(asked.stdout.strip(), "REFUSED")

    def test_a_probe_receipt_can_be_finished(self):
        probes = Path(self.tmp.name) / "probes"
        probes.mkdir()
        (probes / "fixture.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "probe",
            "agent_id": AGENT, "name": "fixture"}), encoding="utf-8")
        self.begin(["a", "b", "c", "d", "e"])
        row = self.store.unresolved("fixture")[0]
        self.store.abandon_mutation(row.being, row.conversation_key, row.turn_id)
        letta = self.letta(["s", "c", "d", "e"])
        with mock.patch.object(being_config, "BEINGS_ROOT", Path(self.tmp.name) / "beings"), \
                mock.patch.object(probe_lifecycle, "PROBES_DIR", probes):
            result = turn_reconcile.finish_checking(
                "fixture", store=self.store, letta=letta,
                resolve_agent_id=turn_reconcile.agent_id_or_none)
        self.assertEqual(result.result, "settled")
        self.admitted()

    def test_notice_names_compaction(self):
        self.begin()
        notice = turn_reconcile.mutation_notice(self.store, "fixture")
        self.assertIn("compaction", notice["message"].lower())
        self.assertNotIn("Hands", notice["message"])

    # ── a compaction hold and a Sleeptime hold open on the same being ──────
    # (integration review, MEDIUM). Finish checking owns the compaction only;
    # the Sleeptime setup is Repair's, and keeps the being paused.
    def begin_sleeptime(self):
        return self.store.begin_mutation("fixture", kind="sleeptime", fields={
            "phase": "fence", "profile": "inbox_only",
            "worker": "agent-synthetic-worker", "private_blocks": []})

    def kinds(self):
        return sorted(r.mutation_kind for r in self.store.unresolved("fixture"))

    def test_notice_names_both_holds_and_both_remedies(self):
        self.begin()
        self.begin_sleeptime()
        notice = turn_reconcile.mutation_notice(self.store, "fixture")
        for word in ("compaction", "Sleeptime", "Finish checking", "Repair"):
            self.assertIn(word, notice["message"])
        self.assertEqual(notice["state"], "needs_attention")
        self.assertNotIn("\n", notice["message"])
        self.assertNotIn("agent-synthetic-worker", notice["message"])

    def test_mixed_notice_offers_the_button_only_when_the_compaction_needs_it(self):
        self.begin()
        self.begin_sleeptime()
        early = turn_reconcile.mutation_notice(self.store, "fixture")
        self.assertIsNone(early["action"])
        # While the button is hidden the sentence says when it will appear; it
        # does not tell the Steward to press a button that is not there.
        self.assertIn("a Finish checking button appears", early["message"])
        self.assertNotIn("then press Finish checking", early["message"])
        self.assertIn("Repair", early["message"])
        row = next(r for r in self.store.unresolved("fixture")
                   if r.mutation_kind == "compaction")
        self.store.mutation_needs_attention(row, "unproven")
        notice = turn_reconcile.mutation_notice(self.store, "fixture")
        self.assertEqual(notice["action"], turn_reconcile.FINISH_CHECKING)
        self.assertIn("Repair", notice["message"])
        self.assertIn("then press Finish checking", notice["message"])
        self.assertNotIn("button appears", notice["message"])

    def test_finish_checking_is_named_as_a_press_only_once_the_button_shows(self):
        long = "n" * 24
        self.store.begin_mutation(long, kind="compaction", fields=self.evidence())
        early_notice = turn_reconcile.mutation_notice(self.store, long)
        early_refusal = turn_reconcile.pending_change_refusal(self.store, long)
        self.assertIsNone(early_notice["action"])
        self.assertNotIn("press Finish checking", early_notice["message"])
        self.assertIn("a Finish checking button appears", early_notice["message"])
        self.assertNotIn("press Finish checking", early_refusal)
        self.assertIn("Finish checking appears", early_refusal)
        self.assertLessEqual(len(early_refusal), 190)
        self.assertLessEqual(len(early_refusal), 197)
        self.store.begin_mutation(long, kind="sleeptime", fields={
            "phase": "fence", "profile": "inbox_only",
            "worker": "agent-synthetic-worker", "private_blocks": []})
        mixed = turn_reconcile.pending_change_refusal(self.store, long)
        self.assertNotIn("press Finish checking", mixed)
        self.assertIn("Finish checking appears", mixed)
        self.assertIn("Repair", mixed)
        self.assertLessEqual(len(mixed), 190)
        row = next(r for r in self.store.unresolved(long)
                   if r.mutation_kind == "compaction")
        self.store.mutation_needs_attention(row, "unproven")
        late_notice = turn_reconcile.mutation_notice(self.store, long)
        late_refusal = turn_reconcile.pending_change_refusal(self.store, long)
        self.assertEqual(late_notice["action"], turn_reconcile.FINISH_CHECKING)
        self.assertIn("press Finish checking", late_notice["message"])
        self.assertIn("press Finish checking", late_refusal)
        self.assertIn("Sleeptime needs Repair on its card.", late_refusal)
        self.assertLessEqual(len(late_refusal), 190)
        self.assertLessEqual(len(late_refusal), 197)
        # Hands change is the longer subject. The location must survive the
        # Well-Being Center's 197-character cut, and the sentence stays under 190.
        for key in self.store.unresolved(long):
            self.store.settle_mutation(
                key.being, key.conversation_key, key.turn_id,
                completed=False, unknown=True)
        self.store.begin_mutation(long, kind="patch", fields={"description": "synthetic"})
        self.store.begin_mutation(long, kind="sleeptime", fields={
            "phase": "fence", "profile": "inbox_only",
            "worker": "agent-synthetic-worker", "private_blocks": []})
        patch = next(r for r in self.store.unresolved(long)
                     if r.mutation_kind == "patch")
        self.store.mutation_needs_attention(patch, "unproven")
        hands = turn_reconcile.pending_change_refusal(self.store, long)
        self.assertIn("Hands change", hands)
        self.assertIn("Sleeptime needs Repair on its card.", hands)
        self.assertIn("on its card", hands[:197])
        self.assertLessEqual(len(hands), 190)

    def test_finish_checking_with_sleeptime_still_open_does_not_claim_release(self):
        cases = (("proven", ["a", "b", "c", "d", "e"], ["s", "c", "d", "e"], None),
                 ("after a restart", None, ["m1", "m2", "other"], "restart"))
        for label, before, after, started in cases:
            with self.subTest(label):
                self.begin(before)
                row = self.store.unresolved("fixture")[0]
                self.store.abandon_mutation(row.being, row.conversation_key, row.turn_id)
                key = self.begin_sleeptime()
                result = self.finish(self.letta(after), started=(
                    time_after_abandon() if started else None))
                self.assertEqual(self.kinds(), ["sleeptime"],
                                 "only the compaction is Finish checking's to settle")
                self.assertNotIn(result.result, ("settled", "released", "nothing"),
                                 "the Lounge reads those as: this being is free")
                self.assertNotEqual(result.code, 0)
                self.assertNotIn("can be used again", result.message)
                self.assertNotIn("pause is cleared", result.message)
                self.assertIn("compaction", result.message)
                self.assertIn("Repair", result.message)
                self.assertIn("paused", result.message)
                self.refused()
                self.store.settle_mutation(*key, completed=False, unknown=True)
                self.admitted()

    # ── the management guard's answer for a hold (integration review, LOW) ──
    # No turn is active: a recorded change is unfinished. The answer names
    # that change and its remedy, not "active ... try again in a moment".
    REAL_LEASE = SimpleNamespace(LeaseBusy=turn_lease.LeaseBusy,
                                 lease_busy=turn_lease.lease_busy,
                                 turn_lease=turn_lease.turn_lease)

    def hold(self, kind):
        fields = (self.evidence() if kind == "compaction" else {
            "phase": "fence", "profile": "inbox_only",
            "worker": "agent-synthetic-worker", "private_blocks": []})
        return self.store.begin_mutation(BEING, kind=kind, fields=fields)

    def refused_detail(self, resp, *, hold=True):
        self.assertEqual(resp.status_code, 409)
        body = resp.json()
        self.assertEqual((body.get("status"), body.get("applied")), ("refused", False))
        # `pending_change` means a hold with a Lounge notice; an interrupted
        # TURN has no such notice and is marked as what it is.
        self.assertEqual((body.get("pending_change"), body.get("turn_unresolved")),
                         (True, None) if hold else (None, True))
        detail = body.get("detail") or ""
        self.assertNotIn("\n", detail)       # the pages show the first line
        for raw in (AGENT, "agent-synthetic-worker", "mutation:"):
            self.assertNotIn(raw, detail)
        for wrong in ("is active", "mid-turn", "try again in a moment"):
            self.assertNotIn(wrong, detail)
        return detail

    def test_guard_detail_keeps_its_remedy_inside_the_pages_cut(self):
        # The Well-Being Center shows the first 197 characters of `detail`
        # (review round 2): the remedy must be inside that, for a long name.
        long_name = "a-being-with-a-long-name"
        self.assertEqual(len(long_name), 24)
        sleeptime = {"phase": "fence", "profile": "inbox_only",
                     "worker": "agent-synthetic-worker", "private_blocks": []}
        cases = (
            (("compaction",), ("compaction", "Finish checking")),
            (("patch",), ("Hands change", "Finish checking")),
            (("sleeptime",), ("Sleeptime", "Repair")),
            (("compaction", "sleeptime"), ("compaction", "Finish checking", "Repair")),
            (("recompile", "sleeptime"), ("Hands change", "Finish checking", "Repair")),
        )
        for kinds, words in cases:
            with self.subTest(kinds=kinds):
                keys = [self.store.begin_mutation(
                    long_name, kind=k, fields=(
                        self.evidence() if k == "compaction" else
                        sleeptime if k == "sleeptime" else {"description": "synthetic"}))
                    for k in kinds]
                import json as _json
                body = _json.loads(manage_router._pending_change_409(long_name).body)
                detail = body["detail"]
                self.assertLessEqual(len(detail), 190, detail)
                shown = detail if len(detail) <= 200 else detail[:197] + "…"
                for word in words + (long_name, "paused", "Nothing was changed"):
                    self.assertIn(word, shown)
                self.assertNotIn("\n", detail)
                self.assertNotIn("agent-synthetic-worker", detail)
                for key in keys:
                    self.store.settle_mutation(*key, completed=False, unknown=True)

    def test_refusal_reads_the_store_without_building_or_sweeping_it(self):
        # Kimi LOW (2026-10-11): the refusal used to construct a TurnStore,
        # whose constructor runs the house-wide retention sweep (it could
        # delete another being's old finished rows). It must only read — and
        # must not create a store that is not there.
        import json as _json
        self.hold("compaction")
        with mock.patch.object(turn_store.TurnStore, "__init__",
                               side_effect=AssertionError("constructed")), \
                mock.patch.object(turn_store.TurnStore, "cleanup",
                                  side_effect=AssertionError("swept")):
            body = _json.loads(manage_router._pending_change_409(BEING).body)
        self.assertIs(body.get("pending_change"), True)
        self.assertIn("compaction", body["detail"])
        absent = Path(self.tmp.name) / "none" / "turns.sqlite3"
        with mock.patch.dict(os.environ, {"HEARTH_TURN_STORE": str(absent)}):
            body = _json.loads(manage_router._pending_change_409(BEING).body)
        self.assertIs(body.get("turn_unresolved"), True)
        self.assertIn("interrupted", body["detail"])
        self.assertFalse(absent.parent.exists())

    def test_guard_names_an_open_compaction_not_an_active_turn(self):
        self.hold("compaction")
        detail = self.refused_detail(self._drive(lambda: None, lease=self.REAL_LEASE))
        self.assertIn("compaction", detail)
        self.assertIn("Finish checking", detail)
        self.assertIn(BEING, detail)
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.store.unresolved(BEING)), 1)

    def test_guard_names_an_unfinished_sleeptime_setup_not_an_active_turn(self):
        self.hold("sleeptime")
        detail = self.refused_detail(self._drive(lambda: None, lease=self.REAL_LEASE))
        self.assertIn("Sleeptime", detail)
        self.assertIn("Repair", detail)
        self.assertEqual(self.calls, [])

    def test_guard_says_an_interrupted_turn_is_being_checked(self):
        self.store.claim(BEING, "implicit", "t-lost", "hash-t-lost")
        self.store.mark_dispatched(BEING, "implicit", "t-lost", owner_pid=1,
                                   conversation_target="implicit",
                                   dispatch_hash=turn_store.dispatch_hash("synthetic"))
        detail = self.refused_detail(self._drive(lambda: None, lease=self.REAL_LEASE),
                                     hold=False)
        self.assertLessEqual(len(detail), 190)
        self.assertIn("interrupted", detail)
        self.assertIn("Nothing was changed", detail)
        self.assertEqual(self.calls, [])

    def test_a_held_flock_is_still_the_active_answer(self):
        with turn_lease.turn_lease(BEING, "lounge"):
            resp = self._drive(lambda: None, lease=self.REAL_LEASE)
        self.assertEqual(resp.status_code, 409)
        self.assertIn("is active", resp.json().get("detail") or "")
        self.assertNotIn("pending_change", resp.json())
        self.assertNotIn("turn_unresolved", resp.json())

    def test_sleeptime_repair_names_the_other_open_change(self):
        self.hold("sleeptime")
        self.hold("compaction")
        ran = []
        import sleeptime_manager
        with mock.patch.object(manage_router, "_persist_sleeptime_profile",
                               lambda *a, **k: True), \
                mock.patch.object(sleeptime_manager, "enable_sleeptime",
                                  lambda *a, **k: ran.append(1) or {}):
            resp = self._drive(lambda: None, lease=self.REAL_LEASE,
                               path="sleeptime/repair", body={"snapshot_id": "snap-1"})
        detail = self.refused_detail(resp)
        self.assertIn("compaction", detail)
        self.assertIn("Finish checking", detail)
        self.assertEqual(ran, [])
        self.assertEqual(len(self.store.unresolved(BEING)), 2)


def time_after_abandon():
    return datetime.now(timezone.utc).timestamp() + 10


if __name__ == "__main__":
    unittest.main()
