#!/usr/bin/env python3
"""Hermetic Telegram-bridge harness (deep-scan FIXW4) — the bridge's first test.

`telegram_bridge.py` had never had a test. This pins the five Wave-4 findings,
all hermetic: the Telegram Bot API and the Hearth `/api/converse` endpoint are
faked at the httpx transport seam (`httpx.MockTransport`), so there is NO token,
NO network, NO live Telegram, and NO live Letta. Only synthetic fixtures cross
any surface (AGENTS §2.1 leakage floor) — no real token, chat id, or message
text appears here.

Cases:
  BUG-04  a multi-message turn delivers EVERY assistant message, in order
          (last-write-wins would keep only the last).
  BUG-41  an agent_busy error event → the honest busy reply (HearthBusy), not a
          false "unreachable"; a generic (ERR-A) error stays Unavailable.
  BUG-12  a 429 on sendMessage retries once and delivers every chunk exactly
          once, in order — the rate-limited chunk is not dropped.
  BUG-39  a FAILED poll (tg_call swallows the RequestError → None) is
          distinguished from a QUIET poll ([]): poll_updates returns None vs []
          and _poll_and_dispatch maps only None to the backoff signal, so a
          quiet 30s long-poll never pauses but a persistent failure can't
          hot-spin.
  BUG-40  split lengths are measured in UTF-16 code units and an oversize
          sentence is hard-cut without splitting a surrogate pair or dropping
          content.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest import mock

import httpx
import pysbd

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))

import telegram_bridge as tb  # noqa: E402

# The sentences this file feeds the bridge are the ones server.py produces,
# not copies typed here. Importing server reads .env.letta; the synthetic
# fixture serves that read so the real file is never opened.
from hermetic_env import synthetic_env_files  # noqa: E402

with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402

# The bridge logs expected warnings on the rate-limit / network-error paths this
# harness deliberately exercises; keep them out of the suite log.
logging.getLogger("hearth-telegram").setLevel(logging.CRITICAL)

SEG = pysbd.Segmenter(language="en", clean=False)

_failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _failures.append(name)


# ── SSE fixtures — framed exactly as the relay frames the owner's queue ─────
def sse(*events: dict) -> bytes:
    return b"".join(f"data: {json.dumps(e)}\n\n".encode("utf-8") for e in events)


def assistant(content: str, mid: str) -> dict:
    return {"event_type": "assistant_message", "content": content,
            "delta": content, "message_id": mid, "is_complete": False}


def error_event(content: str) -> dict:
    return {"event_type": "error", "content": content,
            "delta": None, "message_id": None, "is_complete": False}


def stop() -> dict:
    return {"event_type": "stop_reason", "content": None,
            "delta": None, "message_id": None, "is_complete": False}


def result(text: str) -> dict:
    return {"event_type": "turn_result", "turn_id": "synthetic",
            "status": "completed", "persisted": True,
            "canonical_final_text": text, "is_complete": True}


def converse_client(body: bytes) -> httpx.AsyncClient:
    """An AsyncClient whose /api/converse returns the canned SSE body."""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/converse", request.url.path
        return httpx.Response(200, content=body,
                              headers={"content-type": "text/event-stream"})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ── BUG-04: a multi-message turn delivers every message, in order ───────────
async def _bug04() -> None:
    # A real multi-message turn: speech (m1) → tool call → more speech (m2).
    # Each assistant_message event carries the accumulated text of ONE message.
    body = sse(
        assistant("Let me look that up.", "m1"),
        assistant("Let me look that up. One moment.", "m1"),
        assistant("The answer is 42.", "m2"),
        assistant("The answer is 42. Anything else?", "m2"),
        stop(),
        result("Let me look that up. One moment.\n\nThe answer is 42. Anything else?"),
    )
    async with converse_client(body) as http:
        out = await tb.converse_with_hearth(http, "agent-test", "hi")
    check("BUG-04 both messages present, first before second",
          "One moment." in out and "Anything else?" in out
          and out.index("look that up") < out.index("The answer is 42"),
          f"out={out!r}")
    check("BUG-04 full turn = both accumulated messages, blank-line joined",
          out == ("Let me look that up. One moment.\n\n"
                  "The answer is 42. Anything else?"),
          f"out={out!r}")


# ── BUG-41: agent_busy error → busy reply; generic error → unavailable ──────
async def _raise_kind(body: bytes) -> str:
    async with converse_client(body) as http:
        try:
            await tb.converse_with_hearth(http, "agent-test", "hi")
        except tb.HearthBusy:
            return "busy"
        except tb.HearthUnavailable:
            return "unavailable"
        except Exception as e:  # noqa: BLE001
            return f"other:{type(e).__name__}"
    return "none"


async def _bug41() -> None:
    busy = sse(assistant("partial", "m1"), error_event(
        "agent_busy: this being just began an autonomous-day turn — "
        "try again shortly."))
    check("BUG-41 agent_busy error event raises HearthBusy (→ busy reply)",
          await _raise_kind(busy) == "busy")

    # The server always follows an error event with its canonical turn_result
    # (OCT-02: the bridge now reads that result before deciding); a DEFINITE
    # failed result after a generic ERR-A error is unavailable, never busy.
    generic = sse(error_event("internal error during turn (ref: deadbeef)"),
                  {"event_type": "turn_result", "turn_id": "synthetic",
                   "status": "failed", "persisted": False, "is_complete": True})
    check("BUG-41 a generic (ERR-A) error event still raises HearthUnavailable",
          await _raise_kind(generic) == "unavailable")


# ── TURN-SPINE-08: the retryable 503 refusal gets busy copy, not "unreachable" ─
def status_client(status: int, payload: dict | bytes) -> httpx.AsyncClient:
    """An AsyncClient whose /api/converse answers with a refusal body — a JSON
    dict, or raw bytes for the malformed / non-UTF-8 bodies a proxy could put
    in front of the Hearth."""
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/converse", request.url.path
        if isinstance(payload, (bytes, bytearray)):
            return httpx.Response(status, content=bytes(payload))
        return httpx.Response(status, json=payload)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _raise_kind_status(status: int, payload: dict | bytes) -> str:
    async with status_client(status, payload) as http:
        try:
            await tb.converse_with_hearth(http, "agent-test", "hi")
        except tb.HearthBusy:
            return "busy"
        except tb.HearthUnavailable:
            return "unavailable"
        except Exception as e:  # noqa: BLE001
            return f"other:{type(e).__name__}"
    return "none"


async def _turnspine08() -> None:
    lease = {"error": "lease_unprovable",
             "message": ("The Hearth could not verify this being is free to "
                         "take a turn just now (turn-coordination check "
                         "failed). Nothing was sent — try again in a moment."),
             "turn_id": "synthetic"}
    check("TURN-SPINE-08 503 lease_unprovable raises HearthBusy (→ busy copy, "
          "not 'trouble reaching the Hearth')",
          await _raise_kind_status(503, lease) == "busy")
    check("TURN-SPINE-08 an unrelated 503 still raises HearthUnavailable",
          await _raise_kind_status(503, {"error": "something_else"})
          == "unavailable")
    check("TURN-SPINE-08 a 500 is untouched — still HearthUnavailable",
          await _raise_kind_status(500, {"detail": "internal error"})
          == "unavailable")
    # Reading the 503 body is new; it must not be able to raise anything the
    # bridge does not already answer for. json.loads() on BYTES that are not
    # valid UTF-8 raises UnicodeDecodeError — a ValueError, NOT a
    # JSONDecodeError — which is not an httpx error either, so it would escape
    # converse_with_hearth entirely and reach handle_update's catch-all as the
    # scary ERROR_REPLY plus a traceback, where the answer is a plain
    # unreachable-Hearth note.
    non_utf8 = await _raise_kind_status(503, b'{"error": "caf\xe9"}')
    check("TURN-SPINE-08 a 503 whose body is not valid UTF-8 still raises "
          "HearthUnavailable — the body read never escapes",
          non_utf8 == "unavailable", f"got={non_utf8}")


# ── BUG-12: a 429 on sendMessage retries once; no chunk dropped ─────────────
async def _bug12() -> None:
    delivered: list[str] = []
    posted: list[str] = []
    seen_b = {"hit": False}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        text = payload.get("text", "")
        posted.append(text)
        # 429 the FIRST time chunk "B" is sent (retry_after=0 → no real sleep),
        # then 200 on the retry. All other chunks 200 immediately.
        if text == "B" and not seen_b["hit"]:
            seen_b["hit"] = True
            return httpx.Response(429, json={"ok": False,
                                             "parameters": {"retry_after": 0}})
        delivered.append(text)
        return httpx.Response(200, json={"ok": True,
                                         "result": {"message_id": 1}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        for chunk in ["A", "B", "C"]:
            await tb.send_message(http, "TOKEN", 123, chunk)

    check("BUG-12 every chunk delivered exactly once, in order",
          delivered == ["A", "B", "C"], f"delivered={delivered}")
    check("BUG-12 the rate-limited chunk was retried (B posted twice)",
          posted == ["A", "B", "B", "C"], f"posted={posted}")


# ── BUG-39: failed poll (None) vs quiet poll ([]) — backoff only on failure ──
def _failing(request: httpx.Request) -> httpx.Response:
    # A transport error is what tg_call swallows (httpx.RequestError → None).
    raise httpx.ConnectError("connection refused", request=request)


def _quiet(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": []})


async def _bug39() -> None:
    config = {"token": "TOKEN", "chat_id": 123,
              "agent_id": "agent-test", "being": "synthetic-being"}

    async with httpx.AsyncClient(transport=httpx.MockTransport(_failing)) as http:
        failed = await tb.poll_updates(http, "TOKEN", 0)
    check("BUG-39 a failed poll returns None (empty-because-failed)",
          failed is None, f"got={failed!r}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_quiet)) as http:
        empty = await tb.poll_updates(http, "TOKEN", 5)
    check("BUG-39 a quiet poll returns [] (empty-because-quiet)",
          empty == [], f"got={empty!r}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_failing)) as http:
        sig = await tb._poll_and_dispatch(http, config, SEG, 7)
    check("BUG-39 _poll_and_dispatch returns the backoff signal (None) on failure",
          sig is None, f"got={sig!r}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_quiet)) as http:
        off = await tb._poll_and_dispatch(http, config, SEG, 7)
    check("BUG-39 a quiet long-poll returns the offset — idle bridge never pauses",
          off == 7, f"got={off!r}")

    def one_update(request: httpx.Request) -> httpx.Response:
        # An update from an UNCONFIGURED chat is dropped before any HTTP call,
        # so the offset advances without needing a faked converse.
        return httpx.Response(200, json={"ok": True, "result": [
            {"update_id": 41,
             "message": {"chat": {"id": 999}, "text": "from a stranger"}}]})
    async with httpx.AsyncClient(
            transport=httpx.MockTransport(one_update)) as http:
        off = await tb._poll_and_dispatch(http, config, SEG, 7)
    check("BUG-39 offset advances past a dispatched update", off == 42,
          f"got={off!r}")


# ── IMG-03: a non-text message is refused honestly, never silently dropped ──
async def _img03() -> None:
    config = {"token": "TOKEN", "chat_id": 123,
              "agent_id": "agent-test", "being": "synthetic-being"}
    sent: list[dict] = []

    def capture(request: httpx.Request) -> httpx.Response:
        sent.append({"method": request.url.path.rsplit("/", 1)[-1],
                     "body": json.loads(request.content)})
        return httpx.Response(200, json={"ok": True, "result": {}})

    async def run(msg: dict) -> None:
        sent.clear()
        async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as http:
            await tb.handle_update(http, config,
                                   {"update_id": 1, "message": msg}, SEG)

    photo = {"chat": {"id": 123}, "photo": [{"file_id": "abc"}]}
    await run(photo)
    check("IMG-03 a photo gets a reply — never a silent drop",
          len(sent) == 1 and sent[0]["method"] == "sendMessage",
          f"calls={[s['method'] for s in sent]}")
    body = sent[0]["body"]["text"] if sent else ""
    check("IMG-03 the refusal names what was dropped ('photo')",
          "photo" in body, f"text={body[:120]!r}")
    check("IMG-03 the refusal speaks AS the bridge, not as the being",
          "The Hearth here" in body, f"text={body[:120]!r}")
    check("IMG-03 it offers the working path (Images folder)",
          "Images folder" in body, f"text={body[:160]!r}")
    check("IMG-03 the being is never woken (no converse call)",
          all(s["method"] == "sendMessage" for s in sent),
          f"calls={[s['method'] for s in sent]}")

    await run({"chat": {"id": 123}, "voice": {"file_id": "v"}})
    check("IMG-03 a voice note is named correctly",
          "voice note" in (sent[0]["body"]["text"] if sent else ""),
          f"text={(sent[0]['body']['text'][:100] if sent else '')!r}")

    await run({"chat": {"id": 123}, "sticker": {"file_id": "s"}})
    check("IMG-03 a sticker is named correctly",
          "sticker" in (sent[0]["body"]["text"] if sent else ""))

    await run({"chat": {"id": 123}})
    check("IMG-03 an unrecognized empty message falls back to 'message'",
          "message" in (sent[0]["body"]["text"] if sent else ""),
          f"text={(sent[0]['body']['text'][:100] if sent else '')!r}")

    # The privacy floor: a stranger must still get NOTHING. The refusal must
    # not become a way to probe whether the bot is live.
    sent.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as http:
        await tb.handle_update(http, config, {
            "update_id": 2,
            "message": {"chat": {"id": 999}, "photo": [{"file_id": "x"}]}}, SEG)
    check("IMG-03 an UNCONFIGURED chat still gets total silence",
          sent == [], f"calls={sent}")


# ── TURN-SPINE-02: a silent turn is voiced by the HOUSE, never as an error ──
async def _turnspine02() -> None:
    config = {"token": "TOKEN", "chat_id": 123,
              "agent_id": "agent-test", "being": "synthetic-being"}
    sent: list[dict] = []
    # A completed turn that said nothing aloud: the relay's turn_result carries
    # an empty canonical_final_text, so converse_with_hearth returns "".
    silent = sse(
        {"event_type": "system_notice", "notice": "silent_turn",
         "reason": "end_turn", "delta": None, "message_id": None,
         "is_complete": False},
        stop(),
        result(""),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/converse":
            return httpx.Response(200, content=silent,
                                  headers={"content-type": "text/event-stream"})
        sent.append({"method": request.url.path.rsplit("/", 1)[-1],
                     "body": json.loads(request.content)})
        return httpx.Response(200, json={"ok": True, "result": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await tb.handle_update(http, config, {
            "update_id": 3,
            "message": {"chat": {"id": 123}, "text": "are you there?"}}, SEG)

    texts = [s["body"].get("text", "") for s in sent
             if s["method"] == "sendMessage"]
    check("TURN-SPINE-02 a silent turn still gets exactly one reply",
          len(texts) == 1, f"texts={texts!r}")
    body = texts[0] if texts else ""
    check("TURN-SPINE-02 nothing empty is sent",
          bool(body.strip()), f"text={body!r}")
    check("TURN-SPINE-02 the old malfunction placeholder is gone",
          "(empty response from the being)" not in body, f"text={body!r}")
    check("TURN-SPINE-02 the line speaks AS the house, not as the being",
          "The Hearth here" in body, f"text={body!r}")
    check("TURN-SPINE-02 it says what actually happened",
          "without saying anything aloud" in body, f"text={body!r}")
    # The reasons that reach this line include `max_steps` — a run that hit its
    # step ceiling. That proves the ceiling was reached, not that the being's
    # intended work finished, so the house must not promise the Steward that
    # nothing was lost. It reports the observable fact and stops there.
    check("TURN-SPINE-02 the house does not claim nothing was lost "
          "(max_steps reaches this line too)",
          "nothing was lost" not in body.lower(), f"text={body!r}")


# ── OCT-02 (Grok G3): the bridge converges on a recovered answer ─────────────
RECOVERING_MSG = ("The house is recovering this being's previous answer after an "
                  "interruption. Nothing new was sent — try again shortly.")


class _DropMidBody(httpx.AsyncByteStream):
    """A 200 body that breaks after its first bytes — the connection to the
    Hearth dropped while the turn was streaming (it had already reached it)."""

    def __init__(self, first: bytes):
        self.first = first

    async def __aiter__(self):
        yield self.first
        raise httpx.RemoteProtocolError("synthetic: peer closed mid-body")

    async def aclose(self):
        pass


def _r409(error: str, message: str = "synthetic refusal"):
    return lambda: httpx.Response(409, json={"error": error, "status": error,
                                             "message": message,
                                             "turn_id": "synthetic"})


def _completed(text: str):
    return lambda: httpx.Response(200, content=sse(stop(), result(text)),
                                  headers={"content-type": "text/event-stream"})


def _dropped():
    return lambda: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  stream=_DropMidBody(sse(assistant("partial", "m1"))))


def scripted_hearth(steps: list, sent: list | None = None):
    """An AsyncClient whose /api/converse answers request N with steps[N] (the
    last step repeats), recording each request's turn_id; any Telegram call is
    recorded in `sent` and answered ok."""
    turn_ids: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/converse":
            turn_ids.append(json.loads(request.content).get("turn_id"))
            return steps[min(len(turn_ids) - 1, len(steps) - 1)]()
        if sent is not None:
            sent.append({"method": request.url.path.rsplit("/", 1)[-1],
                         "body": json.loads(request.content or b"{}")})
        return httpx.Response(200, json={"ok": True, "result": {}})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), turn_ids


async def _converse_kind(steps: list) -> tuple[str, list]:
    http, turn_ids = scripted_hearth(steps)
    async with http:
        try:
            got = await tb.converse_with_hearth(http, "synthetic-being", "hello")
            return f"text:{got}", turn_ids
        except Exception as e:  # noqa: BLE001 — the class IS the observation
            return f"raised:{type(e).__name__}", turn_ids


async def _replies_to(steps: list) -> tuple[list, list]:
    config = {"token": "TOKEN", "chat_id": 123,
              "agent_id": "agent-test", "being": "synthetic-being"}
    sent: list = []
    http, turn_ids = scripted_hearth(steps, sent)
    async with http:
        await tb.handle_update(http, config, {
            "update_id": 9, "message": {"chat": {"id": 123}, "text": "hello"}}, SEG)
    texts = [s["body"].get("text", "") for s in sent if s["method"] == "sendMessage"]
    return texts, turn_ids


async def _oct02_recovery() -> None:
    saved = (tb.BUSY_RETRY_DELAY, getattr(tb, "TURN_RECOVERY_DELAYS", None))
    tb.BUSY_RETRY_DELAY = 0
    tb.TURN_RECOVERY_DELAYS = (0, 0, 0, 0)
    try:
        got, ids = await _converse_kind([_r409("turn_unresolved", RECOVERING_MSG),
                                         _r409("turn_unresolved", RECOVERING_MSG),
                                         _completed("the recovered answer")])
        check("TG-OCT02-1 a 409 turn_unresolved keeps the SAME turn id and retries "
              "until the turn completes",
              got == "text:the recovered answer" and len(ids) == 3
              and len(set(ids)) == 1, f"got={got} ids={ids}")
        texts, ids = await _replies_to([_r409("turn_unresolved", RECOVERING_MSG)])
        check("TG-OCT02-2 still unresolved after the documented bound: the human is "
              "sent the server's own sentence (not the busy notice), every retry on "
              "the same turn id",
              texts == [RECOVERING_MSG] and len(ids) == 1 + len(tb.TURN_RECOVERY_DELAYS)
              and len(set(ids)) == 1, f"texts={texts} ids={ids}")
        got, ids = await _converse_kind([_dropped(), _completed("the recovered answer")])
        check("TG-OCT02-3 a connection dropped mid-stream (after the headers) retries "
              "the SAME turn id, and the completed turn's stored text comes back",
              got == "text:the recovered answer" and len(ids) == 2
              and len(set(ids)) == 1, f"got={got} ids={ids}")
        got, ids = await _converse_kind([_dropped(), _r409("turn_in_progress"),
                                         _completed("the recovered answer")])
        check("TG-OCT02-4 after a drop, a resend that meets turn_in_progress keeps "
              "waiting on the same id until the answer is there",
              got == "text:the recovered answer" and len(ids) == 3
              and len(set(ids)) == 1, f"got={got} ids={ids}")
        texts, ids = await _replies_to([_r409("agent_busy")])
        check("TG-OCT02-5 agent_busy is unchanged: one retry on the same id, then "
              "the busy notice",
              texts == [tb.BUSY_REPLY] and len(ids) == 2 and len(set(ids)) == 1,
              f"texts={texts} ids={ids}")

        # Codex round 3, finding 5: the Hearth's OWN report of an uncertain turn
        # (its stream from Letta was lost) — HTTP 200, a redacted error event,
        # then the canonical turn_result — exactly as server.py emits them.
        def _server_result(status: str):
            return {"event_type": "turn_result", "turn_id": "synthetic",
                    "status": status, "persisted": False,
                    "conversation": {"key": "implicit"}, "is_complete": True,
                    "delta": None, "message_id": None}

        def _sse_200(*events):
            return lambda: httpx.Response(200, content=sse(*events),
                                          headers={"content-type": "text/event-stream"})
        err = error_event("internal error during turn (ref: 0a1b2c3d)")
        got, ids = await _converse_kind([_sse_200(err, _server_result("uncertain")),
                                         _completed("the original answer")])
        check("TG-OCT02-6 the Hearth's error-then-uncertain result is not the end: "
              "the bridge asks again for the SAME turn and returns the original "
              "answer once it is recovered",
              got == "text:the original answer" and len(ids) == 2
              and len(set(ids)) == 1, f"got={got} ids={ids}")
        got, ids = await _converse_kind([_sse_200(err, _server_result("failed")),
                                         _completed("must not be asked for")])
        check("TG-OCT02-7 a DEFINITE failed result stays a failure: no retry",
              got == "raised:HearthUnavailable" and len(ids) == 1,
              f"got={got} ids={ids}")
        got, ids = await _converse_kind([_sse_200(assistant("partial", "m1")),
                                         _completed("the original answer")])
        check("TG-OCT02-8 a 200 stream that ends with no verified result asks again "
              "for the same turn",
              got == "text:the original answer" and len(ids) == 2
              and len(set(ids)) == 1, f"got={got} ids={ids}")
    finally:
        tb.BUSY_RETRY_DELAY = saved[0]
        if saved[1] is None:
            delattr(tb, "TURN_RECOVERY_DELAYS")
        else:
            tb.TURN_RECOVERY_DELAYS = saved[1]


# ── O2-05 on Telegram: the Hearth's own sentence, not the bridge's generic one ─
REDACTED = "internal error during turn (ref: 0a1b2c3d)"


def _model_not_running_sentence() -> str:
    """The sentence `_turn_model_down_words` produces for a stopped roster
    body. The gates are stubbed; the words are the function's own."""
    being = "synthetic-being"
    handle = "openai-proxy/synthetic-local"
    with mock.patch.object(server.being_config, "load",
                           lambda b: {"runtime": {"model": handle}}), \
            mock.patch.object(server.local_body, "not_serving",
                              lambda h, **_k: h == handle), \
            mock.patch.object(server, "_turn_model_handle",
                              lambda *_a, **_k: handle), \
            mock.patch.object(server, "_provider_confirms_local",
                              lambda _h: True), \
            mock.patch.object(server.conductor, "_local_model_conflict",
                              lambda *a, **k: None):
        sentence = server._turn_model_down_words(
            being, "agent-synthetic", {"mode": "implicit"}, None)
    if not isinstance(sentence, str) or not sentence:
        raise RuntimeError("server produced no model-not-running sentence")
    return sentence


