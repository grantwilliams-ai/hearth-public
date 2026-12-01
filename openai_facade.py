#!/usr/bin/env python3
"""openai_facade.py — an OpenAI-compatible front door onto a Hearth being.

A being's Letta agent already speaks to the Lounge, Telegram and the phone
(Hearthline) through one door: server.py's `POST /api/converse` (SSE), serialized
by the per-being turn lease. This module adds ONE more surface in a different
protocol: `POST /openai/v1/chat/completions`, so SillyTavern, AIRI, and any
OpenAI-speaking client can reach the being **as one continuous self** — because
every request is translated into a `/api/converse` turn on the being's own
canonical thread.

Design (ratified with Grant): the façade is *protocol translation only*. It does
NOT talk to Letta, hold a lock, or re-implement any invariant. It calls the
in-process `converse()` coroutine and inherits, for free:
  - the one-active-turn-per-being lease (AGENTS.md §2 rule 5),
  - the §6 large-input `route_to_file` guard,
  - ERR-A error redaction (safe message + reference token),
  - thread routing (conversation_profiles).
See the build spec (docs working paper) for the full rationale.

Statefulness (THE central decision): OpenAI clients are stateless and resend the
whole `messages` array every call; a Letta agent is stateful and owns its thread.
The façade extracts the **last user message** and submits it as one new turn; the
client-supplied prior history is advisory and ignored for state. The being's
thread in Letta is authoritative. Client-side edit/swipe/regenerate do not rewrite
the being's memory (v1; see the working paper §wrinkles).

Privacy floor (spec §3.2 / AGENTS.md §2.4): `/api/converse`'s SSE forwards every
event TYPE, but since HR-009 non-assistant events carry typed metadata only
(content=None except the tool NAME on tool_call_message — the Lounge renders
type-keyed cues, not payloads). The façade is stricter still: it exposes **only
`assistant_message` content** — reasoning, hidden reasoning, tool-call and
tool-return events are dropped entirely, so a thinking model's private
reasoning never reaches an OpenAI client (and never reaches AIRI's TTS).

Streaming (`stream: true`): the being's spoken words are forwarded as they
arrive — the `assistant_message` events of converse's relay, and nothing else.
A turn's separate assistant messages are joined with a blank line, the way
converse joins them for the stored text. Only converse's verified `turn_result`
(completed AND persisted) earns `finish_reason: "stop"`; anything else ends
with the stream-level error object after whatever was already forwarded. While
no words are flowing the stream carries an SSE comment (`: keep-alive`) so a
client or proxy does not give up on a cold local model. The façade is still
only a reader of the relay: it holds no lock and no lease, and closing the
client connection closes the relay and nothing more.

Client background jobs: Open WebUI asks the chat model for titles, tags,
follow-up suggestions and the like as ordinary chat completions. Here each one
would become a permanent turn in the being's memory, so a request recognised
as one is refused with a 400 before converse() is called (`_client_task`). The
real fix is the client's own setting (a separate task model); this is a belt.

No raw identifiers ever cross this surface: the OpenAI `model` is the being NAME;
Letta agent_id / conversation_id / block ids are resolved server-side by
`converse()` and never appear in a request, response, or error here (AGENTS.md
§2.1). `id` fields are opaque `chatcmpl-*` tokens minted here, never Letta ids.
"""
from __future__ import annotations

import asyncio
import fcntl
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import stat
import struct
import time
from typing import Any, AsyncIterator, Awaitable, Callable

import anyio
from fastapi import APIRouter, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict


logger = logging.getLogger("hearth.facade")


# ── OpenAI request shapes (lenient: unknown fields like temperature/top_p/tools/
#    n/logprobs/stop are accepted and IGNORED, per spec §2/§3.5 — the being owns
#    its sampling, tools, and system prompt) ─────────────────────────────────
class _ChatMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    role: str = "user"
    # content may be a plain string or a text-only OpenAI "parts" array;
    # the route refuses non-text parts before dispatch.
    content: Any = ""


class _ChatCompletionsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    model: str
    messages: list[_ChatMessage] = []
    stream: bool = False


