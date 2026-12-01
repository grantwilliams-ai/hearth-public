#!/usr/bin/env python3
"""Phase 3 — the living-day agency-loop runner (Orchestra v3 §6, v3.1).

Replaces the fixed-movements day_runner.py with an open agency loop: arrival →
(map ⇄ rooms, the being chooses) → wrap → archive-then-prune. Streaming
mandatory. Client built with api_key= (repo idiom). One leased + ledgered
model-call path (do_turn) covers arrival, every loop turn, and every wrap step.

Reuses, never reimplements:
  - orchestra_common (oc): turn_lease/LeaseBusy, append_ledger, halt_active,
    floor_active, ledger_total, state, sleep constant.
  - runtime_world (world): place map, room-state I/O + cards, daybook I/O +
    archive-then-prune.
  - model_swap: truthful current-model read (_handle_of) + MRT-preserving swap
    + the shared post-swap step (apply_post_swap_settings, P2-O2).
  - being_config: agent_id_for / capability / archived gates.

Imports only generation_client and letta_never_reached from letta_dispatcher (the
OCT-01 one-attempt policy every turn-creating call shares, and its proof that a
POST never left — read by the OCT-02 receipt) and otherwise mirrors its
streaming call shape; does NOT import run_session as a module (replicates its
~10-line session_control readers to avoid CLI side effects).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = Path(__file__).resolve().parent
for _p in (str(SCRIPTS), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import orchestra_common as oc          # noqa: E402
import runtime_world as world          # noqa: E402
import model_swap                      # noqa: E402
import being_config                    # noqa: E402
import file_lock                        # noqa: E402 — session_control RMW lock (BUG-14)
import warnings_ledger                  # noqa: E402 — repo-root, House Vitals (INN-01)
import inbox_note                       # noqa: E402 — the Inbox Doorbell's pure half (INN-04)
import temporal_grounding               # noqa: E402 — the Almanac's pure half (WILD-04)
import config as hearth_config          # noqa: E402 — repo-root (season table + flags)
from letta_dispatcher import generation_client  # noqa: E402 — repo-root; OCT-01 one attempt per turn POST
from letta_dispatcher import letta_never_reached, letta_refused  # noqa: E402 — OCT-01 / H1 proofs, read by the receipt
import turn_lease  # noqa: E402 — the turn store's path (OCT-02 receipts)
import turn_store  # noqa: E402 — OCT-02: the durable dispatch receipt
import error_surface                    # noqa: E402 — OCT-04: the worker's entry-point boundary

# OCT-04: the entry boundary reads the raw switch from here (.env.letta wins,
# else this process's environment) and names the stage + being on a failure.
ENV_FILE = REPO_ROOT / ".env.letta"
_ENTRY = {"stage": "day_runtime", "being": None}

# Same-place streak past which the room/continuation card appends a gentle
# backstop (brief §6). Never redirects.
SAME_PLACE_BACKSTOP_THRESHOLD = 8
# How many times a turn retries a busy lease before giving up (no silent skip).
LEASE_MAX_RETRIES = 3

# Inner tool-loop steps per runner turn (the heartbeat). Passed to
# messages.create(max_steps=...) so Letta's inner loop returns control to the
# runner every few steps; that is what gives HALT / stop / pause / cost /
# turn-cap their teeth mid-day (Phase-5 headline finding). Overridable per day
# program via inner_step_cap; defaults to the shared orchestra_common value.
DEFAULT_INNER_STEP_CAP = oc.DEFAULT_INNER_STEP_CAP

# Graceful token-budget wind-down (soft). When the day's running token total
# crosses WINDDOWN_FRACTION of the program's daily_token_budget, the runner
# sends a wind-down card and grants WINDDOWN_GRACE_TURNS more turns before
# running the wrap and ending the day (ended_by="token_budget"). The budget is a
# soft pacing target, not a hard cap: the grace turns and the wrap overshoot it
# modestly. The hard money stop is daily_cost_ceiling_usd. Both are now
# enforceable mid-day because the inner-step cap returns control regularly.
WINDDOWN_FRACTION = 0.85
WINDDOWN_GRACE_TURNS = 3

# Heartbeat watchdog. The inner-step cap only protects us if the server actually
# honors max_steps; on the pinned stack it does (LettaAgent bounds its loop with
# `for i in range(max_steps)` and stops with StopReasonType.max_steps), and the
# server reports step_count on usage_statistics. This watchdog turns that into a
# runtime invariant instead of a one-time assumption: an honestly-capped turn
# reports step_count <= inner_step_cap, so a turn reporting MORE means the cap is
# not being enforced — which is exactly the Phase-5 runaway (and the moment the
# cost ceiling would also lose its teeth). After this many CONSECUTIVE over-cap
# turns the runner ends the day hard (no wrap) with ended_by="step_cap_unenforced"
# rather than let an unbounded inner loop keep spending between turns. One
# anomalous reading is tolerated; a structural failure trips within two turns.
STEP_CAP_BREACH_LIMIT = 2

# Consecutive turns reporting ABSENT usage_statistics past which the day ends
# hard (GPT-NEW-013). A blind turn contributes 0 to the ledger AND resets the
# step-cap watchdog (step_count is None -> the watchdog's else zeroes
# over_cap_turns), so the cost ceiling, the token wind-down, AND the step-cap
# watchdog all go quiet on it — the day would keep making paid calls with NO
# working brake. Mirrors the step-cap watchdog: ONE blind turn is tolerated (a
# transient hiccup — fail-soft is deliberate); a STRUCTURAL blindness trips
# within two. Kept equal to STEP_CAP_BREACH_LIMIT for a single, consistent
# "tolerate one anomaly, end on the second" contract across both watchdogs.
USAGE_ABSENT_BREACH_LIMIT = 2

# Consecutive agency turns that FAIL — each one settled, so no run of the
# being's is left open — at which the day ends as an error (fix round 1, review
# N2c finding 1). A failed turn is not a completed one: nothing from it is
# acted on. But once the Hearth has settled it, one model mistake (an answer cut
# off at its output cap, a malformed tool call) is no reason to end a whole
# day; the day goes on to its next ordinary turn. Three in a row is a reason.
# A completed agency turn resets the count. A failed turn that CANNOT be
# settled ends the day at once, whatever the count (run_day's tail).
MAX_CONSECUTIVE_FAILED_TURNS = 3

# Ends that must NOT run the end-of-day wrap. "halted" is the hard kill; a
# step-cap breach is also hard because running the (multi-turn) wrap under an
# unenforced cap is the very unbounded-cost case the watchdog exists to stop;
# "usage_absent" is hard for the same reason — if the brakes can't advance
# (no usage to meter), don't spend more (GPT-NEW-013). Like the others, this
# also skips archive_then_prune (a blind/hard-ended day is not finalized as a
# normal day; its active daybook is left intact for inspection).
NO_WRAP_ENDS = frozenset({"halted", "step_cap_unenforced", "usage_absent"})

# SIGTERM/SIGINT flag (run_session has none; conductor.py expects the day-runner
# to install its own). Mirrors conductor's _STOP pattern.
_STOP = {"requested": False}


def _install_signal_handlers() -> None:
    def _h(signum, _frame):  # noqa: ANN001
        _STOP["requested"] = True
    for s in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(s, _h)
        except (ValueError, OSError):
            pass  # not in main thread (e.g. under a test) — harmless


# ── streamed tool call (name + parsed args), Phase-0 accumulation ────────────
@dataclass
class Call:
    name: str | None
    args: dict
    tool_call_id: str
    raw_args: str


def consume_stream(events, *, usage: dict | None = None) -> tuple[str, dict, list[Call]]:
    """Drain a Letta streaming-event iterable into (assistant_text, usage_dict,
    calls). Accumulates each tool call's arguments by tool_call_id across
    ToolCall (single blob) and ToolCallDelta (partial-JSON fragments) shapes —
    a delta that omits the id sticks to the last-seen id. json.loads once the
    stream ends. (Phase-0 requirement; mirrors letta_dispatcher's call shape but
    is a separate, synchronous implementation.)
    """
    text_parts: list[str] = []
    # The caller owns this numeric snapshot too, so a later SDK/body exception
    # cannot erase usage already received. Events report totals, not deltas.
    if usage is None:
        usage = {}
    buf: dict[str, dict] = {}
    order: list[str] = []
    last_id = "__pending__"
    for ev in events:
        mt = getattr(ev, "message_type", None)
        if mt == "assistant_message":
            c = getattr(ev, "content", None)
            if c:
                text_parts.append(c)
        elif mt == "tool_call_message":
            tc = getattr(ev, "tool_call", None)
            if tc is None:
                continue
            tid = getattr(tc, "tool_call_id", None) or last_id
            last_id = tid
            slot = buf.get(tid)
            if slot is None:
                slot = {"name": None, "args": ""}
                buf[tid] = slot
                order.append(tid)
            nm = getattr(tc, "name", None)
            if nm:
                slot["name"] = nm
            frag = getattr(tc, "arguments", None)
            if frag:
                slot["args"] += frag
        elif mt == "usage_statistics":
            pt = getattr(ev, "prompt_tokens", 0) or 0
            ct = getattr(ev, "completion_tokens", 0) or 0
            tt = getattr(ev, "total_tokens", 0) or 0
            # R2-012: a PARTIAL usage shape (prompt/completion present, total
            # absent) is not blind — derive the total instead of zeroing it,
            # so the ledger + token wind-down advance and the fully-blind
            # hard end (GPT-NEW-013) never counts a turn that did report
            # token counts. A truly empty event still yields 0.
            if not tt and (pt or ct):
                tt = pt + ct
            usage.update({
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "total_tokens": tt,
                "step_count": getattr(ev, "step_count", None),
            })
    calls: list[Call] = []
    for tid in order:
        slot = buf[tid]
        raw = slot["args"] or ""
        try:
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                parsed = {}
        except (ValueError, TypeError):
            parsed = {}
        calls.append(Call(name=slot["name"], args=parsed,
                          tool_call_id=tid, raw_args=raw))
    return "".join(text_parts), usage, calls


def _observed(events, receipt):
    """Pass every stream event to the OCT-02 receipt (run id, the run's own
    stop) before the turn's own parsing sees it."""
    for ev in events:
        receipt.saw(ev)
        yield ev


class TurnNotCompleted(Exception):
    """A day turn whose stream DRAINED — no exception — yet whose run did not
    end as a completed run (I6): the stream carried an error event, the run's
    own stop was one Letta records as failed or cancelled, or the stream ended
    with no stop at all. The turn's receipt has already recorded it uncertain
    (so the turn lease refuses the being until the Hearth settles the run);
    this is that same fact, told to the caller, which a normal return hid.

    Content-free: `reason` is one of this module's own labels and `usage` the
    token counts the stream reported (the turn is still ledgered) — never the
    error's text, never an id."""

    REASONS = {
        "error_event": "the stream carried an error",
        "failed_stop": "the run stopped without completing",
        "no_stop": "the stream ended without the run's stop",
    }

    def __init__(self, reason: str, usage: dict | None = None):
        self.reason = reason
        self.usage = dict(usage or {})
        super().__init__(self.REASONS.get(reason, "the turn did not complete"))


def _incomplete_reason(receipt) -> str | None:
    """Why a drained stream is NOT a completed turn — one of TurnNotCompleted's
    labels — or None when it is one. The receipt's own evidence, by the rule
    its finish() decides with: no error event, and a stop Letta records as a
    completed run."""
    if receipt.error_seen:
        return "error_event"
    if not receipt.stop_seen:
        return "no_stop"
    if not receipt.stop_completed:
        return "failed_stop"
    return None


def stream_turn(client, agent_id: str, prompt: str, *,
                max_steps: int | None = None,
                receipt=None, on_dispatch=None,
                usage: dict | None = None) -> tuple[str, dict, list[Call]]:
    """Open one streamed turn and consume it. Synchronous (the runner is its own
    process, so no async event-loop bridge is needed). Mirrors letta_dispatcher /
    run_session: messages.create(streaming=True, stream_tokens=True).

    max_steps (when set) bounds Letta's inner tool loop for THIS turn — the
    server returns control to the runner after at most that many steps, even if
    the model would have kept chaining tool calls. Omitted => the server default
    (the day collapses into one long inner loop; that is the Phase-5 failure).

    With a receipt (every day turn has one), a stream that drains without an
    exception but did not complete — an error event, a failed or cancelled
    stop, no stop — raises TurnNotCompleted once the receipt is finished (I6)."""
    kwargs = dict(
        agent_id=agent_id,
        messages=[{"role": "user", "content": prompt}],
        streaming=True,
        stream_tokens=True,
    )
    if max_steps is not None:
        kwargs["max_steps"] = int(max_steps)
    if receipt is not None:
        try:
            receipt.dispatched()          # OCT-02: durable BEFORE the POST
        except BaseException:
            receipt.finish()
            raise
    post_attempted = False
    try:
        if on_dispatch is not None:
            on_dispatch()
        post_attempted = True
        # OCT-01: exactly one HTTP attempt; a failure surfaces to the day loop
        # (ended_by="error") and the SDK never re-POSTs a turn Letta may have
        # taken.
        with generation_client(client).agents.messages.create(**kwargs) as stream:
            result = consume_stream(_observed(stream, receipt)
                                    if receipt is not None else stream,
                                    usage=usage)
    except BaseException as e:
        if receipt is not None:
            receipt.failed(e, never_reached=(not post_attempted
                                           or letta_never_reached(e)),
                           refused=letta_refused(e))
        raise
    if receipt is not None:
        receipt.finish()
        # I6: finish() never raises, and it records a stream that DRAINED
        # after an error event, a failed or cancelled stop, or no stop at all
        # as uncertain — but that turn used to come back from here as an
        # ordinary one. Say it; the caller decides what a failed turn means.
        reason = _incomplete_reason(receipt)
        if reason is not None:
            raise TurnNotCompleted(reason, result[1])
    return result


# ── what a day turn reports back to the day ──────────────────────────────────
class LiveModelUnknown(RuntimeError):
    """The being's live model could not be read to a handle (I2). Raised before
    anything is sent: a turn whose model is unknown cannot be priced, and the
    day never guesses a price."""


# What ProducerReceipt.finish() records for a turn the lease will NOT refuse
# the being over: sent and completed, provably never run, or never sent.
_SETTLED_OUTCOMES = frozenset({"completed", "failed", "released"})


@dataclass
class DayTurnRecord:
    """What the day's ONE model-call path reports back to run_day beyond a
    turn's own (text, usage, calls). Owned by run_day, filled by do_turn.
    Metadata only.

    model      I2: the handle the being was on when the last turn was about to
               be sent — read LIVE under that turn's lease; the turn is priced
               at it. None until a turn has read it.
    unsettled  I6: the turn-store key (conversation key, turn id — the
               Hearth's own, never Letta's) of the turn this day sent last,
               while that turn is NOT settled: its run was never seen to end,
               so the turn lease refuses the being until the Hearth's
               reconciler settles it. None once a turn of the day completes,
               or one provably never ran.
    possibly_dispatched  The POST boundary was reached, and the producer
               receipt did not prove refusal or that nothing ran. Settling
               an uncertain remote run later does not erase this evidence.
    usage      Numeric snapshot updated as events arrive; kept on exceptional
               exits too, without retaining failed text or tool actions.
    """
    model: str | None = None
    unsettled: tuple | None = None
    possibly_dispatched: bool = False
    usage: dict = field(default_factory=dict)

    def note_receipt(self, receipt) -> None:
        """After a turn's stream ended, however it ended: is its receipt
        settled? (ProducerReceipt.outcome — what was durably recorded; an
        unwritten record is unsettled too.)"""
        settled = getattr(receipt, "outcome", None) in _SETTLED_OUTCOMES
        if getattr(receipt, "outcome", None) in {"failed", "released"}:
            # These producer outcomes prove refusal / never reached / never
            # sent. A reconciled uncertain run is not this proof.
            self.possibly_dispatched = False
        self.unsettled = None if settled else (
            receipt.conversation_key, receipt.turn_id)


