"""A scripted Letta upstream for the OCT-01 generation retry-policy tests.

The client is a REAL letta_client.Letta over httpx.MockTransport: the SDK's own
request loop, retry decisions and error wrapping run exactly as in production,
and only the socket is scripted. No network, no live Letta, and the key below
is a synthetic placeholder that never leaves the process.

Each mode is one way a turn-creating POST can end before Letta's response
headers reach the Hearth, plus a normal stream as the control:

  LOST_ACK_RESET    Letta took the POST; the connection reset before any header
  LOST_ACK_TIMEOUT  Letta took the POST; no header arrived within the read timeout
  CONNECT_REFUSED   the socket never opened, so no request byte reached Letta
  CONNECT_TIMEOUT   the socket did not open within the connect timeout
  SERVER_ERROR      Letta answered 500 with a body (which carries `sentinel`)
  HTTP_400/404/408/409/422/429  Letta answered that status with a body
  HTTP_409_BUSY     Letta answered 409 because another run (not this turn's,
                    BUSY_OTHER_RUN) is active on the agent
  OK_STREAM         a normal streamed turn: ping, reply, stop reason, usage
  READBACK_REFUSED  the turn streams normally, then every READ is refused at
                    connect (Letta went away after the turn was taken)
  BREAK_AFTER_HEADERS  200 and headers arrived, then the body broke at once
  BREAK_AFTER_PING     200, headers and Letta's first ping arrived, then the
                       body broke (the dispatcher filters pings, so the Hearth
                       saw no event at all)
  CLEAN_EOF_AFTER_PING / CLEAN_EOF_PARTIAL  a 200 body with valid final framing
                       that ENDS after a ping (or a partial answer) and before
                       the run's stop event: no exception, nothing proves the
                       run ended
  ERROR_EVENT_AFTER_TEXT  a 200 stream that conveys the run's FAILURE as events:
                       an interim assistant sentence, Letta's error_message data
                       frame (the SDK yields it rather than raising; its message
                       carries `sentinel`), a stop reason of `error`, [DONE] —
                       and the conversation read-back then finds the interim
                       sentence persisted (the run wrote it before it failed)
  CANCELLED_STOP_AFTER_TEXT  the same with no error event: the interim sentence,
                       then a stop reason of `cancelled`
  CONFLICTING_STOPS_AFTER_TEXT  the interim sentence, then TWO stop events that
                       disagree: `error`, then `end_turn` (no error event)
  MAX_TOKENS_STOP_AFTER_TEXT  a failure the MODEL causes: the interim sentence,
                       then a stop reason of `max_tokens_exceeded` (the reply
                       hit its output cap) and the usage the call really spent
  INVALID_TOOL_CALL_STOP  another: the interim sentence, an `end_day` tool call
                       whose note carries `sentinel`, a stop reason of
                       `invalid_tool_call`, and usage — a call the run made
                       before it failed, which no caller may act on

`Upstream.requests` records every request the transport saw, one entry per
attempt, so a test can count exactly how many POSTs left the Hearth. `hold`,
when given, is called on each generation POST before it is answered, so a test
can keep the attempt open while it does something else (for example, age the
turn record) and then let the scripted outcome happen.

`agent_model`, when given, makes the upstream also answer the AGENT READ
(GET /v1/agents/<id>) with a minimal agent whose llm_config carries that
handle — the read a caller makes to learn which model a being is on. It is a
plain attribute read on every request, so a test can change it between two
turns (a model swap made by another surface); so is `mode`. Left at None (the
default) the read is not served, exactly as before: 404.
"""
from __future__ import annotations

import json

import httpx
from letta_client import Letta

BASE_URL = "http://letta.hermetic"
SYNTHETIC_KEY = "hermetic-test-key"   # placeholder, not a credential

LOST_ACK_RESET = "lost_ack_reset"
LOST_ACK_TIMEOUT = "lost_ack_timeout"
CONNECT_REFUSED = "connect_refused"
CONNECT_TIMEOUT = "connect_timeout"
SERVER_ERROR = "server_error"
HTTP_400 = "http_400"
HTTP_404 = "http_404"
HTTP_408 = "http_408"
HTTP_409 = "http_409"
HTTP_409_BUSY = "http_409_busy"
HTTP_422 = "http_422"
HTTP_429 = "http_429"
OK_STREAM = "ok_stream"
READBACK_REFUSED = "readback_refused"
BREAK_AFTER_HEADERS = "break_after_headers"
BREAK_AFTER_PING = "break_after_ping"
CLEAN_EOF_AFTER_PING = "clean_eof_after_ping"
CLEAN_EOF_PARTIAL = "clean_eof_partial"
ERROR_EVENT_AFTER_TEXT = "error_event_after_text"
CANCELLED_STOP_AFTER_TEXT = "cancelled_stop_after_text"
CONFLICTING_STOPS_AFTER_TEXT = "conflicting_stops_after_text"
MAX_TOKENS_STOP_AFTER_TEXT = "max_tokens_stop_after_text"
INVALID_TOOL_CALL_STOP = "invalid_tool_call_stop"
_FAILED_RUN_STOPS = {ERROR_EVENT_AFTER_TEXT: ("error",),
                     CANCELLED_STOP_AFTER_TEXT: ("cancelled",),
                     CONFLICTING_STOPS_AFTER_TEXT: ("error", "end_turn"),
                     MAX_TOKENS_STOP_AFTER_TEXT: ("max_tokens_exceeded",),
                     INVALID_TOOL_CALL_STOP: ("invalid_tool_call",)}