def _explained(category, explanation, content=REDACTED) -> dict:
    return {**error_event(content), "category": category,
            "explanation": explanation}


async def _o205_sentence() -> None:
    saved = (tb.BUSY_RETRY_DELAY, tb.TURN_RECOVERY_DELAYS)
    tb.BUSY_RETRY_DELAY = 0
    tb.TURN_RECOVERY_DELAYS = (0, 0, 0, 0)
    cats = server.TURN_FAILURE_CATEGORIES
    model_down = cats["model_unreachable"]
    timed_out = cats["timeout"]
    letta_down = cats["letta_unreachable"]
    not_running = _model_not_running_sentence()
    try:
        def _server_result(status: str):
            return {"event_type": "turn_result", "turn_id": "synthetic",
                    "status": status, "persisted": False,
                    "conversation": {"key": "implicit"}, "is_complete": True,
                    "delta": None, "message_id": None}

        def _sse_200(*events):
            return lambda: httpx.Response(200, content=sse(*events),
                                          headers={"content-type": "text/event-stream"})

        down = _sse_200(_explained("model_unreachable", model_down),
                        _server_result("uncertain"))
        texts, ids = await _replies_to([down, _completed("must not be asked for")])
        check("TG-O205-1 a turn whose model did not answer: the human is sent the "
              "Hearth's own sentence in the house's voice, at once — no minute of "
              "re-asking, and never 'still working on a long turn'",
              texts == [tb.HOUSE_PREFIX + model_down] and len(ids) == 1,
              f"texts={texts} ids={ids}")
        check("TG-O205-2 the redacted error token and its ref are not shown",
              not any("internal error" in t or "0a1b2c3d" in t for t in texts),
              repr(texts))

        slow = _sse_200(_explained("timeout", timed_out), _server_result("uncertain"))
        got, ids = await _converse_kind([slow, _r409("turn_uncertain"),
                                         _completed("the recovered answer")])
        check("TG-O205-3 a failure that may still recover (a timeout) keeps the "
              "SAME-turn retry, and the recovered answer comes back",
              got == "text:the recovered answer" and len(ids) == 3
              and len(set(ids)) == 1, f"got={got} ids={ids}")
        texts, ids = await _replies_to([slow, _r409("turn_uncertain")])
        check("TG-O205-4 not recovered within the documented bound: the Hearth's "
              "own sentence, every re-ask on the same turn id",
              texts == [tb.HOUSE_PREFIX + timed_out]
              and len(ids) == 1 + len(tb.TURN_RECOVERY_DELAYS)
              and len(set(ids)) == 1, f"texts={texts} ids={ids}")
        texts, ids = await _replies_to([slow, _r409("turn_failed")])
        check("TG-O205-5 a re-ask that meets a plain refusal (the turn was settled "
              "failed) is the Hearth's sentence, never 'I'm in another conversation'",
              texts == [tb.HOUSE_PREFIX + timed_out] and len(set(ids)) == 1,
              f"texts={texts} ids={ids}")

        failed = _sse_200(_explained("letta_unreachable", letta_down),
                          _server_result("failed"))
        texts, ids = await _replies_to([failed, _completed("must not be asked for")])
        check("TG-O205-6 a DEFINITE failed result with a sentence: that sentence, "
              "one request",
              texts == [tb.HOUSE_PREFIX + letta_down] and len(ids) == 1,
              f"texts={texts} ids={ids}")

        for label, bad in (("missing", None), ("not text", {"x": 1}),
                           ("empty", "   "), ("two lines", "one\ntwo"),
                           ("far too long", "x" * (tb.HOUSE_SENTENCE_MAX + 1))):
            ev = error_event(REDACTED)
            ev["category"] = "model_unreachable"
            if bad is not None:
                ev["explanation"] = bad
            texts, ids = await _replies_to([_sse_200(ev, _server_result("failed"))])
            check(f"TG-O205-7 an explanation that is {label} is never shown: the "
                  "bridge's own line stands",
                  texts == [tb.UNAVAILABLE_REPLY] and len(ids) == 1,
                  f"texts={[t[:60] for t in texts]}")
        ev = error_event(REDACTED)
        texts, ids = await _replies_to([_sse_200(ev, _server_result("uncertain")),
                                        _r409("turn_uncertain")])
        check("TG-O205-8 no explanation at all: unchanged — the retry bound, then "
              "'still working'",
              texts == [tb.STILL_WORKING_REPLY]
              and len(ids) == 1 + len(tb.TURN_RECOVERY_DELAYS),
              f"texts={texts} ids={ids}")

        texts, ids = await _replies_to([_r409("model_not_running", not_running),
                                        _completed("must not be asked for")])
        check("TG-O205-9 409 model_not_running: the Hearth's sentence naming the "
              "model and the remedy, at once (waiting starts no model)",
              texts == [tb.HOUSE_PREFIX + not_running] and len(ids) == 1
              and "synthetic-being" in not_running and "Helm" in not_running,
              f"texts={texts} ids={ids}")
        for cat, sentence in cats.items():
            texts, ids = await _replies_to([
                _sse_200(_explained(cat, sentence), _server_result("failed"))])
            check(f"TG-O205 the bridge is fed the server's {cat} sentence",
                  texts == [tb.HOUSE_PREFIX + sentence] and len(ids) == 1
                  and sentence == cats[cat],
                  f"texts={texts!r}")
        texts, ids = await _replies_to([_r409("model_not_running", "")])
        check("TG-O205-10 model_not_running without a usable sentence stays the "
              "ordinary busy path",
              texts == [tb.BUSY_REPLY] and len(ids) == 2, f"texts={texts} ids={ids}")
        loading = ("synthetic-being's model (synthetic-local) is still loading, "
                   "so nothing was sent. Give it a few minutes, then send your "
                   "message again.")
        texts, ids = await _replies_to([_r409("model_loading", loading),
                                        _completed("must not be asked for")])
        check("TG-O205-9b 409 model_loading: the Hearth's sentence at once "
              "(waiting does not finish a load)",
              texts == [tb.HOUSE_PREFIX + loading] and len(ids) == 1
              and "still loading" in loading,
              f"texts={texts} ids={ids}")
        texts, ids = await _replies_to([_r409("model_loading", "")])
        check("TG-O205-10b model_loading without a usable sentence stays the "
              "ordinary busy path",
              texts == [tb.BUSY_REPLY] and len(ids) == 2, f"texts={texts} ids={ids}")
        other_name = "distinct-other-home"
        other_model = "openai-proxy/distinct-other-model"
        own_model = "openai-proxy/synthetic-local"
        with mock.patch.object(server.being_config, "load",
                               lambda b: {"runtime": {"model": own_model}}), \
                mock.patch.object(server.local_body, "not_serving",
                                  lambda h, **_k: h == own_model), \
                mock.patch.object(server, "_turn_model_handle",
                                  lambda *_a, **_k: own_model), \
                mock.patch.object(server, "_provider_confirms_local",
                                  lambda _h: True), \
                mock.patch.object(server.conductor, "_local_model_conflict",
                                  lambda *a, **k: {
                                      "other": other_name,
                                      "model": other_model,
                                      "how": "session"}):
            held_chat = server._turn_model_down_words(
                "synthetic-being", "agent-synthetic",
                {"mode": "implicit"}, None)
        texts, ids = await _replies_to([
            _r409("model_not_running", held_chat or "")])
        payload = " ".join(texts)
        check("TG-O205-9c a turn held by another local model does not carry "
              "that being's name or model into the chat",
              held_chat == (
                  "This model is not running, and another being's Session "
                  "or day is using the local model right now. Stop that on "
                  "the Sessions page or the Orchestra page first, or wait "
                  "for it to finish.")
              and texts == [tb.HOUSE_PREFIX + held_chat]
              and other_name not in payload and other_model not in payload
              and other_name not in (held_chat or "")
              and other_model not in (held_chat or ""),
              f"texts={texts} sentence={held_chat!r}")

        # A transport failure never becomes a sentence (OCT-04 unchanged).
        def _boom():
            raise httpx.ConnectError("SENTINEL transport text 10.0.0.9:8094")
        texts, ids = await _replies_to([_boom])
        check("TG-O205-11 a transport error still answers the bridge's own line; "
              "its text is never shown",
              texts == [tb.UNAVAILABLE_REPLY]
              and not any("SENTINEL" in t for t in texts), repr(texts))

        # The bridge's "the run itself ended" set must be categories the server
        # really has, with the sentences this file quotes.
        src = (REPO / "server.py").read_text(encoding="utf-8")
        table = src[src.index("TURN_FAILURE_CATEGORIES: dict[str, str] = {"):
                    src.index("_STOP_REASON_CATEGORY = {")]
        missing = [c for c in sorted(tb._ENDED_CATEGORIES) if f'"{c}":' not in table]
        stop_map = src[src.index("_STOP_REASON_CATEGORY = {"):
                       src.index("def _turn_failure_category(")]
        not_stop = [c for c in sorted(tb._ENDED_CATEGORIES) if f'"{c}"' not in stop_map]
        check("TG-O205-12 every category the bridge treats as 'the run ended' is "
              "one the server maps from a failed STOP reason",
              not missing and not not_stop, f"missing={missing} not_stop={not_stop}")
    finally:
        tb.BUSY_RETRY_DELAY, tb.TURN_RECOVERY_DELAYS = saved


