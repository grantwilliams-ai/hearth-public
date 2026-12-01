#!/usr/bin/env python3
"""OCT-01 — the generation retry policy (hermetic: no live Letta, no network).

letta-client 1.10.3 retries a request up to two more times when it fails before
Letta's response headers arrive (a reset, a read timeout, a refused connect) and
on 408/409/429/5xx. It sends no idempotency header, so Letta cannot tell a
retried POST from a new one. For a turn-creating POST that Letta had already
accepted, a lost acknowledgement therefore meant a SECOND generation inside the
same Hearth turn: two bills, possibly repeated tool effects, and nothing the
Hearth's turn_id could intercept. OCT-01 gives every turn-creating call exactly
one attempt through letta_dispatcher.generation_client; reads keep the retries.

Every client here is a REAL letta_client.Letta over httpx.MockTransport
(probes/fixtures/letta_mock_upstream.py), so the SDK's own retry loop is what
is being counted.

  P  the installed SDK premises the policy rests on
  G  generation_client: one attempt per call; a copy sharing the pool; reads
     through the original client keep the SDK retries
  S  the production generation paths on the wire: stream_message (both routes)
     and the Threshold's streaming smoke turn send exactly ONE POST; the
     Threshold's wake turn sends a second POST only for a normal reply
     without the marker — one request each, never after a failure
  N  letta_never_reached: with one attempt, only a connect that never opened
     proves no byte reached Letta; every other failure might have been taken
  T  the turn store's one new transition: the owner's never-reached proof
     finishes a record a status poll already aged to uncertain as failed
  A  a source pin: every turn-creating `.messages.create(` in production code
     is made on generation_client(...)

The converse route is covered by scripts/test_converse_spine.py case W, the
Sessions helper by scripts/test_run_session.py, the day runtime by
scripts/test_day_runtime.py section W.

Run:  .venv/bin/python probes/probe_generation_retry_policy_units.py
"""
from __future__ import annotations

import ast
import asyncio
import sys
import types
from pathlib import Path

import httpx

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT / "probes" / "fixtures"), str(ROOT / "scripts"), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import letta_client  # noqa: E402
from letta_client import (  # noqa: E402
    APIConnectionError, APIStatusError, APITimeoutError, ConflictError,
    InternalServerError, Letta, RateLimitError)
from letta_client import _constants as sdk_constants  # noqa: E402

import check_af_import as cai  # noqa: E402
import letta_dispatcher as ld  # noqa: E402
import letta_mock_upstream as lmu  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


def _create(client, *, conversation_id: str | None = None) -> list:
    """One turn-creating call, shaped exactly as the production sites make it."""
    msgs = [{"role": "user", "content": "one message"}]
    if conversation_id:
        cm = client.conversations.messages.create(
            conversation_id=conversation_id, agent_id="agent-hermetic",
            messages=msgs, streaming=True, stream_tokens=True)
    else:
        cm = client.agents.messages.create(
            agent_id="agent-hermetic", messages=msgs,
            streaming=True, stream_tokens=True)
    with cm as stream:
        return [getattr(e, "message_type", None) for e in stream]


def _attempt(wrap, mode: str, **kw):
    """Run one call through `wrap(client)`; return (upstream, error, events)."""
    up = lmu.Upstream(mode, sentinel="SENTINEL-OCT01-5e7a")
    try:
        return up, None, _create(wrap(up.client()), **kw)
    except Exception as exc:  # noqa: BLE001 — the error IS the observation
        return up, exc, None


def _cause(exc) -> str:
    return type(getattr(exc, "__cause__", None)).__name__


def _drain_stream_message(client, **kw):
    """Consume letta_dispatcher.stream_message the way server.py's owner does.
    Returns (the events yielded before any error, the error or None)."""
    seen: list = []

    async def go():
        async for ev in ld.stream_message(client, "agent-hermetic",
                                          "one message", **kw):
            seen.append(ev)
    try:
        asyncio.run(go())
        return seen, None
    except Exception as exc:  # noqa: BLE001
        return seen, exc