# ── small helpers ───────────────────────────────────────────────────────────
def _message_text(content: Any) -> str:
    """Flatten an OpenAI message `content` (str or parts-array) to text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                out.append(part.get("text") or "")
        return "".join(out)
    return str(content)


def _last_user_text(messages: list[_ChatMessage]) -> str | None:
    """The turn = the request's FINAL `user` message (prior history is
    advisory, ignored). It must really be the end of the request: only
    trailing `system` / `developer` notes (some clients append one) may follow
    it. An empty trailing user message is a 400, never a walk back to a PRIOR
    user message (review find F3), and so is a request that ends in an
    assistant or tool message — a "continue" action, or an imported chat sent
    with nothing new typed: walking back there re-submitted an
    already-answered message as a new turn in the being's real memory (Kimi
    final read, 2026-10-12). The façade cannot continue a reply anyway."""
    for m in reversed(messages):
        role = (m.role or "").lower()
        if role == "user":
            text = _message_text(m.content)
            return text if text.strip() else None
        if role not in ("system", "developer"):
            return None
    return None


# ── Open WebUI background jobs (openers read from v0.11.3 and v0.12.3) ──────
# Open WebUI marks a background job in `metadata.task` — and removes `metadata`
# from the body before it calls the upstream (routers/openai.py), so that mark
# never arrives here. Two things do, and the rule has three cases:
#
#  (a) Header present and NOT empty. When the Steward adds
#      `X-OWUI-Task: {{TASK}}` to the connection, Open WebUI fills `{{TASK}}`
#      from that same mark (utils/headers.py): the task's name for a job
#      (title_generation, tags_generation, follow_up_generation,
#      query_generation, autocomplete_generation, emoji_generation,
#      image_prompt_generation, function_calling, moa_response_generation,
#      memory_review, context_compaction, …). Any non-empty value is a job:
#      REFUSED. This is the reliable mark. "Any" includes a value that was
#      never filled in (it still reads `{{TASK}}`): v0.11.3 fills the token in
#      every configured header on every request, so that can only mean the
#      connection is not expanding it — and then every message is refused,
#      visibly, with nothing recorded. That is the safer way to be wrong: the
#      other way, a background job becomes a permanent turn.
#
#  (b) Header present and EMPTY. That is Open WebUI saying, in so many words,
#      "an ordinary chat message". It is believed: the turn goes through and
#      the text check below is NOT run, so nothing a person types is refused.
#
#  (c) Header absent. Then, and only then, the
#      job's own text is the only tell. A request is REFUSED when it is not
#      streaming, has no assistant message in it, and its user text OPENS with
#      the exact opening of one of Open WebUI's default job prompts (below).
#
#      This is a guess from the text, and it is wrong in one direction: a
#      PERSON who sends, without streaming, a first message that opens with
#      one of these exact sentences is refused too. (Streamed, quoted further
#      down, or after an assistant turn, the same words go through.) And it
#      misses in the other: a customised prompt template, a later version's
#      wording, or a job that is streamed is not caught. The header, and
#      switching the generators off in the client, are what make this sound.
#      "### Task:" alone is NOT a mark: Open WebUI's retrieval template opens
#      with it around a real message.
CLIENT_TASK_HEADER = "X-OWUI-Task"
# v0.11.3 config.py: title 2224, tags 2249, image prompt 2269, follow-ups 2292,
# queries 2322, autocomplete 2353; utils/context_compaction.py:22 (compaction).
# v0.12.3 config.py:2334-2335 supplies the additional follow-up opener.
_OWUI_TASK_OPENERS = (
    "Generate a concise title summarizing the chat history.",
    "Generate 1-3 broad tags categorizing the main themes of the chat history",
    "Suggest 3-5 relevant follow-up questions or prompts that the user might "
    "naturally ask next in this conversation",
    "Predict 3-5 useful messages this user might naturally send next",
    "Analyze the chat history to determine the necessity of generating search "
    "queries",
    "You are an autocompletion system.",
    "Generate a detailed prompt for am image generation task",
    "Summarize the conversation history that will be compacted out of the "
    "active chat context.",
)
_OWUI_TASK_TEXT_RE = re.compile(
    r"\A\s*### Task:[ \t]*\r?\n(?:" +
    "|".join(re.escape(o) for o in _OWUI_TASK_OPENERS) + r")")
# Jobs whose prompt does not open with "### Task:": the emoji job (config.py
# 2452), the merged-answer job (2456) and the memory review (utils/memory.py,
# written into the code, not a template).
_OWUI_PLAIN_OPENERS = (
    "Your task is to reflect the speaker's likely facial expression through a "
    "fitting emoji.",
    "You have been provided with a set of responses from various models to the "
    "latest user query:",
    "Review the completed conversation turn and decide whether long-term memory "
    "should change.",
)
# The tool-choosing job (function_calling; utils/middleware.py ~1297) has no
# fixed opening in its USER text — that is "Query: <the person's message>", or
# "History:\n…\nQuery: …". Its fixed words are in the SYSTEM message, which is
# the default tools template (config.py 2428): it opens "Available Tools: " and
# carries the sentence below. Both are required, with the user text's shape.
_OWUI_TOOLS_SYSTEM_OPENER = "Available Tools: "
_OWUI_TOOLS_SYSTEM_SENTENCE = (
    "Your task is to choose and return the correct tool(s) from the list of "
    "available tools based on the query.")


def _client_task(task_header: str | None, body: "_ChatCompletionsRequest",
                 user_text: str | None) -> str | None:
    """"header" or "text" when this request is a client's background job
    (see the note above), else None. `task_header` is None when the header is
    absent, and "" when it is present and empty — they mean different things."""
    if task_header is not None:
        # (a) anything at all in it is a job; (b) empty is the client's own
        # "ordinary message" mark
        return "header" if task_header.strip() else None
    # (c) no header: the text is the only tell
    if body.stream or not user_text:
        return None
    if any((m.role or "").lower() == "assistant" for m in body.messages):
        return None
    opening = user_text.lstrip()
    if _OWUI_TASK_TEXT_RE.match(user_text) or opening.startswith(_OWUI_PLAIN_OPENERS):
        return "text"
    if opening.startswith(("Query: ", "History:\n")):
        for m in body.messages:
            if (m.role or "").lower() != "system":
                continue
            system_text = _message_text(m.content)
            if system_text.startswith(_OWUI_TOOLS_SYSTEM_OPENER) \
                    and _OWUI_TOOLS_SYSTEM_SENTENCE in system_text:
                return "text"
    return None


def _error_body(message: str, err_type: str, code: str | None) -> dict:
    return {"error": {"message": message, "type": err_type,
                      "code": code, "param": None}}


def _error_response(status: int, message: str, err_type: str,
                    code: str | None) -> JSONResponse:
    return JSONResponse(status_code=status,
                        content=_error_body(message, err_type, code))


def _new_id() -> str:
    # Opaque — NEVER a Letta id (AGENTS.md §2.1).
    return "chatcmpl-" + secrets.token_hex(12)


def _stream_chunk(cid: str, model: str, created: int,
                  delta: dict, finish_reason: str | None) -> str:
    return "data: " + json.dumps({
        "id": cid, "object": "chat.completion.chunk", "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }) + "\n\n"


async def _iter_events(resp: StreamingResponse) -> AsyncIterator[dict]:
    """Parse `/api/converse`'s SSE body back into event dicts.

    Closes the underlying converse relay on exit, also when the client
    disconnects mid-stream. That closes only the relay: since FIXW1 the
    per-agent lock and the turn lease are held by the turn's owner task in
    server.py, which goes on consuming the run and releases them itself when
    the run ends — closing the relay does not release them.
    """
    inner = resp.body_iterator
    buf = ""
    try:
        async for piece in inner:
            if isinstance(piece, (bytes, bytearray)):
                piece = piece.decode("utf-8", "replace")
            buf += piece
            while "\n\n" in buf:
                frame, buf = buf.split("\n\n", 1)
                for line in frame.splitlines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        yield json.loads(data)
                    except (ValueError, TypeError):
                        continue
    finally:
        aclose = getattr(inner, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:
                pass


# How long the stream may stay quiet before a keep-alive comment is sent.
KEEPALIVE_SECONDS = 15.0
_KEEPALIVE_FRAME = ": keep-alive\n\n"
_RELAY_END = object()


async def _relay_with_keepalive(resp: StreamingResponse, interval: float | None,
                                sent_at: "list[float] | None" = None,
                                ) -> AsyncIterator["dict | None"]:
    """converse's relay events, with a None whenever `interval` seconds have
    passed since anything was last SENT to the client (the caller turns a None
    into a keep-alive comment).

    The clock is the client's, not the relay's: `sent_at[0]` is the loop time
    of the last frame the caller actually sent, and the caller stamps it after
    every frame. Events that produce nothing for the client — a thinking
    model's reasoning chunks arrive many times a second and are all dropped —
    therefore do not put the keep-alive off.

    A pump task reads the relay into a queue so that waiting with a timeout
    never cancels the relay's own read. The pump owns nothing: it holds no
    lock and no lease, and the turn's owner task in server.py does not know it
    exists. When this generator is closed — the client went away — the pump is
    cancelled AND waited for, so the relay is closed (as closing `_iter_events`
    always has) before this returns; the owner task is never touched, and goes
    on to finish the run. A relay that breaks simply ends here: the caller
    then has no verified turn result and says so.
    """
    queue: asyncio.Queue = asyncio.Queue()

    async def _pump() -> None:
        try:
            async for evt in _iter_events(resp):
                queue.put_nowait(evt)
        except Exception:  # noqa: BLE001 — a broken relay is "no result"
            pass
        finally:
            queue.put_nowait(_RELAY_END)

    pump = asyncio.create_task(_pump())
    timeout = interval if interval and interval > 0 else None
    loop = asyncio.get_running_loop()
    if sent_at is None:
        sent_at = [loop.time()]
    try:
        while True:
            if timeout is None:
                item = await queue.get()
            else:
                remaining = sent_at[0] + timeout - loop.time()
                if remaining <= 0:
                    yield None
                    if sent_at[0] + timeout - loop.time() <= 0:
                        sent_at[0] = loop.time()   # the caller did not stamp
                    continue
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    continue
            if item is _RELAY_END:
                return
            yield item
    finally:
        await _cancel_and_wait(pump)


_HELPER_STOP_SECONDS = 5.0


async def _cancel_and_wait(task: "asyncio.Task") -> None:
    """Cancel a helper task and wait for it to finish — for up to five seconds.

    This runs in teardown, often while the request itself is being cancelled
    (Starlette cancels the response when the client disconnects). What it
    does and does not promise:
      - the task IS cancelled, whatever happens next;
      - the wait is shielded from the request's own (anyio) cancellation, so
        in the ordinary case the helper's cleanup — closing converse's relay —
        has happened by the time this returns;
      - the wait has a deadline. A helper still busy in its own cleanup after
        five seconds is left to finish on its own, and this returns anyway
        (a line is logged, so it is not silent);
      - a second, plain asyncio cancel of the caller is not shielded: it ends
        the wait at once. The helper is already cancelled by then."""
    task.cancel()
    with anyio.CancelScope(shield=True):
        _done, late = await asyncio.wait({task}, timeout=_HELPER_STOP_SECONDS)
    if late:
        logger.warning("openai façade: a relay reader was still closing %s s "
                       "after it was cancelled; left to finish on its own",
                       _HELPER_STOP_SECONDS)


async def _close_generator(gen: Any) -> None:
    """Close an async generator for certain, also under cancellation."""
    aclose = getattr(gen, "aclose", None)
    if aclose is None:
        return
    with anyio.CancelScope(shield=True):
        try:
            await aclose()
        except Exception:  # noqa: BLE001 — teardown: nothing left to report
            pass


class _ClosingStreamingResponse(StreamingResponse):
    """A StreamingResponse that closes its body generator when it is done,
    however it ends. Starlette cancels a response when the client disconnects;
    if that lands while a frame is being SENT, the generator is merely dropped
    and would be closed whenever the garbage collector got to it. Closing it
    here is what makes the relay end with the request."""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _close_generator(self.body_iterator)


class _OutOfOrder(Exception):
    """An assistant event changed a message other than the newest one."""


_TEXT_MISMATCH = "The reply shown here does not match the reply the Hearth stored."


def _next_spoken_piece(evt: dict, order: list[str], sent: dict[str, str]) -> str:
    """The new text one `assistant_message` event adds to the stream.

    converse stores a turn as its assistant messages, in first-seen order,
    joined by a blank line (server.py: `"\n\n".join(...)` over the message
    keys), and it counts only messages that carry a key. This follows the same
    rule so the forwarded text is that join, piece by piece: a message with no
    key adds nothing; the first event of a second or later message is led by
    the blank line.

    Within a message the event's `content` is the whole text so far — it is
    what converse keeps — so the piece is exactly what `content` adds to what
    was already forwarded for that message. A `content` that does not extend
    it adds NOTHING: `delta` is never used to guess (it is not what is
    stored). `delta` is used only when the event carries no `content` string
    at all.

    Text can only be appended at the end of the stream. An event that changes
    an EARLIER message after a later one has begun cannot be placed where the
    stored text has it, so it raises _OutOfOrder and the caller fails the
    stream instead of sending words in the wrong order.
    """
    key = evt.get("message_id")
    if not isinstance(key, str) or not key:
        return ""
    content = evt.get("content")
    delta = evt.get("delta")
    if key in sent and order and order[-1] != key:
        had = sent[key]
        if isinstance(content, str):
            if content != had:
                raise _OutOfOrder()
        elif isinstance(delta, str) and delta:
            raise _OutOfOrder()
        return ""
    lead = ""
    if key not in sent:
        lead = "\n\n" if order else ""
        order.append(key)
        sent[key] = ""
    had = sent[key]
    if isinstance(content, str):
        new = content[len(had):] if content.startswith(had) else ""
    elif isinstance(delta, str):
        new = delta
    else:
        new = ""
    sent[key] = had + new
    return lead + new


def _comparable(text: str) -> str:
    """The whitespace-normalised form converse's owner uses to decide "is this
    the same reply?" (server.py `_readback_comparable`: line endings, trailing
    spaces on each line, outer blank space). Kept identical on purpose; a test
    holds the two together."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in normalized.split("\n")).strip()