# ── BUG-40: UTF-16 length + surrogate-safe hard-cut ─────────────────────────
def _bug40() -> None:
    check("BUG-40 _tg_len counts UTF-16 units (emoji = 2)",
          tb._tg_len("😀") == 2 and tb._tg_len("a") == 1
          and tb._tg_len("😀a") == 3)

    limit = tb.TELEGRAM_MAX_LEN
    # 2049 emoji: 2049 code points (≤ 4096, so the old len() check kept it whole)
    # but 4098 UTF-16 units (> 4096) — over Telegram's REAL limit.
    dense = "😀" * 2049
    out = tb.split_for_telegram(dense, SEG)
    check("BUG-40 every chunk within the real UTF-16 limit",
          bool(out) and all(tb._tg_len(c) <= limit for c in out),
          f"maxlen={max((tb._tg_len(c) for c in out), default=0)}")
    check("BUG-40 the split is lossless (content round-trips) and did split",
          "".join(out) == dense and len(out) >= 2, f"n={len(out)}")
    check("BUG-40 no chunk splits a code point (whole UTF-16 units per chunk)",
          all(len(c.encode("utf-16-le")) % 2 == 0 for c in out))

    mixed = "x😀y" * 3000
    pieces = tb._hardcut_utf16(mixed, limit)
    check("BUG-40 _hardcut_utf16 is bounded and lossless",
          all(tb._tg_len(p) <= limit for p in pieces)
          and "".join(pieces) == mixed)

    ascii_big = "a" * 5000
    outa = tb.split_for_telegram(ascii_big, SEG)
    check("BUG-40 ASCII over-limit still splits within limit, no content lost",
          all(tb._tg_len(c) <= limit for c in outa)
          and sum(c.count("a") for c in outa) == 5000,
          f"n={len(outa)} total_a={sum(c.count('a') for c in outa)}")


