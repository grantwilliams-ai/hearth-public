"""Letta Code resident-turn coordinator proxy (Option B MVP).

Letta Code points LETTA_BASE_URL at Hearth instead of the real Letta
server. This router is the single front door for resident-agent turns:
it acquires the SAME per-agent asyncio lock that server.py's
/api/converse uses (handed in as `get_lock`, so both clients serialize
on one in-process lock), strips Letta Code's injected <system-reminder>
blocks before they reach Letta storage, replaces auth with the upstream
password, forwards to the real Letta server, and streams the SSE turn
back to the caller.

Self-contained: this module never imports from server.py. Everything it
needs — the lock factory, the reminder stripper, the upstream URL and
password — arrives through create_letta_proxy_router(...). It runs in
Hearth's process (app.include_router) so the lock object it acquires is
identical to the one /api/converse holds; that shared in-process lock is
what makes "one front door" true.

MVP scope (resident message turns on EXISTING agents only):
  GET    /v1/health                          forward, no lock
  GET    /v1/models/                          forward, no lock
  GET    /v1/agents/                           the preflight list, SCOPED (P2-S2 = K18): the
                                                 Steward override gets the upstream list as
                                                 is; a run-scoped caller gets only its own
                                                 agent (read by id, never the whole list);
                                                 anyone else -> 403. No lock.
  GET    /v1/agents/{agent_id}                 forward if allowed, no lock (Steward: as is)
                                                 Fix round 3, both agent reads, run-scoped:
                                                 only include=agent.tools / agent.tags travel;
                                                 the row is scrubbed of identities, groups,
                                                 secrets and nested agent_ids before it crosses
  PATCH  /v1/agents/{agent_id}                 resume sync — allowed only, LOCKED, under the
                                                 field policy below (P2-S3); fix round 4: a
                                                 run-scoped 2xx answer is the agent row, so it
                                                 crosses scrubbed exactly as the GET does
                                                 (Steward: as is)
  POST   /v1/agents/{agent_id}/recompile       resume     — allowed only, LOCKED
  POST   /v1/conversations/                     create — allowed agent_id only; cache cid->agent
                                                 (fix round 4: a run-scoped create inherits the
                                                 agent's model — a non-null model,
                                                 model_settings or context_window_limit -> 403,
                                                 a body that is not a JSON object -> 400,
                                                 nothing forwarded; Steward: as is)
  GET    /v1/conversations/{cid}                read — cid must resolve to allowed agent
  POST   /v1/conversations/{cid}/messages       THE TURN — resolve, LOCK (queue), strip, stream SSE
                                                 (the body always streams: P2-S1 forces
                                                 streaming + stream_tokens true; a body that
                                                 is not a JSON object -> 400; fix round 3:
                                                 override_model / override_system -> 400,
                                                 background pinned false, a body agent_id
                                                 other than the conversation's -> 403)
  everything else                               -> 405, never forwarded

Deny codes follow the build brief: a write on a non-coordinated agent
(PATCH/recompile) returns 405 (looks unroutable, same as a blocked path);
an allowed read/turn whose target agent can't be resolved or isn't
coordinated returns 403 (allowed path, forbidden agent).

PATCH /v1/agents/{agent_id} — the field policy (P2-S3, 2026-10-08). A caged
Hands run holds a valid per-run Bearer for its OWN agent, so this route is the
one place a being could rewrite its own agent outside the Steward's gated-
mutation pattern (HEARTH_STATE §18). Each top-level field of the body is one of:

  REFUSED — 403, fixed text naming the field(s) + ref; nothing of the PATCH is
  applied, and it is refused before any lock or lease:
    identity  system, name, block_ids, memory, identity_ids, enable_sleeptime
    files     folder_ids, source_ids, max_files_open,
              per_file_view_window_char_limit  (fix round 3)
    history   message_ids, message_buffer_autoclear, compaction_settings
    model     llm_config, model, model_settings, max_tokens,
              context_window_limit, reasoning, parallel_tool_calls,
              response_format, embedding, embedding_config
    tools     tool_rules, secrets, tool_exec_environment_variables
    house     tags, hidden  (how the house finds and labels the agent)
  ENFORCED:
    tool_ids  forwarded only when it names exactly the tools the being has now
              (a no-op re-send). A change, a list that is not ids, or a current
              set that cannot be read -> 403. The current set is read under the
              lock + lease, so no tool change can slip in between.
  SET ASIDE (N7, 2026-10-09) — answered, never applied; a run-scoped caller only:
    Letta Code's START-UP SETTINGS REFRESH and nothing else: a body whose
    `model` names the agent's OWN current model, alone or with `model_settings`
    and / or `max_tokens`. The door forwards nothing and takes no lock: it
    answers 200 with the agent row from this run's most recent read (scrubbed,
    exactly as its GET); no read has been cached means a refusal without upstream traffic
    and writes one bounded WARNING naming the fields. Why: a being that lives
    on a model in Letta Code's own catalogue is sent this PATCH at every
    headless start whenever its max_tokens or parallel_tool_calls differ from
    the catalogue's, and the client does not guard the call — a 403 ended the
    run before its first turn (the run now exits 1 and says so; before
    2026-10-09 it exited 0 in silence). Before P2-S3 the same PATCH was
    forwarded, and every Hands start rewrote the being's model settings to
    Letta Code's (a harness run: max_tokens 4096 -> 128000). The house's
    settings stay the house's; the client re-reads the agent and carries on.
    Any other body — another model's handle (a real switch), a fourth field,
    the settings without the model, a row that cannot be read — and every
    other caller, the Steward override included, meets the rules above (403).
  H4 RUN-SCOPED POLICY: only the SET ASIDE refresh above is accepted.
    Every other PATCH (including empty bodies and tool_ids) is refused before
    any upstream byte, with content-free text. Only the Steward retains the
    previous forwarded/no-op policy below.
  FORWARDED for the Steward with one bounded WARNING, never a value:
    every other field (description, metadata, timezone, last_run_*, ... and
    any field Letta adds later). The warning NAMES a field only from a
    fixed vocabulary — the known Letta fields (_PATCH_FORWARDED_KNOWN); any
    other key is caller data (it can carry a private word or a credential), so
    it is forwarded but only COUNTED in the log (fix round 1).
  A body that is not a JSON object -> 400 (fixed text + ref); an empty body
  forwards as before. The policy binds every caller, the Steward override
  included: the Steward changes these through the Well-Being Center (or Letta
  directly), never through this door.

Why those fields: `system`, `block_ids`, `memory` and `identity_ids` replace
what the being is and holds in view (a block_ids PATCH also skips the rebuild
of the system message, HEARTH_STATE §9); `folder_ids` (and `source_ids`, its
deprecated alias) is the file half of `block_ids` — replacing the list detaches
the folders whose files the being holds in view — and `max_files_open` /
`per_file_view_window_char_limit` set how much of those files sits in the
context window (the SDK's own text: too high a value "will break the agent";
fix round 3, Grok M3); `enable_sleeptime` starts a Letta
sleeptime agent that edits the being's blocks outside the Hearth's fence (§16);
`message_ids`, `message_buffer_autoclear` and `compaction_settings` decide what
history is kept and how it is summarized; the model fields are the Well-Being
Center's gated model / context-window routes (a smaller window or max_tokens
can force a lossy compaction or empty answers); `secrets` and
`tool_exec_environment_variables` set the environment the being's SERVER-side
tools run in, outside the cage; `name`, `tags` and `hidden` are how the house
finds the agent (teardown and residue checks look agents up by name).
The recorded Letta Code PATCH (WS4 STEP-0 capture, 2026-06-07, the installed
0.25.11) is exactly {"system": ...}; its other update calls (model switch,
rename, tags, compaction settings, secrets, tool rules) are interactive
commands or startup tweaks it wraps in try/catch — with ONE exception, found
2026-10-09 by running the real client (probes/probe_hands_startup_harness.py):
the headless start-up's model-settings refresh is not guarded, which is why
that one request is SET ASIDE above rather than refused. A live capture on a
real Hands run is still owed (HEARTH_STATE §21, Blocks in view — next steps,
item 3).

Upstream errors — what the caged client is sent (OCT-04, review rounds 4-5).
A plain route relays a 2xx answer unchanged (the client's own data); any other
status keeps its status and answers {"detail": "letta_proxy: upstream error
(HTTP <status>) (ref: <ref>)"}. A turn whose upstream answers non-2xx is still
drained under its lock and lease, and answered the same way. An established
(2xx) turn stream passes through _ErrorFrameFilter, whose contract is:

  GUARANTEES
  1. The client receives only COMPLETE SSE frames — cut at a blank line, for
     every SSE line ending, across chunk boundaries — that the filter relayed
     byte for byte as ordinary, and frames the filter built itself.
  2. Ordinary (relayed unchanged): a frame with no data field (a keep-alive or
     comment), the exact data "[DONE]", and a data frame whose joined data
     decodes as a JSON OBJECT that is none of Letta's error shapes. The
     filter classifies the DECODED JSON, never a byte pattern, so an escaped
     spelling of a key or a value is that key or value.
  3. Recognized as an error, and never relayed: any frame with an
     `event: error` field; a data frame whose object has message_type
     "error_message" or a top-level "error"; a data frame whose data is not a
     JSON object (its text cannot be classified); and, at the end of the
     stream — a clean EOF or an upstream failure — an unterminated remainder
     holding anything but line endings.
  4. In its place the client gets a frame built ONLY from permitted fields:
     message_type "error_message"; error_type only from Letta 0.16.8's own
     vocabulary, else "internal_error"; message = fixed text + ref; detail
     null; run_id only in Letta's form run-<uuid>, else ""; seq_id only as an
     integer. No comment, id, retry or other line of the original is copied.
     An error_message data frame stays a data frame; everything else
     recognized is sent as an `event: error` frame (the SDK raises its
     status error, as for Letta's own).
  5. Each replacement writes one bounded log line (event, caller label, ref);
     the original bytes go only to the opt-in HEARTH_RAW_ERROR_DIAGNOSTICS
     line. Draining, the turn's lock and lease, and the client-drop behaviour
     are unchanged.
  6. The turn's durable receipt (OCT-02) reads these SAME frames — one
     splitter, one classification — from each ORIGINAL complete frame, before
     anything is rewritten: an ordinary frame's own run id and stop; of a
     frame recognized as an error (point 3), only the fact that it was one,
     plus a run id in Letta's form. The receipt and the client can never
     disagree about which frames exist or which of them were errors.
  7. A partial frame that would pass the response cap is not held, not
     parsed and not relayed. The receipt is told it was an error, with no
     content. Client delivery ends with one fixed error frame. Bytes until
     the next blank line are discarded. Later complete frames are still
     classified for the receipt, and are not delivered.

  DOES NOT GUARANTEE
  a. Ordinary frames are the caged client's own conversation — assistant
     text, reasoning, tool calls and returns — and are relayed unchanged: the
     filter does not redact being content, a tool return that quotes an
     error, or an assistant message that repeats one.
  b. Comment lines inside an ordinary frame are relayed as they are.
  c. An error put in any other shape — inside a field of an ordinary message,
     under a message_type spelled differently — is not recognized:
     recognition follows Letta 0.16.8's own error emitters (and the SDK's
     own discriminators).
  d. A plain route's 2xx body is the client's data. It is relayed only after
     a capped read that has decoded gzip or deflate; an encoding the door
     cannot decode is refused, not relayed.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import re
import secrets
import zlib
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

# OCT-02 ruling H1: the one refusal rule, shared with the SDK doors.
from letta_dispatcher import letta_refused_status

logger = logging.getLogger("hearth.letta_proxy")

# Hop-by-hop headers (RFC 7230 §6.1) plus the three we manage ourselves:
#   authorization   — replaced with the upstream password
#   accept-encoding — not forwarded from the caller. httpx still asks
#                     upstream for gzip; a capped plain read decodes within
#                     the cap and refuses an encoding it cannot decode. SSE
#                     stays on aiter_raw (byte-for-byte).
#   host/content-length — recomputed by httpx for the upstream request
_HOP = {
    "host", "content-length", "connection", "keep-alive",
    "proxy-authorization", "proxy-connection", "te", "trailer",
    "transfer-encoding", "upgrade", "accept-encoding", "authorization",
}

# Bounded lock-acquire (WS3 safety valve): a hung holder can never pin a
# per-agent lock forever. Generous — well above a normal warm turn; a waiter
# past this gets a clean 409 instead of hanging indefinitely. (A model
# cold-start can hold the lock longer than this; a turn queued *during* a cold
# start would then 409 and the caller retries — acceptable on the empty
# substrate. Tune if it ever bites a real being.)
_LOCK_ACQUIRE_TIMEOUT = 300.0


class LeaseUnprovable(Exception):
    """HR-002: the cross-process turn lease could not be PROVEN for this
    agent — the being-name resolver itself errored, or (with a resolved name)
    the lease probe/enter faulted with something other than LeaseBusy. The
    routes translate this into a sanitized 503 BEFORE any upstream dispatch:
    a leaseless dispatch here could overlap a mid-turn autonomous day/Session
    on the SAME being (AGENTS §2.5 — one active request per agent). Distinct
    from LeaseBusy (busy is a fact; this is an inability to establish it)."""

# Stream idle read-timeout: abort a turn only after a long NO-DATA gap, so a
# legitimately streaming turn — including a slow first token / model cold
# start — is never cut, while a dead upstream can't hang the connection
# forever. This is httpx's per-read (inter-chunk) timeout, not a total cap.
_STREAM_IDLE_TIMEOUT = 1200.0

# Connection setup must not hang forever; the read leg uses the generous idle
# timeout above so a streaming turn is bounded only by a long no-data gap.
_STREAM_TIMEOUT = httpx.Timeout(_STREAM_IDLE_TIMEOUT, connect=15.0)
_PLAIN_TIMEOUT = httpx.Timeout(60.0, connect=15.0)


def plain_shutdown_grace() -> float:
    """How long the Hands door's shutdown waits for plain writes already sent
    to Letta (drain_plain_owners): the plain forward's connect + read
    timeouts, read when asked, so the wait always follows the forward's own
    limits. The Hearth's stop of this door (server._hands_stop_wait) is built
    on this number, so the door is never cancelled inside that wait."""
    return float((_PLAIN_TIMEOUT.connect or 0.0) + (_PLAIN_TIMEOUT.read or 0.0))


# The pre-send read of an agent's update stamp (a PATCH's receipt): bounded
# short — it runs under the lock + lease, and failing only costs the proof.
_PRE_IMAGE_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_PRE_IMAGE_DEADLINE_S = 10.0

# ── log-redaction (AGENTS.md §2.1 / PRIV-002): raw agent_id / conversation_id
# never reach the logs. Module-level, pure — no import of server.py/being_config
# (this module stays import-clean). Letta low-level ids are either prefixed
# (agent-…, block-…, conversation-…) or bare UUIDs; both are scrubbed.
_ID_LIKE = re.compile(
    r"(?:agent|block|conversation|conv|run|message|msg|tool|group|step|job|"
    r"user|org|sandbox|file|source|passage|identity)-[A-Za-z0-9._-]+"
    r"|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


def _redact(value) -> str:
    """Log-safe stand-in for a raw id/cid — never the real value (mirrors
    being_config.redact's semantics without importing it)."""
    return "<redacted>" if value else "<empty>"


def _log_upstream_failure(event: str, who: str, exc: BaseException) -> None:
    """OCT-04: one bounded line for an upstream failure — the event, the
    log-safe caller label (being name / redacted token), the exception TYPE and
    a file:line stack under a ref — never the exception text, which can quote a
    header value or an upstream body. Uses scripts/error_surface.py (importable
    inside the Hearth process, which also carries the opt-in raw line); falls
    back to the type alone. Never raises."""
    try:
        import error_surface  # scripts/ — on sys.path inside the Hearth process
    except Exception:
        try:
            logger.error("letta_proxy: %s (%s) — %s", event, who,
                         type(exc).__name__)
        except Exception:
            pass
        return
    error_surface.log_error(logger, error_surface.new_ref(), exc,
                            stage="letta_proxy",
                            context={"event": event, "who": who})


# The FIXED components of Letta's REST paths: every one the installed
# letta_client addresses, plus the few generic words its other clients use. A
# logged path keeps exactly these words; any other segment is something the
# caller chose — a file name, a phrase, a token — and is replaced (OCT-04
# review round 4: a spelling rule let any lowercase phrase through).
_LETTA_PATH_WORDS = frozenset({
    "v1",
    # letta_client's own endpoints
    "agents", "approval", "archival-memory", "archives", "async", "attach",
    "batch", "blocks", "cancel", "client-side-access-tokens", "close",
    "close-all", "compact", "conversations", "core-memory", "detach",
    "embedding", "export", "feedback", "files", "folders", "fork", "health",
    "identities", "import", "mcp-servers", "messages", "metrics", "models",
    "open", "passages", "recompile", "refresh", "reset-messages", "rollback",
    "run", "runs", "save", "schedule", "search", "steps", "stream",
    "summarize", "tags", "templates", "tools", "trace", "upload", "usage",
    # generic components other Letta clients use
    "chat", "completions", "content", "context", "count", "download",
    "groups", "jobs", "memory", "metadata", "openai", "providers",
    "sandbox-config", "sources", "status", "tool-rules", "voice-beta",
})
_SAFE_PATH_MAX_SEGMENTS = 8     # a logged path stops here, with "…"


def _safe_path(path: str) -> str:
    """The log-safe form of a request path: a fixed Letta path word stays, an
    id-shaped segment becomes <id> (so a raw agent_id / conversation_id can't
    ride into the logs — PRIV-002), and EVERY other segment becomes <seg>;
    the result stops after _SAFE_PATH_MAX_SEGMENTS segments. The proxy's
    catch-all route has no useful template, so this keeps the endpoint's
    shape and nothing the caller chose."""
    segments = (path or "").split("/")
    keep = _SAFE_PATH_MAX_SEGMENTS + 1      # + the leading "" of "/v1/..."
    out: list[str] = []
    for seg in segments[:keep]:
        if not seg or seg in _LETTA_PATH_WORDS:
            out.append(seg)
        elif _ID_LIKE.fullmatch(seg):
            out.append("<id>")
        else:
            out.append("<seg>")
    if len(segments) > keep:
        out.append("…")
    return "/".join(out)


# ── upstream ERRORS are never relayed verbatim (OCT-04 review round 4) ───────
# A failure the proxy does not raise on — a non-2xx upstream answer, or an
# error frame inside an established SSE stream — used to reach the caged
# client byte for byte, and a provider or Letta error can quote a passage or a
# credential. The status and the stream's protocol stay; the error's TEXT
# becomes a fixed sentence plus a ref, the log gets one bounded line under it,
# and the upstream body only on the opt-in HEARTH_RAW_ERROR_DIAGNOSTICS line.
_RAW_CAPTURE_MAX = 16000    # bytes of an upstream error kept for the opt-in line
_UPSTREAM_ERROR_TEXT = "letta_proxy: upstream error"
# An SSE frame ends at a blank line: two line endings in a row, where an ending
# is CRLF, LF or a lone CR (a CR followed by LF is ONE ending).
_SSE_BOUNDARY = re.compile(rb"(?:\r\n|\r(?!\n)|\n)(?:\r\n|\r(?!\n)|\n)")
_SSE_LINE_END = re.compile(rb"\r\n|\r|\n")
# Letta 0.16.8's own streamed error types (services/streaming_service.py,
# agents/letta_agent_v3.py, server/rest_api/redis_stream_manager.py). A rebuilt
# error keeps its type only from this list; any other reads internal_error.
_LETTA_ERROR_TYPES = frozenset({
    "internal_error", "llm_error", "llm_timeout", "llm_rate_limit",
    "llm_authentication", "llm_empty_response", "stream_incomplete",
    "stream_task_cancelled", "cleanup_error",
    "context_window_overflow_in_system_prompt",
})
# Letta's run ids: "run-" + a UUID. Anything else is not copied.
_LETTA_RUN_ID = re.compile(
    r"run-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


def _letta_run_id(obj) -> str | None:
    """An error frame's run id, only in Letta's own generated form — the one
    value of it that is copied anywhere (the rebuilt frame, the receipt)."""
    run_id = obj.get("run_id") if isinstance(obj, dict) else None
    return (run_id if isinstance(run_id, str) and _LETTA_RUN_ID.match(run_id)
            else None)


def _upstream_raw(ref: str, raw) -> None:
    """The opt-in raw line for an upstream error, under its ref. Never raises."""
    try:
        import error_surface  # scripts/ — on sys.path inside the Hearth process
        if isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw).decode("utf-8", errors="replace")
        error_surface.log_raw(logger, ref, raw)
    except Exception:
        pass


def _upstream_error(event: str, who: str, status=None, raw=None) -> str:
    """One bounded line for an upstream error the proxy answers or relays: the
    event (fixed text), the caller's log-safe label, the status — under a fresh
    ref, which is returned for the client-facing text. The upstream body or
    frame goes only to the opt-in raw line. Never raises."""
    try:
        import error_surface  # scripts/ — on sys.path inside the Hearth process
        ref = error_surface.new_ref()
    except Exception:
        ref = secrets.token_hex(4)
    try:
        logger.warning("letta_proxy: %s (%s)%s [ref=%s]", event, who,
                       f" -> {status}" if status is not None else "", ref)
    except Exception:
        pass
    if raw is not None:
        _upstream_raw(ref, raw)
    return ref


def _policy_refusal(event: str, who: str) -> str:
    """One bounded WARNING line for a request the proxy refuses by its own
    policy (P2-S1..S3) — the fixed event text and the caller's log-safe label
    under a fresh ref — and that ref, for the client-facing text. Never a body,
    a field's value or an id. Never raises."""
    try:
        import error_surface  # scripts/ — on sys.path inside the Hearth process
        ref = error_surface.new_ref()
    except Exception:
        ref = secrets.token_hex(4)
    try:
        logger.warning("letta_proxy: %s (%s) [ref=%s]", event, who, ref)
    except Exception:
        pass
    return ref


# ── P2-S1: the streaming hard rule at the turn door (HEARTH_STATE §13) ───────
# Every other turn door sends streaming:true + stream_tokens:true
# (letta_dispatcher, run_session); on 0.16.8 the non-streaming path can write a
# function-call record that corrupts the being's history for good. A caged run
# has a shell and a valid per-run Bearer, so it could hand-craft a
# non-streaming turn. The door FORCES both flags (Letta Code already streams,
# so for it nothing changes) rather than refusing the turn.
_STREAMING_FLAGS = ("streaming", "stream_tokens")
_ABSENT = object()
# Fix round 3 (Grok M1): turn-body fields the same per-run Bearer could send.
# REFUSED: a per-turn model (billed, outside the Well-Being Center's model
# routes — the turn-time twin of S3's model refusals) and a per-turn system
# prompt that bypasses the compiled one (S3's `system`, on the turn).
_TURN_REFUSED = ("override_model", "override_system")
# PINNED false, like the streaming flags (forced, not refused): a background
# run can outlive the stream this door's owner drains, and the lock and the
# lease end with that stream. Letta Code sends `background: true` on every
# turn (its request builder defaults it), so refusing it would refuse every
# Hands turn; the door supports no run resumption anyway (/v1/runs is 405).
_TURN_PINNED_FALSE = ("background",)
# Fix round 4 (Codex confirm 3, M2): the conversation-create door. The
# installed SDK's ConversationCreateParams lets a conversation override the
# agent's model, its settings and its context window; set at create, they
# ride every later turn on that conversation, so an ordinary turn (no
# override_model) would run on a model the house did not choose. A
# run-scoped create inherits the agent's configuration instead: a NON-NULL
# value for any of these is refused (null means inherit). The same model
# class S3 refuses on PATCH (model, model_settings, context_window_limit).
_CONVERSATION_REFUSED = ("model", "model_settings", "context_window_limit")


# H4: exact 0.25.11 request vocabulary (message.ts / approval execution).
_RUN_TURN_FIELDS = frozenset({'messages', 'streaming', 'stream_tokens', 'background',
    'include_pings', 'include_compaction_messages', 'client_tools', 'client_skills', 'agent_id'})


# H4R2 (A), reworded in H4R4: the most a run token may make the door hold in
# memory for one turn body, per route. 48 MiB is what the Hearth will hold. It is
# NOT a promise that Letta will accept a body of this size (Letta may refuse
# earlier), and it is NOT a promise that every legitimate turn fits.
# What the real 0.25.11 client sends in one turn body:
#  - a quiet turn is about 54 KB (11 tools, the largest 12 KB; 12 skills);
#  - a tool result is sent back whole. A Read of an ordinary text file adds a
#    padded line number and an arrow to every line (about 10 bytes a line), and
#    JSON writes each line break as two characters, so a 10 MiB file of ordinary
#    lines is about 11 to 12 MiB on the wire; the client sends the results of one
#    batch of tool calls together, so several of those fit;
#  - the two catalogues (tools and skills) ride along: well under 1 MiB;
#  - one image: its own limit is 5 MiB of file, which is 6,990,508 characters as
#    base64, so image data is capped at 7,400,000 characters with room to spare.
# Ordinary Read results and batches fit. One that does not: a Read with an explicit,
# very large `limit` over a file of about 10 MiB made of very short lines can reach
# about 65 to 70 MiB, because the per-line additions dominate. That turn is refused
# with 413 and the turn ends. We accept that rather than raise what the Hearth holds.
# PATCH and conversation-create bodies are a few hundred bytes: 64 KiB.
_BODY_CAP_TURN = 48 * 1024 * 1024
_BODY_CAP_SMALL = 64 * 1024
# What one upstream answer may make this process hold. 8 MiB covers an agent
# row (the live own-agent row was 115 KB), a models list, and a Steward's
# agent list, and it is the unread-stream backlog for a slow Hands client.
# A client that reads as it arrives is not limited to this; a client that
# does not is. The cage's memory limit does not cover these bytes.
_RESPONSE_CAP = 8 * 1024 * 1024
_DELIVERY_END_TEXT = ("letta_proxy: this answer's unread bytes passed "
                      "the door's limit")
# How long ONE follower request of a run may wait, body unread, for the run's
# place to be given back (see _admit_soon). Tests set it to 0.
_ADMISSION_WAIT_S = 3.0
_IMAGE_DATA_CAP = 7_400_000
_MAX_CREATES_PER_TOKEN = 8        # the client creates 1 conversation per run
_MAX_CLIENT_TOOLS = 128          # the client sends about 11
_MAX_CLIENT_SKILLS = 256          # the client sends about 12
_MAX_CATALOGUE_ITEM = 64 * 1024   # largest real item is 12 KB
# The exact keys the 0.25.11 request builder gives each item.
_CLIENT_TOOL_KEYS = frozenset({'name', 'description', 'parameters'})
_CLIENT_SKILL_KEYS = frozenset({'name', 'description', 'location'})
# What the client's conversation-create body carries (the SDK moves agent_id
# into the query): isolated_block_labels, and optionally hidden and summary.
# The model-class fields are refused by name first (_CONVERSATION_REFUSED).
_CONVERSATION_KEYS = frozenset({'isolated_block_labels', 'hidden', 'summary'})


def _conversation_body_ok(parsed: dict) -> bool:
    labels = parsed.get('isolated_block_labels')
    return (set(parsed) <= _CONVERSATION_KEYS
            and (labels is None or (isinstance(labels, list)
                                    and all(isinstance(x, str) for x in labels)))
            and (parsed.get('hidden') is None or isinstance(parsed['hidden'], bool))
            and (parsed.get('summary') is None or isinstance(parsed['summary'], str)))


def _strip_reminders_from_body(raw: bytes, strip_reminders) -> bytes:
    """Strip <system-reminder> blocks from user message content and from the
    text of a tool result (H4R2).

    Safe fallback: returns `raw` unchanged on any parse/shape
    mismatch, and only re-encodes when something actually changed
    (so unaffected bodies keep their exact bytes). Handles content as
    a plain string or a list of content parts ({"type":"text",...}).
    """
    if not raw:
        return raw
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return raw
    if not isinstance(payload, dict):
        return raw
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return raw
    changed = False

    def clean_text(holder, key):
        nonlocal changed
        value = holder.get(key)
        if isinstance(value, str):
            new = strip_reminders(value)
            if new != value:
                holder[key] = new
                changed = True

    for m in msgs:
        if isinstance(m, dict) and m.get("type") == "approval":
            # H4R2 (GLM F1): a tool result is text the model reads as the
            # tool's own output, so it gets the same strip as a user
            # message: its text, its parts' text, stdout, stderr, reason.
            for result in m.get("approvals") if isinstance(m.get("approvals"), list) else []:
                if not isinstance(result, dict):
                    continue
                clean_text(result, "tool_return")
                clean_text(result, "reason")
                if isinstance(result.get("tool_return"), list):
                    for part in result["tool_return"]:
                        if isinstance(part, dict):
                            clean_text(part, "text")
                for key in ("stdout", "stderr"):
                    lines = result.get(key)
                    if isinstance(lines, list) and all(isinstance(x, str) for x in lines):
                        # Joined first: a block can span several lines.
                        joined = "\n".join(lines)
                        new = strip_reminders(joined)
                        if new != joined:
                            result[key] = new.split("\n")
                            changed = True
            continue
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            new = strip_reminders(content)
            if new != content:
                m["content"] = new
                changed = True
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    new = strip_reminders(part["text"])
                    if new != part["text"]:
                        part["text"] = new
                        changed = True
    if not changed:
        return raw
    try:
        return json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError):
        return raw


