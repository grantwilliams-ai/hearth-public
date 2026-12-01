#!/usr/bin/env python3
"""turn_reconcile.py — settle crash-orphaned turns from Letta run evidence (OCT-02).

When the Hearth dies mid-turn (crash, OOM, `systemctl restart`) the kernel frees
the being's flock and the in-memory turn registry is gone, but the Letta run
keeps executing — abandoning a stream never stops a run (probed on the installed
0.16.8, 2026-10-03). The turn store keeps a receipt for every dispatched turn;
a receipt whose run was never seen to end is UNRESOLVED, and the turn lease
refuses every new turn and live mutation for that being until it is settled.

This module settles them, from evidence only:

Plain Hands PATCH/recompile receipts share this store and admission, but are
never generation runs. PATCH checks hashed fields against a fresh agent update
that moved past the stamp stored before the send; an unanswered rebuild has no
completion token. A manual compaction receipt is the same kind of record: the
installed summarize call returns no run id. On 0.16.8 a summary is stored as
user_message, not summary_message, so a summary list is not proof. The hold
clears as finished only when the in-context list itself changed the way this
compaction changes it (shrunk, new id ahead of the kept tail). A Letta start
after abandonment shows the call cannot still be rewriting. A Letta
process that started after transport abandonment settles an unproven write as
uncertain. After a bounded check they show attention, with ONE plain
action — "Finish checking" (the Lounge button, or --settle-mutations) — that
re-reads once, clears only with that same evidence and writes nothing to Letta.
No write is replayed.

  * run id known  -> runs.retrieve: created/running = still unresolved (checked
    again later). failed/cancelled = a failed turn, decided BEFORE any text is
    read: an interim sentence from a run that then failed is not its answer.
    completed = the run's own assistant messages are the turn's ORIGINAL answer
    (joined exactly as the live path joins them), so the existing status lookup
    and a same-turn_id resend return it — never a regeneration. A completed run
    with no assistant text completes empty when it stopped silently (end_turn /
    max_steps), and is failed otherwise. If the run's messages cannot be read
    to a verified end, the answer stays unrecovered (uncertain). A run Letta no
    longer has (404) is uncertain: nothing can still be executing under it, but
    whether a reply was written is unknown.
  * run id unknown (the crash came before the first event) -> adopt only on
    IDENTITY: a run in the turn's own conversation (the receipt records it),
    created at or after the dispatch stamp, not recorded for another turn, and
    whose leading user text reproduces the receipt's dispatch hash (a legacy
    row: the old request hash). One -> adopt it. Several -> uncertain unless one
    is still active (then wait). Something active in that conversation -> wait.
    NONE is not proof the request was never accepted (Letta may still publish
    its run): the turn stays unresolved — re-checked, never cleared by a list
    miss or a fixed wait — until a run appears and ends, or the Steward settles
    it deliberately (`turn_reconcile.py --cancel-stuck`).
  * Letta unreachable, or the being's agent id unreadable -> stays unresolved;
    the refusal continues; checked again later.

Never: an age cutoff as proof, a force-unlock, cancelling a run, or replaying
the request. Every Letta call is a read with a short timeout. The one
deliberate exception is the Steward's own command (bottom of this file):

    .venv/bin/python3 scripts/turn_reconcile.py --status
    .venv/bin/python3 scripts/turn_reconcile.py --cancel-stuck <being> --confirm <being>

— it cancels a being's stuck Letta runs and records its stuck turns failed,
only when the Steward runs it (docs/TURN_LIVENESS_NOTE.md).

The reconciler takes the being's turn lease (allow_unresolved=True,
non-blocking) only to prove no live owner is mid-turn — a held lease means the
owner is alive and will settle its own turn — and lets go before talking to
Letta, so a human turn meets the honest `turn_unresolved` refusal rather than a
busy one. Nothing else can start meanwhile: the unresolved row itself refuses
every other lease taker, and resolve() is conditional (two passes can never
both settle a turn).

Privacy (AGENTS §2.1): logs carry being names, outcome names and counts — never
run/agent ids, never message text.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import timezone
from typing import Any, Callable, NamedTuple

import conversation_history
import turn_lease
import turn_store

logger = logging.getLogger("hearth.turn_reconcile")
_UNRESOLVABLE_NOTED: set = set()   # names already warned about (once per process)

ACTIVE_RUN_STATUSES = frozenset({"created", "running"})
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled"})
# Mirrors server.SILENT_TURN_STOP_REASONS — the live path's definition of a turn
# the being deliberately ended without speaking (parity pinned by the converse
# spine, case X).
SILENT_STOP_REASONS = frozenset({"end_turn", "max_steps"})

READ_TIMEOUT_S = 15.0
# Timed-out read workers are read-only and cannot settle a receipt later. The
# slots bound only reads that are still INSIDE their wall-clock window: a read
# that times out gives its slot back at once (see _read_mutation_agent), so four
# hung reads can never block the recovery action.
_MUTATION_READ_SLOTS = threading.BoundedSemaphore(4)


def _compaction_buffer_proven(evidence: dict, current: list) -> bool:
    """True only when the live buffer is this compaction's own signature.

    The pre-image is the in-context ids hashed at dispatch. On 0.16.8 the
    summarizer inserts one new row and re-scopes message_ids: the live list
    shrinks, and that new id sits ahead of the tail that was kept. An
    appended message, an unchanged list, or a stored summary that is not one
    of those new live ids is not this compaction. No message body is read.
    """
    pre = evidence.get("id_hashes")
    recent = evidence.get("recent_hashes")
    live_count = evidence.get("live_count")
    if (not isinstance(pre, list) or not isinstance(recent, list)
            or isinstance(live_count, bool) or not isinstance(live_count, int)):
        return False
    if not recent or len(current) >= live_count:
        return False
    pre_set = set(pre)
    new_at = [i for i, h in enumerate(current) if h not in pre_set]
    if not new_at or not all(h in current for h in recent):
        return False
    first_kept = next((i for i, h in enumerate(current) if h in set(recent)), None)
    if first_kept is None:
        return False
    return all(i < first_kept for i in new_at)


def _read_mutation_agent(letta, agent_id: str):
    """Bound the whole read, not only HTTP inactivity; discard late answers."""
    if not _MUTATION_READ_SLOTS.acquire(blocking=False):
        raise TimeoutError("mutation read capacity busy")
    done = threading.Event()
    result = []
    # ONE token per read: the slot is given back exactly once, by whoever gets
    # there first. At the wall-clock timeout that is the CALLER, so a hung read
    # can never keep a slot the recovery action needs; the worker's late release
    # then finds the token spent and does nothing (it cannot over-release).
    token = {"held": True}
    token_lock = threading.Lock()

    def give_back():
        with token_lock:
            if not token["held"]:
                return
            token["held"] = False
        _MUTATION_READ_SLOTS.release()

    def read():
        try:
            client = (letta.with_options(max_retries=0)
                      if hasattr(letta, "with_options") else letta)
            result.append((client.agents.retrieve(
                agent_id, include=["agent.tools"], timeout=READ_TIMEOUT_S), None))
        except BaseException as exc:
            result.append((None, exc))
        finally:
            give_back()
            done.set()

    try:
        threading.Thread(target=read, name="hearth-mutation-read", daemon=True).start()
    except BaseException:
        give_back()
        raise
    if not done.wait(READ_TIMEOUT_S):
        give_back()          # the late body is discarded; its release is ignored
        raise TimeoutError("mutation read deadline reached")
    agent, error = result[0]
    if error is not None:
        raise error
    return agent
# The receipt is stamped just BEFORE the POST, so this turn's run is created at
# or after it (0.03-0.05 s later in the 0.16.8 probe, same host clock); a run
# created before the stamp is positively not this turn's. Time only narrows the
# search — identity (conversation + the sent text) decides.
RUN_LIST_LIMIT = 50
IDENTITY_CHECKS_MAX = 10      # candidate runs whose messages are read per pass
MESSAGE_PAGE_LIMIT = 100
MESSAGE_PAGES_MAX = 20
# A recovery pass (the being is already free) may walk a long run further to a
# VERIFIED end, so a budget-limited answer is still recovered later (Codex
# round 3, finding 4). Bounded work per pass all the same.
MESSAGE_PAGES_MAX_RECOVERY = 200

# Re-check a still-running (or unreachable) turn with growing delays until
# Letta's LLM read timeout (3,600 s) plus a margin has passed since dispatch;
# after that, stop polling — every later refusal wakes a fresh pass.
RECHECK_HORIZON_S = 3600 + 600
RECHECK_DELAYS_S = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0, 60.0)
# A held lease means a live owner; retry briefly (a momentary probe can hold
# the flock for a moment), then leave the turn to its owner.
LEASE_BUSY_RETRIES = 4


@dataclass
class PassReport:
    """One pass over one being. Names and counts only."""
    being: str
    lease_busy: bool = False
    resolved: dict = field(default_factory=dict)   # outcome name -> count
    running: int = 0
    unreachable: int = 0
    unproven: int = 0     # no run visible yet: never read as "nothing was sent"
    unrecovered: int = 0  # the run ended; its answer not yet read to a verified end
    remaining: int = 0
    oldest_dispatched_at: float | None = None
    attention: int = 0   # a plain write's bounded check could not prove completion

    @property
    def pending(self) -> bool:
        return (self.lease_busy or self.running > 0 or self.unreachable > 0
                or self.unproven > 0 or self.unrecovered > 0)


@dataclass(frozen=True)
class _Verdict:
    kind: str                    # "resolve" | "running" | "unreachable" | "run"
    outcome: str = ""
    state: str | None = None
    safe_status: str | None = None
    final_text: str | None = None
    message_ids: tuple = ()
    run_id: str | None = None    # a run adopted by time (never logged)


def legacy_request_hashes(text: str) -> tuple[str, str]:
    """The request hashes a pre-receipt converse turn would have stored for this
    user text — server._turn_request_hash over {message, no images, the gap-note
    flag off / on} (parity pinned by the converse spine). A legacy row carries
    nothing else that identifies its request."""
    out = []
    for skip in (False, True):
        body = {"message": text, "images": [], "skip_temporal_gap_note": skip}
        out.append(hashlib.sha256(json.dumps(
            body, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")).hexdigest())
    return out[0], out[1]


def _conversation_target(row) -> str | None:
    """Where the turn went: the receipt's record ("implicit" or a conversation
    id). A legacy row on the implicit key went to the implicit conversation; a
    legacy profile row's thread is UNKNOWN (None) — and unknown stays unknown:
    identical text is not conversation identity (Codex round 2, finding 3)."""
    target = getattr(row, "conversation_target", None)
    if target:
        return target
    return "implicit" if row.conversation_key == "implicit" else None


_UNKNOWN = object()   # a field the run's response did not carry at all


def _run_conversation(run) -> Any:
    """The run's conversation id (None/empty: the implicit conversation), or
    _UNKNOWN when the response did not carry the field (Codex confirming pass):
    OMITTED is not the implicit conversation's explicit null. An SDK model says
    which fields it was given through model_fields_set; a plain object through
    the attribute's absence."""
    fields_set = getattr(run, "model_fields_set", None)
    if isinstance(fields_set, (set, frozenset)):
        return (getattr(run, "conversation_id", None)
                if "conversation_id" in fields_set else _UNKNOWN)
    if not hasattr(run, "conversation_id"):
        return _UNKNOWN
    return getattr(run, "conversation_id", None)


