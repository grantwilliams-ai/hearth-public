"""H3 — Letta dispatcher.

Async generator that wraps Letta's streaming message API and yields
a uniform per-event dict shape. The caller (server.py) decides what
to render and what to TTS in H4. No FastAPI, no lock, no UI concerns.

Bridges Letta's synchronous SDK stream into an async generator via a
producer thread and an asyncio.Queue. The synchronous SDK iterator
cannot be cancelled externally, so the producer thread always runs
the Letta run to completion, and this generator's finally drains it
before returning. The consumer is server.py's per-turn OWNER task
(deep-scan BUG-01 fix) — deliberately decoupled from the client
connection, so a browser disconnect never cancels this generator: the
owner keeps consuming, and it releases the per-agent lock, the
cross-process turn lease, and the turn-registry entry only after the
drain. That is what makes the "agent busy" 409 window real for the
whole life of the run, not just the life of the connection.

Probe-confirmed (probes/L1_PROBE_RESULTS.md):
  - Streaming call: client.agents.messages.create(streaming=True,
    stream_tokens=True). The deprecated .stream() must not appear in
    H3+ code.
  - On Gemini 3 Flash, stream_tokens=True falls back to step-level —
    one complete assistant_message per turn, not incremental deltas.
    The accumulator handles this correctly (delta == full content on
    first arrival).
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Callable

import httpx
from letta_client import APIConnectionError, APIStatusError, Letta

# Every Hearth note to a being (the gap, almanac, context-weather, doorbell and
# picture notes on stream_message's pre_message) opens with this tag. It is the
# house speaking, never the Steward; scripts/conversation_history.py keys the
# Steward's views on the same literal.
HEARTH_NOTE_TAG = "[Hearth context]"

# Canonical typed-event set per HEARTH_LETTA_BRIEF_v1.md §7.
# Anything not in this set is yielded as event_type="unknown".
KNOWN_EVENT_TYPES = frozenset({
    "assistant_message",
    "reasoning_message",
    "hidden_reasoning_message",
    "tool_call_message",
    "tool_return_message",
    "approval_request_message",
    "approval_response_message",
    "summary_message",
    "event_message",
    "system_message",
    "user_message",
    "usage_statistics",
    "stop_reason",
    "ping",
})

# HR-009: the only event types whose extracted text may cross to a consumer.
# Everything else — reasoning, hidden reasoning, tool returns, approvals,
# summaries, system/user echoes — is yielded as TYPED METADATA with
# content=None: no surface renders that text (the Lounge cues key on
# event_type + the tool NAME only), so forwarding it put a being's
# unvocalized thought and raw tool output into browser network state for
# nothing (AGENTS §2.1 — private by default; a future Advanced Raw Readout
# must be a deliberate opt-in surface, not a side effect of the wire).
# tool_call_message is listed because its _extract_content is already
# name-only (never args); assistant_message/stop_reason have their own
# yield branches and are listed for the record.
CONTENT_BEARING_TYPES = frozenset({
    "assistant_message",
    "tool_call_message",
    "stop_reason",
})


# OCT-01: the retry policy for every turn-creating Letta call. letta-client
# 1.10.3 retries a request up to DEFAULT_MAX_RETRIES (2) more times when it
# fails before the response headers arrive (a reset, a read timeout, a refused
# connect) and on 408/409/429/5xx. It sends no idempotency header
# (_idempotency_header stays None), and the pinned Letta 0.16.8 dedupes a
# repeated request only with Redis and background=True, neither of which the
# Hearth uses. So when Letta had accepted a turn and its acknowledgement was
# lost, the SDK silently POSTed the turn again inside the same Hearth turn: two
# generations, two bills, possibly repeated tool effects, out of reach of the
# turn_id. A turn-creating POST therefore gets exactly ONE attempt; a failure
# surfaces to the caller, which records it honestly and never resends on its
# own. Reads keep the SDK retries: they create nothing.
GENERATION_MAX_RETRIES = 0


def generation_client(client: Letta) -> Letta:
    """The client a turn-creating Letta call must be made on (OCT-01).

    Returns client.with_options(max_retries=0): a copy that shares the
    original's connection pool, base URL, key and timeout, so exactly one HTTP
    request leaves per call. The original client, and every read made through
    it, keeps the SDK's default retries. Never close() the copy, because the
    pool is shared. A hermetic test fake with no with_options (no HTTP layer,
    nothing to retry) is returned unchanged.
    """
    with_options = getattr(client, "with_options", None)
    if with_options is None:
        return client
    return with_options(max_retries=GENERATION_MAX_RETRIES)


# HEARTH_STATE §21 deferral (b), probe-grounded 2026-09-06 on letta-client
# 1.10.3 / httpx 0.28.1. The SDK wraps every httpx.TimeoutException as
# APITimeoutError and every other transport failure as APIConnectionError,
# whether or not the request was delivered: a reset after Letta took the POST
# (httpx.RemoteProtocolError) or a read timeout before the headers raises those
# same two classes. Only the __cause__ separates them: ConnectError and
# ConnectTimeout are raised while OPENING the socket, before any request byte
# is written. That is proof only for a call that made one attempt; with the
# default two retries the final cause could be a refused reconnect after an
# earlier attempt had been delivered. generation_client makes it one attempt.
_NEVER_REACHED_CAUSES = (httpx.ConnectError, httpx.ConnectTimeout)


def letta_never_reached(exc: BaseException) -> bool:
    """True only when a generation POST provably never reached Letta.

    Deliberately narrow. Anything Letta might have received (a reset or read
    timeout before the headers, any HTTP answer, a mid-stream break) returns
    False and its turn stays uncertain. The caller must also know the error
    came from the generation POST itself (server.py checks that no stream event
    was seen), because a later read that meets a dead Letta proves nothing
    about a turn already taken.
    """
    if not isinstance(exc, APIConnectionError):  # APITimeoutError is a subclass
        return False
    return isinstance(exc.__cause__, _NEVER_REACHED_CAUSES)


# OCT-02 review ruling H1 (2026-10-03): an HTTP answer that arrives BEFORE any
# stream event. A 4xx is Letta declining the request itself (bad request, not
# found, conflict — another run active on the agent, say): no run of ours
# exists, so the turn is failed and settled and the being stays admitted. 408
# and 429 are excluded: a timeout or a throttle is not a statement that the
# request was declined, so like a 5xx they leave the turn uncertain with its
# receipt open — reconciled from Letta's records, never resent.
_NOT_A_REFUSAL = frozenset({408, 429})


def letta_refused_status(status_code: object) -> bool:
    """True when the status Letta answered a generation POST with is a refusal:
    a 4xx other than 408/429. Shared by the SDK doors (letta_refused) and the
    Hands proxy, which reads the status off its raw upstream response."""
    return (isinstance(status_code, int) and 400 <= status_code < 500
            and status_code not in _NOT_A_REFUSAL)


def letta_refused(exc: BaseException) -> bool:
    """True only when the SDK raised its own HTTP status error and the status is
    a refusal (letta_refused_status). As with letta_never_reached, the caller
    must also know the error came from the generation POST itself — no stream
    event was seen — because an error after events says nothing about whether
    the run exists."""
    if not isinstance(exc, APIStatusError):
        return False
    return letta_refused_status(getattr(exc, "status_code", None))


class _ProducerError:
    """Wraps an exception captured by the producer thread for re-raising."""
    __slots__ = ("exception",)

    def __init__(self, exc: BaseException) -> None:
        self.exception = exc


def _extract_content(message_type: str, event: Any) -> str:
    """Pull a renderable string out of an event, per type.

    The dispatcher stays neutral about presentation; this function
    only extracts the canonical text payload so the UI doesn't have
    to know the SDK's per-type field names.
    """
    if message_type == "tool_call_message":
        tc = getattr(event, "tool_call", None)
        if tc is not None:
            return getattr(tc, "name", None) or ""
        return ""
    if message_type == "tool_return_message":
        return (getattr(event, "tool_return", None)
                or getattr(event, "content", None)
                or "")
    if message_type == "stop_reason":
        return (getattr(event, "stop_reason", None)
                or getattr(event, "content", None)
                or "")
    # assistant_message, reasoning_message, hidden_reasoning_message,
    # summary_message, event_message, system_message, user_message,
    # approval_request_message, approval_response_message,
    # usage_statistics — all use .content when present.
    return getattr(event, "content", None) or ""


async def stream_message(
    client: Letta,
    agent_id: str,
    user_text: str,
    pre_message: str | None = None,
    conversation_id: str | None = None,
    *,
    on_run_id: Callable[[str], None] | None = None,
    on_error_event: Callable[[], None] | None = None,
) -> AsyncIterator[dict]:
    """Stream a single user turn and yield uniform event dicts.

    pre_message: optional Hearth-controlled context note. When set, it is sent
    as its own role:"user" element BEFORE the user message in the same turn,
    opening with HEARTH_NOTE_TAG (added if missing), so it reads as the house
    and never as the Steward; conversation_history keeps it out of
    /api/history. Until 2026-09-29 it was role:"system", but several local
    chat templates accept a system message only in first position: Qwen3.5/3.6
    and MiniMax M2.7 silently drop a later one, Qwen3.8 and Mistral refuse the
    whole request, DeepSeek V4 hoists it into the system prompt, and Letta
    resends every stored note on every turn. (Mistral's templates also refuse
    two user messages in a row, so Mistral bodies need a further step.) None
    (default) = exactly the prior behavior. Used by the Lounge notes; the
    Sessions runner does not set it.

    conversation_id: optional Letta conversation (thread) to route this turn to.
    None (default) = exactly the prior behavior — the send goes to the agent's
    implicit conversation via client.agents.messages.create, so existing
    single-thread callers (Lounge/Telegram/Sessions) are bit-for-bit unchanged.
    When set, the turn routes to that thread via
    client.conversations.messages.create (same Stream type, identical event
    parsing). Server-internal only — like agent_id, it is NEVER logged.

    on_run_id: optional hook, called ONCE with the Letta run id of this turn,
    from the first stream event that carries one — on the installed 0.16.8
    that is often a `ping` (before any text), so it fires even during a long
    prefill. Called on the event loop before that event is processed; it must
    not block (hand slow work to a thread). An exception in it is swallowed:
    receipt-keeping never breaks a turn. The run id is NEVER added to the
    yielded dicts (it is a raw Letta id; clients must not see it) — the dict
    shape below is unchanged whether or not the hook is passed (OCT-02).

    on_error_event: optional hook, called with NOTHING (content-free) for each
    error the stream conveys as an EVENT — Letta's error_message, which the
    SDK yields rather than raises (it raises only for an `event: error`
    frame). The event is still yielded as event_type="unknown" with
    content=None: the wire does not change. Called on the event loop; an
    exception in it propagates, so a broken hook can only end the turn in its
    error path, never let a failed run pass as completed (OCT-02 post-landing,
    finding 1).

    Yields dicts with this shape:
      {
        "event_type":  str,           # canonical type or "unknown"
        "content":     str | None,    # accumulated full text for
                                      # assistant_message; the tool NAME on
                                      # tool_call_message; the reason on
                                      # stop_reason; None for every other
                                      # type [HR-009 — typed metadata only]
        "delta":       str | None,    # new text since last yield
                                      # (assistant_message only)
        "message_id":  str | None,    # SDK event id, if present
        "is_complete": bool,          # True only on Hearth's verified turn_result
      }

    Behavior:
      - `ping` events are skipped entirely (no yield).
      - Unknown event types are yielded as event_type="unknown" with
        content=None (redacted), delta=None — the event object is NEVER
        stringified, so a new server-side type cannot leak tool returns,
        raw IDs, hidden reasoning, or internal metadata. The dispatcher
        never crashes on a new server-side type.
      - For `assistant_message`, an accumulator keyed by message_id appends
        every SDK content chunk. Installed 0.16.8 token streams are delta-only;
        step-level fallbacks emit one complete chunk. Prefix comparison is
        invalid because a later delta may itself begin with the accumulated
        text (for example chunks `T`, `TS` must become `TTS`, not `TS`).
      - On `stop_reason`, yields it as a non-terminal marker and continues
        draining the stream so trailing events (notably
        `usage_statistics`, which Letta emits AFTER `stop_reason`)
        still reach the consumer. The producer's SENTINEL ends the
        generator.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    SENTINEL = object()

    def _produce() -> None:
        msgs: list[dict] = []
        if pre_message:
            note = (pre_message if pre_message.startswith(HEARTH_NOTE_TAG)
                    else f"{HEARTH_NOTE_TAG} {pre_message}")
            msgs.append({"role": "user", "content": note})
        # IMG-09: content is ALWAYS a plain string. Letta can carry a real
        # image part (IMG-04 proved it) and the image PERSISTS — which is
        # exactly why we do not: an image left in history makes every later
        # turn fail on a model that cannot see, mortgaging the being's future
        # model choices for one nicer turn. A shared picture lives in the
        # being's Images/ folder and the turn names it instead. Keeping this a
        # string is the invariant that keeps a being portable forever.
        msgs.append({"role": "user", "content": user_text})
        try:
            # Thread-aware send. conversation_id set -> route to that thread;
            # else the agent's implicit conversation (prior behavior, unchanged).
            # Both return Stream[LettaStreamingResponse], so the drain loop and
            # ALL downstream event parsing below are identical. Either way the
            # POST makes exactly one attempt (generation_client, OCT-01).
            if conversation_id:
                _stream_cm = generation_client(client).conversations.messages.create(
                    conversation_id=conversation_id,
                    agent_id=agent_id,
                    messages=msgs,
                    streaming=True,
                    stream_tokens=True,
                )
            else:
                _stream_cm = generation_client(client).agents.messages.create(
                    agent_id=agent_id,
                    messages=msgs,
                    streaming=True,
                    stream_tokens=True,
                )
            with _stream_cm as stream:
                for event in stream:
                    loop.call_soon_threadsafe(queue.put_nowait, event)
        except BaseException as exc:
            loop.call_soon_threadsafe(queue.put_nowait, _ProducerError(exc))
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, SENTINEL)

    producer = asyncio.create_task(asyncio.to_thread(_produce))
    accumulated: dict[str, str] = {}
    run_id_reported = on_run_id is None

    try:
        while True:
            item = await queue.get()
            if item is SENTINEL:
                return
            if isinstance(item, _ProducerError):
                raise item.exception

            event = item
            mt = getattr(event, "message_type", None)

            # OCT-02 receipt: the first run id this stream carries (pings
            # included — checked before the ping skip). Never yielded.
            if not run_id_reported:
                rid = getattr(event, "run_id", None)
                if isinstance(rid, str) and rid:
                    run_id_reported = True
                    try:
                        on_run_id(rid)
                    except Exception:
                        pass

            if mt == "ping":
                continue

            msg_id = getattr(event, "id", None)

            if mt is None or mt not in KNOWN_EVENT_TYPES:
                if mt == "error_message" and on_error_event is not None:
                    on_error_event()     # the fact only; never its text
                # Redacted by design: never stringify the event object. A new
                # server-side event type could otherwise leak tool returns, raw
                # IDs, hidden reasoning, or internal metadata via str(event).
                yield {
                    "event_type": "unknown",
                    "content": None,
                    "delta": None,
                    "message_id": msg_id,
                    "is_complete": False,
                }
                continue

            if mt == "assistant_message":
                content = _extract_content(mt, event)
                key = msg_id or "_no_id"
                prev = accumulated.get(key, "")
                delta = content
                full = prev + content
                accumulated[key] = full
                yield {
                    "event_type": mt,
                    "content": full,
                    "delta": delta,
                    "message_id": msg_id,
                    "is_complete": False,
                }
                continue

            if mt == "stop_reason":
                yield {
                    "event_type": mt,
                    "content": _extract_content(mt, event) or None,
                    "delta": None,
                    "message_id": msg_id,
                    "is_complete": False,
                }
                continue

            if mt == "usage_statistics":
                yield {
                    "event_type": mt,
                    "content": None,
                    "usage": {
                        "prompt_tokens":       getattr(event, "prompt_tokens", None),
                        "completion_tokens":   getattr(event, "completion_tokens", None),
                        "total_tokens":        getattr(event, "total_tokens", None),
                        "cached_input_tokens": getattr(event, "cached_input_tokens", None),
                        "cache_write_tokens":  getattr(event, "cache_write_tokens", None),
                        "reasoning_tokens":    getattr(event, "reasoning_tokens", None),
                        "context_tokens":      getattr(event, "context_tokens", None),
                        "step_count":          getattr(event, "step_count", None),
                    },
                    "delta": None,
                    "message_id": msg_id,
                    "is_complete": False,
                }
                continue

            # Known non-assistant fall-through (reasoning, hidden reasoning,
            # tool call/return, approvals, summary, event, system, user).
            # Envelope shape unchanged — every consumer keeps parsing — but
            # content crosses ONLY for CONTENT_BEARING_TYPES (here: the tool
            # NAME on tool_call_message); the rest is typed metadata with
            # content=None, the PRIV-003 unknown-event posture extended to
            # the known sensitive types [HR-009].
            yield {
                "event_type": mt,
                "content": ((_extract_content(mt, event) or None)
                            if mt in CONTENT_BEARING_TYPES else None),
                "delta": None,
                "message_id": msg_id,
                "is_complete": False,
            }
    finally:
        # Always wait for the producer to finish so the SDK's context
        # manager closes its connection. The consumer is server.py's
        # turn-owner task, which a client disconnect never cancels —
        # so this drain normally completes even when the browser is
        # gone, and the owner releases lock/lease/registry only after
        # it. (If the owner itself is ever cancelled — service
        # shutdown — the drain is best-effort: a single cancel still
        # lets this await run to completion, and the owner's finally
        # still releases; the producer thread itself cannot be
        # cancelled externally either way.)
        if not producer.done():
            await producer
        else:
            # Surface producer errors that happened after the
            # consumer broke out (rare; possible if the SDK raised
            # after the last event was processed).
            exc = producer.exception()
            if exc is not None:
                raise exc