def _converse_error_kind(resp: JSONResponse) -> str | None:
    """The fixed `error` word of a JSON body converse() returned, or None."""
    try:
        body = json.loads(bytes(getattr(resp, "body", b"") or b"{}"))
        kind = body.get("error") if isinstance(body, dict) else None
        return kind if isinstance(kind, str) else None
    except Exception:  # noqa: BLE001 — an unreadable body is just "unknown"
        return None


def _map_converse_error(resp: JSONResponse) -> JSONResponse:
    """Map a JSONResponse that converse() RETURNED (busy / too-large) to OpenAI."""
    status = getattr(resp, "status_code", 500)
    kind = _converse_error_kind(resp)
    if status == 409 and kind == "model_loading":
        # Not "busy, retry shortly": the model is still loading, so a retry
        # cannot succeed until it has finished.
        return _error_response(
            503, "This being's model is still loading; nothing was sent.",
            "service_unavailable_error", "model_loading")
    if status == 409 and kind == "model_not_running":
        # Not "busy, retry shortly": the being's local model server is not
        # up, so a retry cannot succeed until the Steward starts it.
        return _error_response(
            503, "This being's model is not running; nothing was sent.",
            "service_unavailable_error", "model_not_running")
    if status == 409 and kind == "turn_unresolved":
        return _error_response(
            503, "The Hearth is still checking this being's earlier turn; "
                 "nothing was sent. Retrying will not help; look at the Lounge.",
            "service_unavailable_error", "turn_unresolved")
    if status == 409:  # agent_busy — one active turn per being (spec §3.3)
        return _error_response(
            429, "This being is busy with another turn; retry shortly.",
            "rate_limit_error", "rate_limit_exceeded")
    if status == 413:  # oversized single turn under a per-being "block" policy
        return _error_response(
            400, "This message is too large for a single turn.",
            "invalid_request_error", "context_length_exceeded")
    return _error_response(502, "Upstream turn failed.",
                           "internal_error", None)