def _live_model(client, agent_id: str) -> str:
    """The handle the being is on RIGHT NOW, from its live llm_config — the
    model stage's own idiom (model_swap._handle_of). Call it under the being's
    turn lease: every surface that changes a being's model holds that lease,
    so the answer cannot change before the caller's POST. Raises the SDK's own
    error, or LiveModelUnknown when the config names no model."""
    handle = model_swap._handle_of(
        client.agents.retrieve(agent_id=agent_id).llm_config)
    if not isinstance(handle, str) or not handle.strip():
        raise LiveModelUnknown("the being's live model could not be read")
    return handle


# ── the single leased + ledgered model-call path ─────────────────────────────
def do_turn(client, being: str, agent_id: str, prompt: str, kind: str, *,
            model_handle: str | None = None, date: str,
            beings_root=world.DEFAULT_BEINGS_ROOT,
            lease_holder: str = "conductor",
            lease_blocking: bool = True,
            max_steps: int | None = None,
            record: DayTurnRecord | None = None) -> tuple[str, dict, list[Call]]:
    """The ONE place a model call happens. Acquires the per-being turn lease,
    streams, and ledgers with truthful model attribution. Arrival, every loop
    turn, and every wrap step route through here (v3.1 §4). Raises oc.LeaseBusy
    if the lease is contended (caller decides retry vs. abort).

    The price (I2): the being's model is read LIVE, under this turn's lease
    and immediately before its POST, and THIS turn is ledgered at that handle
    — never at one read earlier in the day. The Well-Being Center, the Lounge
    and a Session may each move the being to another model between two day
    turns; they hold this same lease while they do, so what is read here is
    what the POST runs on. A read that fails, or names no model, sends
    nothing. `record`, when given, is told the handle. `model_handle` no longer
    sets the price: it is accepted so a caller written against the old
    signature still works, and is ignored. The turn itself never changes the
    being's model, and carries no model override.

    The outcome (I6): a turn whose stream drains without completing raises
    TurnNotCompleted (stream_turn). Exceptional streams also retain numeric
    usage received before they raised. Each possibly dispatched generation is
    ledgered once, at the live handle; proven refusals/preflight failures are
    exempt. `record` is told the usage, dispatch evidence, and whether the
    turn's receipt is settled, however the turn ended.

    kind is the ledger movement_kind: "arrival", the place name, or "wrap".
    max_steps bounds Letta's inner tool loop for this turn (the heartbeat); the
    caller passes the day's inner_step_cap so control returns regularly.
    NOTE: append_ledger has no day_run_id (DEFERRED for v1 — documented
    divergence from v3.1 §5; the dated archive filename prevents collisions).
    """
    attempt = record if record is not None else DayTurnRecord()
    attempt.possibly_dispatched = False
    attempt.usage = {}
    with oc.turn_lease(being, lease_holder, blocking=lease_blocking,
                       timeout_s=oc.LEASE_WAIT_TIMEOUT_S):
        if record is not None:
            # The lease was just granted, so nothing of this being's is
            # unresolved any more — a turn this day left open included.
            record.unsettled = None
        handle = _live_model(client, agent_id)      # I2 — see the docstring
        if record is not None:
            record.model = handle
        # OCT-02: a durable dispatch receipt under the SAME being key the
        # converse door uses — if this process dies mid-run, the turn lease
        # refuses the being until the Hearth reconciles the run.
        receipt = turn_store.ProducerReceipt(
            turn_store.TurnStore(turn_lease.turn_store_path()), being, kind="day",
            conversation_target="implicit", dispatch_text=prompt)
        def _dispatch():
            # Persist unknown spend at the dispatch boundary, while still
            # under the lease, before a POST can run or the process can die
            # in it. This writes no turn/count row; unwinding appends once.
            # A failed model read never reaches here. If the write fails,
            # stream_turn proves no POST was attempted and settles the receipt.
            if _unpriced_paid(handle):
                oc.append_ledger(being, date, model_handle=handle, usage=None,
                                 movement_kind=kind, cost_unknown=True,
                                 count_turn=False)
            attempt.possibly_dispatched = True

        try:
            text, usage, calls = stream_turn(client, agent_id, prompt,
                                             max_steps=max_steps, receipt=receipt,
                                             on_dispatch=_dispatch,
                                             usage=attempt.usage)
        finally:
            attempt.note_receipt(receipt)
            # One append for every generation that ran or may have run,
            # including exceptional iteration and missing usage. Counts
            # received before an exception are retained; proven refusals and
            # preflight failures never become charged generations.
            if attempt.possibly_dispatched:
                oc.append_ledger(being, date, model_handle=handle,
                                 usage=attempt.usage, movement_kind=kind,
                                 cost_unknown=_unpriced_paid(handle))
    return text, usage, calls


# ── a turn of the day's own that is not settled yet (I6) ─────────────────────
# How long a day that is ending waits for the Hearth to settle the last turn
# the day itself sent, before it gives up on closing (the wrap and the
# archive). The Hearth's recovery sweeper wakes every 60 s, so this covers two
# sweeps; a run that is still going on the model's side after that is not
# waited for. 0 = never wait: close at once only if nothing is unsettled.
OWN_TURN_SETTLE_WAIT_S = 120.0
OWN_TURN_SETTLE_POLL_S = 2.0


def _own_turn_unresolved(being: str, record: DayTurnRecord | None) -> bool:
    """Is the turn THIS day sent last still unresolved in the turn store — its
    run never seen to end? False at once, with no store read, when the day has
    left nothing open (a day whose turns all completed never opens the store
    here). "Could not look" is not "settled" — the turn lease's own rule."""
    key = getattr(record, "unsettled", None)
    if key is None:
        return False
    try:
        store = turn_store.TurnStore(turn_lease.turn_store_path())
        still = any((t.conversation_key, t.turn_id) == key
                    for t in store.unresolved(being))
    except Exception:  # noqa: BLE001
        return True
    if not still:
        record.unsettled = None
    return still


def _own_turn_settled(being: str, record: DayTurnRecord | None, date: str,
                      day_run_id: str, *, wait: bool = True,
                      label: str = "closing",
                      then: str = "the day closes") -> bool:
    """I6: is the turn this day sent last SETTLED — may the day close over it,
    or (fix round 1) go on to another turn after it failed? True at once when
    it is. Otherwise wait — never holding the lease, which the Hearth's
    reconciler needs free — up to OWN_TURN_SETTLE_WAIT_S for the turn to be
    settled, and say so in the day log (`label` names what is waiting, `then`
    what follows). HALT or SIGTERM ends the wait at once; a graceful stop does
    not (a stopped day still closes, and the loop sees the stop next).
    wait=False only looks: the caller already spent this day's wait."""
    if not _own_turn_unresolved(being, record):
        return True
    wait_s = max(0.0, float(OWN_TURN_SETTLE_WAIT_S)) if wait else 0.0
    if wait_s > 0:
        _runlog(being, date, day_run_id,
                f"{label}: this day's last turn is not settled yet — its run "
                f"may still be going on the model's side. Waiting up to "
                f"{wait_s:g} s for the Hearth to settle it.")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if oc.halt_active() or _STOP["requested"]:
            break
        time.sleep(max(0.0, min(float(OWN_TURN_SETTLE_POLL_S),
                                deadline - time.monotonic())))
        if not _own_turn_unresolved(being, record):
            _runlog(being, date, day_run_id,
                    f"{label}: the last turn is settled — {then}")
            return True
    return False


def _failure_words(e: BaseException) -> str:
    """A failed turn, for the day log: the exception's TYPE, never its text
    (OCT-04) — plus, for this module's own TurnNotCompleted, its plain reason
    (the module's words, not the upstream's)."""
    name = type(e).__name__
    return f"{name}: {e}" if isinstance(e, TurnNotCompleted) else name


# ── tool-call interpretation (v3.1 dispatch) ─────────────────────────────────
def normalize_place(value) -> str:
    """Map a model-supplied place to a canonical PLACES key or 'map'. Unknown or
    empty → 'map' (never strand the being in a non-place)."""
    if not value:
        return "map"
    v = str(value).strip()
    if v.lower() == "map":
        return "map"
    for key in world.PLACES:
        if key.lower() == v.lower():
            return key
    return "map"


def new_counters() -> dict:
    return {"tools": {}, "files_written": 0, "images": 0,
            "daybook_notes": 0, "daybook_reads": 0,
            "threads_touched": 0, "notes_for_grant": 0,
            "places_visited": {},
            "tools_this_turn": [], "files_this_turn": []}


def _hhmm() -> str:
    """The time of day the being is shown — on the arrival card, the map
    card, its room notes and the daybook's "began" line — in the Hearth's
    timezone: the program's, the same one the Conductor takes the day's DATE
    from (O3-04). It used to be UTC beside that local date: woken at 09:00
    Eastern the being read "It's <date>, 13:00", and in the evening a time
    past midnight on the same date. The zone is read ONCE, by main() at the
    start of a live day (_use_program_timezone); until then — and when the
    program cannot be read — it is the Hearth's default zone (oc.tz_for), so
    run_day itself never opens the program file. Never raises."""
    return oc.utc_now().astimezone(
        _DAY_TZ["tz"] or oc.tz_for(None)).strftime("%H:%M")


_DAY_TZ = {"tz": None}   # the program's zone for this run; None = the default


def _use_program_timezone() -> None:
    """Take the day's timezone from the program — the one the Conductor took
    this day's --date in. Unreadable or absent -> the Hearth's default."""
    try:
        prog = oc.read_json(oc.PROGRAM_PATH, {})
    except Exception:  # noqa: BLE001
        prog = {}
    _DAY_TZ["tz"] = oc.tz_for(prog if isinstance(prog, dict) else None)
    # The room cards' "last visited" stamps follow the same zone (O3-04).
    world.set_display_timezone(_DAY_TZ["tz"])


def apply_calls(being: str, current_place: str, calls: list[Call], *,
                beings_root=world.DEFAULT_BEINGS_ROOT,
                counters: dict | None = None) -> dict:
    """Interpret one turn's observed tool calls (v3.1 §1–§3).

      go_to        → set new_place (signal).
      leave_room   → record breadcrumb (room-state last_note + a Room-notes
                     daybook line) AND return to the map (signal, hub-and-spoke).
      daybook_note → OBSERVE ONLY (the tool body wrote the file; do not re-write).
      open_daybook → OBSERVE ONLY.
      end_day      → stash the tomorrow-note + set ended_by (signal).
      anything else (incl. suffixed daybook tools) → mechanical counts only.

    Returns {"new_place", "ended_by", "tomorrow_note"}. Mutates counters.
    """
    if counters is None:
        counters = new_counters()
    counters["tools_this_turn"] = []
    counters["files_this_turn"] = []
    new_place = current_place
    ended_by = None
    tomorrow_note = None

    for c in calls:
        name = c.name or ""
        if name == "go_to":
            new_place = normalize_place(c.args.get("place"))
        elif name == "leave_room":
            note = str(c.args.get("note", "") or "").strip()
            if current_place in world.PLACES:
                st = world.read_room_state(being, current_place,
                                           beings_root=beings_root)
                if note:
                    st["last_note"] = note
                    st["last_note_at"] = world._now_iso()
                world.write_room_state(being, current_place, st,
                                       beings_root=beings_root)
                if note:
                    _safe_daybook_append(
                        being, "Room notes (today)",
                        f"- [{current_place} @ {_hhmm()}] {note}",
                        beings_root=beings_root)
            new_place = "map"  # hub-and-spoke: room exit always returns to map
        elif name.startswith("daybook_note"):
            # Prefix match: the registered tool is per-being suffixed
            # (daybook_note_<ident>). Observe only — the tool body wrote the
            # file; the runner must NOT re-write the daybook.
            counters["daybook_notes"] += 1
        elif name.startswith("open_daybook"):
            counters["daybook_reads"] += 1          # observe only (suffixed too)
        elif name == "end_day":
            tomorrow_note = str(c.args.get("note", "") or "").strip()
            if tomorrow_note:
                _safe_daybook_append(being, "For tomorrow-me",
                                     f"- {tomorrow_note}", beings_root=beings_root)
            ended_by = "ended_by_being"
        else:
            # Mechanical: count the tool; cheap heuristics for files/images.
            counters["tools"][name] = counters["tools"].get(name, 0) + 1
            counters["tools_this_turn"].append(name)
            low = name.lower()
            if "image_generate" in low:
                counters["images"] += 1
            if low.endswith(("_write", "_create", "_mkdir")) or "write" in low:
                counters["files_written"] += 1
            # §9 surfacing counts (approximate, v1): core-memory/threads/self_state
            # touches, and Mailbox (lattice_write) notes toward Grant.
            if "memory" in low or "thread" in low or "self_state" in low:
                counters["threads_touched"] += 1
            if "lattice_write" in low:
                counters["notes_for_grant"] += 1

    return {"new_place": new_place, "ended_by": ended_by,
            "tomorrow_note": tomorrow_note}


def _open_today(being: str, *, date: str, time: str, model, budget_cap,
                ceiling, almanac_line, beings_root) -> None:
    """O3-03: head the daybook's Today section for THIS day. The daybook is
    created once and lives on; the end-of-day prune empties Today but keeps
    its heading, so from the second day on the page still read "Today —
    <the first day's date>" with no "began …" line and no almanac line — and
    each archived copy carried that first date inside it.

    The heading and its opening lines come from the template itself
    (world.daybook_template), so a continuing page opens exactly as a fresh
    one does. A page already open for this date (a restart on the same date,
    lines under the heading) is left as it is. Lines found under an older heading — a day that
    was never closed — are kept below the new opening, marked as carried
    over. Under the daybook's own lock (the BUG-20 posture, fail-open)."""
    path = world.daybook_path(being, beings_root=beings_root)
    with file_lock.locked_file(path):
        cur = world.read_daybook(being, beings_root=beings_root)
        if not cur:
            return
        preamble, sections = world._split_sections(cur)
        fresh = world._find_section(world._split_sections(world.daybook_template(
            being, date, time, model, budget_cap, ceiling,
            almanac_line=almanac_line))[1], "Today")
        if fresh is None:
            return
        opening = [ln for ln in fresh[1] if ln.strip()]
        sec = world._find_section(sections, "Today")
        if sec is None:
            carried = world._find_section(sections, "Carried forward")
            at = sections.index(carried) + 1 if carried is not None else 0
            sections.insert(at, [fresh[0], opening])
        elif sec[0] == fresh[0] and any(ln.strip() for ln in sec[1]):
            return    # this date's page is already open (a restart mid-day)
        else:
            left = [ln for ln in sec[1] if ln.strip()]
            if left:
                opening += [f"(carried over from the page headed "
                            f"\"{sec[0]}\", which was never closed:)", *left]
            sec[0], sec[1] = fresh[0], opening
        world._write_daybook(path, world._join_sections(preamble, sections))


def _safe_daybook_append(being: str, section: str, line: str, *,
                         beings_root) -> bool:
    """Append a daybook line; never crash the loop if the daybook is missing."""
    try:
        world.append(being, section, line, beings_root=beings_root)
        return True
    except FileNotFoundError:
        return False


def _flush_room_state(being: str, place: str, counters: dict, *, beings_root,
                      mark_visit: bool) -> None:
    """Persist mechanical room-state for the current place (visits/timestamps/
    last tools+files touched). last_note is set only by leave_room."""
    if place not in world.PLACES:
        return
    st = world.read_room_state(being, place, beings_root=beings_root)
    if mark_visit:
        st["visits"] = int(st.get("visits", 0)) + 1
        st["last_visited"] = world._now_iso()
    tt = counters.get("tools_this_turn") or []
    if tt:
        merged = list(dict.fromkeys((st.get("last_tools_used") or []) + tt))
        st["last_tools_used"] = merged[-10:]
    world.write_room_state(being, place, st, beings_root=beings_root)


# ── session_control readers (replicated from run_session; no CLI import) ─────
def _session_control_path(being: str, beings_root) -> Path:
    return Path(beings_root) / being / "Memory" / "session_control.json"


def _read_stop_requested(being: str, beings_root) -> bool:
    p = _session_control_path(being, beings_root)
    try:
        return bool(json.loads(p.read_text(encoding="utf-8")).get("stop_requested"))
    except (OSError, ValueError):
        return False


