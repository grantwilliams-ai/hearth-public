#!/usr/bin/env python3
"""Offline unit tests for openai_facade.py — no live Letta.

Injects a FAKE converse() so the tests exercise ONLY the protocol translation:
auth, last-user extraction, the assistant-only privacy filter, OpenAI stream +
non-stream framing, and error mapping. Run: `python scripts/test_openai_facade.py`
(uses the venv's fastapi/pydantic). Exits non-zero on any failure.
"""
from __future__ import annotations

import asyncio
import faulthandler
import json
import sys
import types
from unittest import mock
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

# Fail fast instead of hanging: the whole file runs in a few seconds. If it is
# still going after two minutes (a reviewer's sandbox saw it stall inside the
# very first TestClient request, before any check), print where every thread
# is and exit non-zero, rather than sit there until someone kills it.
faulthandler.dump_traceback_later(120, exit=True)

from fastapi import FastAPI, HTTPException           # noqa: E402
from fastapi.responses import JSONResponse, StreamingResponse  # noqa: E402
from fastapi.testclient import TestClient            # noqa: E402

import openai_facade as of                           # noqa: E402
from openai_facade import create_openai_facade_router  # noqa: E402

_captured: dict = {}


def _sse(d: dict) -> str:
    return "data: " + json.dumps(d) + "\n\n"


def make_request(being, message, profile_label):
    req = types.SimpleNamespace(being=being, message=message,
                                profile_label=profile_label)
    _captured["req"] = req
    return req


async def fake_converse(req):
    """Stand-in for server.py converse(): branch on the fake request."""
    _captured["calls"] = _captured.get("calls", 0) + 1
    if req.message in ("TRIGGER_UNRESOLVED", "TRIGGER_UNRESOLVED_STUCK"):
        return JSONResponse(status_code=409, content={
            "error": "turn_unresolved", "status": "turn_unresolved",
            "turn_id": "PRIVATE_TURN_SENTINEL",
            "message": "PRIVATE_RECOVERY_SENTINEL",
            "age_seconds": 301 if req.message.endswith("STUCK") else 1})
    if req.being == "BusyBeing":
        return JSONResponse(status_code=409,
                            content={"error": "agent_busy", "message": "busy"})
    if req.message == "TRIGGER_NOT_RUNNING":
        return JSONResponse(status_code=409,
                            content={"error": "model_not_running",
                                     "message": "Ada's model (X) is not running"})
    if req.message == "TRIGGER_LOADING":
        return JSONResponse(status_code=409,
                            content={"error": "model_loading",
                                     "message": "Ada's model (X) is still loading"})
    if req.being == "ArchivedBeing":
        raise HTTPException(status_code=403, detail="archived")
    if req.message == "TRIGGER_ERROR":
        async def g_err():
            # reasoning must NOT leak even on the error path
            yield _sse({"event_type": "reasoning_message",
                        "content": "SECRET REASONING", "delta": None})
            yield _sse({"event_type": "error",
                        "content": "internal error during turn (ref: abcd1234)",
                        "delta": None, "message_id": None, "is_complete": False})
            yield _sse({"event_type": "turn_result", "turn_id": "synthetic",
                        "status": "uncertain", "persisted": False,
                        "is_complete": True})
        return StreamingResponse(g_err(), media_type="text/event-stream")
    if req.message == "TRIGGER_PARTIAL_ERROR":
        async def g_partial_err():
            # partial assistant text, THEN an error event mid-turn
            yield _sse({"event_type": "assistant_message",
                        "content": "Half ", "delta": "Half ",
                        "message_id": "msg-1", "is_complete": False})
            yield _sse({"event_type": "error",
                        "content": "internal error during turn (ref: beef5678)",
                        "delta": None, "message_id": None, "is_complete": False})
            yield _sse({"event_type": "turn_result", "turn_id": "synthetic",
                        "status": "uncertain", "persisted": False,
                        "is_complete": True})
        return StreamingResponse(g_partial_err(), media_type="text/event-stream")

    if req.message == "TRIGGER_SILENT":
        async def g_silent():
            # TURN-SPINE-02: a completed turn with nothing said aloud. The
            # relay now precedes the turn_result with a visual-only
            # system_notice — the façade must drop it like every other
            # non-assistant event and still finish cleanly.
            yield _sse({"event_type": "tool_call_message",
                        "content": "some_internal_tool", "delta": None})
            yield _sse({"event_type": "system_notice",
                        "notice": "silent_turn", "reason": "end_turn",
                        "delta": None, "message_id": None,
                        "is_complete": False})
            yield _sse({"event_type": "stop_reason", "content": "end_turn",
                        "delta": None, "message_id": None, "is_complete": False})
            yield _sse({"event_type": "turn_result", "turn_id": "synthetic",
                        "status": "completed", "persisted": True,
                        "canonical_final_text": "", "is_complete": True})
        return StreamingResponse(g_silent(), media_type="text/event-stream")

    if req.message == "S_HANG":
        async def g_hang():
            # a word, then the model goes on for a long time
            _hang["opened"] += 1
            try:
                yield _sse(_say("msg-1", "One", "One"))
                await asyncio.sleep(60)
                yield _sse(_say("msg-1", "One two", " two"))
            finally:
                _hang["closed"] += 1
        return StreamingResponse(g_hang(), media_type="text/event-stream")

    if req.message in _SCRIPTS:
        script = _SCRIPTS[req.message]

        async def g_script():
            for step in script:
                if isinstance(step, (int, float)):
                    await asyncio.sleep(step)      # a quiet stretch
                elif step == "RAISE":
                    raise RuntimeError("relay broke: agent-DEADBEEF")
                else:
                    yield _sse(step)
        return StreamingResponse(g_script(), media_type="text/event-stream")

    async def g_ok():
        # The Lounge would render these; the façade MUST drop them.
        yield _sse({"event_type": "reasoning_message",
                    "content": "SECRET REASONING", "delta": None})
        yield _sse({"event_type": "tool_call_message",
                    "content": "some_internal_tool", "delta": None})
        yield _sse({"event_type": "tool_return_message",
                    "content": "agent-DEADBEEF internal id", "delta": None})
        yield _sse({"event_type": "assistant_message",
                    "content": "Hello there.", "delta": "Hello there.",
                    "message_id": "msg-1", "is_complete": False})
        yield _sse({"event_type": "stop_reason", "content": "end_turn",
                    "delta": None, "message_id": None, "is_complete": False})
        yield _sse({"event_type": "usage_statistics",
                    "usage": {"prompt_tokens": 11, "completion_tokens": 3,
                              "total_tokens": 14}})
        yield _sse({"event_type": "turn_result", "turn_id": "synthetic",
                    "status": "completed", "persisted": True,
                    "canonical_final_text": "Hello there.", "is_complete": True})
    return StreamingResponse(g_ok(), media_type="text/event-stream")


_hang = {"opened": 0, "closed": 0}


def _say(key, content, delta):
    return {"event_type": "assistant_message", "content": content,
            "delta": delta, "message_id": key, "is_complete": False}


def _result(text=None, *, status="completed", persisted=True):
    evt = {"event_type": "turn_result", "turn_id": "synthetic", "status": status,
           "persisted": persisted, "is_complete": True}
    if text is not None:
        evt["canonical_final_text"] = text
    return evt


_STOP = {"event_type": "stop_reason", "content": "end_turn", "delta": None,
         "message_id": None, "is_complete": False}
_HIDDEN = [
    {"event_type": "reasoning_message", "content": "SECRET REASONING", "delta": None},
    {"event_type": "hidden_reasoning_message", "content": "HIDDEN THOUGHT", "delta": None},
    {"event_type": "tool_call_message", "content": "some_internal_tool", "delta": None},
    {"event_type": "tool_return_message", "content": "agent-DEADBEEF internal id",
     "delta": None},
    # the dispatcher's redacted unknown, and a type nobody has heard of yet —
    # carrying text in every field a careless forwarder might read
    {"event_type": "unknown", "content": None, "delta": None},
    {"event_type": "future_private_message", "content": "NOVEL LEAK",
     "delta": "NOVEL LEAK", "text": "NOVEL LEAK", "message_id": "msg-9"},
    {"content": "NO TYPE LEAK", "delta": "NO TYPE LEAK", "message_id": "msg-8"},
    # the secret is ONLY in a field that is not content/delta/text (Grok note)
    {"event_type": "tool_call_message", "content": "a_tool", "delta": None,
     "tool_call": {"name": "a_tool", "arguments": "{\"q\": \"ARGUMENT LEAK\"}"}},
    {"event_type": "system_notice", "notice": "route_to_file",
     "path": "Memory/inbox/PATH-LEAK.md", "char_count": 9, "delta": None,
     "message_id": None, "is_complete": False},
    {"event_type": "assistant_message_extra", "explanation": "EXPLANATION LEAK",
     "conversation": {"conversation_id": "conv-RAWID-LEAK"}},
]

# Scripted converse relays for the streaming checks: event dicts in order; a
# number is a quiet stretch in seconds; "RAISE" breaks the relay.
_SCRIPTS = {
    # token deltas within one message (content accumulates, as the dispatcher sends)
    "S_DELTAS": [_say("msg-1", "Hel", "Hel"), _say("msg-1", "Hello ", "lo "),
                 _say("msg-1", "Hello there.", "there."), _STOP,
                 _result("Hello there.")],
    # two assistant messages around a tool call, with every private type between
    "S_MULTI": [*_HIDDEN, _say("msg-1", "First", "First"), _say("msg-1", "First.", "."),
                *_HIDDEN,
                # a message with no key is not part of the stored turn
                _say(None, "KEYLESS", "KEYLESS"),
                _say("msg-2", "Second.", "Second."), _STOP,
                _result("First.\n\nSecond.")],
    # the turn is verified but its stored text has more than was forwarded live
    "S_TAIL": [_say("msg-1", "Hello", "Hello"), _STOP, _result("Hello there.")],
    # a replayed turn: only the verified result, no live events
    "S_REPLAY": [_result("Said before.")],
    # Letta tidied trailing whitespace on write: stored text is not an
    # extension of what was forwarded — nothing is re-sent, the turn is still done
    "S_TIDIED": [_say("msg-1", "Hi there. \n", "Hi there. \n"), _STOP,
                 _result("Hi there.")],
    # words, then the turn result says it was NOT persisted
    "S_UNPERSISTED": [_say("msg-1", "Maybe.", "Maybe."), _STOP,
                      _result("Maybe.", persisted=False)],
    # words, then an uncertain result (no error event at all)
    "S_UNCERTAIN": [_say("msg-1", "Maybe.", "Maybe."), _result(status="uncertain",
                                                               persisted=False)],
    # words, then the relay simply ends — no turn result
    "S_NO_RESULT": [_say("msg-1", "Maybe.", "Maybe."), _STOP],
    # words, then the relay itself breaks
    "S_RELAY_BREAKS": [_say("msg-1", "Maybe.", "Maybe."), "RAISE"],
    # a cold model: quiet, then words, quiet again (a long tool call), then the end
    "S_SLOW": [0.4, _say("msg-1", "Slow ", "Slow "), 0.4,
               _say("msg-1", "Slow reply.", "reply."), _STOP, _result("Slow reply.")],
    # a thinking model: reasoning chunks many times a second for a while (all
    # dropped by the façade), and only then the reply
    "S_THINKING": [step for _ in range(40) for step in (
        0.01, {"event_type": "reasoning_message", "content": None, "delta": None,
               "message_id": "msg-r", "is_complete": False})]
                  + [_say("msg-1", "Thought about it.", "Thought about it."), _STOP,
                     _result("Thought about it.")],
    # Grok finding 1: `content` stops extending what was forwarded, and `delta`
    # carries something that is not the stored text. The owner keeps `content`.
    "S_NONEXT_BAD": [_say("msg-1", "Hi", "Hi"),
                     _say("msg-1", "H", "SECRET_DELTA_INJECT"), _STOP, _result("H")],
    "S_NONEXT_SAME": [_say("msg-1", "Hi", "Hi"),
                      _say("msg-1", "Hi", "SECRET_DELTA_INJECT"), _STOP, _result("Hi")],
    # no `content` string at all: `delta` is all there is, so it is used
    "S_DELTA_ONLY": [_say("msg-1", None, "Hel"), _say("msg-1", None, "lo."), _STOP,
                     _result("Hello.")],
    # Sol finding 6: A, B, then A again with more text. The stored text is
    # "First.\n\nSecond"; the stream cannot put the "." back before "Second".
    "S_INTERLEAVED": [_say("msg-A", "First", "First"), _say("msg-B", "Second", "Second"),
                      _say("msg-A", "First.", "."), _STOP, _result("First.\n\nSecond")],
    # the same shape, but the late event for A changes nothing: harmless
    "S_INTERLEAVED_SAME": [_say("msg-A", "First", "First"),
                           _say("msg-B", "Second", "Second"),
                           _say("msg-A", "First", ""), _STOP,
                           _result("First\n\nSecond")],
    # Confirming review 2: the late event for A adds only a trailing space,
    # which the owner's own comparison ignores. The words the client has ARE the
    # stored words: this is a good turn.
    "S_INTERLEAVED_SPACE": [_say("msg-A", "First", "First"),
                            _say("msg-B", "Second", "Second"),
                            _say("msg-A", "First ", " "), _STOP,
                            _result("First\n\nSecond")],
    # ...and one where pieces after the late event are withheld too, and the
    # stored text supplies the rest
    "S_INTERLEAVED_TAIL": [_say("msg-A", "First", "First"), _say("msg-B", "Sec", "Sec"),
                           _say("msg-A", "First ", " "),
                           _say("msg-B", "Second", "ond"), _STOP,
                           _result("First\n\nSecond")],
    # verified, but the stored text is simply not what was forwarded
    "S_MISMATCH": [_say("msg-1", "Hello.", "Hello."), _STOP, _result("Goodbye.")],
    # an error event whose private side-fields must not cross
    "S_ERROR_FIELDS": [_say("msg-1", "Half", "Half"),
                       {"event_type": "error", "content": "internal error during turn (ref: 0badf00d)",
                        "category": "stream_error", "explanation": "EXPLANATION LEAK",
                        "delta": None, "message_id": None, "is_complete": False},
                       _result(status="uncertain", persisted=False)],
    # a late assistant event after the verified result is not forwarded
    "S_LATE": [_say("msg-1", "Done.", "Done."), _result("Done."),
               _say("msg-1", "Done. LATE", " LATE")],
}