def _same_conversation(run, target: str | None) -> bool:
    """Is the run PROVABLY in the turn's own conversation? An unknown target
    matches nothing — it is never a wildcard — and neither does a run whose
    conversation the response did not state."""
    if target is None:
        return False
    rc = _run_conversation(run)
    if rc is _UNKNOWN:
        return False
    return (not rc) if target == "implicit" else (rc == target)


def _status_code(exc: BaseException) -> int | None:
    code = getattr(exc, "status_code", None)
    return code if isinstance(code, int) else None


def _epoch(dt: Any) -> float | None:
    if dt is None:
        return None
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


# The kind sleeptime_manager.SetupHold records (kept literal: this module does
# not import the sleeptime engine).
SLEEPTIME_KIND = "sleeptime"


class Reconciler:
    def __init__(self, *, store, letta, resolve_agent_id: Callable[[str], str | None],
                 lease=turn_lease.turn_lease, log: logging.Logger | None = None,
                 letta_started_at: Callable[[], float | None] | None = None):
        self.store = store
        self.letta = letta
        self.resolve_agent_id = resolve_agent_id
        self.lease = lease
        self.log = log or logger
        # Epoch seconds when Letta's own process started, or None when it cannot
        # be read (the default). Restart must follow transport abandonment;
        # a restart after dispatch intent can ACCEPT that very write.
        self.letta_started_at = letta_started_at

    def _letta_restarted_since(self, row) -> bool:
        try:
            started = self.letta_started_at() if self.letta_started_at else None
        except Exception:
            return False
        return (row.mutation_abandoned_at is not None
                and isinstance(started, (int, float))
                and started > row.mutation_abandoned_at)

    # ── one pass ───────────────────────────────────────────────────────────
    def reconcile_being(self, being: str) -> PassReport:
        # An unfinished Sleeptime setup (kind "sleeptime") is never this pass's
        # to settle: a Letta restart proves only that its create is no longer
        # in flight, not that no worker exists. sleeptime_manager settles it
        # from Letta's state (Repair, the next apply, the reconcile at start);
        # until then it keeps the being paused, untouched here.
        unresolved = [r for r in self.store.unresolved(being)
                      if r.mutation_kind != SLEEPTIME_KIND]
        recoverable = self.store.recoverable(being)
        # Nothing to do: done, without touching the lease or Letta.
        if not unresolved and not recoverable:
            return PassReport(being)
        report = PassReport(being, remaining=len(unresolved))
        rows: list = []
        if unresolved:
            try:
                with self.lease(being, "reconcile", blocking=False,
                                allow_unresolved=True):
                    self.store.abandon_orphaned_mutations(being)
                    rows = [r for r in self.store.unresolved(being)
                            if r.mutation_kind != SLEEPTIME_KIND]
            except turn_lease.LeaseBusy:
                report.lease_busy = True   # a live owner settles its own turn
        # Ended-but-unrecovered turns need no lease: their runs are over.
        work = [(row, False) for row in rows] + [(row, True) for row in recoverable]
        if not work:
            return report
        report.oldest_dispatched_at = min(row.dispatched_at for row, _ in work)
        try:
            agent_id = self.resolve_agent_id(being)
        except Exception:
            agent_id = None
        if not agent_id:
            # A name with no readable manifest (often a since-deleted entity
            # with an old open row): nothing can be checked, so it stays
            # refused until the Steward settles it (--cancel-stuck). Said once
            # per name per process — health polls wake this pass every minute.
            report.unreachable = len(work)
            for row, _ in work:
                if row.mutation_kind and time.time() >= row.mutation_deadline:
                    self.store.mutation_needs_attention(row, "unreachable")
                    report.attention += 1
                    report.unreachable -= 1  # its bounded automatic wait is over
            if being not in _UNRESOLVABLE_NOTED:
                _UNRESOLVABLE_NOTED.add(being)
                if all(row.mutation_kind for row, _ in work):
                    # --cancel-stuck refuses while a Hands change is open: name
                    # the command that works (a name the house no longer has
                    # needs the same --no-being acknowledgement).
                    subject = _mutation_subject([row for row, _ in work])
                    self.log.warning("turn reconcile: %s has %d interrupted %s(s) "
                                     "but its agent could not be resolved "
                                     "— still refusing (settle deliberately with "
                                     "turn_reconcile.py --settle-mutations %s; for "
                                     "a name the house no longer has, add "
                                     "--no-being)", being, len(work), subject, being)
                else:
                    self.log.warning("turn reconcile: %s has %d unresolved turn(s) "
                                     "but its agent could not be resolved — still "
                                     "refusing (settle deliberately with "
                                     "turn_reconcile.py --cancel-stuck)", being,
                                     len(work))
            return report
        known = set(self.store.known_run_ids(being))
        # Turns whose run is unknown: a candidate run proven for one of them is
        # never adopted if it also proves out for another (Codex round 2,
        # finding 4) — which one it belongs to cannot be told.
        unknown = [row for row, _ in work if not row.run_id and not row.mutation_kind]
        resolved: Counter = Counter()
        for row, recovering in work:
            verdict = self._evaluate(row, agent_id, known, unknown,
                                     recovering=recovering)
            if row.mutation_kind and verdict.kind != "resolve":
                if time.time() >= row.mutation_deadline:
                    self.store.mutation_needs_attention(
                        row, "unreachable" if verdict.kind == "unreachable" else "unproven")
                    report.attention += 1
                    if not row.mutation_attention:
                        subject = ("compaction" if row.mutation_kind == "compaction"
                                   else "Hands change")
                        self.log.warning("%s: an interrupted %s needs "
                                         "attention; new work remains paused. "
                                         "Choose Finish checking in the Lounge, or "
                                         "run turn_reconcile.py --settle-mutations "
                                         "%s", being, subject, being)
                    continue
            if verdict.run_id:
                known.add(verdict.run_id)   # reserved for this turn, this pass
            if verdict.kind == "resolve":
                write = self.store.recover if recovering else self.store.resolve
                if write(row.being, row.conversation_key, row.turn_id,
                         state=verdict.state, safe_status=verdict.safe_status,
                         final_text=verdict.final_text,
                         message_ids=list(verdict.message_ids),
                         run_id=verdict.run_id):
                    resolved[verdict.outcome] += 1
            elif verdict.kind == "running":
                report.running += 1
                if verdict.run_id:   # adopted: check it directly next pass
                    self.store.record_run_id(row.being, row.conversation_key,
                                             row.turn_id, verdict.run_id)
            elif verdict.kind == "ended":
                # The run ended, but its answer could not be read to a verified
                # end (Codex round 3, finding 4): record the remote end — the
                # being is free — and keep the answer RECOVERABLE (run id
                # retained) for a later pass, which reads with a larger budget.
                report.unrecovered += 1
                if not recovering:
                    self.store.resolve(row.being, row.conversation_key, row.turn_id,
                                       state=verdict.state,
                                       safe_status=verdict.safe_status,
                                       run_id=verdict.run_id, recovered=False)
            elif verdict.kind == "unproven":
                report.unproven += 1
            else:
                report.unreachable += 1
        report.resolved = dict(resolved)
        report.remaining = len(self.store.unresolved(being))
        if resolved:
            self.log.info("turn reconcile: %s settled %s; still running %d, "
                          "unreachable %d", being, dict(resolved), report.running,
                          report.unreachable)
        elif report.unreachable:
            self.log.warning("turn reconcile: %s — Letta unreachable for %d "
                             "unresolved turn(s); still refusing", being,
                             report.unreachable)
        return report

    # ── evidence ───────────────────────────────────────────────────────────
    def _evaluate(self, row, agent_id: str, known: set,
                  unknown: list | tuple = (), *, recovering: bool = False) -> _Verdict:
        if row.mutation_kind == "compaction":
            return self._evaluate_compaction(row, agent_id)
        if row.mutation_kind:
            return self._evaluate_mutation(row, agent_id)
        try:
            run_id, adopted = row.run_id, None
            if not run_id:
                found = self._find_run(row, agent_id, known, unknown)
                if found.kind != "run":
                    return found
                run_id = adopted = found.run_id
            try:
                run = self.letta.runs.retrieve(run_id, timeout=READ_TIMEOUT_S)
            except Exception as e:
                if _status_code(e) == 404:
                    # A run Letta does not have frees the turn only when nothing
                    # is still active on the agent (Grok G1; agent-wide, Codex
                    # round 3): the id may not have been this turn's, and a 404
                    # alone proves nothing about the run that is.
                    if self._agent_active(agent_id):
                        return _Verdict("running")
                    return _Verdict("resolve", "run_missing", "uncertain",
                                    "turn_uncertain", run_id=adopted)
                raise
            status = getattr(run, "status", None)
            if status not in TERMINAL_RUN_STATUSES:
                return _Verdict("running", run_id=adopted)
            if status in ("failed", "cancelled"):
                # Before any text: an interim sentence ("I will check that")
                # from a run that then failed or was cancelled is not the
                # finished answer. The turn failed; nothing is replayed.
                return _Verdict("resolve", status, "failed", "turn_failed",
                                run_id=adopted)
            if turn_store.is_producer_key(row.conversation_key):
                # A Hands / Session / day generation: nobody replays it by turn
                # id, so its run ending is the whole of the evidence — no reply
                # text is read or stored for it.
                return _Verdict("resolve", "completed", "completed", "completed",
                                run_id=adopted)
            text, ids, verified = self._assistant_text(
                run_id, MESSAGE_PAGES_MAX_RECOVERY if recovering else MESSAGE_PAGES_MAX)
            if not verified:
                # The run ended, but its messages could not be read to a
                # verified end (too long for the page budget, or a cursor
                # failure): never a prefix certified as the whole answer — and
                # never the answer given up either (Codex round 3, finding 4):
                # the turn is ENDED and stays recoverable for a later pass.
                return _Verdict("ended", "unverified_result", "uncertain",
                                "turn_uncertain", run_id=adopted)
            if ids:
                return _Verdict("resolve", "completed", "completed", "completed",
                                final_text=text, message_ids=tuple(ids), run_id=adopted)
            if status == "completed" and \
                    str(getattr(run, "stop_reason", "") or "") in SILENT_STOP_REASONS:
                return _Verdict("resolve", "completed_silent", "completed", "completed",
                                final_text="", run_id=adopted)
            return _Verdict("resolve", "failed", "failed", "turn_failed", run_id=adopted)
        except Exception as e:
            return _Verdict("unreachable", type(e).__name__)

    def _evaluate_mutation(self, row, agent_id: str) -> _Verdict:
        """Read-only settlement, bounded per pass; never a generation run.

        PATCH: proven only when the proxy stored a pre-send image under the
        lease (the agent's update stamp, and that the sent fields did NOT yet
        match), the persisted stamp has since moved PAST that image, and every
        sent field now matches. A write whose fields already matched when it was
        recorded (a no-op, a tool re-send), one with no pre-send image (a crash
        before it was read), a stamp that did not move, a missing field and an
        empty PATCH prove nothing: anything else bumping the stamp cannot make a
        never-sent write look completed.

        Recompile: the agent row has no rebuild-completion token (the installed
        SDK returns the OLD prompt). A successful reread proves reachability,
        not completion.

        Either kind: when Letta's own process started AFTER the sender durably
        abandoned dispatch (and the read succeeded), it cannot still be applying
        it: settled UNCERTAIN, never as success. Otherwise: wait boundedly, then
        surface attention and keep admission closed. Finish checking reruns
        this same predicate; it cannot override it. Never retry the write.
        """
        try:
            agent = _read_mutation_agent(self.letta, agent_id)
            if row.mutation_kind == "patch" and self._patch_proven(row, agent):
                return _Verdict("resolve", "mutation_completed", "completed",
                                "mutation_completed")
            if self._letta_restarted_since(row):
                return _Verdict("resolve", "mutation_uncertain", "uncertain",
                                "mutation_uncertain")
            return _Verdict("unproven")
        except Exception:
            return _Verdict("unreachable")

    def _evaluate_compaction(self, row, agent_id: str) -> _Verdict:
        """The installed summarize call returns no run id (CompactionResponse
        is counts plus summary text). Proof is this compaction's own change
        to the in-context list, or a Letta start after abandonment.

        Finished, and only then: the live list shrank after the dispatch-time
        pre-image, a new id sits ahead of the kept tail, and the recorded
        recent ids are still there. That is how 0.16.8 re-scopes message_ids
        (a summary is inserted as user_message and older ids leave the live
        pointer; measured 12 → 10). A stored summary that is not one of those
        new live ids is not this compaction, and summary_message is not
        written on 0.16.8, so no message list is consulted.

        Never still rewriting: Letta's process started after abandonment. An
        unchanged buffer then means the call did not write. A changed buffer
        that is not this signature is not success either — uncertain, and
        the Steward looks before using the being. An unchanged buffer with no
        restart is not proof: the summarizer may still be writing.
        """
        try:
            agent = _read_mutation_agent(self.letta, agent_id)
            evidence = json.loads(row.mutation_hashes or "{}")
            if not isinstance(evidence, dict):
                evidence = {}
            ids = list(getattr(agent, "message_ids", None) or [])
            current = [turn_store.mutation_field_hash(str(i)) for i in ids]
            pre = evidence.get("id_hashes")
            if isinstance(pre, list) and current == list(pre) and self._letta_restarted_since(row):
                return _Verdict("resolve", "mutation_uncertain", "uncertain",
                                "mutation_uncertain")
            if _compaction_buffer_proven(evidence, current):
                return _Verdict("resolve", "mutation_completed", "completed",
                                "mutation_completed")
            if self._letta_restarted_since(row):
                return _Verdict("resolve", "mutation_uncertain", "uncertain",
                                "mutation_uncertain")
            return _Verdict("unproven")
        except Exception:
            return _Verdict("unreachable")

    @staticmethod
    def _patch_proven(row, agent) -> bool:
        expected = json.loads(row.mutation_hashes or "{}")
        if (not expected or row.mutation_pre_updated is None
                or row.mutation_pre_matched is None or row.mutation_pre_matched):
            return False
        updated = turn_store.stamp_epoch(getattr(agent, "updated_at", None))
        if updated is None or updated <= row.mutation_pre_updated:
            return False
        data = (agent.model_dump(mode="json") if hasattr(agent, "model_dump")
                else vars(agent))
        return turn_store.agent_fields_match(data, expected)

    def _find_run(self, row, agent_id: str, known: set,
                  unknown: list | tuple = ()) -> _Verdict:
        """The run behind a turn whose run id was never recorded — adopted only
        on IDENTITY: in the turn's own conversation, created at or after the
        dispatch stamp (a run from before it is positively not this turn's), not
        already recorded for another turn, and carrying exactly the text that
        was sent. A nearby run alone is never the answer."""
        if _conversation_target(row) is None:
            # A legacy profile row: the thread it went to was never recorded,
            # so no run can be proven to be this turn's. It stays for the
            # Steward's deliberate --cancel-stuck.
            return _Verdict("unproven")
        active = list(self.letta.runs.list(agent_id=agent_id, active=True,
                                           limit=RUN_LIST_LIMIT,
                                           timeout=READ_TIMEOUT_S).items)
        recent = list(self.letta.runs.list(agent_id=agent_id, order="desc",
                                           limit=RUN_LIST_LIMIT,
                                           timeout=READ_TIMEOUT_S).items)
        target = _conversation_target(row)
        here = {}
        conv_unknown = False
        for run in recent + active:
            rid = getattr(run, "id", None)
            if not rid or rid in known:
                continue
            if _run_conversation(run) is _UNKNOWN:
                # Its conversation was not stated (Codex confirming pass): it is
                # neither adopted nor excluded as proven unrelated. If it could
                # still be this turn's run (created at or after the stamp, or at
                # an unreadable time), the identity search is incomplete.
                created = _epoch(getattr(run, "created_at", None))
                if created is None or created >= row.dispatched_at:
                    conv_unknown = True
                continue
            if _same_conversation(run, target):
                here[rid] = run
        cands = []
        untimed = False
        for run in here.values():
            created = _epoch(getattr(run, "created_at", None))
            if created is None:
                # Its place relative to the stamp cannot be proven, so it may be
                # this turn's run (Codex round 4, finding 2): never dropped as
                # though its exclusion were proven — the search is incomplete.
                untimed = True
            elif created >= row.dispatched_at:
                cands.append((created, run))
        cands.sort(key=lambda c: c[0])
        # Is the search COMPLETE (Codex round 3, finding 3)? Only then can one
        # match be the ONLY matching run. It is not when there are more
        # candidates than the identity budget reads, or when the listing is a
        # full page that never reached back to the stamp (runs between the stamp
        # and its oldest entry were never seen). Bounded work per pass; an
        # incomplete search never certifies a unique answer.
        listed = [_epoch(getattr(run, "created_at", None)) for run in recent]
        reaches_stamp = (len(recent) < RUN_LIST_LIMIT
                         or any(c is not None and c < row.dispatched_at
                                for c in listed))
        complete = (reaches_stamp and len(cands) <= IDENTITY_CHECKS_MAX
                    and not untimed and not conv_unknown)
        matches = [run for _, run in cands[:IDENTITY_CHECKS_MAX]
                   if self._carries_request(row, run.id)]
        active_page_full = len(active) >= RUN_LIST_LIMIT
        # Admission safety is AGENT-wide (Codex round 3, finding 2): the floor
        # is one active request per agent, across all its conversations, so
        # every active run observed counts — the conversation filter above
        # serves only the answer's identity.
        # A run is POSSIBLY active unless it carries explicit terminal evidence
        # (Codex round 4, finding 1): a null, absent or unrecognised status
        # never proves it ended — the SDK declares status Optional — so every
        # row the active query returns starts from "possibly active".
        agent_active = [getattr(run, "id", None) for run in recent + active
                        if getattr(run, "status", None) not in TERMINAL_RUN_STATUSES]

        def still_running(exempt: frozenset = frozenset()) -> bool:
            # Before ANY settlement of a turn whose run is unknown (Grok G2;
            # Codex round 3, finding 1): nothing else observed may still be
            # active — an untracked run still going (a Hands run in flight at an
            # upgrade, a run whose id was never stored) must not be overlapped —
            # and a FULL active page may hide one, so it counts as active. Only
            # an IDENTIFIED matched run is exempt; a row without a readable id
            # is never assumed to be the match.
            if active_page_full:
                return True
            return any(rid is None or rid not in exempt for rid in agent_active)

        if len(matches) == 1:
            match = matches[0]
            if still_running(exempt=frozenset({match.id})):
                return _Verdict("running")
            if not complete:
                return _Verdict("unproven")   # another match may lie unread
            if self._also_matches_another(row, match, unknown):
                return _Verdict("unproven")   # two turns, one run: never a guess
            return _Verdict("run", run_id=match.id)
        if len(matches) > 1:
            # The same request in two runs (a duplicate dispatch): which one is
            # the answer cannot be told. Wait while anything still runs; then
            # the result is uncertain — never a guess.
            if still_running():
                return _Verdict("running")
            return _Verdict("resolve", "ambiguous", "uncertain", "turn_uncertain")
        if still_running():
            return _Verdict("running")   # something still runs
        # No run proven to be this turn's is NOT proof the request was never
        # accepted: Letta may yet publish it. Stay unresolved until positive
        # evidence (the run appearing and ending) — or the Steward's deliberate
        # --cancel-stuck. Never a list miss, never a fixed wait.
        return _Verdict("unproven")

    def _also_matches_another(self, row, run, unknown) -> bool:
        """Would this run ALSO prove out as the run of another open turn whose
        run is unknown — its conversation, created at or after its stamp, and
        carrying its text? Then neither turn can claim it."""
        created = _epoch(getattr(run, "created_at", None))
        for other in unknown:
            if (other.being, other.conversation_key, other.turn_id) == (
                    row.being, row.conversation_key, row.turn_id):
                continue
            target = _conversation_target(other)
            if target is None or not _same_conversation(run, target):
                continue
            if created is None or created < other.dispatched_at:
                continue
            if self._carries_request(other, run.id):
                return True
        return False

    def _agent_active(self, agent_id: str) -> bool:
        """Is any run of this agent possibly still going, in ANY conversation
        (one active request per agent)? Every row the active query returns
        counts unless its status is explicitly terminal — a null, absent or
        unknown status proves nothing (Codex round 4, finding 1). A full page
        counts as possibly active (the listing may be truncated)."""
        active = list(self.letta.runs.list(agent_id=agent_id, active=True,
                                           limit=RUN_LIST_LIMIT,
                                           timeout=READ_TIMEOUT_S).items)
        if len(active) >= RUN_LIST_LIMIT:
            return True
        return any(getattr(run, "status", None) not in TERMINAL_RUN_STATUSES
                   for run in active)

    def _carries_request(self, row, run_id: str) -> bool:
        """Does this run carry exactly the request the turn sent? Its leading
        user messages (Hearth notes aside) are compared, as hashes, with the
        receipt's dispatch hash — or, for a legacy row that has none, with the
        request hash the old code stored."""
        page = list(self.letta.runs.messages.list(
            run_id, order="asc", limit=MESSAGE_PAGE_LIMIT,
            timeout=READ_TIMEOUT_S).items)
        for msg in page:
            if getattr(msg, "message_type", None) != "user_message":
                continue
            if conversation_history.is_hearth_note(msg):
                continue
            text = conversation_history.message_text(msg)
            if row.dispatch_hash:
                if turn_store.dispatch_hash(text) == row.dispatch_hash:
                    return True
            elif row.request_hash and row.request_hash in legacy_request_hashes(text):
                return True
        return False

    def _run_messages(self, run_id: str,
                      pages_max: int | None = None) -> tuple[list, bool]:
        """All of a run's messages, oldest first, and whether the walk reached a
        VERIFIED end — a page shorter than the limit (an empty one included).
        A full page whose last row carries no id (no cursor), a page repeating
        rows already seen (the cursor was not honoured), or the page budget
        running out leave `verified` False: the caller must never treat that
        prefix as the whole run."""
        rows: list = []
        seen: set = set()
        after = None
        for _ in range(pages_max or MESSAGE_PAGES_MAX):
            kw: dict = {"order": "asc", "limit": MESSAGE_PAGE_LIMIT,
                        "timeout": READ_TIMEOUT_S}
            if after:
                kw["after"] = after
            page = list(self.letta.runs.messages.list(run_id, **kw).items)
            fresh = [m for m in page if getattr(m, "id", None) not in seen]
            if len(fresh) < len(page):
                return rows, False            # the cursor was not honoured
            rows.extend(fresh)
            if len(page) < MESSAGE_PAGE_LIMIT:
                return rows, True             # the verified end of the run
            seen.update(getattr(m, "id", None) for m in fresh)
            after = getattr(page[-1], "id", None)
            if not after:
                return rows, False            # a full page with no cursor
        return rows, False                    # the page budget ran out

    def _assistant_text(self, run_id: str,
                        pages_max: int | None = None) -> tuple[str, list[str], bool]:
        """The run's assistant messages, first occurrence of each id, oldest
        first, joined with a blank line — the live path's canonical text — and
        whether the run's message list was read to a verified end."""
        rows, verified = self._run_messages(run_id, pages_max)
        ids: list[str] = []
        texts: list[str] = []
        for msg in rows:
            if getattr(msg, "message_type", None) != "assistant_message":
                continue
            mid = getattr(msg, "id", None)
            if mid in ids:
                continue
            ids.append(mid)
            texts.append(conversation_history.message_text(msg))
        return "\n\n".join(texts), ids, verified