def _validate_run_turn(body: bytes) -> None:
    """Pure validation BEFORE conversation resolution or any upstream read.

    No caller field names/values appear in the refusal. Tool results are allowed
    only inside the client's approval envelope, never a tool/assistant role.
    This validates shape, not provenance: a run token can still fabricate valid
    user text or tool results for its own conversation.
    """
    def refuse():
        raise ValueError('unsupported Hands message shape')

    def text_parts(content, tool=False):
        if isinstance(content, str):
            return True
        def part_ok(part):
            if not isinstance(part, dict):
                return False
            if set(part) == {'type', 'text'}:
                return part['type'] == 'text' and isinstance(part['text'], str)
            if part.get('type') != 'image':
                return False
            media_types = {'image/png', 'image/jpeg', 'image/gif', 'image/webp'}
            if tool and set(part) == {'type', 'data', 'mimeType'}:
                return (isinstance(part['mimeType'], str) and part['mimeType'] in media_types
                        and isinstance(part['data'], str)
                        and 0 < len(part['data']) <= _IMAGE_DATA_CAP)
            source = part.get('source')
            return (set(part) == {'type', 'source'} and isinstance(source, dict)
                    and set(source) == {'type', 'media_type', 'data'}
                    and source['type'] == 'base64' and isinstance(source['media_type'], str)
                    and source['media_type'] in media_types
                    and isinstance(source['data'], str)
                    and 0 < len(source['data']) <= _IMAGE_DATA_CAP)
        return isinstance(content, list) and bool(content) and all(part_ok(p) for p in content)

    def optional_strings(item, keys):
        return all(k not in item or isinstance(item[k], str) for k in keys)

    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        refuse()
    if not isinstance(payload, dict) or set(payload) - _RUN_TURN_FIELDS:
        refuse()
    for key in ('streaming', 'stream_tokens', 'background', 'include_pings',
                'include_compaction_messages'):
        if key in payload and not isinstance(payload[key], bool):
            refuse()
    for key, keys, most in (('client_tools', _CLIENT_TOOL_KEYS, _MAX_CLIENT_TOOLS),
                            ('client_skills', _CLIENT_SKILL_KEYS, _MAX_CLIENT_SKILLS)):
        if key not in payload:
            continue
        items = payload[key]
        if not isinstance(items, list) or len(items) > most:
            refuse()
        for item in items:
            # Only the keys the client's request builder gives an item, each
            # of the type it gives it, and no item beyond a fixed size.
            if (not isinstance(item, dict) or set(item) - keys
                    or not isinstance(item.get('name'), str) or not item['name']
                    or not optional_strings({k: v for k, v in item.items() if v is not None},
                                            ('description', 'location'))
                    or not (item.get('parameters') is None
                            or isinstance(item.get('parameters'), dict))
                    or len(json.dumps(item)) > _MAX_CATALOGUE_ITEM):
                refuse()
    if 'agent_id' in payload and not isinstance(payload['agent_id'], str):
        refuse()
    messages = payload.get('messages')
    if not isinstance(messages, list) or not messages:
        refuse()
    for message in messages:
        if not isinstance(message, dict):
            refuse()
        if message.get('type') == 'approval':
            if set(message) - {'type', 'approvals', 'otid'} or not optional_strings(message, ('otid',)):
                refuse()
            approvals = message.get('approvals')
            if not isinstance(approvals, list) or not approvals:
                refuse()
            seen = set()
            for result in approvals:
                if not isinstance(result, dict):
                    refuse()
                call = result.get('tool_call_id')
                if not isinstance(call, str) or not call or call in seen:
                    refuse()
                seen.add(call)
                if result.get('type') == 'tool':
                    if (set(result) - {'type', 'tool_call_id', 'tool_return', 'status', 'stdout', 'stderr', 'reason'}
                            or result.get('status') not in ('success', 'error')
                            or not text_parts(result.get('tool_return'), tool=True)
                            or not optional_strings(result, ('reason',))):
                        refuse()
                    for key in ('stdout', 'stderr'):
                        if key in result and not (isinstance(result[key], list)
                                and all(isinstance(line, str) for line in result[key])):
                            refuse()
                elif result.get('type') == 'approval':
                    if (set(result) - {'type', 'tool_call_id', 'approve', 'reason'}
                            or result.get('approve') is not False
                            or not optional_strings(result, ('reason',))):
                        refuse()
                else:
                    refuse()
        elif (set(message) - {'role', 'content', 'type', 'otid'}
              or message.get('role') != 'user'
              or ('type' in message and message['type'] != 'message')
              or not text_parts(message.get('content'))
              or not optional_strings(message, ('otid',))):
            refuse()


class _TurnRefused(Exception):
    """A turn body the door refuses before any lock: the HTTP status (400 for a
    refused field, 403 for another agent's agent_id) and the field NAMES."""

    def __init__(self, status: int, fields: list[str]) -> None:
        super().__init__(f"turn refused: {', '.join(fields)}")
        self.status = status
        self.fields = fields