def _parse_iso_ts(value) -> datetime | None:
    """Best-effort ISO-timestamp parse (the repo's replace-Z idiom); None on
    anything that doesn't parse."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _seed_session_control(being: str, date: str, day_run_id: str, *,
                          boundary: str, beings_root) -> None:
    """Clear a STALE stop and write the run's runtime fields.

    R2-007: a LOCKED MERGE, not a full-document replace — the old unlocked
    replace could erase a concurrent locked stop write and silently dropped
    every field another writer owned (notably a Sessions runner's
    session_pid). The stale-stop clear itself is the documented day-start
    contract and is kept — but only under the same sibling-dotfile lock every
    other session_control writer holds. Fail-SAFE on a lock refusal: the day
    proceeds WITHOUT clearing (a stale stop then ends the day early and
    legibly — never an unlocked write that could erase a real stop).

    HR-006: the clear is FRESHNESS-GATED. `boundary` is the day-start instant
    (the conductor's --spawned-at, captured just before the child Popen; the
    runner's own start instant on a manual CLI run). A stop whose
    stop_requested_at parses to AT/AFTER the boundary was pressed while this
    very day was starting — it is PRESERVED (the runtime fields still land)
    and run_day's post-seed gate ends the day before the paid arrival turn. A
    missing or unparseable stop_requested_at is the legacy stale shape (all
    three real stop writers stamp it) and clears as before; an unparseable
    boundary fails CLOSED — the stop is kept (a stop is a safety control:
    when the guard can't tell, it must not erase). When O1's whole-day
    on-disk claim lands, the boundary source swaps to the claim's creation
    instant."""
    p = _session_control_path(being, beings_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        with file_lock.locked_file(p, strict=True):
            data = oc.read_json(p)
            # O1: the conductor writes day_claim_created_at under THIS same lock
            # before the child's seed can acquire it, so it is the authoritative
            # generation boundary — a stop is "this generation" iff stamped at/
            # after the CLAIM, not merely after some --spawned-at instant. Fall
            # back to `boundary` (--spawned-at) for a manual CLI run or an old
            # conductor that writes no claim.
            gen_boundary = data.get("day_claim_created_at") or boundary
            keep_stop = False
            if data.get("stop_requested"):
                stop_at = _parse_iso_ts(data.get("stop_requested_at"))
                bound = _parse_iso_ts(gen_boundary)
                if stop_at is not None:
                    if bound is None:
                        keep_stop = True   # garbled boundary: fail CLOSED
                    else:
                        try:
                            keep_stop = stop_at >= bound
                        except TypeError:  # naive-vs-aware legacy stamp
                            keep_stop = False
            fields = {
                "day_run_id": day_run_id,
                "date": date,
                "phase": "arrival",
                "seeded_at": oc.iso(oc.utc_now()),
            }
            if not keep_stop:
                fields["stop_requested"] = False
            data.update(fields)
            oc.atomic_write_json(p, data)
    except Exception as e:  # noqa: BLE001 — the day never breaks on the seed
        if _warn_once("seed_session_control", being):
            warnings_ledger.note(
                "session_seed_write_failed",
                f"_seed_session_control failed: {type(e).__name__}")


# ── status (single-author contract) ──────────────────────────────────────────
# day_runtime publishes per-turn status into the being's session_control.json
# ONLY — it NEVER writes the shared orchestra state.json. The Conductor is the
# sole state.json author (_assemble_state reads these fields + the ledger).
def _publish_status(being: str, beings_root, *,
                    launch_identity: str | None = None, **fields) -> None:
    """Merge status fields into session_control.json (atomic). Preserves keys
    we don't set (notably stop_requested). Best-effort; never breaks the day.

    A final status stamps day_outcome_identity only when this process owns the
    claim: the caller's own launch identity (the runtime's --spawned-at) matches
    day_claim_created_at, and the claimed pid is this process. A manual or
    different runtime does not borrow the identity on disk.

    BUG-69 sibling (INN-01): still best-effort, but a failed status write is no
    longer silent — it increments the warnings ledger once per being (surfaced on
    House Vitals). The console/status card would otherwise go stale with no signal."""
    try:
        p = _session_control_path(being, beings_root)
        p.parent.mkdir(parents=True, exist_ok=True)
        # BUG-14: hold the sibling-dotfile RMW lock across read→merge→write so a
        # concurrent stop-writer (the being's stop_session tool, the Steward /
        # console / conductor stop) can't have its stop_requested clobbered.
        # R2-004: fail closed. A status publish that can't take the lock RAISES
        # (LockUnavailable) rather than clobber a concurrent stop_requested; the
        # except below notes it once on House Vitals and the day continues (status
        # is transient — re-published next tick).
        with file_lock.locked_file(p, strict=True):
            data = oc.read_json(p)
            if fields.get("phase") == "ended":
                claim_id = data.get("day_claim_created_at")
                claim_pid = data.get("day_run_pid")
                if (isinstance(launch_identity, str) and launch_identity
                        and claim_id == launch_identity
                        and claim_pid == os.getpid()):
                    fields["day_outcome_identity"] = launch_identity
            data.update(fields)
            oc.atomic_write_json(p, data)
    except Exception as e:  # noqa: BLE001 — the day never breaks on a status write
        if _warn_once("publish_status", being):
            warnings_ledger.note(
                "session_status_write_failed",
                f"_publish_status failed: {type(e).__name__}")


def _read_day_summary(being: str, beings_root) -> str:
    """Being-curated one-liner from a daybook 'summary' section, if any. This is
    the ONLY free-text field surfaced to the console (§9); never note content."""
    text = world.read_daybook(being, beings_root=beings_root)
    if not text:
        return ""
    _pre, secs = world._split_sections(text)
    for name, body in secs:
        if name.lower().startswith("summary"):
            lines = [ln.strip() for ln in body if ln.strip()]
            return lines[0] if lines else ""
    return ""


def _is_paid_handle(handle) -> bool:
    """A handle whose turns bill: on the roster's API list
    (model_swap.is_api_model) or of an API provider family
    (oc.is_api_model_handle — decided WITHOUT the price table, so a missing
    price row never makes a paid model look free). Never raises."""
    try:
        return bool(model_swap.is_api_model(handle)
                    or oc.is_api_model_handle(handle))
    except Exception:
        return False


def _unpriced_paid(handle) -> bool:
    """True for a paid handle with no row in the price table. Its turns cannot
    be priced — oc.estimate_cost returns 0.0 for a handle it has no row for —
    so the day must say so rather than let it read as free. Never raises."""
    try:
        return (_is_paid_handle(handle) and not isinstance(
            oc.read_json(oc.PRICES_PATH).get(handle), dict))
    except Exception:
        return False


def _status_fields(being: str, date: str, day_run_id: str, place: str,
                   turns: int, model: str, counters: dict, streak: int,
                   beings_root, *, phase: str,
                   ended_by=None, ended_at=None,
                   winding_down: bool = False,
                   token_budget=None,
                   cost_unknown: bool = False) -> dict:
    """The §9 console field set, derived from counters + the ledger. Metadata +
    the being's curated day_summary ONLY — no note content / transcript / block
    values / ids.

    `model` is the handle the being is ON (I2: the one its last turn read
    live), not the one the day started with. cost_estimate_unknown — the
    console's "cost not tracked" — is true when that model bills and nothing
    has been counted yet, and whenever a turn of this DATE ran on a paid model
    that has no price row: the dollar figure is then missing those turns,
    whatever it shows. That second fact comes from two places — `cost_unknown`
    (what this process has met) and the ledger's own sticky mark (fix round 1,
    review N2c finding 3: written with the unpriced turn's row, so it outlives
    a same-date restart; never inferred from the current model)."""
    led = oc.ledger_total(being, date)
    cost = float(led.get("cost_usd", 0.0))
    api = _is_paid_handle(model)
    cost_unknown = bool(cost_unknown or led.get("cost_estimate_unknown"))
    fields = {
        "day_run_id": day_run_id,
        "phase": phase,
        "current_place": place,
        "model": model,
        "turns_today": int(led.get("turns", 0)),
        "tokens_today": int(led.get("total_tokens", 0)),
        "cost_today_usd": cost,
        "cost_estimate_unknown": bool(cost_unknown or (api and cost == 0.0)),
        "token_budget": (int(token_budget) if token_budget else None),
        "winding_down": bool(winding_down),
        "places_visited_today": dict(counters.get("places_visited", {})),
        "produced": {"images": int(counters.get("images", 0)),
                     "files_written": int(counters.get("files_written", 0))},
        "threads_touched": int(counters.get("threads_touched", 0)),
        "notes_for_grant_pending": int(counters.get("notes_for_grant", 0)),
        "day_summary": _read_day_summary(being, beings_root),
        "floor_held": oc.floor_active(being),
        "attention_flag": bool(streak > SAME_PLACE_BACKSTOP_THRESHOLD),
    }
    if ended_by is not None:
        fields["ended_by"] = ended_by
    if ended_at is not None:
        fields["ended_at"] = ended_at
    return fields


def _runlog_path(being: str, date: str, day_run_id: str) -> Path:
    return oc.ORCHESTRA_ROOT / "runlogs" / oc.safe_being_name(being) / \
        f"{date}__run-{day_run_id}.log"


def _runlog(being: str, date: str, day_run_id: str, msg: str) -> None:
    try:
        p = _runlog_path(being, date, day_run_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"{oc.iso(oc.utc_now())} | {msg}\n")
    except OSError:
        pass


# BUG-69 / INN-01: a fail-soft site that keeps failing must not spam the runlog or
# the warnings ledger every tick. day_runtime runs one process per being-day, so a
# process-lifetime dedup set bounds a persistent breakage to a SINGLE ledger
# increment + runlog line per (kind, being, date).
_warned_kinds: set[tuple] = set()


def _warn_once(*key) -> bool:
    """True at most once per key in this process (see _warned_kinds)."""
    if key in _warned_kinds:
        return False
    _warned_kinds.add(key)
    return True


def gen_run_id() -> str:
    return uuid.uuid4().hex[:12]


# ── input gathering for cards (filesystem only; threads passed in / Letta-read
#    at run; in dry-run we pass None) ─────────────────────────────────────────
# The being's handoff to tomorrow-self is shown in FULL on the arrival card; a
# very long note is truncated with a trailing ellipsis so the truncation is
# honest (INN-03). ~500 chars keeps a rich multi-line handoff intact.
HANDOFF_CAP_CHARS = 500


def _read_for_tomorrow(being: str, beings_root) -> str | None:
    """The being's own 'For tomorrow-me' handoff, in FULL: every non-empty line
    of the section, joined, capped at HANDOFF_CAP_CHARS with a trailing '…' when
    longer (the truncation shown honestly). None when there is no daybook / no
    section / no lines — the arrival card then reads '—' exactly as before.
    Filesystem-only; never raises the loop."""
    text = world.read_daybook(being, beings_root=beings_root)
    if not text:
        return None
    _pre, secs = world._split_sections(text)
    sec = world._find_section(secs, "For tomorrow-me")
    if not sec:
        return None
    lines = [ln.strip() for ln in sec[1] if ln.strip()]
    if not lines:
        return None
    joined = "\n".join(lines)
    if len(joined) > HANDOFF_CAP_CHARS:
        joined = joined[:HANDOFF_CAP_CHARS].rstrip() + "…"
    return joined


def _gather_states(being: str, beings_root) -> dict:
    return {p: world.read_room_state(being, p, beings_root=beings_root)
            for p in world.PLACES}


def _active_thread_lines(threads_value: str) -> list[str]:
    """Bullet lines under the threads block's '## Active' header, minus the
    shipped scaffold example (SELF_STATE_AND_THREADS_V1). Dumb + forgiving
    (INN-03): a being with real active threads yields them; a being that never
    edited its threads yields [] so the card honestly reads 'none noted' rather
    than echoing the scaffold text back as if it were a real thread."""
    out: list[str] = []
    in_active = False
    for raw in (threads_value or "").splitlines():
        s = raw.strip()
        if s.startswith("## "):
            in_active = s[3:].strip().lower().startswith("active")
            continue
        if not in_active or not s:
            continue
        body = s.lstrip("-*•").strip()
        if body.startswith("["):                 # drop a leading [active]/… tag
            close = body.find("]")
            if close != -1:
                body = body[close + 1:].strip()
        if not body:
            continue
        if "Thread name" in body and "one sentence about" in body:
            continue                             # the shipped scaffold example
        out.append(body)
    return out


# ~200 chars keeps the arrival/map "open threads" line compact; a longer set is
# truncated with a trailing ellipsis (honest about its own truncation).
THREADS_CAP_CHARS = 200


def _threads_active_short(client, agent_id: str) -> str | None:
    """The being's ACTIVE open threads, compressed for the arrival + map cards —
    ONE Letta read, taken once at wake and reused for the day. Reads the being's
    own `threads` block (the blocks.list idiom), extracts the active lines
    (_active_thread_lines), joins them, caps at THREADS_CAP_CHARS with a trailing
    '…'. ANY error, no block, or no active threads -> None -> the card renders
    'none noted' exactly as before. Never raises; the value flows ONLY into the
    being's own prompt card (§4 privacy — never the Steward console / state)."""
    try:
        value = None
        for blk in client.agents.blocks.list(agent_id=agent_id):
            if getattr(blk, "label", None) == "threads":
                value = getattr(blk, "value", None)
                break
        if not value:
            return None
        active = _active_thread_lines(value)
        if not active:
            return None
        joined = " · ".join(active)
        if len(joined) > THREADS_CAP_CHARS:
            joined = joined[:THREADS_CAP_CHARS].rstrip() + "…"
        return joined
    except Exception:
        return None


def _almanac_line(being: str, date_str: str, manifest_almanac, *,
                  beings_root, persist: bool = True, staged=None) -> str | None:
    """The Almanac's day-side line (WILD-04): "Today is the first day of
    autumn." for the arrival card + a fresh daybook, when the day's LOCAL
    date is a season turning or a Steward-entered shared date (the manifest
    almanac: mapping, passed in — the runner already loaded the manifest for
    its gates). Shares the CONVERSE path's Steward/almanac_state.json latch —
    one occasion is announced once per date, whichever surface speaks first.
    persist=False computes without writing (the dry-run preview, and the
    live day, which writes the latch only after the arrival turn completes).
    `staged`, when given, receives the new state so that later write can
    use it. FAIL-OPEN: any error -> None -> the card renders exactly as before."""
    try:
        if not getattr(hearth_config, "ALMANAC_NOTE_ENABLED", True):
            return None
        today = datetime.strptime(date_str, "%Y-%m-%d").date()
        home = Path(beings_root) / world._validate_being(being)
        state_path = home / "Steward" / "almanac_state.json"
        prev = oc.read_json(state_path, default={})
        dates = temporal_grounding.steward_dates(manifest_almanac)
        note, new_state = temporal_grounding.compute_almanac_note(
            today, getattr(hearth_config, "ALMANAC_SEASONS", ()), dates, prev)
        if new_state is not prev and staged is not None:
            staged.append(new_state)
        if persist and new_state is not prev:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            oc.atomic_write_json(state_path, new_state)
        return note
    except Exception:
        return None


def _commit_almanac_staged(being: str, beings_root, staged) -> None:
    """Write the almanac latch the arrival turn has now delivered. The
    Lounge's rule: the once-only latch is spent only after the line was
    said. A skipped or failed arrival leaves it so the Lounge can still
    say the line. FAIL-OPEN: a failed write never fails the day."""
    if not staged:
        return
    try:
        home = Path(beings_root) / world._validate_being(being)
        state_path = home / "Steward" / "almanac_state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        oc.atomic_write_json(state_path, staged[-1])
    except Exception:
        return


def _hours_since_last(being: str, beings_root) -> float | None:
    """Hours since the being's most recent archived daybook — its last lived day
    — from the newest file mtime under archive_dir(). None when there is no prior
    archive (a first-ever day) or on any error, so the arrival card simply omits
    the 'since you were last awake' line. Filesystem-only; existing artifacts
    only (no marker is written); never raises the loop."""
    try:
        arc = world.archive_dir(being, beings_root=beings_root)
        if not arc.is_dir():
            return None
        mtimes = [e.stat().st_mtime for e in arc.iterdir()
                  if e.is_file() and not e.is_symlink()]
        if not mtimes:
            return None
        delta = time.time() - max(mtimes)
        return delta / 3600.0 if delta >= 0 else None
    except Exception:
        return None