# ── P: the installed SDK premises ──────────────────────────────────────────
def section_p() -> None:
    check("P01 the installed client has with_options (an alias of copy)",
          getattr(Letta, "with_options", None) is getattr(Letta, "copy", None)
          and callable(getattr(Letta, "with_options", None)),
          f"letta_client {letta_client.__version__}")
    check("P02 the SDK default is two retries (what the policy overrides)",
          sdk_constants.DEFAULT_MAX_RETRIES == 2,
          f"DEFAULT_MAX_RETRIES={sdk_constants.DEFAULT_MAX_RETRIES}")
    up, err, _ = _attempt(lambda c: c, lmu.OK_STREAM)
    posts = up.generation_posts()
    sent = [h for h in (posts[0].headers if posts else {})
            if "idempot" in h.lower()]
    check("P03 no idempotency header is sent, so Letta cannot dedupe a retry",
          err is None and len(posts) == 1 and not sent
          and up.client()._idempotency_header is None,
          f"err={err!r} posts={len(posts)} headers={sent}")
    up, err, _ = _attempt(lambda c: c, lmu.LOST_ACK_RESET)
    check("P04 the default client re-POSTs an accepted turn whose "
          "acknowledgement was lost (three POSTs)",
          len(up.generation_posts()) == 3 and isinstance(err, APIConnectionError),
          f"posts={len(up.generation_posts())} err={type(err).__name__}")


# ── G: generation_client ───────────────────────────────────────────────────
def section_g() -> None:
    helper = getattr(ld, "generation_client", None)
    check("G01 letta_dispatcher exposes generation_client", callable(helper))
    gen = helper if callable(helper) else (lambda c: c)

    base = lmu.Upstream(lmu.OK_STREAM).client()
    copy = gen(base)
    check("G02 it returns a zero-retry COPY sharing the pool, URL, key, timeout",
          copy is not base and getattr(copy, "max_retries", None) == 0
          and copy._client is base._client
          and str(copy.base_url) == str(base.base_url)
          and copy.api_key == base.api_key and copy.timeout == base.timeout,
          f"max_retries={getattr(copy, 'max_retries', None)} "
          f"same_object={copy is base}")
    check("G03 the original client keeps the SDK default retries",
          base.max_retries == sdk_constants.DEFAULT_MAX_RETRIES,
          f"max_retries={base.max_retries}")

    gets: list[str] = []

    def flaky_read(request: httpx.Request) -> httpx.Response:
        gets.append(request.method)
        if len(gets) == 1:
            return httpx.Response(503, json={"detail": "briefly busy"})
        return httpx.Response(200, json={"id": "agent-hermetic", "name": "x"})

    reader = lmu.HermeticLetta(
        base_url=lmu.BASE_URL, api_key=lmu.SYNTHETIC_KEY,
        http_client=httpx.Client(transport=httpx.MockTransport(flaky_read)))
    gen(reader)  # making a generation copy must not change the reader
    try:
        reader.agents.retrieve(agent_id="agent-hermetic")
        read_err = None
    except Exception as exc:  # noqa: BLE001
        read_err = exc
    check("G04 a read through the original client still retries (503 then 200)",
          read_err is None and gets == ["GET", "GET"],
          f"err={read_err!r} attempts={gets}")

    fake = types.SimpleNamespace(agents=None)
    check("G05 a hermetic fake without with_options is returned unchanged",
          gen(fake) is fake)

    up, err, _ = _attempt(gen, lmu.LOST_ACK_RESET)
    check("G06 a lost acknowledgement (reset before headers) is ONE POST",
          len(up.generation_posts()) == 1 and isinstance(err, APIConnectionError)
          and _cause(err) == "RemoteProtocolError",
          f"posts={len(up.generation_posts())} err={type(err).__name__} "
          f"cause={_cause(err)}")
    up, err, _ = _attempt(gen, lmu.LOST_ACK_TIMEOUT)
    check("G07 a lost acknowledgement (read timeout before headers) is ONE POST",
          len(up.generation_posts()) == 1 and isinstance(err, APITimeoutError),
          f"posts={len(up.generation_posts())} err={type(err).__name__}")
    up, err, _ = _attempt(gen, lmu.CONNECT_REFUSED)
    check("G08 a refused connect is ONE attempt",
          len(up.generation_posts()) == 1 and isinstance(err, APIConnectionError)
          and _cause(err) == "ConnectError",
          f"attempts={len(up.generation_posts())} err={type(err).__name__}")
    up, err, _ = _attempt(gen, lmu.SERVER_ERROR)
    check("G09 a 500 with a body is ONE POST, surfaced not retried",
          len(up.generation_posts()) == 1 and isinstance(err, InternalServerError),
          f"posts={len(up.generation_posts())} err={type(err).__name__}")
    up, err, events = _attempt(gen, lmu.OK_STREAM)
    check("G10 a normal streamed turn is unchanged (one POST, every event)",
          err is None and len(up.generation_posts()) == 1
          and events == ["ping", "assistant_message", "stop_reason",
                         "usage_statistics"],
          f"err={err!r} events={events}")
    for label, mode, cls in (("G11 an explicit 408", lmu.HTTP_408, APIStatusError),
                             ("G12 an explicit 409", lmu.HTTP_409, ConflictError),
                             ("G13 an explicit 429", lmu.HTTP_429, RateLimitError)):
        up, err, _ = _attempt(gen, mode)
        check(f"{label} is ONE POST, surfaced not retried",
              len(up.generation_posts()) == 1 and isinstance(err, cls),
              f"posts={len(up.generation_posts())} err={type(err).__name__}")