def _pin_streaming(body: bytes, agent_id: str | None = None) -> tuple[bytes, list[str]]:
    """The turn body to forward, with streaming and stream_tokens both the JSON
    true, and a note per flag that had to be forced ("<flag> (was <type>)" —
    the value's type, never the value or the body). A body that already
    streams comes back byte for byte. Raises ValueError when the body is not a
    JSON object: the door cannot pin a flag in it, so it is refused.

    Fix round 3, in the same parse: raises _TurnRefused(400) when the body
    carries a _TURN_REFUSED field, and _TurnRefused(403) when it carries an
    agent_id that is not `agent_id` (the conversation's resolved agent) — an
    agent_id equal to it is forwarded unchanged; and pins `background` false."""
    try:
        payload = json.loads(body) if body else None
    except (ValueError, TypeError):            # UnicodeDecodeError included
        payload = None
    if not isinstance(payload, dict):
        raise ValueError("turn body is not a JSON object")
    refused = [k for k in _TURN_REFUSED if k in payload]
    if refused:
        raise _TurnRefused(400, refused)
    if "agent_id" in payload and payload["agent_id"] != agent_id:
        raise _TurnRefused(403, ["agent_id"])
    forced: list[str] = []
    for flag in _STREAMING_FLAGS:
        value = payload.get(flag, _ABSENT)
        if value is True:
            continue
        was = "missing" if value is _ABSENT else type(value).__name__
        forced.append(f"{flag} (was {was})")
        payload[flag] = True
    for flag in _TURN_PINNED_FALSE:
        value = payload.get(flag, _ABSENT)
        if value is _ABSENT or value is False:
            continue
        forced.append(f"{flag} (was {type(value).__name__})")
        payload[flag] = False
    if not forced:
        return body, []
    return json.dumps(payload).encode("utf-8"), forced


# ── P2-S3: the PATCH /v1/agents/{agent_id} field policy ──────────────────────
# (The table, in plain words, is in the module docstring.) Each refused field
# maps to what it would change. The fields Letta 0.16.8 accepts on an agent
# update are the installed SDK's agents.update() keywords; a field not listed
# here (description, metadata, timezone, ... or one Letta adds later) is
# forwarded with one bounded warning (a known field by name, any other key
# only counted).
_PATCH_REFUSED: dict[str, str] = {
    # identity — who the being is and what it holds in view
    "system": "identity", "name": "identity", "block_ids": "identity",
    "memory": "identity", "identity_ids": "identity",
    "enable_sleeptime": "identity",
    # files — which folders' files the being holds in view (the file half of
    # block_ids; source_ids is folder_ids' deprecated alias), and how much of
    # them sits in the context window (the SDK: too high a limit "will break
    # the agent") — fix round 3, Grok M3
    "folder_ids": "files", "source_ids": "files",
    "max_files_open": "files", "per_file_view_window_char_limit": "files",
    # history — what the being keeps, and how it is summarized
    "message_ids": "history", "message_buffer_autoclear": "history",
    "compaction_settings": "history",
    # model — the Well-Being Center's gated model / context routes own these
    "llm_config": "model", "model": "model", "model_settings": "model",
    "max_tokens": "model", "context_window_limit": "model",
    "reasoning": "model", "parallel_tool_calls": "model",
    "response_format": "model", "embedding": "model",
    "embedding_config": "model",
    # tools — tool rules, and the environment server-side tools run in
    # (outside the cage, in the Letta container)
    "tool_rules": "tools", "secrets": "tools",
    "tool_exec_environment_variables": "tools",
    # house — how the house finds and labels the agent (lifecycle by name)
    "tags": "house", "hidden": "house",
}
_PATCH_ENFORCED_FIELD = "tool_ids"
# The forwarded fields whose NAMES may be written to a log (fix round 1, Codex
# M2): the installed SDK's AgentUpdateParams fields that are neither refused nor
# enforced. Any other top-level key is caller data — a private word, a
# credential — so it is forwarded (the policy forwards unknown fields) but only
# ever COUNTED in a log line, never named.
_PATCH_FORWARDED_KNOWN = frozenset({
    "base_template_id", "description", "last_run_completion",
    "last_run_duration_ms", "last_stop_reason", "metadata", "project_id",
    "template_id", "timezone",
})
# One read of the agent's tools (GET /v1/agents/{id}/tools, the route
# apply_capabilities reads, with its limit); a page this full is not proof
# of the whole set.
_TOOLS_PAGE = 1000
# N7 — SET ASIDE (the docstring's row): the only fields Letta Code 0.25.11's
# start-up settings refresh sends (its updateAgentLLMConfig with
# preserveContextWindow: `model` always, `model_settings` always,
# `max_tokens` when its catalogue gives one). All three stay in _PATCH_REFUSED:
# only the exact refresh, for the agent's own model, from a run-scoped caller,
# is answered instead of refused — and nothing of it is ever applied.
_PATCH_SET_ASIDE = frozenset({"model", "model_settings", "max_tokens"})


def _is_settings_refresh(parsed: dict) -> bool:
    """A PATCH body with the SHAPE of Letta Code's start-up settings refresh:
    a `model` handle (a non-empty string) and no key outside _PATCH_SET_ASIDE.
    Whether it names the agent's own model is the caller's check."""
    model = parsed.get("model")
    return (isinstance(model, str) and bool(model)
            and all(k in _PATCH_SET_ASIDE for k in parsed))


def _row_model_handles(row: dict) -> set:
    """The handle(s) an agent row gives for its CURRENT model, the ways Letta
    Code derives one: the row's `model`, its llm_config handle, and
    `<endpoint type>/<model>`."""
    out = set()
    config = row.get("llm_config")
    config = config if isinstance(config, dict) else {}
    endpoint, bare = config.get("model_endpoint_type"), config.get("model")
    for handle in (row.get("model"), config.get("handle"),
                   f"{endpoint}/{bare}" if isinstance(endpoint, str) and endpoint
                   and isinstance(bare, str) and bare else None,
                   bare if isinstance(bare, str) and "/" in bare else None):
        if isinstance(handle, str) and handle:
            out.add(handle)
    return out


def _field_names(names) -> str:
    """The forwarded fields as a log line may show them: a known Letta field
    by NAME (_PATCH_FORWARDED_KNOWN, a fixed vocabulary); any other key only as
    a count — its name is caller data and is never written."""
    names = list(names)
    known = sorted(n for n in names if n in _PATCH_FORWARDED_KNOWN)
    unknown = len(names) - len(known)
    return ", ".join(known + ([f"{unknown} unknown field(s)"] if unknown else []))


# ── P2-S2 (K18): the agent LIST answers only the caller's own agents ─────────
# `limit` and the cursors are applied to the scoped list by the proxy; any other
# filter (name, tags, query_text, ...) is not evaluated: a run-scoped caller has
# only its own agent to find.
#
# Fix round 3 (Grok M2) — what a run-scoped caller's agent READ may carry, on
# the list and on GET /v1/agents/{id} alike. An agent row can embed other
# agents: an identity lists every agent it is attached to, a managed group
# (sleeptime is one) lists its members and its manager, and `secrets` /
# `tool_exec_environment_variables` are the environment the being's
# SERVER-side tools run in (S3 refuses writing them; this refuses reading
# them). So:
#   * only these `include` values travel upstream — they cannot embed another
#     agent or a secret; the legacy `include_relationships` never travels;
#   * every row is scrubbed before it is relayed: the top-level keys below are
#     removed, and so is any `agent_ids` / `manager_agent_id` at any depth.
_ALLOWED_INCLUDES = frozenset({"agent.tools", "agent.tags"})
_ROW_STRIP_TOP = frozenset({"identities", "managed_group", "multi_agent_group",
                            "secrets", "tool_exec_environment_variables"})
_ROW_STRIP_ANYWHERE = frozenset({"agent_ids", "manager_agent_id"})


def _row_query(params) -> str:
    """The query string an agent read may carry upstream for a run-scoped
    caller: the allowed `include` values only (fix round 3)."""
    keep = [("include", v) for k, v in params
            if k == "include" and v in _ALLOWED_INCLUDES]
    return f"?{urlencode(keep)}" if keep else ""


def _scrub(value):
    """`value` with every _ROW_STRIP_ANYWHERE key removed, at any depth."""
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()
                if k not in _ROW_STRIP_ANYWHERE}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def _relayable_row(row, aid: str) -> bytes | None:
    """An agent row as it may cross the door to a run-scoped caller (fix round
    3): only the row of the agent asked for (`aid`), with the relationships
    that carry other agents' ids or the tool environment removed. None when
    it is not that agent's row (never relayed)."""
    if not (isinstance(row, dict) and row.get("id") == aid):
        return None
    clean = _scrub({k: v for k, v in row.items() if k not in _ROW_STRIP_TOP})
    return json.dumps(clean, ensure_ascii=False).encode("utf-8")


def _list_limit(raw) -> int | None:
    """The list route's `limit` as a non-negative int, or None when absent or
    not a number (no limit)."""
    if raw is None:
        return None
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return None


def _scoped_page(rows: list[tuple[str, bytes]], after, before,
                 limit) -> list[bytes]:
    """One page of the scoped list: rows strictly after the `after` cursor and
    before the `before` cursor (a cursor that is not one of these rows ends the
    page: the caller cannot be paging through anything else), then `limit`.
    So a client that follows its own cursor reaches an empty page and stops."""
    ids = [aid for aid, _raw in rows]
    if after is not None:
        rows = rows[ids.index(after) + 1:] if after in ids else []
        ids = [aid for aid, _raw in rows]
    if before is not None:
        rows = rows[:ids.index(before)] if before in ids else []
    if limit is not None:
        rows = rows[:limit]
    return [raw for _aid, raw in rows]


def _route_label(request: Request) -> str:
    """'<METHOD> <registered route template>' for a log line — never the
    concrete path. Never raises."""
    try:
        import error_surface  # scripts/ — on sys.path inside the Hearth process
        return f"{request.method} {error_surface.route_template(request.scope)}"
    except Exception:
        return "-"


def _upstream_error_body(status: int, ref: str) -> dict:
    return {"detail": f"{_UPSTREAM_ERROR_TEXT} (HTTP {status}) (ref: {ref})"}


def _sse_fields(frame: bytes) -> list[tuple[bytes, bytes, bytes]]:
    """(field, value, the line as sent) for each non-empty line of an SSE
    frame (one leading space of the value dropped, as the protocol says)."""
    out = []
    for line in _SSE_LINE_END.split(frame):
        if not line:
            continue
        name, _sep, value = line.partition(b":")
        if value.startswith(b" "):
            value = value[1:]
        out.append((name, value, line))
    return out


def _frame_eol(frame: bytes) -> bytes:
    return b"\r\n" if b"\r\n" in frame else b"\n"


def _permitted_error(obj, ref: str) -> dict:
    """A recognized upstream error, rebuilt from PERMITTED fields only (OCT-04
    review round 5): Letta's error-message shape, its type kept only from
    Letta's own vocabulary (else internal_error), its message fixed text + ref,
    its detail null, its run id only in Letta's generated form (else ""), its
    sequence number only as an integer. Nothing else is copied."""
    src = obj if isinstance(obj, dict) else {}
    error_type = src.get("error_type")
    seq_id = src.get("seq_id")
    clean = {
        "message_type": "error_message",
        "error_type": (error_type if isinstance(error_type, str)
                       and error_type in _LETTA_ERROR_TYPES
                       else "internal_error"),
        "message": f"{_UPSTREAM_ERROR_TEXT} (ref: {ref})",
        "detail": None,
        "run_id": _letta_run_id(src) or "",
    }
    if (isinstance(seq_id, int) and not isinstance(seq_id, bool)
            and 0 <= seq_id < 2 ** 53):
        clean["seq_id"] = seq_id
    return clean


def _delivery_end_frame(ref: str) -> bytes:
    """A complete SSE frame that ends a client stream the door will not keep
    filling. Fixed text plus a ref — never a partial upstream frame."""
    data = json.dumps({
        "message_type": "error_message",
        "error_type": "internal_error",
        "message": f"{_DELIVERY_END_TEXT} (ref: {ref})",
        "detail": None,
        "run_id": "",
    }).encode()
    return b"data: " + data + b"\n\n"


class _Delivery:
    """Unread bytes the door will hold for one Hands stream.

    The owner never blocks on this, and never releases the turn because of
    it. While a consumer is still coming or still reading, at most `cap`
    unread bytes are queued. Past that, one complete error frame ends
    delivery and later delivery bytes are discarded. Once the consumer has
    gone, delivery bytes are discarded at once. The filter and its observer
    still see every frame either way."""

    def __init__(self, queue, end, cap: int, who: str) -> None:
        self._queue = queue
        self._end = end
        self.cap = cap
        self._who = who
        self.gone = False
        self.ended = False
        self.backlog = 0
        self._signaled = False

    def admit(self, payload: bytes) -> None:
        if not payload or self.gone or self.ended:
            return
        if self.backlog + len(payload) > self.cap:
            self.ended = True
            self._signal_end()
            return
        self.backlog += len(payload)
        self._queue.put_nowait(payload)

    def taken(self, n: int) -> None:
        if n:
            self.backlog = max(0, self.backlog - n)

    def mark_gone(self) -> None:
        self.gone = True
        self.backlog = 0
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def finish(self) -> None:
        if self.gone or self._signaled:
            return
        self._queue.put_nowait(self._end)

    def _signal_end(self, reason: str | None = None) -> None:
        if self._signaled or self.gone:
            return
        self._signaled = True
        ref = _policy_refusal(
            reason or "Hands stream delivery ended: unread backlog over the cap",
            self._who)
        self._queue.put_nowait(_delivery_end_frame(ref))
        self._queue.put_nowait(self._end)


class _HeldAnswer:
    """A non-streaming upstream answer whose body fit under the cap."""

    too_big = False

    def __init__(self, status_code: int, headers, content: bytes) -> None:
        self.status_code = status_code
        self.headers = headers if hasattr(headers, "get") else {}
        self.content = content

    def json(self):
        return json.loads(self.content or b"null")


class _TooBig:
    """An upstream answer the door refused to hold. The body is not kept."""

    too_big = True

    def __init__(self, status_code: int, headers=None, why: str = "size") -> None:
        self.status_code = status_code or 502
        self.headers = headers if headers is not None and hasattr(headers, "get") else {}
        self.content = b""
        self.why = why if why == "encoding" else "size"

    def json(self):
        raise ValueError("upstream answer was not kept")


def _encoding_names(headers) -> list[str]:
    try:
        raw = headers.get("content-encoding") if headers is not None else None
    except Exception:
        return []
    if not raw:
        return []
    return [part.strip().lower() for part in str(raw).split(",") if part.strip()]


def _decode_kind(names: list[str]) -> str | None:
    """How a capped read may turn wire bytes into the bytes this process holds.

    'raw' is already the body. 'gzip' and 'deflate' are decoded within the
    cap. None is an encoding this door will not decode and will not relay:
    handing those bytes to a JSON reader would mis-serve them."""
    meaningful = [name for name in names if name and name != "identity"]
    if not meaningful:
        return "raw"
    if meaningful in (["gzip"], ["x-gzip"]):
        return "gzip"
    if meaningful == ["deflate"]:
        return "deflate"
    return None


_DECODER_BITE = 64 * 1024


class _BoundedDecoder:
    """gzip or deflate, never emitting more than the cap of decoded bytes.

    Once a member reaches EOF, later wire bytes are refused. They are not fed
    to that decompressor, and they are not kept."""

    def __init__(self, kind: str) -> None:
        if kind == "gzip":
            self._wbits = 16 + zlib.MAX_WBITS
            self._raw_fallback = False
        else:
            self._wbits = zlib.MAX_WBITS
            self._raw_fallback = True
        self._dec = zlib.decompressobj(self._wbits)
        self._eof = False

    def _release(self) -> None:
        self._eof = True
        self._dec = zlib.decompressobj(self._wbits)

    def absorb(self, data: bytes, kept: bytearray, cap: int) -> bool:
        if self._eof:
            return not data
        if not data:
            return True
        try:
            return self._absorb(data, kept, cap)
        except zlib.error:
            if not self._raw_fallback:
                return False
            self._raw_fallback = False
            self._wbits = -zlib.MAX_WBITS
            self._dec = zlib.decompressobj(self._wbits)
            self._eof = False
            return self.absorb(data, kept, cap)

    def _absorb(self, data: bytes, kept: bytearray, cap: int) -> bool:
        pending = data
        staged = bytearray()
        while pending:
            if self._eof or self._dec.eof:
                self._release()
                return False
            room = cap - (len(kept) + len(staged))
            if room < 0:
                return False
            bite, pending = pending[:_DECODER_BITE], pending[_DECODER_BITE:]
            piece = self._dec.decompress(bite, room + 1)
            tail = self._dec.unconsumed_tail
            if len(piece) > room:
                return False
            if self._dec.unused_data or self._dec.eof:
                if self._dec.unused_data or tail or pending:
                    self._release()
                    return False
                self._eof = True
                staged += piece
                break
            staged += piece
            pending = tail + pending
            if not piece and tail == bite:
                return False
        kept += staged
        self._raw_fallback = False
        return True

    def finish(self, kept: bytearray, cap: int) -> bool:
        if not self._dec.eof:
            return False
        try:
            tail = self._dec.flush()
        except zlib.error:
            return False
        if self._dec.unused_data or len(kept) + len(tail) > cap:
            return False
        if tail:
            kept += tail
        return True