async def reconcile_until_settled(reconciler, being: str, *,
                                  sleep=asyncio.sleep,
                                  clock: Callable[[], float] = time.time) -> PassReport:
    """Run passes for one being until nothing is pending, re-checking with
    growing delays. Bounded: a still-running or unreachable turn is polled only
    until RECHECK_HORIZON_S after its dispatch, a held lease only
    LEASE_BUSY_RETRIES times. Each pass runs in a worker thread."""
    attempt = 0
    busy = 0
    while True:
        report = await asyncio.to_thread(reconciler.reconcile_being, being)
        if not report.pending:
            return report
        if report.lease_busy:
            busy += 1
            if busy > LEASE_BUSY_RETRIES:
                return report
        elif (report.oldest_dispatched_at is not None
                and clock() - report.oldest_dispatched_at > RECHECK_HORIZON_S):
            return report
        await sleep(RECHECK_DELAYS_S[min(attempt, len(RECHECK_DELAYS_S) - 1)])
        attempt += 1


# ── the Steward's deliberate path (CLI) ──────────────────────────────────────
# Never run automatically. For a being whose turn will not settle on its own:
# a run Letta keeps reporting as running long after it should have ended, a
# turn with no run to be found (the rare crash between the receipt's stamp and
# the POST, or an old open row from before OCT-02), or a name that no longer
# exists (a deleted being or probe). It cancels the being's still-running Letta
# runs (Letta's own cancel, probed on 0.16.8: a running run goes to
# `cancelled`), waits for them to stop, and records the stuck turns as failed —
# it never regenerates or resends. A name with NO configuration in the house is
# settled only with the extra --no-being acknowledgement, and only when Letta
# has no agent by that name (the provisioner names every agent after its being).