def _map_http_exc(exc: HTTPException) -> JSONResponse:
    """Map an HTTPException that converse() RAISED to an OpenAI error."""
    s = exc.status_code
    if s == 403:   # archived being — present as an unavailable model, no detail
        return _error_response(404, "The model does not exist or is unavailable.",
                               "invalid_request_error", "model_not_found")
    if s in (404, 409):  # unknown/unentered conversation profile (room routing)
        return _error_response(
            400, "The requested conversation is not available.",
            "invalid_request_error", "invalid_conversation")
    if s == 400:
        return _error_response(400, "Invalid request.",
                               "invalid_request_error", None)
    return _error_response(502, "Upstream turn failed.", "internal_error", None)


# ── the router factory (mirrors create_*_router in server.py; deps injected so
#    this module never imports server.py — no circular import) ───────────────
def create_openai_facade_router(
    *,
    converse: Callable[[Any], Awaitable[Any]],
    make_request: Callable[[str, str, str | None], Any],
    beings_for_token: Callable[[str | None], "set[str] | None"],
    list_being_names: Callable[[], list[str]] | None = None,
    keepalive_seconds: float | None = KEEPALIVE_SECONDS,
) -> APIRouter:
    """Build the /openai/v1 router.

    converse:         the server.py `converse` coroutine (ConverseRequest -> Response).
    make_request:     (being, message, profile_label) -> ConverseRequest, built in
                      server.py with profile_key=None (no TTS) and
                      skip_temporal_gap_note=True (clean API surface).
    beings_for_token: (bearer token | None) -> set of being NAMES this token may
                      reach, or None if the token is missing/invalid.
    list_being_names: optional () -> all existing being names, to intersect /models
                      with reality; if None, /models lists the token's allow-set.
    keepalive_seconds: how long a stream may stay quiet before a `: keep-alive`
                      comment is sent (None or 0 = never; tests pass a small one).
    """
    router = APIRouter()

    def _authorize(authorization: str | None) -> set[str] | JSONResponse:
        token = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[len("bearer "):].strip()
        allowed = beings_for_token(token)
        if not allowed:
            return _error_response(401, "Invalid or missing API key.",
                                   "invalid_request_error", "invalid_api_key")
        return allowed

    def _models_payload(names: list[str]) -> list[dict]:
        created = int(time.time())
        return [{"id": n, "object": "model", "created": created,
                 "owned_by": "hearth"} for n in names]

    def _visible_models(allowed: "set[str]") -> list[str]:
        names = allowed
        if list_being_names is not None:
            try:
                existing = set(list_being_names())
                names = {n for n in allowed if n in existing}
            except Exception:
                names = allowed
        return sorted(names)

    @router.get("/models")
    async def list_models(authorization: str | None = Header(default=None)) -> Any:
        allowed = _authorize(authorization)
        if isinstance(allowed, JSONResponse):
            return allowed
        return {"object": "list", "data": _models_payload(_visible_models(allowed))}

    @router.get("/models/{model_id}")
    async def get_model(model_id: str,
                        authorization: str | None = Header(default=None)) -> Any:
        allowed = _authorize(authorization)
        if isinstance(allowed, JSONResponse):
            return allowed
        if model_id not in _visible_models(allowed):
            return _error_response(404, "The model does not exist.",
                                   "invalid_request_error", "model_not_found")
        return _models_payload([model_id])[0]

    @router.post("/chat/completions")
    async def chat_completions(
        body: _ChatCompletionsRequest,
        authorization: str | None = Header(default=None),
        x_hearth_conversation: str | None = Header(default=None),
        x_owui_task: str | None = Header(default=None),
    ) -> Any:
        allowed = _authorize(authorization)
        if isinstance(allowed, JSONResponse):
            return allowed
        being = (body.model or "").strip()
        if being not in _visible_models(allowed):
            # Allowed-but-nonexistent (or unauthorized) -> model_not_found, never
            # routed to converse (which would 404 -> a misleading 400). Message
            # stays generic — no being disclosure. (BUG-24)
            return _error_response(404, "The model does not exist or is unavailable.",
                                   "invalid_request_error", "model_not_found")

        # Open WebUI resends older parts too. Refuse the whole request rather
        # than silently dropping a picture or file and sending only its caption.
        if any(isinstance(m.content, list) and any(
                not isinstance(part, dict) or part.get("type") != "text"
                for part in m.content) for m in body.messages):
            return _error_response(
                400, "Pictures and files do not reach a being through Open WebUI; "
                     "share them in the Lounge, and start a new chat without them. "
                     "Nothing was sent.",
                "invalid_request_error", "unsupported_content")

        user_text = _last_user_text(body.messages)
        task_mark = _client_task(x_owui_task, body, user_text)
        if task_mark is not None:
            # A client's background job (a title, tags, suggestions…), not a
            # message to the being: refused before converse(), so it never
            # becomes a turn. The line names how it was recognised, nothing else.
            logger.info("openai façade: refused a client background task "
                        "(recognised by its %s)", task_mark)
            return _error_response(
                400, "This endpoint reaches a being. Background task requests "
                     "(titles, tags, suggestions) are not accepted here; set a "
                     "separate task model in the client.",
                "invalid_request_error", "background_task_refused")
        if not user_text:
            return _error_response(
                400, "The request must end with a new, non-empty user message.",
                "invalid_request_error", None)

        profile_label = (x_hearth_conversation or "").strip() or None

        try:
            resp = await converse(make_request(being, user_text, profile_label))
        except HTTPException as exc:
            return _map_http_exc(exc)
        except Exception:
            # Never surface raw exception text (ERR-A). A ref-less generic error;
            # converse logs its own detail for the paths that reach it.
            return _error_response(502, "Upstream turn failed.",
                                   "internal_error", None)

        # converse RETURNED an error envelope (busy / too-large) instead of a stream.
        if isinstance(resp, JSONResponse):
            return _map_converse_error(resp)
        if not isinstance(resp, StreamingResponse):
            return _error_response(502, "Upstream turn failed.",
                                   "internal_error", None)

        cid = _new_id()
        created = int(time.time())

        if body.stream:
            async def gen() -> AsyncIterator[str]:
                loop = asyncio.get_running_loop()
                # When the last frame was sent to the client; the keep-alive
                # is timed from this, not from what converse's relay does.
                sent_at = [loop.time()]
                relay = _relay_with_keepalive(resp, keepalive_seconds, sent_at)
                frames = _frames(relay)
                try:
                    async for frame in frames:
                        # Every frame, data or comment, leaves from here, whole,
                        # one at a time: a comment can never land inside a data
                        # frame. Control comes back once it has been sent.
                        yield frame
                        sent_at[0] = loop.time()
                finally:
                    # Closed here, by name: when this generator ends for any
                    # reason (the client left, the server is stopping) the
                    # relay and its pump end with it.
                    await _close_generator(frames)
                    await _close_generator(relay)

            async def _frames(relay: Any) -> AsyncIterator[str]:
                err_msg: str | None = None
                final_text: str | None = None
                order: list[str] = []        # message keys, first-seen order
                sent: dict[str, str] = {}    # text forwarded, per message
                streamed = ""                # everything forwarded so far
                role_sent = False
                out_of_order = False
                async for evt in relay:
                    if evt is None:
                        # Quiet for a while (cold model, long tool call): an
                        # SSE comment, which every client ignores as data.
                        yield _KEEPALIVE_FRAME
                        continue
                    if not isinstance(evt, dict):
                        continue
                    et = evt.get("event_type")
                    if et == "assistant_message":
                        if err_msg is not None or final_text is not None \
                                or out_of_order:
                            continue   # the turn is already decided
                        try:
                            piece = _next_spoken_piece(evt, order, sent)
                        except _OutOfOrder:
                            # A piece that cannot be put where the stored text
                            # has it. It is withheld, and so is everything
                            # after it; whether the turn can still say "stop"
                            # is decided below, on the words alone.
                            out_of_order = True
                            continue
                        if piece:
                            if not role_sent:
                                role_sent = True
                                yield _stream_chunk(cid, being, created,
                                                    {"role": "assistant"}, None)
                            streamed += piece
                            yield _stream_chunk(cid, being, created,
                                                {"content": piece}, None)
                    elif et == "turn_result" and evt.get("status") == "completed" \
                            and evt.get("persisted") is True:
                        final_text = evt.get("canonical_final_text") or ""
                    elif et == "error":
                        # content already carries the safe message + ref token.
                        err_msg = evt.get("content") or "internal error during turn"
                    # every other event type — reasoning, hidden reasoning,
                    # tool calls and returns, notices, and any type this code
                    # has never heard of — is dropped (privacy floor §3.2)
                # The stored text is the authority. "stop" is earned only when
                # the turn is verified AND what the client was sent is that
                # text: either a beginning of it (the rest is sent now — a
                # replayed turn sends all of it here), or the same text but for
                # the whitespace the owner itself allows when it verifies.
                # A withheld out-of-order piece does not by itself fail the
                # turn: if what the client has still agrees with the stored
                # text (the late piece was only whitespace the owner ignores,
                # say), the turn is good. If it does not agree, this fails it.
                mismatch = (
                    err_msg is None and final_text is not None and not (
                        final_text.startswith(streamed)
                        or _comparable(final_text) == _comparable(streamed)))
                if err_msg is not None or final_text is None or mismatch:
                    # Headers/200 already sent, and perhaps some of the reply:
                    # surface a stream-level error object and NO finish_reason.
                    # Only a verified turn result is ever reported as "stop".
                    yield "data: " + json.dumps(_error_body(
                        err_msg or (_TEXT_MISMATCH if mismatch
                                    else "Turn result was not verified."),
                        "internal_error", None)) + "\n\n"
                else:
                    if not role_sent:
                        yield _stream_chunk(cid, being, created,
                                            {"role": "assistant"}, None)
                    if final_text.startswith(streamed) and \
                            len(final_text) > len(streamed):
                        yield _stream_chunk(
                            cid, being, created,
                            {"content": final_text[len(streamed):]}, None)
                    yield _stream_chunk(cid, being, created, {}, "stop")
                yield "data: [DONE]\n\n"

            return _ClosingStreamingResponse(
                gen(), media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                         "X-Accel-Buffering": "no"})

        # non-streaming: drain, assemble assistant text, best-effort usage
        full: str | None = None
        usage: dict = {}
        err_msg = None
        async for evt in _iter_events(resp):
            et = evt.get("event_type")
            if et == "turn_result" and evt.get("status") == "completed" \
                    and evt.get("persisted") is True:
                full = evt.get("canonical_final_text") or ""
            elif et == "usage_statistics":
                usage = evt.get("usage") or {}
            elif et == "error":
                err_msg = evt.get("content") or "internal error during turn"
        if err_msg is not None or full is None:
            # A mid-turn error is a failed turn even after partial text — return
            # the safe error, never HTTP 200 + finish_reason "stop" (which tells
            # the client the turn completed). The streaming path forwards the
            # words live, then ends with an error object and no "stop". (BUG-25)
            return _error_response(502, err_msg or "Turn result was not verified.",
                                   "internal_error", None)
        return JSONResponse({
            "id": cid, "object": "chat.completion", "created": created,
            "model": being,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": full},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": usage.get("prompt_tokens") or 0,
                "completion_tokens": usage.get("completion_tokens") or 0,
                "total_tokens": usage.get("total_tokens") or 0,
            },
        })

    return router