def _header_map(headers, content_type=None) -> dict:
    if content_type is None and headers is not None:
        try:
            content_type = headers.get("content-type")
        except Exception:
            content_type = None
    return {"content-type": content_type} if content_type else {}


async def _materialize_capped(response, cap: int):
    """Read a streamed upstream body up to cap decoded bytes. Stop at the
    first chunk that would pass it, and do not keep any of the body when it
    does not fit. gzip and deflate are decoded within that cap; any other
    content-encoding is refused before its body is kept, so compressed bytes
    are never relayed as plain JSON. A declared Content-Length over the cap
    is not read at all. A response whose body was already read is capped on
    those bytes instead of being streamed a second time."""
    if getattr(response, "is_stream_consumed", False):
        content = bytes(getattr(response, "content", b"") or b"")
        if len(content) > cap:
            return _TooBig(response.status_code, _header_map(response.headers))
        return _HeldAnswer(response.status_code, _header_map(response.headers), content)
    kind = _decode_kind(_encoding_names(getattr(response, "headers", None)))
    if kind is None:
        with contextlib.suppress(Exception):
            await response.aclose()
        return _TooBig(response.status_code, _header_map(response.headers),
                       why="encoding")
    declared = None
    try:
        declared = response.headers.get("content-length")
    except Exception:
        declared = None
    if declared is not None:
        try:
            over = int(declared) > cap
        except ValueError:
            over = True
        if over:
            with contextlib.suppress(Exception):
                await response.aclose()
            return _TooBig(response.status_code, _header_map(response.headers))
    kept = bytearray()
    decoder = None if kind == "raw" else _BoundedDecoder(kind)
    try:
        async for chunk in response.aiter_raw():
            if not chunk:
                continue
            if decoder is None:
                if len(kept) + len(chunk) > cap:
                    with contextlib.suppress(Exception):
                        await response.aclose()
                    return _TooBig(response.status_code, _header_map(response.headers))
                kept += chunk
            elif not decoder.absorb(chunk, kept, cap):
                with contextlib.suppress(Exception):
                    await response.aclose()
                return _TooBig(response.status_code, _header_map(response.headers))
        if decoder is not None and not decoder.finish(kept, cap):
            with contextlib.suppress(Exception):
                await response.aclose()
            return _TooBig(response.status_code, _header_map(response.headers))
    except Exception:
        with contextlib.suppress(Exception):
            await response.aclose()
        raise
    ctype = None
    try:
        ctype = response.headers.get("content-type")
    except Exception:
        ctype = None
    with contextlib.suppress(Exception):
        await response.aclose()
    return _HeldAnswer(response.status_code, _header_map(None, ctype), bytes(kept))


async def _exchange(client, method: str, url: str, *, content=None, headers=None):
    """One non-streaming upstream call. Streams the body and stops at the cap."""
    raw = await client.send(
        client.build_request(method, url, content=content, headers=headers),
        stream=True)
    return await _materialize_capped(raw, _RESPONSE_CAP)


def _oversize_answer(status, who: str, why: str = "size") -> JSONResponse:
    """502, fixed text + ref. The upstream body is not in the answer or the log."""
    event = ("upstream encoding not accepted -> 502" if why == "encoding"
             else "upstream answer too large -> 502")
    ref = _upstream_error(event, who, status=status)
    return JSONResponse(status_code=502, content=_upstream_error_body(502, ref))


def _rebuilt_error_frame(obj, ref: str, *, as_event: bool, eol: bytes) -> bytes:
    """What the client gets in place of a recognized error: a frame built from
    _permitted_error() alone — no comment, id, retry or other line of the
    original. An `event: error` frame stays one; a data frame stays a data
    frame."""
    data = json.dumps(_permitted_error(obj, ref)).encode("utf-8")
    head = (b"event: error" + eol) if as_event else b""
    return head + b"data: " + data + eol + eol


class _ErrorFrameFilter:
    """Reads an established (2xx) SSE stream incrementally and relays it frame
    by frame — its CONTRACT (what it guarantees and what it does not) is in
    the module docstring. Mechanics: feed() cuts a frame at its blank line,
    across chunk boundaries and for every SSE line ending, holding a trailing
    CR until the next byte says whether it begins a CRLF; _handle() classifies
    one complete frame; close() ends the stream — complete frames first, then
    an unterminated remainder, which is never relayed.

    `observer` (OCT-02 post-landing, finding 2: the Hands receipt's
    _StreamWatch) is told what each ORIGINAL frame was, from this same split
    and classification, before anything is rewritten: event(obj) for an
    ordinary JSON-object frame; error(run_id) — content-free, the run id only
    in Letta's form — for every frame recognized as an error, and for an
    unterminated remainder at close()."""

    def __init__(self, who: str, observer=None, cap: int | None = None) -> None:
        self._who = who
        self._observer = observer
        self._cap = _RESPONSE_CAP if cap is None else cap
        self._buf = bytearray()
        self._scan = 0
        self._skipping = False
        self._skip_tail = b""
        self.overflowed = False

    def _saw_error(self, obj) -> None:
        if self._observer is not None:
            self._observer.error(_letta_run_id(obj))

    def _handle(self, frame: bytes) -> bytes:
        """One COMPLETE frame, classified by what it says — its fields, and its
        joined data DECODED as JSON (OCT-04 review round 5: no byte-pattern
        shortcut, so an escaped spelling is the same discriminator). Relayed
        as it stands: a frame with no data (a keep-alive comment), the exact
        [DONE] sentinel, or a JSON object that is not one of Letta's error
        shapes. Replaced: an `event: error` frame; a data frame whose object
        is an error_message (Letta's LettaErrorMessage) or carries a top-level
        "error" (Letta's other stream error chunks); and a data frame that is
        not a JSON object at all, whose text cannot be classified."""
        fields = _sse_fields(frame)
        eol = _frame_eol(frame)
        data = [value for name, value, _line in fields if name == b"data"]
        joined = b"\n".join(data) if data else None
        obj = None
        if joined is not None and joined != b"[DONE]":
            try:
                obj = json.loads(joined.decode("utf-8"))
            except Exception:
                obj = None
        if any(name == b"event" and value == b"error"
               for name, value, _line in fields):
            self._saw_error(obj)        # whatever its JSON says: never a stop
            ref = _upstream_error("upstream error frame", self._who, raw=frame)
            return _rebuilt_error_frame(obj, ref, as_event=True, eol=eol)
        if joined is None or joined == b"[DONE]":
            return frame
        if not isinstance(obj, dict):
            self._saw_error(None)
            ref = _upstream_error("upstream frame not a JSON object", self._who,
                                  raw=frame)
            return _rebuilt_error_frame(None, ref, as_event=True, eol=eol)
        if obj.get("message_type") == "error_message":
            self._saw_error(obj)
            ref = _upstream_error("upstream error_message frame", self._who,
                                  raw=frame)
            return _rebuilt_error_frame(obj, ref, as_event=False, eol=eol)
        if "error" in obj:
            self._saw_error(obj)
            ref = _upstream_error("upstream error object frame", self._who,
                                  raw=frame)
            return _rebuilt_error_frame(obj, ref, as_event=True, eol=eol)
        if self._observer is not None:
            self._observer.event(obj)
        return frame

    def _drain_complete(self) -> list:
        out = []
        while self._buf:
            area = self._buf[:-1] if self._buf.endswith(b"\r") else self._buf
            m = _SSE_BOUNDARY.search(area, max(0, self._scan - 3))
            if m is None:
                self._scan = len(area)
                break
            frame = bytes(self._buf[:m.end()])
            del self._buf[:m.end()]
            self._scan = 0
            out.append(self._handle(frame))
        return out

    def _begin_overflow(self) -> None:
        self._skip_tail = bytes(self._buf[-3:])
        self._buf = bytearray()
        self._scan = 0
        self._skipping = True
        if not self.overflowed:
            self.overflowed = True
            self._saw_error(None)

    def _skip_rest(self, data: bytes) -> bytes:
        window = self._skip_tail + data
        if not window:
            return b""
        m = _SSE_BOUNDARY.search(window)
        if m is None:
            self._skip_tail = window[-3:]
            return b""
        self._skip_tail = b""
        self._skipping = False
        return window[m.end():]

    def feed(self, chunk: bytes) -> bytes:
        """The bytes to relay now (complete frames only). A partial frame is
        held only up to the cap; past that it is discarded through its blank
        line and not parsed. Frames completed after that discard in this same
        chunk are observed, and are not part of the return."""
        out = []
        cut = None
        pending = chunk
        while True:
            if self._skipping:
                pending = self._skip_rest(pending)
                if self._skipping or not pending:
                    return b"".join(out if cut is None else out[:cut])
                continue
            if pending:
                room = self._cap - len(self._buf)
                if room <= 0:
                    if cut is None:
                        cut = len(out)
                    self._begin_overflow()
                    continue
            if pending:
                take, pending = pending[:room], pending[room:]
                self._buf += take
            out.extend(self._drain_complete())
            if pending and len(self._buf) >= self._cap:
                if cut is None:
                    cut = len(out)
                self._begin_overflow()
                continue
            if not pending:
                return b"".join(out if cut is None else out[:cut])

    def close(self) -> bytes:
        """At the end of the stream — a clean EOF or an upstream failure: first
        the COMPLETE frames still buffered (a trailing CR now ends a line, as
        no byte can follow it), each handled as above; then the unterminated
        remainder, which is NEVER relayed (OCT-04 review round 5: a frame cut
        off by a disconnect can hold an error's private text, and an
        incomplete frame does not parse). When it holds anything but line
        endings, a content-free error frame + ref takes its place; its bytes
        go only to the opt-in raw line. A frame already discarded for size
        is not parsed here and is not logged."""
        if self._skipping:
            self._buf = bytearray()
            self._skip_tail = b""
            self._skipping = False
            self._scan = 0
            return b""
        out = []
        buf = bytes(self._buf)
        self._buf = bytearray()
        self._scan = 0
        while True:
            m = _SSE_BOUNDARY.search(buf)
            if m is None:
                break
            frame, buf = buf[:m.end()], buf[m.end():]
            out.append(self._handle(frame))
        if buf.strip(b"\r\n"):
            self._saw_error(None)       # never parsed: never stop evidence
            ref = _upstream_error("upstream stream ended mid-frame", self._who,
                                  raw=buf)
            out.append(_rebuilt_error_frame(None, ref, as_event=True,
                                            eol=_frame_eol(buf)))
        return b"".join(out)


class _Relay:
    """Where the stream owner's drained bytes go: an established 2xx stream
    through _ErrorFrameFilter into the relay queue; an upstream ERROR answer
    into a bounded capture for the opt-in raw line — never the queue (the
    handler answers that status with fixed text and the ref instead). Only
    the filter's frames reach `observer` — never an error answer's body."""

    def __init__(self, queue: asyncio.Queue, *, ok: bool, who: str,
                 ref: str | None = None, observer=None, delivery=None) -> None:
        self._queue = queue
        self._ok = ok
        self._ref = ref
        self._delivery = delivery
        cap = delivery.cap if delivery is not None else _RESPONSE_CAP
        self._filter = (_ErrorFrameFilter(who, observer=observer, cap=cap)
                        if ok else None)
        self._captured = bytearray()
        self._overflow_ended = False

    def _enqueue(self, payload: bytes) -> None:
        if not payload:
            return
        if self._delivery is not None:
            self._delivery.admit(payload)
        else:
            self._queue.put_nowait(payload)

    def _end_overflow(self) -> None:
        if self._overflow_ended:
            return
        self._overflow_ended = True
        delivery = self._delivery
        if delivery is None:
            self._enqueue(_delivery_end_frame(_policy_refusal(
                "Hands stream delivery ended: one frame over the cap",
                self._filter._who if self._filter is not None else "-")))
            return
        already = delivery.ended or delivery.gone or delivery._signaled
        delivery.ended = True
        if not already:
            delivery._signal_end(
                "Hands stream delivery ended: one frame over the cap")

    def put(self, chunk: bytes) -> None:
        if self._filter is not None:
            was_over = self._filter.overflowed
            out = self._filter.feed(chunk)
            if out and not was_over:
                self._enqueue(out)
            if self._filter.overflowed:
                self._end_overflow()
        elif len(self._captured) < _RAW_CAPTURE_MAX:
            self._captured += chunk[:_RAW_CAPTURE_MAX - len(self._captured)]

    def close(self) -> None:
        if self._filter is not None:
            tail = self._filter.close()
            if tail:
                self._enqueue(tail)
        elif self._ref is not None:
            _upstream_raw(self._ref, bytes(self._captured))


# ── OCT-02: evidence for the Hands turn's durable receipt ────────────────────
_RUN_ID_OK = re.compile(r"[A-Za-z0-9._-]{1,200}")


class _StreamWatch:
    """The Hands turn's receipt evidence: the run's id and the run's own stop,
    each from a parsed event's OWN fields — never from bytes that merely
    contain them (a tool return or an assistant message quoting the protocol
    is not this stream's stop: OCT-02 r3, Grok G1).

    It has no splitter of its own (OCT-02 post-landing, finding 2): it is the
    observer of the relay's _ErrorFrameFilter, so the receipt and the client
    share ONE frame split — every SSE line ending, any chunk boundary, the
    same end-of-stream rule — and ONE classification, read from each ORIGINAL
    frame before it is rewritten. An `event: error` frame, an error object,
    a frame that is not a JSON object, or an unterminated remainder is an
    error, never a stop, whatever its JSON says. Nothing is held but these
    values; an error answer's body never reaches it (that relay has no
    filter).

    `receipt`, once the owner sets it, is handed each stop's VALUE
    (saw_stop) and each error (saw_error, content-free) as the frame is
    classified — the same receipt methods the SDK doors reach through saw(),
    so one classification decides every door (post-landing, finding 1)."""

    def __init__(self) -> None:
        self.run_id: str | None = None
        self.stop_seen = False
        self.error_seen = False
        self.bytes_seen = False
        self.receipt = None
        self._unrecorded = False

    def event(self, obj: dict) -> None:
        """An ordinary frame's decoded object (the filter's own parse)."""
        if obj.get("message_type") == "stop_reason":
            self.stop_seen = True
            if self.receipt is not None:
                self.receipt.saw_stop(obj.get("stop_reason"))
        self._take_run_id(obj.get("run_id"))

    def error(self, run_id: str | None = None) -> None:
        """A frame recognized as an error — content-free: the fact, plus the
        run id only in Letta's own form."""
        self.error_seen = True
        if self.receipt is not None:
            self.receipt.saw_error()
        self._take_run_id(run_id)

    def _take_run_id(self, run_id) -> None:
        if (self.run_id is None and isinstance(run_id, str)
                and _RUN_ID_OK.fullmatch(run_id)):
            self.run_id = run_id
            self._unrecorded = True

    def new_run_id(self) -> str | None:
        """The run id exactly once, the first time it is asked for after the
        frame that carried it."""
        if not self._unrecorded:
            return None
        self._unrecorded = False
        return self.run_id


def _turn_text(body: bytes) -> str:
    """The user text a Hands turn sends (its last user message) — hashed into
    the receipt as the turn's identity, never stored or logged."""
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return ""
    texts = []
    for m in (payload.get("messages") if isinstance(payload, dict) else None) or []:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.append("".join(p.get("text", "") for p in content
                                 if isinstance(p, dict)
                                 and isinstance(p.get("text"), str)))
    return texts[-1] if texts else ""