# ── the wrap (§7) ────────────────────────────────────────────────────────────
WRAP_STEPS = [
    ("surface", "[Hearth] Here is your day — your daybook as it stands. "
                "Take a moment with it."),
    ("reconcile", "[Hearth] Look over your open loops. If any are finished, "
                  "close them so tomorrow-you isn't handed stale work: "
                  "daybook_note(\"Open loops\", \"DONE: <the loop>\"). Leave the "
                  "ones still in progress as they are."),
    ("threads", "[Hearth] Any ongoing intentions to carry? Update your threads "
                "if so — your call."),
    ("journal", "[Hearth] Anything worth keeping? Write a journal entry if you "
                "want to."),
    ("self_state", "[Hearth] Has your compass shifted? Update your self-state if "
                   "it has."),
    ("grant", "[Hearth] Anything for Grant? Leave it in your Mailbox, or note it "
              "for later — your choice."),
    ("tomorrow", "[Hearth] A note for tomorrow-you? Add it to your daybook under "
                 "'for tomorrow' if you like."),
    ("summary", "[Hearth] Optional: one line summing up your day, for the "
                "console."),
]

# O3-13: a day the Steward stopped closes with ONE turn, not the eight above.
# Plain and bland on purpose; it asks for nothing and names the being's own
# tools as the way to keep anything. Its last sentence promises the filing
# only for a turn that finishes cleanly: a closing turn left unsettled is not
# archived (Kimi L9).
STOP_CLOSING_STEP = (
    "stop_closing",
    "[Hearth] Your day has been stopped, so this is its one closing turn. "
    "If there is anything you want to keep — an open loop, a note for "
    "tomorrow-you, something for Grant — write it now with your own tools. "
    "Once this turn has finished cleanly, your daybook is filed.")


def _cost_ceiling_reached(being: str, date: str, cost_ceiling) -> bool:
    """True when the being's ledgered spend for the LOCAL date has reached the
    hard money ceiling. ONE place, so arrival, the pause notice, the agency
    loop, and every wrap step gate on the same arithmetic (R2-009). None ->
    no ceiling -> False."""
    if cost_ceiling is None:
        return False
    return float(oc.ledger_total(being, date).get("cost_usd", 0.0)) \
        >= float(cost_ceiling)


def run_wrap(client, being: str, agent_id: str, date: str, *,
             model_handle: str | None = None, beings_root, day_run_id: str,
             max_steps: int | None = None, cost_ceiling=None,
             record: DayTurnRecord | None = None,
             after_turn=None) -> None:
    """Guided being-authored distillation. Honors the lease; hard HALT aborts
    it. The being writes via its OWN tools; the runner never writes
    self_state/threads/journal. Each step is bounded by max_steps like every
    other turn.

    O3-13: a graceful Stop (session_control stop_requested) used to be ignored
    here, so Stop was followed by up to eight more turns. Now, read before
    every step: a Stop on record when the wrap has sent nothing yet is
    answered with ONE closing turn (STOP_CLOSING_STEP) and the wrap ends; a
    Stop that arrives after a wrap step has been sent ends the wrap there (no
    further turn starts). run_day still archives afterwards.

    R2-009: the wrap is up to eight PAID calls — with a cost_ceiling, the
    ledger is re-checked before EVERY step, so a day that entered the wrap
    just under the ceiling overshoots by at most one turn, never eight.

    I2: each step is priced at the model it reads live (do_turn); `record` is
    handed to every step so the day can follow it. `model_handle` is accepted
    for callers written against the old signature and ignored.
    after_turn (fix round 1, review N2c finding 2): called after EVERY wrap
    attempt — the lease-retry attempt and an attempt that raises included — so
    the day follows each one's model as it does for every other turn. The wrap
    is up to eight turns; following only the last one lost a model change in
    the middle (and with it an unpriced paid turn's "cost not tracked").

    I6: a step whose own turn is left unsettled ENDS the wrap — every later
    step would only be refused by it, two lease waits each — and run_day then
    decides about the archive."""
    def _step(prompt: str) -> None:
        try:
            do_turn(client, being, agent_id, prompt, "wrap",
                    date=date, beings_root=beings_root,
                    max_steps=max_steps, record=record)
        finally:
            if after_turn is not None:
                after_turn()

    sent = 0
    for title, prompt in WRAP_STEPS:
        closing = False
        if _read_stop_requested(being, beings_root) and not _STOP["requested"]:
            if sent:
                _runlog(being, date, day_run_id,
                        f"wrap shortened: Stop — ended before step {title!r}; "
                        "no further turn was sent")
                return
            closing = True
            title, prompt = STOP_CLOSING_STEP
        sent += 1
        if _cost_ceiling_reached(being, date, cost_ceiling):
            _runlog(being, date, day_run_id,
                    f"wrap stopped before step {title!r}: daily cost ceiling "
                    "reached")
            return
        if oc.halt_active():
            _runlog(being, date, day_run_id, "wrap aborted: HALT")
            return
        if _STOP["requested"]:
            # SIGTERM = the service is going down. Skip the remaining
            # conversational wrap steps rather than run 8 turns past the
            # shutdown grace and get SIGKILLed mid-stream (a zombie Letta run);
            # run_day still archives after run_wrap returns. (BUG-15; a
            # graceful Stop is the one-closing-turn branch above, O3-13.)
            _runlog(being, date, day_run_id, "wrap shortened: SIGTERM")
            return
        try:
            _step(prompt)
        except oc.LeaseBusy:
            # The wrap must close cleanly; wait once more, then skip the step.
            try:
                _step(prompt)
            except Exception:
                _runlog(being, date, day_run_id, f"wrap step {title} skipped (lease)")
        except Exception as exc:  # noqa: BLE001
            _runlog(being, date, day_run_id,
                    f"wrap step {title} error: {_failure_words(exc)}")
        if _own_turn_unresolved(being, record):
            _runlog(being, date, day_run_id,
                    f"wrap stopped at step {title!r}: its turn did not end "
                    f"cleanly and is not settled yet — the remaining steps "
                    f"were not sent")
            return
        if closing:
            _runlog(being, date, day_run_id,
                    "wrap shortened: Stop — one closing turn in place of "
                    "the full wrap")
            return


# ── day config accessors ─────────────────────────────────────────────────────
def _day_get(day: dict, key: str, default=None):
    return (day or {}).get(key, default)


class DayPlanError(ValueError):
    """A day-plan number the runner cannot use (O1). The message names the
    program field and never echoes the value."""


_COST_FIELD = ("daily_cost_ceiling_usd", "cost ceiling")
_BUDGET_FIELD = ("daily_token_budget", "token budget")


def _plan_problem(field: str, label: str) -> str:
    """The runner's own sentence for an unusable day-plan number — the field,
    never its value."""
    return (f"the day plan's {label} ({field}) is not a usable number — set it "
            f"again in the Orchestra's Day plan")


def _plan_number(value, field: str, label: str):
    """value as a finite number >= 0 — None for null/blank. A valid int/float
    comes back UNCHANGED; text is parsed (a hand-edited "5" works); bool, a
    list/dict, unparsable text, NaN/inf, an integer too large for a float
    (10**400 is valid JSON) and negatives raise DayPlanError naming the field
    (validate_program refuses all of these at save; a hand-edited program.json
    never passes through it)."""
    msg = _plan_problem(field, label)
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
        except (ValueError, OverflowError):
            raise DayPlanError(msg) from None
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DayPlanError(msg)
    else:
        num = value
    try:
        finite = math.isfinite(num)   # an int past float range: OverflowError
    except OverflowError:
        raise DayPlanError(msg) from None
    if not finite or num < 0:
        raise DayPlanError(msg)
    return num


def _coerce_cost_ceiling(value):
    """The hard money stop (USD) or None — coerced ONCE at consumption (O1)."""
    return _plan_number(value, *_COST_FIELD)


def _coerce_token_budget(value):
    """The soft wind-down target (whole tokens) or None — coerced ONCE at
    consumption (O1). 0 keeps its old meaning: no wind-down."""
    num = _plan_number(value, *_BUDGET_FIELD)
    if num is None or isinstance(num, int):
        return num
    return int(num)


def _day_plan_numbers(day: dict):
    """(cost_ceiling, token_budget, problem) for run_day — the two numbers
    coerced, or (None, None, <the runner's own sentence for the first unusable
    one>). Built from the field constants, never from an exception's text."""
    try:
        cost = _coerce_cost_ceiling(_day_get(day, "cost_ceiling"))
    except DayPlanError:
        return None, None, _plan_problem(*_COST_FIELD)
    try:
        budget = _coerce_token_budget(_day_get(day, "token_budget"))
    except DayPlanError:
        return None, None, _plan_problem(*_BUDGET_FIELD)
    return cost, budget, None


def _post_swap_line(handle: str, post: dict, resumed: bool = False) -> str:
    """The day log's one line about the day's model (P2-O2): the handle, the
    settings read back after the shared post-swap step, the manifest record,
    any failed part by exception TYPE name, and whether the settlement is still
    owed (fix round 1). `resumed`: the being was already on the day's model and
    this day finished a swap onto it that had been cut short. Never an id,
    never text."""
    settled = post.get("settled") or {}

    def _v(key):
        val = settled.get(key)
        return "unread" if val is None else str(val)

    errors = post.get("errors") or {}
    if "handle" in errors:
        # Integration review I1: the shared step found the being on another
        # model than the day's and settled nothing — never "moved to".
        return (f"model: the move to {handle} did not take — the being is not "
                f"on it ({errors['handle']}); nothing was settled, and "
                f"settling is still owed — the next day or Session on this "
                f"model retries")
    lead = (f"model: finished settling {handle} (a swap onto it had been cut "
            f"short)" if resumed else f"model: moved to {handle} for the day")
    line = (f"{lead} — window "
            f"{_v('context_window')}, temperature {_v('temperature')}, "
            f"max output {_v('max_tokens')}")
    if post.get("manifest_recorded"):
        line += "; recorded in the manifest (runtime.model)"
    else:
        line += (f"; NOT recorded in the manifest "
                 f"({errors.get('manifest', 'not attempted')})")
    for stage in ("window", "temperature", "reasoning"):
        if stage in errors:
            line += f"; the {stage} step failed ({errors[stage]})"
    if post.get("settlement_complete") is False:
        line += ("; settling is still owed — the next day or Session on this "
                 "model finishes it")
    return line


def _put_model_back(client, being: str, agent_id: str, before,
                    day_model) -> tuple:
    """O3-05: a day that moved the being onto its model and then could not run
    on it puts the being back on the model it had before the day — the same
    sequence that moved it (the owed marker, the two-step swap, the shared
    post-swap step). The CALLER holds the being's turn lease.

    Only ever undoes the day's own move: a being found on any model other
    than the day's (already back, or moved by another surface meanwhile) is
    left as it is. Returns (handle the being is on now, or None when that
    could not be established; one plain sentence for the day log — handles
    and exception TYPE names only). Never raises."""
    owed = (f"it may still be on {day_model} — apply {before} in the "
            f"Well-Being Center")
    try:
        live = _live_model(client, agent_id)
    except Exception as e:  # noqa: BLE001 — reported, type only
        return None, (f"the being's model could not be read "
                      f"({type(e).__name__}); {owed}")
    if live == before:
        return live, f"the being is on {before}, the model it had before the day"
    if live != day_model:
        return live, (f"the being is on {live}, which is not this day's model "
                      f"— left as it is")
    try:
        try:
            manifest, manifest_ok = being_config.load(being), True
        except Exception:  # noqa: BLE001
            manifest, manifest_ok = {}, False
        model_swap.mark_settlement_pending(being, before)
        swap = model_swap.two_step_model_swap(client, agent_id, before,
                                              being=being)
        post = model_swap.apply_post_swap_settings(
            client, agent_id, before, manifest, being=being,
            manifest_unavailable=not manifest_ok, swap=swap)
    except Exception as e:  # noqa: BLE001 — reported, type only
        return None, (f"putting the being back on {before} failed "
                      f"({type(e).__name__}); {owed}")
    after = swap.get("after") if isinstance(swap, dict) else None
    if after != before:
        return after, f"putting the being back on {before} did not take; {owed}"
    line = f"the being was put back on {before}, the model it had before the day"
    if isinstance(post, dict) and (post.get("errors")
                                   or post.get("settlement_complete") is False):
        line += ("; some of that model's settings are still to be settled — "
                 "re-apply it in the Well-Being Center")
    return before, line


# ── the agency loop ──────────────────────────────────────────────────────────
# O3: the Conductor's "also awake" note rides into the being's own prompt, so it
# is held to ONE line of bounded length (a newline in it must never start a line
# of its own on the arrival card).
MAIL_NOTE_CAP_CHARS = 300


def _one_line_note(note) -> str | None:
    """The Conductor's note as one line (all whitespace runs -> one space),
    capped at MAIL_NOTE_CAP_CHARS with an honest trailing '…'; None when empty
    or not a string."""
    if not isinstance(note, str):
        return None
    text = " ".join(note.split())
    if not text:
        return None
    if len(text) > MAIL_NOTE_CAP_CHARS:
        text = text[:MAIL_NOTE_CAP_CHARS].rstrip() + "…"
    return text


def _follow_live_model(being: str, date: str, day_run_id: str, believed,
                       record: DayTurnRecord, handles_seen: dict, *,
                       beings_root) -> str:
    """I2: after a turn, make the day follow the model that turn read live.
    Returns the handle the day now names — `believed`, unless the turn read
    another one.

    A change means another surface moved the being between two day turns. The
    day says so once: a day-log line (both handles) and a line under the
    daybook's Today — the page's own "began … · model …" attribution, carried
    on. It never moves the being back.

    The first time the day meets a handle it also asks whether that handle is
    PAID WITH NO PRICE ROW. Such a turn cannot be priced (oc.estimate_cost
    returns 0.0 for it), so the dollar ceiling cannot see it: handles_seen
    [handle] records that for the day's status (cost_estimate_unknown), with
    one day-log line and one House Vitals note. The turn cap and the token
    budget still bound the day.

    Runs in a finally, so it never raises."""
    live = getattr(record, "model", None)
    if not isinstance(live, str) or not live:
        return believed
    try:
        if believed and live != believed:
            _runlog(being, date, day_run_id,
                    f"model: the being is now on {live} (it was on {believed}) "
                    f"— changed outside this day; turns from here are priced "
                    f"as {live}. The day does not move it back.")
            try:
                _safe_daybook_append(
                    being, "Today",
                    f"from {_hhmm()} · model {live} (was {believed})",
                    beings_root=beings_root)
            except Exception as e:  # noqa: BLE001 — the day never breaks on it
                _runlog(being, date, day_run_id,
                        f"WARN: the daybook's model line could not be written "
                        f"({type(e).__name__})")
        if live not in handles_seen:
            handles_seen[live] = _unpriced_paid(live)
            if handles_seen[live]:
                _runlog(being, date, day_run_id,
                        f"WARNING: {live} is a paid model with no price row — "
                        f"its turns add $0 to the day's cost, so the dollar "
                        f"ceiling cannot see them (cost not tracked); the turn "
                        f"cap and the token budget still apply")
                if _warn_once("day_model_unpriced", being, date, live):
                    warnings_ledger.note(
                        "day_model_unpriced",
                        f"{being}: a day turn ran on {live}, a paid model with "
                        f"no price row — its cost is not counted")
    except Exception:  # noqa: BLE001 — reporting must never break the day
        pass
    return live