# A failed stop the model itself caused: the LLM call ran, so Letta reports
# what it spent (the same counts as the OK stream).
_FAILED_RUN_WITH_USAGE = {MAX_TOKENS_STOP_AFTER_TEXT, INVALID_TOOL_CALL_STOP}

_STATUS_MODES = {SERVER_ERROR: 500, HTTP_400: 400, HTTP_404: 404, HTTP_408: 408,
                 HTTP_409: 409, HTTP_409_BUSY: 409, HTTP_422: 422, HTTP_429: 429}
# The busy shape: another run (not this turn's) is active on the agent. Its id
# is synthetic and must never be recorded as this turn's run or shown.
BUSY_OTHER_RUN = "run-SYNTHETIC-OTHER-ACTIVE-0409"

OK_REPLY = "A plain hermetic reply."

_PING_SSE = (b'data: {"message_type":"ping","id":"ping-1",'
             b'"date":"2026-10-03T00:00:00Z"}\n\n')

_OK_SSE = (
    _PING_SSE +
    b'data: {"message_type":"assistant_message","id":"msg-ok-1",'
    b'"date":"2026-10-03T00:00:00Z","content":"' + OK_REPLY.encode() + b'"}\n\n'
    b'data: {"message_type":"stop_reason","stop_reason":"end_turn"}\n\n'
    b'data: {"message_type":"usage_statistics","prompt_tokens":10,'
    b'"completion_tokens":4,"total_tokens":14,"step_count":1}\n\n'
    b'data: [DONE]\n\n'
)

# A run that fails AFTER an interim sentence, its failure conveyed as stream
# events (OCT-02 post-landing, finding 1). The run id is synthetic.
ERROR_RUN = "run-SYNTHETIC-ERROR-EVENT-0001"
INTERIM_REPLY = "An interim hermetic sentence."
_INTERIM_ROW = {"message_type": "assistant_message", "id": "msg-interim-1",
                "date": "2026-10-03T00:00:00Z", "content": INTERIM_REPLY}


def _failed_run_sse(sentinel: str, *, error_event: bool, stops: tuple,
                    tool_call: bool = False, usage: bool = False) -> bytes:
    error = (b'data: {"message_type":"error_message","error_type":"llm_error",'
             b'"message":"upstream failure ' + sentinel.encode() + b'",'
             b'"run_id":"' + ERROR_RUN.encode() + b'"}\n\n') if error_event else b""
    # A tool call the run made before it failed: the being's `end_day` signal,
    # its note carrying `sentinel`.
    call = (b'data: ' + json.dumps({
        "message_type": "tool_call_message", "id": "msg-tool-1",
        "run_id": ERROR_RUN, "date": "2026-10-03T00:00:00Z",
        "tool_call": {"name": "end_day", "tool_call_id": "call-failed-1",
                      "arguments": json.dumps({"note": f"a note {sentinel}"})},
    }).encode() + b'\n\n') if tool_call else b""
    spent = (b'data: {"message_type":"usage_statistics","prompt_tokens":10,'
             b'"completion_tokens":4,"total_tokens":14,"step_count":1}\n\n'
             ) if usage else b""
    return (
        b'data: {"message_type":"ping","id":"ping-1","run_id":"'
        + ERROR_RUN.encode() + b'","date":"2026-10-03T00:00:00Z"}\n\n'
        b'data: {"message_type":"assistant_message","id":"msg-interim-1",'
        b'"run_id":"' + ERROR_RUN.encode() + b'","date":"2026-10-03T00:00:00Z",'
        b'"content":"' + INTERIM_REPLY.encode() + b'"}\n\n'
        + call + error +
        b"".join(b'data: {"message_type":"stop_reason","stop_reason":"'
                 + stop.encode() + b'"}\n\n' for stop in stops) +
        spent +
        b'data: [DONE]\n\n')


# A 200 SSE body with valid final framing that simply ENDS before the run's
# stop event: no exception anywhere, yet nothing proves the run has ended.
_PARTIAL_SSE = (
    _PING_SSE +
    b'data: {"message_type":"assistant_message","id":"msg-partial-1",'
    b'"date":"2026-10-03T00:00:00Z","content":"A partial hermetic"}\n\n'
)