# ── OCT-04: Telegram's own text stays out of the bridge's routine log ───────
TG_SENTINEL = "SENTINEL-TG-errb sk-tgSENTINEL0123456789abcdef private passage"
_REF = re.compile(r"\[ref=([0-9a-f]{8})\]")


class _TgCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:
            self.lines.append("<unformattable>")


async def _tg_call_logged(handler, *, raw: bool = False):
    """Run one tg_call against a fake Telegram, capturing the bridge's log.
    raw=True turns the opt-in switch on THROUGH THE PROCESS ENVIRONMENT — the
    way the bridge (its own process) reads it."""
    tglog = logging.getLogger("hearth-telegram")
    cap = _TgCapture()
    saved = tglog.level
    tglog.setLevel(logging.DEBUG)
    tglog.addHandler(cap)
    es = getattr(tb, "error_surface", None)
    knob = "HEARTH_RAW_ERROR_DIAGNOSTICS"
    prev_env = os.environ.get(knob)
    if raw:
        os.environ[knob] = "1"
    else:
        os.environ.pop(knob, None)
    if es is not None:
        es.configure_raw_diagnostics()
    try:
        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as http:
            result = await tb.tg_call(http, "TOKEN", "sendMessage",
                                      chat_id=1, text="x")
    finally:
        if prev_env is None:
            os.environ.pop(knob, None)
        else:
            os.environ[knob] = prev_env
        if es is not None:
            es.configure_raw_diagnostics()
        tglog.removeHandler(cap)
        tglog.setLevel(saved)
    return result, cap.lines