# ── S: the production generation paths, on the wire ────────────────────────
def section_s() -> None:
    up = lmu.Upstream(lmu.LOST_ACK_RESET)
    events, err = _drain_stream_message(up.client())
    posts = up.generation_posts()
    check("S01 stream_message (the agent route) sends a lost-ack turn ONCE",
          len(posts) == 1 and isinstance(err, APIConnectionError)
          and posts[0].url.path == "/v1/agents/agent-hermetic/messages",
          f"posts={[p.url.path for p in posts]} err={type(err).__name__}")

    up = lmu.Upstream(lmu.LOST_ACK_RESET)
    events, err = _drain_stream_message(up.client(),
                                        conversation_id="conv-hermetic")
    posts = up.generation_posts()
    check("S02 stream_message (the thread route) sends a lost-ack turn ONCE",
          len(posts) == 1 and isinstance(err, APIConnectionError)
          and posts[0].url.path == "/v1/conversations/conv-hermetic/messages",
          f"posts={[p.url.path for p in posts]} err={type(err).__name__}")

    up = lmu.Upstream(lmu.OK_STREAM)
    events, err = _drain_stream_message(up.client())
    texts = [e.get("content") for e in (events or [])
             if e.get("event_type") == "assistant_message"]
    check("S03 stream_message still delivers a normal turn (one POST)",
          err is None and len(up.generation_posts()) == 1
          and texts == [lmu.OK_REPLY]
          and [e.get("event_type") for e in events][-2:]
          == ["stop_reason", "usage_statistics"],
          f"err={err!r} texts={texts}")

    up = lmu.Upstream(lmu.LOST_ACK_RESET)
    passed, reason = cai.streaming_smoke_turn(up.client(), "agent-hermetic")
    check("S04 the Threshold's smoke turn sends a lost-ack turn ONCE",
          len(up.generation_posts()) == 1 and passed is False
          and reason.startswith("stream error: APIConnectionError"),
          f"posts={len(up.generation_posts())} passed={passed}")

    up = lmu.Upstream(lmu.SERVER_ERROR)
    passed, reason = cai.streaming_smoke_turn(up.client(), "agent-hermetic")
    check("S05 the Threshold's smoke turn sends a 500 turn ONCE",
          len(up.generation_posts()) == 1 and passed is False,
          f"posts={len(up.generation_posts())} passed={passed}")

    # The Threshold's wake turn (2026-10-09): its second ATTEMPT is a second,
    # deliberate turn — never an SDK retry. A normal reply without the marker
    # is asked once more (two POSTs, one HTTP request each, the second with
    # the firmer prompt); a failure before a reply is final after ONE POST.
    wake = getattr(cai, "wake_turn", None)

    def _wake(mode):
        up_ = lmu.Upstream(mode)
        return up_, (wake(up_.client(), "agent-hermetic") if callable(wake)
                     else None)

    def _prompt(request):
        import json as _json
        return _json.loads(request.content)["messages"][0]["content"]

    up, res = _wake(lmu.OK_STREAM)
    posts = up.generation_posts()
    check("S08 the wake turn asks a normal marker-less reply ONCE more: "
          "exactly two POSTs, the second with the firmer prompt",
          res == (False, "marker absent from assistant_message", 2)
          and len(posts) == 2
          and [_prompt(p) for p in posts]
          == [cai.SMOKE_PROMPT, getattr(cai, "SMOKE_RETRY_PROMPT", None)],
          f"result={res!r} posts={len(posts)}")
    up, res = _wake(lmu.LOST_ACK_RESET)
    check("S09 the wake turn sends a lost-ack turn ONCE (no second attempt)",
          res is not None and res[0] is False and res[2] == 1
          and res[1].startswith("stream error: APIConnectionError")
          and len(up.generation_posts()) == 1,
          f"result={(res or ())[:1]!r} posts={len(up.generation_posts())}")
    up, res = _wake(lmu.SERVER_ERROR)
    check("S10 the wake turn sends a 500 turn ONCE (no second attempt)",
          res is not None and res[0] is False and res[2] == 1
          and len(up.generation_posts()) == 1,
          f"result={(res or ())[:1]!r} posts={len(up.generation_posts())}")
    # A run that FAILS after an interim sentence reaches the caller as events,
    # not an exception: it is not "a normal reply without the marker".
    for label, mode in (("S11 an error event after text", lmu.ERROR_EVENT_AFTER_TEXT),
                        ("S12 a cancelled stop after text",
                         lmu.CANCELLED_STOP_AFTER_TEXT),
                        ("S13 a stream that ends with no stop reason",
                         lmu.CLEAN_EOF_PARTIAL)):
        up, res = _wake(mode)
        check(f"{label} is ONE POST and no second attempt: the run did not "
              "end normally",
              res is not None and res[0] is False and res[2] == 1
              and "did not end normally" in res[1]
              and len(up.generation_posts()) == 1,
              f"result={res!r} posts={len(up.generation_posts())}")

    # A body that breaks once Letta has answered: the SDK never retries the
    # body, and the break is never proof that nothing reached Letta.
    for label, mode in (("S06 a body break right after the headers",
                         lmu.BREAK_AFTER_HEADERS),
                        ("S07 a body break after Letta's first ping",
                         lmu.BREAK_AFTER_PING)):
        up = lmu.Upstream(mode)
        events, err = _drain_stream_message(up.client())
        check(f"{label} is ONE POST, reaches the caller with no event (the "
              "ping is filtered), and is not a never-reached proof",
              len(up.generation_posts()) == 1 and events == []
              and isinstance(err, httpx.RemoteProtocolError)
              and ld.letta_never_reached(err) is False,
              f"posts={len(up.generation_posts())} err={type(err).__name__}")