def beings_for_token(token):
    if token == "good":
        return {"Ada", "BusyBeing", "ArchivedBeing"}
    return None


app = FastAPI()
app.include_router(
    create_openai_facade_router(
        converse=fake_converse, make_request=make_request,
        beings_for_token=beings_for_token),
    prefix="/openai/v1")
client = TestClient(app)

AUTH = {"Authorization": "Bearer good"}
_failures: list[str] = []


def check(name, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  — {detail}" if detail and not cond else ""))
    if not cond:
        _failures.append(name)


def _chat(body, headers=AUTH):
    return client.post("/openai/v1/chat/completions", json=body, headers=headers)


def _stream_events(resp):
    events = []
    for line in resp.text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            payload = line[len("data:"):].strip()
            events.append(payload)
    return events


print("openai_facade offline tests")

# 1. auth: missing/invalid token -> 401
r = _chat({"model": "Ada", "messages": [{"role": "user", "content": "hi"}]},
          headers={})
check("unauthorized -> 401", r.status_code == 401, r.status_code)
r = _chat({"model": "Ada", "messages": [{"role": "user", "content": "hi"}]},
          headers={"Authorization": "Bearer wrong"})
check("wrong token -> 401", r.status_code == 401, r.status_code)
for _headers in ({}, {"Authorization": "Bearer wrong"}):
    _before = _captured.get("calls", 0)
    for _route in ("/models", "/models/Ada", "/chat/completions"):
        if _route == "/chat/completions":
            r = _chat({"model": "Ada", "messages": [
                {"role": "user", "content": "hi"}]}, headers=_headers)
        else:
            r = client.get("/openai/v1" + _route, headers=_headers)
        check(f"loopback auth {_route}, token present={bool(_headers)}: OpenAI 401",
              r.status_code == 401 and r.json() == {"error": {
                  "message": "Invalid or missing API key.",
                  "type": "invalid_request_error", "code": "invalid_api_key",
                  "param": None}}, r.text)
    check("loopback bad auth never calls converse",
          _captured.get("calls", 0) == _before)

# 2. model not in allow-set -> 404 model_not_found (no being disclosure)
r = _chat({"model": "NotMine", "messages": [{"role": "user", "content": "hi"}]})
check("model not allowed -> 404", r.status_code == 404, r.status_code)
check("404 code = model_not_found",
      r.json().get("error", {}).get("code") == "model_not_found")

# 3. no user message -> 400
r = _chat({"model": "Ada", "messages": [{"role": "system", "content": "sys"}]})
check("no user message -> 400", r.status_code == 400, r.status_code)

# 4. non-stream happy path
r = _chat({"model": "Ada", "stream": False,
           "messages": [{"role": "system", "content": "ignored"},
                        {"role": "user", "content": "hello"}]})
j = r.json()
check("non-stream 200", r.status_code == 200, r.status_code)
check("non-stream content assembled",
      j["choices"][0]["message"]["content"] == "Hello there.", j)
check("non-stream object type", j["object"] == "chat.completion")
check("non-stream model echoes being", j["model"] == "Ada")
check("non-stream usage mapped", j["usage"]["total_tokens"] == 14, j["usage"])
check("non-stream id is opaque chatcmpl",
      j["id"].startswith("chatcmpl-") and "agent" not in j["id"])
body_blob = json.dumps(j)
check("NON-stream: no reasoning leak", "SECRET REASONING" not in body_blob)
check("NON-stream: no tool leak",
      "some_internal_tool" not in body_blob and "DEADBEEF" not in body_blob)

# 5. streaming happy path
r = _chat({"model": "Ada", "stream": True,
           "messages": [{"role": "user", "content": "hello"}]})
check("stream 200", r.status_code == 200, r.status_code)
evs = _stream_events(r)
check("stream ends with [DONE]", evs and evs[-1] == "[DONE]")
parsed = [json.loads(e) for e in evs if e != "[DONE]"]
roles = [c for p in parsed for c in [p["choices"][0]["delta"]] if c.get("role")]
contents = "".join(p["choices"][0]["delta"].get("content", "") for p in parsed)
finishes = [p["choices"][0]["finish_reason"] for p in parsed
            if p["choices"][0]["finish_reason"]]
check("stream first delta has role", roles and roles[0]["role"] == "assistant")
check("stream content reassembles", contents == "Hello there.", contents)
check("stream finishes with stop", finishes == ["stop"], finishes)
check("stream chunk object type",
      all(p["object"] == "chat.completion.chunk" for p in parsed))
blob = r.text
check("STREAM: no reasoning leak", "SECRET REASONING" not in blob)
check("STREAM: no tool/id leak",
      "some_internal_tool" not in blob and "DEADBEEF" not in blob)

# 5b. a silent turn (TURN-SPINE-02): completed, nothing said aloud
r = _chat({"model": "Ada", "stream": False,
           "messages": [{"role": "user", "content": "TRIGGER_SILENT"}]})
j = r.json()
check("silent turn: non-stream 200, not 502", r.status_code == 200, r.status_code)
check("silent turn: content is empty, finish_reason stop",
      j["choices"][0]["message"]["content"] == ""
      and j["choices"][0]["finish_reason"] == "stop", j)
check("silent turn: the notice never crosses the façade",
      "silent_turn" not in json.dumps(j) and "some_internal_tool" not in json.dumps(j))

r = _chat({"model": "Ada", "stream": True,
           "messages": [{"role": "user", "content": "TRIGGER_SILENT"}]})
evs = _stream_events(r)
parsed = [json.loads(e) for e in evs if e != "[DONE]"]
check("silent turn: stream ends cleanly with stop, no error object",
      r.status_code == 200 and evs and evs[-1] == "[DONE]"
      and [p["choices"][0]["finish_reason"] for p in parsed
           if p["choices"][0]["finish_reason"]] == ["stop"]
      and all("error" not in p for p in parsed), r.text[:300])
check("silent turn: no content chunk and no notice leak",
      "".join(p["choices"][0]["delta"].get("content", "") for p in parsed) == ""
      and "silent_turn" not in r.text, r.text[:300])

# 6. Non-text parts are refused before dispatch, including in resent history.
for _stream in (False, True):
    for _part in (
        {"type": "image_url", "image_url": {"url": "PRIVATE_CONTENT_SENTINEL"}},
        {"type": "input_image", "image_url": "PRIVATE_CONTENT_SENTINEL"},
        {"type": "file", "file": "PRIVATE_CONTENT_SENTINEL"},
        {"type": "input_audio", "input_audio": "PRIVATE_CONTENT_SENTINEL"},
        {"type": "future_part", "data": "PRIVATE_CONTENT_SENTINEL"},
        {"text": "PRIVATE_CONTENT_SENTINEL"},
        "PRIVATE_CONTENT_SENTINEL",
    ):
        _before = _captured.get("calls", 0)
        _captured.pop("req", None)
        r = _chat({"model": "Ada", "stream": _stream, "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "look at this"}, _part]}]})
        check(f"non-text parts (stream={_stream}) -> safe 400, no dispatch",
              r.status_code == 400 and r.json() == {"error": {
                  "message": "Pictures and files do not reach a being through "
                             "Open WebUI; share them in the Lounge, and start a new chat "
                             "without them. Nothing was sent.",
                  "type": "invalid_request_error", "code": "unsupported_content",
                  "param": None}}
              and _captured.get("calls", 0) == _before and "req" not in _captured)
    _before = _captured.get("calls", 0)
    r = _chat({"model": "Ada", "stream": _stream, "messages": [
        {"role": "user", "content": [{"type": "image_url",
          "image_url": {"url": "PRIVATE_CONTENT_SENTINEL"}}]},
        {"role": "assistant", "content": "previous reply"},
        {"role": "user", "content": "new text"}]})
    check("non-text parts in resent history -> 400, no dispatch",
          r.status_code == 400 and r.json()["error"]["code"] == "unsupported_content"
          and _captured.get("calls", 0) == _before)
    r = _chat({"model": "Ada", "stream": _stream, "messages": [
        {"role": "user", "content": [{"type": "text", "text": "hello "},
                                     {"type": "text", "text": "there"}]}]})
    check("text-only parts -> one turn with joined text",
          r.status_code == 200 and _captured["req"].message == "hello there"
          and _captured.get("calls", 0) == _before + 1)

# 7. X-Hearth-Conversation header -> profile_label routed
r = _chat({"model": "Ada", "messages": [{"role": "user", "content": "hi"}]},
          headers={**AUTH, "X-Hearth-Conversation": "study"})
check("conversation header -> profile_label",
      _captured["req"].profile_label == "study", _captured["req"].profile_label)
r = _chat({"model": "Ada", "messages": [{"role": "user", "content": "hi"}]})
check("no header -> profile_label None", _captured["req"].profile_label is None)

# 7b. Client tools are ignored: the being owns its tools. Open WebUI puts its
#     builtin tools into the upstream body by default; such a request is a
#     plain turn — only the last user text reaches converse, and no tool call
#     is ever answered.
_tooled = {
    "model": "Ada",
    "messages": [{"role": "system", "content": "client system prompt"},
                 {"role": "user", "content": "what time is it?"}],
    "tools": [{"type": "function", "function": {
        "name": "get_current_timestamp", "description": "CLIENT TOOL",
        "parameters": {"type": "object", "properties": {}}}}],
    "tool_choice": "auto", "parallel_tool_calls": True,
    "stream_options": {"include_usage": True}, "temperature": 0.2,
    "metadata": {"task": "title_generation"},
}
r = _chat(_tooled)
check("client tools: a request carrying tools/tool_choice is a plain turn (200)",
      r.status_code == 200
      and r.json()["choices"][0]["message"] == {"role": "assistant",
                                                "content": "Hello there."}
      and r.json()["choices"][0]["finish_reason"] == "stop", r.text[:300])
check("client tools: only the last user text reaches converse",
      _captured["req"].message == "what time is it?"
      and not hasattr(_captured["req"], "tools"), vars(_captured["req"]))
check("client tools: nothing of the client's tools comes back",
      "tool_calls" not in r.text and "CLIENT TOOL" not in r.text
      and "get_current_timestamp" not in r.text)
r = _chat({**_tooled, "stream": True})
_tool_frames = [json.loads(e) for e in _stream_events(r) if e != "[DONE]"]
check("client tools: the streamed turn is plain text too",
      r.status_code == 200 and "tool_calls" not in r.text
      and "".join(f["choices"][0]["delta"].get("content", "")
                  for f in _tool_frames) == "Hello there."
      and _tool_frames[-1]["choices"][0]["finish_reason"] == "stop", r.text[:300])

# 8. busy (converse returns 409) -> 429 rate_limit
r = _chat({"model": "BusyBeing", "messages": [{"role": "user", "content": "hi"}]})
check("busy -> 429", r.status_code == 429, r.status_code)
check("429 type = rate_limit_error",
      r.json().get("error", {}).get("type") == "rate_limit_error")
check("busy keeps retry advice and rate_limit_exceeded code",
      r.json()["error"]["code"] == "rate_limit_exceeded"
      and "retry shortly" in r.json()["error"]["message"])

# An unresolved earlier turn is recovery, not ordinary busy. Never resend.
for _stream in (False, True):
    for _trigger in ("TRIGGER_UNRESOLVED", "TRIGGER_UNRESOLVED_STUCK"):
        _before = _captured.get("calls", 0)
        r = _chat({"model": "Ada", "stream": _stream, "messages": [
            {"role": "user", "content": _trigger}]})
        check(f"unresolved ({_trigger}, stream={_stream}) -> distinct safe 503",
              r.status_code == 503 and r.json() == {"error": {
                  "message": "The Hearth is still checking this being's earlier "
                             "turn; nothing was sent. Retrying will not help; "
                             "look at the Lounge.",
                  "type": "service_unavailable_error", "code": "turn_unresolved",
                  "param": None}})
        check("unresolved calls converse exactly once",
              _captured.get("calls", 0) == _before + 1)

# 8b. the being's local model is not running (409 model_not_running) -> 503,
#     not the "busy, retry shortly" 429; the house's sentence is not echoed.
r = _chat({"model": "Ada", "messages": [{"role": "user", "content": "TRIGGER_NOT_RUNNING"}]})
check("model not running -> 503", r.status_code == 503, r.status_code)
check("503 code = model_not_running",
      r.json().get("error", {}).get("code") == "model_not_running")
check("503 says nothing was sent, without the model's name",
      "nothing was sent" in r.json().get("error", {}).get("message", "")
      and "(X)" not in r.text)

# 8c. a model that is still loading is the same kind of refusal, not a retry.
r = _chat({"model": "Ada", "messages": [{"role": "user", "content": "TRIGGER_LOADING"}]})
check("model loading -> 503", r.status_code == 503, r.status_code)
check("503 code = model_loading",
      r.json().get("error", {}).get("code") == "model_loading")
check("503 loading says nothing was sent, without the model's name",
      "still loading" in r.json().get("error", {}).get("message", "")
      and "nothing was sent" in r.json().get("error", {}).get("message", "")
      and "(X)" not in r.text)

# 9. archived (converse raises 403) -> 404 model_not_found
r = _chat({"model": "ArchivedBeing", "messages": [{"role": "user", "content": "hi"}]})
check("archived -> 404", r.status_code == 404, r.status_code)

# 10. mid-stream error event -> error object + [DONE], safe ref, no leak
r = _chat({"model": "Ada", "stream": True,
           "messages": [{"role": "user", "content": "TRIGGER_ERROR"}]})
evs = _stream_events(r)
check("error stream ends [DONE]", evs and evs[-1] == "[DONE]")
err_frames = [json.loads(e) for e in evs if e != "[DONE]" and '"error"' in e]
check("error stream has error object", len(err_frames) == 1, evs)
if err_frames:
    check("error carries ref token, not raw detail",
          "ref:" in err_frames[0]["error"]["message"])
check("error stream: no reasoning leak", "SECRET REASONING" not in r.text)

# 11. non-stream error (no content) -> 502 with safe message
r = _chat({"model": "Ada", "stream": False,
           "messages": [{"role": "user", "content": "TRIGGER_ERROR"}]})
check("non-stream error -> 502", r.status_code == 502, r.status_code)
check("non-stream error message safe (has ref, no reasoning)",
      "ref:" in r.json()["error"]["message"]
      and "SECRET" not in json.dumps(r.json()))

# 12. GET /models -> only the token's allow-set, as OpenAI model objects
r = client.get("/openai/v1/models", headers=AUTH)
check("models 200", r.status_code == 200, r.status_code)
ids = {m["id"] for m in r.json()["data"]}
check("models = token allow-set", ids == {"Ada", "BusyBeing", "ArchivedBeing"}, ids)
check("models unauthorized -> 401",
      client.get("/openai/v1/models").status_code == 401)

# 11b. BUG-25: a non-stream error AFTER partial text is still a 502, never a
#      200 with finish_reason "stop" (which would claim the turn completed).
r = _chat({"model": "Ada", "stream": False,
           "messages": [{"role": "user", "content": "TRIGGER_PARTIAL_ERROR"}]})
check("BUG-25 non-stream partial-then-error -> 502", r.status_code == 502, r.status_code)
check("BUG-25 partial-error message is the safe ref",
      "ref:" in r.json().get("error", {}).get("message", ""))
# Streaming forwards the words as they come, so the half-reply is on the wire —
# but the stream then ends with the error object and never with "stop".
r = _chat({"model": "Ada", "stream": True,
           "messages": [{"role": "user", "content": "TRIGGER_PARTIAL_ERROR"}]})
_frames = [json.loads(e) for e in _stream_events(r) if e != "[DONE]"]
_pe = [f for f in _frames if "error" in f]
check("BUG-25 stream: the words that arrived were forwarded",
      "".join(f["choices"][0]["delta"].get("content", "")
              for f in _frames if "choices" in f) == "Half ", r.text[:300])
check("BUG-25 stream still emits one error object, with the safe ref",
      len(_pe) == 1 and "ref:" in _pe[0]["error"]["message"], _pe)
check("BUG-25 stream: the error is the LAST frame before [DONE]",
      _frames and "error" in _frames[-1] and _stream_events(r)[-1] == "[DONE]")
check("BUG-25 stream: a failed turn never says stop",
      not any(f["choices"][0]["finish_reason"] for f in _frames if "choices" in f))

# 13. BUG-24: with a list_being_names callable, /models + chat intersect the
#     token allow-set with reality — an allowed-but-nonexistent name is excluded
#     from /models and 404s on chat WITHOUT ever reaching converse; a registry
#     error fails open to the allow-set.
_ghost_calls: list = []
async def fake_converse_track(req):
    _ghost_calls.append(req.being)
    return await fake_converse(req)

def beings_for_token_ghost(token):
    return {"Ada", "Ghost"} if token == "good" else None

_existing = {"names": ["Ada"], "raise": False}
def list_being_names_stub():
    if _existing["raise"]:
        raise RuntimeError("registry unavailable")
    return list(_existing["names"])

app2 = FastAPI()
app2.include_router(
    create_openai_facade_router(
        converse=fake_converse_track, make_request=make_request,
        beings_for_token=beings_for_token_ghost,
        list_being_names=list_being_names_stub),
    prefix="/openai/v1")
client2 = TestClient(app2)

r = client2.get("/openai/v1/models", headers=AUTH)
check("BUG-24 /models excludes the nonexistent allowed being",
      {m["id"] for m in r.json()["data"]} == {"Ada"}, r.json())
_ghost_calls.clear()
r = client2.post("/openai/v1/chat/completions", headers=AUTH,
                 json={"model": "Ghost", "messages": [{"role": "user", "content": "hi"}]})
check("BUG-24 chat to nonexistent -> 404", r.status_code == 404, r.status_code)
check("BUG-24 404 code = model_not_found",
      r.json().get("error", {}).get("code") == "model_not_found")
check("BUG-24 converse never called for a nonexistent being", _ghost_calls == [], _ghost_calls)
r = client2.post("/openai/v1/chat/completions", headers=AUTH,
                 json={"model": "Ada", "messages": [{"role": "user", "content": "hi"}]})
check("BUG-24 chat to an existing being still 200", r.status_code == 200, r.status_code)
_existing["raise"] = True
r = client2.get("/openai/v1/models", headers=AUTH)
check("BUG-24 /models fails open to the allow-set on a registry error",
      {m["id"] for m in r.json()["data"]} == {"Ada", "Ghost"}, r.json())
_existing["raise"] = False

bridge_app_early = of.create_facade_bridge_app(create_openai_facade_router(
    converse=fake_converse, make_request=make_request,
    beings_for_token=beings_for_token), beings_for_token=beings_for_token)

import server as server_mod  # noqa: E402 — lazy Letta client; nothing is served or called

# 15. True streaming: the being's words are forwarded as they arrive.
def _run_stream(trigger, cl=None):
    resp = (cl or client).post(
        "/openai/v1/chat/completions", headers=AUTH,
        json={"model": "Ada", "stream": True,
              "messages": [{"role": "user", "content": trigger}]})
    evs = _stream_events(resp)
    frames = [json.loads(e) for e in evs if e != "[DONE]"]
    chunks = [f for f in frames if "choices" in f]
    return types.SimpleNamespace(
        resp=resp, text=resp.text, done=bool(evs) and evs[-1] == "[DONE]",
        frames=frames,
        pieces=[c["choices"][0]["delta"]["content"] for c in chunks
                if "content" in c["choices"][0]["delta"]],
        roles=[c["choices"][0]["delta"]["role"] for c in chunks
               if "role" in c["choices"][0]["delta"]],
        finishes=[c["choices"][0]["finish_reason"] for c in chunks
                  if c["choices"][0]["finish_reason"]],
        errors=[f for f in frames if "error" in f])


_LEAKS = ("SECRET REASONING", "HIDDEN THOUGHT", "some_internal_tool", "DEADBEEF",
          "NOVEL LEAK", "NO TYPE LEAK", "KEYLESS", "msg-", "ARGUMENT LEAK",
          "PATH-LEAK", "EXPLANATION LEAK", "RAWID-LEAK", "a_tool", "route_to_file")

st = _run_stream("S_DELTAS")
check("stream: each delta is its own chunk, in order",
      st.pieces == ["Hel", "lo ", "there."], st.pieces)
check("stream: one role chunk, first; one stop, last; then [DONE]",
      st.roles == ["assistant"] and "role" in st.frames[0]["choices"][0]["delta"]
      and st.finishes == ["stop"]
      and st.frames[-1]["choices"][0]["finish_reason"] == "stop" and st.done,
      st.text[:300])
check("stream: one opaque id across the chunks, no message key on the wire",
      len({f["id"] for f in st.frames}) == 1 and "msg-" not in st.text)

st = _run_stream("S_MULTI")
check("stream: two messages are joined by a blank line, as the stored text is",
      "".join(st.pieces) == "First.\n\nSecond.", st.pieces)
check("stream: the blank line leads the second message's first chunk",
      st.pieces == ["First", ".", "\n\nSecond."], st.pieces)
check("stream: reasoning, tools, unknown and never-seen types are all dropped",
      not any(leak in st.text for leak in _LEAKS),
      [leak for leak in _LEAKS if leak in st.text])
check("stream: a message with no key is not forwarded", "KEYLESS" not in st.text)
check("stream: multi-message turn finishes with stop",
      st.finishes == ["stop"] and not st.errors and st.done)

st = _run_stream("S_TAIL")
check("stream: stored text beyond what was forwarded is sent before stop",
      st.pieces == ["Hello", " there."] and st.finishes == ["stop"], st.pieces)
st = _run_stream("S_REPLAY")
check("stream: a replayed turn sends its stored text whole",
      st.pieces == ["Said before."] and st.roles == ["assistant"]
      and st.finishes == ["stop"], st.pieces)
st = _run_stream("S_TIDIED")
check("stream: stored text that only differs in whitespace is not sent twice",
      st.pieces == ["Hi there. \n"] and st.finishes == ["stop"] and not st.errors,
      st.pieces)
st = _run_stream("S_LATE")
check("stream: nothing is forwarded after the verified result",
      st.pieces == ["Done."] and "LATE" not in st.text and st.finishes == ["stop"],
      st.pieces)

# Text exactness: what "stop" is said about is the stored text, or nothing.
_NOT_STORED = "The reply shown here does not match the reply the Hearth stored."
st = _run_stream("S_NONEXT_BAD")
check("exactness: a `content` that does not extend adds nothing; `delta` is not used",
      st.pieces == ["Hi"] and "SECRET_DELTA_INJECT" not in st.text, st.pieces)
check("exactness: ...and since the stored text differs, an error, never stop",
      st.finishes == [] and len(st.errors) == 1 and "error" in st.frames[-1]
      and st.errors[0]["error"]["message"] == _NOT_STORED and st.done, st.text[-300:])
st = _run_stream("S_NONEXT_SAME")
check("exactness: a repeated `content` with a stray `delta` adds nothing and still stops",
      st.pieces == ["Hi"] and "SECRET_DELTA_INJECT" not in st.text
      and st.finishes == ["stop"] and not st.errors, st.text[-300:])
st = _run_stream("S_DELTA_ONLY")
check("exactness: with no `content` string, `delta` is what is forwarded",
      st.pieces == ["Hel", "lo."] and st.finishes == ["stop"], st.pieces)
st = _run_stream("S_INTERLEAVED")
check("exactness: a return to an earlier message is not appended out of place",
      st.pieces == ["First", "\n\nSecond"], st.pieces)
check("exactness: ...and the stream fails safely: one error, never stop",
      st.finishes == [] and len(st.errors) == 1 and "error" in st.frames[-1]
      and st.errors[0]["error"]["message"] == _NOT_STORED and st.done, st.text[-300:])
st = _run_stream("S_INTERLEAVED_SAME")
check("exactness: a late event that changes nothing in an earlier message is harmless",
      st.pieces == ["First", "\n\nSecond"] and st.finishes == ["stop"] and not st.errors,
      st.text[-300:])
st = _run_stream("S_INTERLEAVED_SPACE")
check("exactness: a whitespace-only late update is withheld and the turn still stops",
      st.pieces == ["First", "\n\nSecond"] and st.finishes == ["stop"] and not st.errors,
      st.text[-300:])
st = _run_stream("S_INTERLEAVED_TAIL")
check("exactness: pieces after a late update are withheld; the stored text supplies the rest",
      st.pieces == ["First", "\n\nSec", "ond"] and "".join(st.pieces) == "First\n\nSecond"
      and st.finishes == ["stop"] and not st.errors, st.pieces)
st = _run_stream("S_MISMATCH")
check("exactness: verified, but not the text that was sent -> error, never stop",
      st.pieces == ["Hello."] and st.finishes == [] and len(st.errors) == 1
      and st.errors[0]["error"]["message"] == _NOT_STORED and "Goodbye" not in st.text,
      st.text[-300:])
st = _run_stream("S_ERROR_FIELDS")
check("exactness: an error event's explanation and category never cross",
      "EXPLANATION LEAK" not in st.text and "stream_error" not in st.text
      and len(st.errors) == 1 and "ref: 0badf00d" in st.errors[0]["error"]["message"],
      st.text[-300:])
for _sample in ("a\r\nb  \n", "  x \r y\t\n\n", "", "plain", "a \n\n b \n"):
    check(f"exactness: the whitespace rule is the owner's own ({_sample!r})",
          of._comparable(_sample) == server_mod._readback_comparable(_sample))

for _trigger, _what in (("S_UNPERSISTED", "a result that was not persisted"),
                        ("S_UNCERTAIN", "an uncertain result"),
                        ("S_NO_RESULT", "a relay that ends with no result"),
                        ("S_RELAY_BREAKS", "a relay that breaks")):
    st = _run_stream(_trigger)
    check(f"stream: {_what} -> words, then one error object, never stop",
          st.pieces == ["Maybe."] and len(st.errors) == 1 and st.finishes == []
          and "error" in st.frames[-1] and st.done, st.text[:300])
    check(f"stream: {_what} -> the fixed not-verified words, nothing raw",
          st.errors and st.errors[0]["error"]["message"] == "Turn result was not verified."
          and "DEADBEEF" not in st.text and "relay broke" not in st.text,
          st.errors)
    if _trigger != "S_RELAY_BREAKS":   # non-stream: left to the app's error boundary
        r = _chat({"model": "Ada", "stream": False,
                   "messages": [{"role": "user", "content": _trigger}]})
        check(f"non-stream: {_what} -> 502, unchanged", r.status_code == 502,
              r.status_code)

# Keep-alive: an SSE comment while nothing is flowing. The interval is the
# router's own knob, so the check is quick.
check("keep-alive: the default interval is 15 seconds", of.KEEPALIVE_SECONDS == 15.0)
st = _run_stream("S_SLOW")
check("keep-alive: none on the default interval for a turn this short",
      ": keep-alive" not in st.text and "".join(st.pieces) == "Slow reply.")
app_fast = FastAPI()
app_fast.include_router(
    create_openai_facade_router(
        converse=fake_converse, make_request=make_request,
        beings_for_token=beings_for_token, keepalive_seconds=0.05),
    prefix="/openai/v1")
client_fast = TestClient(app_fast)
st = _run_stream("S_SLOW", client_fast)
_lines = [ln for ln in st.text.splitlines() if ln]
_ka = [i for i, ln in enumerate(_lines) if ln == ": keep-alive"]
_data = [i for i, ln in enumerate(_lines) if ln.startswith("data:")]
check("keep-alive: comment lines are sent while the model is quiet",
      len(_ka) >= 4, len(_ka))
check("keep-alive: before the first word AND again between words",
      _ka and _data and _ka[0] < _data[0]
      and any(_data[1] < i < _data[2] for i in _ka), (_ka, _data))
check("keep-alive: every line is a data frame or the comment, nothing else",
      all(ln.startswith("data: ") or ln == ": keep-alive" for ln in _lines))
check("keep-alive: the reply is intact around the comments",
      st.pieces == ["Slow ", "reply."] and st.finishes == ["stop"] and st.done,
      st.pieces)
# Sol finding 4: upstream events the façade drops must not put the keep-alive
# off. 0.4 s of reasoning chunks every 10 ms; the client is sent nothing, so it
# must get a comment every 0.05 s all the same.
st = _run_stream("S_THINKING", client_fast)
_lines = [ln for ln in st.text.splitlines() if ln]
_first_data = next(i for i, ln in enumerate(_lines) if ln.startswith("data:"))
check("keep-alive: sent all through a stretch of dropped reasoning events",
      _lines[:_first_data].count(": keep-alive") >= 4,
      _lines[:_first_data].count(": keep-alive"))
check("keep-alive: the reply after the thinking is intact",
      st.pieces == ["Thought about it."] and st.finishes == ["stop"] and st.done
      and all(ln.startswith("data: ") or ln == ": keep-alive" for ln in _lines),
      st.pieces)
r = client_fast.post("/openai/v1/chat/completions", headers=AUTH,
                     json={"model": "Ada", "stream": False,
                           "messages": [{"role": "user", "content": "S_SLOW"}]})
check("keep-alive: the non-stream answer is plain JSON, no comment",
      r.status_code == 200 and "keep-alive" not in r.text
      and r.json()["choices"][0]["message"]["content"] == "Slow reply.")


# The client goes away mid-stream: the relay is closed, and nothing else.
async def _disconnect_case():
    seen = {"closed": False, "yielded": 0}

    async def relay():
        try:
            yield _sse(_say("msg-1", "One", "One"))
            seen["yielded"] += 1
            await asyncio.sleep(30)            # the model is still talking
            yield _sse(_say("msg-1", "One two", " two"))
            seen["yielded"] += 1
        finally:
            seen["closed"] = True

    stream = of._relay_with_keepalive(
        StreamingResponse(relay(), media_type="text/event-stream"), 0.02)
    first = await stream.__anext__()
    quiet = await stream.__anext__()           # a keep-alive tick
    await stream.aclose()                      # the client went away
    for _ in range(5):
        await asyncio.sleep(0)
    return first, quiet, seen

_first, _quiet, _seen = asyncio.run(_disconnect_case())
check("disconnect: the first event came through, then a quiet tick",
      _first.get("content") == "One" and _quiet is None, (_first, _quiet))
check("disconnect: closing the stream closes the relay, mid-wait",
      _seen["closed"] is True and _seen["yielded"] == 1, _seen)



# The same, through the whole app the way the server drives it (Sol finding 3):
# the first frame is on its way out — `send` is blocked — when the client
# disconnects. Starlette cancels the response while it waits in `send`, which
# is OUTSIDE the façade's generator; the relay must still be closed, and its
# pump must be gone, by the time the app returns.
async def _asgi_disconnect_case(target_app):
    body = json.dumps({"model": "Ada", "stream": True, "messages": [
        {"role": "user", "content": "S_HANG"}]}).encode()
    inbox = [{"type": "http.request", "body": body, "more_body": False}]
    gone = asyncio.Event()
    blocked = asyncio.Event()
    sent: list[dict] = []

    async def receive():
        if inbox:
            return inbox.pop(0)
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            blocked.set()
            await asyncio.Event().wait()      # the client has stopped reading

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
             "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/openai/v1/chat/completions",
             "raw_path": b"/openai/v1/chat/completions", "query_string": b"",
             "root_path": "", "client": ("172.23.0.2", 50000),
             "server": ("172.17.0.1", 8089),
             "headers": [(b"authorization", b"Bearer good"),
                         (b"content-type", b"application/json"),
                         (b"content-length", str(len(body)).encode())]}
    before = dict(_hang)
    run = asyncio.create_task(target_app(scope, receive, send))
    await asyncio.wait_for(blocked.wait(), 5)
    gone.set()
    await asyncio.wait_for(run, 5)
    for _ in range(10):
        await asyncio.sleep(0)
    pumps = [t for t in asyncio.all_tasks()
             if "_pump" in repr(t.get_coro()) and not t.done()]
    return (_hang["opened"] - before["opened"], _hang["closed"] - before["closed"],
            len(pumps), [m["type"] for m in sent])

for _label, _target in (("main app", app), ("bridge app", bridge_app_early)):
    _opened, _closed, _pumps, _sent = asyncio.run(_asgi_disconnect_case(_target))
    check(f"disconnect during a send ({_label}): the relay was opened and one frame was on its way",
          _opened == 1 and _sent[:2] == ["http.response.start", "http.response.body"],
          (_opened, _sent))
    check(f"disconnect during a send ({_label}): the relay is closed when the app returns",
          _closed == 1, (_opened, _closed))
    check(f"disconnect during a send ({_label}): no pump task is left behind",
          _pumps == 0, _pumps)

# A helper that is slow to close does not hold the teardown past its deadline,
# and that is said in the log rather than passed over.
async def _slow_helper_case():
    async def stubborn():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)          # still tidying up
            raise

    task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    started = asyncio.get_running_loop().time()
    with mock.patch.object(of, "_HELPER_STOP_SECONDS", 0.05), \
            mock.patch.object(of.logger, "warning") as warned:
        await of._cancel_and_wait(task)
    took = asyncio.get_running_loop().time() - started
    still_running = not task.done()
    await asyncio.gather(task, return_exceptions=True)
    return took, still_running, warned.call_count, task.cancelled()

_took, _still, _warned, _cancelled = asyncio.run(_slow_helper_case())
check("teardown: a helper slow to close is waited for only until the deadline, and it is logged",
      _took < 0.25 and _still and _warned == 1 and _cancelled,
      (_took, _still, _warned, _cancelled))

# 16. Open WebUI background jobs are refused before converse() is called.
#     (a) header present and not empty  -> refused
#     (b) header present and EMPTY      -> an ordinary message; no text check
#     (c) header absent                 -> the text is the only tell
def _task_post(body, headers=None):
    _captured.pop("req", None)
    resp = client.post("/openai/v1/chat/completions", json=body,
                       headers={**AUTH, **(headers or {})})
    return resp, "req" not in _captured      # True = converse never reached


def _mark(header, body):
    """_client_task's own answer for a body, header given exactly (None = absent)."""
    return of._client_task(header, of._ChatCompletionsRequest(**{"model": "Ada", **body}),
                           of._last_user_text(
                               of._ChatCompletionsRequest(**{"model": "Ada", **body}).messages))


# 15b. The turn is the request's FINAL user message. A request that ends in an
#      assistant or tool message (a "continue" action; an imported chat sent
#      with nothing new typed) is refused before converse(): walking back to
#      the earlier user message would re-submit an already-answered turn.
def _msgs(*pairs):
    return of._ChatCompletionsRequest(
        model="Ada", messages=[{"role": r, "content": c} for r, c in pairs]).messages

check("last-user: a plain final user message is the turn",
      of._last_user_text(_msgs(("user", "old"), ("assistant", "a"), ("user", "new"))) == "new")
check("last-user: a trailing system note after the user message is allowed",
      of._last_user_text(_msgs(("user", "new"), ("system", "note"))) == "new")
check("last-user: a request ending in an assistant message is NOT walked back",
      of._last_user_text(_msgs(("user", "already answered"), ("assistant", "reply"))) is None)
check("last-user: a request ending in a tool message is NOT walked back",
      of._last_user_text(_msgs(("user", "already answered"), ("tool", "x"))) is None)
check("last-user: an empty final user message is not walked back",
      of._last_user_text(_msgs(("user", "old"), ("assistant", "a"), ("user", "  "))) is None)
_resp, _untouched = _task_post({"model": "Ada", "stream": True, "messages": [
    {"role": "user", "content": "already answered"},
    {"role": "assistant", "content": "reply"}]})
check("last-user: a continue-style request is a 400 and never reaches converse",
      _resp.status_code == 400 and _untouched, (_resp.status_code, _untouched))

_plain = {"model": "Ada", "messages": [{"role": "user", "content": "hello"}]}
for _task in ("title_generation", "tags_generation", "follow_up_generation",
              "query_generation", "autocomplete_generation", "emoji_generation",
              "function_calling", "memory_review", "context_compaction",
              "some_future_task"):
    r, _untouched = _task_post(_plain, {"X-OWUI-Task": _task})
    check(f"(a) task header {_task} -> 400, converse never called",
          r.status_code == 400 and _untouched
          and r.json()["error"]["code"] == "background_task_refused",
          (r.status_code, _untouched))
r, _untouched = _task_post({**_plain, "stream": True},
                           {"X-OWUI-Task": "title_generation"})
check("(a) task header on a streaming request -> a plain 400, not a stream",
      r.status_code == 400 and _untouched and "data:" not in r.text)
r = client.post("/openai/v1/chat/completions", json=_plain,
                headers={"X-OWUI-Task": "title_generation"})
check("task header without a token is still a 401", r.status_code == 401, r.status_code)
check("the header the façade reads is X-OWUI-Task", of.CLIENT_TASK_HEADER == "X-OWUI-Task")
r, _untouched = _task_post(_plain, {"X-OpenWebUI-Task": "title_generation"})
check("another header name is not the mark", r.status_code == 200 and not _untouched)

# The default job prompts of Open WebUI v0.11.3 and v0.12.3, as they open.
_OWUI_TASK_TEXTS = {
    "title": "### Task:\nGenerate a concise title summarizing the chat history.\n"
             "### Guidelines:\n- The title should clearly represent the main theme",
    "tags": "### Task:\nGenerate 1-3 broad tags categorizing the main themes of the "
            "chat history, along with 1-3 more specific subtopic tags.\n\n### Guidelines:",
    "follow-ups": "### Task:\nSuggest 3-5 relevant follow-up questions or prompts that "
                  "the user might naturally ask next in this conversation as a **user**",
    "follow-ups 0.12.3": "### Task:\nPredict 3-5 useful messages this user might "
                        "naturally send next",
    "queries": "### Task:\nAnalyze the chat history to determine the necessity of "
               "generating search queries, in the given language.",
    "autocomplete": "### Task:\nYou are an autocompletion system. Continue the text "
                    "in `<text>` based on the **completion type**",
    "image prompt": "### Task:\nGenerate a detailed prompt for am image generation "
                    "task based on the given language and context.",
    "context compaction": "### Task:\nSummarize the conversation history that will be "
                          "compacted out of the active chat context.\n\n### Instructions:",
    "emoji": "Your task is to reflect the speaker's likely facial expression through "
             "a fitting emoji. Interpret emotions from the message\n\nMessage: ```hi```",
    "merged answer": "You have been provided with a set of responses from various "
                     "models to the latest user query: \"hi\"\n\nYour task is to synthesize",
    "memory review": "Review the completed conversation turn and decide whether "
                     "long-term memory should change.\n\nMemory types:\n- user: durable",
}
_title = _OWUI_TASK_TEXTS["title"]
for _name, _text in _OWUI_TASK_TEXTS.items():
    _body = {"stream": False, "messages": [{"role": "user", "content": _text}]}
    r, _untouched = _task_post({"model": "Ada", **_body})
    check(f"(c) job text ({_name}), no header -> 400, converse never called",
          r.status_code == 400 and _untouched
          and r.json()["error"]["code"] == "background_task_refused",
          (r.status_code, _untouched))
    check(f"(a) job text ({_name}), header never filled in ({{{{TASK}}}}) -> refused by the header",
          _mark("{{TASK}}", _body) == "header", _mark("{{TASK}}", _body))
    check(f"(b) job text ({_name}), header present and EMPTY -> not refused",
          _mark("", _body) is None and _mark("   ", _body) is None)

# The tool-choosing job: its fixed words are in the SYSTEM message.
_tools_system = ("Available Tools: [{\"name\": \"get_current_timestamp\"}]\n\n"
                 "Your task is to choose and return the correct tool(s) from the list "
                 "of available tools based on the query. Follow these guidelines:\n")
for _name, _user in (("no history", "Query: what time is it?"),
                     ("with history", "History:\nUSER: \"\"\"hi\"\"\"\nQuery: what time is it?")):
    _body = {"messages": [{"role": "system", "content": _tools_system},
                          {"role": "user", "content": _user}]}
    r, _untouched = _task_post({"model": "Ada", **_body})
    check(f"(c) the tool-choosing job ({_name}), no header -> 400, converse never called",
          r.status_code == 400 and _untouched, (r.status_code, _untouched))
    check(f"(b) the tool-choosing job ({_name}), EMPTY header -> not refused",
          _mark("", _body) is None)
check("(c) 'Query: …' with no tools system message is an ordinary message",
      _mark(None, {"messages": [{"role": "user", "content": "Query: what time is it?"}]})
      is None
      and _mark(None, {"messages": [
          {"role": "system", "content": "You may mention Available Tools: none."},
          {"role": "user", "content": "Query: what time is it?"}]}) is None)
check("(c) the tools system message around an ordinary question is not a job",
      _mark(None, {"messages": [{"role": "system", "content": _tools_system},
                                {"role": "user", "content": "what time is it?"}]}) is None)
r, _untouched = _task_post({"model": "Ada", "messages": [
    {"role": "system", "content": "a model-level system prompt"},
    {"role": "user", "content": "\r\n" + _title.replace("\n", "\r\n")}]})
check("(c) job text behind a system message, with CRLF line ends -> 400",
      r.status_code == 400 and _untouched, (r.status_code, _untouched))

# (b) through HTTP: the header is really sent empty, and the turn goes through.
r, _untouched = _task_post({"model": "Ada", "stream": False,
                            "messages": [{"role": "user", "content": _title}]},
                           {"X-OWUI-Task": ""})
check("(b) over HTTP the empty header really is sent",
      "x-owui-task" in r.request.headers and r.request.headers["x-owui-task"] == "")
check("(b) over HTTP: an EMPTY header + the title words, not streamed -> the turn goes through",
      r.status_code == 200 and not _untouched, (r.status_code, _untouched))
for _value in ("", "   "):
    r, _untouched = _task_post(_plain, {"X-OWUI-Task": _value})
    check(f"(b) task header {_value!r} on an ordinary message -> the turn goes through",
          r.status_code == 200 and not _untouched, (r.status_code, _untouched))
# A present header with ANYTHING in it is a job — also one that was never filled
# in. Refusing visibly, with nothing recorded, is the safer way to be wrong.
for _value, _body in (("{{TASK}}", _plain),
                      ("job{{oops}}", {"model": "Ada", "stream": False, "messages": [
                          {"role": "user", "content": "choose a symbol"}]}),
                      ("{{TASK}}", {"model": "Ada", "stream": True, "messages": [
                          {"role": "user", "content": _title}]}),
                      (" {{ ", _plain)):
    r, _untouched = _task_post(_body, {"X-OWUI-Task": _value})
    check(f"(a) header {_value!r} (not filled in) -> 400, converse never called",
          r.status_code == 400 and _untouched
          and r.json()["error"]["code"] == "background_task_refused",
          (r.status_code, _untouched))

# Sol finding 5: a PERSON's first message, not streamed, that opens with a job's
# exact words. With the client's own "ordinary message" mark it goes through.
# Without any header it is refused — the text belt cannot tell, and says so in
# the runbook; this check pins the limit so nobody "documents it away".
_person = {"stream": False, "messages": [{"role": "user", "content":
           "### Task:\nGenerate a concise title summarizing the chat history.\n"
           "Please use my own wording."}]}
check("(b) a person's own first message, EMPTY header -> goes through", _mark("", _person) is None)
check("(c) the same message with NO header is refused (the belt's known cost)",
      _mark(None, _person) == "text")

# What the text belt does NOT refuse (no header).
_PASSES = {
    "the same words, streamed":
        {"stream": True, "messages": [{"role": "user", "content": _title}]},
    "the same words in a conversation that has an assistant turn":
        {"messages": [{"role": "user", "content": "hi"},
                      {"role": "assistant", "content": "hello"},
                      {"role": "user", "content": _title}]},
    "a message that merely quotes the sentence":
        {"messages": [{"role": "user", "content":
                       "Why does it say 'Generate a concise title summarizing the "
                       "chat history.' in my logs?"}]},
    "a message that opens with ### Task: and its own words":
        {"messages": [{"role": "user", "content":
                       "### Task:\nPlease help me plan the week."}]},
    "Open WebUI's retrieval template around a real question":
        {"messages": [{"role": "user", "content":
                       "### Task:\nRespond to the user query using the provided "
                       "context, incorporating inline citations"}]},
    "the title sentence without the ### Task: line":
        {"messages": [{"role": "user", "content":
                       "Generate a concise title summarizing the chat history."}]},
    "a message that says 'your task is' in its own words":
        {"messages": [{"role": "user", "content": "Your task is to rest today."}]},
}
for _name, _body in _PASSES.items():
    r, _untouched = _task_post({"model": "Ada", **_body})
    check(f"(c) not refused: {_name}",
          r.status_code == 200 and not _untouched, (r.status_code, _untouched))

# 14. The bridge door: a separate app with the façade and NOTHING else, an
#     address rule that allows loopback or a docker bridge of this machine and
#     refuses everything else, and no listener at all without a token.
import socket  # noqa: E402

bridge_app = of.create_facade_bridge_app(create_openai_facade_router(
    converse=fake_converse, make_request=make_request,
    beings_for_token=beings_for_token), beings_for_token=beings_for_token)
bridge = TestClient(bridge_app)
_bridge_paths = [getattr(r, "path", "") for r in bridge_app.routes]
check("bridge app: every route is under /openai/v1",
      _bridge_paths and all(p.startswith("/openai/v1/") for p in _bridge_paths),
      _bridge_paths)
for _path in ("/", "/api/health", "/api/converse", "/api/agents", "/docs",
              "/redoc", "/openapi.json", "/v1/models", "/fonts/x.css"):
    check(f"bridge app: {_path} is a 404 (with a token; 401 without)",
          bridge.get(_path, headers=AUTH).status_code == 404
          and bridge.get(_path).status_code == 401,
          (bridge.get(_path, headers=AUTH).status_code, bridge.get(_path).status_code))
check("bridge app: POST /api/converse is a 404",
      bridge.post("/api/converse", headers=AUTH,
                  json={"being": "Ada", "message": "hi"}).status_code == 404)
check("bridge app: the façade answers there (token still required)",
      bridge.get("/openai/v1/models").status_code == 401
      and bridge.get("/openai/v1/models", headers=AUTH).status_code == 200)
r = bridge.post("/openai/v1/chat/completions", headers=AUTH,
                json={"model": "Ada", "messages": [{"role": "user", "content": "hi"}]})
check("bridge app: a turn goes through the same façade", r.status_code == 200
      and r.json()["choices"][0]["message"]["content"] == "Hello there.", r.text[:200])

# The guard: the token and the size are checked BEFORE any body is read.
r = bridge.get("/openai/v1/models")
check("guard: no token -> 401 in the OpenAI error shape",
      r.status_code == 401 and r.json() == {"error": {
          "message": "Invalid or missing API key.", "type": "invalid_request_error",
          "code": "invalid_api_key", "param": None}}, r.text)
for _hdr in ({"Authorization": "Bearer wrong"}, {"Authorization": "good"},
             {"Authorization": "Basic good"}, {"Authorization": "Bearer "},
             {"Authorization": "Bearer s\u00e9cret".encode("utf-8")}):
    r = bridge.post("/openai/v1/chat/completions", headers=_hdr, json=_plain)
    check(f"guard: {list(_hdr.values())[0]!r} -> 401, converse never reached",
          r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key",
          r.status_code)


def _guard_asgi(headers, chunks, *, cap=64, token_ok=True):
    """Drive the guard directly: which body messages did the app get to read,
    and what was sent back?"""
    seen = {"receives": 0, "inner_called": False}
    sent: list[dict] = []

    async def inner(scope, receive, send):
        seen["inner_called"] = True
        more = True
        while more:
            message = await receive()
            more = message.get("more_body", False)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    queue = [{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
             for i, c in enumerate(chunks)]

    async def receive():
        seen["receives"] += 1
        return queue.pop(0)

    async def send(message):
        sent.append(message)

    guard = of.BridgeDoorGuard(
        inner, max_body_bytes=cap,
        beings_for_token=lambda t: {"Ada"} if (token_ok and t == "good") else None)
    asyncio.run(guard({"type": "http", "method": "POST",
                       "path": "/openai/v1/chat/completions",
                       "headers": headers}, receive, send))
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return status, seen, sent


_auth_h = (b"authorization", b"Bearer good")
status, seen, sent = _guard_asgi([(b"content-length", b"999999")], [b"x" * 10],
                                 token_ok=False)
check("guard: no token -> 401 with NO body read and the app never called",
      status == 401 and seen == {"receives": 0, "inner_called": False}, (status, seen))
status, seen, sent = _guard_asgi([_auth_h, (b"content-length", b"65")], [b"x" * 65])
check("guard: Content-Length over the cap -> 413 with NO body read",
      status == 413 and seen == {"receives": 0, "inner_called": False}
      and json.loads(sent[-1]["body"])["error"]["code"] == "request_too_large",
      (status, seen))
status, seen, sent = _guard_asgi([_auth_h, (b"content-length", b"64")], [b"x" * 64])
check("guard: a body exactly at the cap goes through",
      status == 200 and seen["inner_called"], (status, seen))
for _bad_len in (b"lots", b"-5", b""):
    status, seen, sent = _guard_asgi([_auth_h, (b"content-length", _bad_len)], [b"x"])
    check(f"guard: Content-Length {_bad_len!r} -> 413, no body read",
          status == 413 and seen["receives"] == 0, (status, seen))
status, seen, sent = _guard_asgi(
    [_auth_h, (b"transfer-encoding", b"chunked")], [b"x" * 30, b"x" * 30, b"x" * 30,
                                                    b"x" * 30])
check("guard: a body with no length is cut off as it passes the cap -> 413",
      status == 413 and seen["receives"] == 3
      and len([m for m in sent if m["type"] == "http.response.start"]) == 1,
      (status, seen))
status, seen, sent = _guard_asgi(
    [_auth_h, (b"transfer-encoding", b"chunked")], [b"x" * 30, b"x" * 30])
check("guard: a body with no length under the cap goes through",
      status == 200 and seen["receives"] == 2, (status, seen))
check("guard: the cap is 8 MB", of.BRIDGE_MAX_BODY_BYTES == 8 * 1024 * 1024)
_small = TestClient(of.create_facade_bridge_app(
    create_openai_facade_router(converse=fake_converse, make_request=make_request,
                                beings_for_token=beings_for_token),
    beings_for_token=beings_for_token, max_body_bytes=200))
_captured.pop("req", None)
r = _small.post("/openai/v1/chat/completions", headers=AUTH,
                json={"model": "Ada", "messages": [{"role": "user", "content": "x" * 500}]})
check("guard: through the app, an oversized turn is a 413 and never a turn",
      r.status_code == 413 and "req" not in _captured
      and r.json()["error"]["code"] == "request_too_large", r.text[:200])


def _chunked_body():
    blob = json.dumps({"model": "Ada", "messages": [
        {"role": "user", "content": "x" * 500}]}).encode()
    for i in range(0, len(blob), 50):
        yield blob[i:i + 50]


_captured.pop("req", None)
r = _small.post("/openai/v1/chat/completions", content=_chunked_body(),
                headers={**AUTH, "Content-Type": "application/json"})
check("guard: through the app, a chunked oversized turn is a 413 and never a turn",
      r.request.headers.get("content-length") is None
      and r.status_code == 413 and "req" not in _captured
      and r.json()["error"]["code"] == "request_too_large",
      (r.status_code, r.text[:200]))
r = _small.post("/openai/v1/chat/completions", headers=AUTH, json=_plain)
check("guard: through the app, an ordinary turn still works",
      r.status_code == 200, r.status_code)
r = client.post("/openai/v1/chat/completions", headers=AUTH,
                json={"model": "Ada", "messages": [{"role": "user", "content": "x" * 500}]})
_noauth = client.get("/openai/v1/models")
check("guard: the loopback mount is unchanged (no cap); a bad token answers the OpenAI 401 shape",
      r.status_code == 200 and _noauth.status_code == 401
      and _noauth.json()["error"]["code"] == "invalid_api_key")

_IFACES = {"lo": "127.0.0.1", "enp1s0": "192.168.1.2", "wlp2s0": "10.0.0.64",
           "tailscale0": "100.64.0.1", "docker0": "172.17.0.1",
           "br-80344def32c5": "172.18.0.1", "br-lan": "192.168.50.1",
           "br0": "10.9.0.1"}


# A stand-in for /sys/class/net: what the kernel says each interface IS.
import tempfile  # noqa: E402
from unittest import mock  # noqa: E402

_SYS = Path(tempfile.mkdtemp(prefix="facade-sysfs-"))


def _sys_iface(name, *, bridge=False, members=(), physical=False):
    base = _SYS / name
    base.mkdir(parents=True, exist_ok=True)
    if physical:
        (base / "device").mkdir(exist_ok=True)
    if bridge:
        (base / "bridge").mkdir(exist_ok=True)
        (base / "brif").mkdir(exist_ok=True)
        for m in members:
            (base / "brif" / m).mkdir(exist_ok=True)


_sys_iface("veth1a2b3c")                                     # a container's end
_sys_iface("veth4d5e6f")
_sys_iface("enp1s0", physical=True)                        # a network card
_sys_iface("docker0", bridge=True)                           # no container up
_sys_iface("br-80344def32c5", bridge=True, members=("veth1a2b3c", "veth4d5e6f"))
_sys_iface("br-lan", bridge=True, members=("enp1s0",))
_sys_iface("br0", bridge=True)
# a network card that merely carries a docker bridge's NAME (Sol finding 1)
_sys_iface("br-123456abcdef", physical=True)
# a real bridge with the right name, joined to the LAN through a network card
_sys_iface("br-aaaaaaaaaaaa", bridge=True, members=("veth1a2b3c", "enp1s0"))
# a bridge whose member has no entry of its own (cannot be inspected)
_sys_iface("br-bbbbbbbbbbbb", bridge=True, members=("ghost0",))
# a bridge directory with no member list at all
(_SYS / "br-cccccccccccc" / "bridge").mkdir(parents=True)


def _refused(host, ifaces=_IFACES, sysfs=None):
    return of.bridge_bind_refusal(host, ifaces, str(sysfs or _SYS))


check("bind rule: a network card NAMED like a docker bridge is refused",
      _refused("192.168.1.2", {"br-123456abcdef": "192.168.1.2"}) is not None)
check("bind rule: the same card on a bridge-range address is refused too",
      "not a bridge" in (_refused("172.30.0.1", {"br-123456abcdef": "172.30.0.1"}) or ""),
      _refused("172.30.0.1", {"br-123456abcdef": "172.30.0.1"}))
check("bind rule: a rightly named bridge with a physical member is refused",
      "physical member" in (_refused("172.31.0.1", {"br-aaaaaaaaaaaa": "172.31.0.1"}) or ""),
      _refused("172.31.0.1", {"br-aaaaaaaaaaaa": "172.31.0.1"}))
check("bind rule: a bridge whose member cannot be inspected is refused",
      _refused("172.31.0.1", {"br-bbbbbbbbbbbb": "172.31.0.1"}) is not None)
check("bind rule: a bridge whose member list cannot be read is refused",
      "could not be inspected" in (_refused("172.31.0.1", {"br-cccccccccccc": "172.31.0.1"}) or ""),
      _refused("172.31.0.1", {"br-cccccccccccc": "172.31.0.1"}))
# Confirming review 4: the member is listed and its directory can be read, but
# looking for its `device` link fails for a reason other than "not there".
_real_lstat = of.os.lstat


def _lstat_denied(path, *a, **kw):
    if str(path).endswith("veth1a2b3c/device"):
        raise PermissionError(13, "Permission denied", str(path))
    return _real_lstat(path, *a, **kw)


with mock.patch.object(of.os, "lstat", _lstat_denied):
    _answer = _refused("172.18.0.1")
check("bind rule: a member whose device link cannot be looked at is refused, not assumed virtual",
      "could not be inspected" in (_answer or ""), _answer)
check("bind rule: (control) the same bridge, looked at normally, is allowed",
      _refused("172.18.0.1") is None, _refused("172.18.0.1"))
check("bind rule: a docker bridge the kernel view does not know is refused",
      _refused("172.17.0.1", sysfs=_SYS / "nowhere") is not None)
check("bind rule: a bridge with no members (no container up) is allowed",
      _refused("172.17.0.1") is None, _refused("172.17.0.1"))
check("bind rule: loopback needs no inspection",
      _refused("127.0.0.1", sysfs=_SYS / "nowhere") is None)
state, sock, reason = of.open_bridge_door(
    tokens_configured=True, host="192.168.1.2", port=18089,
    interfaces={"br-123456abcdef": "192.168.1.2"}, sysfs_root=str(_SYS))
check("door: a network card named like a docker bridge -> off_address_refused, no socket",
      state == of.BRIDGE_OFF_ADDRESS_REFUSED and sock is None, (state, reason))


check("bind rule: docker0's address is allowed", _refused("172.17.0.1") is None,
      _refused("172.17.0.1"))
check("bind rule: a compose bridge (br-<12 hex>) is allowed",
      _refused("172.18.0.1") is None, _refused("172.18.0.1"))
check("bind rule: loopback is allowed", _refused("127.0.0.1") is None)
check("bind rule: 0.0.0.0 is refused", _refused("0.0.0.0") is not None)
check("bind rule: a LAN address is refused", _refused("192.168.1.2") is not None)
check("bind rule: a Wi-Fi address is refused", _refused("10.0.0.64") is not None)
check("bind rule: a Tailscale address is refused", _refused("100.64.0.1") is not None)
check("bind rule: a hand-made bridge (br-lan, br0) is refused",
      _refused("192.168.50.1") is not None and _refused("10.9.0.1") is not None)
check("bind rule: a bridge address this machine does not have is refused",
      _refused("172.17.0.1", {"lo": "127.0.0.1"}) is not None)
check("bind rule: an address shared with a non-bridge interface is refused",
      _refused("172.17.0.1", {"docker0": "172.17.0.1", "eth9": "172.17.0.1"}) is not None)
check("bind rule: a public address is refused even on docker0",
      _refused("8.8.8.8", {"docker0": "8.8.8.8"}) is not None)
check("bind rule: host names, IPv6, empty and non-strings are refused",
      all(_refused(h) is not None
          for h in ("localhost", "host.docker.internal", "::", "::1", "", None,
                    "172.17.0.1 ", "172.017.0.1")))
check("bind rule: the kernel read gives loopback its address",
      of.local_ipv4_interfaces().get("lo") == "127.0.0.1",
      of.local_ipv4_interfaces())

# A free loopback port for the listener checks (bound and released here).
_s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
_s.bind(("127.0.0.1", 0))
_free_port = _s.getsockname()[1]
_s.close()


def _answers(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


state, sock, reason = of.open_bridge_door(
    tokens_configured=False, host="127.0.0.1", port=_free_port)
check("door: no token -> off_no_token and no socket",
      state == of.BRIDGE_OFF_NO_TOKEN and sock is None, (state, reason))
check("door: no token -> nothing listens", not _answers(_free_port))
for _bad_host in ("0.0.0.0", "192.168.1.2"):
    state, sock, reason = of.open_bridge_door(
        tokens_configured=True, host=_bad_host, port=_free_port, interfaces=_IFACES,
        sysfs_root=str(_SYS))
    check(f"door: {_bad_host} -> off_address_refused, no socket",
          state == of.BRIDGE_OFF_ADDRESS_REFUSED and sock is None and reason,
          (state, reason))
check("door: a refused address leaves nothing listening", not _answers(_free_port))
for _bad_port in ("", "eighty", "80", "70000", None):
    state, sock, reason = of.open_bridge_door(
        tokens_configured=True, host="127.0.0.1", port=_bad_port)
    check(f"door: port {_bad_port!r} -> off_address_refused, no socket",
          state == of.BRIDGE_OFF_ADDRESS_REFUSED and sock is None, (state, reason))
state, sock, reason = of.open_bridge_door(
    tokens_configured=True, host="127.0.0.1", port=str(_free_port))
check("door: with a token, an allowed address listens",
      state == of.BRIDGE_LISTENING and sock is not None and _answers(_free_port),
      (state, reason))
state2, sock2, reason2 = of.open_bridge_door(
    tokens_configured=True, host="127.0.0.1", port=_free_port)
check("door: a taken port -> off_bind_failed, no socket, reason is a type name",
      state2 == of.BRIDGE_OFF_BIND_FAILED and sock2 is None and reason2 == "OSError",
      (state2, reason2))
if sock is not None:
    sock.close()

# The real wiring in server.py: the bridge app it would serve is façade-only,
# and its launch keeps the access log and WebSocket protocol off.
import server  # noqa: E402 — lazy Letta client; nothing is served or called

_srv_paths = [getattr(r, "path", "") for r in server.facade_bridge_app.routes]
check("server.facade_bridge_app: every route is under /openai/v1",
      _srv_paths and all(p.startswith("/openai/v1/") for p in _srv_paths), _srv_paths)
_srv_bridge = TestClient(server.facade_bridge_app)
check("server.facade_bridge_app: no route but the façade's, and the guard is on it",
      any(m.cls is of.BridgeDoorGuard for m in server.facade_bridge_app.user_middleware)
      and all(_srv_bridge.get(p).status_code == 401
              for p in ("/api/health", "/", "/docs", "/openapi.json")))
check("the loopback mount on the main app has no bridge guard",
      not any(m.cls is of.BridgeDoorGuard for m in server.app.user_middleware))
check("server.facade_bridge_app: no token -> 401",
      _srv_bridge.get("/openai/v1/models").status_code == 401)
check("bridge launch: no access log, no WebSocket protocol",
      server.FACADE_BRIDGE_UVICORN_KWARGS.get("access_log") is False
      and server.FACADE_BRIDGE_UVICORN_KWARGS.get("ws") == "none"
      and server.FACADE_BRIDGE_UVICORN_KWARGS.get("proxy_headers") is False)
# The bridge server must leave the process's signals to the main server.
import signal  # noqa: E402
from unittest import mock  # noqa: E402

import uvicorn  # noqa: E402

_bridge_srv = server._facade_bridge_server(uvicorn, server.facade_bridge_app)
with mock.patch.object(signal, "signal") as _sig:
    with _bridge_srv.capture_signals():
        pass
check("bridge server: serve() would register NO signal handler",
      _sig.call_count == 0, _sig.call_args_list)
with mock.patch.object(signal, "signal") as _sig:
    with uvicorn.Server(uvicorn.Config(server.facade_bridge_app,
                                       **server.FACADE_BRIDGE_UVICORN_KWARGS)
                        ).capture_signals():
        pass
check("bridge server: (control) a plain uvicorn server DOES take SIGINT and SIGTERM",
      {c.args[0] for c in _sig.call_args_list} >= {signal.SIGINT, signal.SIGTERM},
      _sig.call_args_list)
check("bridge server: it is a uvicorn server for the bridge app, with a bounded drain",
      isinstance(_bridge_srv, uvicorn.Server)
      and _bridge_srv.config.app is server.facade_bridge_app
      and _bridge_srv.config.timeout_graceful_shutdown
      == server.FACADE_BRIDGE_DRAIN_SECONDS == 5
      and _bridge_srv.config.access_log is False)
# The token lookup costs the same for a hit and a miss (Grok note): the whole
# map is scanned every time, and what is compared is always the same length.
_real_tokens = server._FACADE_TOKENS
_compared: list[tuple[int, int]] = []
_real_compare = server.hmac.compare_digest


def _counting_compare(a, b):
    _compared.append((len(a), len(b)))
    return _real_compare(a, b)


try:
    server._FACADE_TOKENS = {"first-token": {"Ada"}, "second-longer-token-xyz": {"Bea"},
                             "third": set()}
    with mock.patch.object(server.hmac, "compare_digest", _counting_compare):
        _lookups = {}
        for _candidate in ("first-token", "second-longer-token-xyz", "third", "nope",
                           "x" * 500, "s\u00e9cret"):
            _compared.clear()
            _lookups[_candidate] = (server._beings_for_token(_candidate), list(_compared))
    check("token lookup: the right beings for a hit, None for a miss or an empty set",
          _lookups["first-token"][0] == {"Ada"}
          and _lookups["second-longer-token-xyz"][0] == {"Bea"}
          and _lookups["third"][0] is None and _lookups["nope"][0] is None
          and _lookups["x" * 500][0] is None and _lookups["s\u00e9cret"][0] is None
          and server._beings_for_token("") is None
          and server._beings_for_token(None) is None)
    check("token lookup: every entry is compared on every lookup, hit or miss",
          all(len(calls) == 3 for _found, calls in _lookups.values()),
          {k[:12]: len(v[1]) for k, v in _lookups.items()})
    check("token lookup: both sides of every comparison are the same fixed length",
          {pair for _found, calls in _lookups.values() for pair in calls} == {(32, 32)})
finally:
    server._FACADE_TOKENS = _real_tokens

# 17. The lifespan's own launch of the bridge door (Sol finding 8), run for
#     real with everything outside it replaced: a fake socket module (nothing is
#     bound), a fake uvicorn (nothing is served), and the start-up work stubbed.
#     It answers: WHICH app does the bridge listener serve, is it handed the
#     socket the door opened, does it leave signals alone, does a door that
#     cannot open or that dies leave the rest up, and does shutdown stop it.
class _FakeSocket:
    made: list = []
    bind_fails: bool = False        # the Hands door's port is taken

    def __init__(self, *a, **kw):
        self.calls: list = []
        _FakeSocket.made.append(self)

    def setsockopt(self, *a):
        self.calls.append(("setsockopt",))

    def bind(self, addr):
        self.calls.append(("bind", addr))
        if _FakeSocket.bind_fails:
            raise OSError(98, "Address already in use: agent-DEADBEEF")

    def listen(self, n):
        self.calls.append(("listen", n))

    def close(self):
        self.calls.append(("close",))


_fake_socket_mod = types.SimpleNamespace(
    socket=_FakeSocket, AF_INET=2, SOCK_STREAM=1, SOL_SOCKET=1, SO_REUSEADDR=2)


class _FakeListener:
    """Stands in for the asyncio listener uvicorn creates on a socket."""

    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


def _fake_uvicorn(*, bridge_raises=False, bridge_ignores_stop=False,
                  bridge_config_raises=False, proxy_raises=False,
                  proxy_ignores_stop=False, proxy_stop_takes=0.0,
                  proxy_ignores_cancel=False, proxy_config_raises=False):
    import contextlib
    mod = types.ModuleType("uvicorn")
    mod.servers = []

    class Config:
        def __init__(self, app, **kwargs):
            if ((bridge_config_raises and app is server.facade_bridge_app)
                    or (proxy_config_raises and app is server.proxy_app)):
                raise ValueError("bad launch setting: agent-DEADBEEF")
            self.app = app
            self.kwargs = kwargs

    class Server:
        def __init__(self, config):
            self.config = config
            self.should_exit = False
            self.captured_signals = False
            self.sockets = None
            self.finished = False
            self.finished_at = None
            self.cancels = 0
            mod.servers.append(self)

        @contextlib.contextmanager
        def capture_signals(self):          # what the real one does: take them
            self.captured_signals = True
            yield

        async def serve(self, sockets=None):
            with self.capture_signals():    # as uvicorn 0.46.0's serve() does
                self.sockets = sockets
                # startup() makes one asyncio listener per socket; only a
                # NORMAL shutdown() closes them — this fake, like the real
                # thing on a cancel or a crash, never does.
                self.servers = [_FakeListener() for _ in sockets or []]
                is_bridge = self.config.app is server.facade_bridge_app
                is_proxy = self.config.app is server.proxy_app
                if (is_bridge and bridge_raises) or (is_proxy and proxy_raises):
                    raise RuntimeError("the door fell over: agent-DEADBEEF")
                try:
                    while True:
                        try:
                            while (not self.should_exit
                                   or (is_bridge and bridge_ignores_stop)
                                   or (is_proxy and proxy_ignores_stop)):
                                await asyncio.sleep(0.005)
                            if is_proxy and proxy_stop_takes:
                                # a correct shutdown that takes a while (the
                                # app's shutdown handler waiting on a write)
                                await asyncio.sleep(proxy_stop_takes)
                            break
                        except asyncio.CancelledError:
                            self.cancels += 1
                            if (is_proxy and proxy_ignores_cancel
                                    and self.cancels == 1):
                                continue        # swallows the first cancel
                            raise
                finally:
                    self.finished = True
                    self.finished_at = _time.monotonic()

    mod.Config, mod.Server = Config, Server
    return mod


async def _noop(*a, **kw):
    return None


import time as _time  # noqa: E402

_HANDS_TEST_DRAIN = 0.05
_HANDS_TEST_PLAIN_GRACE = 0.6       # stands in for letta_proxy's 75 s
_HANDS_TEST_STOP_GRACE = 0.05

import letta_proxy as _letta_proxy  # noqa: E402


async def _lifespan_case(*, door=None, proxy_bind_fails=False, **uv_kwargs):
    """Run server.lifespan once. `door` is what open_bridge_door returns."""
    bridge_sock = _FakeSocket()
    door = door or (of.BRIDGE_LISTENING, bridge_sock, "")
    door_calls: list = []

    def fake_open_bridge_door(**kw):
        door_calls.append(kw)
        return door

    fake_uv = _fake_uvicorn(**uv_kwargs)
    store = types.SimpleNamespace(cleanup=lambda **kw: None,
                                  abandon_orphaned_mutations=lambda: None,
                                  unresolved_counts=lambda: {})
    _FakeSocket.made.clear()
    seen: dict = {"stop_waits": {}}
    real_stop = server._stop_subordinate

    async def spy_stop(task, name, wait_seconds, *a, **kw):
        seen["stop_waits"][name] = wait_seconds
        return await real_stop(task, name, wait_seconds, *a, **kw)

    saved_status = dict(server._facade_bridge_status)
    import contextlib
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(sys.modules, {"uvicorn": fake_uv}))
        for target, name, value in (
                (server, "socket", _fake_socket_mod),
                (of, "open_bridge_door", fake_open_bridge_door),
                (server, "_turn_store", lambda: store),
                (server, "_drop_orphaned_claims", lambda: 0),
                (server, "_sleeptime_reconcile_at_start", _noop),
                (server, "_reconcile_sweeper", _noop),
                (server, "client", types.SimpleNamespace(
                    agents=types.SimpleNamespace(list=lambda: []))),
                (server, "_vault_snapshot", lambda: None),
                (server, "_vault_warning_line", lambda v: None),
                (server, "comfyui_watcher", _noop),
                (server, "_hands_recover_interrupted", _noop),
                (server, "hands_request_watcher", _noop),
                (server.owned_job, "shutdown", _noop),
                (server.logging, "basicConfig", lambda **kw: None),
                (server, "FACADE_BRIDGE_DRAIN_SECONDS", 0.05),
                (server, "FACADE_BRIDGE_STOP_GRACE_SECONDS", 0.05),
                (server, "HANDS_PROXY_DRAIN_SECONDS", _HANDS_TEST_DRAIN),
                (server, "HANDS_PROXY_STOP_GRACE_SECONDS", _HANDS_TEST_STOP_GRACE),
                (_letta_proxy, "plain_shutdown_grace", lambda: _HANDS_TEST_PLAIN_GRACE),
                (server, "SUBORDINATE_CANCEL_WAIT_SECONDS", 0.3),
                (server, "_stop_subordinate", spy_stop),
                (_FakeSocket, "bind_fails", proxy_bind_fails)):
            # create=True: a tree without the Hands limits still runs, and the
            # checks below say what it lacks.
            stack.enter_context(mock.patch.object(target, name, value,
                                                  create=True))
        log_error = stack.enter_context(mock.patch.object(server.logger, "error"))
        try:
            async with server.lifespan(server.app):
                for _ in range(5):
                    await asyncio.sleep(0.01)
                seen["up_status"] = dict(server._facade_bridge_status)
                seen["up_servers"] = list(fake_uv.servers)
                seen["up_finished"] = [srv.finished for srv in fake_uv.servers]
                seen["yielded"] = True
                seen["stop_at"] = _time.monotonic()
            seen["down_status"] = dict(server._facade_bridge_status)
        except ValueError as e:         # start-up itself failed (and says so)
            seen["startup_raised"] = e
        finally:
            server._facade_bridge_status.clear()
            server._facade_bridge_status.update(saved_status)
            server._reconcile_armed = False
        seen["errors"] = [c.args[0] % c.args[1:] if len(c.args) > 1 else c.args[0]
                          for c in log_error.call_args_list]
    # how many times each server's listeners had been closed AT the moment the
    # lifespan returned (later closes, at loop teardown, do not count)
    seen["listener_closes_at_exit"] = {
        id(srv): [l.closed for l in getattr(srv, "servers", [])]
        for srv in fake_uv.servers}
    seen.update(servers=fake_uv.servers, door_calls=door_calls, bridge_sock=bridge_sock,
                proxy_socks=[sk for sk in _FakeSocket.made if sk is not bridge_sock])
    return seen


def _by_app(seen, the_app):
    return [srv for srv in seen["servers"] if srv.config.app is the_app]


def _plain_fake_captures():
    """The fake uvicorn's own Server, with nothing overridden, started and
    stopped: does serving it take the signals (as uvicorn 0.46.0 does)?"""
    async def go():
        mod = _fake_uvicorn()
        srv = mod.Server(mod.Config(server.proxy_app))
        task = asyncio.create_task(srv.serve(sockets=[_FakeSocket()]))
        await asyncio.sleep(0.01)
        srv.should_exit = True
        await task
        return srv.captured_signals
    return asyncio.run(go())


_ls = asyncio.run(_lifespan_case())
_bridge_srvs = _by_app(_ls, server.facade_bridge_app)
_proxy_srvs = _by_app(_ls, server.proxy_app)
check("launch: the lifespan starts exactly two subordinate servers",
      len(_ls["servers"]) == 2 and len(_bridge_srvs) == 1 and len(_proxy_srvs) == 1,
      [type(srv.config.app).__name__ for srv in _ls["servers"]])
check("launch: the bridge listener serves the BRIDGE app — not proxy_app, not the main app",
      len(_bridge_srvs) == 1 and _bridge_srvs[0].config.app is server.facade_bridge_app
      and server.facade_bridge_app is not server.proxy_app
      and server.facade_bridge_app is not server.app)
check("launch: it is handed the very socket the door opened, and only that one",
      _bridge_srvs and _bridge_srvs[0].sockets == [_ls["bridge_sock"]]
      and _proxy_srvs[0].sockets != [_ls["bridge_sock"]], _bridge_srvs[0].sockets)
check("launch: the Hands door still gets its own socket on its own port",
      len(_ls["proxy_socks"]) == 1 and _proxy_srvs[0].sockets == _ls["proxy_socks"]
      and ("bind", (server.HEARTH_HOST, server.HANDS_PROXY_PORT)) in _ls["proxy_socks"][0].calls,
      [sk.calls for sk in _ls["proxy_socks"]])
check("launch: the door is asked to open with the configured address and the token test",
      len(_ls["door_calls"]) == 1 and _ls["door_calls"][0] == {
          "tokens_configured": server._facade_tokens_usable(),
          "host": server.FACADE_BRIDGE_HOST, "port": server.FACADE_BRIDGE_PORT},
      _ls["door_calls"])
check("launch: the bridge server uses the bridge launch settings (no access log, no ws)",
      _bridge_srvs[0].config.kwargs == server.FACADE_BRIDGE_UVICORN_KWARGS
      and _bridge_srvs[0].config.kwargs["access_log"] is False
      and _bridge_srvs[0].config.kwargs["ws"] == "none", _bridge_srvs[0].config.kwargs)
check("launch: the bridge server does NOT capture process signals",
      _bridge_srvs[0].captured_signals is False)
check("launch: the Hands door's server does NOT capture process signals either",
      _proxy_srvs[0].captured_signals is False)
check("launch: (control) the fake's plain server, served the way uvicorn serves, does capture them",
      _plain_fake_captures() is True)
check("launch: the Hands door serves proxy_app — not the bridge app, not the main app",
      _proxy_srvs[0].config.app is server.proxy_app
      and server.proxy_app is not server.app
      and server.proxy_app is not server.facade_bridge_app)
check("launch: the Hands door keeps its launch settings (no access log, no ws) and gains a bounded drain",
      _proxy_srvs[0].config.kwargs == {**server.PROXY_UVICORN_KWARGS,
                                       "timeout_graceful_shutdown": _HANDS_TEST_DRAIN}
      and _proxy_srvs[0].config.kwargs["access_log"] is False
      and _proxy_srvs[0].config.kwargs["ws"] == "none", _proxy_srvs[0].config.kwargs)
check("launch: /api/health's state is `listening` while it runs",
      _ls["up_status"]["state"] == of.BRIDGE_LISTENING and _ls["up_status"]["reason"] == "",
      _ls["up_status"])
check("shutdown: both subordinate servers are told to stop, and have stopped",
      all(srv.should_exit and srv.finished for srv in _ls["servers"])
      and _ls["up_finished"] == [False, False], _ls["up_finished"])
check("launch: nothing was logged as an error on the ordinary path", _ls["errors"] == [],
      _ls["errors"])


def _released(seen, srv):
    """Did this bridge server let go of its listener and its socket?"""
    return (bool(srv.servers) and all(ls.closed >= 1 for ls in srv.servers)
            and ("close",) in seen["bridge_sock"].calls)


def _hands_released(seen, srv):
    """Did the Hands door's server let go of its listener and its socket?"""
    return (bool(srv.servers) and all(ls.closed >= 1 for ls in srv.servers)
            and len(seen["proxy_socks"]) == 1
            and ("close",) in seen["proxy_socks"][0].calls)


check("shutdown: the bridge's listener and its socket are closed",
      _released(_ls, _bridge_srvs[0]),
      ([ls.closed for ls in _bridge_srvs[0].servers], _ls["bridge_sock"].calls))
check("shutdown: the Hands door's listener and its socket are closed",
      _hands_released(_ls, _proxy_srvs[0]),
      ([ls.closed for ls in _proxy_srvs[0].servers],
       [sk.calls for sk in _ls["proxy_socks"]]))

for _state, _words in ((of.BRIDGE_OFF_BIND_FAILED, "the bind failed"),
                       (of.BRIDGE_OFF_ADDRESS_REFUSED, "the address was refused")):
    _ls = asyncio.run(_lifespan_case(door=(_state, None, "SomeReason")))
    check(f"isolation ({_state}): the Hearth still starts; only the Hands door is served",
          _ls.get("yielded") is True and len(_ls["servers"]) == 1
          and _ls["servers"][0].config.app is server.proxy_app,
          [srv.config.app is server.proxy_app for srv in _ls["servers"]])
    check(f"isolation ({_state}): health says so, and one error line names it",
          _ls["up_status"]["state"] == _state and _ls["up_status"]["reason"] == "SomeReason"
          and len(_ls["errors"]) == 1 and _words in _ls["errors"][0]
          and "NOT listening" in _ls["errors"][0], (_ls["up_status"], _ls["errors"]))
_ls = asyncio.run(_lifespan_case(door=(of.BRIDGE_OFF_NO_TOKEN, None, "no façade token is configured")))
check("isolation (no token): no bridge server is made, and it is not an error",
      _ls.get("yielded") is True and len(_ls["servers"]) == 1
      and _ls["servers"][0].config.app is server.proxy_app and _ls["errors"] == []
      and _ls["up_status"]["state"] == of.BRIDGE_OFF_NO_TOKEN, (_ls["up_status"], _ls["errors"]))

_ls = asyncio.run(_lifespan_case(bridge_raises=True))
_proxy_srvs = _by_app(_ls, server.proxy_app)
check("isolation (the door's server dies): the Hearth stays up and the Hands door runs on",
      _ls.get("yielded") is True and _ls["up_finished"][_ls["up_servers"].index(_proxy_srvs[0])] is False)
check("isolation (the door's server dies): its listener and its socket are closed",
      _released(_ls, _by_app(_ls, server.facade_bridge_app)[0]),
      _ls["bridge_sock"].calls)
check("isolation (the door's server dies): health says `down`; the log line has a ref, not the text",
      _ls["up_status"]["state"] == of.BRIDGE_DOWN
      and any("the door is DOWN" in e for e in _ls["errors"])
      and not any("DEADBEEF" in e or "fell over" in e for e in _ls["errors"]),
      (_ls["up_status"], _ls["errors"]))

_ls = asyncio.run(_lifespan_case(bridge_config_raises=True))
check("isolation (the door's server cannot be built): the Hearth starts, the Hands door runs",
      _ls.get("yielded") is True and len(_ls["servers"]) == 1
      and _ls["servers"][0].config.app is server.proxy_app)
check("isolation (the door's server cannot be built): the prepared socket is closed",
      ("close",) in _ls["bridge_sock"].calls, _ls["bridge_sock"].calls)
check("isolation (the door's server cannot be built): health `down`, a ref in the log, no raw text",
      _ls["up_status"]["state"] == of.BRIDGE_DOWN
      and any("could not be started" in e for e in _ls["errors"])
      and not any("DEADBEEF" in e or "bad launch" in e for e in _ls["errors"]),
      (_ls["up_status"], _ls["errors"]))


# The same on the REAL uvicorn class: serve() is cut short before uvicorn's own
# shutdown (which is the only place uvicorn closes its listeners).
def _real_hands_server():
    """The Hands door's server on the REAL uvicorn, built as the lifespan
    builds it. None on a tree that has no such server."""
    make = getattr(server, "_subordinate_server", None)
    if make is None:
        return None
    return make(uvicorn, uvicorn.Config(
        server.proxy_app, **server.PROXY_UVICORN_KWARGS,
        timeout_graceful_shutdown=server.HANDS_PROXY_DRAIN_SECONDS))


async def _abnormal_serve(kind, make=None):
    srv = (make or (lambda: server._facade_bridge_server(
        uvicorn, server.facade_bridge_app)))()
    listener, sock = _FakeListener(), _FakeSocket()

    async def cut_short(self, sockets=None):
        self.servers = [listener]
        if kind == "fails":
            raise RuntimeError("startup fell over")
        await asyncio.sleep(60)

    with mock.patch.object(uvicorn.Server, "_serve", cut_short):
        task = asyncio.create_task(srv.serve(sockets=[sock]))
        await asyncio.sleep(0.01)
        if kind == "cancelled":
            task.cancel()
        outcome = (await asyncio.gather(task, return_exceptions=True))[0]
    return type(outcome).__name__, listener.closed, sock.calls

for _kind, _expect in (("fails", "RuntimeError"), ("cancelled", "CancelledError")):
    _outcome, _listener_closed, _sock_calls = asyncio.run(_abnormal_serve(_kind))
    check(f"real bridge server, serve() {_kind}: the listener and the socket are closed",
          _outcome == _expect and _listener_closed >= 1 and ("close",) in _sock_calls,
          (_outcome, _listener_closed, _sock_calls))

# ---- The Hands door (2026-10-12): the same treatment, the same cases. -------
_hands_srv = _real_hands_server()
check("real Hands server: it exists, is a uvicorn server for proxy_app, with a bounded drain",
      _hands_srv is not None and isinstance(_hands_srv, uvicorn.Server)
      and _hands_srv.config.app is server.proxy_app
      and _hands_srv.config.timeout_graceful_shutdown
      == server.HANDS_PROXY_DRAIN_SECONDS == 5
      and server.HANDS_PROXY_STOP_GRACE_SECONDS == 5
      and _hands_srv.config.access_log is False)
if _hands_srv is not None:
    with mock.patch.object(signal, "signal") as _sig:
        with _hands_srv.capture_signals():
            pass
    check("real Hands server: serve() would register NO signal handler",
          _sig.call_count == 0, _sig.call_args_list)
    for _kind, _expect in (("fails", "RuntimeError"), ("cancelled", "CancelledError")):
        _outcome, _listener_closed, _sock_calls = asyncio.run(
            _abnormal_serve(_kind, _real_hands_server))
        check(f"real Hands server, serve() {_kind}: the listener and the socket are closed",
              _outcome == _expect and _listener_closed >= 1 and ("close",) in _sock_calls,
              (_outcome, _listener_closed, _sock_calls))
else:
    for _name in ("serve() would register NO signal handler",
                  "serve() fails: the listener and the socket are closed",
                  "serve() cancelled: the listener and the socket are closed"):
        check(f"real Hands server: {_name}", False, "no such server in this tree")
check("the Hands door's old signal line is gone (uvicorn 0.46.0 never reads it)",
      "install_signal_handlers = " not in
      Path(server.__file__).read_text(encoding="utf-8"))

# This one pins behaviour the change must NOT alter (the eager fail-closed
# bind): it passes before and after.
_ls = asyncio.run(_lifespan_case(proxy_bind_fails=True))
check("Hands isolation (its port cannot be bound): the Hearth starts, no Hands server, the bridge door runs",
      _ls.get("yielded") is True and len(_ls["servers"]) == 1
      and _ls["servers"][0].config.app is server.facade_bridge_app
      and _ls["up_status"]["state"] == of.BRIDGE_LISTENING,
      [type(srv.config.app).__name__ for srv in _ls["servers"]])
check("Hands isolation (its port cannot be bound): the socket is closed; one error line, no raw text",
      len(_ls["proxy_socks"]) == 1 and ("close",) in _ls["proxy_socks"][0].calls
      and ("listen", 128) not in _ls["proxy_socks"][0].calls
      and len(_ls["errors"]) == 1 and "Hands" in _ls["errors"][0]
      and "could NOT bind" in _ls["errors"][0] and "DEADBEEF" not in _ls["errors"][0],
      ([sk.calls for sk in _ls["proxy_socks"]], _ls["errors"]))

_ls = asyncio.run(_lifespan_case(proxy_raises=True))
_proxy_srvs = _by_app(_ls, server.proxy_app)
_bridge_srvs = _by_app(_ls, server.facade_bridge_app)
check("Hands isolation (its server dies): the Hearth stays up, the bridge door runs on, "
      "and the dead door's listener and socket are closed",
      _ls.get("yielded") is True and len(_proxy_srvs) == 1 and len(_bridge_srvs) == 1
      and _ls["up_finished"][_ls["up_servers"].index(_bridge_srvs[0])] is False
      and _ls["up_status"]["state"] == of.BRIDGE_LISTENING
      and _hands_released(_ls, _proxy_srvs[0]),
      ([ls.closed for ls in (_proxy_srvs[0].servers or [])],
       [sk.calls for sk in _ls["proxy_socks"]]))
check("Hands isolation (its server dies): the log says the door is DOWN, with a ref, not the text "
      "— and the door's socket is not left open behind that line",
      any("the Hands cage door is DOWN" in e and "[ref=" in e for e in _ls["errors"])
      and not any("DEADBEEF" in e or "fell over" in e for e in _ls["errors"])
      and ("close",) in _ls["proxy_socks"][0].calls,
      (_ls["errors"], [sk.calls for sk in _ls["proxy_socks"]]))

import time as _time  # noqa: E402


async def _bounded(coro, seconds):
    """A case that must end by itself: None if it has not after `seconds`."""
    try:
        return await asyncio.wait_for(coro, seconds)
    except asyncio.TimeoutError:
        return None

_t0 = _time.monotonic()
_ls = asyncio.run(_bounded(_lifespan_case(proxy_ignores_stop=True), 5))
_took = _time.monotonic() - _t0
check("Hands shutdown: a Hands server that will not stop does not hold the Hearth's stop",
      _ls is not None and _took < 3, _took)
if _ls is not None:
    _proxy_srvs = _by_app(_ls, server.proxy_app)
    check("Hands shutdown: it is cancelled after the bounded wait, and the log says so",
          _proxy_srvs[0].should_exit and _proxy_srvs[0].finished
          and any("letta proxy: did not stop in time" in e for e in _ls["errors"]),
          (_took, _ls["errors"]))
    check("Hands shutdown: a Hands server that had to be cancelled leaves no listener or socket open",
          _hands_released(_ls, _proxy_srvs[0]),
          ([ls.closed for ls in _proxy_srvs[0].servers],
           [sk.calls for sk in _ls["proxy_socks"]]))
else:
    for _name in ("it is cancelled after the bounded wait, and the log says so",
                  "a Hands server that had to be cancelled leaves no listener or socket open"):
        check(f"Hands shutdown: {_name}", False, "the stop never ended")

# ---- Fix round (2026-10-12): the Hands door's stop budget. ------------------
# proxy_app's shutdown handler may wait for plain writes already sent to Letta
# (letta_proxy.drain_plain_owners). The Hearth's stop must not cancel the door
# inside that wait.
_plain_timeout = _letta_proxy._PLAIN_TIMEOUT
_hands_wait = getattr(server, "_hands_stop_wait", lambda: None)()
_plain_grace = getattr(_letta_proxy, "plain_shutdown_grace", lambda: None)()
with mock.patch.object(_letta_proxy, "_PLAIN_TIMEOUT",
                       _letta_proxy.httpx.Timeout(0.4, connect=0.2)):
    _plain_grace_follows = (
        getattr(_letta_proxy, "plain_shutdown_grace", lambda: None)(),
        getattr(server, "_hands_stop_wait", lambda: None)())
check("Hands stop budget: it follows the plain forward's timeouts when they change (read when asked)",
      _plain_grace_follows[0] is not None and abs(_plain_grace_follows[0] - 0.6) < 1e-9
      and _plain_grace_follows[1] is not None
      and abs(_plain_grace_follows[1] - (server.HANDS_PROXY_DRAIN_SECONDS + 0.6
                                         + server.HANDS_PROXY_STOP_GRACE_SECONDS)) < 1e-9,
      _plain_grace_follows)
check("Hands stop budget: letta_proxy's plain grace is its own connect + read timeouts",
      _plain_grace is not None
      and _plain_grace == _plain_timeout.connect + _plain_timeout.read, _plain_grace)
check("Hands stop budget: connection drain + the plain grace + the stop grace, from the constants",
      _hands_wait is not None and _plain_grace is not None
      and _hands_wait == (server.HANDS_PROXY_DRAIN_SECONDS + _plain_grace
                          + server.HANDS_PROXY_STOP_GRACE_SECONDS)
      and _hands_wait >= server.HANDS_PROXY_DRAIN_SECONDS + _plain_grace
      and _hands_wait > (server.FACADE_BRIDGE_DRAIN_SECONDS
                         + server.FACADE_BRIDGE_STOP_GRACE_SECONDS), _hands_wait)

_ls = asyncio.run(_bounded(_lifespan_case(), 5))
check("Hands stop budget: the lifespan gives the Hands door the whole budget, the bridge door its short one",
      _ls is not None
      and _ls["stop_waits"].get("letta proxy")
      == _HANDS_TEST_DRAIN + _HANDS_TEST_PLAIN_GRACE + _HANDS_TEST_STOP_GRACE
      and _ls["stop_waits"].get("openai façade bridge door") == 0.05 + 0.05,
      _ls and _ls["stop_waits"])

# A correct shutdown that takes longer than drain + stop grace (the old
# budget) and less than the new one: it must be left to finish.
_slow = _HANDS_TEST_DRAIN + _HANDS_TEST_STOP_GRACE + 0.25
_t0 = _time.monotonic()
_ls = asyncio.run(_bounded(_lifespan_case(proxy_stop_takes=_slow), 5))
_took = _time.monotonic() - _t0
check("Hands stop budget: a shutdown slower than drain + stop grace but inside the budget is NOT cancelled",
      _ls is not None and _by_app(_ls, server.proxy_app)[0].cancels == 0
      and _by_app(_ls, server.proxy_app)[0].finished and _took >= _slow
      and not any("did not stop in time" in e for e in _ls["errors"])
      and _ls["errors"] == [],
      (_took, _ls and _ls["errors"], _ls and _by_app(_ls, server.proxy_app)[0].cancels))

# A server task that ignores its cancel cannot hold the stop.
_t0 = _time.monotonic()
_ls = asyncio.run(_bounded(
    _lifespan_case(proxy_ignores_stop=True, proxy_ignores_cancel=True), 5))
_took = _time.monotonic() - _t0
check("Hands stop: a server that ignores its cancel is given up on after a deadline, loudly",
      _ls is not None and _took < 3
      and any("letta proxy: did not stop in time" in e for e in _ls["errors"])
      and any("letta proxy" in e and "IGNORED the cancel" in e for e in _ls["errors"]),
      (_took, _ls and _ls["errors"]))
_stuck_closes = (_ls["listener_closes_at_exit"].get(
    id(_by_app(_ls, server.proxy_app)[0]), []) if _ls else [])
check("Hands stop: giving up on a stuck server closes the door's listeners before the stop goes on",
      bool(_stuck_closes) and all(n >= 1 for n in _stuck_closes), _stuck_closes)


# The Hands door's server cannot be built AFTER its socket is bound and
# listening: start-up still fails loudly (as it always did), and the socket
# is released rather than left listening with nothing behind it.
_ls = asyncio.run(_bounded(_lifespan_case(proxy_config_raises=True), 5))
check("Hands door cannot be built after listen: start-up fails with the original error, as before",
      _ls is not None and isinstance(_ls.get("startup_raised"), ValueError)
      and _ls.get("yielded") is None and _ls["servers"] == [],
      _ls and (_ls.get("startup_raised"), _ls.get("yielded")))
check("Hands door cannot be built after listen: the bound, listening socket is closed",
      _ls is not None and len(_ls["proxy_socks"]) == 1
      and ("listen", 128) in _ls["proxy_socks"][0].calls
      and _ls["proxy_socks"][0].calls[-1] == ("close",),
      _ls and [sk.calls for sk in _ls["proxy_socks"]])

# Both doors refuse to stop: each is cancelled at ITS OWN deadline, counted
# from the same moment — the bridge door does not wait behind the Hands door.
_ls = asyncio.run(_bounded(
    _lifespan_case(proxy_ignores_stop=True, bridge_ignores_stop=True), 5))
if _ls is not None:
    _p, _b = _by_app(_ls, server.proxy_app)[0], _by_app(_ls, server.facade_bridge_app)[0]
    _p_after, _b_after = _p.finished_at - _ls["stop_at"], _b.finished_at - _ls["stop_at"]
    _hands_budget = _HANDS_TEST_DRAIN + _HANDS_TEST_PLAIN_GRACE + _HANDS_TEST_STOP_GRACE
    check("both doors stuck: the bridge door is cancelled at its own short deadline, not after the Hands door's",
          0.1 <= _b_after < _hands_budget - 0.2 and _b_after < _p_after
          and _hands_budget <= _p_after < _hands_budget + 0.4
          and sum("did not stop in time" in e for e in _ls["errors"]) == 2,
          (_b_after, _p_after, _ls["errors"]))
else:
    check("both doors stuck: the bridge door is cancelled at its own short deadline, not after the Hands door's",
          False, "the stop never ended")


# On the cancel path the app's own lifespan task is cancelled too. REAL
# uvicorn: its Server, its main loop, its shutdown and its LifespanOn; only
# the listener part of startup is left out (nothing is bound).
async def _lifespan_cancel_case():
    state = {"shutdown_began": False, "shutdown_cancelled": False}

    async def slow_app(scope, receive, send):
        assert scope["type"] == "lifespan"
        await receive()
        await send({"type": "lifespan.startup.complete"})
        await receive()
        state["shutdown_began"] = True
        try:
            await asyncio.sleep(60)             # a shutdown handler that hangs
        except asyncio.CancelledError:
            state["shutdown_cancelled"] = True
            raise

    async def startup_without_listeners(self, sockets=None):
        await self.lifespan.startup()
        self.servers = []
        self.started = True

    make = getattr(server, "_subordinate_server", None)
    find = getattr(server, "_subordinate_lifespan_tasks", None)
    if make is None or find is None:
        return None
    srv = make(uvicorn, uvicorn.Config(
        slow_app, **server.PROXY_UVICORN_KWARGS,
        timeout_graceful_shutdown=0.05))
    with mock.patch.object(uvicorn.Server, "startup", startup_without_listeners), \
            mock.patch.object(server, "SUBORDINATE_CANCEL_WAIT_SECONDS", 1.0), \
            mock.patch.object(server.logger, "error") as log_error:
        task = asyncio.create_task(srv.serve(sockets=[_FakeSocket()]))
        await asyncio.sleep(0.05)
        state["found_while_up"] = len(find(srv))
        state["found_for_a_stranger"] = len(find(object()))
        srv.should_exit = True
        await server._stop_subordinate(task, "test door", 0.4, srv)
        await asyncio.sleep(0.05)
        state["left_over"] = len(find(srv))
        state["task_done"] = task.done()
        state["errors"] = [c.args[0] % c.args[1:] for c in log_error.call_args_list]
    return state

_lc = asyncio.run(_bounded(_lifespan_cancel_case(), 10))
check("real uvicorn: the server's lifespan task is found (one), and none for an unrelated object",
      bool(_lc) and _lc["found_while_up"] == 1 and _lc["found_for_a_stranger"] == 0, _lc)
check("real uvicorn: a stop that has to cancel also cancels the app's hanging shutdown handler",
      bool(_lc) and _lc["shutdown_began"] and _lc["shutdown_cancelled"]
      and _lc["task_done"] and _lc["left_over"] == 0
      and any("did not stop in time" in e for e in _lc["errors"])
      and not any("IGNORED" in e for e in _lc["errors"]), _lc)

_t0 = _time.monotonic()
_ls = asyncio.run(_lifespan_case(bridge_ignores_stop=True))
_took = _time.monotonic() - _t0
_bridge_srvs = _by_app(_ls, server.facade_bridge_app)
check("shutdown: a bridge server that had to be cancelled leaves no listener or socket open",
      _released(_ls, _bridge_srvs[0]),
      ([ls.closed for ls in _bridge_srvs[0].servers], _ls["bridge_sock"].calls))
check("shutdown: a bridge server that will not stop is cancelled after the bounded wait",
      _bridge_srvs[0].should_exit and _bridge_srvs[0].finished and _took < 3
      and any("did not stop in time" in e for e in _ls["errors"]), (_took, _ls["errors"]))

check("bridge defaults: the docker bridge address and port 8089, not a Hearth port",
      of.BRIDGE_DOOR_DEFAULT_HOST == "172.17.0.1" and of.BRIDGE_DOOR_DEFAULT_PORT == 8089
      and of.BRIDGE_DOOR_DEFAULT_PORT not in (server.HEARTH_PORT, server.HANDS_PROXY_PORT))
check("health reports the door with a state word and no token",
      set(server._facade_bridge_status) == {"state", "host", "port", "reason"}
      and server._facade_bridge_status["state"] in (
          of.BRIDGE_OFF_NO_TOKEN, of.BRIDGE_LISTENING, of.BRIDGE_OFF_ADDRESS_REFUSED,
          of.BRIDGE_OFF_BIND_FAILED, of.BRIDGE_DOWN))

print()
if _failures:
    print(f"FAILED: {len(_failures)} — {', '.join(_failures)}")
    sys.exit(1)
print("ALL PASS")