def _tg_network(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"connect failed: {TG_SENTINEL}", request=request)


def _tg_502(request: httpx.Request) -> httpx.Response:
    return httpx.Response(502, text=f"<html>bad gateway {TG_SENTINEL}</html>")


def _tg_not_json(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text=f"not json {TG_SENTINEL}")


def _tg_not_ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": False,
                                     "description": f"Bad Request: {TG_SENTINEL}"})


async def _oct04() -> None:
    for name, handler, must in (
        ("a network error", _tg_network, "ConnectError"),
        ("a non-200 reply", _tg_502, "502"),
        ("a non-JSON reply", _tg_not_json, "non-JSON"),
        ("an ok:false reply", _tg_not_ok, "not ok"),
    ):
        result, lines = await _tg_call_logged(handler)
        log = "\n".join(lines)
        check(f"OCT-04 {name}: tg_call still returns None (retry/backoff "
              "signal unchanged)", result is None, f"got={result!r}")
        check(f"OCT-04 {name}: the log names the method and what failed "
              "under a ref — and none of Telegram's own text",
              "sendMessage" in log and must in log and _REF.search(log)
              and "SENTINEL-TG" not in log and "sk-tgSENTINEL" not in log,
              f"log={log[:200]!r}")
    result, lines = await _tg_call_logged(_tg_not_ok, raw=True)
    m = _REF.search("\n".join(lines))
    check("OCT-04 with HEARTH_RAW_ERROR_DIAGNOSTICS=1 in the bridge's "
          "environment, Telegram's text is logged under the same ref",
          result is None and m is not None
          and any(m.group(1) in ln and "SENTINEL-TG" in ln for ln in lines),
          f"lines={len(lines)}")