def section_wake_boundaries() -> None:
    """Malformed/empty events through the installed SDK, with real POST counts."""
    import json
    sentinel = "synthetic_private_words"
    cases = [("S14 unknown lowercase stop", "A finished reply.", sentinel,
              "the run did not end normally (stop reason unknown)"),
             ("S15 empty assistant event", "", "end_turn", "no assistant text received"),
             ("S16 whitespace assistant event", " \t\n", "end_turn", "no assistant text received"),
             ("S17 null assistant content", None, "end_turn", "no assistant text received"),
             ("S18 missing assistant content", "__missing__", "end_turn", "no assistant text received"),
             ("S19 empty list content", [], "end_turn", "no assistant text received"),
             ("S20 non-text list content", [{"type": "image", "data": sentinel}], "end_turn", "unsupported assistant content"),
             ("S21 object content", {"text": sentinel}, "end_turn", "unsupported assistant content")]
    for label, text, stop, reason in cases:
        posts = []
        def serve(request):
            posts.append(request)
            rows = [{"message_type": "assistant_message", "id": "msg-hermetic",
                     "date": "2026-10-09T00:00:00Z", "content": text},
                    {"message_type": "stop_reason", "stop_reason": stop}]
            if text == "__missing__":
                rows[0].pop("content")
            wire = "".join("data: " + json.dumps(row) + "\n\n" for row in rows)
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=wire + "data: [DONE]\n\n")
        with httpx.Client(transport=httpx.MockTransport(serve)) as http:
            client = Letta(base_url="http://letta.hermetic", api_key="placeholder",
                           http_client=http)
            result = cai.wake_turn(client, "agent-hermetic")
        check(label + " fails after exactly one POST with a public reason",
              result == (False, reason, 1) and len(posts) == 1
              and sentinel not in result[1],
              f"result={result!r} posts={len(posts)}")