# ── the bridge door: the façade, and only the façade, for a container ───────
# The Hearth binds loopback only (AGENTS.md §2.12), so a container cannot reach
# the façade on the main app. The bridge door is a SEPARATE app that mounts
# this router and nothing else, served in-process by server.py's lifespan on
# the docker bridge address (the Hands door's pattern, HEARTH_STATE §15). The
# pieces that decide WHERE it may listen live here so they are testable
# without the server: the address rule, the open-or-stay-shut decision, and
# the app's route table.
FACADE_PREFIX = "/openai/v1"
BRIDGE_DOOR_DEFAULT_HOST = "172.17.0.1"
BRIDGE_DOOR_DEFAULT_PORT = 8089

# The door's states, as /api/health reports them.
BRIDGE_LISTENING = "listening"
BRIDGE_OFF_NO_TOKEN = "off_no_token"
BRIDGE_OFF_ADDRESS_REFUSED = "off_address_refused"
BRIDGE_OFF_BIND_FAILED = "off_bind_failed"
BRIDGE_DOWN = "down"            # it was listening and its server task ended

# docker0, or a compose/user network's bridge exactly as docker names it
# (br-<12 hex of the network id>). A hand-made bridge (br0, br-lan) can carry
# the LAN, so it does not match.
_BRIDGE_IFACE_RE = re.compile(r"^(?:docker0|br-[0-9a-f]{12})$")
_SIOCGIFADDR = 0x8915
SYSFS_NET = "/sys/class/net"
_RFC1918 = tuple(ipaddress.IPv4Network(n) for n in
                 ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def local_ipv4_interfaces() -> dict[str, str]:
    """{interface name: its primary IPv4 address} for this host, read from the
    kernel (no subprocess, no dependency). An interface with no IPv4 address
    is left out; any failure gives what could be read."""
    out: dict[str, str] = {}
    try:
        names = [name for _idx, name in socket.if_nameindex()]
    except OSError:
        return out
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for name in names:
            try:
                packed = fcntl.ioctl(probe.fileno(), _SIOCGIFADDR,
                                     struct.pack("256s", name[:15].encode()))
            except OSError:
                continue
            out[name] = socket.inet_ntoa(packed[20:24])
    finally:
        probe.close()
    return out


def _bridge_inspection_refusal(name: str, sysfs_root: str) -> str | None:
    """Is the interface `name` really a bridge with only virtual members?

    A name proves nothing: a network card can be called `br-123456abcdef`. The
    kernel says what the interface IS under sysfs: a bridge has a `bridge`
    directory and lists its member ports under `brif`; a member backed by real
    hardware (a network card, a USB or Thunderbolt adapter) has a `device`
    link, a virtual one (a container's veth) has none. A bridge with a
    physical member carries that member's network, so it is refused. Anything
    that cannot be inspected is refused: the door stays shut rather than guess.
    A bridge with no members (no container running) is fine.
    """
    base = os.path.join(sysfs_root, name)
    try:
        if not os.path.isdir(os.path.join(base, "bridge")):
            return "the interface with this address is not a bridge"
        members = os.listdir(os.path.join(base, "brif"))
        for member in members:
            member_dir = os.path.join(sysfs_root, member)
            if not stat.S_ISDIR(os.stat(member_dir).st_mode):
                return "a member of the bridge could not be inspected"
            # "No device link" must be SEEN, not assumed: only the kernel
            # saying the entry does not exist counts. Any other failure to
            # look (no permission, an I/O error) is not an answer, and falls
            # to the refusal below.
            try:
                os.lstat(os.path.join(member_dir, "device"))
            except FileNotFoundError:
                continue
            return "the bridge with this address has a physical member"
    except OSError:
        return "the bridge with this address could not be inspected"
    return None


def bridge_bind_refusal(host: Any,
                        interfaces: "dict[str, str] | None" = None,
                        sysfs_root: str = SYSFS_NET) -> str | None:
    """The bridge door's address rule: None when `host` may be bound, else the
    reason it is refused (fixed words, safe to log).

    Allowed, and nothing else:
      - an IPv4 loopback address (127.0.0.0/8), or
      - a private (RFC 1918) IPv4 address that is, right now, the address of a
        local interface which is named `docker0` or `br-<12 hex>` AND is, by
        the kernel's own account (`sysfs_root`), a bridge whose members are
        all virtual.
    So never 0.0.0.0, never a host name, never IPv6, never a LAN, Wi-Fi,
    Thunderbolt or Tailscale address, never a network card that merely carries
    a bridge's name, never a bridge joined to a physical network, and never a
    bridge address that is merely configured but not present on this machine.

    What this is NOT: it is a check made once, just before the bind, of the
    address the door is told to use. The bind itself is an ordinary bind to
    that address; it does not tie the socket to the interface, and it is not
    a firewall. That other machines cannot reach a docker bridge address is
    the job of the host's routing and firewall.
    """
    if not isinstance(host, str) or not host:
        return "no address given"
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError:
        return "not an IPv4 address (host names and IPv6 are refused)"
    if str(ip) != host:
        return "not a plain IPv4 address"
    if ip.is_unspecified:
        return "0.0.0.0 would listen on every interface"
    if ip.is_loopback:
        return None
    if not any(ip in net for net in _RFC1918):
        return "not a private (RFC 1918) address"
    if interfaces is None:
        interfaces = local_ipv4_interfaces()
    owners = [name for name, addr in interfaces.items() if addr == host]
    if not owners:
        return "no local interface has this address"
    if not all(_BRIDGE_IFACE_RE.match(name) for name in owners):
        return "the interface with this address is not a docker bridge"
    for name in owners:
        refusal = _bridge_inspection_refusal(name, sysfs_root)
        if refusal is not None:
            return refusal
    return None


def _bridge_port(port: Any) -> int | None:
    try:
        n = int(str(port).strip())
    except (TypeError, ValueError):
        return None
    return n if 1024 <= n <= 65535 else None


def open_bridge_door(*, tokens_configured: bool, host: Any, port: Any,
                     interfaces: "dict[str, str] | None" = None,
                     sysfs_root: str = SYSFS_NET,
                     ) -> "tuple[str, socket.socket | None, str]":
    """Decide whether the bridge door opens, and bind it if so.

    Returns (state, listening socket or None, reason). Never raises:
      - no façade token configured  -> BRIDGE_OFF_NO_TOKEN, no socket made;
      - address or port refused     -> BRIDGE_OFF_ADDRESS_REFUSED, no socket;
      - the bind itself failed      -> BRIDGE_OFF_BIND_FAILED, socket closed;
      - otherwise                   -> BRIDGE_LISTENING and the bound socket,
        which the caller hands to its server (and owns from then on).
    `reason` is fixed words or an errno name — never a token, never a path.
    """
    if not tokens_configured:
        return BRIDGE_OFF_NO_TOKEN, None, "no façade token is configured"
    port_n = _bridge_port(port)
    if port_n is None:
        return (BRIDGE_OFF_ADDRESS_REFUSED, None,
                "the port is not a number from 1024 to 65535")
    refusal = bridge_bind_refusal(host, interfaces, sysfs_root)
    if refusal is not None:
        return BRIDGE_OFF_ADDRESS_REFUSED, None, refusal
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port_n))
        sock.listen(128)
    except OSError as e:
        if sock is not None:
            sock.close()
        return BRIDGE_OFF_BIND_FAILED, None, type(e).__name__
    return BRIDGE_LISTENING, sock, ""