# ── OCT-04 (review round 2): config and polling failures stay metadata-only ──
_KNOB = "HEARTH_RAW_ERROR_DIAGNOSTICS"


class _Switch:
    """Set the opt-in switch THROUGH THE PROCESS ENVIRONMENT (how the bridge,
    its own process, reads it) and capture the bridge's log for the block."""

    def __init__(self, raw: bool) -> None:
        self.raw = raw
        self.cap = _TgCapture()

    def __enter__(self):
        self.tglog = logging.getLogger("hearth-telegram")
        self.saved_level = self.tglog.level
        self.tglog.setLevel(logging.DEBUG)
        self.tglog.addHandler(self.cap)
        self.prev_env = os.environ.get(_KNOB)
        if self.raw:
            os.environ[_KNOB] = "1"
        else:
            os.environ.pop(_KNOB, None)
        tb.error_surface.configure_raw_diagnostics()
        return self.cap

    def __exit__(self, *exc):
        if self.prev_env is None:
            os.environ.pop(_KNOB, None)
        else:
            os.environ[_KNOB] = self.prev_env
        tb.error_surface.configure_raw_diagnostics()
        self.tglog.removeHandler(self.cap)
        self.tglog.setLevel(self.saved_level)
        return False


def _load_config_with(yaml_text: str, *, raw: bool = False):
    """Run the REAL load_config() against a synthetic settings file in a temp
    beings root (the .env.letta read is replaced by synthetic values)."""
    with tempfile.TemporaryDirectory() as td, _Switch(raw) as cap, \
            mock.patch.object(tb, "BEINGS_ROOT", Path(td)), \
            mock.patch.object(tb, "load_env", lambda: {
                "TELEGRAM_BOT_TOKEN": "TOKEN", "TELEGRAM_BEING": "review-home"}):
        (Path(td) / "review-home.yaml").write_text(yaml_text, encoding="utf-8")
        code = None
        try:
            tb.load_config()
        except SystemExit as e:
            code = e.code
    return code, cap.lines