def run_day(client, being: str, day: dict, date: str, *,
            beings_root=world.DEFAULT_BEINGS_ROOT,
            dry_run: bool = False, day_run_id: str | None = None,
            spawned_at: str | None = None,
            mail_note: str | None = None) -> dict:
    """Run one living day for `being`. dry_run=True makes ZERO Letta calls and
    prints the planned flow. Returns a small result dict.

    The day's model — the contract (P2-O2): when the day plan names a model the
    being is not on, the day moves the being onto it before arrival, under the
    being's turn lease, with the WBC model apply's exact sequence: the two-step
    swap, then the shared post-swap step (model_swap.apply_post_swap_settings —
    the window rule for the body, a llama.cpp body's card temperature, the
    output cap) and runtime.model recorded in the manifest. A day that RAN never
    swaps back: when it ends the being stays on the day's model, and its
    manifest says so. To return the being to another model, apply it in the
    Well-Being Center (or the Lounge). The one exception (O3-05) is a day that
    could not run on its model at all — the move itself failed partway, or
    turns were tried on the model the day had just moved the being to and NOT
    ONE completed (a local model server that is not running, say): the being
    is put back on the model it had before the day (_put_model_back), no wrap
    prompt is sent, and the day ends saying so. A day plan naming the model the being is already on
    changes nothing — unless a swap onto that model was cut short (the
    manifest's runtime.model_pending names it, written before the swap's first
    write), and then this day finishes the settlement under the same lease.
    The manifest is read fresh under that lease; if that read fails, the
    day's window is left undecided and the settlement stays owed (an earlier
    read is never a stand-in — a window may have been saved meanwhile), and a
    same-model day settles nothing, since whether anything is owed is unknown.

    The day's money (I2): the model stage's read is only where the day STARTS.
    Every turn re-reads the being's model under its own lease, just before it
    is sent, and is priced at that handle (do_turn) — the Well-Being Center,
    the Lounge and a Session may each move the being to another model while
    the day is between turns. The cost ceiling is a daily dollar amount: when
    the model changes, the ledger simply keeps accumulating at the new model's
    price (onto a paid model the ceiling starts to count; onto a local one the
    later turns cost nothing, and what was already spent still counts). The
    day's status, day log and daybook follow the change (_follow_live_model);
    the day itself never moves the being back. A paid model with no price row
    cannot be priced — orchestra_common.estimate_cost returns 0.0 for it — so
    its turns add nothing to the ledger and the day says the cost is not
    tracked rather than let it read as free. That mark is written into the
    date's ledger with the turn's own row, so a restart on the same date
    still knows the dollar total is incomplete.

    A turn that fails (I6; fix round 1): a turn of the day fails when it
    raises, or when its stream drains without completing (an error event, a
    failed or cancelled stop, no stop: do_turn raises TurnNotCompleted).
    Nothing from a failed turn is acted on. What follows turns on whether the
    turn is SETTLED — the Hearth has seen its run end — which the day asks
    without holding the lease, waiting up to OWN_TURN_SETTLE_WAIT_S:
      * a failed ARRIVAL ends the day ended_by="error"; no agency turn follows;
      * a day that tried turns and completed NONE (a failed arrival; or no
        arrival and only failed agency turns) sends no wrap prompt (O3-05).
        If the day had moved the being onto its model, the being is put back
        and the day ends ended_by="model_no_answer" (a day the hard $ stop
        ended keeps "cost_ceiling");
      * a failed AGENCY turn that is settled is logged, counted against the
        turn cap with what it spent, and the day goes on to its next ordinary
        turn — MAX_CONSECUTIVE_FAILED_TURNS in a row end the day as an error
        (a completed agency turn resets the count);
      * a failed PAUSE NOTICE that is settled is logged, and the pause is
        honoured without it;
      * a failed turn that is NOT settled ends the day as an error.
    The day closes (the wrap, the archive) only over a settled last turn: if
    it is still unsettled the wrap and the archive are not run and the daybook
    is left open as it is — nothing is filed as finished over a run nobody has
    seen end. Being refused by that same unsettled turn is never reported as
    lease contention ("lease_busy"); another surface's turn still is.

    mail_note (O3): the Conductor's "Also awake in the Hearth right now: …"
    line — the names of the beings whose day is live — rendered on the arrival
    card as one line; absent/blank -> the card is unchanged."""
    day_run_id = day_run_id or gen_run_id()
    # HR-006: the day-start boundary for the seed's stale-stop clear. The
    # conductor passes its spawn instant (--spawned-at); a manual CLI run
    # falls back to the runner's own start instant.
    spawned_at = spawned_at or oc.iso(oc.utc_now())
    requested_model = _day_get(day, "model")
    turn_cap = oc.clamp_daily_turn_cap(_day_get(day, "turn_cap", oc.DEFAULT_DAILY_TURN_CAP))
    # O1: the two numbers the brakes compute with are coerced ONCE, here. A
    # hand-edited program.json never passes validate_program, and float("abc")
    # used to raise out of run_day at the first ceiling check — a half-open day.
    # A value the runner cannot use ends the live day below, before any model
    # call; it is never guessed (a guessed money ceiling is a disarmed one).
    # cost_ceiling: USD or None; token_budget: the soft wind-down target or None.
    cost_ceiling, token_budget, plan_error = _day_plan_numbers(day)
    # Clamp AT CONSUMPTION (oc.clamp_inner_step_cap): validate_program only
    # guards the PUT /program save path — a hand-edited program.json or a raw
    # CLI flag reaches here unvalidated, and an over-max/zero/garbage value
    # would silently disarm the heartbeat brake. The clamped value is the one
    # truth for max_steps AND the step-cap watchdog below.
    inner_step_cap = oc.clamp_inner_step_cap(
        _day_get(day, "inner_step_cap", DEFAULT_INNER_STEP_CAP))
    intention = _day_get(day, "intention")  # optional steward note for the arrival
    opening_message = _day_get(day, "opening_message")  # optional arrival template
    pause_message = _day_get(day, "pause_message")      # optional pause-notice text
    intention_label = _day_get(day, "intention_label")  # optional steward-note label

    # Gates (filesystem reads of the being yaml; not Letta). Degrade in dry-run
    # when the sample being isn't provisioned.
    agent_present, archived, has_cap = False, False, False
    almanac_cfg = None   # the manifest almanac: mapping (WILD-04), if any
    cfg: dict = {}       # the manifest (P2-O2: its context_window override)
    try:
        cfg = being_config.load(being)
        agent_present = bool(cfg.get("agent_id"))
        archived = str(cfg.get("status", "")).lower() == "archived"
        has_cap = (being_config.capability(being, "autonomy")
                   or being_config.capability(being, "autonomous_sessions"))
        almanac_cfg = cfg.get("almanac")
    except (FileNotFoundError, ValueError):
        pass

    if dry_run:
        _print_dry_run(being, date, day_run_id, requested_model, turn_cap,
                       cost_ceiling, agent_present, archived, has_cap,
                       inner_step_cap, token_budget, intention,
                       opening_message, pause_message, intention_label,
                       almanac_cfg=almanac_cfg,
                       beings_root=beings_root, plan_error=plan_error)
        return {"dry_run": True, "being": being, "date": date,
                "day_run_id": day_run_id}

    # ---- live path (NOT exercised this pass; no probe, no Letta turns) ----
    _install_signal_handlers()
    if not agent_present:
        return {"ended_by": "no_agent", "being": being, "day_run_id": day_run_id}
    if archived:
        return {"ended_by": "archived", "being": being, "day_run_id": day_run_id}
    if not has_cap:
        return {"ended_by": "no_capability", "being": being, "day_run_id": day_run_id}

    # O1: a day-plan number the runner cannot use ends the day HERE — before
    # the lease, the model read or any turn — with a final status and one
    # runlog sentence naming the field. Nothing was opened, so there is nothing
    # to wrap or archive (an existing active daybook is left as it is).
    if plan_error is not None:
        _publish_status(being, beings_root, day_run_id=day_run_id,
                        phase="ended", ended_by="error",
                        ended_at=oc.iso(oc.utc_now()),
                        launch_identity=spawned_at)
        _runlog(being, date, day_run_id,
                f"day ended: error before arrival — {plan_error}")
        return {"ended_by": "error", "being": being, "day_run_id": day_run_id}

    agent_id = being_config.agent_id_for(being)

    # GPT-NEW-007: the fresh model read, the comparison, and the COMPLETE
    # two-step swap all happen UNDER the ordinary blocking per-being turn lease —
    # the same lease + holder ("conductor") every day turn takes via do_turn, and
    # the same preflight-lease shape run_session uses for its startup swap. So the
    # day never mutates model config while another surface (Lounge / Session /
    # Hands / Telegram) owns the being's turn. On contention past the wait
    # timeout, end the day-start cleanly BEFORE any mutation (no partial swap);
    # nothing was changed. The harmless filesystem scaffolding below (almanac
    # latch, .runtime tree, daybook + session_control seed) stays OUTSIDE the
    # lease — it is per-being and touches no Letta state.
    post_swap = None   # P2-O2: what the shared post-swap step applied, if a swap ran
    settling_resumed = False   # fix round 1: this day finished a cut-short swap
    settling_unknown = False   # fix round 3: same model, manifest unreadable
    moved_from = None          # O3-05: the model the day moved the being OFF
    try:
        with oc.turn_lease(being, "conductor", blocking=True,
                           timeout_s=oc.LEASE_WAIT_TIMEOUT_S):
            # Truthful current model from live llm_config; swap only on success.
            cur_model = model_swap._handle_of(
                client.agents.retrieve(agent_id=agent_id).llm_config)
            model_before = cur_model
            # The manifest is read FRESH here, inside the lease: the post-swap
            # step below is the only place a window the Steward saved for this
            # handle (J1's per-handle overrides) reaches an Orchestra day, and
            # its runtime.model_pending says whether a swap onto the day's
            # model was cut short (Codex on J3, finding 2) — both must be the
            # current ones. If this read fails, the start-of-day read is NOT a
            # stand-in (fix round 3, Codex's second confirming pass): another
            # channel may have saved a window while the day waited for the
            # lease. The window is then left undecided and the settlement
            # stays owed; a same-model day cannot tell whether it is owed.
            manifest_now = cfg
            manifest_ok = True
            if requested_model:
                try:
                    manifest_now = being_config.load(being)
                except Exception:  # noqa: BLE001 — reported, type only
                    manifest_now, manifest_ok = {}, False
            # Already on the day's model: a no-op — unless a swap onto it was
            # cut short (the marker names it), and then this day finishes the
            # settlement. With no marker a tuned window is left alone.
            owed = (bool(requested_model) and requested_model == cur_model
                    and manifest_ok
                    and model_swap.pending_settlement(manifest_now)
                    == requested_model)
            settling_unknown = (bool(requested_model)
                                and requested_model == cur_model
                                and not manifest_ok)
            if requested_model and (requested_model != cur_model or owed):
                try:
                    if requested_model != cur_model:
                        # The settlement-owed marker goes in BEFORE the first
                        # swap write; if it cannot be written the swap is not
                        # started (nothing changed — model_swap_error).
                        model_swap.mark_settlement_pending(being, requested_model)
                    # Same handle: the shared swap's BUG-21 repair (reasoning
                    # budget, output cap) when needed, else no write.
                    swap_result = model_swap.two_step_model_swap(
                        client, agent_id, requested_model, being=being)
                    cur_model = swap_result.get("after") or requested_model
                except Exception as e:  # noqa: BLE001
                    # O3-05: the move may have failed PARTWAY (the handle
                    # moved, a later write did not). Under this same lease,
                    # put the being back on the model it had; say what
                    # happened in the day log (it used to say nothing).
                    now_on, back = _put_model_back(
                        client, being, agent_id, model_before, requested_model)
                    _publish_status(being, beings_root, day_run_id=day_run_id,
                                    phase="ended", ended_by="model_swap_error",
                                    ended_at=oc.iso(oc.utc_now()),
                                    model=now_on or cur_model,
                                    launch_identity=spawned_at)
                    _runlog(being, date, day_run_id,
                            f"day ended before arrival: the move to "
                            f"{requested_model} failed ({type(e).__name__}) — "
                            f"{back}. No turn was sent.")
                    return {"ended_by": "model_swap_error", "day_run_id": day_run_id}
                settling_resumed = owed
                if model_before and cur_model != model_before:
                    moved_from = model_before
                # P2-O2: the swap moved the handle only. The ONE post-swap step
                # the WBC apply runs — the window for this body, a llama.cpp
                # body's card temperature, the output cap, runtime.model
                # recorded (and the marker cleared once every part settled) —
                # runs here too, under this same lease. It never raises; what
                # it did is runlogged below. The swap's own verification of
                # the reasoning budget goes with it (integration review I7):
                # a budget that did not stick leaves the settlement owed.
                post_swap = model_swap.apply_post_swap_settings(
                    client, agent_id, requested_model, manifest_now, being=being,
                    manifest_unavailable=not manifest_ok, swap=swap_result)
                # One read-back for the runlog line: the settings the being
                # will actually run the day on (fail-soft — it only reports).
                try:
                    _settled = client.agents.retrieve(agent_id=agent_id).llm_config
                    post_swap["settled"] = {
                        k: getattr(_settled, k, None)
                        for k in ("context_window", "temperature", "max_tokens")}
                except Exception:
                    post_swap["settled"] = None
    except oc.LeaseBusy:
        # Another surface owns the being's turn — do NOT touch model config.
        # Mirrors run_session's preflight abort: end the day-start, nothing changed.
        _publish_status(being, beings_root, day_run_id=day_run_id,
                        phase="ended", ended_by="lease_busy",
                        ended_at=oc.iso(oc.utc_now()),
                        launch_identity=spawned_at)
        return {"ended_by": "lease_busy", "day_run_id": day_run_id}
    except Exception as e:  # noqa: BLE001 — O1: never a half-open day
        # The live model read (or the lease itself) failed. The lease is
        # already released by its context manager and no model config was
        # changed (a failed swap ends as model_swap_error above). Record the
        # end FIRST — a final status and a runlog line with the exception TYPE
        # only (its text can carry a URL or a provider body, OCT-04) — so the
        # console never reads "idle"; no daybook was opened yet, so there is
        # nothing to wrap or archive. Then let it reach the worker's entry
        # boundary (error_surface.worker_entry): its one bounded line with a
        # ref, the raw-detail line when HEARTH_RAW_ERROR_DIAGNOSTICS is on,
        # and a non-zero exit are how this failure is diagnosed.
        _publish_status(being, beings_root, day_run_id=day_run_id,
                        phase="ended", ended_by="error",
                        ended_at=oc.iso(oc.utc_now()),
                        launch_identity=spawned_at)
        _runlog(being, date, day_run_id,
                f"day ended: error before arrival — the model stage failed "
                f"({type(e).__name__})")
        raise

    if settling_unknown:
        # Fix round 3: already on the day's model but the manifest could not
        # be read under the lease — whether a cut-short swap onto it still
        # needs settling is unknown, so nothing was settled and any marker
        # stays for the next day, Session or Well-Being Center re-apply.
        _runlog(being, date, day_run_id,
                f"model: already on {requested_model}; the manifest could not "
                f"be read under the lease, so whether a settlement onto it is "
                f"still owed is unknown — nothing settled now (any owed marker "
                f"stays)")
    if post_swap is not None:
        # Metadata only (a handle, numbers, exception TYPE names): the console's
        # day log shows what the day put the being on. A failed part is also
        # noted once on House Vitals (the BUG-69 posture — fail-soft, not silent).
        _runlog(being, date, day_run_id,
                _post_swap_line(requested_model, post_swap,
                                resumed=settling_resumed))
        if post_swap.get("errors") and _warn_once("day_post_swap", being, date):
            warnings_ledger.note(
                "day_model_settings_failed",
                f"{being}: the day's model settings step failed "
                f"({', '.join(sorted(post_swap['errors']))})")

    # The Almanac's one line (WILD-04), computed ONCE per wake and shared by
    # the fresh daybook + the arrival card. The latch is NOT written yet:
    # the Lounge spends it only after a completed turn, and a day that
    # speaks first but does not deliver must leave it so the Lounge can
    # still say the line.
    _almanac_staged: list = []
    almanac_line = _almanac_line(being, date, almanac_cfg,
                                 beings_root=beings_root, persist=False,
                                 staged=_almanac_staged)

    # Ownership belt-and-suspenders: pre-create the .runtime tree + daybook as
    # core BEFORE any in-container tool runs, so both dir and file are core-owned
    # and the runner can always atomically overwrite (adjustment #2).
    world.ensure_dirs(being, beings_root=beings_root)
    _daybook_ceiling = cost_ceiling if cost_ceiling is not None else "unknown"
    if not world.daybook_path(being, beings_root=beings_root).is_file():
        world.init_daybook(
            being, date=date, time=_hhmm(), model=cur_model,
            budget_cap=turn_cap, ceiling=_daybook_ceiling,
            beings_root=beings_root,
            almanac_line=almanac_line)
    else:
        # O3-03: a daybook that lives on from an earlier day is headed for
        # THIS day. Fail-soft: a page that cannot be re-headed never stops
        # the day (it reads as it did before this fix), and the log says so.
        try:
            _open_today(being, date=date, time=_hhmm(), model=cur_model,
                        budget_cap=turn_cap, ceiling=_daybook_ceiling,
                        almanac_line=almanac_line, beings_root=beings_root)
        except Exception as e:  # noqa: BLE001 — type only
            _runlog(being, date, day_run_id,
                    f"WARN: the daybook's Today heading could not be set for "
                    f"{date} ({type(e).__name__})")

    _seed_session_control(being, date, day_run_id, boundary=spawned_at,
                          beings_root=beings_root)

    # HR-006: the post-seed stop gate. A FRESH stop (pressed while this day
    # was starting — preserved by the seed above) or a stale one the seed's
    # lock-refusal fail-safe left in place ends the day HERE, before the paid
    # arrival turn: a stop the house accepted never buys a model call. Same
    # two signals the agency loop checks.
    if _read_stop_requested(being, beings_root) or _STOP["requested"]:
        _publish_status(being, beings_root, day_run_id=day_run_id,
                        phase="ended", ended_by="stopped",
                        ended_at=oc.iso(oc.utc_now()),
                        launch_identity=spawned_at)
        _runlog(being, date, day_run_id,
                "day ended: stopped before arrival (stop honored at seed)")
        return {"ended_by": "stopped", "being": being,
                "day_run_id": day_run_id}

    # Arrival turn (through do_turn). The being's ACTIVE threads are read ONCE
    # here (one Letta read/day) and reused for the map card all day.
    for_tomorrow = _read_for_tomorrow(being, beings_root)
    threads_short = _threads_active_short(client, agent_id)
    hours_since = _hours_since_last(being, beings_root)
    arrival_card = world.render_arrival(date, _hhmm(), for_tomorrow, threads_short,
                                        hours_since_last=hours_since,
                                        intention=intention,
                                        opening_message=opening_message,
                                        intention_label=intention_label,
                                        almanac_line=almanac_line,
                                        also_awake=_one_line_note(mail_note))
    # I2: what the day's turns report back. cur_model — the model stage's read
    # — is only where the day starts: every turn re-reads the being's model
    # under its own lease (do_turn), and _follow makes the day follow it after
    # EVERY turn, whatever the turn's outcome — the arrival, the pause notice
    # and the agency turns through _turn, each wrap attempt through run_wrap's
    # after_turn (fix round 1, review N2c finding 2).
    turn_record = DayTurnRecord()
    handles_seen: dict[str, bool] = {}   # handle -> paid, with no price row

    def _follow() -> None:
        nonlocal cur_model
        cur_model = _follow_live_model(
            being, date, day_run_id, cur_model, turn_record, handles_seen,
            beings_root=beings_root)

    def _turn(prompt: str, kind: str):
        try:
            return do_turn(client, being, agent_id, prompt, kind, date=date,
                           beings_root=beings_root, max_steps=inner_step_cap,
                           record=turn_record)
        finally:
            _follow()

    # R2-009: the ledger is per-(being, LOCAL date) and append-only, so a
    # re-run on the same date (a restart mid-day — FIP-3's shape) can enter
    # run_day with the budget ALREADY spent. The hard money stop gates the
    # FIRST paid call too, not only the loop.
    arrival_failed = False
    any_turn_completed = False     # O3-05: did ANY turn of this day complete?
    if _cost_ceiling_reached(being, date, cost_ceiling):
        _runlog(being, date, day_run_id,
                "arrival skipped: daily cost ceiling already reached")
    else:
        try:
            _turn(arrival_card, "arrival")
            any_turn_completed = True
            _commit_almanac_staged(being, beings_root, _almanac_staged)
        except oc.LeaseBusy:
            pass
        except Exception as e:  # noqa: BLE001 — O1: the loop's own error ending
            # Before, this escaped run_day: the being was safe (lease freed,
            # receipt settled, claim reaped) but the day had no final status,
            # runlog or archive — the console read "idle". It now ends exactly
            # like a mid-loop failure: ended_by="error", no agency turn, and the
            # tail below runs the archive, the final status and the runlog —
            # but not the wrap (O3-05: no turn of the day completed; see
            # no_answer), and a being the day moved onto this model is put
            # back. The exception TYPE only — never its text (OCT-04).
            # I6: an arrival whose stream drained without completing (an error
            # event, a failed stop, no stop) now arrives here too — do_turn
            # raises TurnNotCompleted for it — and the tail closes nothing
            # while that turn is unsettled.
            arrival_failed = True
            _runlog(being, date, day_run_id,
                    f"arrival turn failed ({_failure_words(e)}) — the day takes "
                    f"the error ending")

    place, turns, ended_by = "map", 0, "complete"
    if arrival_failed:
        ended_by = "error"
    same_place_streak = 0
    counters = new_counters()
    lease_retries = 0
    winding_down = False           # soft token-budget wind-down latched on
    winddown_turns_left = 0        # grace turns remaining once winding down
    over_cap_turns = 0             # consecutive turns reporting step_count > cap
    usage_absent_turns = 0         # consecutive turns reporting NO usage (GPT-NEW-013)
    pause_notice_sent = False      # one gentle notice per manual-pause episode
    failed_streak = 0              # consecutive agency turns that failed (settled)
    failed_turns = 0               # agency turns that failed, the whole day
    settle_wait_spent = False      # the loop already waited for an unsettled turn

    def _after_failed_turn() -> None:
        """A failed agency turn the day goes on from: publish where things
        stand (the turn and what it spent are counted) and pause as between
        any two turns."""
        _publish_status(being, beings_root, **_status_fields(
            being, date, day_run_id, place, turns, cur_model, counters,
            same_place_streak, beings_root, phase=_phase_for(place),
            winding_down=winding_down, token_budget=token_budget,
            cost_unknown=any(handles_seen.values())))
        time.sleep(oc.DEFAULT_INTER_TURN_SLEEP_S)

    # O1: a failed arrival skips the agency loop entirely (ended_by="error"
    # above) and falls straight into the ending every mid-loop failure takes.
    while not arrival_failed:
        if oc.halt_active():
            ended_by = "halted"
            break
        if _read_stop_requested(being, beings_root) or _STOP["requested"]:
            ended_by = "stopped"
            break
        # A gentle one-shot notice when a MANUAL pause begins — the being gets
        # this turn to set things down before the day waits. NOT for the live
        # floor (a floor means Grant is already with the being in the Lounge).
        # Bare delivery, ledgered as kind "pause": the being is told and may jot
        # a note via its own tools, but the runner does NOT act on any
        # navigation/end_day in it (no apply_calls).
        if oc.pause_active(being) and not pause_notice_sent:
            # R2-009: the notice is a PAID call — never send it once the
            # ceiling is reached (the loop's own check below ends the day
            # as soon as the pause lifts).
            if not _cost_ceiling_reached(being, date, cost_ceiling):
                try:
                    _turn(world.render_pause_notice(pause_message), "pause")
                    # GLM W3a #2: the model answered this turn, so the day
                    # is not one its model "did not answer" (O3-05).
                    any_turn_completed = True
                except oc.LeaseBusy:
                    pass
                except Exception as e:  # noqa: BLE001 — I6: never a half-open day
                    # The notice is a turn of the day like any other; a failed
                    # one used to escape run_day with no final status. Fix
                    # round 1: once its run is SETTLED the failure is logged
                    # and the pause is honoured without the notice (it is not
                    # sent again this pause). One that cannot be settled ends
                    # the day as an error, and the tail closes nothing.
                    if not _own_turn_settled(
                            being, turn_record, date, day_run_id,
                            label="pause notice failed",
                            then="the pause is honoured"):
                        settle_wait_spent = True
                        _runlog(being, date, day_run_id,
                                f"pause notice failed ({_failure_words(e)}) — "
                                f"its run is still not settled: the day takes "
                                f"the error ending")
                        ended_by = "error"
                        break
                    _runlog(being, date, day_run_id,
                            f"pause notice failed ({_failure_words(e)}) — "
                            f"settled; the pause is honoured without it")
            pause_notice_sent = True
        # Presence beats solitude: pause (don't start a turn) while a manual
        # pause OR the live Steward floor is active, re-checking stop/HALT.
        while oc.day_should_wait(being):
            if oc.halt_active():
                ended_by = "halted"
                break
            if _read_stop_requested(being, beings_root) or _STOP["requested"]:
                ended_by = "stopped"
                break
            time.sleep(oc.DEFAULT_INTER_TURN_SLEEP_S)
        if ended_by in ("halted", "stopped"):
            break
        # A later manual pause should notify again.
        pause_notice_sent = False
        # GPT-NEW-012 / R2-009 — call-accounting contract: `turn_cap` bounds
        # the AGENCY LOOP turns only (this counter). Arrival, the manual-pause
        # notice, and the end-of-day wrap are SEPARATE leased+ledgered calls,
        # each individually `max_steps`-bounded; the hard MONEY stop
        # (daily_cost_ceiling_usd) bounds spend across ALL of them — gated
        # before arrival, before the pause notice, here in the loop, at the
        # wrap gate below, and before EVERY wrap step.
        if turns >= turn_cap:
            ended_by = "turn_cap"
            break
        # One ledger read serves both the hard cost ceiling and the soft token
        # wind-down. The inner-step cap is what makes either checkable mid-day.
        led_now = oc.ledger_total(being, date)
        if cost_ceiling is not None:
            # GPT-NEW-012: `>=` — a HARD stop fires AT the ceiling, not one turn
            # past it (a cost that lands exactly on the ceiling has spent the
            # whole budget).
            if float(led_now.get("cost_usd", 0.0)) >= float(cost_ceiling):
                ended_by = "cost_ceiling"
                break
        # Soft token-budget wind-down: cross the threshold once → latch on,
        # grant a few grace turns with the wind-down card, then run the wrap and
        # end the day gracefully. A being that chooses end_day first still ends
        # cleanly; this only bounds the one that wouldn't.
        if token_budget and not winding_down:
            if int(led_now.get("total_tokens", 0)) >= \
                    WINDDOWN_FRACTION * float(token_budget):
                winding_down = True
                winddown_turns_left = WINDDOWN_GRACE_TURNS
                _runlog(being, date, day_run_id,
                        f"wind-down: token budget threshold crossed "
                        f"(~{int(led_now.get('total_tokens', 0))} of "
                        f"{int(token_budget)} tokens); "
                        f"{winddown_turns_left} grace turns")
        if winding_down:
            if winddown_turns_left <= 0:
                ended_by = "token_budget"
                break
            winddown_turns_left -= 1

        prompt = _render_turn(being, place, same_place_streak, date,
                              beings_root=beings_root,
                              winding_down=winding_down,
                              winddown_turns_left=winddown_turns_left,
                              threads_active_short=threads_short,
                              day_run_id=day_run_id)
        try:
            _text, usage, calls = _turn(
                prompt, place if place != "map" else "map")
        except oc.LeaseBusy:
            # I6: refused by a turn THIS day left unsettled is not contention
            # with another surface — it is the day's own turn awaiting
            # recovery. The retries still give the Hearth time to settle it;
            # if it does not, the day ends as an error, never "lease_busy".
            own_turn = _own_turn_unresolved(being, turn_record)
            _publish_status(being, beings_root, **_status_fields(
                being, date, day_run_id, place, turns, cur_model, counters,
                same_place_streak, beings_root, phase="waiting_for_lease",
                winding_down=winding_down, token_budget=token_budget,
                cost_unknown=any(handles_seen.values())))
            lease_retries += 1
            if lease_retries > LEASE_MAX_RETRIES:
                ended_by = "error" if own_turn else "lease_busy"
                if own_turn:
                    _runlog(being, date, day_run_id,
                            "the next turn was refused because this day's own "
                            "last turn is still not settled — the day takes "
                            "the error ending (this is not another surface "
                            "holding the being)")
                break
            continue  # retry SAME turn (no silent skip)
        except Exception as e:  # noqa: BLE001
            # A turn that FAILED — it raised, or its stream drained without
            # completing (I6). Decided below, once it is counted. The usage a
            # stream reported is kept even if iteration raised; nothing else
            # of the failed turn is.
            failed = e
            usage = (dict(e.usage) if isinstance(e, TurnNotCompleted)
                     else dict(turn_record.usage))
        else:
            failed = None
        lease_retries = 0
        turns += 1

        if failed is not None:
            # Fix round 1 (review N2c finding 1). A failed turn is counted
            # against the turn cap like any other (the ledger already holds
            # what it spent), and NOTHING from it is acted on: its tool calls
            # are neither applied nor sent again. What the day does next turns
            # on whether the turn is SETTLED — asked without holding the lease,
            # waiting a bounded time for the Hearth (_own_turn_settled):
            #   not settled  -> the being's last run may still be going: end
            #                   as an error; the tail closes nothing over it;
            #   settled      -> no run is left open. One model mistake is no
            #                   reason to end a day: go on to the next ordinary
            #                   turn — unless this is the Nth failure in a row.
            # The type only, never the text (OCT-04), plus this module's own
            # reason for a turn that drained without completing.
            failed_turns += 1
            words = _failure_words(failed)
            failed_turn_settled = _own_turn_settled(
                being, turn_record, date, day_run_id,
                label="turn failed", then="the day can go on")
            if not failed_turn_settled:
                settle_wait_spent = True
            failed_streak += 1
        else:
            failed_streak = 0
            any_turn_completed = True

        # Only proof that nothing ran exempts an attempt from metering.
        # Hard watchdog endings take precedence over settlement timeout and
        # the failure streak, even if reconciliation finishes during a log write.
        metered_attempt = (failed is None or turn_record.possibly_dispatched
                           or isinstance(failed, TurnNotCompleted))

        # BUG-68: a turn that reports no usage_statistics (empty/None usage)
        # contributes 0 tokens to the ledger AND resets the step-cap watchdog
        # below — so the cost ceiling, wind-down, and step-cap brakes all go
        # quiet with no signal. Keep the fail-soft behavior but make the loss
        # legible once per (being, date).
        if metered_attempt and ((not usage.get("total_tokens"))
                                or usage.get("step_count") is None):
            if _warn_once("usage_absent", being, date):
                warnings_ledger.note(
                    "day_usage_absent",
                    f"{being}: a turn reported no usage_statistics — the "
                    f"cost/step brakes cannot advance on it")
                _runlog(being, date, day_run_id,
                        "WARNING: turn reported no usage_statistics "
                        "(total_tokens/step_count absent) — cost/step brakes "
                        "cannot advance on this turn")

        # GPT-NEW-013: an ACTUAL brake for PERSISTENT blindness. STRICTER than the
        # warn-once above (which fires when EITHER brake can't advance): the hard
        # end counts only a FULLY-absent usage_statistics — no tokens AND no
        # step_count — i.e. ALL brakes blind (cost, token, AND step-cap). A turn
        # that still reports tokens keeps the cost/token brakes working and is NOT
        # counted (even if its step_count is missing). Mirrors the step-cap
        # watchdog: tolerate one anomaly, end HARD on the second CONSECUTIVE blind
        # turn. The counter is SEPARATE from the per-(being,date) warn-once gate,
        # so it can actually accumulate.
        if metered_attempt and ((not usage.get("total_tokens"))
                                and usage.get("step_count") is None):
            usage_absent_turns += 1
            if usage_absent_turns >= USAGE_ABSENT_BREACH_LIMIT:
                ended_by = "usage_absent"
                _runlog(being, date, day_run_id,
                        f"HARD END: {usage_absent_turns} consecutive turns with "
                        f"no usage_statistics — cost/token/step brakes cannot "
                        f"advance; ending rather than keep spending blind")
                _flush_room_state(being, place, counters,
                                  beings_root=beings_root, mark_visit=False)
                break
        elif metered_attempt:
            usage_absent_turns = 0

        # Heartbeat watchdog: an honestly-capped turn reports step_count <= cap.
        # A turn that reports MORE means the server is not enforcing max_steps
        # (the Phase-5 runaway, and the case where the cost ceiling also can't
        # fire mid-day). Tolerate one anomalous reading; end hard on a structural
        # breach so an unbounded inner loop can't keep spending between turns.
        step_count = usage.get("step_count")
        if (metered_attempt and isinstance(step_count, int)
                and step_count > inner_step_cap):
            over_cap_turns += 1
            _runlog(being, date, day_run_id,
                    f"WARNING: turn used {step_count} inner steps > cap "
                    f"{inner_step_cap} — max_steps may not be enforced "
                    f"({over_cap_turns}/{STEP_CAP_BREACH_LIMIT})")
            if over_cap_turns >= STEP_CAP_BREACH_LIMIT:
                ended_by = "step_cap_unenforced"
                _flush_room_state(being, place, counters,
                                  beings_root=beings_root, mark_visit=False)
                break
        elif metered_attempt:
            over_cap_turns = 0

        if failed is not None:
            # Decide the ordinary timeout ending only after this attempt has
            # reached both hard watchdogs. A later settlement can permit the
            # tail to close an error ending, but must never reopen a hard end.
            if not failed_turn_settled:
                _runlog(being, date, day_run_id,
                        f"turn failed ({words}) — its run is still not "
                        f"settled: the day takes the error ending")
                ended_by = "error"
                break
            if failed_streak >= MAX_CONSECUTIVE_FAILED_TURNS:
                _runlog(being, date, day_run_id,
                        f"turn failed ({words}) — {failed_streak} failed turns "
                        f"in a row: the day takes the error ending")
                ended_by = "error"
                break
            _runlog(being, date, day_run_id,
                    f"turn failed ({words}) — settled; nothing from it is "
                    f"acted on. The day goes on ({failed_streak} of "
                    f"{MAX_CONSECUTIVE_FAILED_TURNS} failed turns in a row).")
            # Fix round 1: the usage a failed turn reported was just seen by
            # the watchdogs above, exactly as a completed turn's is. Its tool
            # calls are never applied: on to the next ordinary turn.
            _after_failed_turn()
            continue

        res = apply_calls(being, place, calls, beings_root=beings_root,
                          counters=counters)
        if res["ended_by"] == "ended_by_being":
            ended_by = "ended_by_being"
            _flush_room_state(being, place, counters, beings_root=beings_root,
                              mark_visit=False)
            break

        new_place = res["new_place"]
        _flush_room_state(being, place, counters, beings_root=beings_root,
                          mark_visit=False)
        same_place_streak = same_place_streak + 1 if new_place == place else 0
        if new_place != place and new_place in world.PLACES:
            _enter_place(being, new_place, beings_root=beings_root)
            counters["places_visited"][new_place] = \
                counters["places_visited"].get(new_place, 0) + 1
        place = new_place
        _publish_status(being, beings_root, **_status_fields(
            being, date, day_run_id, place, turns, cur_model, counters,
            same_place_streak, beings_root, phase=_phase_for(place),
            winding_down=winding_down, token_budget=token_budget,
            cost_unknown=any(handles_seen.values())))
        time.sleep(oc.DEFAULT_INTER_TURN_SLEEP_S)

    # O3-05: turns were tried and not one completed — the model the being is
    # on gave this day no answer at all.
    no_answer = (arrival_failed or failed_turns > 0) and not any_turn_completed

    def _put_back_under_lease() -> tuple:
        """O3-05: the being back on the model it had before the day, under
        its turn lease. (handle it is on now or None, one day-log sentence);
        never raises."""
        try:
            with oc.turn_lease(being, "conductor", blocking=True,
                               timeout_s=oc.LEASE_WAIT_TIMEOUT_S):
                return _put_model_back(client, being, agent_id, moved_from,
                                       requested_model)
        except Exception as e:  # noqa: BLE001 — incl. LeaseBusy
            return None, (
                f"the being could not be put back on {moved_from} "
                f"({type(e).__name__}); it may still be on "
                f"{requested_model} — apply {moved_from} in the "
                f"Well-Being Center")

    # Graceful ends run the wrap; hard ends (HALT, step-cap breach) do not, and
    # never archive/prune.
    if ended_by in NO_WRAP_ENDS and no_answer and moved_from:
        # Review (GLM W3a #1): a hard end skipped everything below, the
        # put-back included, and said nothing — the being stayed on a model
        # that had not answered, and the next Lounge message went into the
        # same failure. A hard end still runs no wrap and no archive. Under
        # Stop all (HALT) nothing is changed: the day log names the model and
        # the remedy. The two watchdog ends put the being back, as a graceful
        # end does, when the day's last turn is settled.
        if ended_by != "halted" and not oc.halt_active() \
                and not _own_turn_unresolved(being, turn_record):
            now_on, back = _put_back_under_lease()
            _runlog(being, date, day_run_id,
                    f"the day's model {requested_model} did not answer any "
                    f"turn of this day (the day ended hard: {ended_by}) — "
                    f"{back}")
            cur_model = now_on or cur_model
        else:
            _runlog(being, date, day_run_id,
                    f"the day's model {requested_model} did not answer any "
                    f"turn of this day, and the day ended hard ({ended_by}), "
                    f"so the being was NOT put back on {moved_from}. It may "
                    f"still be on {requested_model} — apply {moved_from} in "
                    f"the Well-Being Center.")
    if ended_by not in NO_WRAP_ENDS:
        # I6: nothing is closed over a turn of the day's OWN that is still
        # unsettled. A turn that failed mid-stream, or drained without
        # completing, leaves its receipt unresolved: the lease would refuse
        # every wrap step (two waits each), and the archive would file as
        # finished a day whose last run nobody has seen end. So the close is
        # DEFERRED: the day waits a bounded time for the Hearth to settle that
        # turn (_own_turn_settled) and then closes exactly as before — or, if
        # it is still unsettled, leaves the daybook open as it is. A day whose
        # turns all completed passes straight through (no wait, no store read).
        # (Fix round 1: a day that ended BECAUSE its failed turn could not be
        # settled has already spent that wait in the loop — it only looks.)
        may_close = _own_turn_settled(being, turn_record, date, day_run_id,
                                      wait=not settle_wait_spent)
        if not may_close:
            _runlog(being, date, day_run_id,
                    "wrap and archive NOT run: this day's last turn is still "
                    "not settled, so nothing is filed as finished. The daybook "
                    "is left open as it is; the Hearth goes on recovering the "
                    "turn, and the Lounge stays unavailable until it has.")
            if no_answer and moved_from:
                _runlog(being, date, day_run_id,
                        f"the being was NOT put back on {moved_from}: that "
                        f"needs its last turn settled first. It is still on "
                        f"{cur_model} — apply {moved_from} in the Well-Being "
                        f"Center once the turn has settled.")
        elif no_answer:
            # O3-05: no turn of this day completed, so there is nothing to
            # hand off — the wrap's up-to-8 prompts are not sent into a model
            # that has just failed to answer. The archive below (filesystem
            # only) still runs.
            _runlog(being, date, day_run_id,
                    "wrap SKIPPED: no turn of this day completed — no wrap "
                    "prompts are sent (day still archived)")
            if moved_from:
                # The day moved the being onto this model and could not run
                # on it: put the being back, under its lease, so the next
                # Lounge message is not sent into the same failure.
                now_on, back = _put_back_under_lease()
                _runlog(being, date, day_run_id,
                        f"the day's model {requested_model} did not answer "
                        f"any turn of this day — {back}")
                # A day the Steward ended keeps that reason. The hard $ stop
                # keeps its reason. A turn cap keeps its reason only when at
                # least one turn completed. This branch moved the being and
                # completed none, so a cap here is the model not answering.
                # The day log line above still says the model did not answer
                # and where the being is now.
                if ended_by not in ("cost_ceiling", "stopped"):
                    ended_by = "model_no_answer"
                cur_model = now_on or cur_model
        # GPT-NEW-012: the daily cost ceiling is a HARD money stop — do NOT run
        # the (paid, up-to-8-model-call) wrap once the ledger cost is at/over the
        # ceiling, or the day spends past the very stop it hit (or a non-cost end
        # whose last turn crossed it). Keyed on the LEDGER COST, not on ended_by,
        # so it fires however the day ended; a local day's cost stays $0 so a
        # positive ceiling never trips it (only a paid day at its money budget
        # skips wrap). The archive below is filesystem-only (no model call) and
        # STILL runs, so the day is preserved.
        elif _cost_ceiling_reached(being, date, cost_ceiling):
            _runlog(being, date, day_run_id,
                    "wrap SKIPPED: daily cost ceiling reached — no paid wrap "
                    "past the hard $ stop (day still archived)")
        else:
            # R2-009: the ceiling rides INTO the wrap too — re-checked before
            # every one of its up-to-8 paid steps, not only at this gate.
            # I2 / fix round 1: each wrap attempt reads the model too, and the
            # day follows every one of them (after_turn) — the final status,
            # the day log and the daybook carry a change made while the day
            # was closing, and an unpriced paid step is not lost.
            run_wrap(client, being, agent_id, date,
                     beings_root=beings_root, day_run_id=day_run_id,
                     max_steps=inner_step_cap, cost_ceiling=cost_ceiling,
                     record=turn_record, after_turn=_follow)
            # I6: a wrap step may itself have left its turn unsettled (the
            # wrap stops there); the same rule holds before the archive.
            may_close = _own_turn_settled(being, turn_record, date, day_run_id)
            if not may_close:
                _runlog(being, date, day_run_id,
                        "archive NOT run: a wrap step's turn is still not "
                        "settled, so the day is not filed as finished. The "
                        "daybook is left open as it is.")
        if may_close:
            try:
                archived, _pruned = world.archive_then_prune(
                    being, date, day_run_id, beings_root=beings_root)
            except Exception as exc:  # noqa: BLE001
                _runlog(being, date, day_run_id,
                        f"archive_then_prune failed (active daybook left "
                        f"intact): {type(exc).__name__}")
            else:
                # INN-05: the day's story joins the being's own record — copy
                # the archived daybook to Memory/days/ (fail-soft; the archive
                # stays authoritative either way).
                _record_day_in_memory(being, date, day_run_id, archived,
                                      beings_root=beings_root)

    _publish_status(being, beings_root, launch_identity=spawned_at,
                    **_status_fields(
        being, date, day_run_id, place, turns, cur_model, counters,
        same_place_streak, beings_root, phase="ended", ended_by=ended_by,
        ended_at=oc.iso(oc.utc_now()),
        winding_down=winding_down, token_budget=token_budget,
        cost_unknown=any(handles_seen.values())))
    _runlog(being, date, day_run_id,
            f"day ended: {ended_by} after {turns} turns"
            + (f" ({failed_turns} of them failed)" if failed_turns else ""))
    return {"ended_by": ended_by, "turns": turns, "being": being,
            "day_run_id": day_run_id}