# ── N: letta_never_reached — what a single attempt's failure proves ────────
def section_n() -> None:
    probe = getattr(ld, "letta_never_reached", None)
    check("N01 letta_dispatcher exposes letta_never_reached", callable(probe))
    never = probe if callable(probe) else (lambda exc: None)
    gen = getattr(ld, "generation_client", lambda c: c)

    def failure(mode):
        _up, err, _ = _attempt(gen, mode)
        return err

    check("N02 a refused connect proves nothing reached Letta",
          never(failure(lmu.CONNECT_REFUSED)) is True)
    check("N03 a connect timeout proves nothing reached Letta",
          never(failure(lmu.CONNECT_TIMEOUT)) is True)
    check("N04 a reset before the headers does NOT (Letta may have the turn)",
          never(failure(lmu.LOST_ACK_RESET)) is False)
    check("N05 a read timeout before the headers does NOT",
          never(failure(lmu.LOST_ACK_TIMEOUT)) is False)
    check("N06 a 500 answer does NOT (Letta answered)",
          never(failure(lmu.SERVER_ERROR)) is False)
    request = httpx.Request("POST", lmu.BASE_URL + "/v1/agents/x/messages")
    check("N07 the SDK wrapper class alone, with no cause, does NOT",
          never(APIConnectionError(request=request)) is False
          and never(APITimeoutError(request=request)) is False)
    check("N08 an unwrapped httpx.ConnectError (not the POST's) does NOT",
          never(httpx.ConnectError("refused", request=request)) is False)
    check("N09 an ordinary error does NOT",
          never(RuntimeError("turn stream ended without a stop reason")) is False)