def _bad_update(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": [{
        "update_id": "SYNTHETIC-PRIVATE-PASSAGE",
        "message": {"chat": {"id": 123}, "text": "hello"}}]})


async def _run_until_backoff(handler) -> None:
    """Drive the REAL run() loop against a fake Telegram until it is sitting in
    its backoff sleep (POLL_ERROR_BACKOFF), then stop it."""
    real_client = httpx.AsyncClient

    def _client(*a, **k):
        k["transport"] = httpx.MockTransport(handler)
        return real_client(*a, **k)

    async def _hearth_up(*_a, **_k):
        return True

    with mock.patch.object(tb, "load_config", lambda: {
                "token": "TOKEN", "being": "review-home",
                "agent_id": "agent-test", "chat_id": 123}), \
            mock.patch.object(tb, "wait_for_hearth", _hearth_up), \
            mock.patch.object(tb.httpx, "AsyncClient", _client):
        try:
            await asyncio.wait_for(tb.run(), timeout=1.0)
        except asyncio.TimeoutError:
            pass


async def _oct04_round2() -> None:
    alias_yaml = ("agent_id: agent-test\ntelegram_chat_id: 123\n"
                  "setting: *SYNTHETIC-PRIVATE-MEMORY\n")
    chat_yaml = ("agent_id: agent-test\n"
                 "telegram_chat_id: SYNTHETIC-PRIVATE-CHAT-ID\n")
    for name, text, needle in (
        ("a settings file with an undefined alias", alias_yaml,
         "SYNTHETIC-PRIVATE-MEMORY"),
        ("a rejected telegram_chat_id value", chat_yaml,
         "SYNTHETIC-PRIVATE-CHAT-ID"),
    ):
        code, lines = _load_config_with(text)
        log = "\n".join(lines)
        m = _REF.search(log) or re.search(r"\(ref: ([0-9a-f]{8})\)", log)
        check(f"OCT-04b {name}: the bridge still refuses to start (exit 2) with "
              "a content-free sentence and a ref; nothing from the file logged",
              code == 2 and needle not in log and m is not None
              and sum(m.group(1) in ln for ln in lines) >= 2,
              f"code={code} log={log[:200]!r}")
        code, lines = _load_config_with(text, raw=True)
        check(f"OCT-04b {name}, switch on: the cause's detail reaches the log "
              "under the same ref",
              code == 2 and any(needle in ln and "error detail [ref=" in ln
                                for ln in lines),
              f"code={code} lines={len(lines)}")

    # A non-numeric update_id: the initial offset AND the poll loop meet it.
    with _Switch(raw=False) as cap:
        await _run_until_backoff(_bad_update)
    log = "\n".join(cap.lines)
    check("OCT-04b a non-numeric update_id: the bridge keeps running (offset "
          "warning, then a backoff) and logs metadata only — no update field",
          "could not get initial offset (ValueError) [ref=" in log
          and "stage=telegram_poll" in log
          and "SYNTHETIC-PRIVATE-PASSAGE" not in log,
          f"log={log[:300]!r}")
    with _Switch(raw=True) as cap:
        await _run_until_backoff(_bad_update)
    lines = cap.lines
    check("OCT-04b a non-numeric update_id, switch on: the field's text reaches "
          "the log only on the raw line, under the same ref",
          any("SYNTHETIC-PRIVATE-PASSAGE" in ln and "error detail [ref=" in ln
              for ln in lines)
          and not any("SYNTHETIC-PRIVATE-PASSAGE" in ln
                      and "error detail [ref=" not in ln for ln in lines),
          f"lines={len(lines)}")

    # The per-update handler catch-all: metadata only, and the offset still
    # advances past the failing update (behaviour unchanged).
    async def _handler_raises(http, config, update, segmenter):
        raise ValueError("SYNTHETIC-PRIVATE-PASSAGE from the Steward's message")

    def _one_update(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": [{
            "update_id": 41, "message": {"chat": {"id": 123}, "text": "hi"}}]})

    with _Switch(raw=False) as cap, \
            mock.patch.object(tb, "handle_update", _handler_raises):
        async with httpx.AsyncClient(
                transport=httpx.MockTransport(_one_update)) as http:
            off = await tb._poll_and_dispatch(
                http, {"token": "TOKEN", "chat_id": 123, "agent_id": "agent-test",
                       "being": "review-home"}, SEG, 7)
    log = "\n".join(cap.lines)
    check("OCT-04b a failing update handler: the offset still advances (42) and "
          "the log carries metadata only",
          off == 42 and "stage=telegram_handler" in log
          and "SYNTHETIC-PRIVATE-PASSAGE" not in log,
          f"off={off} log={log[:200]!r}")