CANCEL_WAIT_S = 60.0
CANCEL_POLL_S = 1.0
CANCEL_CONFIRM_S = 2.0   # the pause before the second look (Grok G4)


def _kind(row) -> str:
    if getattr(row, "legacy", False):
        return "an older Hearth (before receipts)"
    if turn_store.is_producer_key(row.conversation_key):
        return row.conversation_key.split(":", 1)[1]
    return "the Lounge or Telegram"


def _ago(seconds: float) -> str:
    minutes = int(max(0.0, seconds) // 60)
    if minutes < 1:
        return "under a minute ago"
    if minutes < 120:
        return f"{minutes} minute(s) ago"
    return f"{minutes // 60} hour(s) ago"


# The ONE action the Steward is offered for an interrupted Hands change or
# an interrupted compaction. The Lounge shows it as a button; every sentence
# that names it names this label.
FINISH_CHECKING = "Finish checking"


def _mutation_subject(rows) -> str:
    kinds = {getattr(r, "mutation_kind", None) for r in rows}
    if kinds == {"compaction"}:
        return "compaction"
    return "Hands change"


SLEEPTIME_NOTICE = ("This being is paused because a Sleeptime setup did not "
                    "finish, so a worker may exist. Nothing new was sent. Press "
                    "Repair on its Sleeptime card in the Well-Being Center.")


def mutation_notice(store, being: str) -> dict | None:
    """Steward-facing words only; no receipt identity or private field values."""
    every = [r for r in store.unresolved(being) if r.mutation_kind]
    rows = [r for r in every if r.mutation_kind != SLEEPTIME_KIND]
    if not rows:
        if every:
            # An unfinished Sleeptime setup: Repair settles it, not Finish
            # checking (which would only re-read and could never clear it).
            return {"state": "needs_attention", "message": SLEEPTIME_NOTICE,
                    "action": None}
        return None
    subject = _mutation_subject(rows)
    attention = any(r.mutation_attention or time.time() >= r.mutation_deadline for r in rows)
    if len(every) > len(rows):
        # Both are open: each has its own remedy, and settling one leaves the
        # other holding the being. Name both (integration review, MEDIUM).
        # The button is offered only when the checked change needs it — so
        # the sentence names the button as something to press only then, and
        # before that says when it will appear (it used to say "press Finish
        # checking" while the button was still hidden).
        remedy = ("if it does not, restart Letta and then press Finish "
                  "checking in this being's Lounge." if attention else
                  "if it has not after about two minutes, a Finish checking "
                  "button appears in this being's Lounge: restart Letta, then "
                  "press it.")
        return {"state": "needs_attention",
                "message": f"This being is paused for two reasons: an interrupted "
                           f"{subject} is being checked, and a Sleeptime setup did "
                           f"not finish. Nothing new was sent. The {subject} clears "
                           f"by itself when it can be confirmed; {remedy} "
                           "Sleeptime needs Repair on its Sleeptime "
                           "card in the Well-Being Center. The being stays paused "
                           "until both are done.",
                "action": FINISH_CHECKING if attention else None}
    if attention:
        return {"state": "needs_attention",
                "message": f"This being's interrupted {subject} needs attention, "
                           "and new work is paused. Nothing new was sent. It clears "
                           "by itself when the change can be confirmed. If it does "
                           "not, restart Letta and then press Finish checking in "
                           "this being's Lounge.",
                "action": FINISH_CHECKING}
    return {"state": "checking",
            "message": "This being is busy while the house checks an interrupted "
                       f"{subject}. Nothing new was sent. It clears by itself "
                       "when the change can be confirmed. If it has not after about "
                       "two minutes, a Finish checking button appears in this being's "
                       "Lounge: restart Letta, then press it.",
            "action": None}


# O2-02: how long an interrupted turn may sit before the refusal stops saying
# "try again shortly" and names the state and the Steward's remedy. Longer than
# an ordinary recovery pass; a slow local answer the house lost sight of is
# covered by the sentence itself ("still working on a long answer: wait").
STUCK_TURN_AFTER_S = 300.0


def stuck_turn_command(being: str) -> str:
    """The Steward's exact command for a turn that has stayed unsettled — the
    one stuck_turn_notice names. One place, so a refusal can also carry it as
    its own field: a surface that shortens long text shows this whole, where
    it can be copied, and never cuts it part-way."""
    return (".venv/bin/python3 scripts/turn_reconcile.py "
            f"--cancel-stuck {being} --confirm {being}")


def stuck_turn_notice(store, being: str, *,
                      clock: Callable[[], float] = time.time,
                      after_s: float = STUCK_TURN_AFTER_S) -> str | None:
    """The refusal for a being whose interrupted TURN has stayed unsettled past
    `after_s` — None before that, and None when no turn is waiting (a hold has
    its own words, mutation_notice).

    It says only what the house's own receipt proves — how long ago the turn
    was sent, and whether the house recorded a Letta run for it. This function
    does not ask Letta, so it never words what Letta shows. The Steward's
    command comes first (some surfaces show only the first 197 characters of
    a refusal; for a name over 10 characters that cuts the command, so the
    refusal also carries it whole in its own `command` field —
    stuck_turn_command — and the pages show that), and nothing is promised
    of the command beyond what it does:
    it can end with the turn still running and nothing settled. Names, ages
    and the command only — never ids, never text."""
    rows = [r for r in store.unresolved(being) if not r.mutation_kind]
    if not rows:
        return None
    now = clock()
    age = now - min(r.dispatched_at for r in rows)
    if age < after_s:
        return None
    known = sum(1 for r in rows if r.run_id)
    if known == len(rows):
        fact = "The house recorded a Letta run for that turn"
    elif known == 0:
        fact = ("The house never recorded a Letta run for that turn (it may "
                "not have been taken up)")
    else:
        fact = "The house recorded a Letta run for only some of those turns"
    return (
        f"{being} is paused: a turn sent {_ago(age)} has not settled. If "
        f"it does not clear, run {stuck_turn_command(being)} "
        "in a terminal in the hearth-dev folder. Nothing new was sent. "
        f"{fact}. The house is already checking it, and waiting is right if "
        "the model may still be working on a long answer. The command asks "
        "Letta about that turn, stops it if it is still running, and records "
        "how it ended. If the command says the turn is still running, nothing "
        f"was settled and {being} stays paused — run it again in a few "
        f"minutes. When it says {being} is free again, send your message "
        "again.")


def pending_change_refusal(store, being: str) -> str | None:
    """One short sentence for a management refusal while a hold is open (None:
    no hold). The Well-Being Center shows only the first 197 characters of a
    refusal, so the kind and its remedy come first and the whole sentence
    stays under 190 for a name of up to 24 characters. No ids, no values."""
    every = [r for r in store.unresolved(being) if r.mutation_kind]
    rows = [r for r in every if r.mutation_kind != SLEEPTIME_KIND]
    if not every:
        return None
    if not rows:
        return (f"{being} is paused: a Sleeptime setup did not finish. Press "
                "Repair on its Sleeptime card. Nothing was changed.")
    subject = _mutation_subject(rows)
    attention = any(
        r.mutation_attention or time.time() >= r.mutation_deadline for r in rows)
    if len(every) > len(rows):
        if attention:
            return (f"{being} is paused: an earlier {subject} is still being "
                    "checked; if not, press Finish checking in its Lounge, and "
                    "Sleeptime needs Repair on its card. Nothing was changed.")
        return (f"{being} is paused: an earlier {subject} is being checked. "
                "Finish checking appears in its Lounge after two minutes, and "
                "Sleeptime needs Repair. Nothing was changed.")
    if attention:
        return (f"{being} is paused: an earlier {subject} is still being checked. "
                "It clears by itself; if not, press Finish checking in its Lounge. "
                "Nothing was changed.")
    return (f"{being} is paused: an earlier {subject} is being checked. It "
            "clears by itself; if not, Finish checking appears in its Lounge "
            "after two minutes. Nothing was changed.")


def status_lines(store, *, clock: Callable[[], float] = time.time,
                 has_configuration: Callable[[str], bool] | None = None) -> list[str]:
    """Plain words: every being with a waiting turn — names, counts, ages and
    whether Letta's run is known. Never ids, never text. With
    `has_configuration`, a name the house has no configuration for (a deleted
    being or probe) is marked, with the deliberate way to settle it."""
    now = clock()
    waiting: dict[str, list] = {}
    for row in store.unresolved():
        waiting.setdefault(row.being, []).append(row)
    recovering: Counter = Counter(row.being for row in store.recoverable())
    if not waiting and not recovering:
        return ["No being is waiting on an unresolved turn."]
    lines = []
    for being in sorted(set(waiting) | set(recovering)):
        rows = waiting.get(being, [])
        setups = [r for r in rows if r.mutation_kind == SLEEPTIME_KIND]
        mutations = [r for r in rows if r.mutation_kind and r not in setups]
        rows = [r for r in rows if not r.mutation_kind]
        if setups:
            lines.append(f"{being}: a Sleeptime setup did not finish (a worker may "
                         "exist); new work stays paused. Press Repair on its "
                         "Sleeptime card in the Well-Being Center.")
        if mutations:
            attention = any(r.mutation_attention or now >= r.mutation_deadline
                            for r in mutations)
            action = (f"Finish checking (in the Lounge, or --settle-mutations {being})."
                      if attention else f"Check again: --check-mutations {being}.")
            subject = _mutation_subject(mutations)
            lines.append(f"{being}: {subject} {'needs attention' if attention else 'being checked'} "
                         "— the answer was lost; new work stays paused. " + action)
        if rows:
            known = sum(1 for r in rows if r.run_id)
            lines.append(
                f"{being}: refused — {len(rows)} turn(s) whose run has not been seen "
                f"to end (oldest sent {_ago(now - min(r.dispatched_at for r in rows))}; "
                f"from {', '.join(sorted({_kind(r) for r in rows}))}; Letta's run known "
                f"for {known} of {len(rows)}).")
            if has_configuration is not None and not has_configuration(being):
                lines.append(
                    f"{being}: the house has no configuration for this name (a deleted "
                    "being or probe?). If it no longer exists, settle it with "
                    f"--cancel-stuck {being} --confirm {being} --no-being.")
        if recovering.get(being):
            lines.append(f"{being}: {recovering[being]} finished turn(s) whose answer is "
                         "still being recovered (the being is free).")
    return lines


@contextlib.contextmanager
def _already_held(*_args, **_kwargs):
    """The lease, for a pass made while --cancel-stuck already holds it."""
    yield


class FinishResult(NamedTuple):
    """What "Finish checking" found: an exit code for the command line, a short
    result name for the Lounge, and the plain words the Steward is shown."""
    code: int
    # settled | released | nothing | busy | unreachable | refused | unproven |
    # sleeptime_pending (this check is done, but an unfinished Sleeptime setup
    # still pauses the being: never read as "free again")
    result: str
    message: str


def finish_checking(being: str, *, store, letta, resolve_agent_id,
                    lease=turn_lease.turn_lease, letta_started_at=None,
                    no_being: bool = False,
                    agent_exists: Callable[[str], bool] | None = None) -> FinishResult:
    """The Steward's ONE action for an interrupted Hands change (a plain
    "Finish checking" control; AGENTS §2.14 operational tier — no typed phrase).

    Under the lease it reruns the SAME bounded read-only evidence check as the
    sweep: proven PATCH = completed; a compaction uses that kind's own buffer
    check; Letta started after abandonment = uncertain.
    Unproven stays closed, including when a remote handler outlived the sender.
    Generation receipts are never touched. Never replay or write to Letta.

    A name the house has no configuration for (a deleted being) needs the same
    `no_being` acknowledgement --cancel-stuck takes, and Letta must then have
    no agent by that name."""
    if not being:
        return FinishResult(2, "refused", "Refused: no being was named. Nothing was changed.")
    try:
        with lease(being, "finish-checking", blocking=False, allow_unresolved=True):
            store.abandon_orphaned_mutations(being)
            rows = [r for r in store.unresolved(being)
                    if r.mutation_kind and r.mutation_kind != SLEEPTIME_KIND]
            if not rows:
                if any(r.mutation_kind == SLEEPTIME_KIND
                       for r in store.unresolved(being)):
                    return FinishResult(1, "unproven",
                        f"{being}: a Sleeptime setup did not finish, so new work "
                        "stays paused. Finish checking cannot settle it; press "
                        "Repair on its Sleeptime card in the Well-Being Center. "
                        "Nothing was changed.")
                return FinishResult(0, "nothing", f"{being} has no interrupted Hands change.")
            subject = _mutation_subject(rows)
            try:
                agent_id = resolve_agent_id(being)
            except Exception as e:
                return FinishResult(1, "unreachable",
                    f"{being}'s configuration could not be read ({type(e).__name__}), "
                    "so the change cannot be checked. New work stays paused. "
                    "Nothing was changed.")
            verdicts = []
            if agent_id and no_being:
                return FinishResult(2, "refused",
                    f"Refused: {being} still has a configuration in the house, so "
                    "--no-being does not apply. Nothing was changed.")
            if agent_id:
                judge = Reconciler(store=store, letta=letta, resolve_agent_id=resolve_agent_id,
                                   lease=_already_held, letta_started_at=letta_started_at)
                verdicts = [(r, judge._evaluate(r, agent_id, set())) for r in rows]
                if any(v.kind == "unreachable" for _, v in verdicts):
                    return FinishResult(1, "unreachable",
                        f"Letta could not be reached to check {being}'s change, so "
                        "new work stays paused. Choose Finish checking again once "
                        "Letta is running.")
            else:
                if not no_being:
                    return FinishResult(2, "refused",
                        f"Refused: the house has no configuration for {being}, so its "
                        "change cannot be checked. If you are sure it no longer "
                        "exists, run again adding --no-being. Nothing was changed.")
                try:
                    still_there = (agent_exists or _letta_has_agent(letta))(being)
                except Exception as e:
                    return FinishResult(1, "unreachable",
                        f"Letta could not be reached to check for an agent named "
                        f"{being} ({type(e).__name__}). Nothing was changed.")
                if still_there:
                    return FinishResult(2, "refused",
                        f"Refused: Letta still has an agent named {being}. Nothing "
                        "was changed.")
                judge = Reconciler(store=store, letta=letta, resolve_agent_id=resolve_agent_id,
                                   lease=_already_held, letta_started_at=letta_started_at)
                verdicts = [(r, _Verdict("resolve", "mutation_uncertain", "uncertain",
                                        "mutation_uncertain")
                             if judge._letta_restarted_since(r) else _Verdict("unproven"))
                            for r in rows]
            confirmed = unconfirmed = 0
            for row, verdict in verdicts:
                if verdict.kind != "resolve":
                    continue
                proven = verdict.outcome == "mutation_completed"
                if store.settle_mutation(row.being, row.conversation_key, row.turn_id,
                                         completed=proven, unknown=not proven):
                    confirmed += proven
                    unconfirmed += not proven
            if any(r.mutation_kind and r.mutation_kind != SLEEPTIME_KIND
                   for r in store.unresolved(being)):
                return FinishResult(1, "unproven",
                    f"{being}: the change still cannot be confirmed, so new work "
                    "stays paused. It clears by itself when the change can be "
                    "confirmed. If it does not, restart Letta and then press "
                    "Finish checking in this being's Lounge. Nothing was sent to Letta.")
            # Read under the lease: an unfinished Sleeptime setup is not this
            # check's to settle, and it still refuses every turn.
            sleeptime_open = any(r.mutation_kind == SLEEPTIME_KIND
                                 for r in store.unresolved(being))
    except turn_lease.LeaseBusy:
        return FinishResult(2, "busy", f"{being} is busy with a live operation right now. "
                            "Nothing was changed; try Finish checking again in a moment.")
    if sleeptime_open:
        # Never a full-release sentence while the other hold remains
        # (integration review, MEDIUM): say what was checked, and what is left.
        if confirmed + unconfirmed != len(verdicts):
            found = (f"The {subject} was cleared by another check, and this check "
                     "could not confirm it")
        elif not unconfirmed:
            found = f"The {subject} was checked and went through"
        else:
            found = (f"The {subject} was checked after Letta restarted and could "
                     "not be confirmed")
        return FinishResult(1, "sleeptime_pending",
            f"{being}: {found}. {being} stays paused, because a Sleeptime setup "
            "did not finish. Press Repair on its Sleeptime card in the Well-Being "
            "Center. Nothing was sent to Letta.")
    if confirmed + unconfirmed != len(verdicts):
        # A sweep may have settled a row while this bounded read was running.
        # Admission is now clear, but that alone is not proof of PATCH success.
        where = "conversation" if subject == "compaction" else "settings"
        return FinishResult(0, "nothing",
            f"{being}: the pause is cleared by another check. This check could "
            f"not confirm every change; please look at its {where} before trying "
            "again. Nothing was sent to Letta.")
    if not unconfirmed:
        done = "compaction" if subject == "compaction" else "change"
        return FinishResult(0, "settled", f"{being}: finished checking. The {done} went "
                            f"through. The pause is cleared, and {being} can be used again. Nothing was sent "
                            "to Letta.")
    looked = "compaction" if subject == "compaction" else "change"
    where = "conversation" if subject == "compaction" else "settings"
    return FinishResult(0, "released",
        f"{being}: the pause is cleared after Letta restarted. The {looked} could "
        f"not be confirmed. {being} is released and can be used again — please "
        f"look at its {where} before trying the change again. "
        "Nothing was sent to Letta.")


def _cancel_hold_refusal(being: str, rows) -> str | None:
    """Why Cancel stuck stops for a durable hold among `rows` (None: no hold).
    Cancelling generation runs proves nothing about a compaction, a Sleeptime
    setup or a Hands change, so the command never settles one."""
    if any(row.mutation_kind == SLEEPTIME_KIND for row in rows):
        return (f"{being}: a Sleeptime setup did not finish, so a worker may "
                "exist. Cancelling generation runs cannot settle that. Press "
                "Repair on its Sleeptime card in the Well-Being Center.")
    open_mutations = [row for row in rows if row.mutation_kind]
    if open_mutations:
        subject = _mutation_subject(open_mutations)
        return (f"{being}: a {subject} is still being checked. Cancelling "
                "generation runs cannot settle that change. "
                f"Check again: --check-mutations {being}.")
    return None


def cancel_stuck(being: str, confirm: str | None, *, store, letta,
                 resolve_agent_id: Callable[[str], str | None],
                 lease=turn_lease.turn_lease, sleep=time.sleep,
                 clock: Callable[[], float] = time.time,
                 wait_s: float = CANCEL_WAIT_S, no_being: bool = False,
                 agent_exists: Callable[[str], bool] | None = None,
                 ) -> tuple[int, list[str]]:
    """The Steward's deliberate step: (exit code, plain-words lines). See the
    section comment above; docs/TURN_LIVENESS_NOTE.md has the procedure.
    resolve_agent_id returns None only when the house has no configuration for
    the name; no_being is the Steward's extra acknowledgement for exactly that
    case, and agent_exists (default: Letta's agents.list by name) must then
    find no agent by that name."""
    if not being or confirm != being:
        return 2, ["Refused: type the being's name twice, exactly "
                   "(--cancel-stuck <being> --confirm <being>). Nothing was changed."]
    refusal = _cancel_hold_refusal(being, store.unresolved(being))
    if refusal:
        return 2, [refusal]
    if not store.unresolved(being):
        return 0, [f"{being} has no stuck turn. Nothing to do."]
    # 1. Positive evidence first: Letta may now be able to settle it on its own.
    first = Reconciler(store=store, letta=letta, resolve_agent_id=resolve_agent_id,
                       lease=lease).reconcile_being(being)
    if first.lease_busy:
        return 2, [f"Refused: a live turn holds {being} right now. Try again when it "
                   "is free. Nothing was changed."]
    if not store.unresolved(being):
        return 0, [f"Settled from Letta's own records: {dict(first.resolved)}. "
                   f"{being} is free again. Nothing was cancelled."]
    try:
        held = lease(being, "cancel-stuck", blocking=False, allow_unresolved=True)
        held.__enter__()
    except turn_lease.LeaseBusy:
        return 2, [f"Refused: a live turn holds {being} right now. Try again when it "
                   "is free. Nothing was changed."]
    held_back = None      # a hold found once this command is past its re-read
    try:
        rows = store.unresolved(being)
        # The opening checks ran before this command owned the lease, and the
        # first pass may have settled the old turn and freed it: a compaction,
        # a Sleeptime setup or a Hands change recorded in that gap is refused
        # here exactly as it would have been at the start (integration review,
        # HIGH). From here the lease is ours, so no new hold can be recorded.
        refusal = _cancel_hold_refusal(being, rows)
        if refusal:
            # Never "nothing was changed": the first pass may also have freed
            # a turn whose run ended with its answer still to be recovered,
            # which its settled count does not show (review round 2).
            earlier = sum(first.resolved.values())
            return 2, [refusal + (
                f" Before it appeared, Letta's own records settled {earlier} "
                f"earlier turn(s) ({dict(first.resolved)})." if earlier else "")
                + " Nothing was cancelled."]
        try:
            agent_id = resolve_agent_id(being)
        except Exception as e:
            # "Cannot tell" is not "no agent": a run may still be going under
            # an agent whose configuration merely failed to read.
            return 1, [f"{being}'s configuration could not be read or used "
                       f"({type(e).__name__}), so its Letta runs cannot be checked. "
                       "Nothing was changed."]
        if agent_id and no_being:
            return 2, [f"Refused: {being} still has a configuration in the house, so "
                       "--no-being does not apply (it is only for a name that no "
                       "longer exists). Nothing was changed."]
        if not agent_id:
            if not no_being:
                return 2, [f"Refused: the house has no configuration for {being} (a "
                           "deleted being or probe, or a name that never existed), so "
                           "its Letta runs cannot be checked. If you are sure it no "
                           "longer exists, run again adding --no-being. Nothing was "
                           "changed."]
            try:
                still_there = (agent_exists or _letta_has_agent(letta))(being)
            except Exception as e:
                return 1, [f"Letta could not be reached to check for an agent named "
                           f"{being} ({type(e).__name__}). Nothing was changed."]
            if still_there:
                return 2, [f"Refused: Letta still has an agent named {being}, so a run "
                           "could still be going under it. Nothing was changed."]
        cancelled = 0
        evidence: Counter = Counter()
        if agent_id:
            to_stop: set = set()
            try:
                first = list(letta.runs.list(
                    agent_id=agent_id, active=True, limit=RUN_LIST_LIMIT,
                    timeout=READ_TIMEOUT_S).items)
                if len(first) >= RUN_LIST_LIMIT:
                    return 1, [f"Letta lists {len(first)} or more active runs of "
                               f"{being}; the command cannot be sure it sees them "
                               "all. Nothing was changed."]
                to_stop |= {getattr(r, "id", None) for r in first}
                for row in rows:
                    if not row.run_id:
                        continue
                    try:
                        run = letta.runs.retrieve(row.run_id, timeout=READ_TIMEOUT_S)
                    except Exception as e:
                        if _status_code(e) == 404:
                            continue          # gone: nothing runs under it
                        raise
                    # Possibly running unless explicitly terminal (Codex round
                    # 4, finding 1): an unreadable status is cancelled too.
                    if getattr(run, "status", None) not in TERMINAL_RUN_STATUSES:
                        to_stop.add(row.run_id)
            except Exception as e:
                return 1, ["Letta could not be reached or read "
                           f"({type(e).__name__}). Nothing was changed."]
            to_stop.discard(None)
            final: dict = {}
            if to_stop:
                try:
                    letta.agents.messages.cancel(agent_id, run_ids=sorted(to_stop))
                except Exception as e:
                    return 1, [f"Letta refused the cancel ({type(e).__name__}). "
                               "Nothing was changed."]
                deadline = clock() + wait_s
                still = set(to_stop)
                while still and clock() < deadline:
                    for rid in list(still):
                        try:
                            status = letta.runs.retrieve(
                                rid, timeout=READ_TIMEOUT_S).status
                        except Exception as e:
                            if _status_code(e) == 404:   # gone after the cancel
                                final[rid] = "vanished"
                                still.discard(rid)
                            continue
                        if status in TERMINAL_RUN_STATUSES:
                            final[rid] = status
                            still.discard(rid)
                    if still:
                        sleep(CANCEL_POLL_S)
                if still:
                    return 1, [f"Letta still reports {len(still)} run(s) of {being} "
                               "running after the cancel. Nothing was settled; try "
                               "again in a few minutes."]
                cancelled = len(to_stop)
            rows = store.unresolved(being)
            if rows:
                # Grok G4: never settle on ONE empty snapshot — a run Letta was
                # still publishing must not be missed. A short pause, then a
                # second look; anything listed active stops the command.
                sleep(CANCEL_CONFIRM_S)
                try:
                    again = list(letta.runs.list(
                        agent_id=agent_id, active=True, limit=RUN_LIST_LIMIT,
                        timeout=READ_TIMEOUT_S).items)
                except Exception as e:
                    return 1, ["Letta could not be reached for a second look "
                               f"({type(e).__name__}). Nothing more was settled."]
                if again:
                    return 1, [f"Letta lists {len(again)} active run(s) of {being} "
                               "on a second look. Nothing more was settled; try "
                               "again in a minute."]
            # A run that disappeared after this command's own cancel was
            # cancelled by the Steward: its turn failed.
            for row in store.unresolved(being):
                if row.run_id and final.get(row.run_id) == "vanished":
                    if store.resolve(row.being, row.conversation_key, row.turn_id,
                                     state="failed", safe_status="turn_failed"):
                        evidence["cancelled"] += 1
            # Codex round 4, finding 3 (with Grok G4): the agent is quiet now, so
            # EVERY remaining turn is re-evaluated against current evidence
            # before anything is forced failed — a run that finished with its
            # answer during the wait, an answer published during the pause, an
            # adoption a cancelled bystander had blocked. A full reconcile pass
            # under the lease this command already holds: identity, the
            # one-run-per-turn reservations and the cross-turn check all apply.
            if store.unresolved(being):
                final_pass = Reconciler(store=store, letta=letta,
                                        resolve_agent_id=resolve_agent_id,
                                        lease=_already_held).reconcile_being(being)
                evidence.update(final_pass.resolved)
                if final_pass.unrecovered:
                    evidence["ended, answer still being recovered"] += \
                        final_pass.unrecovered
                if final_pass.running or final_pass.unreachable:
                    return 1, ["Letta still shows a run of "
                               f"{being} going, or could not be read, on the final "
                               "check. Nothing more was settled; try again in a "
                               "minute."]
            rows = store.unresolved(being)
        # Only a stuck TURN is recorded failed. A hold of any kind is never
        # settled by this command, whatever brought it here.
        settled = sum(1 for row in rows if not row.mutation_kind and store.resolve(
            row.being, row.conversation_key, row.turn_id, state="failed",
            safe_status="turn_failed"))
        held_back = _cancel_hold_refusal(being, store.unresolved(being))
    finally:
        held.__exit__(None, None, None)
    if not agent_id:
        why = (f"The house has no configuration for {being} and Letta has no agent "
               "by that name, so nothing can be running for it (--no-being)")
    elif cancelled:
        why = f"Cancelled {cancelled} Letta run(s) of {being}"
    else:
        why = f"No Letta run could be found for {being}'s stuck turn(s)"
    parts = [why]
    if evidence:
        parts.append(f"Letta's own records settled {sum(evidence.values())} turn(s) "
                     f"({dict(evidence)})")
    if settled:
        parts.append(f"as you confirmed, {settled} stuck turn(s) are recorded as failed")
    if held_back:
        return 2, [held_back, "; ".join(parts) + f". {being} stays paused until "
                   "that is settled."]
    return 0, ["; ".join(parts) + f". {being} is free again. Nothing was regenerated "
               "— send your message again if you still want an answer."]


LETTA_CONTAINER = "hearth-letta"      # container_name in docker-compose.letta.yml


def docker_letta_started_at() -> float | None:
    """When Letta's own process last started (epoch seconds), from the container
    runtime — or None whenever that cannot be read (no docker, no permission,
    not running, odd output). Read-only; a failure is quiet and only means the
    sweep and Finish checking cannot use a restart as evidence."""
    import subprocess
    from datetime import datetime
    try:
        out = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}} {{.State.StartedAt}}",
             LETTA_CONTAINER], capture_output=True, text=True, timeout=5, check=False)
        if out.returncode != 0:
            return None
        running, _, started = out.stdout.strip().partition(" ")
        if running != "true" or not started:
            return None
        head, _, tail = started.rstrip("Z").partition(".")
        frac = (tail[:6] + "000000")[:6] if tail else "000000"
        return datetime.fromisoformat(f"{head}.{frac}+00:00").timestamp()
    except Exception:
        return None