# ── T: the turn store's never-reached transition ───────────────────────────
def section_t() -> None:
    import tempfile
    import turn_store as ts

    clock = types.SimpleNamespace(now=1_000_000.0)
    saved_time = ts.time
    ts.time = types.SimpleNamespace(time=lambda: clock.now)   # the store's clock only
    key = ("probe-being", "implicit")

    def outcome(fn):
        try:
            fn()
            return None
        except Exception as exc:  # noqa: BLE001 — the error IS the observation
            return exc

    try:
        with tempfile.TemporaryDirectory() as td:
            store = ts.TurnStore(Path(td) / "turns.sqlite3")   # 900 s stale rule

            def aged(turn_id: str) -> dict:
                store.claim(*key, turn_id, "hash-" + turn_id)
                clock.now += store.stale_after_s + 1
                return store.status_for_turn_id(key[0], turn_id)

            polled = aged("turn-t1")
            err = outcome(lambda: store.finish(
                *key, "turn-t1", state="failed", safe_status="turn_failed",
                never_reached=True))
            after = store.status_for_turn_id(key[0], "turn-t1")
            check("T01 the never-reached proof finishes a row a status poll "
                  "aged to uncertain as failed",
                  polled["state"] == "uncertain" and err is None
                  and after["state"] == "failed"
                  and after["status"] == "turn_failed",
                  f"polled={polled['state']} err={err!r} after={after}")

            aged("turn-t2")
            err = outcome(lambda: store.finish(
                *key, "turn-t2", state="failed", safe_status="turn_failed"))
            check("T02 without the proof an aged row still refuses failed",
                  isinstance(err, RuntimeError)
                  and store.status_for_turn_id(key[0], "turn-t2")["state"]
                  == "uncertain", f"err={err!r}")

            store.claim(*key, "turn-t3", "hash-turn-t3")
            err = outcome(lambda: store.finish(
                *key, "turn-t3", state="uncertain",
                safe_status="turn_uncertain", never_reached=True))
            check("T03 the proof cannot be attached to any other outcome",
                  isinstance(err, ValueError), f"err={err!r}")

            store.claim(*key, "turn-t4", "hash-turn-t4")
            store.finish(*key, "turn-t4", state="completed",
                         safe_status="completed", final_text="a reply")
            err = outcome(lambda: store.finish(
                *key, "turn-t4", state="failed", safe_status="turn_failed",
                never_reached=True))
            check("T04 the proof never rewrites a completed turn",
                  isinstance(err, RuntimeError)
                  and store.status_for_turn_id(key[0], "turn-t4")["state"]
                  == "completed", f"err={err!r}")
    finally:
        ts.time = saved_time


# ── A: the source pin ──────────────────────────────────────────────────────
# Production code only: the repo-root modules, scripts/ (minus its test_*
# harnesses, which drive fakes), transporter/ and ops/.
PRODUCTION_GLOBS = ("*.py", "scripts/*.py", "transporter/*.py", "ops/*.py",
                    "ops/letta_patches/*.py")
GENERATION_METHODS = {"create", "create_async", "stream"}
KNOWN_SITES = {"letta_dispatcher.py": 2, "scripts/run_session.py": 1,
               "scripts/day_runtime.py": 1, "scripts/check_af_import.py": 1}


def _production_files() -> list[Path]:
    seen: dict[Path, None] = {}
    for pattern in PRODUCTION_GLOBS:
        for path in sorted(ROOT.glob(pattern)):
            if path.name.startswith("test_"):
                continue
            seen[path] = None
    return list(seen)


def _on_generation_client(node: ast.AST) -> bool:
    """True when the receiver chain is rooted at a generation_client(...) call."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "generation_client")


def section_a() -> None:
    offenders: list[str] = []
    routed: dict[str, int] = {}
    for path in _production_files():
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in GENERATION_METHODS
                    and isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr == "messages"):
                if _on_generation_client(node.func.value.value):
                    routed[rel] = routed.get(rel, 0) + 1
                else:
                    offenders.append(f"{rel}:{node.lineno}")
    check("A01 every turn-creating call in production code is made on "
          "generation_client(...)", not offenders, f"offenders={offenders}")
    check("A02 the scan is not vacuous: each known generation site is routed",
          all(routed.get(rel, 0) >= n for rel, n in KNOWN_SITES.items()),
          f"routed={routed}")


def main() -> int:
    print("OCT-01 generation retry policy")
    section_p()
    section_g()
    section_wake_boundaries()
    section_s()
    section_n()
    section_t()
    section_a()
    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