def _record_day_in_memory(being: str, date: str, day_run_id: str,
                          archived_path: Path, *, beings_root) -> bool:
    """Days Join the Record (INN-05): copy the just-archived daybook into the
    being's OWN readable record at Memory/days/<date>__run-<id>.md, so a past
    autonomous day is reachable by the being's normal Memory readers
    (read_legacy_history / find_in_memory) instead of living out its whole
    life under .runtime/, which the being's tools cannot reach.

    A server-side Memory writer in the established fixed-path family
    (journal_write, the session-artifact writers, route_to_file parking —
    HEARTH_STATE §10); Memory stays read-only to the being. The .runtime
    archive remains authoritative — this copy is the presentation (preserve
    raw, present processed). SEC-003 doctrine applied runner-side (the
    being_config.resolve_within shape, adapted to this runner's overridable
    beings_root): validate the slug, resolve, assert containment BEFORE any
    mkdir/write — a Memory symlinked out of the home is refused, never
    traversed. Atomic write; byte-equal to the archive.

    Failure returns False and is LOUD (one warnings-ledger note + one runlog
    line per being/date — the BUG-69 posture) but NEVER breaks the day's end."""
    try:
        home = Path(beings_root) / world._validate_being(being)
        target_dir = home / "Memory" / "days"
        resolved = target_dir.resolve()
        resolved.relative_to(home.resolve())   # containment, before mkdir
        resolved.mkdir(parents=True, exist_ok=True)
        dest = resolved / f"{date}__run-{day_run_id}.md"
        oc.atomic_write_text(
            dest, archived_path.read_text(encoding="utf-8"))
        return True
    except Exception as exc:  # noqa: BLE001 — the day's end never breaks on the copy
        try:
            # loudness must never out-crash the fail-soft contract (an invalid
            # slug reaches _runlog_path's own validator, e.g.)
            if _warn_once("day_record_copy", being, date):
                warnings_ledger.note(
                    "day_record_copy_failed",
                    f"_record_day_in_memory failed: {type(exc).__name__}")
                _runlog(being, date, day_run_id,
                        f"WARN: archived daybook copy to Memory/days/ failed "
                        f"({type(exc).__name__}); the .runtime archive is "
                        f"intact (INN-05, fail-soft)")
        except Exception:
            pass
        return False