def _letta_has_agent(letta) -> Callable[[str], bool]:
    """Does Letta have an agent by exactly this name? (The provisioner names
    every agent after its being and checks a name the same way.)"""
    def check(name: str) -> bool:
        return any(getattr(a, "name", None) == name
                   for a in letta.agents.list(name=name))
    return check


def _probe_agent_id(name: str) -> str | None:
    """A probe manifest's agent id, or None when that file is absent.

    A present file that cannot be read, or that has no agent id, raises —
    the same "cannot tell" rule as a being manifest. The name has already
    passed the being-name chokepoint (a bad name never reaches here)."""
    import probe_lifecycle
    import yaml
    path = probe_lifecycle.PROBES_DIR / f"{name}.yaml"
    if not path.is_file():
        return None
    root = probe_lifecycle.PROBES_DIR.resolve()
    if path.resolve().parent != root:
        raise OSError("probe manifest escapes its directory")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("agent_id"):
        raise ValueError("probe manifest has no agent id")
    return str(data["agent_id"])


def agent_id_or_none(name: str) -> str | None:
    """The being's Letta agent id, or None only when the house has NO
    configuration for the name at all — neither a home nor a probe. A
    malformed or unreadable manifest, or one without an agent id, raises —
    the command then refuses, changing nothing ("cannot tell" is never
    "absent")."""
    import being_config
    try:
        return being_config.agent_id_for(name)
    except FileNotFoundError:
        return _probe_agent_id(name)


