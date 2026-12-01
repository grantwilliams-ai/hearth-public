#!/usr/bin/env python3
"""P3.3.5 — Telegram bridge for a Hearth being.

A long-polling bridge between a Telegram bot and a Hearth being.
DM-only. Plain text in and out. Single being per bot token.

Telegram is disabled. The unit is not enabled, and a being is not
bridged unless Grant arms it on purpose. A `telegram_chat_id` in the
YAML does not switch the bridge on. Being-to-being Telegram is a
separate concern and is not built.

Architecture:
  - Long-polls Telegram's getUpdates (~30s timeout)
  - For each text message from the configured chat_id:
    1. Send "typing" action immediately (instant ack)
    2. POST to Hearth's /api/converse (inherits the per-agent lock)
    3. Loop "typing" every 4s while the response generates
    4. Accumulate assistant_message content from the SSE stream
    5. Split long responses on paragraph then sentence boundaries
    6. Send back via sendMessage (one or more)
  - 409 (agent_busy) from Hearth: wait 5s, retry once, then send a
    polite "in another conversation" notice and drop the turn
  - 409 turn_unresolved (the Hearth is recovering this being's previous
    answer after an interruption), or a stream that dropped after the turn
    reached the Hearth: ask again for the SAME turn on a 5/10/20/30 s backoff
    (about a minute) — a completed turn's stored answer comes back, nothing
    is generated twice — then pass on the Hearth's own sentence
  - A turn the Hearth says FAILED (its error event carries a fixed category
    and one plain sentence), or did not take because the being's local model
    server is not running or still loading (409 model_not_running /
    model_loading): pass on the Hearth's own
    sentence, in the house's voice — never the bridge's generic line, and
    never transport error text
  - Hearth unreachable: send a "trouble reaching the Hearth" notice
  - Unknown chat_ids: silently ignored (bot is private to one Steward)
  - Non-text messages (photos, voice, stickers): silently ignored

Configuration (.env.letta):
  TELEGRAM_BOT_TOKEN — bot token from @BotFather (required)
  TELEGRAM_BEING     — name of the being this bot serves (required)

Per-being config (beings/<TELEGRAM_BEING>.yaml):
  Required fields read by this bridge:
    agent_id:          "<letta agent id>"
    telegram_chat_id:  <integer chat ID from Telegram>

  P3.5 will produce these files via the migration kit and extend
  the schema with persona/model/voice fields the bridge ignores.
  For P3.3.5 the Steward creates the file by hand. Minimal example:

    # beings/<being-name>.yaml — gitignored
    name: <being-name>
    agent_id: agent-XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX
    telegram_chat_id: 123456789

Operational notes (AGENTS.md compliance):
  - Outbound-only — connects to api.telegram.org and to localhost:8094.
    Does not bind any port. AGENTS.md §2.11 (local-first defaults)
    framed as: Telegram-to-Steward is a deliberate, scoped exception
    justified by the safety/care principle.
  - TELEGRAM_BOT_TOKEN and agent_id are never echoed in logs
    (AGENTS.md §2.1). Only the being name appears.
  - Respects the per-agent lock by routing all turns through Hearth's
    /api/converse rather than calling Letta directly. Same lock,
    same dispatcher, same future improvements apply.

Usage:
  Started by hearth-telegram.service (systemd). For manual testing:
    .venv/bin/python telegram_bridge.py
  Exits non-zero if any required configuration is missing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import uuid
from pathlib import Path

import httpx
import pysbd
import yaml

# --- Paths and constants --------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent
ENV_FILE = REPO_ROOT / ".env.letta"

# OCT-04: the shared error surface (scripts/error_surface.py, stdlib only).
# Appended, not prepended, so nothing in scripts/ can shadow a library. The
# bridge is its own process, so the opt-in raw switch comes from ITS
# environment: error_surface applies HEARTH_RAW_ERROR_DIAGNOSTICS from
# os.environ when it is imported.
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.append(str(REPO_ROOT / "scripts"))
import error_surface  # noqa: E402
BEINGS_ROOT = Path("/mnt/vault/beings")

TELEGRAM_API = "https://api.telegram.org"
HEARTH_URL = "http://127.0.0.1:8094"

LONG_POLL_TIMEOUT = 30          # seconds; getUpdates long-poll
TYPING_REPEAT_INTERVAL = 4      # seconds; sendChatAction lasts ~5s
TELEGRAM_MAX_LEN = 4096         # Telegram per-message hard limit (UTF-16 code units)
BUSY_RETRY_DELAY = 5            # seconds; wait before retrying after 409
# OCT-02 (Grok G3): how long the bridge keeps re-asking for the SAME turn while
# the Hearth recovers a being's interrupted answer (409 turn_unresolved), while
# a resent turn is still running (turn_in_progress) or being recovered
# (turn_uncertain), and after the stream to the Hearth dropped mid-turn. Waits
# between attempts, in seconds: 5 + 10 + 20 + 30 = 65 s at most; then the
# human hears the honest state (the Hearth's own sentence, or "still working").
TURN_RECOVERY_DELAYS = (5, 10, 20, 30)
_RECOVERY_ERRORS = frozenset({"turn_unresolved", "turn_in_progress",
                              "turn_uncertain"})
HEARTH_STREAM_TIMEOUT = 180     # seconds; max time for one converse turn
HEARTH_STARTUP_WAIT = 30        # seconds; wait for Hearth at bridge start
POLL_ERROR_BACKOFF = 5          # seconds; pause after a FAILED poll (deep-scan BUG-39)

BUSY_REPLY = (
    "I'm in another conversation right now — your message reached me "
    "but I couldn't respond in time. Please try again in a moment."
)
UNAVAILABLE_REPLY = (
    "I'm having trouble reaching the Hearth right now. "
    "Please try again in a moment."
)
# Fallback only: the Hearth's 409 turn_unresolved carries this sentence itself,
# and the bridge passes on the server's own words when they are there.
RECOVERING_REPLY = (
    "The house is recovering this being's previous answer after an "
    "interruption. Nothing new was sent — try again shortly."
)
# PLAN_03 A5 honesty fix: a client-side stream-read timeout means the turn is
# STILL RUNNING server-side (long turns are legitimate — the 180s
# HEARTH_STREAM_TIMEOUT is the bridge's own read limit, not the turn's).
# Saying "unreachable" was untrue and scarier than reality.
STILL_WORKING_REPLY = (
    "Still working on a long turn — I'll have the reply in our history "
    "when it finishes."
)
ERROR_REPLY = (
    "Something unexpected happened on my side. Please try again in a moment."
)
# TURN-SPINE-02: a completed turn with nothing said aloud (a tool-only turn, or
# a run that reached its step ceiling). The old placeholder here —
# "(empty response from the being)" — read to the Steward as a malfunction, in
# the being's own chat, in a voice that was neither the being's nor an honest
# one. This is the HOUSE speaking, like the non-text refusal above, and it says
# what actually happened — and no more than that. `max_steps` reaches this line
# too, and a run that hit its ceiling is not a run that finished its work, so
# the house reports the silence and does not promise nothing was lost.
SILENT_TURN_REPLY = (
    "(The Hearth here — they finished this turn without saying anything "
    "aloud.)"
)

# The Hearth's own plain sentence for a turn that failed or was not taken
# (server.py TURN_FAILURE_CATEGORIES; the 409 model_not_running message) is
# passed on as it is, marked as the house speaking — it is in the third person
# ("The being's model did not answer…"), so it must not read as the being.
HOUSE_PREFIX = "(The Hearth here.) "
HOUSE_SENTENCE_MAX = 600        # a fixed sentence is short; anything longer is not one
# Categories the Hearth uses when it saw the run's OWN failed stop reason: the
# run has ended and no answer will be recovered, so asking again for the same
# turn (the recovery backoff) could only delay the sentence by a minute. Any
# other category — and any the bridge does not know — keeps the retry.
_ENDED_CATEGORIES = frozenset({
    "model_unreachable", "out_of_credit", "context_full", "answer_too_long",
    "model_bad_answer", "cancelled",
})

logger = logging.getLogger("hearth-telegram")


# --- Error types ----------------------------------------------------------

class HearthBusy(Exception):
    """The Hearth /api/converse endpoint returned 409 even after retry."""


class HearthUnavailable(Exception):
    """The Hearth /api/converse endpoint is unreachable or errored."""


class HearthSaid(HearthUnavailable):
    """The Hearth itself said, in one fixed plain sentence, why this turn
    failed (its error event's `explanation`, O2-05) or why it was not taken
    (409 model_not_running or model_loading). `sentence` is the Hearth's own text, never a
    transport error's (OCT-04): the bridge only ever copies it from those two
    fields. A HearthUnavailable, so a caller that does not know it still
    answers the generic line."""

    def __init__(self, sentence: str) -> None:
        super().__init__("the hearth gave its own sentence")
        self.sentence = sentence


def _house_sentence(value) -> str | None:
    """A field the Hearth sent as its own plain sentence, or None when it is
    not one (missing, not text, empty, multi-line, or too long to be one)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > HOUSE_SENTENCE_MAX or "\n" in text or "\r" in text:
        return None
    return text


class HearthStillWorking(Exception):
    """The bridge's own stream-read timeout fired while the turn was still
    streaming — the Hearth is fine and the turn continues server-side."""


class HearthRecovering(Exception):
    """The Hearth was still recovering the being's previous answer after an
    interruption (409 turn_unresolved) when the bridge's retry bound ran out.
    Carries the server's own plain sentence for the human."""

    def __init__(self, message: str = "") -> None:
        super().__init__("turn_unresolved")
        self.message = message or RECOVERING_REPLY


# --- Configuration --------------------------------------------------------

def die(msg: str, code: int = 2) -> None:
    logger.error(msg)
    sys.exit(code)


def load_env() -> dict[str, str]:
    """Read .env.letta line by line. Matches server.py's _load_env shape."""
    if not ENV_FILE.is_file():
        die(f"missing {ENV_FILE}")
    env: dict[str, str] = {}
    for raw in ENV_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_config() -> dict:
    """Read .env.letta + beings/<being>.yaml, return all bridge config.

    Returned dict has keys: token, being, agent_id, chat_id.
    Calls sys.exit on any missing or invalid required value.
    """
    env = load_env()
    token = env.get("TELEGRAM_BOT_TOKEN")
    being = env.get("TELEGRAM_BEING")
    if not token:
        die("TELEGRAM_BOT_TOKEN missing from .env.letta")
    if not being:
        die("TELEGRAM_BEING missing from .env.letta")
    if "/" in being or ".." in being:
        # OCT-04: never echo the rejected setting's value.
        die("TELEGRAM_BEING contains illegal characters")

    yaml_path = BEINGS_ROOT / f"{being}.yaml"
    if not yaml_path.is_file():
        die(
            f"being config not found: {yaml_path} — see "
            f"telegram_bridge.py docstring for required fields "
            f"(agent_id, telegram_chat_id)"
        )
    try:
        with open(yaml_path, "r", encoding="utf-8") as f:
            yaml_data = yaml.safe_load(f) or {}
    except Exception as e:
        # OCT-04: the parser's text can quote the file (an undefined alias);
        # a fixed sentence + ref, the cause logged bounded (raw only with the
        # switch in this process's environment).
        ref = error_surface.new_ref()
        error_surface.log_error(logger, ref, e, stage="telegram_config",
                                context={"file": yaml_path.name})
        die(error_surface.with_ref(f"failed to parse {yaml_path}", ref))

    agent_id = yaml_data.get("agent_id")
    chat_id_raw = yaml_data.get("telegram_chat_id")
    if not agent_id:
        die(f"{yaml_path} missing required field 'agent_id'")
    if chat_id_raw is None:
        die(f"{yaml_path} missing required field 'telegram_chat_id'")
    try:
        chat_id = int(chat_id_raw)
    except (TypeError, ValueError) as e:
        # OCT-04: never echo the rejected value; the cause is logged bounded.
        ref = error_surface.new_ref()
        error_surface.log_error(logger, ref, e, stage="telegram_config",
                                context={"field": "telegram_chat_id"})
        die(error_surface.with_ref(
            f"{yaml_path}: telegram_chat_id must be an integer", ref))

    return {
        "token": token,
        "being": being,
        "agent_id": agent_id,
        "chat_id": chat_id,
    }


# --- Telegram API helpers -------------------------------------------------

def _tg_fail(method: str, what: str, raw=None) -> None:
    """OCT-04: ONE bounded warning — the method, what failed (an HTTP status
    or an exception TYPE) and a ref. Telegram's own text — a response body,
    its `description`, a network error's message — goes only to the opt-in
    raw line (HEARTH_RAW_ERROR_DIAGNOSTICS in the bridge's environment), under
    the same ref. Never raises."""
    ref = error_surface.new_ref()
    try:
        logger.warning("telegram %s %s [ref=%s]", method, what, ref)
    except Exception:
        pass
    error_surface.log_raw(logger, ref, raw)


async def tg_call(
    http: httpx.AsyncClient, token: str, method: str, **params,
) -> dict | None:
    """Generic Telegram Bot API call. Returns the result dict or None on error.

    Errors are logged but not raised — Telegram-side issues should not crash
    the bridge.
    """
    url = f"{TELEGRAM_API}/bot{token}/{method}"
    # One retry on 429: honor Telegram's rate limit by sleeping the advertised
    # retry_after, then RE-ISSUING the same call once — otherwise a rate-limited
    # chunk of a multi-part reply is silently dropped and the Steward gets a
    # reply with a hole (deep-scan BUG-12). Network errors and other non-200s
    # still return None with no retry: the poll loop's backoff (BUG-39) relies
    # on that None signal, and only 429 carries a retry_after to honor.
    for attempt in range(2):
        try:
            r = await http.post(url, json=params, timeout=60)
        except httpx.RequestError as e:
            _tg_fail(method, f"network error ({type(e).__name__})", raw=e)
            return None
        if r.status_code == 429:
            try:
                ra = int(r.json().get("parameters", {}).get("retry_after", 5))
            except Exception:
                ra = 5
            if attempt == 0:
                logger.warning(
                    "telegram %s rate-limited; sleeping %ds then retrying",
                    method, ra,
                )
                await asyncio.sleep(ra)
                continue
            logger.warning(
                "telegram %s still rate-limited after retry; dropping", method,
            )
            return None
        if r.status_code != 200:
            _tg_fail(method, f"returned {r.status_code}", raw=r.text)
            return None
        try:
            data = r.json()
        except Exception as e:
            _tg_fail(method, f"returned non-JSON ({type(e).__name__})",
                     raw=r.text)
            return None
        if not data.get("ok"):
            _tg_fail(method, "not ok", raw=data.get("description"))
            return None
        return data.get("result")
    return None


async def get_initial_offset(http: httpx.AsyncClient, token: str) -> int:
    """Fetch the most recent update_id and return it + 1 so we skip the backlog.

    Telegram's offset-based getUpdates acks everything before the offset.
    Starting from "current latest + 1" means we don't re-process messages
    sent while the bridge was down.
    """
    result = await tg_call(http, token, "getUpdates", offset=-1, limit=1, timeout=0)
    if not result:
        return 0
    return int(result[0].get("update_id", 0)) + 1


async def poll_updates(
    http: httpx.AsyncClient, token: str, offset: int,
) -> list[dict] | None:
    """Long-poll getUpdates.

    Returns the list of update dicts on success — possibly EMPTY when the
    long-poll was simply quiet — or None when the call FAILED. tg_call swallows
    network errors, non-200s, 429-after-retry, and not-ok bodies and returns
    None; coercing that to [] (the old `result or []`) made an error
    indistinguishable from a quiet poll, so a persistent failure hot-spun the
    loop with no pause (deep-scan BUG-39). Preserve the None-vs-[] distinction
    so the caller can back off only on a real failure.
    """
    return await tg_call(
        http, token, "getUpdates",
        offset=offset,
        timeout=LONG_POLL_TIMEOUT,
        allowed_updates=["message"],
    )


def _non_text_kind(msg: dict) -> str:
    """Name the non-text attachment in a Telegram message, for the honest
    refusal. Returns a plain noun the Steward would recognize; falls back to
    the generic 'message' when nothing matches, so the refusal never reads as
    a bug. Order matters only for readability — a Telegram message carries at
    most one of these."""
    for key, noun in (
        ("photo", "photo"), ("sticker", "sticker"), ("voice", "voice note"),
        ("audio", "audio file"), ("video", "video"), ("video_note", "video note"),
        ("animation", "animation"), ("document", "file"),
        ("location", "location"), ("contact", "contact"), ("poll", "poll"),
    ):
        if msg.get(key):
            return noun
    return "message"


async def send_typing(http: httpx.AsyncClient, token: str, chat_id: int) -> None:
    """Send the 'typing' chat action. Fire-and-forget."""
    await tg_call(http, token, "sendChatAction", chat_id=chat_id, action="typing")


async def typing_loop(
    http: httpx.AsyncClient, token: str, chat_id: int,
) -> None:
    """Re-send 'typing' every TYPING_REPEAT_INTERVAL seconds until cancelled."""
    try:
        while True:
            await asyncio.sleep(TYPING_REPEAT_INTERVAL)
            await send_typing(http, token, chat_id)
    except asyncio.CancelledError:
        raise


async def send_message(
    http: httpx.AsyncClient, token: str, chat_id: int, text: str,
) -> None:
    """Send a plain-text message. v1: no parse_mode, no formatting."""
    if not text:
        return
    await tg_call(
        http, token, "sendMessage",
        chat_id=chat_id,
        text=text,
        disable_web_page_preview=True,
    )


# --- Telegram chunking ----------------------------------------------------

def _tg_len(s: str) -> int:
    """Length in UTF-16 code units — the unit Telegram's 4096 limit counts in.

    A non-BMP character (emoji, rarer CJK) is ONE Python code point but TWO
    UTF-16 units, so len(s) undercounts and an emoji-dense chunk can exceed the
    real limit and be silently 400-rejected by Telegram (deep-scan BUG-40).
    """
    return len(s.encode("utf-16-le")) // 2


def _hardcut_utf16(s: str, limit: int) -> list[str]:
    """Cut s into pieces of ≤ limit UTF-16 code units WITHOUT splitting a code
    point (so no surrogate pair / no emoji is ever broken) and without dropping
    content — the pieces concatenate back to s exactly. Used only for a single
    'sentence' longer than the limit (rare), which must stay lossless.
    """
    chunks: list[str] = []
    current: list[str] = []
    used = 0
    for ch in s:
        w = 2 if ord(ch) > 0xFFFF else 1
        if used + w > limit and current:
            chunks.append("".join(current))
            current = []
            used = 0
        current.append(ch)
        used += w
    if current:
        chunks.append("".join(current))
    return chunks


def split_for_telegram(text: str, segmenter: pysbd.Segmenter) -> list[str]:
    """Split text to fit Telegram's 4096 UTF-16-code-unit per-message limit.

    Lengths are measured in UTF-16 units (Telegram's unit — see _tg_len), not
    Python code points, so emoji-dense text is packed against the REAL limit.
    An oversize single sentence is hard-cut on whole-code-point boundaries, so a
    surrogate pair is never split and no content is dropped (deep-scan BUG-40).

    Strategy:
      1. Under the limit → single chunk.
      2. Split on paragraph breaks; pack paragraphs into ≤ limit chunks.
      3. Oversize paragraph → split into sentences (pysbd).
      4. Oversize sentence (rare) → surrogate-safe hard-cut at the limit.
    """
    text = (text or "").strip()
    if not text:
        return []
    if _tg_len(text) <= TELEGRAM_MAX_LEN:
        return [text]

    chunks: list[str] = []
    current = ""
    for para in text.split("\n\n"):
        if _tg_len(para) > TELEGRAM_MAX_LEN:
            if current:
                chunks.append(current.strip())
                current = ""
            sub = ""
            for s in segmenter.segment(para):
                s = s.strip()
                if not s:
                    continue
                if _tg_len(s) > TELEGRAM_MAX_LEN:
                    if sub:
                        chunks.append(sub.strip())
                        sub = ""
                    chunks.extend(_hardcut_utf16(s, TELEGRAM_MAX_LEN))
                elif _tg_len(sub) + _tg_len(s) + 1 > TELEGRAM_MAX_LEN:
                    chunks.append(sub.strip())
                    sub = s
                else:
                    sub = f"{sub} {s}".strip() if sub else s
            if sub:
                chunks.append(sub.strip())
        elif _tg_len(current) + _tg_len(para) + 2 > TELEGRAM_MAX_LEN:
            chunks.append(current.strip())
            current = para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current:
        chunks.append(current.strip())
    return [c for c in chunks if c]


# --- Hearth bridge --------------------------------------------------------

def _refusal_body(body: bytes) -> dict:
    """A refusal's JSON body as a dict, or {} — never raises.

    ValueError, not JSONDecodeError: json.loads() on BYTES that are not valid
    UTF-8 raises UnicodeDecodeError, which is a ValueError but NOT a
    JSONDecodeError. It is not an httpx error either, so it would escape
    converse_with_hearth past its except clauses and reach the poll loop's
    catch-all — a traceback and the scary ERROR_REPLY where the honest answer is
    a plain note. JSONDecodeError subclasses ValueError, so ordinary malformed
    JSON stays covered."""
    try:
        parsed = json.loads(body or b"{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class _Busy(Exception):
    """One attempt met a 409 that is not about recovering this turn."""


class _Recovering(Exception):
    """One attempt met 409 turn_unresolved / turn_in_progress / turn_uncertain."""

    def __init__(self, error: str, message: str) -> None:
        super().__init__(error)
        self.error = error
        self.message = message


class _StreamDropped(Exception):
    """The response headers had arrived — the turn reached the Hearth — and then
    the connection dropped mid-stream."""


class _ResultUncertain(Exception):
    """The Hearth's own canonical turn_result said `uncertain` (its stream from
    Letta was lost; it is recovering the turn), or the stream ended without a
    verified result at all. `sentence`: the Hearth's own plain sentence for
    the failure, when its error event carried one; `ended`: that sentence's
    category says the run itself ended (_ENDED_CATEGORIES)."""

    def __init__(self, detail: str, sentence: str | None = None,
                 ended: bool = False) -> None:
        super().__init__(detail)
        self.sentence = sentence
        self.ended = ended


async def _read_turn(r: httpx.Response) -> str:
    """Consume one converse SSE stream and return the turn's final text.

    Accumulate the FULL text of EVERY assistant message in this turn, keyed by
    message_id in first-seen order. Each assistant_message event carries the
    accumulated text of ONE message (the dispatcher keys its own accumulator by
    message_id), so last-write-wins would keep only the LAST message and
    silently drop the rest — e.g. the speech before a tool call on a
    multi-message turn (deep-scan BUG-04). The canonical turn_result carries the
    verified text of the whole turn."""
    final_text: str | None = None
    result_status: str | None = None
    deferred_error: str | None = None
    sentence: str | None = None      # the Hearth's own words for the failure
    ended = False
    async for line in r.aiter_lines():
        if not line.startswith("data: "):
            continue
        try:
            event = json.loads(line[6:])
        except json.JSONDecodeError:
            continue
        evt_type = event.get("event_type")
        if evt_type == "turn_result":
            result_status = event.get("status")
            if result_status == "completed" and event.get("persisted") is True:
                final_text = event.get("canonical_final_text") or ""
        elif evt_type == "error":
            err = event.get("content") or "stream error"
            # An agent_busy error event is the lease-race (the being
            # just began an autonomous-day turn) — a BUSY condition, not
            # an unreachable Hearth. Reply with the honest busy note,
            # never the scarier "trouble reaching the Hearth" (deep-scan
            # BUG-41).
            if err.startswith("agent_busy"):
                raise HearthBusy()
            # Any OTHER error (ERR-A's redacted "internal error during turn…")
            # is held until the canonical turn_result says what became of the
            # turn (OCT-02, Codex round 3, finding 5).
            deferred_error = deferred_error or err
            # O2-05: beside the redacted `content`, the Hearth names what kind
            # of failure this was and says it in one fixed sentence. Kept (the
            # first one) for the human; `content` is never shown.
            if sentence is None:
                sentence = _house_sentence(event.get("explanation"))
                ended = (sentence is not None
                         and event.get("category") in _ENDED_CATEGORIES)
    if final_text is not None:
        return final_text
    if result_status == "failed":
        # A DEFINITE failure: nothing will be recovered for this turn.
        if sentence:
            raise HearthSaid(sentence)
        raise HearthUnavailable(deferred_error or "turn failed")
    # `uncertain` (the Hearth is recovering it), or no verified result at all:
    # the turn may still complete — ask again for the SAME turn.
    raise _ResultUncertain(deferred_error or "turn result was not verified",
                           sentence, ended)


async def _converse_once(
    http: httpx.AsyncClient, being: str, message: str, turn_id: str,
) -> str:
    """ONE POST of this turn_id to /api/converse."""
    try:
        async with http.stream(
            "POST",
            f"{HEARTH_URL}/api/converse",
            json={"being": being, "conversation": "primary",
                  "turn_id": turn_id, "message": message},
            timeout=HEARTH_STREAM_TIMEOUT,
        ) as r:
            if r.status_code == 409:
                refusal = _refusal_body(await r.aread())
                error = refusal.get("error")
                if error in _RECOVERY_ERRORS:
                    raise _Recovering(str(error), str(refusal.get("message") or ""))
                if error in ("model_not_running", "model_loading"):
                    # Nothing was sent and waiting will not start or finish
                    # loading a model: the Hearth's sentence names the model
                    # and the remedy. (Without a usable sentence this stays
                    # the ordinary busy path.)
                    said = _house_sentence(refusal.get("message"))
                    if said:
                        raise HearthSaid(said)
                raise _Busy()
            if r.status_code == 503:
                # The lease_unprovable refusal (server.py: "Nothing was sent —
                # try again in a moment") is a BUSY-shaped condition, not an
                # unreachable Hearth: the turn-coordination check could not be
                # proven, nothing was dispatched, and the honest answer is the
                # softer busy note — the same copy correction already made for
                # the agent_busy error event (deep-scan BUG-41). Keyed on the
                # error field, so any OTHER 503 stays Unavailable. HearthBusy
                # answers now, it does not retry.
                refusal = _refusal_body(await r.aread())
                if refusal.get("error") == "lease_unprovable":
                    raise HearthBusy()
                raise HearthUnavailable("status 503")
            if r.status_code != 200:
                raise HearthUnavailable(f"status {r.status_code}")
            try:
                return await _read_turn(r)
            except httpx.ReadTimeout:
                raise
            except httpx.RequestError as e:
                # The headers had arrived: this turn reached the Hearth, which
                # keeps it (and its answer) under this turn_id. Re-ask for the
                # SAME turn rather than minting a new one (OCT-02, Grok G3).
                raise _StreamDropped() from e
    except httpx.ReadTimeout as e:
        # ReadTimeout ONLY: the connection was up and streaming — the bridge
        # gave up READING, not the Hearth executing. The turn keeps running
        # server-side and its reply lands in the shared history. Connect/other
        # timeouts stay HearthUnavailable (genuinely can't reach it). The
        # timeout VALUE stays as-is (long turns are legitimate) — only the
        # failure copy changes.
        raise HearthStillWorking() from e
    except (httpx.RequestError, httpx.HTTPError) as e:
        # OCT-04: never embed the transport error's text (an HTTP parser
        # error quotes the bytes it rejected); it stays the __cause__, which
        # only the opt-in raw diagnostics line ever prints.
        raise HearthUnavailable(f"transport error ({type(e).__name__})") from e


async def converse_with_hearth(
    http: httpx.AsyncClient,
    being: str,
    message: str,
    turn_id: str | None = None,
    retried: bool = False,
) -> str:
    """POST to /api/converse, consume the SSE stream, return final text.

    Every retry re-sends the SAME turn_id: the Hearth replays a completed
    turn's stored answer and never generates a turn twice.
    - 409 agent_busy (or any other refusal): wait BUSY_RETRY_DELAY, retry
      once, then HearthBusy.
    - 409 turn_unresolved / turn_in_progress / turn_uncertain, a stream that
      dropped AFTER the response headers (the turn had reached the Hearth), the
      Hearth's own turn_result `uncertain` (a generic error event before it is
      held until that result), or a stream with no verified result: retry on
      TURN_RECOVERY_DELAYS; past that bound, HearthRecovering (with the
      server's own sentence) for turn_unresolved, else HearthStillWorking. A
      definite `failed` result is HearthUnavailable at once.
    - A failure the Hearth explained (its error event's plain sentence):
      HearthSaid with that sentence — at once for a definite `failed` result
      or a category that says the run itself ended, and otherwise wherever
      this turn would have ended in a generic line (the retry bound, a busy
      answer to the re-ask). 409 model_not_running: HearthSaid at once.
    - 503 lease_unprovable: HearthBusy. A connect failure or any other error:
      HearthUnavailable. The bridge's own read timeout: HearthStillWorking.
    """
    turn_id = turn_id or str(uuid.uuid4())
    busy_retried = retried
    recovery = iter(TURN_RECOVERY_DELAYS)
    said: str | None = None     # the Hearth's own sentence for THIS turn's failure
    while True:
        try:
            return await _converse_once(http, being, message, turn_id)
        except _Busy:
            if said:
                # This turn already failed with the Hearth's own explanation;
                # the re-ask met a refusal that is not about recovering it.
                raise HearthSaid(said) from None
            if busy_retried:
                raise HearthBusy() from None
            busy_retried = True
            logger.info("hearth busy; waiting %ds before retry", BUSY_RETRY_DELAY)
            await asyncio.sleep(BUSY_RETRY_DELAY)
            continue
        except _Recovering as rec:
            delay = next(recovery, None)
            if delay is None:
                if rec.error == "turn_unresolved":
                    raise HearthRecovering(rec.message) from None
                if said:
                    raise HearthSaid(said) from None
                raise HearthStillWorking() from None
            logger.info("hearth is recovering this turn (%s); asking again for "
                        "the same turn in %ds", rec.error, delay)
        except _StreamDropped:
            delay = next(recovery, None)
            if delay is None:
                if said:
                    raise HearthSaid(said) from None
                raise HearthStillWorking() from None
            logger.info("the stream to the hearth dropped mid-turn; asking again "
                        "for the same turn in %ds", delay)
        except _ResultUncertain as unsure:
            said = said or unsure.sentence
            if unsure.sentence and unsure.ended:
                # The run itself ended in failure: nothing will be recovered.
                raise HearthSaid(unsure.sentence) from None
            delay = next(recovery, None)
            if delay is None:
                if said:
                    raise HearthSaid(said) from None
                raise HearthStillWorking() from None
            logger.info("the hearth reported this turn uncertain (it is recovering "
                        "it); asking again for the same turn in %ds", delay)
        await asyncio.sleep(delay)


# --- Update handling ------------------------------------------------------

async def handle_update(
    http: httpx.AsyncClient,
    config: dict,
    update: dict,
    segmenter: pysbd.Segmenter,
) -> None:
    """Handle one Telegram update. Routes only messages from the configured
    chat_id; all others are silently dropped."""
    msg = update.get("message")
    if not msg:
        return
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    if chat_id != config["chat_id"]:
        # Unknown sender — silently ignore. The bot is private.
        logger.info("dropped message from unconfigured chat_id")
        return
    text = (msg.get("text") or "").strip()
    if not text:
        # Non-text message (photo, voice, sticker, document, etc.). The bridge
        # is text-only, but dropping SILENTLY reads to the Steward as being
        # ignored by the being — a relationship failure wearing the costume of
        # a missing feature. Answer honestly instead, from the bridge itself:
        # the being is never woken and never sees this, so it is the bridge
        # speaking, not the being.
        kind = _non_text_kind(msg)
        logger.info("received non-text message (%s); answering with a refusal", kind)
        await tg_call(
            http, config["token"], "sendMessage",
            chat_id=chat_id,
            text=(f"(The Hearth here — I can only pass along text right now, "
                  f"so your {kind} didn't reach them. If you want them to see "
                  f"an image, drop it in their Images folder and tell them "
                  f"the filename.)"),
        )
        return

    logger.info("received message (%d chars) from configured chat", len(text))

    # 1. Instant "heard you" — typing action before anything else.
    await send_typing(http, config["token"], chat_id)

    # 2. Background typing loop while Hearth generates.
    typing_task = asyncio.create_task(
        typing_loop(http, config["token"], chat_id),
    )

    response: str | None = None
    try:
        try:
            response = await converse_with_hearth(
                http, config["being"], text,
            )
        except HearthBusy:
            response = BUSY_REPLY
        except HearthRecovering as e:
            logger.info("hearth still recovering the previous answer; telling the human")
            response = e.message
        except HearthStillWorking:
            logger.info("stream read timed out; turn continues server-side")
            response = STILL_WORKING_REPLY
        except HearthSaid as e:
            # The Hearth's own fixed sentence (never transport text, OCT-04),
            # in the house's voice. The log line carries no part of it.
            logger.info("the hearth explained why this turn did not complete; "
                        "passing its sentence on")
            response = HOUSE_PREFIX + e.sentence
        except HearthUnavailable as e:
            # OCT-04: metadata only — the cause's TYPE and a ref; any text
            # (an HTTP parser error quotes the bytes it rejected) only on the
            # opt-in raw line.
            ref = error_surface.new_ref()
            cause = e.__cause__
            logger.warning("hearth unavailable (%s) [ref=%s]",
                           type(cause).__name__ if cause else "no transport cause",
                           ref)
            error_surface.log_raw(logger, ref, e)
            response = UNAVAILABLE_REPLY
        except Exception as e:
            error_surface.log_error(logger, error_surface.new_ref(), e,
                                    stage="telegram_converse",
                                    being=config.get("being"))
            response = ERROR_REPLY
    finally:
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass

    if not response:
        response = SILENT_TURN_REPLY

    chunks = split_for_telegram(response, segmenter)
    for chunk in chunks:
        await send_message(http, config["token"], chat_id, chunk)
    logger.info("replied with %d chunk(s)", len(chunks))


async def _poll_and_dispatch(
    http: httpx.AsyncClient,
    config: dict,
    segmenter: pysbd.Segmenter,
    offset: int,
) -> int | None:
    """Run ONE long-poll + dispatch cycle.

    Returns the (possibly advanced) offset to continue from, or None to signal
    that the poll FAILED and the caller should back off before retrying. A quiet
    long-poll (no new messages) returns the UNCHANGED offset — not None — so a
    normal idle bridge never pauses; only a genuine failure triggers the
    backoff. This is the seam that fixes the hot-spin (deep-scan BUG-39):
    poll_updates returns None on a swallowed failure and [] on a quiet poll, and
    only None maps to the backoff signal.
    """
    updates = await poll_updates(http, config["token"], offset)
    if updates is None:
        return None
    for update in updates:
        offset = max(offset, int(update.get("update_id", 0)) + 1)
        try:
            await handle_update(http, config, update, segmenter)
        except Exception as e:
            # OCT-04: metadata only — the exception's text (and the update's
            # own fields) can carry the Steward's message.
            error_surface.log_error(logger, error_surface.new_ref(), e,
                                    stage="telegram_handler",
                                    being=config.get("being"))
    return offset


# --- Hearth health probe at startup ---------------------------------------

async def wait_for_hearth(http: httpx.AsyncClient, max_wait: int) -> bool:
    """Wait briefly for Hearth to be reachable. Returns True if it came up.

    If Hearth never comes up within max_wait seconds, log and continue —
    the bridge will surface "Hearth unavailable" per-message until the
    server actually starts.
    """
    loop = asyncio.get_event_loop()
    start = loop.time()
    while loop.time() - start < max_wait:
        try:
            r = await http.get(f"{HEARTH_URL}/api/health", timeout=2)
            if r.status_code == 200:
                logger.info("hearth is reachable")
                return True
        except Exception:
            pass
        await asyncio.sleep(2)
    logger.warning(
        "hearth not reachable after %ds; continuing anyway", max_wait,
    )
    return False


# --- Main -----------------------------------------------------------------

async def run() -> None:
    config = load_config()
    # AGENTS.md §2.1: never log token or agent_id.
    logger.info("hearth-telegram bridge starting for being %r", config["being"])

    segmenter = pysbd.Segmenter(language="en", clean=False)

    async with httpx.AsyncClient(timeout=None) as http:
        await wait_for_hearth(http, HEARTH_STARTUP_WAIT)

        try:
            offset = await get_initial_offset(http, config["token"])
            logger.info(
                "initial telegram offset: %d (backlog skipped)", offset,
            )
        except Exception as e:
            # OCT-04: the exception TYPE + a ref; its text (which can quote a
            # foreign update field) only on the opt-in raw line.
            ref = error_surface.new_ref()
            logger.warning("could not get initial offset (%s) [ref=%s]; "
                           "starting from 0", type(e).__name__, ref)
            error_surface.log_raw(logger, ref, e)
            offset = 0

        while True:
            try:
                new_offset = await _poll_and_dispatch(
                    http, config, segmenter, offset,
                )
            except Exception as e:
                # Unexpected error escaping the cycle — back off rather than
                # spin (poll_updates itself no longer raises; this is defence
                # in depth). OCT-04: metadata only — a foreign update field
                # can ride in the exception's text.
                error_surface.log_error(logger, error_surface.new_ref(), e,
                                        stage="telegram_poll",
                                        being=config.get("being"),
                                        context={"backoff_s": POLL_ERROR_BACKOFF})
                await asyncio.sleep(POLL_ERROR_BACKOFF)
                continue
            if new_offset is None:
                # The poll FAILED (bad token, dual-instance 409, Hearth/Telegram
                # unreachable). Back off so a persistent failure can't hot-spin
                # against api.telegram.org and the journal (deep-scan BUG-39). A
                # quiet poll returns a real offset, so an idle bridge never
                # pauses here.
                await asyncio.sleep(POLL_ERROR_BACKOFF)
                continue
            offset = new_offset


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Telegram bot tokens are embedded in the Telegram API URL path
    # (/bot<TOKEN>/<method>). httpx and httpcore log request URLs at
    # INFO. Silence them to keep tokens out of stdout / journald
    # (AGENTS.md §2.1).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("shutting down on keyboard interrupt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