# ── OCT-04 (review round 3): the Hearth-conversation transport errors ──────
R3_SENTINEL = b"SYNTHETIC-PRIVATE-PASSAGE sk-synthetic-review-only"


def _h11_illegal_status_line(raw: bytes) -> str:
    """A REAL h11 client-parser diagnostic: feed it a malformed status line and
    return its RemoteProtocolError text (it quotes the offending line)."""
    import h11
    conn = h11.Connection(h11.CLIENT)
    conn.send(h11.Request(method="POST", target="/api/converse",
                          headers=[("Host", "127.0.0.1")]))
    conn.receive_data(raw + b"\r\n\r\n")
    try:
        conn.next_event()
    except h11.RemoteProtocolError as e:
        return str(e)
    return "no parser error"


async def _handle_update_with(converse, *, raw: bool = False):
    """Drive the REAL handle_update() for one message from the configured chat;
    the Hearth's /api/converse behaves as `converse` says, Telegram's calls all
    succeed. Returns (texts sent to Telegram, captured log lines)."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/converse"):
            return converse(request)
        if request.url.path.endswith("/sendMessage"):
            sent.append(json.loads(request.content).get("text", ""))
        return httpx.Response(200, json={"ok": True, "result": True})

    config = {"token": "TOKEN", "being": "review-home",
              "agent_id": "agent-test", "chat_id": 123}
    update = {"update_id": 1, "message": {"chat": {"id": 123}, "text": "hello"}}
    with _Switch(raw) as cap:
        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as http:
            await tb.handle_update(http, config, update, SEG)
    return sent, cap.lines


async def _oct04_round3() -> None:
    parser_text = _h11_illegal_status_line(R3_SENTINEL)

    def _broken_stream(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError(parser_text, request=request)

    def _unexpected(request: httpx.Request) -> httpx.Response:
        raise ValueError(f"unexpected: {R3_SENTINEL.decode()}")

    check("OCT-04c the fixture is the real parser shape (h11 quotes the line)",
          "SYNTHETIC-PRIVATE-PASSAGE" in parser_text, parser_text[:80])

    sent, lines = await _handle_update_with(_broken_stream)
    log = "\n".join(lines)
    check("OCT-04c a broken Hearth stream: the Steward still gets the unavailable "
          "reply, and the log carries a ref and none of the parser's text",
          sent == [tb.UNAVAILABLE_REPLY] and _REF.search(log)
          and "SYNTHETIC-PRIVATE-PASSAGE" not in log
          and "sk-synthetic-review-only" not in log,
          f"sent={sent} log={log[:200]!r}")
    sent, lines = await _handle_update_with(_broken_stream, raw=True)
    m = _REF.search("\n".join(lines))
    check("OCT-04c ...switch on: the parser's text reaches the log only on the "
          "raw line, under the same ref",
          m is not None
          and any(m.group(1) in ln and "SYNTHETIC-PRIVATE-PASSAGE" in ln
                  and "error detail [ref=" in ln for ln in lines)
          and not any("SYNTHETIC-PRIVATE-PASSAGE" in ln
                      and "error detail [ref=" not in ln for ln in lines),
          f"lines={len(lines)}")

    sent, lines = await _handle_update_with(_unexpected)
    log = "\n".join(lines)
    check("OCT-04c an unexpected failure: the error reply, metadata only, no "
          "traceback text",
          sent == [tb.ERROR_REPLY] and "SYNTHETIC-PRIVATE-PASSAGE" not in log
          and "Traceback" not in log and _REF.search(log) is not None,
          f"sent={sent} log={log[:200]!r}")


def main() -> int:
    print("telegram-bridge harness (FIXW4) — hermetic, no token / network / Letta")
    print("OCT-04: Telegram's own text stays out of the bridge's routine log")
    asyncio.run(_oct04())
    print("OCT-04b: config and polling failures stay metadata-only")
    asyncio.run(_oct04_round2())
    print("OCT-04c: Hearth-conversation transport errors stay metadata-only")
    asyncio.run(_oct04_round3())
    print("BUG-04: multi-message turn delivers every message")
    asyncio.run(_bug04())
    print("BUG-41: agent_busy → busy reply; generic → unavailable")
    asyncio.run(_bug41())
    print("TURN-SPINE-08: retryable 503 refusal → busy copy, not unavailable")
    asyncio.run(_turnspine08())
    print("BUG-12: 429 on sendMessage retries once, no chunk dropped")
    asyncio.run(_bug12())
    print("BUG-39: failed poll (None) vs quiet poll ([]) — backoff only on failure")
    asyncio.run(_bug39())
    print("BUG-40: UTF-16 length + surrogate-safe hard-cut")
    _bug40()
    print("IMG-03: non-text messages are refused honestly, not dropped silently")
    asyncio.run(_img03())
    print("TURN-SPINE-02: a silent turn is voiced by the house, not as an error")
    asyncio.run(_turnspine02())
    print("OCT-02: the bridge converges on a recovered answer (Grok G3)")
    asyncio.run(_oct02_recovery())
    print("O2-05: a failed turn is answered with the Hearth's own sentence")
    asyncio.run(_o205_sentence())
    print()
    if _failures:
        print(f"{len(_failures)} FAILED: {_failures}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