def create_letta_proxy_router(
    get_lock,
    strip_reminders,
    upstream_base_url: str,
    upstream_password: str,
    allowed_agent_ids: set | None = None,
    lease=None,
    agent_for_token=None,
    turn_taken=None,
    turn_outcome=None,
) -> APIRouter:
    """Build the Letta-compatible coordinator router.

    Args:
      get_lock:           callable(agent_id) -> asyncio.Lock (server.py's
                          _get_lock; shared so the proxy and /api/converse
                          serialize on the same per-agent lock).
      strip_reminders:    callable(str) -> str (server.py's
                          strip_system_reminders).
      upstream_base_url:  real Letta server base, e.g. http://127.0.0.1:8283.
      upstream_password:  LETTA_SERVER_PASSWORD value, injected as Bearer. ALSO
                          the permanent Steward-override credential (SEC-001): a
                          caller presenting it as its own Bearer is treated as the
                          Steward and allowed regardless of run scope. The Hands
                          cage provably lacks it (per-run token only; see §15).
      allowed_agent_ids:  optional STATIC allow-set (default None = none). NO
                          longer an "open" switch — SEC-001 made the proxy
                          scoped-by-default.
      lease:              optional cross-process turn-lease bundle (a namespace
                          with resolve_being(agent_id)->name|None, set_floor(name),
                          lease_busy(name)->bool, turn_lease(name,holder,*,blocking)
                          ctx-mgr, and LeaseBusy exc). None => no lease/floor
                          (unchanged behavior). Injected so the proxy stays
                          import-clean (it never imports orchestra_common).
                          Optional `receipts(name, *, kind, conversation_target,
                          dispatch_text)` (OCT-02) returns the durable dispatch
                          receipt a Hands turn keeps (turn_store.ProducerReceipt);
                          absent => no receipt (unit constructions).
      agent_for_token:    optional callable(token)->agent_id|None (SEC-001): the
                          CALLER-AND-TARGET scope. Each Hands run gets a unique
                          Bearer token bound to exactly ONE agent_id; a request is
                          permitted only when its Bearer resolves to the SAME agent
                          the route targets. So run A (token->agent_A) can never
                          reach agent_B even while B has its own active run. None =>
                          no per-run scope (deny unless static-allowed or Steward).
      turn_taken:         optional callable(token) (N7, 2026-10-09): called once
                          each time Letta ACCEPTS a run-scoped caller's turn (a 2xx
                          answer: the stream opens), with that run's own token —
                          how the launcher knows a run that ended took a turn at
                          all. Never called for a turn that was refused, answered
                          with an error or never sent, nor for the Steward override
                          or a static allow-set caller. An exception it raises is
                          swallowed: the count never breaks a turn.
      turn_outcome:       optional callable(token, outcome): pending at owner
                          admission; settled when headers prove acceptance or
                          refusal (or no connection); unknown otherwise. Separate
                          accounting survives token revocation, never authorizes
                          requests, and never changes receipt/lease settlement.
    """
    router = APIRouter()
    base = upstream_base_url.rstrip("/")

    # cid -> agent_id, populated on conversation-create and on demand.
    # Single asyncio loop: a get/set is atomic between awaits.
    # BOUNDED (closure audit 2026-10-09, S11 / "CID cache bound"): it used to
    # keep one entry per conversation for the life of the process. Now at most
    # _CID_CACHE_MAX entries, the least recently USED first out. 256 is far
    # more than the door needs at once — a Hands run stays on one
    # conversation and a being has at most one live run — and a miss costs
    # one loopback read (resolve_agent_id asks Letta again and remembers it).
    # An entry is a remembered FACT (which agent a conversation belongs to),
    # never a grant: every request still passes agent_allowed() with the
    # agent it resolves to, so dropping an entry cannot widen what a caller
    # reaches — a caged run is refused another being's conversation before
    # eviction and after re-resolution alike (probe_sec001, C04-C06).
    _CID_CACHE_MAX = 256

    class _CidCache:
        """The two operations the door uses: .get(cid) and [cid] = agent_id."""

        def __init__(self) -> None:
            self._entries: dict[str, str] = {}      # least recently used first

        def get(self, cid: str) -> str | None:
            agent_id = self._entries.pop(cid, None)
            if agent_id is not None:
                self._entries[cid] = agent_id       # used: now the newest
            return agent_id

        def __setitem__(self, cid: str, agent_id: str) -> None:
            self._entries.pop(cid, None)
            self._entries[cid] = agent_id
            while len(self._entries) > _CID_CACHE_MAX:
                del self._entries[next(iter(self._entries))]

    cid_to_agent = _CidCache()
    # H4: startup refresh is a no-op answer from the client's prior scrubbed
    # read, not a reason to send any PATCH or refusal-related upstream byte.
    # One row per live run token, at most 32; no unsanitized row is retained.
    # H4R2 (GLM F6): the slot is (bearer, agent), so a caller that may see more
    # than one agent cannot have one agent's row overwrite another's.
    refresh_rows: dict[tuple[str, str], bytes] = {}
    def remember_refresh_row(request, clean, agent_id):
        bearer = _bearer(request)
        if bearer and len(clean) <= 2 * 1024 * 1024:
            refresh_rows.pop((bearer, agent_id), None)
            refresh_rows[(bearer, agent_id)] = clean
            while len(refresh_rows) > 32:
                del refresh_rows[next(iter(refresh_rows))]


    # Strong refs to in-flight stream-OWNER tasks (deep-scan BUG-01 / the FIXW1
    # `_turn_owner_tasks` idiom): a bare create_task result can be garbage-
    # collected mid-run, orphaning the owner's lock/lease ownership.
    # add_done_callback discards each on completion.
    _owner_tasks: set = set()

    # ── helpers ─────────────────────────────────────────────────────
    def _bearer(request: Request) -> str:
        """The incoming Authorization Bearer token, or '' if absent/malformed.
        This is the caller's OWN credential (the cage's per-run token, or the
        Steward's real password) — read BEFORE fwd_headers swaps it upstream."""
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return ""
        return auth[7:].strip()

    def _steward_request(request: Request) -> bool:
        """Permanent Steward override (SEC-001 / Charter §3 single-Steward home):
        the operator can always reach the proxy for debugging/recovery, regardless
        of run scope. A request is the Steward's iff its incoming Bearer equals the
        REAL upstream password. The Hands cage CANNOT forge this — it gets only a
        per-run token (and runs --clearenv, proxy-only netns); the real
        LETTA_SERVER_PASSWORD never enters the cage (hands_cage.py §15). Constant-
        time compare; loopback-only server."""
        if not upstream_password:
            return False
        tok = _bearer(request)
        if not tok:
            return False
        try:
            return hmac.compare_digest(
                tok.encode("utf-8"), upstream_password.encode("utf-8"))
        except (TypeError, UnicodeError):
            return False

    async def _capped_body(request: Request, cap: int) -> bytes | None:
        """The request body, read with a ceiling. A Steward request is read as
        before (the operator can always reach the proxy). For anything else
        (a run token, or no valid credential at all) nothing past `cap` bytes
        is ever kept: a declared Content-Length over the cap is refused before
        the body is read, and a body with no honest length (chunked) is counted
        as it arrives and reading stops at the first chunk that crosses the
        cap. None means 'too big' and the caller answers 413."""
        if _steward_request(request):
            return await request.body()
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > cap:
                    return None
            except ValueError:
                return None
        kept, total = [], 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > cap:
                return None
            kept.append(chunk)
        return b"".join(kept)

    # H4R2 (GLM F4): conversations a run token may create. The client makes
    # ONE per run (--new); a loop of creates would only grow Letta's storage.
    # Turns are not counted: a run lasts at most its 300 s wall time, one turn
    # at a time under the agent's lock, and a count would be a guess that could
    # cut a real run in the middle of a task.
    creates_by_token: dict[str, int] = {}

    def _create_allowed(request: Request) -> bool:
        bearer = _bearer(request)
        count = creates_by_token.pop(bearer, 0) + 1
        creates_by_token[bearer] = count
        while len(creates_by_token) > 256:
            del creates_by_token[next(iter(creates_by_token))]
        return count <= _MAX_CREATES_PER_TOKEN

    def _too_big(who: str) -> JSONResponse:
        ref = _policy_refusal("REFUSE Hands request too large -> 413", who)
        return JSONResponse(status_code=413, content={
            "detail": f"letta_proxy: this request is bigger than a Hands run "
                      f"may send (ref: {ref})"})

    # H4R4 (Codex confirm 4, H1): ONE body-carrying request at a time per run
    # token. The real client is serial (a PATCH, then a conversation create,
    # then one turn after another, each awaited), so a second request arriving
    # while the first is still in flight is not the client's. It is refused 429
    # at once, BEFORE any of its body is read, so a command that opens many
    # requests cannot make the Hearth hold many large bodies at the same time.
    # The Steward is never counted. The map holds only requests in flight (a
    # place is released on every ending), is keyed by the run token (every
    # credential that is not a live run token shares one key), and is also
    # capped, so it cannot grow.
    _ADMISSION_MAX = 256
    in_flight: set[str] = set()

    class _Admission:
        """One admitted request's place. release() is safe to call twice."""
        __slots__ = ("key", "handed")

        def __init__(self, key: str | None) -> None:
            self.key = key          # None: the Steward, not counted
            self.handed = False     # True: the turn's owner task releases it

        def release(self) -> None:
            key, self.key = self.key, None
            if key is not None:
                in_flight.discard(key)

    def _admit(request: Request) -> "_Admission | None":
        if _steward_request(request):
            return _Admission(None)
        key = ""
        bearer = _bearer(request)
        if bearer and agent_for_token is not None:
            try:
                if agent_for_token(bearer) is not None:
                    key = bearer
            except Exception:
                key = ""
        # A place taken under a token stays that token's until its owner ends,
        # even if the run's token is withdrawn meanwhile (Codex final check F1):
        # a withdrawn token must not slip into the shared anonymous place.
        if (bearer and bearer in in_flight) or key in in_flight \
                or len(in_flight) >= _ADMISSION_MAX:
            return None
        in_flight.add(key)
        return _Admission(key)

    # PM, H4R4: the real client can send its next request (a tool result) the
    # moment it sees the turn's last frame, a few milliseconds before the
    # turn's owner has given its place back. So ONE follower per token may
    # wait a short while for the place; it waits with its body UNREAD, so the
    # Hearth still never holds two bodies for one run. Anyone arriving while a
    # follower is already waiting is refused at once.
    waiting: set[str] = set()

    async def _admit_soon(request: Request) -> "_Admission | None":
        bearer = _bearer(request) or ""
        if bearer and bearer in waiting and not _steward_request(request):
            return None     # the follower's turn is kept for the follower (F2)
        slot = _admit(request)
        if slot is not None or len(in_flight) >= _ADMISSION_MAX:
            return slot
        if not bearer or bearer not in in_flight:
            return None
        waiting.add(bearer)
        try:
            clock = asyncio.get_running_loop().time
            deadline = clock() + _ADMISSION_WAIT_S
            while clock() < deadline:
                await asyncio.sleep(0.02)
                slot = _admit(request)
                if slot is not None:
                    if slot.key != bearer:      # the token was withdrawn while waiting
                        slot.release()
                        return None
                    return slot
            return None
        finally:
            waiting.discard(bearer)

    def _one_at_a_time(who: str) -> JSONResponse:
        ref = _policy_refusal("REFUSE Hands request while another is in "
                              "flight -> 429", who)
        return JSONResponse(status_code=429, content={
            "detail": f"letta_proxy: a Hands run may send one request at a "
                      f"time (ref: {ref})"})

    def agent_allowed(agent_id: str | None, request: Request) -> bool:
        # (1) permanent Steward override — always reachable (SEC-001 req. 2).
        if _steward_request(request):
            return True
        if not agent_id:
            return False
        # (2) optional STATIC allow-set (default None = none).
        if allowed_agent_ids is not None and agent_id in allowed_agent_ids:
            return True
        # (3) per-run token (SEC-001 req. 1): CALLER-AND-TARGET bound. The caller's
        # Bearer resolves to the ONE agent_id its Hands run may reach; allow only
        # when that equals the route's target agent. No active-target shortcut —
        # this is why run A can't reach agent_B even when B is also active.
        if agent_for_token is not None:
            tok = _bearer(request)
            if tok:
                bound = agent_for_token(tok)
                if bound is not None and bound == agent_id:
                    return True
        return False

    def _scoped_agent_ids(request: Request) -> list[str]:
        """P2-S2 (K18): the agents a caller that is NOT the Steward may see on
        the list route — exactly the ones agent_allowed() admits for it: the
        one agent its per-run token is bound to, then any static allow-set
        member, in that fixed order. Empty for a caller with no run scope."""
        out: list[str] = []
        if agent_for_token is not None:
            tok = _bearer(request)
            if tok:
                bound = agent_for_token(tok)
                if bound:
                    out.append(bound)
        if allowed_agent_ids:
            out.extend(sorted(a for a in allowed_agent_ids if a and a not in out))
        return out

    def _note_turn_taken(tok: str) -> None:
        """N7: tell the launcher that Letta accepted a turn for the RUN this
        caller's token belonged to at admission (turn_taken). Only a run counts —
        never the Steward override or a static allow-set caller — and the
        token goes nowhere but that callback. Never raises."""
        if turn_taken is None:
            return
        try:
            if tok:
                turn_taken(tok)
        except Exception:
            pass

    def _note_turn_outcome(tok: str, outcome: str) -> None:
        if tok and turn_outcome is not None:
            with contextlib.suppress(Exception):
                turn_outcome(tok, outcome)

    async def _agent_log(agent_id) -> str:
        """Log-safe label for an agent_id (PRIV-002 / AGENTS.md §2.1): the being
        NAME when the injected reverse map resolves it (a public identifier),
        else a redacted token — NEVER the raw agent_id. Non-blocking (the
        filesystem-scanning resolver is offloaded, matching this module's
        to_thread discipline) and never raises."""
        if lease is not None and agent_id:
            try:
                name = await asyncio.to_thread(lease.resolve_being, agent_id)
                if name:
                    return f"being={name}"
            except Exception:
                pass
        return f"agent={_redact(agent_id)}"

    def fwd_headers(request: Request) -> dict[str, str]:
        """Copy client headers minus hop-by-hop, inject upstream auth.

        Never logs or echoes the password.
        """
        out = {k: v for k, v in request.headers.items()
               if k.lower() not in _HOP}
        out["Authorization"] = f"Bearer {upstream_password}"
        return out

    def upstream_url(request: Request) -> str:
        url = base + request.url.path
        if request.url.query:
            url = f"{url}?{request.url.query}"
        return url

    def passthrough(r: httpx.Response, request: Request) -> Response:
        """Relay an upstream answer. A 2xx goes through unchanged — the caged
        client's own data. Anything else is an upstream ERROR whose body can
        carry a provider message, a passage or a credential (OCT-04 review
        round 4): the status stays, the body becomes fixed text + a ref, and
        the log gets one bounded line; the upstream body only on the opt-in
        raw line. An answer over the response cap is 502, fixed text + ref,
        and the body was not kept."""
        if getattr(r, "too_big", False):
            return _oversize_answer(r.status_code, _route_label(request),
                                     getattr(r, "why", "size"))
        if 200 <= r.status_code < 300:
            return Response(
                content=r.content,
                status_code=r.status_code,
                media_type=r.headers.get("content-type"),
            )
        ref = _upstream_error("upstream error answer", _route_label(request),
                              status=r.status_code,
                              raw=r.content[:_RAW_CAPTURE_MAX])
        if r.status_code == 304:                    # a body is not allowed
            return Response(status_code=304)
        return JSONResponse(status_code=r.status_code,
                            content=_upstream_error_body(r.status_code, ref))

    def block_405(request: Request) -> JSONResponse:
        logger.warning("BLOCK %s %s -> 405 (not forwarded)",
                       request.method, _safe_path(request.url.path))
        return JSONResponse(
            status_code=405,
            content={"detail": "letta_proxy: method/path/agent not in allow-list"},
        )

    async def forward_plain(method: str, request: Request,
                            body: bytes | None = None):
        async with httpx.AsyncClient(timeout=_PLAIN_TIMEOUT) as c:
            return await _exchange(c, method, upstream_url(request),
                                   content=body, headers=fwd_headers(request))

    async def try_acquire(agent_id: str):
        """Bounded acquire of the SHARED per-agent lock (same object as
        /api/converse — no double-lock). Returns the lock on success, or None
        if the wait exceeds _LOCK_ACQUIRE_TIMEOUT so the caller can return a
        clean 409 instead of hanging. On timeout asyncio cancels the pending
        acquire, so the lock is not held and the next waiter is unaffected."""
        lock = get_lock(agent_id)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=_LOCK_ACQUIRE_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning("letta_proxy: lock acquire timed out after %.0fs "
                           "(%s) -> 409", _LOCK_ACQUIRE_TIMEOUT,
                           await _agent_log(agent_id))
            return None
        return lock

    def lock_busy() -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={"detail": "letta_proxy: agent busy (lock acquire timed out)"},
        )

    def lease_busy_resp() -> JSONResponse:
        # Same 409 shape as lock_busy() — the cross-process turn lease is held by
        # another surface (typically this being's autonomous day).
        return JSONResponse(
            status_code=409,
            content={"detail": "letta_proxy: agent busy (autonomous day holds "
                               "the turn lease)"},
        )

    def lease_unprovable_resp() -> JSONResponse:
        # HR-002: sanitized, retryable, and DISTINCT from the pinned 409s —
        # nothing was forwarded upstream.
        return JSONResponse(
            status_code=503,
            content={"detail": "letta_proxy: cannot verify the agent is free "
                               "(turn-coordination check failed) — nothing "
                               "was sent; try again in a moment"},
        )

    async def enter_lease(agent_id: str, out: dict | None = None):
        """Runs AFTER the in-process lock is held. Resolve agent_id -> being name,
        refresh the Steward floor (best-effort) so the autonomous day yields to live
        Hands presence, then take the cross-process per-being lease NON-BLOCKING.
        Returns (lease_cm | None, busy: bool). Posture [HR-002]: a PROVEN
        no-match name -> (None, False), proceed without the lease (no being
        manifest means no Orchestra day/Session can hold it — the recorded
        orphan carve-out). A resolver ERROR, or any non-LeaseBusy fault
        probing/entering the lease for a RESOLVED name, raises LeaseUnprovable
        — the callers refuse BEFORE any upstream dispatch (AGENTS §2.5 is a
        hard invariant; the old fail-open here dispatched leaseless on exactly
        the shapes where a day could be mid-turn). The floor is set BEFORE the
        busy check so the day yields even on a 409 — but a floor failure does
        NOT skip the lease (the lease is the guarantee; the floor is a hint).
        Blocking I/O (resolve/floor/probe) is offloaded; the flock enter is
        LOCK_NB (fast)."""
        if lease is None:
            return None, False
        try:
            name = await asyncio.to_thread(lease.resolve_being, agent_id)
        except Exception:
            logger.warning("letta_proxy: name resolve FAILED -> refusing "
                           "dispatch (lease unprovable)")
            raise LeaseUnprovable("name resolve failed")
        if not name:
            return None, False
        if out is not None:
            out["name"] = name        # the turn owner keys its receipt on it
        # Floor: best-effort yield hint. A failure here must NOT skip the lease.
        try:
            await asyncio.to_thread(lease.set_floor, name)       # presence beats solitude
        except Exception:
            logger.warning("letta_proxy: set_floor failed; proceeding to lease without floor")
        # Lease: the hard Letta-safety guarantee (non-destructive probe, then LOCK_NB enter).
        try:
            if await asyncio.to_thread(lease.lease_busy, name):
                return None, True
            cm = lease.turn_lease(name, "hands", blocking=False)
            cm.__enter__()                                       # LOCK_NB; LeaseBusy on race
            return cm, False
        except lease.LeaseBusy:
            return None, True
        except Exception:
            logger.warning("letta_proxy: lease enter FAILED for a resolved "
                           "being -> refusing dispatch (lease unprovable)")
            raise LeaseUnprovable("lease enter failed")

    async def _current_tool_ids(agent_id: str) -> set | None:
        """The agent's current tool ids, for the P2-S3 tool_ids check: read the
        way apply_capabilities reads them (GET /v1/agents/{id}/tools with a
        1000 limit) and deduplicated (Letta can repeat a row). None when it
        cannot be read, when a page that full leaves the set unproven, or when
        any row is not a tool with a non-empty string id — so the check fails
        closed. A genuinely empty [] is a valid, empty set. The ids never leave
        this function; only counts are ever logged."""
        try:
            async with httpx.AsyncClient(timeout=_PLAIN_TIMEOUT) as c:
                r = await _exchange(
                    c, "GET",
                    f"{base}/v1/agents/{agent_id}/tools?limit={_TOOLS_PAGE}",
                    headers={"Authorization": f"Bearer {upstream_password}"},
                )
            if getattr(r, "too_big", False) or r.status_code != 200:
                return None
            rows = r.json()
            if not isinstance(rows, list) or len(rows) >= _TOOLS_PAGE:
                return None
            ids: set = set()
            for t in rows:
                tid = t.get("id") if isinstance(t, dict) else None
                if not (isinstance(tid, str) and tid):
                    # Fix round 1 (Codex L3): a row that is not a tool with an
                    # id proves nothing about the current set — never shrink
                    # the set by dropping it; refuse instead.
                    return None
                ids.add(tid)
            return ids
        except Exception:
            return None

    async def _pre_send_image(agent_id: str, fields: dict):
        """(update stamp, fields-already-matched) of the agent, read under the
        lock + lease just before a PATCH is recorded and sent — what the
        reconciler later needs to tell "the write landed" from "something else
        touched the agent". (None, None) when it cannot be read: such a write is
        then never auto-completed (recovery needs a later Letta restart).
        A tool_ids field is a no-op re-send by policy, so it always counts as
        already matched. Values are compared as hashes and never logged."""
        try:
            import turn_store
            # HTTP timeout is per receive; bound the entire exchange/body too.
            async with asyncio.timeout(_PRE_IMAGE_DEADLINE_S):
                async with httpx.AsyncClient(timeout=_PRE_IMAGE_TIMEOUT) as c:
                    r = await _exchange(
                        c, "GET",
                        f"{base}/v1/agents/{agent_id}?include=agent.tools",
                        headers={"Authorization": f"Bearer {upstream_password}"},
                    )
            if getattr(r, "too_big", False) or r.status_code != 200:
                return None, None
            data = r.json()
            stamp = turn_store.stamp_epoch(data.get("updated_at"))
            if stamp is None:
                return None, None
            matched = (_PATCH_ENFORCED_FIELD in fields
                       or turn_store.agent_fields_match(
                           data, {k: turn_store.mutation_field_hash(v)
                                  for k, v in fields.items()}))
            return stamp, matched
        except Exception:
            return None, None

    def _patch_refused(fields, who: str, why: str) -> JSONResponse:
        """P2-S3: the 403 for a PATCH the policy refuses — fixed text naming
        the refused fields (names from the policy's own list only) + a ref;
        one bounded log line under the same ref. Nothing of the PATCH is
        applied."""
        names = ", ".join(sorted(fields))
        ref = _policy_refusal(f"REFUSE PATCH /v1/agents -> 403 fields={names} "
                              f"({why})", who)
        return JSONResponse(status_code=403, content={
            "detail": f"letta_proxy: these fields cannot be changed through "
                      f"the proxy: {names} (ref: {ref})"})

    async def _tool_ids_unchanged(agent_id: str, submitted, who: str) -> str | None:
        """P2-S3 — tool_ids ENFORCED (promoted from the observe-only log): None
        when `submitted` names exactly the tools the agent has now (a no-op
        re-send, which is forwarded); otherwise the reason it is refused. Call
        it under the lock + lease, so no tool change can slip in between this
        read and the forward."""
        if not (isinstance(submitted, list)
                and all(isinstance(t, str) for t in submitted)):
            return "tool_ids is not a list of ids"
        current = await _current_tool_ids(agent_id)
        if current is None:
            return "the current tools could not be read"
        if set(submitted) != current:
            return (f"it would change the tools (submitted={len(set(submitted))} "
                    f"current={len(current)})")
        logger.info("letta_proxy: PATCH tool_ids unchanged (%s) count=%d -> "
                    "forwarded", who, len(current))
        return None

    async def resolve_agent_id(cid: str) -> str | None:
        """cid -> agent_id via cache, falling back to one upstream GET.

        Returns None if the conversation can't be read or carries no
        agent_id (probe6 confirmed the conversation object exposes
        `agent_id`). Never raises.
        """
        cached = cid_to_agent.get(cid)
        if cached is not None:
            return cached
        try:
            async with httpx.AsyncClient(timeout=_PLAIN_TIMEOUT) as c:
                r = await _exchange(
                    c, "GET", f"{base}/v1/conversations/{cid}",
                    headers={"Authorization": f"Bearer {upstream_password}"},
                )
            if getattr(r, "too_big", False) or r.status_code != 200:
                return None
            agent_id = r.json().get("agent_id")
        except Exception:
            logger.warning("letta_proxy: cid->agent resolution failed for cid=%s",
                           _redact(cid))
            return None
        if agent_id:
            cid_to_agent[cid] = agent_id
        return agent_id

    def strip_body(raw: bytes) -> bytes:
        return _strip_reminders_from_body(raw, strip_reminders)

    # ── allow-listed routes (specific first; catch-all is declared LAST) ──

    @router.get("/v1/health")
    async def health(request: Request):
        return passthrough(await forward_plain("GET", request), request)

    @router.get("/v1/models/")
    async def models(request: Request):
        return passthrough(await forward_plain("GET", request), request)

    @router.get("/v1/agents/")
    async def list_agents(request: Request):
        # P2-S2 = K18 (HEARTH_STATE §15: "the first hardening owed before a
        # SECOND resident"). Letta Code calls this with ?limit=1 at startup and
        # only needs it to answer; forwarded unscoped it handed a caged run
        # every agent in the house — names, raw ids, system prompts.
        #   * the Steward override: today's behaviour, the upstream list as is;
        #   * a run-scoped caller: ONLY its own agent(s), each read by id —
        #     another being's row is never even fetched, and a row whose id is
        #     not the one asked for is never relayed;
        #   * anyone else (no bearer, the cage's dummy key, an ended run's
        #     token): 403, fixed text + ref.
        if _steward_request(request):
            return passthrough(await forward_plain("GET", request), request)
        visible = _scoped_agent_ids(request)
        if not visible:
            ref = _policy_refusal("REFUSE GET /v1/agents/ -> 403 (no run scope)",
                                  "caller=unscoped")
            return JSONResponse(status_code=403, content={
                "detail": f"letta_proxy: listing agents needs a run-scoped "
                          f"caller (ref: {ref})"})
        q = request.query_params
        suffix = _row_query(q.multi_items())     # fix round 3: allowed includes only
        rows: list[tuple[str, bytes]] = []
        async with httpx.AsyncClient(timeout=_PLAIN_TIMEOUT) as c:
            for aid in visible:
                r = await _exchange(
                    c, "GET", f"{base}/v1/agents/{aid}{suffix}",
                    headers={"Authorization": f"Bearer {upstream_password}"},
                )
                if getattr(r, "too_big", False):
                    return _oversize_answer(r.status_code, await _agent_log(aid),
                                            getattr(r, "why", "size"))
                if r.status_code == 404:
                    continue                    # its agent is gone: not listed
                if not 200 <= r.status_code < 300:
                    return passthrough(r, request)   # status + fixed text + ref
                try:
                    row = r.json()
                except Exception:
                    row = None
                clean = _relayable_row(row, aid)    # fix round 3: scrubbed
                if clean is not None:
                    rows.append((aid, clean))
                    remember_refresh_row(request, clean, aid)
        page = _scoped_page(rows, q.get("after"), q.get("before"),
                            _list_limit(q.get("limit")))
        logger.info("letta_proxy: GET /v1/agents/ scoped to the caller (%s) "
                    "-> %d row(s)", await _agent_log(visible[0]), len(page))
        return Response(content=b"[" + b",".join(page) + b"]", status_code=200,
                        media_type="application/json")

    async def _row_answer(r, agent_id: str, event: str, request=None) -> Response:
        """A run-scoped 2xx answer that IS the caller's agent row (GET
        /v1/agents/{id}, fix round 3; the PATCH answer, fix round 4) crosses
        only scrubbed (_relayable_row). One that is not the asked-for agent's
        row is never relayed: 502, fixed text + ref, and one bounded line
        under `event` (fixed text) — never the body."""
        if getattr(r, "too_big", False):
            return _oversize_answer(
                r.status_code, await _agent_log(agent_id), getattr(r, "why", "size"))
        try:
            row = r.json()
        except Exception:
            row = None
        clean = _relayable_row(row, agent_id)
        if clean is None:
            ref = _upstream_error(event, await _agent_log(agent_id),
                                  status=r.status_code)
            return JSONResponse(status_code=502,
                                content=_upstream_error_body(502, ref))
        if request is not None:
            remember_refresh_row(request, clean, agent_id)
        return Response(content=clean, status_code=r.status_code,
                        media_type="application/json")

    async def _settings_refresh_set_aside(agent_id: str, parsed: dict,
                                          who: str, bearer: str) -> Response | None:
        """N7 — the PATCH policy's SET ASIDE row, for a run-scoped caller whose
        body has the refresh's shape (_is_settings_refresh). When its `model`
        is the agent's OWN current model, the answer is 200 with the agent's
        most recently read row, scrubbed as its GET is; nothing is forwarded, no lock or
        lease is taken (it is a read), and one bounded WARNING names the
        fields (a fixed vocabulary) and no value. None in every other case —
        another model's handle, a row that cannot be read or is not this
        agent's — and the caller then applies the ordinary policy (403)."""
        clean = refresh_rows.get((bearer, agent_id))
        row = json.loads(clean) if clean is not None else None
        if not (isinstance(row, dict) and row.get("id") == agent_id
                and parsed["model"] in _row_model_handles(row)):
            return None
        clean = _relayable_row(row, agent_id)
        if clean is None:
            return None
        logger.warning("letta_proxy: SET ASIDE PATCH /v1/agents (%s) fields=%s "
                       "— Letta Code's start-up settings refresh for the "
                       "agent's own model: nothing applied, the current row "
                       "answered", who, ", ".join(sorted(parsed)))
        return Response(content=clean, status_code=200,
                        media_type="application/json")

    @router.get("/v1/agents/{agent_id}")
    async def get_agent(agent_id: str, request: Request):
        if not agent_allowed(agent_id, request):
            return JSONResponse(status_code=403,
                                content={"detail": "letta_proxy: agent not coordinated"})
        if _steward_request(request):
            # The Steward override keeps today's behaviour (the list route's
            # Steward branch does the same): the caller's own query, as is.
            return passthrough(await forward_plain("GET", request), request)
        # Fix round 3 (Grok M2): a run-scoped read of its own agent carries only
        # the allowed includes, and its row is scrubbed before it crosses.
        async with httpx.AsyncClient(timeout=_PLAIN_TIMEOUT) as c:
            r = await _exchange(
                c, "GET",
                f"{base}/v1/agents/{agent_id}{_row_query(request.query_params.multi_items())}",
                headers={"Authorization": f"Bearer {upstream_password}"})
        if not 200 <= r.status_code < 300:
            return passthrough(r, request)           # status + fixed text + ref
        return await _row_answer(r, agent_id, "upstream agent row not relayable", request)

    @router.patch("/v1/agents/{agent_id}")
    async def patch_agent(agent_id: str, request: Request):
        if not agent_allowed(agent_id, request):
            return block_405(request)
        slot = await _admit_soon(request)   # H4R4: before any body is read
        if slot is None:
            return _one_at_a_time(await _agent_log(agent_id))
        try:
            return await _patch_agent(agent_id, request)
        finally:
            slot.release()

    async def _patch_agent(agent_id: str, request: Request):
        # Resume sync. 405 on a non-coordinated agent (looks unroutable).
        # P2-S3 FIELD POLICY (the table is in the module docstring): a caged
        # run holds a valid Bearer for its own agent, so this route is where a
        # being could rewrite its own agent outside the gated-mutation pattern
        # (HEARTH_STATE §18). Refused fields answer 403 before any lock and
        # nothing of the PATCH is applied (Letta Code's resume PATCH is exactly
        # {"system": ...} — refused since WS4, STEP-0 capture); tool_ids is
        # forwarded only as a no-op re-send of the current tools, checked under
        # the lock + lease; any other field forwards with one bounded warning.
        if not agent_allowed(agent_id, request):
            return block_405(request)
        who = await _agent_log(agent_id)   # log-safe label (being name / redacted)
        body = await _capped_body(request, _BODY_CAP_SMALL)
        if body is None:
            return _too_big(who)
        try:
            parsed = json.loads(body) if body else {}
        except (ValueError, TypeError):
            parsed = None
        if not isinstance(parsed, dict):
            ref = _policy_refusal("REFUSE PATCH /v1/agents: body is not a JSON "
                                  "object -> 400", who)
            return JSONResponse(status_code=400, content={
                "detail": f"letta_proxy: a PATCH body must be a JSON object "
                          f"(ref: {ref})"})
        # N7 — SET ASIDE (the policy table's row): a caged run's start-up
        # settings refresh for its own model is answered and never applied.
        bearer = _bearer(request)
        if (not _steward_request(request) and bearer and agent_for_token is not None
                and agent_for_token(bearer) == agent_id and _is_settings_refresh(parsed)):
            set_aside = await _settings_refresh_set_aside(agent_id, parsed, who, bearer)
            if set_aside is not None:
                return set_aside

        if not _steward_request(request):
            ref = _policy_refusal("REFUSE Hands settings change -> 403", who)
            return JSONResponse(status_code=403, content={
                "detail": f"Hands cannot change home settings here (ref: {ref})"})

        refused = [k for k in parsed if k in _PATCH_REFUSED]
        if refused:
            return _patch_refused(
                refused, who,
                "/".join(sorted({_PATCH_REFUSED[k] for k in refused})))
        # Captured HERE: the owner below can outlive this request, so it does
        # not read `request` — except through `allowed` (the door's own scope
        # rule, a pure read of the request's headers), so its re-check before
        # the send can never drift from the rule this route was admitted by.
        url, headers = upstream_url(request), fwd_headers(request)

        async def _patch_preflight():
            """The PATCH's own check — run by owned_plain's owner task (just
            below this route) under the lock + lease, BEFORE anything is sent:
            tool_ids must name exactly the tools the being has now."""
            if _PATCH_ENFORCED_FIELD in parsed:
                why = await _tool_ids_unchanged(
                    agent_id, parsed[_PATCH_ENFORCED_FIELD], who)
                if why is not None:
                    return _patch_refused([_PATCH_ENFORCED_FIELD], who, why)
            return None

        def _patch_send():
            """The ONE upstream mutation (called by the owner at dispatch)."""
            others = sorted(k for k in parsed if k != _PATCH_ENFORCED_FIELD)
            if others:
                logger.warning("letta_proxy: PATCH /v1/agents (%s) forwards "
                               "field(s) outside the policy list: %s", who,
                               _field_names(others))
            return send_plain("PATCH", url, headers, body)

        refusal, r = await owned_plain(
            agent_id, who, "PATCH /v1/agents",
            allowed=lambda: agent_allowed(agent_id, request),
            refused=lambda: block_405(request),
            preflight=_patch_preflight, send=_patch_send,
            mutation_kind="patch", mutation_fields=parsed)
        if refusal is not None:
            return refusal
        if _steward_request(request) or not 200 <= r.status_code < 300:
            return passthrough(r, request)   # Steward: as is; error: fixed text + ref
        # Fix round 4 (Codex confirm 3, M1): Letta answers an agent update
        # with the agent row (AgentState) — the same row a run-scoped GET
        # gets only scrubbed — so even a no-op PATCH {} must not hand a caged
        # run the unscrubbed row. The PATCH itself was applied upstream
        # either way; an unrelayable answer says only that.
        return await _row_answer(
            r, agent_id, "upstream PATCH answer not relayable (the PATCH was "
                         "applied upstream)")

    # ── the two plain guarded routes' shared owner (integration review I5) ──
    # Defined here, between its two users (PATCH above, recompile below).

    # owner task -> its job state ({"dispatched": bool}), while it runs: what
    # the shutdown drain below needs to tell a job that was sent from one
    # that was not.
    _plain_jobs: dict = {}
    _plain_drain = {"ran": False}

    async def send_plain(method: str, url: str, headers: dict,
                         body: bytes | None):
        """forward_plain for an OWNED job: the URL and the headers were captured
        in the handler, so the owner never touches `request`. (It repeats
        forward_plain's client setup: a change to that client's options —
        redirects, timeouts, headers — belongs here too.) The body is read
        under the same response cap."""
        async with httpx.AsyncClient(timeout=_PLAIN_TIMEOUT) as c:
            return await _exchange(c, method, url, content=body, headers=headers)

    async def drain_plain_owners() -> None:
        """Graceful shutdown of the Hands door (review of 2026-10-09, finding
        1, the bounded part). uvicorn runs an app's shutdown handlers after it
        has waited for the open requests and BEFORE the loop is torn down, so
        a plain job whose request is still waiting has already been waited
        for through that request. On this door that wait is short: its
        launch sets timeout_graceful_shutdown (server.HANDS_PROXY_DRAIN_SECONDS,
        since 2026-10-12), so a request still open after it is cancelled and
        its job is then one "whose request went away", below. (The main
        server's launch still sets no such limit.) The Hearth has no drain of
        its own for the turn owners; the service manager's stop timeout is
        the outer bound. The Hearth's stop of this door waits for this
        handler in full — connection drain + plain_shutdown_grace() +
        a margin (server._hands_stop_wait) — before it would cancel anything.
        What is left here are jobs whose request went away:

          * not sent yet (queued for the lock, entering the lease, in its
            preflight): ended now — it holds nothing after its release and
            would only have been dropped at its next boundary;
          * already sent: WAITED FOR, not cancelled with the loop — it keeps
            the lock and the lease until Letta answers. The wait is bounded
            by a budget derived from the plain forward's connect + read
            timeouts. A read timeout is an inactivity limit, not a total
            exchange limit: reaching this budget proves neither that the
            exchange ended nor that Letta stopped applying the write. Past
            it the job ends with the process and one warning says its
            outcome is unknown.

        Runs ONCE per shutdown: the installed FastAPI calls an included
        router's shutdown handler twice, and a second wait would double the
        bound (the flag is cleared again at the door's next startup)."""
        if _plain_drain["ran"]:
            return
        _plain_drain["ran"] = True
        for task, job in list(_plain_jobs.items()):
            if not job["dispatched"] and not task.done():
                task.cancel()           # nothing was sent: it releases at once
        sent = [task for task, job in _plain_jobs.items()
                if job["dispatched"] and not task.done()]
        if not sent:
            return
        grace = plain_shutdown_grace()
        logger.info("letta_proxy: shutdown — waiting up to %.0fs for %d plain "
                    "write(s) already sent to Letta", grace, len(sent))
        _answered, late = await asyncio.wait(sent, timeout=grace)
        if late:
            _upstream_error(
                f"shutdown: {len(late)} plain write(s) sent to Letta still "
                f"unanswered after {grace:.0f}s — outcome UNKNOWN (applied, "
                f"still applying, or lost); their lock and lease end with the "
                f"process", "caller=shutdown")

    router.add_event_handler("startup", lambda: _plain_drain.update(ran=False))
    router.add_event_handler("shutdown", drain_plain_owners)

    async def owned_plain(agent_id: str, who: str, what: str, *, allowed,
                          refused, preflight, send, mutation_kind, mutation_fields):
        """The guarded span of a plain route as an OWNED job — the turn door's
        ownership rule (_own_stream), for the two routes that write to an agent
        without a stream. ONE task takes the SHARED per-agent lock, enters the
        cross-process lease, runs the route's `preflight` (its own checks; a
        response refuses), sends the ONE upstream mutation (`await send()`)
        and lets go of both; the request handler only waits for the result.
        Returns (refusal, answer): a response when something refused (nothing
        was sent), else (None, Letta's answer).

        (1) ONE try/finally from the moment the lock is held, with the lease
        entry INSIDE it and ONE await-free release: a cancellation at any
        await in between (the name resolution, the Steward floor, the
        lease-busy probe, the preflight, the send) lets go of whatever was
        taken, exactly once — the lock no longer stays held until the Hearth
        restarts (integration review I5).

        (2) NOT DISPATCHED vs DISPATCHED (review of 2026-10-09, finding 2).
        Until the mutation is handed to the transport, the job is only wanted
        while its request still waits for it AND its caller is still in scope
        (`allowed()` — the door's own rule: for a Hands run, its token must
        still resolve to this agent). Both are asked twice — once the lock is
        ours, and again immediately before the send, with no await between
        that last check and the send. A job that is no longer wanted is
        DROPPED: nothing is sent, however long it sat queued behind the lock
        (a request cancelled while queued, or during the preflight, never
        reaches Letta later; a run that ended meanwhile is answered
        `refused()`, the door's ordinary refusal). Once dispatched, the job
        is never dropped and never cancelled by its request: it keeps the
        lock and the lease until its exchange with Letta ends, and a graceful
        shutdown waits for it (drain_plain_owners, above).

        (3) A durable mutation receipt is committed BEFORE dispatch under the
        lease. An answer or a connection that never opened settles it. A lost
        answer or process death leaves common admission closed after the owner
        releases; the existing startup pass/minute sweeper checks it read-only.
        It is never presented to generation reconciliation as a run.

        A job whose request is gone records a failure in one bounded line (its
        type under a ref, never its text)."""
        waiter: asyncio.Future = asyncio.get_running_loop().create_future()
        job = {"dispatched": False}
        dropped, scope_lost = object(), object()

        def unwanted():
            """At a boundary BEFORE the send: None to go on, else why not."""
            if waiter.done():                       # its request is gone
                logger.info("letta_proxy: %s (%s) dropped before dispatch: its "
                            "request ended — nothing was sent", what, who)
                return dropped
            if not allowed():                       # e.g. its Hands run ended
                return scope_lost
            return None

        def outcome_unknown(exc: BaseException, *, answered: bool) -> str:
            """The door's exchange with Letta ended WITHOUT an answer after the
            mutation was handed to the transport — a read timeout, a lost
            connection, any failure of the send, or the owner cancelled.

            KNOWN: the request may have left the Hearth, in whole or in part;
            no complete answer was read; the door has stopped waiting.
            NOT KNOWN: whether Letta received it, whether it applied (or will
            still apply) the PATCH or the rebuild, and whether it is working
            on it right now.

            The durable mutation receipt continues refusing every common lease
            taker after the owner releases its guards. Recovery checks state,
            never generation runs, and never treats its deadline as completion.
            The door does not report the write as done. ONE
            content-free warning — the failure's type under a ref, never its
            text — and, when a caller is still there, the sanitized 502 with
            that same ref. Returns the ref. (Anything but a connection that
            never opened counts as unknown: an over-report for the rare local
            failure before a byte is sent, never an under-report.)"""
            return _upstream_error(
                f"{what}: sent, but its exchange with Letta ended without an "
                f"answer ({type(exc).__name__}) — outcome UNKNOWN (applied, "
                f"still applying, or lost); durable admission remains closed", who,
                status=502 if answered else None)

        async def _own_plain():
            lock = await try_acquire(agent_id)      # the SHARED per-agent lock
            if lock is None:
                return lock_busy(), None
            lease_cm = None
            resolved = {}
            mutation_store = None
            mutation_key = None
            try:
                stop = unwanted()                   # boundary 1: the lock is ours
                if stop is not None:
                    return stop, None
                try:
                    lease_cm, busy = await enter_lease(agent_id, resolved)
                except LeaseUnprovable:
                    return lease_unprovable_resp(), None
                if busy:
                    return lease_busy_resp(), None
                if preflight is not None:
                    refusal = await preflight()
                    if refusal is not None:
                        return refusal, None
                # A PATCH's pre-send image (stamp + whether its fields already
                # matched), read under the lock + lease BEFORE the final wanted
                # check, so the record below stays await-free with the send.
                pre_stamp = pre_matched = None
                if (mutation_kind == "patch" and resolved.get("name")
                        and mutation_fields):
                    pre_stamp, pre_matched = await _pre_send_image(
                        agent_id, mutation_fields)
                stop = unwanted()                   # boundary 2: nothing sent yet
                if stop is not None:
                    return stop, None
                # Synchronous and await-free from the final wanted check through
                # dispatch. Failed persistence sends nothing. The receipt and
                # lease consult the same store; no second store or fake run id.
                if resolved.get("name") and mutation_kind is not None:
                    try:
                        import turn_store
                        import turn_lease
                        mutation_store = turn_store.TurnStore(turn_lease.turn_store_path())
                        mutation_key = mutation_store.begin_mutation(
                            resolved["name"], kind=mutation_kind,
                            fields=mutation_fields,
                            pre_updated_at=pre_stamp, pre_matched=pre_matched)
                    except Exception:
                        logger.warning("letta_proxy: mutation receipt could not be "
                                       "written (%s) -> refusing dispatch", who)
                        return lease_unprovable_resp(), None
                # ── DISPATCH (no await since that check) ──
                job["dispatched"] = True
                try:
                    r = await send()
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    # The connection never opened: no byte left the Hearth
                    # (httpx makes one attempt), so nothing can be running
                    # from it. Not an unknown outcome: as before, the failure
                    # reaches the request (the app's error boundary).
                    job["dispatched"] = False
                    if mutation_key is not None:
                        mutation_store.settle_mutation(*mutation_key, completed=False)
                    raise
                except Exception as e:
                    # No answer after the send: see outcome_unknown().
                    return JSONResponse(
                        status_code=502,
                        content=_upstream_error_body(
                            502, outcome_unknown(e, answered=True))), None
                except BaseException as e:
                    # The owner itself cancelled mid-exchange (the process
                    # ending past the drain's bound): recorded, never swallowed.
                    outcome_unknown(e, answered=False)
                    raise
                # Logged by the owner: a request that has gone still leaves
                # the outcome of its write on record.
                logger.info("ALLOW %s (%s) -> %s", what, who, r.status_code)
                if mutation_key is not None and (
                        200 <= r.status_code < 300 or letta_refused_status(r.status_code)):
                    # Success or a definite refusal establishes the end. A
                    # gateway/retryable error can hide a still-working handler.
                    mutation_store.settle_mutation(
                        *mutation_key, completed=200 <= r.status_code < 300)
                return None, r
            finally:
                # send() (including HTTP client teardown) has ENDED. Only now
                # can a later Letta restart prove this sender cannot deliver a
                # write to that new process. A process death before this stamp
                # is handled conservatively by the startup pass.
                if mutation_key is not None:
                    try:
                        mutation_store.abandon_mutation(*mutation_key)
                    except Exception:
                        logger.warning("letta_proxy: mutation abandonment could "
                                       "not be recorded (%s); still paused", who)
                # AWAIT-FREE release, exactly once; the lock goes even if the
                # lease's own exit were to raise.
                try:
                    if lease_cm is not None:
                        lease_cm.__exit__(None, None, None)
                finally:
                    lock.release()

        def _settled(task: asyncio.Task) -> None:
            _owner_tasks.discard(task)
            _plain_jobs.pop(task, None)
            if task.cancelled():                    # service shutdown
                if not waiter.done():
                    waiter.cancel()
                return
            error = task.exception()                # always retrieved here
            if waiter.done():
                # The request is gone: nobody to answer. A failure is still
                # recorded — one bounded line (OCT-04), never silently lost.
                if isinstance(error, Exception):
                    _log_upstream_failure(
                        f"{what} failed after its request ended", who, error)
                return
            if error is not None:
                waiter.set_exception(error)
            else:
                waiter.set_result(task.result())

        owner = asyncio.create_task(_own_plain())
        # Strong ref for the job's lifetime (a bare create_task result can be GC'd).
        _owner_tasks.add(owner)
        _plain_jobs[owner] = job                # for drain_plain_owners
        owner.add_done_callback(_settled)
        refusal, answer = await waiter
        if refusal is scope_lost or refusal is dropped:
            # Runs in the handler: the caller's scope no longer covers this
            # agent (a dropped job has no handler left to answer).
            return refused(), None
        return refusal, answer

    @router.post("/v1/agents/{agent_id}/recompile")
    async def recompile_agent(agent_id: str, request: Request):
        if not agent_allowed(agent_id, request):
            return block_405(request)
        who = await _agent_log(agent_id)   # log-safe label (being name / redacted)
        if not _steward_request(request):
            # An ordinary Hands run (--new, headless) never asks for this: the
            # client's recompile calls are for its memory switch, a finished
            # sub-agent and its interactive commands. A run token gets a plain
            # no, before any body is read or any lock is taken.
            ref = _policy_refusal("REFUSE Hands recompile -> 403", who)
            return JSONResponse(status_code=403, content={
                "detail": f"letta_proxy: a Hands run cannot ask for a "
                          f"recompile (ref: {ref})"})
        body = await request.body()
        url, headers = upstream_url(request), fwd_headers(request)
        refusal, r = await owned_plain(
            agent_id, who, "POST /v1/agents/recompile",
            allowed=lambda: agent_allowed(agent_id, request),
            refused=lambda: block_405(request),
            preflight=None,
            send=lambda: send_plain("POST", url, headers, body),
            mutation_kind=(None if request.query_params.get("dry_run", "").lower()
                           in {"1", "true", "on", "yes"} else "recompile"),
            mutation_fields={})
        if refusal is not None:
            return refusal
        return passthrough(r, request)

    @router.post("/v1/conversations/")
    async def create_conversation(request: Request):
        agent_id = request.query_params.get("agent_id")
        if not agent_allowed(agent_id, request):
            return JSONResponse(status_code=403,
                                content={"detail": "letta_proxy: agent not coordinated"})
        slot = await _admit_soon(request)   # H4R4: before any body is read
        if slot is None:
            return _one_at_a_time(await _agent_log(agent_id))
        try:
            return await _create_conversation(request, agent_id)
        finally:
            slot.release()

    async def _create_conversation(request: Request, agent_id):
        body = await _capped_body(request, _BODY_CAP_SMALL)
        if body is None:
            return _too_big(await _agent_log(agent_id))
        if not _steward_request(request):
            # Fix round 4: a caged run's conversation inherits the agent's
            # model; the Steward override keeps today's behaviour.
            try:
                parsed = json.loads(body) if body else {}
            except (ValueError, TypeError):
                parsed = None
            if not isinstance(parsed, dict):
                ref = _policy_refusal("REFUSE POST /v1/conversations/: body is "
                                      "not a JSON object -> 400",
                                      await _agent_log(agent_id))
                return JSONResponse(status_code=400, content={
                    "detail": f"letta_proxy: a conversation body must be a "
                              f"JSON object (ref: {ref})"})
            refused = [k for k in _CONVERSATION_REFUSED
                       if parsed.get(k) is not None]
            if refused:
                names = ", ".join(refused)     # names from the fixed list only
                ref = _policy_refusal(f"REFUSE POST /v1/conversations/ -> 403 "
                                      f"fields={names}", await _agent_log(agent_id))
                return JSONResponse(status_code=403, content={
                    "detail": f"letta_proxy: a Hands conversation inherits "
                              f"the agent's model; these fields cannot be set "
                              f"through the proxy: {names} (ref: {ref})"})
            # Only what the client's own create body carries (H4R2): anything
            # else, or a wrong type, is refused. No field name is echoed.
            if not _conversation_body_ok(parsed):
                ref = _policy_refusal("REFUSE POST /v1/conversations/ -> 403 "
                                      "unsupported body", await _agent_log(agent_id))
                return JSONResponse(status_code=403, content={
                    "detail": f"letta_proxy: a Hands run cannot create a "
                              f"conversation with this body (ref: {ref})"})
            if not _create_allowed(request):
                ref = _policy_refusal("REFUSE POST /v1/conversations/ -> 429 "
                                      "too many", await _agent_log(agent_id))
                return JSONResponse(status_code=429, content={
                    "detail": f"letta_proxy: a Hands run has made all the "
                              f"conversations it may (ref: {ref})"})
        r = await forward_plain("POST", request, body)
        if getattr(r, "too_big", False):
            return _oversize_answer(
                r.status_code, await _agent_log(agent_id), getattr(r, "why", "size"))
        if r.status_code == 200:                       # cache new cid -> agent
            try:
                cid = r.json().get("id")
                if cid:
                    cid_to_agent[cid] = agent_id
            except Exception:
                pass
        return passthrough(r, request)

    @router.get("/v1/conversations/{cid}")
    async def get_conversation(cid: str, request: Request):
        agent_id = await resolve_agent_id(cid)
        if not agent_allowed(agent_id, request):
            return JSONResponse(status_code=403,
                                content={"detail": "letta_proxy: conversation agent not coordinated"})
        return passthrough(await forward_plain("GET", request), request)

    @router.post("/v1/conversations/{cid}/messages")
    async def conversation_turn(cid: str, request: Request):
        # H4R4: one body-carrying request at a time per run token, checked
        # BEFORE the body is read. The place is released by whoever ends the
        # request: this wrapper, unless the turn's owner task took it over
        # (it then keeps it until the turn is over).
        slot = await _admit_soon(request)
        if slot is None:
            return _one_at_a_time("caller=hands")
        try:
            return await _conversation_turn(cid, request, slot)
        finally:
            if not slot.handed:
                slot.release()

    async def _conversation_turn(cid: str, request: Request, slot: "_Admission"):
        # THE resident turn. Turn OWNERSHIP (deep-scan BUG-01, the FIXW1 pattern
        # scaled to this door): the per-agent lock + the cross-process lease must
        # live exactly as long as the Letta RUN — never as long as the caged
        # client's connection. So ONE owner task (`_own_stream`) acquires them,
        # DRAINS the upstream SSE to the run's real end, and releases them in an
        # AWAIT-FREE finally (exactly once; CancelledError never swallowed); the
        # StreamingResponse is a disposable RELAY reading a queue. A caged client
        # drop (a Hands-run timeout or kill) cancels only the relay — the owner
        # keeps draining, so the "agent busy" window holds until the run actually
        # finishes and no second turn for this being (a Lounge turn shares this
        # SAME per-agent lock) can dispatch concurrently. Nothing cancels a Letta
        # run; the owner drains it, never cancels it.
        raw_body = await _capped_body(request, _BODY_CAP_TURN)
        if raw_body is None:
            return _too_big("caller=hands")
        if not _steward_request(request):
            try:
                _validate_run_turn(raw_body)
            except ValueError:
                ref = _policy_refusal("REFUSE Hands message shape -> 400", "caller=hands")
                return JSONResponse(status_code=400, content={
                    "detail": f"Hands cannot send this message shape (ref: {ref})"})
        agent_id = await resolve_agent_id(cid)
        if not agent_allowed(agent_id, request):
            return JSONResponse(status_code=403,
                                content={"detail": "letta_proxy: conversation agent not coordinated"})
        who = await _agent_log(agent_id)   # log-safe label (being name / redacted)

        # Read body/headers/url in the HANDLER (request is handler-scoped); the
        # owner uses these captured values and never touches `request`.
        body = strip_body(raw_body)
        # P2-S1: the body Letta receives always streams (§13). Forced, never
        # refused; only a body that is not a JSON object is refused — before
        # any lock, lease, receipt or upstream byte.
        try:
            body, forced = _pin_streaming(body, agent_id)
        except _TurnRefused as e:
            # Fix round 3: a refused turn field, or another agent's agent_id —
            # field NAMES only (a fixed vocabulary), never a value.
            names = ", ".join(e.fields)
            ref = _policy_refusal(f"REFUSE Hands turn -> {e.status} "
                                  f"fields={names}", who)
            detail = (f"letta_proxy: these turn fields are not allowed through "
                      f"the proxy: {names} (ref: {ref})" if e.status == 400 else
                      f"letta_proxy: the turn's agent_id is not this "
                      f"conversation's agent (ref: {ref})")
            return JSONResponse(status_code=e.status, content={"detail": detail})
        except ValueError:
            ref = _policy_refusal("REFUSE Hands turn: body is not a JSON object "
                                  "-> 400", who)
            return JSONResponse(status_code=400, content={
                "detail": f"letta_proxy: a turn body must be a JSON object "
                          f"(ref: {ref})"})
        if forced:
            logger.warning("letta_proxy: Hands turn (%s) forced the streaming "
                           "hard rule: %s", who, ", ".join(forced))
        headers = fwd_headers(request)
        url = upstream_url(request)
        # Body/log reads can yield after preflight. A monitor that revoked the
        # run meanwhile must not be followed by an unaccounted new owner.
        if not agent_allowed(agent_id, request):
            return JSONResponse(status_code=403,
                                content={"detail": "letta_proxy: conversation agent not coordinated"})
        # Capture the run's credential while the handler exists. The owner
        # records acceptance even if the handler goes away during the POST;
        # the Steward override must never count as a Hands run.
        bearer = _bearer(request)
        turn_token = (bearer if not _steward_request(request) and bearer
                      and agent_for_token is not None
                      and agent_for_token(bearer) == agent_id else "")

        # Relay queue: put_nowait only — the owner must never block on a
        # client that has stopped reading. Delivery is bounded: a gone
        # consumer's bytes are discarded, and a slow consumer is ended once
        # the unread backlog passes _RESPONSE_CAP. The remote turn is still
        # drained, and the lock and lease stay held until it ends.
        # `armed` hands the handler the outcome (409 / 502 / stream).
        queue: asyncio.Queue = asyncio.Queue()
        _END = object()
        delivery = _Delivery(queue, _END, _RESPONSE_CAP, who)
        armed: asyncio.Future = asyncio.get_running_loop().create_future()
        meta: dict = {}     # the ref of an upstream error answer (round 4)
        accounting = {"pending": True, "uncertain": False}

        def finish_accounting() -> None:
            if accounting["pending"]:
                accounting["pending"] = False
                _note_turn_outcome(turn_token, "unknown" if accounting["uncertain"]
                                   else "settled")

        async def _own_stream() -> None:
            """The stream OWNER: everything acquired here is released here, in the
            await-free release below. try_acquire keeps the QUEUE-behind bounded
            wait (clean 409, never a hang, since Letta Code's 409 handling is
            unproven); the idle-timeout guard lives in the drain (a dead upstream
            ends the owner and releases — never pins the lock). Nothing cancels
            this task except service shutdown, where the release still runs
            exactly once and CancelledError is not swallowed."""
            try:
                lock = await try_acquire(agent_id)      # the SHARED per-agent lock (get_lock)
            except BaseException:
                if not armed.done():
                    armed.set_result(("owner_failed", None))
                raise
            if lock is None:                            # bounded wait -> clean 409, no hang
                if not armed.done():
                    armed.set_result(("lock_busy", None))
                return
            lease_cm = None
            client = None
            upstream = None
            receipt = None          # OCT-02 durable dispatch receipt (if wired)
            registry_name = None
            ended: dict = {"error": None, "never_reached": False,
                           "refused": False}
            watch = _StreamWatch()
            try:
                # Cross-process lease + Steward floor (holder="hands"), nested
                # inside the in-process lock, held across the whole stream and
                # released in the await-free finally below (same span as
                # lock.release()). 409 cleanly if the day holds the lease.
                resolved: dict = {}
                try:
                    lease_cm, busy = await enter_lease(agent_id, resolved)
                except LeaseUnprovable:
                    if not armed.done():
                        armed.set_result(("lease_unprovable", None))
                    return
                if busy:
                    if not armed.done():
                        armed.set_result(("lease_busy", None))
                    return
                import turn_registry
                registry_name = resolved.get("name")
                turn_registry.begin(registry_name, "hands")
                # OCT-02: the same durable receipt the converse door keeps, under
                # the same being key — if the Hearth dies mid-run, the turn lease
                # refuses this being until the run is reconciled. Durable BEFORE
                # the POST, or nothing is sent (fail closed, like the lease).
                receipts = getattr(lease, "receipts", None) if lease else None
                if receipts is not None and resolved.get("name"):
                    try:
                        receipt = await asyncio.to_thread(
                            receipts, resolved["name"], kind="hands",
                            conversation_target=cid,
                            dispatch_text=_turn_text(body))
                        await asyncio.to_thread(receipt.dispatched)
                        watch.receipt = receipt   # stop values + errors (finding 1)
                    except Exception:
                        logger.warning("letta_proxy: dispatch receipt could not be "
                                       "written (%s) -> refusing dispatch", who)
                        if receipt is not None:
                            await asyncio.to_thread(receipt.finish)
                            receipt = None
                        if not armed.done():
                            armed.set_result(("lease_unprovable", None))
                        return
                client = httpx.AsyncClient(timeout=_STREAM_TIMEOUT)
                try:
                    accounting["uncertain"] = True
                    upstream = await client.send(
                        client.build_request("POST", url, content=body,
                                              headers=headers),
                        stream=True)
                except Exception as e:
                    _log_upstream_failure("upstream connect failed", who, e)
                    ended["error"] = e
                    # A connect that never opened sent no byte (httpx makes one
                    # attempt): nothing can be running from it.
                    ended["never_reached"] = isinstance(
                        e, (httpx.ConnectError, httpx.ConnectTimeout))
                    accounting["uncertain"] = not ended["never_reached"]
                    if not armed.done():
                        armed.set_result(("connect_failed", None))
                    return
                except BaseException as e:
                    # OCT-02 (Codex round 2): a cancellation (service shutdown)
                    # while the POST is in flight is recorded BEFORE the finally
                    # classifies the receipt — the request may have reached Letta,
                    # so it stays unresolved — and then propagates, never swallowed.
                    ended["error"] = e
                    raise
                # OCT-02 ruling H1, decided from the status line alone (before
                # any body byte): a refusal (a 4xx other than 408/429) means
                # Letta declined the request and no run of ours exists. Any
                # other non-2xx answer proves nothing about a run: its error
                # body drains cleanly, so it is marked an error here, or the
                # receipt would record it completed.
                ended["refused"] = letta_refused_status(upstream.status_code)
                if upstream.status_code >= 300 and not ended["refused"]:
                    ended["error"] = RuntimeError(
                        f"upstream answered HTTP {upstream.status_code}")
                # Ownership settled + status known — release the handler to start
                # the relay (upstream status code preserved for StreamingResponse).
                logger.info("ALLOW POST /v1/conversations/messages (cid=%s, %s) "
                            "-> %s [stream]", _redact(cid), who,
                            upstream.status_code)
                # OCT-04 review round 4: a 2xx stream is relayed through the
                # error-frame filter; an upstream ERROR answer is still drained
                # here under the lock, but its body is never relayed — the
                # handler answers its status with fixed text and this ref.
                ok = 200 <= upstream.status_code < 300
                if not ok:
                    meta["ref"] = _upstream_error("upstream error answer", who,
                                                  status=upstream.status_code)
                relay = _Relay(queue, ok=ok, who=who, ref=meta.get("ref"),
                               observer=watch, delivery=delivery)
                # N7: acceptance belongs to the owner, not the disposable
                # handler. No cancelled result future may stop the drain.
                if ok:
                    _note_turn_taken(turn_token)
                accounting["uncertain"] = not (ok or ended["refused"])
                finish_accounting()
                if not armed.done():
                    armed.set_result(("stream" if ok else "upstream_error",
                                      upstream.status_code))
                # DRAIN to the run's real end. The idle-timeout guard lives HERE:
                # a dead upstream ends the drain -> the owner releases, never a
                # pinned lock. A caged client drop never reaches this loop (it
                # cancels the relay only). Bytes -> the relay (filtered).
                # Only a 2xx answer is the run's event stream; an error body is
                # drained, never relayed, and never read for a run id or a stop
                # (Grok G1). The receipt's evidence is the relay's own filter's
                # (post-landing finding 2): `watch` observes its frames.
                try:
                    try:
                        async for chunk in upstream.aiter_raw():
                            watch.bytes_seen = (watch.bytes_seen
                                                or (ok and bool(chunk)))
                            relay.put(chunk)
                            rid = watch.new_run_id()
                            if receipt is not None and rid is not None:
                                # the first run id: recorded once, off the loop
                                await asyncio.to_thread(receipt.note_run_id, rid)
                    finally:
                        # The relay's finalizer — the last frames, a cut-off
                        # remainder's content-free error frame, an error answer's
                        # raw line — runs on EVERY exit from the drain, exactly
                        # once, synchronously, before the release pushes _END: a
                        # clean end, an upstream failure, and a cancellation
                        # re-raised below (OCT-02 post-landing, finding 3). It
                        # never raises in practice; if it ever did, the drain
                        # counts as an error (the receipt stays unresolved), and
                        # an exception already propagating — a cancellation
                        # above all — still propagates.
                        try:
                            relay.close()
                        except Exception as close_error:
                            ended["error"] = close_error
                except httpx.ReadTimeout as e:
                    ended["error"] = e
                    logger.warning("letta_proxy: stream idle-timeout after %.0fs "
                                   "(%s) -> ending turn", _STREAM_IDLE_TIMEOUT, who)
                except Exception as e:
                    ended["error"] = e
                    _log_upstream_failure("upstream stream error", who, e)
                except BaseException as e:
                    # OCT-02 (Codex round 2): the owner cancelled mid-drain (service
                    # shutdown). Closing the connection does not stop the Letta
                    # run, so the interruption is recorded before the finally
                    # classifies the receipt (it stays unresolved), then re-raised.
                    # The relay was already finalized by the inner finally.
                    ended["error"] = e
                    raise
            finally:
                try:
                    # OCT-02: record how the generation ended — its run's own stop
                    # reason (handed to the receipt as its frame was classified)
                    # settles it only with a completed-run value and no error
                    # frame; a break before that leaves it unresolved for the
                    # reconciler. Before the release, so no lease taker meets a
                    # half-finished receipt.
                    if receipt is not None:
                        receipt.events_seen = watch.bytes_seen

                        def settle() -> None:
                            # a run id that only the stream's end delivered (the
                            # filter's close() handles the last frames)
                            rid = watch.new_run_id()
                            if rid is not None:
                                receipt.note_run_id(rid)
                            receipt.finish(ended["error"],
                                           never_reached=ended["never_reached"],
                                           refused=ended["refused"])
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(settle)
                    # Connection cleanup — OUTSIDE the release-critical section.
                    # These awaits can be cancelled at shutdown WITHOUT stranding
                    # the lock: suppress() catches Exception only (never
                    # CancelledError), so a cancel here propagates straight to the
                    # await-free release in the inner finally below, which still
                    # runs (a finally always runs as an exception propagates).
                    if upstream is not None:
                        with contextlib.suppress(Exception):
                            await upstream.aclose()
                    if client is not None:
                        with contextlib.suppress(Exception):
                            await client.aclose()
                finally:
                    # AWAIT-FREE release — exactly once. No suspension points, so
                    # a second cancellation cannot land mid-release; the lock and
                    # lease can never leak (the deep-scan BUG-02 sibling closed).
                    if registry_name:
                        turn_registry.end(registry_name)
                    if lease_cm is not None:
                        lease_cm.__exit__(None, None, None)
                    lock.release()
                    slot.release()          # H4R4: the run's place, with the lock
                    delivery.finish()
                    if not armed.done():
                        # Unreachable in normal flow (every path above arms first);
                        # never strand the handler awaiting the signal.
                        armed.set_result(("owner_failed", None))

        # Register synchronously before the owner can yield, so the monitor can
        # never mistake an admitted but unanswered dispatch for a definite zero.
        _note_turn_outcome(turn_token, "pending")
        owner = asyncio.create_task(_own_stream())
        slot.handed = True      # H4R4: from here the owner's end releases it
        owner.add_done_callback(lambda _task: slot.release())   # even if it never ran
        owner.add_done_callback(lambda _task: finish_accounting())
        # Strong ref for the run's lifetime (a bare create_task result can be GC'd).
        _owner_tasks.add(owner)
        owner.add_done_callback(_owner_tasks.discard)

        try:
            decision, status_code = await armed
        except BaseException:
            delivery.mark_gone()
            raise
        if decision == "lock_busy":                     # bounded wait timed out
            return lock_busy()
        if decision == "lease_busy":                    # the day holds the lease
            return lease_busy_resp()
        if decision == "lease_unprovable":              # HR-002: fail closed
            return lease_unprovable_resp()
        if decision == "connect_failed":
            raise HTTPException(status_code=502,
                                detail="letta_proxy: upstream connection failed")
        if decision == "upstream_error":                # round 4: never the body
            return JSONResponse(
                status_code=status_code,
                content=_upstream_error_body(status_code, meta.get("ref", "-")))
        if decision != "stream":                        # "owner_failed" — unreachable
            raise HTTPException(status_code=500,
                                detail="letta_proxy: internal error starting turn")
        async def event_stream():
            # Disposable RELAY (deep-scan BUG-01): pipes the owner's drained bytes
            # to the caged client. A client disconnect cancels THIS generator
            # only; the owner keeps draining to the run's real end. It owns
            # nothing — no lock/lease/connection lives here. Once it is gone,
            # further delivery bytes are discarded.
            try:
                while True:
                    chunk = await queue.get()
                    if chunk is _END:
                        return
                    yield chunk
                    if isinstance(chunk, (bytes, bytearray)):
                        delivery.taken(len(chunk))
            finally:
                delivery.mark_gone()

        class _Relayed(StreamingResponse):
            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    delivery.mark_gone()

        return _Relayed(
            event_stream(),
            status_code=status_code,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ── block everything else (MUST be declared last) ───────────────
    @router.api_route(
        "/v1/{full_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    )
    async def block_all(full_path: str, request: Request):
        return block_405(request)

    return router