def _enter_place(being: str, place: str, *, beings_root) -> None:
    st = world.read_room_state(being, place, beings_root=beings_root)
    st["visits"] = int(st.get("visits", 0)) + 1
    st["last_visited"] = world._now_iso()
    world.write_room_state(being, place, st, beings_root=beings_root)


def _phase_for(place: str) -> str:
    return "at:map" if place == "map" else f"in:{place}"


# Steward-authored letters land as Lattice/from_grant_*.md (the Mailbox
# room's writer + the established convention). Mirrored locally — importing
# mailbox_router for its constant would couple the day runner to a FastAPI
# module for one string.
_FROM_STEWARD_PREFIX = "from_grant_"


def _mailbox_unread(being: str, *, beings_root,
                    date: str | None = None,
                    day_run_id: str | None = None) -> int:
    """The map card's real Mailbox count (STEWARD_MAILBOX_PLAN §3.3): Steward
    letters (from_grant_*) whose mtime is AFTER this being's own last Mailbox
    visit — the Orchestra room-state's last_visited, NOT the Steward's
    mailbox_state.json read-state (that one is Grant's; this one is the
    being's). Filesystem-only, counts only, and FAIL-SOFT to 0 on any error:
    the map card must render even with an unreadable Lattice or room-state.
    Never a Letta call; never reads letter content.

    BUG-69: fail-soft is no longer SILENT. On error the card still shows 0, but —
    when called with a live run context (date + day_run_id) — the failure is noted
    in the warnings ledger (surfaced on House Vitals) and _runlog'd, once per
    (being, date). Callers without a run context (the dry-run printer, unit tests)
    stay side-effect-free."""
    try:
        # read_room_state validates the being slug (raises on separators)
        # BEFORE any path below is built; fail-closed default when unvisited.
        state = world.read_room_state(being, "Mailbox",
                                      beings_root=beings_root)
        cutoff = 0.0
        last = state.get("last_visited")
        if isinstance(last, str) and last.strip():
            try:
                cutoff = datetime.fromisoformat(
                    last.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                cutoff = 0.0
        lattice = (Path(beings_root) / being
                   / world.PLACES["Mailbox"]["folder"])
        if not lattice.is_dir():
            return 0
        n = 0
        for entry in lattice.iterdir():
            if not entry.name.startswith(_FROM_STEWARD_PREFIX):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.stat().st_mtime > cutoff:
                n += 1
        return n
    except Exception as e:  # noqa: BLE001 — the card stays alive; the failure is now LOUD
        if date and day_run_id and _warn_once("mailbox_count", being, date):
            warnings_ledger.note(
                "mailbox_count_unreadable",
                f"_mailbox_unread failed: {type(e).__name__}")
            _runlog(being, date, day_run_id,
                    f"WARN: Mailbox unread count unreadable "
                    f"({type(e).__name__}); map card shows 0 (fail-soft, BUG-69)")
        return 0


def _inbox_pending(being: str, *, beings_root,
                   date: str | None = None,
                   day_run_id: str | None = None) -> int:
    """The map card's Memory-line inbox count (INN-04, day side): files in
    Memory/inbox/ whose mtime is AFTER this being's own last Memory visit —
    the Orchestra room-state's last_visited, the SAME being-side anchor
    _mailbox_unread uses for Steward letters. Fills the long-dormant
    room-state pending_count. Filesystem-only, counts only (file content is
    never read), FAIL-SOFT to 0 on any error; never a Letta call.

    BUG-69 posture (the _mailbox_unread twin): fail-soft is not silent — with
    a live run context the failure notes the warnings ledger (House Vitals)
    and _runlog's, once per (being, date)."""
    try:
        # read_room_state validates the being slug BEFORE any path is built;
        # never-visited -> cutoff 0.0 -> every existing inbox file counts
        # (the honest unvisited-Mailbox behaviour).
        state = world.read_room_state(being, "Memory", beings_root=beings_root)
        cutoff = 0.0
        last = state.get("last_visited")
        if isinstance(last, str) and last.strip():
            try:
                cutoff = datetime.fromisoformat(
                    last.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                cutoff = 0.0
        inbox = (Path(beings_root) / being
                 / world.PLACES["Memory"]["folder"] / "inbox")
        return inbox_note.pending_since(inbox_note.scan_inbox(inbox), cutoff)
    except Exception as e:  # noqa: BLE001 — the card stays alive; the failure is LOUD
        if date and day_run_id and _warn_once("inbox_pending", being, date):
            warnings_ledger.note(
                "inbox_pending_unreadable",
                f"_inbox_pending failed: {type(e).__name__}")
            _runlog(being, date, day_run_id,
                    f"WARN: Memory inbox pending count unreadable "
                    f"({type(e).__name__}); map card shows 0 (fail-soft, BUG-69)")
        return 0


def _neighborhood_new(being: str, *, beings_root) -> int:
    """The map card's real Neighborhood-new count: shared-board posts whose
    timestamp is AFTER this being's own last Neighborhood visit (the Orchestra
    room-state last_visited — the SAME being-side anchor _mailbox_unread uses).
    Unlike the Mailbox (a per-being folder of letter files), the Community board
    is ONE shared append-only file (_shared/CommunitySpace/Board.md) of
    '### <author> — <ISO ts>' post headers; we count headers whose trailing ISO
    timestamp is past the anchor. Read-only at wake — no marker is written
    (existing artifacts only). Filesystem-only, counts only (never a post body),
    FAIL-SOFT to 0 on any error; never a Letta call. Forgiving heuristic: a
    stray '### … <ISO>' line inside a post body could be over-counted — an
    acceptable looseness for a soft map count that must never break the wake."""
    try:
        # read_room_state validates the being slug BEFORE any path is built;
        # never-visited -> cutoff 0.0 -> every existing post counts as new
        # (the same honest behaviour as an unvisited Mailbox).
        state = world.read_room_state(being, "Neighborhood",
                                      beings_root=beings_root)
        cutoff = 0.0
        last = state.get("last_visited")
        if isinstance(last, str) and last.strip():
            try:
                cutoff = datetime.fromisoformat(
                    last.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                cutoff = 0.0
        board = (Path(beings_root) / world.PLACES["Neighborhood"]["folder"]
                 / "Board.md")
        if board.is_symlink() or not board.is_file():
            return 0
        n = 0
        for raw in board.read_text(encoding="utf-8",
                                   errors="replace").splitlines():
            if not raw.startswith("### "):
                continue
            ts_str = raw.rstrip()[-20:]              # trailing 'YYYY-MM-DDThh:mm:ssZ'
            try:
                ts = datetime.fromisoformat(
                    ts_str.replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError):
                continue
            if ts > cutoff:
                n += 1
        return n
    except Exception:
        return 0


def _render_turn(being: str, place: str, streak: int, date: str, *,
                 beings_root, winding_down: bool = False,
                 winddown_turns_left: int = 0,
                 threads_active_short: str | None = None,
                 day_run_id: str | None = None) -> str:
    """Render the card for this turn: map card at the hub, room/continuation
    cards in a place. During wind-down, the wind-down card replaces the normal
    card (it works from any place and never redirects). The being's ACTIVE
    threads (threads_active_short — read once at wake and passed in) fill the map
    card's 'open threads' line; None -> 'none noted', exactly as before.

    day_run_id (optional) gives _mailbox_unread its run context so a broken Mailbox
    count is noted once per day instead of silently reading 0 (BUG-69)."""
    if winding_down:
        return world.render_winddown(place, winddown_turns_left)
    if place == "map":
        states = _gather_states(being, beings_root)
        # INN-04 day side: the Memory line's inbox count, anchored on the
        # being's own last Memory visit. The long-dormant room-state
        # pending_count is persisted true (write only on change — counts
        # only, the Steward's console sees a number, never content).
        pending = _inbox_pending(being, beings_root=beings_root,
                                 date=date, day_run_id=day_run_id)
        mem_state = states.get("Memory") or world.empty_room_state("Memory")
        if int(mem_state.get("pending_count") or 0) != pending:
            mem_state = dict(mem_state)
            mem_state["pending_count"] = pending
            try:
                world.write_room_state(being, "Memory", mem_state,
                                       beings_root=beings_root)
            except Exception:  # noqa: BLE001 — the card must render regardless
                pass
        states["Memory"] = {**mem_state, "pending_count": pending}
        return world.render_map(
            date, _hhmm(), states, threads_active_short,
            mailbox_unread=_mailbox_unread(being, beings_root=beings_root,
                                           date=date, day_run_id=day_run_id),
            neighborhood_new=_neighborhood_new(being, beings_root=beings_root))
    st = world.read_room_state(being, place, beings_root=beings_root)
    if streak > 0:
        return world.render_continuation(place, streak,
                                         threshold=SAME_PLACE_BACKSTOP_THRESHOLD)
    return world.render_room_card(place, state=st)


# ── dry-run printer (ZERO Letta calls) ───────────────────────────────────────
def _print_dry_run(being, date, day_run_id, requested_model, turn_cap,
                   cost_ceiling, agent_present, archived, has_cap,
                   inner_step_cap, token_budget, intention=None,
                   opening_message=None, pause_message=None,
                   intention_label=None, almanac_cfg=None, *,
                   beings_root, plan_error=None) -> None:
    dbp = world.daybook_path(being, beings_root=beings_root)
    arcdir = world.archive_dir(being, beings_root=beings_root)
    for_tomorrow = _read_for_tomorrow(being, beings_root)
    hours_since = _hours_since_last(being, beings_root)
    # dry-run previews the almanac WITHOUT writing the latch (no side effects)
    almanac_line = _almanac_line(being, date, almanac_cfg,
                                 beings_root=beings_root, persist=False)
    states = _gather_states(being, beings_root)

    print("=" * 72)
    print("DAY RUNTIME — DRY RUN (no Letta calls)")
    print("=" * 72)
    print(f"being:            {being}")
    print(f"agent:            {'resolved from being yaml' if agent_present else '(not provisioned — sample)'}")
    print(f"date:             {date}")
    print(f"day_run_id:       {day_run_id}")
    print(f"requested model:  {requested_model or '(none — keep current)'}")
    print(f"current model:    (read live from llm_config at run — not in dry-run)")
    print(f"would swap model: {'yes, if it differs from current' if requested_model else 'no'}")
    if requested_model:
        print("model settings:   the Well-Being Center apply's (window for the body, "
              "a llama.cpp card temperature, runtime.model recorded)")
        print("after the day:    the being stays on this model (no swap back)")
    print(f"turn cap:         {turn_cap}")
    print(f"inner-step cap:   {inner_step_cap}  (max_steps per runner turn — the heartbeat)")
    print(f"cost ceiling:     {cost_ceiling if cost_ceiling is not None else 'unknown (local = $0)'}  (HARD $ stop)")
    if token_budget:
        wd_at = int(WINDDOWN_FRACTION * float(token_budget))
        print(f"token budget:     {int(token_budget)}  (SOFT — wind-down at ~{wd_at} "
              f"tokens, then {WINDDOWN_GRACE_TURNS} grace turns → wrap)")
    else:
        print(f"token budget:     (none — no wind-down)")
    print(f"intention:        {intention or '(none)'}")
    print(f"opening message:  {'(custom)' if (opening_message or '').strip() else '(default)'}")
    print(f"pause message:    {'(custom)' if (pause_message or '').strip() else '(default)'}")
    print(f"intention label:  {'(custom)' if (intention_label or '').strip() else '(default)'}")
    print(f"gates:            exists={agent_present} archived={archived} "
          f"autonomy_capability={has_cap}")
    if plan_error:
        print(f"day plan:         CANNOT RUN — {plan_error}")
    print()
    print("--- arrival card ---")
    print(world.render_arrival(date, "<HH:MM>", for_tomorrow, None,
                               hours_since_last=hours_since,
                               intention=intention,
                               opening_message=opening_message,
                               intention_label=intention_label,
                               almanac_line=almanac_line))
    print()
    print("--- place map ---")
    print(world.render_map(
        date, "<HH:MM>", states, None,
        mailbox_unread=_mailbox_unread(being, beings_root=beings_root),
        neighborhood_new=_neighborhood_new(being, beings_root=beings_root)))
    print()
    print("--- wrap step sequence (each a leased+ledgered turn, kind='wrap') ---")
    for i, (title, _p) in enumerate(WRAP_STEPS, 1):
        print(f"  {i}. {title}")
    print()
    print("--- daybook paths it WOULD write (under beings/<being>/.runtime/) ---")
    print(f"  active daybook:  {dbp}")
    print(f"  archive target:  {arcdir / (date + '__run-' + day_run_id + '.md')}")
    print()
    print("flow: arrival → (map ⇄ rooms; being chooses) → wrap → "
          "archive-then-prune.  Hard HALT skips wrap + archive/prune.")
    print("DRY RUN — no Letta calls, no model turns, nothing mutated.")


def _load_env() -> dict:
    """Read .env.letta (the repo idiom; never echoed)."""
    env = {}
    f = REPO_ROOT / ".env.letta"
    if not f.is_file():
        return env
    for raw in f.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def _make_client():
    """Construct the Letta client with the repo idiom:
    Letta(base_url=LETTA_BASE_URL, api_key=LETTA_SERVER_PASSWORD)."""
    from letta_client import Letta
    env = _load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        print("LETTA_SERVER_PASSWORD missing from .env.letta", file=sys.stderr)
        raise SystemExit(2)
    return Letta(base_url=base_url, api_key=password)


def _day_from_mapping(raw: dict) -> dict:
    """Map a Conductor-supplied day dict to run_day's day shape. Accepts the
    schema-v2 keys (top-level model / daily_turn_cap / daily_cost_ceiling_usd /
    inner_step_cap / daily_token_budget); falls back to run_day defaults when
    absent."""
    if not isinstance(raw, dict):
        raw = {}
    return {
        "model": raw.get("model"),
        "turn_cap": raw.get("daily_turn_cap", oc.DEFAULT_DAILY_TURN_CAP),
        "cost_ceiling": raw.get("daily_cost_ceiling_usd"),
        "inner_step_cap": raw.get("inner_step_cap", DEFAULT_INNER_STEP_CAP),
        "token_budget": raw.get("daily_token_budget"),
        "intention": raw.get("intention"),
        "opening_message": raw.get("opening_message"),
        "pause_message": raw.get("pause_message"),
        "intention_label": raw.get("intention_label"),
    }


def _day_from_json(blob: str) -> dict:
    raw = json.loads(blob) if blob else {}
    return _day_from_mapping(raw)


def _refuse_plan(message: str) -> None:
    """End before any lock, lease, or client. The message is fixed text."""
    print(f"day_runtime: {message}", file=sys.stderr)
    raise SystemExit(2)


def _plan_from_args(args) -> tuple[dict, str | None]:
    """The day plan, read fully before this process takes a lock or a lease.

    A Conductor launch passes --plan-fd. The descriptor is read here, bounded,
    and closed before anything else. A missing, short, or oversized payload
    ends the day; it does not fall back to --day-json (that would put the
    plan back on the path the descriptor exists to avoid).

    --day-json is still read when it is present and --plan-fd is not: an older
    Conductor, during the restart window, still emits it. Argparse must keep
    the flag so a refusal cannot echo the JSON into the run log. A conductor-
    shaped legacy launch (--spawned-at as well) is announced in fixed words.
    This process never emits --day-json; only an older Conductor does.
    """
    if args.plan_fd is not None:
        try:
            raw_day, note = oc.read_day_plan_fd(args.plan_fd)
        except oc.DayPlanChannelError as e:
            _refuse_plan(e.public)
        return _day_from_mapping(raw_day), (note or None)
    if args.day_json:
        try:
            raw = json.loads(args.day_json)
        except ValueError:
            _refuse_plan("the day plan on the command line could not be read. "
                         "This day will not start.")
        if args.spawned_at and not isinstance(raw, dict):
            _refuse_plan("the day plan on the command line could not be read. "
                         "This day will not start.")
        if args.spawned_at:
            print("day_runtime: an older Conductor passed the plan on the "
                  "command line. Restart the Conductor so later days keep "
                  "the plan off the command line.", file=sys.stderr)
        return _day_from_mapping(raw if isinstance(raw, dict) else {}), args.mail_note
    return {
        "model": args.model, "turn_cap": args.turn_cap,
        "cost_ceiling": args.cost_ceiling,
        "inner_step_cap": args.inner_step_cap,
        "token_budget": args.token_budget,
        "intention": args.intention,
        "opening_message": args.opening_message,
        "pause_message": args.pause_message,
        "intention_label": args.intention_label,
    }, args.mail_note


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--being", required=True)
    ap.add_argument("--date", required=True, help="local day, e.g. 2026-06-14")
    ap.add_argument("--dry-run", action="store_true")
    # Conductor launch: the plan and the mail note arrive on this inherited
    # descriptor, never on the command line. Read in _plan_from_args before
    # any lock or lease.
    ap.add_argument("--plan-fd", type=int, default=None,
                    help="inherited descriptor carrying the day plan and the "
                         "mail note (Conductor launch)")
    # Kept so an older Conductor is still read during a restart, and so an
    # unknown-argument error cannot echo the JSON into the run log. This
    # process never emits it. A manual dry-run may still pass it.
    ap.add_argument("--day-json", default=None,
                    help="JSON day dict (manual dry-run, or an older Conductor)")
    ap.add_argument("--mail-note", default=None,
                    help="optional arrival line from the Conductor — the names "
                         "of the beings also awake right now (O3); rendered on "
                         "the arrival card as one line")
    ap.add_argument("--spawned-at", default=None,
                    help="day-start instant from the Conductor (ISO) — the "
                         "seed's stale-stop boundary (HR-006); absent on a "
                         "manual run, the runner uses its own start instant")
    # dry-run convenience flags (ignored when --day-json is given).
    ap.add_argument("--model", default=None)
    ap.add_argument("--turn-cap", type=int, default=oc.DEFAULT_DAILY_TURN_CAP)
    ap.add_argument("--cost-ceiling", type=float, default=None)
    ap.add_argument("--inner-step-cap", type=int, default=DEFAULT_INNER_STEP_CAP,
                    help="max_steps per runner turn (the heartbeat; default 6)")
    ap.add_argument("--token-budget", type=int, default=None,
                    help="soft daily token budget; crossing it begins a graceful "
                         "wind-down")
    ap.add_argument("--intention", default=None,
                    help="optional steward note joined into the arrival card")
    ap.add_argument("--opening-message", default=None,
                    help="optional custom arrival template "
                         "({date}/{time}/{handoff}/{threads}); blank => default")
    ap.add_argument("--pause-message", default=None,
                    help="optional custom manual-pause notice; blank => default")
    ap.add_argument("--intention-label", default=None,
                    help="optional custom label for the steward-note line; "
                         "blank => default")
    ap.add_argument("--beings-root", default=str(world.DEFAULT_BEINGS_ROOT))
    args = ap.parse_args()
    _ENTRY["being"] = args.being

    # Before any lock, lease, client, or turn. A bad descriptor ends here.
    day, mail_note = _plan_from_args(args)

    if args.dry_run:
        run_day(None, args.being, day, args.date,
                beings_root=Path(args.beings_root), dry_run=True)
        return 0

    # Live day: build the client with the repo idiom and run.
    _use_program_timezone()   # O3-04: times of day in the date's own zone
    client = _make_client()
    res = run_day(client, args.being, day, args.date,
                  beings_root=Path(args.beings_root), dry_run=False,
                  spawned_at=args.spawned_at, mail_note=mail_note)
    print(f"day_runtime: {args.being} ended_by={res.get('ended_by')} "
          f"turns={res.get('turns')} run={res.get('day_run_id')}")
    return 0


def entry() -> int:
    """OCT-04: the worker's entry point. The Conductor captures this process's
    stdout+stderr into its run log, so an exception must never reach Python's
    traceback printer (its last line is the exception's own text). Any escape
    is ONE bounded line (stage, being, type, stack, ref) and exit 1; the raw
    detail only with HEARTH_RAW_ERROR_DIAGNOSTICS."""
    return error_surface.worker_entry(main, context=_ENTRY, env_file=ENV_FILE)


if __name__ == "__main__":
    raise SystemExit(entry())