def has_configuration(name: str) -> bool:
    """False only when the house has no manifest for the name, neither a
    being's nor a probe's (for --status's hint). Anything unreadable counts as
    present — never "deleted" on a guess."""
    import being_config
    try:
        being_config.load(name)
        return True
    except FileNotFoundError:
        pass
    except Exception:
        return True
    try:
        import probe_lifecycle
        return (probe_lifecycle.PROBES_DIR / f"{name}.yaml").exists()
    except Exception:
        return True


def _letta_client():
    """A Letta client from the repo's .env.letta (read here, never printed)."""
    from pathlib import Path
    from letta_client import Letta
    values: dict = {}
    env_file = Path(__file__).resolve().parent.parent / ".env.letta"
    for raw in env_file.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    return Letta(base_url=values.get("LETTA_BASE_URL", "http://127.0.0.1:8283"),
                 api_key=values.get("LETTA_SERVER_PASSWORD"))


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        description="Unresolved Hearth turns: see them (--status), or — the "
                    "Steward's deliberate step, never automatic — cancel a "
                    "being's stuck Letta runs and record its stuck turns failed.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--status", action="store_true",
                      help="list beings with waiting turns (names and counts only)")
    mode.add_argument("--cancel-stuck", metavar="BEING",
                      help="cancel BEING's stuck runs and settle its stuck turns")
    mode.add_argument("--check-mutations", metavar="BEING",
                      help="read Letta once to check an interrupted Hands change")
    mode.add_argument("--settle-mutations", metavar="BEING",
                      help="rerun the evidence check for an interrupted Hands change "
                           "(writes nothing to Letta; same as the Lounge button)")
    ap.add_argument("--confirm", metavar="BEING",
                    help="the being's name again (required with --cancel-stuck)")
    ap.add_argument("--no-being", action="store_true",
                    help="with --cancel-stuck or --settle-mutations: the name no "
                         "longer exists (no configuration in the house); settled only "
                         "if Letta has no agent by that name either")
    args = ap.parse_args(argv)
    if args.no_being and not (args.cancel_stuck or args.settle_mutations):
        print("Refused: --no-being only goes with --cancel-stuck or "
              "--settle-mutations. Nothing was changed.")
        return 2
    store = turn_store.TurnStore(turn_lease.turn_store_path())
    if args.status:
        print("\n".join(status_lines(store, has_configuration=has_configuration)))
        return 0
    if args.check_mutations:
        Reconciler(store=store, letta=_letta_client(),
                   resolve_agent_id=agent_id_or_none).reconcile_being(args.check_mutations)
        print("\n".join(status_lines(store)))
        return 1 if any(r.mutation_kind for r in store.unresolved(args.check_mutations)) else 0
    if args.settle_mutations:
        result = finish_checking(
            args.settle_mutations, store=store, letta=_letta_client(),
            resolve_agent_id=agent_id_or_none, letta_started_at=docker_letta_started_at,
            no_being=args.no_being)
        print(result.message)
        return result.code
    if args.confirm != args.cancel_stuck:
        print("Refused: type the being's name twice, exactly (--cancel-stuck <being> "
              "--confirm <being>). Nothing was changed.")
        return 2
    code, lines = cancel_stuck(args.cancel_stuck, args.confirm, store=store,
                               letta=_letta_client(), resolve_agent_id=agent_id_or_none,
                               no_being=args.no_being)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    import sys
    sys.exit(main())