class _BreakingBody(httpx.SyncByteStream):
    """A response body that delivers `chunks`, then breaks the way httpx
    reports a peer that closed the connection mid-body."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body "
            "(incomplete chunked read)")


class HermeticLetta(Letta):
    """letta_client.Letta with the retry BACKOFF set to zero.

    The decision of whether to retry is untouched; only the sleep between
    attempts is skipped, so the pre-fix three attempts cost milliseconds
    instead of about 1.5 seconds. copy() and with_options() build
    `self.__class__`, so the zero-retry copy is a HermeticLetta as well.
    """

    def _calculate_retry_timeout(self, *args, **kwargs) -> float:
        return 0.0


def is_generation_post(request: httpx.Request) -> bool:
    """A turn-creating POST: /v1/agents/<id>/messages or
    /v1/conversations/<id>/messages (never /messages/cancel or similar)."""
    path = request.url.path
    return (request.method == "POST" and path.endswith("/messages")
            and (path.startswith("/v1/agents/")
                 or path.startswith("/v1/conversations/")))


def is_agent_read(request: httpx.Request) -> bool:
    """The agent read: GET /v1/agents/<id> — the agent itself, nothing under
    it (never /messages, /core-memory/blocks or similar)."""
    path = request.url.path
    return (request.method == "GET" and path.startswith("/v1/agents/")
            and path.count("/") == 3 and not path.endswith("/"))


class Upstream:
    """One scripted Letta. Build the client with `client()`."""

    def __init__(self, mode: str, *, sentinel: str = "", hold=None,
                 agent_model: str | None = None) -> None:
        self.mode = mode
        self.sentinel = sentinel
        self.hold = hold
        self.agent_model = agent_model
        self.requests: list[httpx.Request] = []

    def generation_posts(self) -> list[httpx.Request]:
        return [r for r in self.requests if is_generation_post(r)]

    def agent_reads(self) -> list[httpx.Request]:
        return [r for r in self.requests if is_agent_read(r)]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not is_generation_post(request):
            if self.mode == READBACK_REFUSED:
                raise httpx.ConnectError("[Errno 111] Connection refused",
                                         request=request)
            if self.agent_model is not None and is_agent_read(request):
                # The model the being is on right now (its handle, as the
                # Hearth reads it: llm_config.handle, else .model).
                return httpx.Response(200, json={
                    "id": request.url.path.rsplit("/", 1)[-1],
                    "llm_config": {"handle": self.agent_model,
                                   "model": self.agent_model}})
            if (self.mode in _FAILED_RUN_STOPS
                    and request.method == "GET"
                    and request.url.path.endswith("/messages")):
                # The conversation read-back: the interim sentence is persisted.
                return httpx.Response(200, json=[_INTERIM_ROW])
            # Nothing else under test reads through this upstream.
            return httpx.Response(404, json={"detail": "hermetic: not served"})
        if self.hold is not None:
            self.hold()
        if self.mode == LOST_ACK_RESET:
            raise httpx.RemoteProtocolError(
                "Server disconnected without sending a response.",
                request=request)
        if self.mode == LOST_ACK_TIMEOUT:
            raise httpx.ReadTimeout("timed out", request=request)
        if self.mode == CONNECT_REFUSED:
            raise httpx.ConnectError("[Errno 111] Connection refused",
                                     request=request)
        if self.mode == CONNECT_TIMEOUT:
            raise httpx.ConnectTimeout("timed out", request=request)
        if self.mode == HTTP_409_BUSY:
            return httpx.Response(409, json={
                "detail": f"Another run is currently active for this agent "
                          f"({BUSY_OTHER_RUN}). {self.sentinel}"})
        if self.mode in _STATUS_MODES:
            return httpx.Response(
                _STATUS_MODES[self.mode],
                json={"detail": f"upstream answer {self.sentinel}"})
        if self.mode in (CLEAN_EOF_AFTER_PING, CLEAN_EOF_PARTIAL):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=(_PING_SSE if self.mode == CLEAN_EOF_AFTER_PING
                         else _PARTIAL_SSE))
        if self.mode in _FAILED_RUN_STOPS:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=_failed_run_sse(
                    self.sentinel,
                    error_event=self.mode == ERROR_EVENT_AFTER_TEXT,
                    stops=_FAILED_RUN_STOPS[self.mode],
                    tool_call=self.mode == INVALID_TOOL_CALL_STOP,
                    usage=self.mode in _FAILED_RUN_WITH_USAGE))
        if self.mode in (OK_STREAM, READBACK_REFUSED):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=_OK_SSE)
        if self.mode in (BREAK_AFTER_HEADERS, BREAK_AFTER_PING):
            chunks = [_PING_SSE] if self.mode == BREAK_AFTER_PING else []
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                stream=_BreakingBody(chunks))
        raise AssertionError(f"unknown upstream mode {self.mode!r}")

    def client(self) -> HermeticLetta:
        http = httpx.Client(transport=httpx.MockTransport(self.handler))
        return HermeticLetta(base_url=BASE_URL, api_key=SYNTHETIC_KEY,
                             http_client=http)