# The largest request body the bridge door reads. Open WebUI resends the whole
# visible conversation each time, so this is generous; the façade uses only
# the last user message of it.
BRIDGE_MAX_BODY_BYTES = 8 * 1024 * 1024


class _BodyTooLarge(Exception):
    """A request body on the bridge door grew past the cap while being read."""


class BridgeDoorGuard:
    """The bridge door's own gate, in front of everything else on that app.

    Every container on this machine can reach the bridge door, so before any
    of a request's BODY is read:
      - no valid bearer token  -> 401 in the OpenAI error shape (the same
        token lookup the façade uses; the façade's own check still runs after);
      - a Content-Length over the cap (or one that is not a number) -> 413;
      - a body with no length (chunked) is counted as it is read, and the
        request is answered 413 once it passes the cap — unless the response
        has already begun, in which case the connection is simply dropped.
    So a caller without a token costs the Hearth a header parse and nothing
    more, whatever it sends. Pure ASGI: no body is buffered here. The loopback
    mount on the main app does not pass through this.
    """

    def __init__(self, app: Any, *,
                 beings_for_token: Callable[[str | None], "set[str] | None"],
                 max_body_bytes: int = BRIDGE_MAX_BODY_BYTES) -> None:
        self.app = app
        self.beings_for_token = beings_for_token
        self.max_body_bytes = max_body_bytes

    @staticmethod
    async def _answer(send: Any, status: int, message: str, err_type: str,
                      code: str) -> None:
        body = json.dumps(_error_body(message, err_type, code)).encode("utf-8")
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            if scope.get("type") == "lifespan":
                await self.app(scope, receive, send)
            return                      # nothing but HTTP is served here
        headers: dict[bytes, bytes] = {}
        for name, value in scope.get("headers") or []:
            headers.setdefault(name.lower(), value)

        token = None
        raw_auth = headers.get(b"authorization", b"").decode("latin-1")
        if raw_auth.lower().startswith("bearer "):
            token = raw_auth[len("bearer "):].strip()
        try:
            allowed = self.beings_for_token(token)
        except Exception:  # noqa: BLE001 — a lookup that breaks admits no one
            allowed = None
        if not allowed:
            await self._answer(send, 401, "Invalid or missing API key.",
                               "invalid_request_error", "invalid_api_key")
            return

        too_large = ("The request body is too large for this endpoint.",
                     "invalid_request_error", "request_too_large")
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                length = int(declared.decode("latin-1").strip())
            except ValueError:
                length = -1
            if length < 0 or length > self.max_body_bytes:
                await self._answer(send, 413, *too_large)
                return

        seen = 0
        started = False
        overflowed = False

        async def counted_receive() -> dict:
            nonlocal seen, overflowed
            message = await receive()
            if message.get("type") == "http.request":
                seen += len(message.get("body") or b"")
                if seen > self.max_body_bytes:
                    overflowed = True
                    raise _BodyTooLarge()
            return message

        async def watched_send(message: dict) -> None:
            nonlocal started
            if overflowed and not started:
                # The framework turns a failed body read into its own answer
                # (a 400); the guard's 413 below is the one that is sent.
                return
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, watched_send)
        except _BodyTooLarge:
            pass
        if overflowed and not started:
            await self._answer(send, 413, *too_large)


def create_facade_bridge_app(
    router: APIRouter, *,
    beings_for_token: Callable[[str | None], "set[str] | None"],
    max_body_bytes: int = BRIDGE_MAX_BODY_BYTES,
) -> FastAPI:
    """The bridge door's app: `router` at /openai/v1 and NOTHING else — no
    /api, no console, no static files, and no /docs, /redoc or /openapi.json,
    so "façade only" is literally its route table (as with the Hands door) —
    behind BridgeDoorGuard: no token, no body read; no body over the cap."""
    bridge_app = FastAPI(title="Hearth façade bridge door",
                         docs_url=None, redoc_url=None, openapi_url=None)
    bridge_app.include_router(router, prefix=FACADE_PREFIX)
    bridge_app.add_middleware(BridgeDoorGuard, beings_for_token=beings_for_token,
                              max_body_bytes=max_body_bytes)
    return bridge_app
