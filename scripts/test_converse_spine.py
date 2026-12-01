#!/usr/bin/env python3
"""Hermetic converse-spine harness (deep-scan INN-02) — no live Letta.

Pins the turn-ownership lifecycle of /api/converse: the per-agent lock, the
cross-process turn lease, and the turn_registry entry must live exactly as
long as the Letta run — never as long as the client connection (deep-scan
BUG-01/BUG-02) — and two near-simultaneous requests must yield exactly one
dispatch (BUG-26). Re-introducing an early release in the owner's finally, or
re-coupling ownership to the relay, makes this file fail.

Hermetic in the probe_err_a / test_openai_facade style: imports server.py,
stubs the prelude helpers, and injects a canned event stream at the _produce
seam — server.client.agents.messages.create returns a fake SDK stream whose
iteration the test gates (threading.Event), so the REAL letta_dispatcher
producer thread, drain-hold, owner task, and relay all run. No live Letta,
no network, no vault writes.

Client disconnects are delivered through a small raw ASGI driver emulating
uvicorn 0.46 (spec_version 2.3 -> starlette's anyio cancel-scope path, the
production disconnect mechanism). httpx's ASGITransport buffers the entire
response and cannot express a mid-stream disconnect (verified on the
installed 0.28.1), so the disconnect cases speak ASGI directly; TestClient
serves the non-disconnect cases.

Cases:
  A (a) disconnect mid-stream -> producer drained, THEN lock+lease+registry
        released exactly once; a second request DURING the drain gets 409
  B (b) disconnect before the first byte -> no permanent leak: the next
        request succeeds and /api/health active_turns is empty
  C (c) two rapid requests -> exactly one dispatches, the other 409s (BUG-26);
        run again as Cs with a worker thread that sends the turn late — the
        dispatch count is read once the turn has been SENT, not once it has
        been accepted
  D (d) producer error -> ERR-A safe message + ref token, never raw text
  E (e) weather-note failure -> fail-open: the turn still streams
  F (f) owner cancelled mid-drain (service shutdown) -> release still runs
        exactly once, after the drain; CancelledError surfaces, not swallowed
  G (g) busy-day 409 body is byte-for-byte the legacy JSON
  J (j) inbox doorbell (INN-04) — a NEW Memory/inbox file rings exactly once
        on the next turn's pre_message (names only, never content), the turn
        after is silent, and a later arrival rings again naming only the new
        file
  L (l) lease fail-closed (HR-002) — a failed being-name scan or a
        non-LeaseBusy lease-enter fault refuses with a sanitized 503 and
        dispatches NOTHING (never a leaseless turn for a possibly-registered
        being); a PROVEN no-match still dispatches lease-free (the orphan
        carve-out pinned so the fix can't over-close)
  M (m) SSE payload floor (HR-009) — reasoning / tool-return / tool-call
        ARGUMENT text never reaches the raw SSE wire; the assistant text,
        the tool NAME, and the typed event envelopes still cross (the cues
        keep working)
  MK (P2-S8) no raw Letta message id on the Lounge's wires — the converse
        stream's message_id and /api/history's row id carry the SAME stable
        opaque key (the Lounge keys its per-message model label on it)
  W (OCT-01) generation retry policy — with a REAL letta_client in the
        server.client slot, a turn whose acknowledgement is lost, a refused
        connect and a 500 each send exactly ONE POST and end honestly: a
        connect that never opened, or a 4xx refusal before any event (W14,
        OCT-02 H1), is failed; everything else uncertain
  X (x) crash recovery (OCT-02) — through the REAL turn lease and a real tmp
        turn store: a turn left unresolved by a dead owner refuses a fresh
        UUID with 409 turn_unresolved and ZERO upstream POSTs (claim released,
        reconciler woken); status and /api/health show it without a stale
        flip; once the reconciler settles it from the run's evidence the
        ORIGINAL turn_id returns the original answer without a POST and the
        refused turn dispatches exactly once; a stream that breaks before the
        run's stop reason leaves the turn unresolved, an error after it does
        not; X19-X21 (H1): a 4xx answered before any stream event (not
        408/429), the 409-busy shape included, is failed and settled and the
        being stays admitted, while a 5xx/408/429 keeps the receipt open;
        X27-X29 (P2-S4): POST /api/profiles/enter takes the same non-blocking
        turn lease as its sibling /api/profiles/model — an unresolved turn or
        another surface's held lease refuses it with the sibling's exact 409
        body and no thread created; once free it enters; X30-X31 (fix round
        1): a request cancelled mid-create keeps the lease until the create
        and its manifest record have finished (no early release, no orphan)
  Q1 (Kimi Q1) a turn for a being whose local model server is provably not
        running is refused 409 model_not_running BEFORE anything is leased or
        sent, naming the being, the model and the remedy; the same turn_id
        then runs once the model is up; a record that has fallen behind the
        live model, a model that is up, and the switch-off variable all let
        the turn through; a profile thread is judged by its own model;
        /api/session/start refuses a first model that is not running and
        spawns nothing
  Y (Stream I) the standing note on the converse path — a being whose notes
        list the agent's CURRENT model handle (GPT-4o) gets them LAST in the
        [Hearth context] row, directly before the Steward's row, also beside
        another house note; the stored row is hidden from /api/history and the
        export's reader; a body behind a warm proxy (the Qwen3-235B, listed by
        alias) gets nothing here; a model swap changes the next turn; a being
        without notes costs no model read; a malformed file is no note and one
        bounded log line; logs carry the being name and counts only; a notes
        read that cannot FINISH, or a reader that answers "busy", costs the turn
        its note and one WARNING naming the type, never the turn (Y12/Y13)
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sqlite3
import sys
import tempfile
import threading
import time
import types
import uuid
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.append(str(REPO / "probes" / "fixtures"))

from hermetic_env import synthetic_env_files  # noqa: E402

# Importing server runs its .env.letta loader: serve it from the synthetic,
# exact-path fixture, so this harness neither needs nor reads the real file.

# O6: importing server runs its .env.letta loader (and config's .env reader):
# serve both from the synthetic exact-path fixture (the ERR-A / ERR-B pattern),
# so this harness neither needs nor reads the real configuration (case Z0).
with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402 — lazy Letta client; never called (client is faked)
import turn_registry  # noqa: E402
import turn_store as turn_store_mod  # noqa: E402 — case W11 ages a record without waiting
from turn_store import TurnStore  # noqa: E402
import letta_mock_upstream as lmu  # noqa: E402 — case W: a real SDK over a scripted socket

from fastapi.testclient import TestClient  # noqa: E402

_failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _failures.append(name)


def ev(**kw):
    return types.SimpleNamespace(**kw)


def assistant(text="Hello there.", mid="m1"):
    return ev(message_type="assistant_message", content=text, id=mid)


def tail_events():
    return [
        ev(message_type="stop_reason", stop_reason="end_turn", id=None),
        ev(message_type="usage_statistics", prompt_tokens=10,
           completion_tokens=2, total_tokens=12, cached_input_tokens=None,
           cache_write_tokens=None, reasoning_tokens=None, context_tokens=100,
           step_count=1, id=None),
    ]


class FakeStream:
    """A canned SDK stream at the _produce seam. Iterated by the REAL
    letta_dispatcher producer thread; `gate` holds the 'Letta run still
    going' span open until the test releases it; `boom` raises mid-run."""

    def __init__(self, pre, gate=None, post=(), boom=None):
        self.pre, self.gate, self.post, self.boom = pre, gate, post, boom
        self.finished = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        yield from self.pre
        if self.gate is not None:
            self.gate.wait(timeout=20)
        if self.boom is not None:
            raise self.boom
        yield from self.post
        self.finished = True


class FakeConversationPage:
    """One `conversations.messages.list` response, shaped like the SDK's
    SyncArrayPage as probed on the installed Letta 0.16.8 (2026-09-06).

    `.items` is THIS page and costs exactly the one request already made.
    Iterating auto-pages by `after=<last id>`: in asc that drains the
    conversation and pays one trailing always-empty request; in desc the
    page's last item is the NEWEST row, so page 2 comes back empty — the walk
    stops after one page and still pays that empty request.
    """

    def __init__(self, items, later_pages, record_request):
        self.items = list(items)
        self._later = [list(p) for p in later_pages]
        self._record = record_request

    def __iter__(self):
        yield from self.items
        for page in self._later:
            self._record()
            yield from page
        self._record()          # the trailing empty page ends the walk


class FakeLetta:
    """server.client stand-in. messages.create hands out the queued streams
    in order (repeating the last); retrieve raises unless a value is set
    (case E pins the weather fail-open on exactly that raise).

    `persisted_list`, when set, supplies the conversation's RAW rows
    oldest-first — hidden types included, because 0.16.8 applies `limit` to
    raw rows and `include_return_message_types` only afterwards.
    `list_calls` records one entry per HTTP request the read-back would make.

    `dispatched` is set at the moment a turn is SENT (the first create call).
    That happens on the dispatcher's producer thread, some time after the
    request was accepted; `slow_worker` (seconds) makes that thread take its
    time first, the way a busy machine does.
    """

    def __init__(self, streams, slow_worker: float = 0.0):
        self.streams = list(streams)
        self.create_calls = 0
        self.create_kwargs: list[dict] = []   # every messages.create call's kw
        self.persisted_list = None
        self.list_calls: list[dict] = []      # one entry per list HTTP request
        self.slow_worker = slow_worker
        self.dispatched = threading.Event()
        outer = self

        class _Msgs:
            def create(self, **kw):
                if outer.slow_worker:
                    time.sleep(outer.slow_worker)
                outer.create_calls += 1
                outer.create_kwargs.append(kw)
                outer.dispatched.set()
                i = min(outer.create_calls - 1, len(outer.streams) - 1)
                return outer.streams[i]

            def list(self, **kw):
                return []

        class _Agents:
            messages = _Msgs()

            def retrieve(self, **kw):
                raise RuntimeError("hermetic harness: no live Letta")

        self.agents = _Agents()

        class _GlobalMessages:
            def retrieve(self, message_id):
                text = None
                index = min(max(outer.create_calls - 1, 0), len(outer.streams) - 1)
                for event in list(outer.streams[index].pre) + list(outer.streams[index].post):
                        if (getattr(event, "message_type", None) == "assistant_message"
                                and getattr(event, "id", None) == message_id):
                            text = getattr(event, "content", "")
                return ([] if text is None else [ev(
                    id=message_id, message_type="assistant_message", content=text)])

        self.messages = _GlobalMessages()

        class _ConversationMessages:
            def list(self, **kw):
                order = kw.get("order") or "desc"
                limit = kw.get("limit")
                types = kw.get("include_return_message_types")
                outer.list_calls.append({"order": order, "limit": limit})

                def _record():
                    outer.list_calls.append(
                        {"order": order, "limit": limit, "follow_up": True})

                def _filtered(rows):
                    if types is None:
                        return list(rows)
                    return [r for r in rows
                            if getattr(r, "message_type", None) in types]

                raw = outer.raw_rows()
                size = limit if isinstance(limit, int) and limit > 0 else 100
                if order == "desc":
                    # The newest `size` RAW rows, returned OLDEST-FIRST; the
                    # type filter lands after the limit, so the page can come
                    # back short of `size`.
                    return FakeConversationPage(
                        _filtered(raw[-size:]), [], _record)
                pages = [raw[i:i + size]
                         for i in range(0, len(raw), size)] or [[]]
                return FakeConversationPage(
                    _filtered(pages[0]),
                    [_filtered(p) for p in pages[1:]], _record)

        class _Conversations:
            messages = _ConversationMessages()

        self.conversations = _Conversations()

    def raw_rows(self):
        """The conversation's raw rows, oldest-first."""
        if self.persisted_list is not None:
            return list(self.persisted_list())
        index = min(max(self.create_calls - 1, 0), len(self.streams) - 1)
        by_id: dict = {}
        order: list = []
        for event in (list(self.streams[index].pre)
                      + list(self.streams[index].post)):
            mid = getattr(event, "id", None)
            if getattr(event, "message_type", None) == "assistant_message":
                if mid not in by_id:
                    order.append(mid)
                    by_id[mid] = ""
                by_id[mid] += getattr(event, "content", "") or ""
        return [ev(id=mid, message_type="assistant_message",
                   content=by_id[mid]) for mid in order]


class FakeTurnStore:
    def claim(self, *args):
        return types.SimpleNamespace(outcome="claimed", state="in_progress",
                                     final_text=None, safe_status="turn_in_progress")

    def finish(self, *args, **kwargs):
        return None

    def release(self, *args, **kwargs):
        return True

    def status(self, *args):
        return None

    def mark_dispatched(self, *args, **kwargs):   # OCT-02 receipt (no-op here)
        return None

    def record_run_id(self, *args, **kwargs):
        return True

    def unresolved_counts(self):
        return {}


class CountingLease:
    """oc.turn_lease stand-in: counts enters/exits and records, at each exit,
    whether the fake run had already finished — the drain-then-release pin.
    With busy=True, __enter__ raises LeaseBusy WITHOUT counting (R2-008: the
    busy-day refusal now comes from the acquire, not a pre-check; `enters`
    keeps meaning successful acquires)."""

    def __init__(self, busy: bool = False):
        self.enters = 0
        self.exits = 0
        self.busy = busy
        self.exit_after_run_finished: list[bool | None] = []
        self.run: FakeStream | None = None

    def __call__(self, *a, **k):
        outer = self

        class _CM:
            def __enter__(self):
                if outer.busy:
                    raise server.oc.LeaseBusy("harness: day holds the lease")
                outer.enters += 1

            def __exit__(self, *exc):
                outer.exits += 1
                outer.exit_after_run_finished.append(
                    outer.run.finished if outer.run is not None else None)
                return False

        return _CM()


def make_patches(being_to_agent, fake, lease, busy_day=False,
                 stub_health=False):
    async def _ok_letta():
        return (True, 0)

    async def _ok():
        return True

    # R2-008: the busy-day refusal moved from the lease_busy pre-check to the
    # real acquire — the harness models it as the lease's __enter__ raising.
    # (lease_busy stays patched for the non-converse routes the app serves.)
    if busy_day:
        lease.busy = True
    ps = [
        mock.patch.object(server, "_resolve_agent_id",
                          lambda b: being_to_agent[b]),
        mock.patch.object(server, "_resolve_primary", lambda b: {
            "mode": "implicit", "conversation_key": "implicit",
            "profile_key": None, "label": "Primary Conversation",
            "conversation_id": None,
        }),
        mock.patch.object(server, "_turn_store", lambda: FakeTurnStore()),
        mock.patch.object(server, "_archived_agent_ids", lambda: set()),
        mock.patch.object(server, "_input_policy_for_agent",
                          lambda aid: {"threshold": None, "mode": "allow"}),
        mock.patch.object(server, "client", fake),
        mock.patch.object(server.oc, "set_floor", lambda *a, **k: None),
        mock.patch.object(server.oc, "lease_busy", lambda *a, **k: busy_day),
        mock.patch.object(server.oc, "turn_lease", lease),
        # Stream I: the converse path's standing-note reader would read the
        # Steward's live file; every case but Y runs without it (Y brings its own).
        mock.patch.object(server, "_CONVERSE_NOTES", None),
        # Kimi Q1: the "is this local model server running" look connects to
        # ports on this machine; no case but Q1 may depend on what happens
        # to be running here (Q1 brings its own answer).
        mock.patch.object(server.local_body, "not_serving",
                          lambda handle, **_k: False),
    ]
    if stub_health:
        ps += [
            mock.patch.object(server, "_probe_letta", _ok_letta),
            mock.patch.object(server, "_probe_stt", _ok),
            mock.patch.object(server, "_probe_tts", _ok),
        ]
    return ps


def body(being, skip_gap_note=True):
    d = {"being": being, "message": "hi"}
    if skip_gap_note:
        d["skip_temporal_gap_note"] = True
    return json.dumps(d).encode()


class Driver:
    """Raw ASGI client emulating uvicorn 0.46 (spec_version 2.3): delivers
    the request body, then parks receive() until the test pushes
    http.disconnect — starlette's listen_for_disconnect then cancels the
    response task group, exactly the production disconnect path."""

    def __init__(self, path, payload: bytes, method="POST"):
        self.path, self.payload, self.method = path, payload, method
        self.status = None
        self.chunks: list[bytes] = []
        self.got_chunk = asyncio.Event()
        self._disconnect = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def _run(self):
        body_sent = False

        async def receive():
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": self.payload,
                        "more_body": False}
            await self._disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                self.status = message["status"]
            elif (message["type"] == "http.response.body"
                    and message.get("body")):
                self.chunks.append(message["body"])
                self.got_chunk.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": self.method, "scheme": "http",
            "path": self.path, "raw_path": self.path.encode(),
            "root_path": "", "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8094),
        }
        try:
            await server.app(scope, receive, send)
        except BaseException:
            pass  # request-task teardown noise is not under test

    def start(self):
        self.task = asyncio.create_task(self._run())
        return self

    def disconnect(self):
        self._disconnect.set()

    def sse_events(self):
        text = b"".join(self.chunks).decode("utf-8", "replace")
        out = []
        for chunk in text.split("\n\n"):
            line = chunk.strip()
            if line.startswith("data: "):
                with contextlib.suppress(json.JSONDecodeError):
                    out.append(json.loads(line[len("data: "):]))
        return out


async def poll(cond, timeout=10.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    return False


def sse_events_from_text(text: str):
    out = []
    for chunk in text.split("\n\n"):
        line = chunk.strip()
        if line.startswith("data: "):
            with contextlib.suppress(json.JSONDecodeError):
                out.append(json.loads(line[len("data: "):]))
    return out


BUSY_BODY = {
    "error": "agent_busy",
    "message": ("This being is currently processing another request; "
                "only one active request per being is allowed."),
}


def is_busy_body(data: dict, *, day: bool = False) -> bool:
    try:
        uuid.UUID(data.get("turn_id", ""))
    except ValueError:
        return False
    if data.get("error") != "agent_busy":
        return False
    expected = ("This being is mid-turn in its autonomous day right now. "
                "The day yields to your presence — try again in a moment.") \
        if day else BUSY_BODY["message"]
    return data.get("message") == expected


# ── item-C TTS fixtures (deep-scan FIXW4) ──────────────────────────────────
# The relay's Voicebox block synthesizes complete sentences as they finalize.
# On a multi-message turn each assistant_message REPLACES full_content with that
# message's accumulated text, so a per-turn synth_count skipped later messages'
# opening sentences and dropped earlier messages' held-back tails. These cases
# run the REAL relay (TestClient buffers the SSE) with a fake voice profile and
# a recorder standing in for tts_synthesize — no live TTS engine.
class TTSRec:
    """Stand-in for server.tts_synthesize: records the sentence it was asked to
    voice, in call order. Return value is ignored by the relay."""
    def __init__(self):
        self.sentences: list[str] = []

    async def __call__(self, *args, **kwargs):
        self.sentences.append(args[0])
        return b"AUDIO"


def _run_tts_turn(events):
    """Drive one converse turn with TTS active over a canned assistant stream.
    Returns (recorder, audio_sentence_ns, response). No profile_label is sent,
    so conversation_id stays None and the owner takes the unchanged single-
    thread path; only the relay's _get_profile is faked to activate TTS."""
    being, agent = "spine-tts", "agent-spine-tts"
    run = FakeStream(list(events), post=tail_events())
    fake, lease = FakeLetta([run]), CountingLease()
    lease.run = run
    rec = TTSRec()
    profile = {"voice": "v", "model": "m", "tts_url": "http://tts.local"}
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server, "_get_profile",
                                           lambda pk: profile))
        st.enter_context(mock.patch.object(server, "tts_synthesize", rec))
        c = TestClient(server.app)
        r = c.post("/api/converse", content=body(being),
                   headers={"content-type": "application/json"})
    audio_ns = [e.get("sentence_n") for e in sse_events_from_text(r.text)
                if e.get("event_type") == "audio"]
    return rec, audio_ns, r


# ── A (a): disconnect mid-stream — the 409 window is the run's lifetime ────
async def case_a():
    being, agent = "spine-a", "agent-spine-a"
    gate = threading.Event()
    run = FakeStream([assistant()], gate=gate, post=tail_events())
    done_run = FakeStream([assistant("Again.")], post=tail_events())
    fake, lease = FakeLetta([run, done_run]), CountingLease()
    lease.run = run
    lock = server._get_lock(agent)
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        d1 = Driver("/api/converse", body(being)).start()
        await asyncio.wait_for(d1.got_chunk.wait(), 10)
        check("A0 owner task strongly referenced while in flight",
              len(server._turn_owner_tasks) == 1,
              f"{len(server._turn_owner_tasks)}")
        d1.disconnect()
        await asyncio.sleep(0.3)  # let the cancel-scope cancellation land
        check("A1 window holds after disconnect: lock+lease+registry still held",
              lock.locked() and lease.exits == 0
              and being in turn_registry.snapshot(),
              f"locked={lock.locked()} exits={lease.exits} "
              f"reg={turn_registry.snapshot()}")
        d2 = Driver("/api/converse", body(being)).start()
        await asyncio.wait_for(d2.task, 10)
        check("A2 second request DURING the drain gets 409 agent_busy",
              d2.status == 409
              and is_busy_body(json.loads(b"".join(d2.chunks))),
              f"status={d2.status} body={b''.join(d2.chunks)!r}")
        gate.set()  # the Letta run finishes
        released = await poll(lambda: not lock.locked() and lease.exits == 1
                              and turn_registry.snapshot() == {})
        check("A3 released exactly once, AFTER the producer drained",
              released and lease.enters == 1
              and lease.exit_after_run_finished == [True],
              f"released={released} lease={lease.enters}/{lease.exits} "
              f"drain_first={lease.exit_after_run_finished}")
        await asyncio.wait_for(d1.task, 10)
        d3 = Driver("/api/converse", body(being)).start()
        await asyncio.wait_for(d3.task, 10)
        types_seen = [e.get("event_type") for e in d3.sse_events()]
        check("A4 next request after release streams a clean full turn",
              d3.status == 200 and types_seen
              == ["assistant_message", "stop_reason", "usage_statistics", "turn_result"],
              f"status={d3.status} types={types_seen}")
        check("A5 owner-task set drained (done_callback discard)",
              await poll(lambda: len(server._turn_owner_tasks) == 0),
              f"{len(server._turn_owner_tasks)}")


# ── B (b): disconnect before the first byte — no permanent leak ────────────
async def case_b():
    being, agent = "spine-b", "agent-spine-b"
    gate = threading.Event()
    run = FakeStream([], gate=gate, post=[assistant()] + tail_events())
    run2 = FakeStream([assistant()], post=tail_events())
    fake, lease = FakeLetta([run, run2]), CountingLease()
    lease.run = run
    lock = server._get_lock(agent)
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease, stub_health=True):
            st.enter_context(p)
        d1 = Driver("/api/converse", body(being)).start()
        # No byte has been produced (the run is gated before its first
        # event); give the request time to dispatch, then vanish.
        await poll(lambda: fake.create_calls == 1)
        d1.disconnect()
        await asyncio.sleep(0.2)
        gate.set()
        released = await poll(lambda: not lock.locked() and lease.exits == 1
                              and turn_registry.snapshot() == {})
        check("B1 no permanent leak: lock+lease+registry released after the run",
              released, f"locked={lock.locked()} exits={lease.exits}")
        await asyncio.wait_for(d1.task, 10)
        d2 = Driver("/api/converse", body(being)).start()
        await asyncio.wait_for(d2.task, 10)
        check("B2 the next request succeeds (no 409-brick, no restart needed)",
              d2.status == 200 and any(
                  e.get("event_type") == "assistant_message"
                  for e in d2.sse_events()),
              f"status={d2.status}")
        dh = Driver("/api/health", b"", method="GET").start()
        await asyncio.wait_for(dh.task, 10)
        health = json.loads(b"".join(dh.chunks))
        check("B3 /api/health active_turns is empty",
              health.get("active_turns") == {}, f"{health.get('active_turns')}")


# ── C (c): two rapid requests — exactly one dispatches (BUG-26) ────────────
async def case_c(slow_worker: float = 0.0, tag: str = "C"):
    """Run twice: as it comes (C), and with a worker thread that takes its time
    before sending the turn (Cs) — the 200 arrives first either way."""
    being, agent = f"spine-{tag.lower()}", f"agent-spine-{tag.lower()}"
    gate = threading.Event()
    run = FakeStream([assistant()], gate=gate, post=tail_events())
    fake, lease = FakeLetta([run], slow_worker=slow_worker), CountingLease()
    lease.run = run
    lock = server._get_lock(agent)
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        d1 = Driver("/api/converse", body(being)).start()
        d2 = Driver("/api/converse", body(being)).start()
        # Both handlers interleave across the prelude awaits; exactly one
        # owner must win the atomic re-check+acquire.
        await poll(lambda: d1.status is not None and d2.status is not None)
        # The winner's 200 says its turn was ACCEPTED; the turn is SENT a moment
        # later, on the dispatcher's worker thread. Counting dispatches before
        # that thread has run read 0 (4 of 5 isolated runs, 2026-10-08) — so
        # wait for the send itself, not for a guess at how long it takes. A
        # being whose turn is never sent fails here after the 10 s.
        sent = await asyncio.to_thread(fake.dispatched.wait, 10)
        statuses = sorted(s for s in (d1.status, d2.status) if s)
        check(f"{tag}1 exactly one dispatches, the loser 409s (no serialized twin)",
              sent and statuses == [200, 409] and fake.create_calls == 1,
              f"sent={sent} statuses={statuses} create_calls={fake.create_calls}")
        loser = d1 if d1.status == 409 else d2
        check(f"{tag}2 the 409 body is the fast-check agent_busy JSON",
              is_busy_body(json.loads(b"".join(loser.chunks))),
              f"{b''.join(loser.chunks)!r}")
        gate.set()
        await poll(lambda: not lock.locked() and lease.exits == lease.enters)
        for d in (d1, d2):
            await asyncio.wait_for(d.task, 10)
        check(f"{tag}3 winner completes clean after the gate, and still only "
              "one turn was ever sent",
              lease.enters == 1 and lease.exits == 1
              and turn_registry.snapshot() == {} and fake.create_calls == 1,
              f"lease={lease.enters}/{lease.exits} create_calls={fake.create_calls}")


# ── D (d): producer error — ERR-A redaction, never raw text ────────────────
def case_d():
    being, agent = "spine-d", "agent-spine-d"
    SENTINEL = "agent-LEAK-SENTINEL-9f9f9f9f9f run-DEADBEEFCAFE"
    run = FakeStream([assistant("partial…")],
                     boom=RuntimeError(f"Letta dispatch failed: {SENTINEL}"))
    fake, lease = FakeLetta([run]), CountingLease()
    lease.run = run
    lock = server._get_lock(agent)
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        # The ERR-A full-detail server-side log is EXPECTED here (and pinned
        # by probe_err_a); keep the suite log free of its scary traceback.
        st.enter_context(mock.patch.object(server.logger, "disabled", True))
        c = TestClient(server.app)
        r = c.post("/api/converse", content=body(being),
                   headers={"content-type": "application/json"})
    events = sse_events_from_text(r.text)
    err = next((e for e in events if e.get("event_type") == "error"), None)
    content = (err or {}).get("content", "")
    check("D1 error path emits the ERR-A safe message + ref token",
          err is not None
          and re.fullmatch(r"internal error during turn \(ref: [0-9a-f]{8}\)",
                           content) is not None,
          f"content={content!r}")
    check("D2 raw exception text never reaches the stream",
          SENTINEL not in r.text and "RuntimeError" not in r.text
          and "Letta dispatch failed" not in r.text)
    check("D3 error path still releases lock+lease+registry exactly once",
          not lock.locked() and lease.enters == 1 and lease.exits == 1
          and turn_registry.snapshot() == {},
          f"lease={lease.enters}/{lease.exits}")
    check("D4 (O2-05) the error also carries a plain category and its fixed "
          "sentence: a stream that broke before the run's stop",
          (err or {}).get("category") == "stream_interrupted"
          and (err or {}).get("explanation")
          == server.TURN_FAILURE_CATEGORIES["stream_interrupted"],
          f"err={err!r}")

    # A run whose own stop says the model could not be reached.
    being2, agent2 = "spine-d2", "agent-spine-d2"
    SENTINEL2 = "provider-body-LEAK-SENTINEL-7e7e7e"
    run2 = FakeStream(
        [ev(message_type="error_message", id=None, message=SENTINEL2)],
        post=[ev(message_type="stop_reason", stop_reason="llm_api_error", id=None)])
    fake2, lease2 = FakeLetta([run2]), CountingLease()
    with contextlib.ExitStack() as st:
        for p in make_patches({being2: agent2}, fake2, lease2):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server.logger, "disabled", True))
        r2 = TestClient(server.app).post(
            "/api/converse", content=body(being2),
            headers={"content-type": "application/json"})
    err2 = next((e for e in sse_events_from_text(r2.text)
                 if e.get("event_type") == "error"), None) or {}
    check("D5 (O2-05) a run that stopped on a model error says so in plain "
          "words (model_unreachable); the safe message + ref are unchanged",
          err2.get("category") == "model_unreachable"
          and "model did not answer" in (err2.get("explanation") or "")
          and re.fullmatch(r"internal error during turn \(ref: [0-9a-f]{8}\)",
                           err2.get("content") or "") is not None,
          f"err={err2!r}")
    # Review fix (Grok W2b #2): the being answered on the stream and the run
    # completed, but the stored copy could not be read back. The answer is
    # persisted — the explanation must never say there was no reply.
    being3, agent3 = "spine-d3", "agent-spine-d3"
    run3 = FakeStream(
        [assistant("the whole answer")],
        post=[ev(message_type="stop_reason", stop_reason="end_turn", id=None)])
    fake3, lease3 = FakeLetta([run3]), CountingLease()

    async def _unreadable(*a, **k):
        raise server.PersistedAssistantUnavailable("persisted assistant message unavailable")

    with contextlib.ExitStack() as st:
        for p in make_patches({being3: agent3}, fake3, lease3):
            st.enter_context(p)
        st.enter_context(mock.patch.object(
            server, "_verify_persisted_assistant_text", _unreadable))
        st.enter_context(mock.patch.object(server.logger, "disabled", True))
        r3 = TestClient(server.app).post(
            "/api/converse", content=body(being3),
            headers={"content-type": "application/json"})
    err3 = next((e for e in sse_events_from_text(r3.text)
                 if e.get("event_type") == "error"), None) or {}
    check("D5b a completed turn whose streamed answer could not be read back "
          "is not called 'no reply': it says the answer may already be in the "
          "history",
          err3.get("category") == "reply_not_confirmed"
          and "may already be in the history" in (err3.get("explanation") or "")
          and "without a reply" not in (err3.get("explanation") or ""),
          f"err={err3!r}")
    check("D6 (O2-05) the category adds no raw text: nothing the stream or the "
          "exception carried is on the wire",
          SENTINEL2 not in r2.text and "RuntimeError" not in r2.text,
          "raw text leaked")
    cat = server._turn_failure_category
    boom = RuntimeError(f"text that must never be read {SENTINEL}")

    class FakeReadTimeout(Exception):
        pass

    table = [
        (cat(boom, dispatched=False), "not_sent"),
        (cat(boom, dispatched=True, never_reached=True), "letta_unreachable"),
        (cat(boom, dispatched=True, refused=True), "letta_refused"),
        (cat(boom, dispatched=True, stop_seen=True, stop_failed=True,
             stop_reason="insufficient_credits"), "out_of_credit"),
        (cat(boom, dispatched=True, stop_seen=True, stop_failed=True,
             stop_reason="context_window_overflow_in_system_prompt"), "context_full"),
        (cat(boom, dispatched=True, stop_seen=True, stop_failed=True,
             stop_reason="max_tokens_exceeded"), "answer_too_long"),
        (cat(boom, dispatched=True, stop_seen=True, stop_failed=True,
             stop_reason="cancelled"), "cancelled"),
        (cat(boom, dispatched=True, stop_seen=True, stop_failed=True,
             stop_reason="a-reason-nobody-knows"), "run_failed"),
        (cat(boom, dispatched=True, stop_seen=True, stream_error=True), "run_failed"),
        (cat(boom, dispatched=True, stop_seen=True, stop_reason="end_turn"), "no_reply"),
        # Review fix (Grok W2b #2): an answer that WAS streamed, whose stored
        # copy could not be read back or did not match, is never "no reply".
        (cat(server.PersistedAssistantUnavailable("x"), dispatched=True,
             stop_seen=True, stop_reason="end_turn", reply_streamed=True),
         "reply_not_confirmed"),
        (cat(boom, dispatched=True, stop_seen=True, stop_reason="end_turn",
             reply_streamed=True), "reply_not_confirmed"),
        # ...but a run that FAILED after some text is still a failed run.
        (cat(boom, dispatched=True, stop_seen=True, stop_failed=True,
             stop_reason="llm_api_error", reply_streamed=True), "model_unreachable"),
        (cat(FakeReadTimeout(), dispatched=True), "timeout"),
        (cat(boom, dispatched=True), "stream_interrupted"),
    ]
    check("D7 (O2-05) each known state maps to its own category, and every "
          "category has a fixed sentence free of the exception's text",
          all(got == want for got, want in table)
          and all(got in server.TURN_FAILURE_CATEGORIES for got, _ in table)
          and all(SENTINEL not in v and len(v) < 240
                  for v in server.TURN_FAILURE_CATEGORIES.values())
          and all(__import__("telegram_bridge")._house_sentence(v) == v
                  for v in server.TURN_FAILURE_CATEGORIES.values()),
          f"table={table}")


# ── E (e): weather-note failure is fail-open — the turn still streams ──────
def case_e():
    being, agent = "spine-e", "agent-spine-e"
    run = FakeStream([assistant()], post=tail_events())
    fake, lease = FakeLetta([run]), CountingLease()
    lease.run = run
    lock = server._get_lock(agent)
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        # The "context weather note skipped" warning is EXPECTED here.
        st.enter_context(mock.patch.object(server.logger, "disabled", True))
        c = TestClient(server.app)
        # NO skip_temporal_gap_note: the weather note runs and its
        # agents.retrieve raises (FakeLetta) — the turn must proceed.
        r = c.post("/api/converse", content=body(being, skip_gap_note=False),
                   headers={"content-type": "application/json"})
    events = sse_events_from_text(r.text)
    types_seen = [e.get("event_type") for e in events]
    check("E1 weather-note failure is fail-open: the turn streams in full",
          r.status_code == 200 and fake.create_calls == 1 and types_seen
          == ["assistant_message", "stop_reason", "usage_statistics", "turn_result"],
          f"status={r.status_code} types={types_seen}")
    check("E2 no error event rode the stream; everything released",
          all(e.get("event_type") != "error" for e in events)
          and not lock.locked() and lease.exits == 1
          and turn_registry.snapshot() == {})


# ── F (f): owner cancelled mid-drain — release once, CancelledError surfaces ─
async def case_f():
    being, agent = "spine-f", "agent-spine-f"
    gate = threading.Event()
    run = FakeStream([assistant()], gate=gate, post=tail_events())
    fake, lease = FakeLetta([run]), CountingLease()
    lease.run = run
    lock = server._get_lock(agent)
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        d1 = Driver("/api/converse", body(being)).start()
        await asyncio.wait_for(d1.got_chunk.wait(), 10)
        owner = next(iter(server._turn_owner_tasks))
        owner.cancel()  # service shutdown, not a client action
        await asyncio.sleep(0.2)
        check("F1 cancel lands in the drain: release has NOT run early",
              not owner.done() and lease.exits == 0 and lock.locked(),
              f"done={owner.done()} exits={lease.exits}")
        gate.set()
        surfaced = False
        try:
            await asyncio.wait_for(owner, 10)
        except asyncio.CancelledError:
            surfaced = True
        check("F2 CancelledError surfaces from the owner (never swallowed)",
              surfaced and owner.cancelled())
        check("F3 release still ran exactly once, after the drain",
              not lock.locked() and lease.enters == 1 and lease.exits == 1
              and lease.exit_after_run_finished == [True]
              and turn_registry.snapshot() == {},
              f"lease={lease.enters}/{lease.exits} "
              f"drain_first={lease.exit_after_run_finished}")
        await asyncio.wait_for(d1.task, 10)


# ── G (g): busy-day 409 body byte-for-byte (wire-compatibility pin) ────────
def case_g():
    being, agent = "spine-g", "agent-spine-g"
    fake, lease = FakeLetta([FakeStream([assistant()])]), CountingLease()
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease, busy_day=True):
            st.enter_context(p)
        c = TestClient(server.app)
        r = c.post("/api/converse", content=body(being),
                   headers={"content-type": "application/json"})
    check("G1 busy-day 409 stays agent_busy and carries the durable turn ID",
          r.status_code == 409 and is_busy_body(r.json(), day=True),
          f"status={r.status_code} content={r.content!r}")
    check("G2 busy-day refusal dispatches nothing and holds nothing",
          fake.create_calls == 0 and lease.enters == 0
          and not server._get_lock(agent).locked()
          and turn_registry.snapshot() == {})


# ── H: item C — a multi-message turn voices every sentence of both messages ─
def case_h():
    # speech (m1: 2 sentences) → tool call → speech (m2: 2 sentences). Each
    # assistant_message carries one installed-SDK delta chunk.
    rec, audio_ns, _ = _run_tts_turn([
        assistant("Let me look that up.", mid="m1"),
        assistant(" Checking the notes now.", mid="m1"),
        assistant("I found it.", mid="m2"),
        assistant(" The answer is here.", mid="m2"),
    ])
    check("H1 every sentence of BOTH messages voiced, in order",
          rec.sentences == ["Let me look that up.", "Checking the notes now.",
                            "I found it.", "The answer is here."],
          f"sentences={rec.sentences}")
    check("H2 half-a: the first message's held-back final sentence is flushed "
          "at the boundary (not lost)",
          "Checking the notes now." in rec.sentences)
    check("H3 verified final speech has one contiguous sentence sequence",
          "I found it." in rec.sentences and audio_ns == [1, 2, 3, 4],
          f"audio_ns={audio_ns}")


# ── I: item-C control — a single-message turn is byte-identical to today ────
def case_i():
    rec, audio_ns, _ = _run_tts_turn([
        assistant("First sentence here.", mid="m1"),
        assistant(" Second sentence here.", mid="m1"),
        assistant(" Third sentence here.", mid="m1"),
    ])
    check("I1 single-message synthesis unchanged: each sentence once, in order",
          rec.sentences == ["First sentence here.", "Second sentence here.",
                            "Third sentence here."],
          f"sentences={rec.sentences}")
    check("I2 the reset path provably never fired: contiguous sentence_n, "
          "no return to 1",
          audio_ns == [1, 2, 3], f"audio_ns={audio_ns}")


# ── I2: R09 (2026-10-10) — an unexpected TTS failure on the conversation path
# keeps the sentence and the exception's text out of the journal ────────────
class _CaptureLog:
    """Collects every formatted record from the root logger (a handler, so a
    logger.exception traceback counts too)."""
    def __init__(self):
        import logging
        self.lines: list[str] = []
        outer = self

        class _H(logging.Handler):
            def emit(self, record):
                try:
                    outer.lines.append(self.format(record))
                except Exception:
                    outer.lines.append("<unformattable>")
        self._logging = logging
        self._h = _H()
        self._h.setFormatter(logging.Formatter("%(message)s"))

    def __enter__(self):
        root = self._logging.getLogger()
        self._prev = root.level
        root.addHandler(self._h)
        root.setLevel(self._logging.DEBUG)
        return self

    def __exit__(self, *a):
        root = self._logging.getLogger()
        root.removeHandler(self._h)
        root.setLevel(self._prev)
        return False


def case_i2_voice_error_log():
    SPOKEN = "Quiet private words about the parcel."
    EXC = "VOICE-EXC-SENTINEL-provider-diagnostic-77"

    class _FailRec:
        """Stand-in for tts_synthesize: raises an UNEXPECTED exception that
        quotes both the sentence and a diagnostic; counts its calls (bounded:
        the canned turn has two sentences)."""
        calls = 0

        def __init__(self):
            pass

        async def __call__(self, *args, **kwargs):
            type(self).calls += 1
            raise RuntimeError(f"cache write failed for {args[0]!r}: {EXC}")

    with mock.patch.object(sys.modules[__name__], "TTSRec", _FailRec), \
            _CaptureLog() as cap:
        _rec, audio_ns, r = _run_tts_turn([
            assistant(SPOKEN, mid="m1"),
            assistant(" And a second line.", mid="m1"),
        ])
    joined = "\n".join(cap.lines)
    check("I2a a failing sentence emits no audio event and the turn still "
          "completes", audio_ns == [] and r.status_code == 200
          and any(e.get("event_type") == "turn_result"
                  and e.get("status") == "completed"
                  for e in sse_events_from_text(r.text)),
          f"audio_ns={audio_ns} status={r.status_code}")
    check("I2b neither the exception text nor the spoken sentence is in any log "
          "record (RED interpolates the raw exception)",
          EXC not in joined and "cache write failed" not in joined
          and "parcel" not in joined and "second line" not in joined,
          f"log={[l for l in cap.lines if 'TTS' in l or 'tts' in l]}")
    meta = [l for l in cap.lines if "stage=tts" in l]
    check("I2c one bounded metadata line per failed sentence: ref, stage, "
          "exception type, sentence number — nothing else",
          len(meta) == _FailRec.calls == 2
          and all(re.search(r"ref=[0-9a-f]{8}", l) and "type=RuntimeError" in l
                  and "\n" not in l for l in meta)
          and "sentence=1" in meta[0] and "sentence=2" in meta[1],
          f"meta={meta}")
    check("I2d nothing in the response stream carries the diagnostic either",
          EXC not in r.text and "cache write failed" not in r.text)


# ── J: the inbox doorbell (INN-04) — rings once per NEW arrival, names only ─
def _note_texts(kw: dict) -> list[str]:
    """The Hearth-note contents of one messages.create call: role:'user'
    elements that open with the Hearth tag (role:'system' until 2026-09-29)."""
    return [m.get("content", "") for m in (kw.get("messages") or [])
            if isinstance(m, dict) and m.get("role") == "user"
            and str(m.get("content", "")).startswith("[Hearth context]")]


def case_j():
    being, agent = "spine-j", "agent-spine-j"
    runs = [FakeStream([assistant()], post=tail_events()) for _ in range(3)]
    fake, lease = FakeLetta(runs), CountingLease()
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / being
        inbox = home / "Memory" / "inbox"
        inbox.mkdir(parents=True)
        SECRET = "the-private-inbox-body-never-quoted"
        (inbox / "hands_alpha.md").write_text(SECRET, encoding="utf-8")

        def fake_resolve(name, *parts):
            # containment is SEC-003's own probe-covered concern; the harness
            # only reroutes the being's home into the tempdir.
            return home.joinpath(*parts)

        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, lease):
                st.enter_context(p)
            st.enter_context(mock.patch.object(
                server.being_config, "resolve_within", fake_resolve))
            # weather's agents.retrieve raise logs a warning — expected here.
            st.enter_context(mock.patch.object(server.logger, "disabled", True))
            c = TestClient(server.app)
            hdr = {"content-type": "application/json"}
            r1 = c.post("/api/converse", content=body(being, skip_gap_note=False),
                        headers=hdr)
            r2 = c.post("/api/converse", content=body(being, skip_gap_note=False),
                        headers=hdr)
            (inbox / "received_beta.md").write_text(SECRET, encoding="utf-8")
            r3 = c.post("/api/converse", content=body(being, skip_gap_note=False),
                        headers=hdr)

    sys1 = _note_texts(fake.create_kwargs[0]) if fake.create_kwargs else []
    sys2 = _note_texts(fake.create_kwargs[1]) if len(fake.create_kwargs) > 1 else []
    sys3 = _note_texts(fake.create_kwargs[2]) if len(fake.create_kwargs) > 2 else []
    check("J1 first turn rings the doorbell naming the waiting file",
          r1.status_code == 200
          and any("inbox/hands_alpha.md" in t for t in sys1),
          f"system={sys1!r}")
    check("J2 the turn after is silent (seen-set latched; no drumbeat)",
          r2.status_code == 200
          and not any("inbox/" in t for t in sys2), f"system={sys2!r}")
    check("J3 a later arrival rings again naming ONLY the new file",
          r3.status_code == 200
          and any("inbox/received_beta.md" in t for t in sys3)
          and not any("hands_alpha" in t for t in sys3), f"system={sys3!r}")
    check("J4 leakage floor: inbox file CONTENT never reaches any message",
          all(SECRET not in json.dumps(kw, default=str)
              for kw in fake.create_kwargs))
    check("J5 everything released; three clean dispatches",
          fake.create_calls == 3 and lease.enters == 3 and lease.exits == 3
          and turn_registry.snapshot() == {})


# ── K: the Almanac (WILD-04) — a Steward date rings once on the converse path ─
def case_k():
    import temporal_grounding as _tg
    import config as _cfg
    from datetime import datetime as _dt, timezone as _tz
    being, agent = "spine-k", "agent-spine-k"
    runs = [FakeStream([assistant()], post=tail_events()) for _ in range(2)]
    fake, lease = FakeLetta(runs), CountingLease()
    today = _tg.local_today(_dt.now(_tz.utc), _cfg.HEARTH_TIMEZONE)
    manifest = {"almanac": {"dates": [
        {"date": f"{today.month:02d}-{today.day:02d}",
         "label": "the day of the spine harness"}]}}
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / being

        def fake_resolve(name, *parts):
            return home.joinpath(*parts)

        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, lease):
                st.enter_context(p)
            st.enter_context(mock.patch.object(
                server.being_config, "resolve_within", fake_resolve))
            st.enter_context(mock.patch.object(
                server.being_config, "load", lambda n: dict(manifest)))
            st.enter_context(mock.patch.object(server.logger, "disabled", True))
            c = TestClient(server.app)
            hdr = {"content-type": "application/json"}
            r1 = c.post("/api/converse", content=body(being, skip_gap_note=False),
                        headers=hdr)
            r2 = c.post("/api/converse", content=body(being, skip_gap_note=False),
                        headers=hdr)
    sys1 = _note_texts(fake.create_kwargs[0]) if fake.create_kwargs else []
    sys2 = _note_texts(fake.create_kwargs[1]) if len(fake.create_kwargs) > 1 else []
    check("K1 the Steward date rings once, in the almanac's own words",
          r1.status_code == 200
          and any("Today is the day of the spine harness" in t for t in sys1),
          f"system={sys1!r}")
    check("K2 the same date later that day is silent (the sidecar latch)",
          r2.status_code == 200
          and not any("Today is" in t for t in sys2), f"system={sys2!r}")
    check("K3 clean release both turns",
          fake.create_calls == 2 and lease.exits == 2
          and turn_registry.snapshot() == {})


# ── KJ: O2-03 — a failed turn does not spend the almanac or the doorbell ────
def case_kj():
    import temporal_grounding as _tg
    import config as _cfg
    from datetime import datetime as _dt, timezone as _tz
    being, agent = "spine-kj", "agent-spine-kj"
    runs = [FakeStream([assistant("partial")], boom=RuntimeError("synthetic failure")),
            FakeStream([assistant()], post=tail_events()),
            FakeStream([assistant()], post=tail_events())]
    fake, lease = FakeLetta(runs), CountingLease()
    today = _tg.local_today(_dt.now(_tz.utc), _cfg.HEARTH_TIMEZONE)
    manifest = {"almanac": {"dates": [
        {"date": f"{today.month:02d}-{today.day:02d}",
         "label": "the day of the latch check"}]}}
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / being
        inbox = home / "Memory" / "inbox"
        inbox.mkdir(parents=True)
        (inbox / "hands_gamma.md").write_text("synthetic", encoding="utf-8")

        def fake_resolve(name, *parts):
            return home.joinpath(*parts)

        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, lease):
                st.enter_context(p)
            st.enter_context(mock.patch.object(
                server.being_config, "resolve_within", fake_resolve))
            st.enter_context(mock.patch.object(
                server.being_config, "load", lambda n: dict(manifest)))
            st.enter_context(mock.patch.object(server.logger, "disabled", True))
            c = TestClient(server.app)
            hdr = {"content-type": "application/json"}
            rs = [c.post("/api/converse", content=body(being, skip_gap_note=False),
                         headers=hdr) for _ in range(3)]
            sidecars_after = sorted(
                f.name for f in (home / "Steward").glob("*")) \
                if (home / "Steward").is_dir() else []
    notes = [_note_texts(kw) for kw in fake.create_kwargs]
    while len(notes) < 3:
        notes.append([])

    def said(i, needle):
        return any(needle in t for t in notes[i])

    failed_first = any(e.get("event_type") == "error"
                       for e in sse_events_from_text(rs[0].text))
    check("KJ1 the turn that failed carried both notes (it was sent with them)",
          failed_first and said(0, "Today is the day of the latch check")
          and said(0, "inbox/hands_gamma.md"), f"notes={notes[0]!r}")
    check("KJ2 the next turn says BOTH again: a failed turn spent neither "
          "the almanac note nor the inbox doorbell",
          said(1, "Today is the day of the latch check")
          and said(1, "inbox/hands_gamma.md"), f"notes={notes[1]!r}")
    check("KJ3 once a turn has been delivered both are latched: the turn "
          "after is silent",
          not said(2, "Today is") and not said(2, "inbox/"),
          f"notes={notes[2]!r} sidecars={sidecars_after}")
    check("KJ4 three dispatches, everything released",
          fake.create_calls == 3 and lease.enters == 3 and lease.exits == 3
          and turn_registry.snapshot() == {},
          f"creates={fake.create_calls} lease={lease.enters}/{lease.exits}")


# ── L: lease fail-closed (HR-002) — unprovable refuses; proven orphan passes ─
def case_l():
    class _BoomRoot:
        """BEINGS_ROOT stand-in whose scan entry point raises — the broken
        beings-mount shape (EIO/permission) the resolver must not read as
        'no being'."""

        def is_dir(self):
            raise OSError("harness: beings root unreadable")

    class _FaultyLease(CountingLease):
        """turn_lease whose __enter__ faults with a NON-LeaseBusy error (a
        lease-dir I/O fault) — pre-HR-002 the owner proceeded leaseless."""

        def __call__(self, *a, **k):
            class _CM:
                def __enter__(_s):
                    raise OSError("harness: lease dir unwritable")

                def __exit__(_s, *exc):
                    return False

            return _CM()

    # L1/L2: the manifest SCAN itself errors on a raw-agent turn -> sanitized
    # 503, ZERO dispatch, nothing held. (Pre-fix: fail-open None -> leaseless
    # dispatch — this case is RED there.)
    agent = "agent-spine-l1"
    fake, lease = FakeLetta([FakeStream([assistant()])]), CountingLease()
    with contextlib.ExitStack() as st:
        for p in make_patches({}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server, "BEINGS_ROOT", _BoomRoot()))
        c = TestClient(server.app)
        payload = json.dumps({"agent_id": agent, "message": "hi",
                              "skip_temporal_gap_note": True}).encode()
        r = c.post("/api/converse", content=payload,
                   headers={"content-type": "application/json"})
    check("L1 raw-agent-only public turn is refused before dispatch",
          r.status_code == 400
          and fake.create_calls == 0 and lease.enters == 0,
          f"status={r.status_code} create_calls={fake.create_calls} "
          f"body={r.content!r}")
    check("L2 nothing held after the refusal (lock free, registry empty)",
          not server._get_lock(agent).locked()
          and turn_registry.snapshot() == {})

    # L3/L4: the name RESOLVED (being supplied) but the lease enter faults
    # with a non-LeaseBusy error -> same refusal, zero dispatch. (Pre-fix:
    # "orchestra lease acquire skipped" + leaseless dispatch — RED there.)
    being, agent = "spine-l3", "agent-spine-l3"
    fake = FakeLetta([FakeStream([assistant()])])
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, _FaultyLease()):
            st.enter_context(p)
        c = TestClient(server.app)
        r = c.post("/api/converse", content=body(being),
                   headers={"content-type": "application/json"})
    check("L3 lease-enter fault for a RESOLVED being -> 503, nothing "
          "dispatched",
          r.status_code == 503
          and r.json().get("error") == "lease_unprovable"
          and fake.create_calls == 0,
          f"status={r.status_code} create_calls={fake.create_calls}")
    check("L4 nothing held after the lease-enter refusal",
          not server._get_lock(agent).locked()
          and turn_registry.snapshot() == {})

    # L5: a raw orphan ID is internal-only and cannot dispatch through /api/converse.
    agent = "agent-spine-l5"
    fake, lease = FakeLetta([FakeStream([assistant()])]), CountingLease()
    with contextlib.ExitStack() as st:
        for p in make_patches({}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(
            server, "_being_name_for_agent", lambda aid: None))
        c = TestClient(server.app)
        payload = json.dumps({"agent_id": agent, "message": "hi",
                              "skip_temporal_gap_note": True}).encode()
        r = c.post("/api/converse", content=payload,
                   headers={"content-type": "application/json"})
    check("L5 raw orphan ID cannot dispatch lease-free through the public API",
          r.status_code == 400 and fake.create_calls == 0
          and lease.enters == 0,
          f"status={r.status_code} create_calls={fake.create_calls} "
          f"enters={lease.enters}")


# ── M: HR-009 — non-assistant payloads never reach the SSE wire ─────────────
def case_m():
    SECRET = "SECRET_WIRE_MARKER_z9y8x7"
    being, agent = "spine-m", "agent-spine-m"
    events = [
        ev(message_type="reasoning_message",
           content=f"private thought {SECRET}", id="mr1"),
        ev(message_type="tool_call_message",
           tool_call=ev(name="journal_write",
                        arguments=f'{{"text": "{SECRET}"}}'),
           id="mt1"),
        ev(message_type="tool_return_message",
           tool_return=f"raw tool output {SECRET}", content=None, id="mt2"),
        assistant("The answer is four.", mid="ma1"),
        *tail_events(),
    ]
    fake, lease = FakeLetta([FakeStream(events)]), CountingLease()
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        c = TestClient(server.app)
        r = c.post("/api/converse", content=body(being),
                   headers={"content-type": "application/json"})
    text = r.content.decode("utf-8", "replace")
    check("M1 sensitive payloads appear NOWHERE in the raw SSE body",
          r.status_code == 200 and SECRET not in text,
          f"status={r.status_code} leaked={SECRET in text}")
    check("M2 assistant text and the tool NAME still cross",
          "The answer is four." in text and "journal_write" in text)
    check("M3 the typed envelopes still arrive (cues keep working)",
          '"event_type": "reasoning_message"' in text
          and '"event_type": "tool_return_message"' in text)
    check("M4 clean release", not server._get_lock(agent).locked()
          and turn_registry.snapshot() == {})


# ── MK: P2-S8 — no raw Letta message id on the Lounge's wires ──────────────
def case_mk():
    from datetime import datetime, timezone
    raw = "message-SECRET-S8-wire-0000-1111-222222222222"
    being, agent = "spine-mk", "agent-spine-mk"
    words = "Hello from the key test."
    fake, lease = FakeLetta([FakeStream([assistant(words, mid=raw)],
                                        post=tail_events())]), CountingLease()
    row = ev(id=raw, message_type="assistant_message", content=words,
             date=datetime(2026, 10, 8, 12, 0, 0, tzinfo=timezone.utc))
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(
            server.conversation_history, "list_visible_messages",
            lambda *a, **k: [row]))
        st.enter_context(mock.patch.object(server, "_shared_images_load",
                                           lambda b: []))
        c = TestClient(server.app)
        r = c.post("/api/converse", content=body(being),
                   headers={"content-type": "application/json"})
        h = c.get("/api/history", params={"being": being})
    wire = r.content.decode("utf-8", "replace")
    keys = {e.get("message_id") for e in sse_events_from_text(wire)
            if e.get("event_type") == "assistant_message"}
    hist_ids = [x.get("id") for x in (h.json() if h.status_code == 200 else [])]
    check("MK1 the raw Letta message id appears NOWHERE on the converse wire or "
          "in /api/history (the turn itself still completes)",
          r.status_code == 200 and h.status_code == 200 and words in wire
          and raw not in wire and raw not in h.text,
          f"status={r.status_code}/{h.status_code} wire_leak={raw in wire} "
          f"history_leak={raw in h.text}")
    check("MK2 the stream's message key and the history row's id are the SAME "
          "opaque key, so the Lounge's per-message model label survives a reload",
          len(keys) == 1 and hist_ids == list(keys)
          and all(isinstance(k, str) and re.fullmatch(r"[0-9a-f]{16}", k)
                  for k in keys),
          f"stream={keys} history={hist_ids}")


# ── SM: O2-01 — a compaction summary is never shown as the Steward's words ──
def case_sm():
    import json as _json
    from datetime import datetime, timedelta, timezone
    being, agent = "spine-sm", "agent-spine-sm"
    t0 = datetime(2026, 10, 8, 12, 0, 0, tzinfo=timezone.utc)
    wrapped = _json.dumps({
        "type": "system_alert",
        "message": "Note: prior messages have been hidden from view due to "
                   "conversation memory constraints.\nThe following is a summary "
                   "of the previous messages:\n synthetic summary body",
        "time": "2026-10-08 12:00:01 PM UTC+0000",
        "compaction_stats": {"trigger": "context_window_exceeded",
                             "messages_count_before": 12, "messages_count_after": 10}})
    kit = "### MEMORY RECORD — synthetic memory of the conversation ###\nbody"
    typed_json = '{"type": "note", "message": "I typed this JSON myself"}'
    rows = [
        ev(id="sm-1", message_type="user_message", content="A plain typed line.", date=t0),
        ev(id="sm-2", message_type="user_message", content=wrapped,
           date=t0 + timedelta(seconds=1)),
        ev(id="sm-3", message_type="user_message", content=kit,
           date=t0 + timedelta(seconds=2)),
        ev(id="sm-4", message_type="user_message", content=typed_json,
           date=t0 + timedelta(seconds=3)),
        ev(id="sm-5", message_type="assistant_message",
           content="### MEMORY RECORD quoted by the being", date=t0 + timedelta(seconds=4)),
    ]
    fake, lease = FakeLetta([]), CountingLease()
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(
            server.conversation_history, "list_visible_messages",
            lambda *a, **k: list(rows)))
        st.enter_context(mock.patch.object(server, "_shared_images_load",
                                           lambda b: []))
        h = TestClient(server.app).get("/api/history", params={"being": being})
    got = h.json() if h.status_code == 200 else []
    roles = [x.get("role") for x in got]
    check("SM1 a stored compaction summary (Letta's wrapper, or the kit's "
          "MEMORY RECORD header) comes back as role 'summary', never 'user'; "
          "typed lines, typed JSON and the being's own words keep their roles",
          h.status_code == 200
          and roles == ["user", "summary", "summary", "user", "assistant"],
          f"status={h.status_code} roles={roles}")
    check("SM2 the wrapper is opened to its readable text; its counts and "
          "stamps are not shown, and the kit summary's text is unchanged",
          len(got) == 5 and got[1]["content"].startswith("Note: prior messages")
          and "synthetic summary body" in got[1]["content"]
          and "compaction_stats" not in got[1]["content"]
          and "system_alert" not in got[1]["content"]
          and got[2]["content"] == kit and got[3]["content"] == typed_json,
          f"contents={[x.get('content', '')[:40] for x in got]}")
    shaped = server._shape_thread_messages(list(rows), None, 50)
    check("SM3 a profile thread's history marks the same rows the same way",
          [x.get("role") for x in shaped] == roles
          and shaped[1]["content"] == got[1]["content"],
          f"roles={[x.get('role') for x in shaped]}")


def case_n():
    being, agent = "spine-n", "agent-spine-n"
    fake, lease = FakeLetta([
        FakeStream([assistant("streamed provisional", "n1")], post=tail_events())
    ]), CountingLease()
    fake.persisted_list = lambda: [ev(
        id="n1", message_type="assistant_message", content="different persisted text")]
    rec = TTSRec()
    profile = {"voice": "v", "model": "m", "tts_url": "http://tts.local"}
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server, "_get_profile", lambda _pk: profile))
        st.enter_context(mock.patch.object(server, "tts_synthesize", rec))
        st.enter_context(mock.patch.object(server.logger, "disabled", True))
        r = TestClient(server.app).post(
            "/api/converse", content=body(being),
            headers={"content-type": "application/json"})
    events = sse_events_from_text(r.text)
    result = next(e for e in events if e.get("event_type") == "turn_result")
    check("N1 persistence mismatch is uncertain, never completed",
          result.get("status") == "uncertain" and result.get("persisted") is False)
    check("N2 persistence mismatch makes zero TTS calls", rec.sentences == [])


def case_o():
    being, agent = "spine-o", "agent-spine-o"
    turn_id = str(uuid.uuid4())
    run = FakeStream([assistant("canonical once", "o1")], post=tail_events())
    fake, lease = FakeLetta([run]), CountingLease()
    fake.messages.retrieve = lambda _mid: [ev(
        id="o1", message_type="reasoning_message", content="private reasoning")]
    with tempfile.TemporaryDirectory() as td:
        store = TurnStore(Path(td) / "turns.sqlite3", stale_after_s=60)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, lease):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            c = TestClient(server.app)
            payload = {"being": being, "conversation": "primary",
                       "turn_id": turn_id, "message": "same request",
                       "skip_temporal_gap_note": True}
            first = c.post("/api/converse", json=payload)
            second = c.post("/api/converse", json=payload)
            status = c.get("/api/turn-status", params={
                "being": being, "conversation": "primary", "turn_id": turn_id})
            conflict = c.post("/api/converse", json={**payload, "message": "different"})
    second_result = next(e for e in sse_events_from_text(second.text)
                         if e.get("event_type") == "turn_result")
    check("O1 completed duplicate dispatches exactly once and returns same result",
          first.status_code == second.status_code == 200 and fake.create_calls == 1
          and second_result.get("canonical_final_text") == "canonical once")
    check("O2 status lookup reconciles without a conversation call",
          status.status_code == 200 and status.json().get("canonical_final_text")
          == "canonical once" and fake.create_calls == 1)
    check("O3 same turn ID with different request returns conflict without dispatch",
          conflict.status_code == 409
          and conflict.json().get("error") == "turn_id_conflict"
          and fake.create_calls == 1)
    check("O4 shared ID resolves through canonical visible history, not reasoning retrieve",
          second_result.get("canonical_final_text") == "canonical once")


# ── P: persisted visibility may lag EOF; only read-back is retried ──────────
def case_p():
    being, agent = "spine-p", "agent-spine-p"
    turn_id = str(uuid.uuid4())
    run = FakeStream([assistant("exact after delay", "p1")], post=tail_events())
    fake, lease = FakeLetta([run]), CountingLease()
    reads = []

    def delayed_read():
        reads.append("history")
        if len(reads) < 3:
            return []
        return [ev(id="p1", message_type="assistant_message",
                   content="exact after delay")]

    fake.persisted_list = delayed_read
    with tempfile.TemporaryDirectory() as td:
        store = TurnStore(Path(td) / "turns.sqlite3", stale_after_s=60)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, lease):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            st.enter_context(mock.patch.object(server.asyncio, "sleep", mock.AsyncMock()))
            c = TestClient(server.app)
            payload = {"being": being, "conversation": "primary",
                       "turn_id": turn_id, "message": "same request",
                       "skip_temporal_gap_note": True}
            first = c.post("/api/converse", json=payload)
            duplicate = c.post("/api/converse", json=payload)
            status = c.get("/api/turn-status", params={
                "being": being, "conversation": "primary", "turn_id": turn_id})
    first_result = next(e for e in sse_events_from_text(first.text)
                        if e.get("event_type") == "turn_result")
    duplicate_result = next((e for e in sse_events_from_text(duplicate.text)
                             if e.get("event_type") == "turn_result"), {})
    check("P1 delayed persisted visibility completes only after exact read-back",
          first_result.get("status") == "completed"
          and first_result.get("canonical_final_text") == "exact after delay"
          and reads == ["history", "history", "history"],
          f"result={first_result} reads={reads}")
    check("P2 delayed visibility keeps one dispatch and completed status truth",
          fake.create_calls == 1 and status.status_code == 200
          and status.json().get("canonical_final_text") == "exact after delay"
          and duplicate_result.get("status") == "completed")

    mismatch_run = FakeStream(
        [assistant("exact after temporary mismatch", "p2")], post=tail_events())
    mismatch_fake, mismatch_lease = FakeLetta([mismatch_run]), CountingLease()
    mismatch_reads = []

    def temporary_mismatch():
        mismatch_reads.append("history")
        return [ev(id="p2", message_type="assistant_message",
                   content=("partial" if len(mismatch_reads) < 3
                            else "exact after temporary mismatch"))]

    mismatch_fake.persisted_list = temporary_mismatch
    with contextlib.ExitStack() as st:
        for patch in make_patches({being: agent}, mismatch_fake, mismatch_lease):
            st.enter_context(patch)
        st.enter_context(mock.patch.object(server.asyncio, "sleep", mock.AsyncMock()))
        response = TestClient(server.app).post(
            "/api/converse", content=body(being),
            headers={"content-type": "application/json"})
    mismatch_result = next(
        e for e in sse_events_from_text(response.text)
        if e.get("event_type") == "turn_result")
    check("P3 temporarily partial persisted text converges without redispatch",
          mismatch_result.get("status") == "completed"
          and mismatch_result.get("canonical_final_text")
          == "exact after temporary mismatch"
          and mismatch_reads == ["history", "history", "history"]
          and mismatch_fake.create_calls == 1)

    token_run = FakeStream([
        assistant("T", "p3"), assistant("TS", "p3"),
        assistant("FAIL-9c4e51b7", "p3"), *tail_events()])
    token_fake, token_lease = FakeLetta([token_run]), CountingLease()
    token_fake.persisted_list = lambda: [ev(
        id="p3", message_type="assistant_message",
        content="TTSFAIL-9c4e51b7")]
    with contextlib.ExitStack() as st:
        for patch in make_patches({being: agent}, token_fake, token_lease):
            st.enter_context(patch)
        st.enter_context(mock.patch.object(server.asyncio, "sleep", mock.AsyncMock()))
        response = TestClient(server.app).post(
            "/api/converse", content=body(being),
            headers={"content-type": "application/json"})
    token_result = next(
        e for e in sse_events_from_text(response.text)
        if e.get("event_type") == "turn_result")
    check("P4 repeated-prefix delta chunks retain every byte",
          token_result.get("status") == "completed"
          and token_result.get("canonical_final_text") == "TTSFAIL-9c4e51b7")


def case_q():
    being, agent = "spine-q", "agent-spine-q"
    run = FakeStream([assistant("first", "q1"), assistant("second", "q2")], post=tail_events())
    fake, lease = FakeLetta([run]), CountingLease()
    reads: list[str] = []

    def staggered_read():
        reads.append("history")
        rows = [ev(id="q1", message_type="assistant_message", content="first")]
        if len(reads) > 1:
            rows.append(ev(id="q2", message_type="assistant_message", content="second"))
        return rows

    fake.persisted_list = staggered_read
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server.asyncio, "sleep", mock.AsyncMock()))
        r = TestClient(server.app).post("/api/converse", content=body(being),
                                        headers={"content-type": "application/json"})
    result = next(e for e in sse_events_from_text(r.text) if e.get("event_type") == "turn_result")
    check("Q1 multiple IDs wait for every persisted row in first-seen order",
          result.get("status") == "completed"
          and result.get("canonical_final_text") == "first\n\nsecond"
          and reads == ["history", "history"])

    never = FakeLetta([FakeStream([assistant("never visible", "q3")], post=tail_events())])
    never.persisted_list = lambda: []
    turn_id = str(uuid.uuid4())
    with tempfile.TemporaryDirectory() as td:
        store = TurnStore(Path(td) / "turns.sqlite3", stale_after_s=60)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, never, CountingLease()):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            st.enter_context(mock.patch.object(server.asyncio, "sleep", mock.AsyncMock()))
            c = TestClient(server.app)
            payload = {"being": being, "conversation": "primary", "turn_id": turn_id,
                       "message": "same", "skip_temporal_gap_note": True}
            first, duplicate = c.post("/api/converse", json=payload), c.post("/api/converse", json=payload)
            status = c.get("/api/turn-status", params={"being": being,
                           "conversation": "primary", "turn_id": turn_id})
    first_result = next(e for e in sse_events_from_text(first.text) if e.get("event_type") == "turn_result")
    check("Q2 exhausted visibility is uncertain with no replay or second dispatch",
          first_result.get("status") == "uncertain" and never.create_calls == 1
          and status.json().get("status") == "turn_uncertain"
          and duplicate.status_code in (200, 409))


def case_r():
    being, agent = "spine-r", "agent-spine-r"
    run = FakeStream([assistant("partial", "r1"), ev(message_type="stop_reason", stop_reason="end_turn")],
                     boom=RuntimeError("synthetic error after stop"))
    fake, lease = FakeLetta([run]), CountingLease()
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server.logger, "disabled", True))
        r = TestClient(server.app).post("/api/converse", content=body(being),
                                        headers={"content-type": "application/json"})
    results = [e for e in sse_events_from_text(r.text) if e.get("event_type") == "turn_result"]
    check("R1 an error after stop overrides stop and cannot complete", len(results) == 1
          and results[0].get("status") == "uncertain" and fake.create_calls == 1)


# ── S: a refusal that dispatched nothing leaves the turn replayable ────────
def case_s():
    being, agent = "spine-s", "agent-spine-s"
    turn_id = str(uuid.uuid4())
    fake = FakeLetta([FakeStream([assistant("reply after the retry", "s1")],
                                 post=tail_events())])
    payload = {"being": being, "conversation": "primary", "turn_id": turn_id,
               "message": "one message", "skip_temporal_gap_note": True}
    with tempfile.TemporaryDirectory() as td:
        store = TurnStore(Path(td) / "turns.sqlite3", stale_after_s=60)
        # A busy autonomous day refuses BEFORE any dispatch.
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, CountingLease(busy=True)):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            refused = TestClient(server.app).post("/api/converse", json=payload)
        calls_after_refusal = fake.create_calls
        # The day yields; the human's client retries the SAME turn.
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, CountingLease()):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            retry = TestClient(server.app).post("/api/converse", json=payload)
    check("S1 a busy-day refusal 409s and dispatches nothing",
          refused.status_code == 409
          and refused.json().get("error") == "agent_busy"
          and calls_after_refusal == 0)
    result = next((e for e in sse_events_from_text(retry.text)
                   if e.get("event_type") == "turn_result"), None)
    check("S2 the SAME turn_id is replayable after an undispatched refusal",
          retry.status_code == 200 and fake.create_calls == 1
          and result is not None and result.get("status") == "completed"
          and result.get("canonical_final_text") == "reply after the retry")


# ── T: a turn with nothing said aloud completes silently ───────────────────
def case_t():
    being, agent = "spine-t", "agent-spine-t"
    # A tool round-trip that ends cleanly without any assistant_message.
    run = FakeStream([ev(message_type="tool_call_message", content="lattice_write"),
                      ev(message_type="tool_return_message", content="ok"),
                      ev(message_type="stop_reason", stop_reason="end_turn")])
    fake, lease = FakeLetta([run]), CountingLease()
    rec = TTSRec()
    profile = {"voice": "v", "model": "m", "tts_url": "http://tts.local"}
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server, "_get_profile", lambda _pk: profile))
        st.enter_context(mock.patch.object(server, "tts_synthesize", rec))
        r = TestClient(server.app).post("/api/converse", content=body(being),
                                        headers={"content-type": "application/json"})
    events = sse_events_from_text(r.text)
    results = [e for e in events if e.get("event_type") == "turn_result"]
    check("T1 a stop with no assistant_message completes as a silent turn",
          len(results) == 1 and results[0].get("status") == "completed"
          and results[0].get("canonical_final_text") == ""
          and results[0].get("persisted") is True)
    check("T2 a silent turn emits no error event",
          [e for e in events if e.get("event_type") == "error"] == [])
    check("T3 a silent turn voices nothing", rec.sentences == [])
    check("T4 a stream that never stops is still an error",
          _stream_without_stop_is_error())

    # T5-T7: the stop reason's VALUE decides. Letta has 13 stop reasons; only
    # end_turn and max_steps mean "the being chose not to speak". An abnormal
    # stop with nothing said is a failed turn, not a silent one.
    events, status = _no_text_turn("spine-t3", "agent-spine-t3", "error",
                                   with_store=True, quiet=True)
    results = [e for e in events if e.get("event_type") == "turn_result"]
    check("T5 an abnormal stop reason with no reply is an error, not a "
          "completed turn",
          len(results) == 1 and results[0].get("status") != "completed"
          and results[0].get("persisted") is not True
          and [e for e in events if e.get("event_type") == "error"] != []
          and status != "completed",
          f"result={results} store_status={status}")

    events, _ = _no_text_turn("spine-t4", "agent-spine-t4", "max_steps")
    kinds = [e.get("event_type") for e in events]
    notices = [e for e in events
               if e.get("event_type") == "system_notice"
               and e.get("notice") == "silent_turn"]
    check("T6 max_steps with no reply completes silently behind a "
          "silent_turn notice",
          len(notices) == 1 and notices[0].get("reason") == "max_steps"
          and "turn_result" in kinds
          and kinds.index("system_notice") < kinds.index("turn_result")
          and next(e for e in events
                   if e.get("event_type") == "turn_result"
                   ).get("status") == "completed"
          and next(e for e in events
                   if e.get("event_type") == "turn_result"
                   ).get("canonical_final_text") == "",
          f"kinds={kinds}")

    events, _ = _no_text_turn("spine-t5", "agent-spine-t5", "end_turn")
    result = next((e for e in events
                   if e.get("event_type") == "turn_result"), None)
    check("T7 end_turn with no reply completes silently",
          result is not None and result.get("status") == "completed"
          and result.get("canonical_final_text") == ""
          and [e for e in events
               if e.get("event_type") == "system_notice"
               and e.get("notice") == "silent_turn"] != [])


def _no_text_turn(being, agent, reason, with_store=False, quiet=False):
    """One converse turn whose stream says nothing aloud and stops with
    `reason`. Returns (sse events, persisted turn-store status or None)."""
    run = FakeStream([ev(message_type="tool_call_message", content="lattice_write"),
                      ev(message_type="tool_return_message", content="ok"),
                      ev(message_type="stop_reason", stop_reason=reason)])
    fake, lease = FakeLetta([run]), CountingLease()
    turn_id = str(uuid.uuid4())
    with tempfile.TemporaryDirectory() as td:
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, lease):
                st.enter_context(p)
            if with_store:
                store = TurnStore(Path(td) / "turns.sqlite3", stale_after_s=60)
                st.enter_context(
                    mock.patch.object(server, "_turn_store", lambda: store))
            if quiet:
                st.enter_context(
                    mock.patch.object(server.logger, "disabled", True))
            c = TestClient(server.app)
            r = c.post("/api/converse", json={
                "being": being, "conversation": "primary", "turn_id": turn_id,
                "message": "one message", "skip_temporal_gap_note": True})
            status = None
            if with_store:
                status = c.get("/api/turn-status", params={
                    "being": being, "conversation": "primary",
                    "turn_id": turn_id}).json().get("status")
    return sse_events_from_text(r.text), status


def _stream_without_stop_is_error() -> bool:
    being, agent = "spine-t2", "agent-spine-t2"
    run = FakeStream([assistant("said something", "t1")])  # no stop_reason
    fake, lease = FakeLetta([run]), CountingLease()
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server.logger, "disabled", True))
        r = TestClient(server.app).post("/api/converse", content=body(being),
                                        headers={"content-type": "application/json"})
    results = [e for e in sse_events_from_text(r.text)
               if e.get("event_type") == "turn_result"]
    return len(results) == 1 and results[0].get("status") == "uncertain"


# ── U: read-back tolerates cosmetic whitespace, not different words ─────────
def case_u():
    check("U1 trailing whitespace and CRLF compare equal",
          server._readback_comparable("a line  \r\nsecond\t\n")
          == server._readback_comparable("a line\nsecond"))
    check("U2 different words never compare equal",
          server._readback_comparable("hello there")
          != server._readback_comparable("hello world"))
    check("U3 interior spacing is preserved, not collapsed",
          server._readback_comparable("two  spaces")
          != server._readback_comparable("two spaces"))
    check("U4 backoff is capped and rises",
          server._readback_delay(0) == 0.1
          and server._readback_delay(1) == 0.2
          and server._readback_delay(9) == server.PERSISTED_READBACK_MAX_DELAY_S)

    # A provider that normalizes trailing whitespace on write used to make EVERY
    # turn uncertain; it now completes, voicing the PERSISTED form.
    being, agent = "spine-u", "agent-spine-u"
    fake, lease = FakeLetta([
        FakeStream([assistant("a reply   ", "u1")], post=tail_events())
    ]), CountingLease()
    fake.persisted_list = lambda: [ev(
        id="u1", message_type="assistant_message", content="a reply")]
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server.asyncio, "sleep", mock.AsyncMock()))
        r = TestClient(server.app).post("/api/converse", content=body(being),
                                        headers={"content-type": "application/json"})
    result = next(e for e in sse_events_from_text(r.text)
                  if e.get("event_type") == "turn_result")
    check("U5 a whitespace-only difference completes with the persisted text",
          result.get("status") == "completed"
          and result.get("canonical_final_text") == "a reply")


# ── V: the read-back reads a bounded tail, not the whole conversation ──────
def _filler(count: int, prefix: str) -> list:
    """`count` alternating visible rows, oldest-first."""
    return [ev(id=f"{prefix}-{i}",
               message_type="user_message" if i % 2 else "assistant_message",
               content=f"{prefix} {i}")
            for i in range(count)]


def _tool_loop(prefix: str) -> list:
    """The hidden raw rows one tool step writes — they eat the same budget."""
    return [ev(id=f"{prefix}-reasoning", message_type="reasoning_message",
               content="private reasoning"),
            ev(id=f"{prefix}-call", message_type="tool_call_message",
               content="journal_write"),
            ev(id=f"{prefix}-return", message_type="tool_return_message",
               content="ok")]


def _readback_turn(being, agent, rows, streamed_text, mid):
    """Run one converse turn whose conversation is exactly `rows`."""
    fake, lease = FakeLetta([
        FakeStream([assistant(streamed_text, mid)], post=tail_events())
    ]), CountingLease()
    fake.persisted_list = lambda: rows
    with contextlib.ExitStack() as st:
        for p in make_patches({being: agent}, fake, lease):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server.asyncio, "sleep",
                                           mock.AsyncMock()))
        st.enter_context(mock.patch.object(server.logger, "disabled", True))
        r = TestClient(server.app).post(
            "/api/converse", content=body(being),
            headers={"content-type": "application/json"})
    result = next(e for e in sse_events_from_text(r.text)
                  if e.get("event_type") == "turn_result")
    return fake, result


def case_v():
    tail = server.PERSISTED_READBACK_TAIL_ROWS

    # V1/V2 — a long history whose newest raw rows are this turn's. The tail
    # holds them, so ONE request verifies the turn no matter how long the
    # conversation is; the old full read paid ceil(raw/100) + 1.
    rows = [*_filler(300, "v-old"), *_tool_loop("v-turn"),
            ev(id="v1", message_type="assistant_message",
               content="the reply at the tail")]
    fake, result = _readback_turn("spine-v", "agent-spine-v", rows,
                                  "the reply at the tail", "v1")
    check("V1 a 300-row history verifies in exactly ONE list request",
          len(fake.list_calls) == 1,
          f"calls={fake.list_calls}")
    check("V2 that request is the bounded newest-first tail, never a drain",
          fake.list_calls[:1] == [{"order": "desc", "limit": tail}]
          and result.get("status") == "completed"
          and result.get("canonical_final_text") == "the reply at the tail",
          f"calls={fake.list_calls} result={result}")

    # V3 — the target is older than the tail window (a turn whose tool loop
    # outran the budget). The read-back must fall back to the full read and
    # still complete, never fail.
    deep = [*_filler(200, "v-old"),
            ev(id="v2", message_type="assistant_message",
               content="the reply behind a long loop"),
            *[r for i in range(tail) for r in [ev(
                id=f"v-after-{i}", message_type="reasoning_message",
                content="private reasoning")]]]
    deep_fake, deep_result = _readback_turn(
        "spine-v", "agent-spine-v", deep, "the reply behind a long loop", "v2")
    check("V3 a target behind the tail falls back to the full read",
          deep_fake.list_calls[0] == {"order": "desc", "limit": tail}
          and any(c.get("order") == "asc" for c in deep_fake.list_calls),
          f"calls={deep_fake.list_calls}")
    check("V4 the fallback still completes the turn with the persisted text",
          deep_result.get("status") == "completed"
          and deep_result.get("canonical_final_text")
          == "the reply behind a long loop",
          f"result={deep_result}")

    # V5 — the tail path changes nothing about what counts as the same reply:
    # a genuine mismatch in a long history is still uncertain.
    bad_rows = [*_filler(300, "v-old"),
                ev(id="v3", message_type="assistant_message",
                   content="different persisted text")]
    _, bad_result = _readback_turn("spine-v", "agent-spine-v", bad_rows,
                                   "streamed provisional", "v3")
    check("V5 a genuine mismatch read from the tail is still uncertain",
          bad_result.get("status") == "uncertain"
          and bad_result.get("persisted") is False,
          f"result={bad_result}")


# ── W: OCT-01 — an accepted turn whose acknowledgement is lost is sent ONCE ─
ERR_A_SAFE = r"internal error during turn \(ref: [0-9a-f]{8}\)"


def _w_turn(mode, *, sentinel="", conversation_id=None, replay=False, inspect=None):
    """One converse turn with a REAL letta_client (over a scripted transport)
    in the server.client slot, so the SDK's own retry loop is what runs.
    `inspect`, when given, is called with the turn store before it is torn down.
    Returns (upstream, response, events, turn-status record, replay response,
    released)."""
    being, agent = "spine-w", "agent-spine-w"
    up = lmu.Upstream(mode, sentinel=sentinel)
    lease = CountingLease()
    lock = server._get_lock(agent)
    turn_id = str(uuid.uuid4())
    payload = {"being": being, "conversation": "primary", "turn_id": turn_id,
               "message": "one message", "skip_temporal_gap_note": True}
    replayed = None
    with tempfile.TemporaryDirectory() as td:
        store = TurnStore(Path(td) / "turns.sqlite3", stale_after_s=60)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, up.client(), lease):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            if conversation_id is not None:
                st.enter_context(mock.patch.object(server, "_resolve_primary", lambda b: {
                    "mode": "profile", "conversation_key": "profile:w",
                    "profile_key": "w", "label": "W thread",
                    "conversation_id": conversation_id,
                }))
            # The ERR-A full-detail server-side log is EXPECTED on every W turn.
            st.enter_context(mock.patch.object(server.logger, "disabled", True))
            c = TestClient(server.app)
            r = c.post("/api/converse", json=payload)
            record = c.get("/api/turn-status", params={
                "being": being, "turn_id": turn_id}).json()
            if replay:
                replayed = c.post("/api/converse", json=payload)
            if inspect is not None:
                inspect(store)
    released = (not lock.locked() and lease.enters == 1 and lease.exits == 1
                and turn_registry.snapshot() == {})
    return up, r, sse_events_from_text(r.text), record, replayed, released


def _w_result(events):
    return next((e for e in events if e.get("event_type") == "turn_result"), {})


def _w_safe_error(events) -> bool:
    err = next((e for e in events if e.get("event_type") == "error"), None)
    return (err is not None
            and re.fullmatch(ERR_A_SAFE, err.get("content") or "") is not None)


def case_w():
    # W1-W3 — Letta took the POST and the connection reset before any header.
    up, r, events, record, replayed, released = _w_turn(
        lmu.LOST_ACK_RESET, replay=True)
    posts_after_turn = len(up.generation_posts())
    check("W1 a lost acknowledgement sends the turn's POST exactly ONCE and "
          "ends uncertain",
          posts_after_turn == 1 and _w_result(events).get("status") == "uncertain"
          and record.get("state") == "uncertain"
          and record.get("status") == "turn_uncertain"
          and _w_safe_error(events) and released,
          f"posts={posts_after_turn} result={_w_result(events)} "
          f"record={record} released={released}")
    check("W2 the transport failure's raw text never reaches the stream",
          "RemoteProtocolError" not in r.text
          and "Server disconnected" not in r.text
          and "APIConnectionError" not in r.text)
    check("W3 replaying that turn_id is refused and sends nothing more",
          replayed is not None and replayed.status_code == 409
          and replayed.json().get("status") == "turn_uncertain"
          and len(up.generation_posts()) == 1,
          f"replay={getattr(replayed, 'status_code', None)} "
          f"posts={len(up.generation_posts())}")

    # W4 — Letta took the POST and no header came back within the read timeout.
    up, r, events, record, _, released = _w_turn(lmu.LOST_ACK_TIMEOUT)
    check("W4 a read timeout before any header is ONE POST and uncertain",
          len(up.generation_posts()) == 1
          and _w_result(events).get("status") == "uncertain"
          and record.get("status") == "turn_uncertain"
          and _w_safe_error(events) and released,
          f"posts={len(up.generation_posts())} record={record}")

    # W5 — the socket never opened: nothing reached Letta.
    up, r, events, record, _, released = _w_turn(lmu.CONNECT_REFUSED)
    check("W5 a refused connect is ONE attempt, ERR-A safe, everything released",
          len(up.generation_posts()) == 1 and _w_safe_error(events) and released,
          f"attempts={len(up.generation_posts())} released={released}")
    check("W9 a refused connect records failed, not uncertain: nothing reached "
          "Letta, so there is no run to reconcile",
          _w_result(events).get("status") == "failed"
          and record.get("state") == "failed"
          and record.get("status") == "turn_failed",
          f"result={_w_result(events).get('status')} record={record}")
    up, r, events, record, _, released = _w_turn(lmu.CONNECT_TIMEOUT)
    check("W9b a connect timeout is ONE attempt and records failed too",
          len(up.generation_posts()) == 1
          and _w_result(events).get("status") == "failed"
          and record.get("status") == "turn_failed"
          and _w_safe_error(events) and released,
          f"attempts={len(up.generation_posts())} record={record}")

    # W6 — Letta answered 500 with a body that carries private-looking text.
    sentinel = "agent-LEAK-SENTINEL-OCT01-77aa run-OCT01-BODY"
    up, r, events, record, _, released = _w_turn(lmu.SERVER_ERROR,
                                                 sentinel=sentinel)
    check("W6 a 500 is ONE POST (no SDK retry) and an honest uncertain end",
          len(up.generation_posts()) == 1
          and _w_result(events).get("status") == "uncertain"
          and record.get("status") == "turn_uncertain" and released,
          f"posts={len(up.generation_posts())} record={record}")
    check("W7 the 500 body's text never reaches the stream (ERR-A)",
          sentinel not in r.text and "OCT01" not in r.text
          and _w_safe_error(events))

    # W8 — the same lost acknowledgement on a profile thread.
    up, r, events, record, _, released = _w_turn(
        lmu.LOST_ACK_RESET, conversation_id="conv-spine-w")
    paths = [p.url.path for p in up.generation_posts()]
    check("W8 the thread route also sends a lost-ack turn exactly ONCE",
          paths == ["/v1/conversations/conv-spine-w/messages"]
          and _w_result(events).get("status") == "uncertain" and released,
          f"paths={paths} result={_w_result(events)}")

    # W10 — the turn streamed (Letta took it), then the read-back met a refused
    # connect. "Never reached" is a claim about the turn's POST only: this turn
    # stays uncertain, it is never written off as failed.
    up, r, events, record, _, released = _w_turn(lmu.READBACK_REFUSED)
    check("W10 a refused connect on the read-back AFTER a streamed turn stays "
          "uncertain (the never-reached claim covers the POST only)",
          len(up.generation_posts()) == 1
          and _w_result(events).get("status") == "uncertain"
          and record.get("status") == "turn_uncertain"
          and _w_safe_error(events) and released,
          f"posts={len(up.generation_posts())} record={record}")

    # W13 — Letta answered and sent its first ping (the dispatcher filters
    # pings, so the owner saw no event), then the body broke: Letta has the
    # turn, so it is uncertain, never written off as failed.
    up, r, events, record, _, released = _w_turn(lmu.BREAK_AFTER_PING)
    check("W13 a body break after Letta's first ping is ONE POST and stays "
          "uncertain (a filtered ping is not a never-reached proof)",
          len(up.generation_posts()) == 1
          and _w_result(events).get("status") == "uncertain"
          and record.get("status") == "turn_uncertain"
          and _w_safe_error(events) and released,
          f"posts={len(up.generation_posts())} record={record}")

    # W14 — an explicit 409 is surfaced at once (the SDK used to retry it).
    # Composed with OCT-02's H1 ruling: a 4xx answered before any stream event
    # (other than 408/429) is Letta declining the request itself, so no run of
    # ours exists — the turn is failed and settled, and nothing is left open.
    left: dict = {}
    up, r, events, record, _, released = _w_turn(
        lmu.HTTP_409, inspect=lambda store: left.update(
            unresolved=len(store.unresolved("spine-w")),
            recoverable=len(store.recoverable("spine-w"))))
    check("W14 an explicit 409 is ONE POST and ends failed, settled, with no "
          "receipt left open",
          len(up.generation_posts()) == 1
          and _w_result(events).get("status") == "failed"
          and record.get("state") == "failed"
          and record.get("status") == "turn_failed"
          and left == {"unresolved": 0, "recoverable": 0}
          and _w_safe_error(events) and released,
          f"posts={len(up.generation_posts())} record={record} left={left}")


class _RefusesFailed(TurnStore):
    """A store whose `failed` write does not land (a locked database, say)."""

    def finish(self, *args, **kwargs):
        if kwargs.get("state") == "failed":
            raise sqlite3.OperationalError("database is locked")
        return super().finish(*args, **kwargs)


async def _w_held_turn(mode, *, age_first, store_cls=TurnStore):
    """A converse turn whose single POST is HELD at the socket. While it is
    held, the store's clock (and only the store's) can move past the stale
    threshold and the real status route can be polled, which ages the record to
    uncertain; then the scripted failure is released.
    Returns (upstream, events, reached, polled, after)."""
    being, agent = "spine-w11", "agent-spine-w11"
    entered, release = threading.Event(), threading.Event()

    def hold():
        entered.set()
        release.wait(timeout=20)

    up = lmu.Upstream(mode, hold=hold)
    clock = types.SimpleNamespace(now=1_000_000.0)
    turn_id = str(uuid.uuid4())
    payload = json.dumps({"being": being, "conversation": "primary",
                          "turn_id": turn_id, "message": "one message",
                          "skip_temporal_gap_note": True}).encode()
    polled = None
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(
            turn_store_mod, "time", types.SimpleNamespace(time=lambda: clock.now)))
        store = store_cls(Path(td) / "turns.sqlite3")   # the default 900 s rule
        for p in make_patches({being: agent}, up.client(), CountingLease()):
            st.enter_context(p)
        st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
        st.enter_context(mock.patch.object(server.logger, "disabled", True))
        d = Driver("/api/converse", payload).start()
        try:
            reached = await poll(entered.is_set)
            if age_first:
                clock.now += store.stale_after_s + 1
                polled = await server.turn_status(being=being, turn_id=turn_id)
        finally:
            release.set()
        await asyncio.wait_for(d.task, 10)
        after = await server.turn_status(being=being, turn_id=turn_id)
    return up, d.sse_events(), reached, polled, after


async def case_w_stale():
    # W11 — the attempt outlives the stale threshold (a suspended host, say), a
    # status poll comes in, THEN the connect fails. The owner still holds the
    # proof that nothing reached Letta. Composed with OCT-02: the turn carries a
    # dispatch receipt, and a poll never ages a dispatched turn (age is not
    # evidence its run ended), so the poll reads in_progress; the store-level
    # aged-uncertain path is pinned by probe_generation_retry_policy_units T01.
    for mode, label in ((lmu.CONNECT_REFUSED, "W11 a refused connect"),
                        (lmu.CONNECT_TIMEOUT, "W11b a connect timeout")):
        up, events, reached, polled, after = await _w_held_turn(
            mode, age_first=True)
        check(f"{label} after a stale-status poll records failed on the wire "
              "AND in the store, with exactly one attempt",
              reached and (polled or {}).get("state") == "in_progress"
              and len(up.generation_posts()) == 1
              and _w_result(events).get("status") == "failed"
              and after.get("state") == "failed"
              and after.get("status") == "turn_failed",
              f"reached={reached} polled={(polled or {}).get('state')} "
              f"posts={len(up.generation_posts())} "
              f"wire={_w_result(events).get('status')} "
              f"stored={after.get('state')}/{after.get('status')}")
    # W12 — the store cannot write `failed`: the wire must not claim it.
    up, events, reached, _, after = await _w_held_turn(
        lmu.CONNECT_REFUSED, age_first=False, store_cls=_RefusesFailed)
    check("W12 when the store cannot record failed, the wire says uncertain "
          "(it never claims more than the store holds)",
          reached and len(up.generation_posts()) == 1
          and _w_result(events).get("status") == "uncertain"
          and after.get("state") != "failed",
          f"wire={_w_result(events).get('status')} stored={after.get('state')}")
# ── X: crash recovery (OCT-02) through the REAL lease and a real store ───────
X_RUN = "run-SYNTHETIC-W-0001"
UNRESOLVED_MESSAGE = ("The house is recovering this being's previous answer after "
                      "an interruption. Nothing new was sent — try again shortly.")


class FakeRuns:
    """runs.retrieve / runs.list / runs.messages.list over canned runs."""

    def __init__(self):
        self.rows: dict = {}
        self.texts: dict = {}
        outer = self

        class _Msgs:
            def list(self, run_id, **kw):
                items = [ev(id=f"{run_id}-u", message_type="user_message",
                            content="synthetic question")]
                items += [ev(id=f"{run_id}-a{i}", message_type="assistant_message",
                             content=t) for i, t in enumerate(outer.texts.get(run_id, ()))]
                return types.SimpleNamespace(items=items if not kw.get("after") else [])

        self.messages = _Msgs()

    def retrieve(self, run_id, **kw):
        return self.rows[run_id]

    def list(self, **kw):
        return types.SimpleNamespace(items=[])


def _dead_pid() -> int:
    import subprocess
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def case_x():
    import hashlib
    import os
    import time
    import turn_lease
    import turn_reconcile

    being, agent = "spine-w", "agent-spine-w"
    orig_id, fresh_id = str(uuid.uuid4()), str(uuid.uuid4())
    orig_payload = {"being": being, "conversation": "primary", "turn_id": orig_id,
                    "message": "the question before the crash",
                    "skip_temporal_gap_note": True}
    fresh_payload = {"being": being, "conversation": "primary", "turn_id": fresh_id,
                     "message": "a new question after the restart",
                     "skip_temporal_gap_note": True}
    run = FakeStream([ev(message_type="ping", id="p", run_id="run-SYNTHETIC-W-new"),
                      ev(message_type="assistant_message", content="a fresh reply",
                         id="w-new", run_id="run-SYNTHETIC-W-new")],
                     post=tail_events())
    fake = FakeLetta([run])
    fake.runs = FakeRuns()
    kicks: list = []

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store_path = tmp / "state" / "turns.sqlite3"
        store = TurnStore(store_path, stale_after_s=900)
        # The crash: the original turn was claimed, stamped dispatched, its run
        # id recorded — and then its owner died mid-run (an hour ago).
        orig_hash = server._turn_request_hash(server.ConverseRequest(**orig_payload))
        store.claim(being, "implicit", orig_id, orig_hash)
        store.mark_dispatched(being, "implicit", orig_id, owner_pid=_dead_pid())
        store.record_run_id(being, "implicit", orig_id, X_RUN)
        import sqlite3
        with sqlite3.connect(store_path) as db:
            db.execute("UPDATE turns SET updated_at=updated_at-3600")
            db.execute("UPDATE turn_receipts SET dispatched_at=dispatched_at-3600")

        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, CountingLease(), stub_health=True):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            st.enter_context(mock.patch.object(server.oc, "turn_lease",
                                               turn_lease.turn_lease))
            st.enter_context(mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            st.enter_context(mock.patch.object(server, "_kick_reconcile", kicks.append,
                                               create=True))
            # The served app arms recovery in its lifespan (TestClient without
            # a `with` never runs it); /api/health reports the store once armed.
            st.enter_context(mock.patch.object(server, "_reconcile_armed", True,
                                               create=True))
            st.enter_context(mock.patch.object(server.being_config, "agent_id_for",
                                               lambda b: agent))
            c = TestClient(server.app)

            refused = c.post("/api/converse", json=fresh_payload)
            refused_body = refused.json()
            posts_after_refusal = fake.create_calls
            status = c.get("/api/turn-status", params={"being": being,
                                                       "turn_id": orig_id})
            health = c.get("/api/health").json()

            # The reconciler, exactly as the server builds it, settles the turn
            # from the run's own evidence once Letta reports it finished.
            fake.runs.rows[X_RUN] = types.SimpleNamespace(
                id=X_RUN, status="completed", stop_reason="end_turn")
            fake.runs.texts[X_RUN] = ("the original answer",)
            make_reconciler = getattr(server, "_reconciler", None)
            report = (make_reconciler().reconcile_being(being) if make_reconciler
                      else turn_reconcile.PassReport(being))

            resend = c.post("/api/converse", json=orig_payload)
            status_after = c.get("/api/turn-status", params={"being": being,
                                                             "turn_id": orig_id})
            posts_before_retry = fake.create_calls
            retry = c.post("/api/converse", json=fresh_payload)
            receipts_ok = False
            for _ in range(100):   # the run-id write is handed to a thread
                if "run-SYNTHETIC-W-new" in store.known_run_ids(being):
                    receipts_ok = True
                    break
                time.sleep(0.02)
            health_after = c.get("/api/health").json()
            with sqlite3.connect(store_path) as db:
                identity = db.execute(
                    "SELECT conversation_target, dispatch_hash FROM turn_receipts "
                    "WHERE turn_id=?", (fresh_id,)).fetchone()

    check("X1 a fresh UUID meets 409 turn_unresolved while the old run is unresolved",
          refused.status_code == 409
          and {k: refused_body.get(k) for k in ("error", "status", "turn_id")}
          == {"error": "turn_unresolved", "status": "turn_unresolved",
              "turn_id": fresh_id},
          f"status={refused.status_code} body={refused_body}")
    said = refused_body.get("message") or ""
    check("X1b (O2-02) an hour on, the refusal is no longer 'try again shortly': "
          "it says how long ago the turn was sent, what the house's own record "
          "holds (never what Letta shows — it did not ask), that nothing new was "
          "sent, and the Steward's exact command",
          "60 minute(s) ago" in said
          and "The house recorded a Letta run for that turn" in said
          and "Letta still lists" not in said and "Letta shows" not in said
          and "Nothing new was sent" in said and "try again shortly" not in said
          and (f".venv/bin/python3 scripts/turn_reconcile.py --cancel-stuck {being} "
               f"--confirm {being}") in said,
          f"message={said!r}")
    want_cmd = (f".venv/bin/python3 scripts/turn_reconcile.py --cancel-stuck "
                f"{being} --confirm {being}")
    check("X1c the refusal also carries that command whole in its own field "
          "(a page that shortens long text shows it un-cut); the ordinary "
          "'recovering' refusal, which names no command, carries none",
          refused_body.get("command") == want_cmd
          and server._stuck_turn_command_field(
              being, server.TURN_UNRESOLVED_MESSAGE) == {}
          and server._stuck_turn_command_field(being, "") == {},
          f"command={refused_body.get('command')!r}")
    check("X2 the refusal sent ZERO upstream POSTs and woke the reconciler",
          posts_after_refusal == 0 and kicks[:1] == [being], f"kicks={kicks}")
    check("X3 the refusal carries no raw id", X_RUN not in refused.text
          and agent not in refused.text)
    check("X4 the old turn reads in progress an hour on — no stale flip",
          status.status_code == 200 and status.json().get("state") == "in_progress",
          f"status={status.json() if status.status_code == 200 else status.status_code}")
    check("X5 /api/health names the being and its unresolved count only",
          health.get("unresolved_turns") == {being: 1},
          f"unresolved_turns={health.get('unresolved_turns')}")
    resend_result = next((e for e in sse_events_from_text(resend.text)
                          if e.get("event_type") == "turn_result"), {})
    check("X6 once reconciled, the ORIGINAL turn_id returns the original answer, no POST",
          report.resolved == {"completed": 1} and resend.status_code == 200
          and resend_result.get("status") == "completed"
          and resend_result.get("canonical_final_text") == "the original answer"
          and posts_before_retry == 0,
          f"report={report} result={resend_result} posts={posts_before_retry}")
    check("X7 the status lookup reports the recovered answer",
          status_after.json().get("state") == "completed"
          and status_after.json().get("canonical_final_text") == "the original answer")
    retry_result = next((e for e in sse_events_from_text(retry.text)
                         if e.get("event_type") == "turn_result"), {})
    check("X8 the refused turn's same turn_id is then admitted and dispatches once",
          retry.status_code == 200 and fake.create_calls == 1
          and retry_result.get("status") == "completed"
          and retry_result.get("canonical_final_text") == "a fresh reply",
          f"posts={fake.create_calls} result={retry_result}")
    check("X9 a normal turn leaves a settled receipt carrying its run id",
          receipts_ok and health_after.get("unresolved_turns") == {},
          f"receipts_ok={receipts_ok} after={health_after.get('unresolved_turns')}")
    check("X10 the reconciler's silent stop reasons are the live path's",
          turn_reconcile.SILENT_STOP_REASONS == server.SILENT_TURN_STOP_REASONS)
    check("X13 a dispatched turn's receipt records its identity: the conversation "
          "it went to and a hash of exactly the text sent (never the text)",
          identity is not None and identity[0] == "implicit"
          and identity[1] == hashlib.sha256(
              fresh_payload["message"].encode("utf-8")).hexdigest(),
          f"identity={identity}")
    legacy_req = server.ConverseRequest(being=being, message="an old question",
                                        skip_temporal_gap_note=True)
    check("X14 the reconciler reproduces the old request hash exactly (legacy "
          "identity parity with server._turn_request_hash)",
          server._turn_request_hash(legacy_req)
          in turn_reconcile.legacy_request_hashes("an old question")
          and server._turn_request_hash(server.ConverseRequest(
              being=being, message="an old question"))
          in turn_reconcile.legacy_request_hashes("an old question"))

    # X11 — a stream that breaks BEFORE the run's stop reason leaves the turn
    # unresolved (the run may still be going).
    for label, stream, want_unresolved in (
            ("X11 a stream broken before the stop reason leaves the turn unresolved",
             FakeStream([assistant("partial", "b1")],
                        boom=RuntimeError("peer closed the stream")), True),):
        broken_fake = FakeLetta([stream])
        kicks.clear()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            store_path = tmp / "state" / "turns.sqlite3"
            store = TurnStore(store_path, stale_after_s=900)
            with contextlib.ExitStack() as st:
                for p in make_patches({being: agent}, broken_fake, CountingLease()):
                    st.enter_context(p)
                st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
                st.enter_context(mock.patch.object(server.oc, "turn_lease",
                                                   turn_lease.turn_lease))
                st.enter_context(mock.patch.object(turn_lease, "LEASES_DIR",
                                                   tmp / "leases"))
                st.enter_context(mock.patch.dict(os.environ,
                                                 {"HEARTH_TURN_STORE": str(store_path)}))
                st.enter_context(mock.patch.object(server, "_kick_reconcile",
                                                   kicks.append, create=True))
                c = TestClient(server.app)
                first = c.post("/api/converse", json={**fresh_payload,
                                                      "turn_id": str(uuid.uuid4())})
                first_result = next((e for e in sse_events_from_text(first.text)
                                     if e.get("event_type") == "turn_result"), {})
                nxt = c.post("/api/converse", json={**fresh_payload,
                                                    "turn_id": str(uuid.uuid4())})
            unresolved = bool(store.unresolved(being))
        check(label, first_result.get("status") == "uncertain" and unresolved
              and kicks == [being, being] and nxt.status_code == 409
              and nxt.json().get("error") == "turn_unresolved"
              and broken_fake.create_calls == 1,
              f"result={first_result.get('status')} unresolved={unresolved} "
              f"kicks={kicks} next={nxt.status_code} posts={broken_fake.create_calls}")

    # X12 — an error AFTER the run's own stop reason: the run is over, so the
    # being is free at once; and the answer the run wrote is then recovered for
    # that SAME turn id ("the remote run ended" is not "the answer was
    # recovered").
    run_x12 = "run-SYNTHETIC-X12"
    x12_payload = {**fresh_payload, "turn_id": str(uuid.uuid4()),
                   "message": "a question answered just before the error"}
    fake12 = FakeLetta([
        FakeStream([ev(message_type="assistant_message", content="The whole answer.",
                       id="b2", run_id=run_x12)] + tail_events(),
                   boom=RuntimeError("closed after the stop")),
        FakeStream([assistant("a later reply", "b3")], post=tail_events())])
    fake12.runs = FakeRuns()
    kicks.clear()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store_path = tmp / "state" / "turns.sqlite3"
        store = TurnStore(store_path, stale_after_s=900)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake12, CountingLease()):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            st.enter_context(mock.patch.object(server.oc, "turn_lease",
                                               turn_lease.turn_lease))
            st.enter_context(mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            st.enter_context(mock.patch.object(server, "_kick_reconcile", kicks.append,
                                               create=True))
            st.enter_context(mock.patch.object(server.being_config, "agent_id_for",
                                               lambda b: agent))
            c = TestClient(server.app)
            first = c.post("/api/converse", json=x12_payload)
            first_result = next((e for e in sse_events_from_text(first.text)
                                 if e.get("event_type") == "turn_result"), {})
            kicks_by_owner = list(kicks)   # before any resend can add one
            unresolved = bool(store.unresolved(being))
            nxt = c.post("/api/converse", json={**fresh_payload,
                                                "turn_id": str(uuid.uuid4())})
            for _ in range(100):   # the run-id write is handed to a thread
                if run_x12 in store.known_run_ids(being):
                    break
                time.sleep(0.02)
            fake12.runs.rows[run_x12] = types.SimpleNamespace(
                id=run_x12, status="completed", stop_reason="end_turn")
            fake12.runs.texts[run_x12] = ("The whole answer.",)
            report = server._reconciler().reconcile_being(being)
            resend = c.post("/api/converse", json=x12_payload)
            resend_result = next((e for e in sse_events_from_text(resend.text)
                                  if e.get("event_type") == "turn_result"), {})
    check("X12 an error after the run's own stop reason frees the being at once "
          "and its owner wakes recovery", first_result.get("status") == "uncertain"
          and not unresolved and kicks_by_owner == [being] and nxt.status_code == 200
          and fake12.create_calls == 2,
          f"result={first_result.get('status')} unresolved={unresolved} "
          f"kicks_by_owner={kicks_by_owner} next={nxt.status_code} "
          f"posts={fake12.create_calls}")
    check("X12b the same turn id then returns the recovered answer, with no POST",
          report.resolved == {"completed": 1} and resend.status_code == 200
          and resend_result.get("status") == "completed"
          and resend_result.get("canonical_final_text") == "The whole answer."
          and fake12.create_calls == 2,
          f"report={report} result={resend_result} posts={fake12.create_calls}")

    # X15 — a Hands receipt left behind by a proxy that died mid-run (the
    # producers' receipts share the converse door's store and being key)
    # refuses a fresh Lounge UUID too, with nothing sent.
    fake15 = FakeLetta([FakeStream([assistant("never sent", "x15")], post=tail_events())])
    kicks.clear()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store_path = tmp / "state" / "turns.sqlite3"
        store = TurnStore(store_path, stale_after_s=900)
        hands = turn_store_mod.ProducerReceipt(
            store, being, kind="hands", conversation_target="conv-SYNTHETIC-HANDS",
            dispatch_text="a synthetic hands task")
        hands.dispatched()
        hands.note_run_id("run-SYNTHETIC-X15")   # ...and then its process died
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake15, CountingLease()):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            st.enter_context(mock.patch.object(server.oc, "turn_lease",
                                               turn_lease.turn_lease))
            st.enter_context(mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            st.enter_context(mock.patch.object(server, "_kick_reconcile", kicks.append,
                                               create=True))
            x15 = TestClient(server.app).post("/api/converse", json={
                **fresh_payload, "turn_id": str(uuid.uuid4())})
    # X16-X18 — the startup sweep of never-sent claims keys on the claiming
    # process INSTANCE, not its pid: a pid reused by another process, or the
    # same pid after a reboot, is not the claimant; this live process is.
    with tempfile.TemporaryDirectory() as td:
        store = TurnStore(Path(td) / "turns.sqlite3", stale_after_s=900)
        me = os.getpid()
        boot = turn_store_mod._boot_id()
        start = turn_store_mod._start_time(me)
        for tid in ("t-reused-pid", "t-after-reboot", "t-live-owner"):
            store.claim(being, "implicit", tid, "hash-" + tid)
        with sqlite3.connect(Path(td) / "turns.sqlite3") as db:
            db.execute("UPDATE turn_receipts SET owner_pid=?, owner_id=? WHERE turn_id=?",
                       (me, f"{boot}:{me}:{int(start) + 7919}", "t-reused-pid"))
            db.execute("UPDATE turn_receipts SET owner_pid=?, owner_id=? WHERE turn_id=?",
                       (me, f"00000000-0000-4000-8000-000000000000:{me}:{start}",
                        "t-after-reboot"))
        with mock.patch.object(server, "_turn_store", lambda: store):
            dropped = server._drop_orphaned_claims()
        left = {t: store.status(being, "implicit", t) is not None
                for t in ("t-reused-pid", "t-after-reboot", "t-live-owner")}
    check("X16 a never-sent claim whose pid now belongs to another process is dropped "
          "(its turn id is replayable again)", not left["t-reused-pid"],
          f"dropped={dropped} left={left}")
    check("X17 a never-sent claim made under the same pid before a reboot is dropped",
          not left["t-after-reboot"], f"dropped={dropped} left={left}")
    check("X18 a claim made by this live process instance is kept",
          left["t-live-owner"] and dropped == 2, f"dropped={dropped} left={left}")

    check("X15 a Hands receipt left by a dead proxy refuses a fresh Lounge UUID "
          "(409 turn_unresolved, zero POSTs)",
          x15.status_code == 409 and x15.json().get("error") == "turn_unresolved"
          and fake15.create_calls == 0 and kicks == [being],
          f"status={x15.status_code} posts={fake15.create_calls} kicks={kicks}")


def _x_answered(mode, *, sentinel="", same_turn_resend=False):
    """One converse turn whose single POST Letta answers with `mode` before any
    stream event — a REAL letta_client over the scripted socket, the REAL turn
    lease and a real tmp store — then a FRESH turn for the same being. Returns
    what the first turn left behind and what the fresh turn met (and, with
    `same_turn_resend`, what resending the FIRST turn id met in between)."""
    import os
    import turn_lease
    being, agent = "spine-x-answer", "agent-spine-x-answer"
    up = lmu.Upstream(mode, sentinel=sentinel)

    def payload(turn_id, message):
        return {"being": being, "conversation": "primary", "turn_id": turn_id,
                "message": message, "skip_temporal_gap_note": True}

    first_id, fresh_id = str(uuid.uuid4()), str(uuid.uuid4())
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store_path = tmp / "state" / "turns.sqlite3"
        store = TurnStore(store_path, stale_after_s=900)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, up.client(), CountingLease()):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            st.enter_context(mock.patch.object(server.oc, "turn_lease",
                                               turn_lease.turn_lease))
            st.enter_context(mock.patch.object(turn_lease, "LEASES_DIR",
                                               tmp / "leases"))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            st.enter_context(mock.patch.object(server.logger, "disabled", True))
            c = TestClient(server.app)
            before = len(store.unresolved(being))
            first = c.post("/api/converse", json=payload(first_id, "one question"))
            out = {
                "before": before,
                "wire": _w_result(sse_events_from_text(first.text)).get("status"),
                "stored": (store.status(being, "implicit", first_id) or {}).get("state"),
                "unresolved": len(store.unresolved(being)),
                "recoverable": len(store.recoverable(being)),
                "run_ids": set(store.known_run_ids(being)),
                "posts_first": len(up.generation_posts()),
            }
            if same_turn_resend:
                again = c.post("/api/converse",
                               json=payload(first_id, "one question"))
                out["resend_status"] = again.status_code
                out["resend_error"] = (again.json().get("error")
                                       if again.status_code == 409 else None)
                out["resend_text"] = again.text
                out["posts_after_resend"] = len(up.generation_posts())
            fresh = c.post("/api/converse", json=payload(fresh_id, "a new question"))
            out["fresh_status"] = fresh.status_code
            out["fresh_error"] = (fresh.json().get("error")
                                  if fresh.status_code == 409 else None)
            out["posts_after_fresh"] = len(up.generation_posts())
            out["text"] = first.text + fresh.text
    return out


def _x_shown(result: dict) -> dict:
    return {k: v for k, v in result.items() if k != "text"}


def case_x_refusals():
    # X19-X21 — OCT-02 review ruling H1: an HTTP answer that arrives BEFORE any
    # stream event. A 4xx (other than 408/429) is Letta declining the request
    # itself: no run of ours exists, so the turn is failed and settled and the
    # being stays admitted. A 5xx, 408 or 429 proves nothing about a run: the
    # turn stays uncertain with its receipt open (reconciled, never resent).
    refusals = {code: _x_answered(mode) for code, mode in (
        ("400", lmu.HTTP_400), ("404", lmu.HTTP_404), ("409", lmu.HTTP_409),
        ("422", lmu.HTTP_422))}
    bad = {code: _x_shown(r) for code, r in refusals.items()
           if not (r["wire"] == "failed" and r["stored"] == "failed"
                   and r["unresolved"] == 0 and r["recoverable"] == 0
                   and r["posts_first"] == 1 and r["fresh_status"] == 200
                   and r["posts_after_fresh"] == 2)}
    check("X19 a 4xx Letta answers before any stream event (400, 404, 409, 422) is "
          "a refusal: failed and settled, and the being stays admitted (the next "
          "fresh turn is sent)", not bad, f"bad={bad}")
    busy = _x_answered(lmu.HTTP_409_BUSY)
    check("X20 Letta's 409-busy shape (another run, not ours, active on the agent) "
          "fails THIS turn only: no run id recorded, the being's unresolved state "
          "unchanged, the other run's id never shown",
          busy["wire"] == "failed" and busy["stored"] == "failed"
          and busy["before"] == busy["unresolved"] == 0
          and busy["run_ids"] == set() and lmu.BUSY_OTHER_RUN not in busy["text"]
          and busy["fresh_status"] == 200 and busy["posts_after_fresh"] == 2,
          f"busy={_x_shown(busy)}")
    still_open = {code: _x_answered(mode) for code, mode in (
        ("500", lmu.SERVER_ERROR), ("408", lmu.HTTP_408), ("429", lmu.HTTP_429))}
    bad = {code: _x_shown(r) for code, r in still_open.items()
           if not (r["wire"] == "uncertain" and r["stored"] == "uncertain"
                   and r["unresolved"] == 1 and r["posts_first"] == 1
                   and r["fresh_status"] == 409
                   and r["fresh_error"] == "turn_unresolved"
                   and r["posts_after_fresh"] == 1)}
    check("X21 a 5xx, 408 or 429 stays uncertain with its receipt open: the next "
          "fresh turn meets 409 turn_unresolved and nothing is resent",
          not bad, f"bad={bad}")
    # X22 — Codex round 2, finding 1: a 200 stream with valid final framing that
    # simply ENDS before the run's stop event (no exception anywhere) is not
    # proof the run ended. The receipt stays open until Letta's record says so.
    premature = {name: _x_answered(mode) for name, mode in (
        ("ping only", lmu.CLEAN_EOF_AFTER_PING),
        ("partial answer", lmu.CLEAN_EOF_PARTIAL))}
    bad = {name: _x_shown(r) for name, r in premature.items()
           if not (r["wire"] == "uncertain" and r["stored"] == "uncertain"
                   and r["unresolved"] == 1 and r["posts_first"] == 1
                   and r["fresh_status"] == 409
                   and r["fresh_error"] == "turn_unresolved"
                   and r["posts_after_fresh"] == 1)}
    check("X22 a 200 stream that ends cleanly before the run's stop event (after a "
          "ping, or a partial answer) proves nothing: the receipt stays open and "
          "the next fresh turn meets turn_unresolved", not bad, f"bad={bad}")


@contextlib.contextmanager
def _x_world(being, agent, fake):
    """The X harness for a scripted FakeLetta: the REAL turn lease, a real tmp
    store, the owner's reconciler kicks captured. Yields (client, store, kicks)."""
    import os
    import turn_lease
    kicks: list = []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store_path = tmp / "state" / "turns.sqlite3"
        store = TurnStore(store_path, stale_after_s=900)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, CountingLease()):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            st.enter_context(mock.patch.object(server.oc, "turn_lease",
                                               turn_lease.turn_lease))
            st.enter_context(mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            st.enter_context(mock.patch.object(server, "_kick_reconcile", kicks.append,
                                               create=True))
            st.enter_context(mock.patch.object(server.being_config, "agent_id_for",
                                               lambda b: agent))
            st.enter_context(mock.patch.object(server.logger, "disabled", True))
            yield TestClient(server.app), store, kicks


def case_x_error_events():
    # X24 — OCT-02 post-landing, finding 1 (Codex): a run's failure conveyed as
    # stream EVENTS — Letta's error_message (the SDK yields it rather than
    # raising) and a stop reason of `error` — after an interim sentence the run
    # had already persisted, so the production read-back would verify it. That
    # sentence is not the answer: the turn must never be completed, and the
    # same turn id must never replay it.
    import time
    being, agent = "spine-x-error", "agent-spine-x-error"
    run_id = "run-SYNTHETIC-X24"
    sentinel = "X24-ERROR-TEXT-SENTINEL"
    interim = "Let me check that for you."
    payload = {"being": being, "conversation": "primary",
               "turn_id": str(uuid.uuid4()),
               "message": "a question whose run then fails",
               "skip_temporal_gap_note": True}
    fake = FakeLetta([FakeStream([
        ev(message_type="ping", id="p", run_id=run_id),
        ev(message_type="assistant_message", content=interim, id="x24-a",
           run_id=run_id),
        ev(message_type="error_message", error_type="llm_error", message=sentinel,
           detail=sentinel, run_id=run_id, id=None),
        ev(message_type="stop_reason", stop_reason="error", id=None)])])
    fake.runs = FakeRuns()
    with _x_world(being, agent, fake) as (c, store, kicks):
        first = c.post("/api/converse", json=payload)
        events = sse_events_from_text(first.text)
        first_result = next((e for e in events
                             if e.get("event_type") == "turn_result"), {})
        kicks_by_owner = list(kicks)
        stored = (store.status(being, "implicit", payload["turn_id"]) or {}).get("state")
        unresolved = len(store.unresolved(being))
        recoverable = len(store.recoverable(being))
        resend = c.post("/api/converse", json=payload)
        for _ in range(100):   # the run-id write is handed to a thread
            if run_id in store.known_run_ids(being):
                break
            time.sleep(0.02)
        fake.runs.rows[run_id] = types.SimpleNamespace(
            id=run_id, status="failed", stop_reason="error")
        fake.runs.texts[run_id] = (interim,)
        report = server._reconciler().reconcile_being(being)
        after = c.post("/api/converse", json=payload)
    check("X24 Codex's converse shape - interim text, an error_message event, a "
          "stop of `error` - is never completed: the turn is uncertain and settled "
          "for recovery, its owner wakes the reconciler, the wire carries the safe "
          "error and never the upstream text",
          first_result.get("status") == "uncertain" and stored == "uncertain"
          and unresolved == 0 and recoverable == 1 and kicks_by_owner == [being]
          and any(e.get("event_type") == "error" for e in events)
          and sentinel not in first.text and fake.create_calls == 1,
          f"result={first_result.get('status')} stored={stored} "
          f"unresolved={unresolved} recoverable={recoverable} "
          f"kicks={kicks_by_owner} posts={fake.create_calls}")
    check("X24b meanwhile the same turn id is not replayed: 409 turn_uncertain, "
          "no POST, the interim sentence never returned as the answer",
          resend.status_code == 409
          and (resend.json() if resend.status_code == 409 else {}).get("error")
          == "turn_uncertain"
          and interim not in resend.text and fake.create_calls == 1,
          f"status={resend.status_code} body={resend.text[:160]!r}")
    check("X24c once Letta's record says the run failed, the reconciler settles the "
          "turn failed (before reading any text) and the same turn id says so - "
          "still no replay, no POST",
          report.resolved == {"failed": 1} and after.status_code == 409
          and (after.json() if after.status_code == 409 else {}).get("error")
          == "turn_failed"
          and interim not in after.text and fake.create_calls == 1,
          f"report={report} status={after.status_code} posts={fake.create_calls}")

    variants = {
        "error event, then end_turn": [
            ev(message_type="assistant_message", content=interim, id="v-a"),
            ev(message_type="error_message", error_type="llm_error",
               message=sentinel, run_id=run_id, id=None),
            ev(message_type="stop_reason", stop_reason="end_turn", id=None)],
        "a cancelled stop": [
            ev(message_type="assistant_message", content=interim, id="v-a"),
            ev(message_type="stop_reason", stop_reason="cancelled", id=None)],
        "a max_tokens_exceeded stop": [
            ev(message_type="assistant_message", content=interim, id="v-a"),
            ev(message_type="stop_reason", stop_reason="max_tokens_exceeded",
               id=None)],
    }
    got = {}
    for name, stream in variants.items():
        vfake = FakeLetta([FakeStream(stream)])
        with _x_world(being, agent, vfake) as (c, store, kicks):
            turn = {**payload, "turn_id": str(uuid.uuid4())}
            r = c.post("/api/converse", json=turn)
            result = next((e for e in sse_events_from_text(r.text)
                           if e.get("event_type") == "turn_result"), {})
            got[name] = (result.get("status"), (store.status(
                being, "implicit", turn["turn_id"]) or {}).get("state"))
    check("X24d an error event alone (even before an end_turn stop), or a stop Letta "
          "records as a failed or cancelled run, never completes a turn that has "
          "text", all(v == ("uncertain", "uncertain") for v in got.values()),
          f"got={got}")
    import turn_store as _ts
    check("X24e the silent-turn stop reasons are Letta completed-run stops (a silent "
          "turn is never a failed or cancelled run)",
          server.SILENT_TURN_STOP_REASONS <= _ts.LETTA_COMPLETED_STOP_REASONS)

    # X25 — the same through the REAL letta_client over the scripted socket, with
    # the production read-back finding the interim sentence persisted.
    real = {name: _x_answered(mode, sentinel=sentinel, same_turn_resend=True)
            for name, mode in (("error event", lmu.ERROR_EVENT_AFTER_TEXT),
                               ("cancelled stop", lmu.CANCELLED_STOP_AFTER_TEXT))}
    bad = {name: _x_shown(r) for name, r in real.items()
           if not (r["wire"] == "uncertain" and r["stored"] == "uncertain"
                   and r["unresolved"] == 0 and r["recoverable"] == 1
                   and r["run_ids"] == {lmu.ERROR_RUN} and r["posts_first"] == 1
                   and r["resend_status"] == 409
                   and r["resend_error"] == "turn_uncertain"
                   and lmu.INTERIM_REPLY not in r["resend_text"]
                   and r["posts_after_resend"] == 1
                   and sentinel not in r["text"]
                   and r["fresh_status"] == 200 and r["posts_after_fresh"] == 2)}
    check("X25 through the real SDK: an error_message event + `error` stop, or a "
          "`cancelled` stop, after interim text the read-back verifies is uncertain "
          "(settled for recovery), the same turn id meets turn_uncertain with no "
          "replay, and the being stays admitted for a fresh turn",
          not bad, f"bad={bad}")

    # X26 — Codex's confirming pass: converse kept only the LAST stop's value,
    # so a failing or unknown stop followed by a completed one completed the
    # turn and a same-turn resend replayed the interim text. Every stop must be
    # a completed-run stop on this door too (the producers' rule); a sequence
    # of completed-run stops still completes and replays its verified answer.
    def stops_turn(*reasons):
        sfake = FakeLetta([FakeStream(
            [ev(message_type="assistant_message", content=interim, id="s-a",
                run_id=run_id)]
            + [ev(message_type="stop_reason", stop_reason=r, id=None)
               for r in reasons])])
        with _x_world(being, agent, sfake) as (c, store, kicks):
            turn = {**payload, "turn_id": str(uuid.uuid4())}
            r = c.post("/api/converse", json=turn)
            result = next((e for e in sse_events_from_text(r.text)
                           if e.get("event_type") == "turn_result"), {})
            stored = (store.status(being, "implicit", turn["turn_id"]) or {}).get("state")
            again = c.post("/api/converse", json=turn)
        return {"wire": result.get("status"), "stored": stored,
                "resend": again.status_code,
                "resend_error": (again.json().get("error")
                                 if again.status_code == 409 else None),
                "replayed": interim in again.text, "posts": sfake.create_calls}
    conflicting = {name: stops_turn(*reasons) for name, reasons in (
        ("error, then end_turn", ("error", "end_turn")),
        ("end_turn, then error", ("end_turn", "error")),
        ("an unknown value, then end_turn", ("a-future-stop-reason", "end_turn")),
        ("cancelled, then max_steps", ("cancelled", "max_steps")))}
    bad = {name: g for name, g in conflicting.items()
           if not (g["wire"] == "uncertain" and g["stored"] == "uncertain"
                   and g["resend"] == 409 and g["resend_error"] == "turn_uncertain"
                   and not g["replayed"] and g["posts"] == 1)}
    check("X26 conflicting stops - a failing or unknown stop before OR after a "
          "completed one - never complete the turn: uncertain, and the same turn id "
          "meets turn_uncertain with no replay and no POST", not bad, f"bad={bad}")
    agreeing = {name: stops_turn(*reasons) for name, reasons in (
        ("end_turn twice", ("end_turn", "end_turn")),
        ("max_steps, then end_turn", ("max_steps", "end_turn")),
        ("tool_rule, then requires_approval", ("tool_rule", "requires_approval")))}
    bad = {name: g for name, g in agreeing.items()
           if not (g["wire"] == "completed" and g["stored"] == "completed"
                   and g["resend"] == 200 and g["replayed"] and g["posts"] == 1)}
    check("X26b control: a sequence of completed-run stops still completes, and the "
          "same turn id replays the verified answer with no POST", not bad,
          f"bad={bad}")
    real = _x_answered(lmu.CONFLICTING_STOPS_AFTER_TEXT, same_turn_resend=True)
    check("X26c through the real SDK (Codex's reproduction): `error` then `end_turn` "
          "after interim text the read-back verifies is uncertain, and the same "
          "turn id meets turn_uncertain with no replay and no POST",
          real["wire"] == "uncertain" and real["stored"] == "uncertain"
          and real["posts_first"] == 1 and real["resend_status"] == 409
          and real["resend_error"] == "turn_uncertain"
          and lmu.INTERIM_REPLY not in real["resend_text"]
          and real["posts_after_resend"] == 1, f"real={_x_shown(real)}")


def case_x_profile_model():
    # X23 — Grok G6: POST /api/profiles/model re-pins a live profile thread. It
    # took only the in-process lock, so after a crash it wrote the thread on top
    # of a run that may still be going. Now it takes the non-blocking turn lease.
    import os
    import turn_lease
    being, agent = "spine-x-profile", "agent-spine-x-profile"
    updates: list = []
    manifest_writes: list = []

    class _Conversations:
        def update(self, conversation_id=None, model=None):
            updates.append(model)

    fake = types.SimpleNamespace(conversations=_Conversations())
    payload = {"being": being, "label": "Study", "model": "synthetic/new-model"}
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store_path = tmp / "state" / "turns.sqlite3"
        store = TurnStore(store_path, stale_after_s=900)
        store.claim(being, "implicit", "t-crashed", "hash-crashed")
        store.mark_dispatched(being, "implicit", "t-crashed", owner_pid=_dead_pid())
        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (server, "client", fake),
                    (server, "_model_allowlist",
                     lambda: {"synthetic/old-model", "synthetic/new-model"}),
                    (server, "_archived_agent_ids", lambda: set()),
                    (server.being_config, "agent_id_for", lambda b: agent),
                    (server.being_config, "conversation_profiles",
                     lambda b: [{"label": "Study", "model": "synthetic/old-model"}]),
                    (server.being_config, "conversation_id_for",
                     lambda b, label: "conv-SYNTHETIC-study"),
                    (server.being_config, "update_profile_fields",
                     lambda b, label, **kw: manifest_writes.append(kw)),
                    (server.oc, "turn_lease", turn_lease.turn_lease),
                    (turn_lease, "LEASES_DIR", tmp / "leases")):
                st.enter_context(mock.patch.object(target, name, value))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            c = TestClient(server.app, raise_server_exceptions=False)
            refused = c.post("/api/profiles/model", json=payload)
            refused_writes = (len(updates), len(manifest_writes))
            store.finish(being, "implicit", "t-crashed", state="completed",
                         safe_status="completed")
            control = c.post("/api/profiles/model", json=payload)
            # Stream L (2026-10-11): the one-local-model rule on this route too.
            asked: list = []
            words = ("someone-else's day is running on another local model "
                     "(openai-proxy/synthetic); only one local model runs at a "
                     "time. Stop that day from the Orchestra, or wait for it "
                     "to finish.")

            def _gate(b, m):
                asked.append((b, m))
                return words

            before = (len(updates), len(manifest_writes))
            with mock.patch.object(server, "_model_switch_refusal", _gate):
                held = c.post("/api/profiles/model", json=payload)
                held_writes = (len(updates) - before[0],
                               len(manifest_writes) - before[1])
                same = c.post("/api/profiles/model", json={
                    **payload, "model": "synthetic/old-model"})
    check("X23b a profile model switch the one-local-model rule holds is "
          "refused 409 with the rule's plain reason, asked for this being and "
          "this model, before any re-pin or manifest write; choosing the model "
          "the profile already has is not asked",
          held.status_code == 409
          and held.json().get("detail") == words.rstrip(".")
          and held_writes == (0, 0)
          and asked == [(being, "synthetic/new-model")]
          and same.status_code == 200 and same.json().get("switched") is False
          and not server._get_lock(agent).locked(),
          f"held={held.status_code} {held.text[:160]} writes={held_writes} "
          f"asked={asked} same={same.status_code} {same.text[:80]}")
    check("X23 a profile model switch while a turn is unresolved is refused (409) "
          "with no live re-pin and no manifest write; once settled it switches",
          refused.status_code == 409 and refused_writes == (0, 0)
          and control.status_code == 200 and updates == ["synthetic/new-model"],
          f"refused={refused.status_code} writes={refused_writes} "
          f"control={control.status_code} updates={updates}")


def case_x_profile_enter():
    # X27-X29 — P2-S4: POST /api/profiles/enter creates a profile's thread on first
    # entry. It took only the in-process lock, so a Session / day / Hands turn
    # (another process) or an unresolved turn after a crash did not hold it
    # off. Now it takes the non-blocking turn lease like its sibling
    # /api/profiles/model, and refuses with the SAME 409 bodies.
    import os
    import turn_lease
    being, agent = "spine-x-enter", "agent-spine-x-enter"
    creates: list = []
    manifest_writes: list = []
    repins: list = []

    class _Conversations:
        def create(self, **kw):
            creates.append(sorted(kw))
            return types.SimpleNamespace(id=f"conv-SYNTHETIC-{len(creates)}")

        def update(self, conversation_id=None, model=None):
            repins.append(model)

    fake = types.SimpleNamespace(conversations=_Conversations())
    enter = {"being": being, "label": "Study"}
    switch = {"being": being, "label": "Study", "model": "synthetic/new-model"}
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store_path = tmp / "state" / "turns.sqlite3"
        store = TurnStore(store_path, stale_after_s=900)
        store.claim(being, "implicit", "t-crashed", "hash-crashed")
        store.mark_dispatched(being, "implicit", "t-crashed", owner_pid=_dead_pid())
        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (server, "client", fake),
                    (server, "_model_allowlist",
                     lambda: {"synthetic/old-model", "synthetic/new-model"}),
                    (server, "_archived_agent_ids", lambda: set()),
                    (server, "_shared_images_load", lambda b: []),
                    (server, "_profile_conversation_key", lambda b, label: "k"),
                    (server.conversation_history, "list_visible_messages",
                     lambda *a, **k: []),
                    (server.being_config, "agent_id_for", lambda b: agent),
                    (server.being_config, "conversation_profiles",
                     lambda b: [{"label": "Study", "model": "synthetic/old-model"}]),
                    # an UNSEEDED profile: /enter would create its thread, and
                    # /model takes its manifest-only path — both write.
                    (server.being_config, "conversation_id_for",
                     lambda b, label: None),
                    # no earlier create left an unknown outcome for this label
                    (server.being_config, "conversation_create_unsure",
                     lambda b, label: False),
                    (server.being_config, "mark_conversation_create_unsure",
                     lambda b, label: None),
                    (server.being_config, "set_conversation_id",
                     lambda b, label, cid: manifest_writes.append("enter")),
                    (server.being_config, "update_profile_fields",
                     lambda b, label, **kw: manifest_writes.append("model")),
                    (server.oc, "turn_lease", turn_lease.turn_lease),
                    (turn_lease, "LEASES_DIR", tmp / "leases")):
                st.enter_context(mock.patch.object(target, name, value))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            c = TestClient(server.app, raise_server_exceptions=False)
            # 1. an unresolved turn (its owner died mid-run)
            enter_unresolved = c.post("/api/profiles/enter", json=enter)
            model_unresolved = c.post("/api/profiles/model", json=switch)
            writes_unresolved = (len(creates), list(manifest_writes))
            store.finish(being, "implicit", "t-crashed", state="completed",
                         safe_status="completed")
            # 2. the lease held by another surface (a Session, a day, Hands)
            with turn_lease.turn_lease(being, "session"):
                enter_busy = c.post("/api/profiles/enter", json=enter)
                model_busy = c.post("/api/profiles/model", json=switch)
                writes_busy = (len(creates), list(manifest_writes))
            # 3. free: it enters
            control = c.post("/api/profiles/enter", json=enter)
    check("X27 profile entry while a turn is unresolved is refused 409 with NO "
          "thread created and NO manifest write — the SAME body /profiles/model "
          "answers",
          enter_unresolved.status_code == 409 and model_unresolved.status_code == 409
          and enter_unresolved.json() == model_unresolved.json()
          and writes_unresolved == (0, []),
          f"enter={enter_unresolved.status_code} {enter_unresolved.text[:120]} "
          f"model={model_unresolved.status_code} {model_unresolved.text[:120]} "
          f"writes={writes_unresolved}")
    check("X28 profile entry while another surface holds the turn lease is "
          "refused 409 (the sibling's busy body), nothing created",
          enter_busy.status_code == 409 and model_busy.status_code == 409
          and enter_busy.json() == model_busy.json()
          and writes_busy == (0, []),
          f"enter={enter_busy.status_code} {enter_busy.text[:120]} "
          f"model={model_busy.status_code} {model_busy.text[:120]} "
          f"writes={writes_busy}")
    check("X29 once free, profile entry creates the thread and records it (200)",
          control.status_code == 200 and control.json().get("created") is True
          and len(creates) == 1 and manifest_writes == ["enter"],
          f"control={control.status_code} {control.text[:120]} "
          f"creates={creates} writes={manifest_writes}")


def case_x_profile_enter_cancel():
    # X30-X31 — P2-S4 fix round 1 (Codex M1, the export's shape): a profile
    # entry whose request is cancelled while it is CREATING the thread (a
    # shutdown, a deadline) must keep the turn lease until the create and its
    # manifest record have finished — never release it early, never leave a
    # created thread unrecorded.
    import os
    import threading
    import turn_lease
    being, agent = "spine-x-enter-cancel", "agent-spine-x-enter-cancel"
    gate, creating = threading.Event(), threading.Event()
    creates: list = []
    manifest_writes: list = []

    class _Conversations:
        def create(self, **kw):
            creating.set()
            gate.wait(15)                       # Letta is "still creating"
            creates.append(sorted(kw))
            return types.SimpleNamespace(id="conv-SYNTHETIC-cancel")

        def delete(self, *a, **k):
            pass

    fake = types.SimpleNamespace(conversations=_Conversations())

    async def scenario() -> dict:
        out: dict = {}
        task = asyncio.create_task(server.enter_profile(
            server.ProfileEnterRequest(being=being, label="Study")))
        for _ in range(500):
            if creating.is_set():
                break
            await asyncio.sleep(0.01)
        out["creating"] = creating.is_set()
        task.cancel()
        try:
            await task
            out["cancelled"] = False
        except asyncio.CancelledError:
            out["cancelled"] = True
        await asyncio.sleep(0.05)
        out["lease_held"] = turn_lease.lease_busy(being)
        try:
            with turn_lease.turn_lease(being, "lounge"):
                out["second_acquired"] = True
        except turn_lease.LeaseBusy:
            out["second_acquired"] = False
        gate.set()                              # the create finishes
        for _ in range(500):
            if manifest_writes and not turn_lease.lease_busy(being):
                break
            await asyncio.sleep(0.01)
        out["recorded"] = list(manifest_writes)
        out["released"] = not turn_lease.lease_busy(being)
        return out

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (server, "client", fake),
                    (server, "_archived_agent_ids", lambda: set()),
                    (server, "_shared_images_load", lambda b: []),
                    (server, "_profile_conversation_key", lambda b, label: "k"),
                    (server.conversation_history, "list_visible_messages",
                     lambda *a, **k: []),
                    (server.being_config, "agent_id_for", lambda b: agent),
                    (server.being_config, "conversation_profiles",
                     lambda b: [{"label": "Study", "model": "synthetic/m"}]),
                    (server.being_config, "conversation_id_for",
                     lambda b, label: None),
                    (server.being_config, "conversation_create_unsure",
                     lambda b, label: False),
                    (server.being_config, "mark_conversation_create_unsure",
                     lambda b, label: None),
                    (server.being_config, "set_conversation_id",
                     lambda b, label, cid: manifest_writes.append("enter")),
                    (server.oc, "turn_lease", turn_lease.turn_lease),
                    (turn_lease, "LEASES_DIR", tmp / "leases")):
                st.enter_context(mock.patch.object(target, name, value))
            st.enter_context(mock.patch.dict(os.environ, {
                "HEARTH_TURN_STORE": str(tmp / "state" / "turns.sqlite3")}))
            try:
                out = asyncio.run(scenario())
            finally:
                gate.set()
    check("X30 a profile entry cancelled while it is creating the thread keeps "
          "the turn lease — a second acquisition is refused — until the create "
          "has finished",
          out.get("creating") and out.get("cancelled")
          and out.get("lease_held") is True and out.get("second_acquired") is False,
          f"out={out}")
    check("X31 the thread it created is still recorded in the manifest (no "
          "orphan), and only then is the lease let go",
          out.get("recorded") == ["enter"] and out.get("released") is True
          and len(creates) == 1, f"out={out} creates={creates}")


# ── Z: P2-O5 — the operator's fast 409 on session and Hands start ──────────
def case_z():
    """/api/session/start and /api/hands/start answer the converse door's own
    turn_unresolved 409 — before any spawn or launch — when the being has a
    turn left unresolved by a crash; the lease seam stays the safety. Through
    the REAL turn lease and a real tmp turn store."""
    import os
    import turn_lease
    being, agent = "spine-z-o5", "agent-spine-z-o5"
    spawns: list = []
    launches: list = []
    kicks: list = []
    fake = FakeLetta([FakeStream([assistant("z reply", mid="z1")],
                                 post=tail_events())])

    async def _launch(being, direction="", label=""):
        launches.append(being)
        return {"ok": True, "run_id": "run-z", "being": being, "status": "running"}

    def _locked_start(name, spawn, fields):
        spawns.append(name)                  # stands in for the runner spawn
        return types.SimpleNamespace(pid=4242)

    session = {"being": being, "opening_prompt": "hello",
               "schedule": [{"model": "ollama/qwen3:32b", "turns": 1}]}
    hands = {"being": being}
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        home = tmp / "beings" / being
        (home / "Memory").mkdir(parents=True)
        store_path = tmp / "state" / "turns.sqlite3"
        store = TurnStore(store_path, stale_after_s=900)
        store.claim(being, "implicit", "t-crashed", "hash-crashed")
        store.mark_dispatched(being, "implicit", "t-crashed", owner_pid=_dead_pid())
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, CountingLease()):
                st.enter_context(p)
            for target, name, value in (
                    (server, "_turn_store", lambda: store),
                    (server.oc, "turn_lease", turn_lease.turn_lease),
                    (server.oc, "lease_busy", turn_lease.lease_busy),  # real probe
                    (turn_lease, "LEASES_DIR", tmp / "leases"),
                    (server, "_kick_reconcile", kicks.append),
                    (server.being_config, "agent_id_for", lambda b: agent),
                    (server.being_config, "resolve_within",
                     lambda b, *parts: home.joinpath(*parts)),
                    (server.being_config, "load",
                     lambda b: {"status": "active", "agent_id": agent}),
                    (server.being_config, "capability",
                     lambda b, cap, default=False: True),
                    (server, "_runner_running_for", lambda b: False),
                    (server, "_locked_session_start", _locked_start),
                    (server, "_session_schedule_hold", lambda *a, **k: None),
                    (server, "_launch_hands", _launch)):
                st.enter_context(mock.patch.object(target, name, value))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            c = TestClient(server.app, raise_server_exceptions=False)
            # The converse door's own answer, in the same world (the wording pin).
            conv = c.post("/api/converse", json={
                "being": being, "message": "hi", "skip_temporal_gap_note": True})
            s_refused = c.post("/api/session/start", json=session)
            h_refused = c.post("/api/hands/start", json=hands)
            refused_effects = (list(spawns), list(launches))
            refused_kicks = list(kicks)
            # A LIVE owner's lease (its in-flight receipt is not a crash): the
            # pre-check must not call that "recovering". (allow_unresolved lets
            # the harness hold the lease while the receipt is still open.)
            with turn_lease.turn_lease(being, "lounge", allow_unresolved=True):
                s_live = c.post("/api/session/start", json=session)
                h_live = c.post("/api/hands/start", json=hands)
            launches.clear()
            store.finish(being, "implicit", "t-crashed", state="completed",
                         safe_status="completed")
            s_ok = c.post("/api/session/start", json=session)
            h_ok = c.post("/api/hands/start", json=hands)
            # Kimi Q1: a first model that is provably not running starts nothing.
            with mock.patch.object(server.local_body, "not_serving",
                                   lambda h, **_k: h == "openai-proxy/synthetic-local"), \
                    mock.patch.object(server, "_provider_confirms_local",
                                      lambda h: True):
                s_down = c.post("/api/session/start", json={
                    **session, "schedule": [
                        {"model": "openai-proxy/synthetic-local", "turns": 1}]})
            with mock.patch.object(server.local_body, "not_serving",
                                    lambda h, **_k: False), \
                    mock.patch.object(server.local_body, "still_loading",
                                      lambda h, **_k: h == "openai-proxy/synthetic-local"), \
                    mock.patch.object(server, "_provider_confirms_local",
                                      lambda h: True):
                s_load = c.post("/api/session/start", json={
                    **session, "schedule": [
                        {"model": "openai-proxy/synthetic-local", "turns": 1}]})
            held_sentence = ("other-home's Session is running on another "
                             "local model (openai-proxy/qwen3.5-27b); only one "
                             "local model runs at a time. Stop that Session "
                             "on the Sessions page.")
            with mock.patch.object(server.local_body, "not_serving",
                                   lambda h, **_k: True), \
                    mock.patch.object(server.local_body, "still_loading",
                                      lambda h, **_k: True), \
                    mock.patch.object(server, "_provider_confirms_local",
                                      lambda h: True), \
                    mock.patch.object(server, "_session_schedule_hold",
                                      lambda *a, **k: held_sentence):
                s_held_first = c.post("/api/session/start", json={
                    **session, "schedule": [
                        {"model": "openai-proxy/synthetic-local", "turns": 1}]})
            spawns_after_down = list(spawns)

    def _body(r):
        try:
            return r.json()
        except ValueError:
            return {}
    conv_msg = _body(conv).get("message")
    check("Z1 the converse door refuses the unresolved being 409 turn_unresolved "
          "(the wording the other doors must match)",
          conv.status_code == 409 and _body(conv).get("error") == "turn_unresolved"
          and isinstance(conv_msg, str) and conv_msg,
          f"status={conv.status_code} body={conv.text[:160]}")
    for label, r in (("session/start", s_refused), ("hands/start", h_refused)):
        b = _body(r)
        check(f"Z2 /api/{label} with an unresolved turn -> the fast 409 "
              "turn_unresolved, in the converse door's own words",
              r.status_code == 409 and b.get("error") == "turn_unresolved"
              and b.get("status") == "turn_unresolved"
              and b.get("message") == conv_msg,
              f"status={r.status_code} body={r.text[:200]}")
    check("Z3 nothing was spawned or launched for the refusals, and each woke the "
          "reconciler",
          refused_effects == ([], []) and refused_kicks.count(being) >= 3,
          f"effects={refused_effects} kicks={refused_kicks}")
    check("Z4 a LIVE turn's held lease is busy, never 'recovering': session/start "
          "keeps its being_busy 409 and hands/start is not answered turn_unresolved",
          s_live.status_code == 409 and _body(s_live).get("error") == "being_busy"
          and _body(h_live).get("error") != "turn_unresolved",
          f"session={s_live.status_code} {s_live.text[:120]} "
          f"hands={h_live.status_code} {h_live.text[:120]}")
    check("Z5 once the turn is settled both start (session spawned once, Hands "
          "launched once)",
          s_ok.status_code == 200 and h_ok.status_code == 200
          and spawns == [being] and launches == [being],
          f"session={s_ok.status_code} hands={h_ok.status_code} "
          f"spawns={spawns} launches={launches}")
    check("Z6 /api/session/start whose first model is a local server that is "
          "not running -> 409 model_not_running with the plain sentence, and "
          "no runner spawned",
          s_down.status_code == 409
          and _body(s_down).get("error") == "model_not_running"
          and "is not running, so the Session was not started"
          in (_body(s_down).get("message") or "")
          and spawns_after_down == [being],
          f"status={s_down.status_code} body={s_down.text[:200]} "
          f"spawns={spawns_after_down}")
    check("Z6b /api/session/start whose first model is still loading -> 409 "
          "model_loading, and no runner spawned",
          s_load.status_code == 409
          and _body(s_load).get("error") == "model_loading"
          and "still loading" in (_body(s_load).get("message") or "")
          and "start the Session again" in (_body(s_load).get("message") or "")
          and spawns_after_down == [being],
          f"status={s_load.status_code} body={s_load.text[:200]} "
          f"spawns={spawns_after_down}")
    check("Z6c a Session whose first model is down is refused by name when "
          "another being already holds a different local model, before the "
          "not-running sentence",
          s_held_first.status_code == 409
          and _body(s_held_first).get("error") == "local_model_held"
          and _body(s_held_first).get("message") == held_sentence
          and "Start it on the Helm" not in (_body(s_held_first).get("message") or "")
          and spawns_after_down == [being],
          f"status={s_held_first.status_code} body={s_held_first.text[:240]} "
          f"spawns={spawns_after_down}")


# ── HP: O2-09 — the history view's first page is one bounded read ───────────
def case_history_first_page():
    from datetime import datetime, timedelta, timezone
    being, agent = "spine-hp", "agent-spine-hp"
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def _conversation(turns: int, tool_rows: int = 1) -> list:
        """`turns` exchanges; each is a user row, `tool_rows` hidden rows and
        an assistant row, one second apart."""
        rows, n = [], 0
        for i in range(turns):
            for kind, text in ([("user_message", f"u{i}")]
                               + [("reasoning_message", "hidden")] * tool_rows
                               + [("assistant_message", f"a{i}")]):
                n += 1
                rows.append(ev(id=f"hp-{n}", message_type=kind, content=text,
                               date=t0 + timedelta(seconds=n)))
        return rows

    def _get(rows, **params):
        fake = FakeLetta([FakeStream([assistant()])])
        fake.persisted_list = lambda: rows
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, CountingLease()):
                st.enter_context(p)
            st.enter_context(mock.patch.object(
                server, "_shared_images_load", lambda b: []))
            r = TestClient(server.app).get(
                "/api/history", params={"being": being, **params})
        return r, fake.list_calls

    def _texts(r):
        return [m["content"] for m in r.json()]

    def _whole(rows, limit, before=None):
        """The whole conversation's transcript rows at or before `before`
        (a row that shares the cursor is kept), the last `limit` of them."""
        keep = [r.content for r in rows
                if r.message_type in ("user_message", "assistant_message")
                and (before is None or r.date <= before)]
        return keep[-limit:]

    long_rows = _conversation(2000)                       # 6,000 raw rows
    r, calls = _get(long_rows)
    check("HP1 a long conversation's first page is ONE bounded newest-end "
          "request, and it is exactly the page the whole read gave",
          r.status_code == 200 and _texts(r) == _whole(long_rows, 200)
          and len(_texts(r)) == 200
          and calls == [{"order": "desc",
                         "limit": server.HISTORY_FIRST_PAGE_RAW_ROWS}],
          f"status={r.status_code} n={len(_texts(r)) if r.status_code == 200 else '-'} "
          f"calls={calls[:4]} ({len(calls)})")
    oldest = r.json()[0]["created_at"]
    r2, calls2 = _get(long_rows, before=oldest)
    tie = t0
    tied = [
        ev(id="tie-old", message_type="user_message", content="TIED-OLD", date=tie),
        ev(id="tie-new", message_type="assistant_message", content="TIED-NEW", date=tie),
    ]
    for i in range(199):
        tied.append(ev(id=f"tie-later-{i}", message_type="user_message",
                       content=f"later{i}", date=t0 + timedelta(seconds=i + 1)))
    rt, _ = _get(tied)
    first = rt.json() if rt.status_code == 200 else []
    cursor = first[0]["created_at"] if first else ""
    re, _ = _get(tied, before=cursor)
    earlier = _texts(re) if re.status_code == 200 else []
    shaped = server._shape_thread_messages(tied[:2], tie, 200, [], None)
    check("TS-1 Load earlier keeps a row that shares the page cursor's timestamp",
          rt.status_code == 200 and first and first[0]["content"] == "TIED-NEW"
          and "TIED-OLD" not in _texts(rt)
          and "TIED-OLD" in earlier
          and any(m["content"] == "TIED-OLD" for m in shaped),
          f"first={_texts(rt)[:2]} earlier={earlier[:4]} shaped={shaped}")
    before_dt = datetime.fromisoformat(oldest)
    check("HP2 Load earlier (a `before` cursor) is the whole read, and keeps "
          "a row that shares the cursor's timestamp",
          r2.status_code == 200 and _texts(r2) == _whole(long_rows, 200, before_dt)
          and calls2[0] == {"order": "asc", "limit": None}
          and all(c["order"] == "asc" for c in calls2),
          f"status={r2.status_code} calls={calls2[:2]} ({len(calls2)})")
    short_rows = _conversation(30)
    r, calls = _get(short_rows)
    check("HP3 a conversation shorter than a page: the bounded read cannot "
          "fill it, so the whole read answers — every row, as before",
          r.status_code == 200 and _texts(r) == _whole(short_rows, 200)
          and len(_texts(r)) == 60 and calls[0]["order"] == "desc"
          and calls[1]["order"] == "asc",
          f"n={len(_texts(r))} calls={calls[:3]}")
    toolish = _conversation(400, tool_rows=20)            # 8,800 raw; the newest
    r, calls = _get(toolish)                              # 1,000 hold < 200 rows
    check("HP4 a stretch of tool work leaves the bounded read short of a "
          "page: the whole read answers, and the page is still full",
          r.status_code == 200 and _texts(r) == _whole(toolish, 200)
          and len(_texts(r)) == 200 and calls[1]["order"] == "asc",
          f"n={len(_texts(r))} calls={calls[:3]}")
    r, calls = _get(long_rows, limit=1000)
    check("HP5 a page size the bounded read cannot fill (1000) is the whole "
          "read's answer",
          r.status_code == 200 and _texts(r) == _whole(long_rows, 1000)
          and len(_texts(r)) == 1000, f"n={len(_texts(r))}")

    def _tail_boom(*_a, **_k):
        raise RuntimeError("synthetic: the bounded read failed")
    with mock.patch.object(server.conversation_history, "recent_visible_tail",
                           _tail_boom):
        r, calls = _get(long_rows)
    check("HP6 a bounded read that fails is not a new way to fail: the whole "
          "read answers",
          r.status_code == 200 and _texts(r) == _whole(long_rows, 200),
          f"status={r.status_code}")


# ── Q1: a turn for a being whose local model server is not running ──────────
def case_model_not_running():
    import os
    being, agent = "spine-q1", "agent-spine-q1"
    handle = "openai-proxy/synthetic-local"
    turn_id = str(uuid.uuid4())
    fake = FakeLetta([
        FakeStream([assistant("after the model came up", "q1")], post=tail_events()),
        FakeStream([assistant("the record was behind", "q2")], post=tail_events()),
        FakeStream([assistant("the look was switched off", "q3")], post=tail_events()),
        FakeStream([assistant("the desk thread went through", "qd")], post=tail_events()),
    ])
    lease = CountingLease()
    down = {"v": True}
    live = {"v": handle}
    live_reads: list = []

    points_here = {"v": True}

    def _not_serving(h, **_k):
        return bool(down["v"]) and h == handle

    def _live(aid, cid):
        live_reads.append(aid)
        return live["v"]

    def _post(c, tid):
        return c.post("/api/converse", json={
            "being": being, "conversation": "primary", "turn_id": tid,
            "message": "one message", "skip_temporal_gap_note": True})

    def _result(r):
        return next((e for e in sse_events_from_text(r.text)
                     if e.get("event_type") == "turn_result"), {})

    with tempfile.TemporaryDirectory() as td:
        store = TurnStore(Path(td) / "turns.sqlite3", stale_after_s=60)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, fake, lease):
                st.enter_context(p)
            for target, name, value in (
                    (server, "_turn_store", lambda: store),
                    (server.being_config, "load", lambda b: {
                        "schema_version": 1, "runtime": {"model": handle}}),
                    (server.being_config, "conversation_profiles", lambda b: [
                        {"label": "Study", "model": handle},
                        {"label": "Desk", "model": "synthetic/api-model"}]),
                    (server.local_body, "not_serving", _not_serving),
                    (server.conductor, "_local_model_conflict",
                     lambda *a, **k: None),
                    (server, "_provider_confirms_local",
                     lambda h: bool(points_here["v"])),
                    (server, "_turn_model_handle", _live),
                    (server.being_config, "conversation_id_for",
                     lambda b, l: "conv-" + l)):
                st.enter_context(mock.patch.object(target, name, value))
            c = TestClient(server.app)
            refused = _post(c, turn_id)
            after_refusal = (fake.create_calls, lease.enters,
                             server._get_lock(agent).locked(),
                             dict(turn_registry.snapshot()))
            # a profile thread is judged by ITS model, not the being's
            words_study = server._turn_model_down_words(
                being, agent, {"mode": "profile", "label": "Study"}, "conv-x")
            words_desk = server._turn_model_down_words(
                being, agent, {"mode": "profile", "label": "Desk"}, "conv-x")
            # the Steward starts the model on the Helm; the SAME turn is re-sent
            down["v"] = False
            reads_before = len(live_reads)
            retry = _post(c, turn_id)
            up_reads = len(live_reads) - reads_before
            # the port is closed, but the record is behind the live model
            down["v"], live["v"] = True, "synthetic/api-model"
            behind = _post(c, str(uuid.uuid4()))
            # the look switched off
            live["v"] = handle
            with mock.patch.dict(os.environ, {"HEARTH_LOCAL_MODEL_PREFLIGHT": "0"}):
                off = _post(c, str(uuid.uuid4()))
            # a helper that cannot read anything refuses nothing

            def _boom(_b):
                raise OSError("synthetic: the manifest cannot be read")
            with mock.patch.object(server.being_config, "load", _boom):
                unreadable = server._turn_model_down_words(
                    being, agent, {"mode": "implicit"}, None)
            session_words = (server._session_model_down_words(handle),
                             server._session_model_down_words("synthetic/api-model"),
                             server._session_model_down_words(None))
            # the provider for that body is recorded somewhere else: the model
            # may well be serving there, so nothing is refused
            points_here["v"] = False
            fake_before = fake.create_calls
            elsewhere = _post(c, str(uuid.uuid4()))
            elsewhere_sent = fake.create_calls - fake_before
            elsewhere_session = server._session_model_down_words(handle)
            points_here["v"] = True
            down["v"] = True
            live["v"] = handle
            def _profile(label):
                return c.post("/api/converse", json={
                    "being": being, "profile_label": label,
                    "turn_id": str(uuid.uuid4()), "message": "one message",
                    "skip_temporal_gap_note": True})
            study = _profile("Study")
            desk = _profile("Desk")
            conflict = {"other": "other-home", "model": "openai-proxy/other",
                        "how": "session"}
            with mock.patch.object(server.conductor, "_local_model_conflict",
                                   lambda *a, **k: dict(conflict)):
                held_turn = _post(c, str(uuid.uuid4()))
            with mock.patch.object(server.local_body, "not_serving",
                                   lambda h, **_k: False), \
                    mock.patch.object(server.local_body, "still_loading",
                                      lambda h, **_k: h == handle), \
                    mock.patch.object(server.conductor, "_local_model_conflict",
                                      lambda *a, **k: dict(conflict)):
                held_loading = _post(c, str(uuid.uuid4()))
            with mock.patch.object(server.conductor, "_local_model_conflict",
                                   lambda *a, **k: (_ for _ in ()).throw(
                                       OSError("synthetic"))):
                held_blind = _post(c, str(uuid.uuid4()))
        # the real confirmation, against a provider list it is handed
        table = {"synthetic-local": ("synthkey", 8101)}
        good = [{"name": "llamacpp-synthkey",
                 "base_url": "http://host.docker.internal:18101/v1"}]
        away = [{"name": "llamacpp-synthkey", "base_url": "http://192.168.50.7:18101/v1"}]
        confirms = {}
        for label, answer in (("good", good), ("away", away), ("empty", []),
                              ("junk", "not a list"), ("raises", OSError("synthetic"))):
            def _get(path, cast_to=None, answer=answer):
                if isinstance(answer, BaseException):
                    raise answer
                return answer
            with mock.patch.object(server, "client",
                                   types.SimpleNamespace(get=_get)), \
                    mock.patch.object(server.local_body, "roster_table",
                                      lambda path=None: dict(table)):
                confirms[label] = server._provider_confirms_local(handle)
    body = refused.json() if refused.status_code == 409 else {}
    msg = body.get("message") or ""
    check("Q1a a turn whose local model server is not running is refused 409 "
          "model_not_running, naming the being, the model and the remedy, and "
          "carrying the turn id",
          refused.status_code == 409 and body.get("error") == "model_not_running"
          and body.get("status") == "model_not_running"
          and body.get("turn_id") == turn_id
          and msg == (f"{being}'s model (synthetic-local) is not running, so "
                      "nothing was sent. Start it on the Helm, then send your "
                      "message again.")
          and "openai-proxy" not in msg and agent not in refused.text,
          f"status={refused.status_code} body={refused.text[:220]}")
    check("Q1b the refusal sent nothing and holds nothing (no dispatch, no "
          "lease, no lock, no registry entry)",
          after_refusal == (0, 0, False, {}), repr(after_refusal))
    check("Q1c once the model is up the SAME turn_id runs, exactly once, and "
          "a model that is up costs no read of Letta",
          retry.status_code == 200 and _result(retry).get("status") == "completed"
          and _result(retry).get("canonical_final_text") == "after the model came up"
          and up_reads == 0,
          f"status={retry.status_code} result={_result(retry)} reads={up_reads}")
    check("Q1d a record that has fallen behind the live model refuses nothing",
          behind.status_code == 200
          and _result(behind).get("canonical_final_text") == "the record was behind",
          f"status={behind.status_code} {behind.text[:160]}")
    check("Q1e HEARTH_LOCAL_MODEL_PREFLIGHT=0 switches the look off",
          off.status_code == 200
          and _result(off).get("canonical_final_text") == "the look was switched off"
          and fake_before == 3,
          f"status={off.status_code} calls={fake_before}")
    check("Q1f a profile thread is judged by its own model: the one on the "
          "stopped local model is refused, the one on an API model is not",
          isinstance(words_study, str) and "synthetic-local" in words_study
          and words_desk is None
          and study.status_code == 409
          and study.json().get("error") == "model_not_running"
          and desk.status_code == 200,
          f"study={words_study!r} desk={words_desk!r} "
          f"post_study={study.status_code} post_desk={desk.status_code}")
    held_msg = (held_turn.json().get("message") or "") if held_turn.status_code == 409 else ""
    load_msg = (held_loading.json().get("message") or "") if held_loading.status_code == 409 else ""
    blind_msg = (held_blind.json().get("message") or "") if held_blind.status_code == 409 else ""
    _chat_hold = (
        "This model is not running, and another being's Session or day is "
        "using the local model right now. Stop that on the Sessions page or "
        "the Orchestra page first, or wait for it to finish.")
    check("Q1n a turn whose model is down does not name the other being or "
          "its model",
          held_turn.status_code == 409
          and held_turn.json().get("error") == "model_not_running"
          and held_msg == _chat_hold
          and "other-home" not in held_msg
          and "openai-proxy/other" not in held_msg
          and "other-home" not in held_turn.text
          and "openai-proxy/other" not in held_turn.text
          and "Start it on the Helm" not in held_msg,
          f"status={held_turn.status_code} body={held_turn.text[:300]}")
    check("Q1o a turn whose model is still loading says the same, with no "
          "other name or model",
          held_loading.status_code == 409
          and held_loading.json().get("error") == "model_loading"
          and load_msg == _chat_hold
          and "other-home" not in load_msg
          and "openai-proxy/other" not in load_msg
          and "other-home" not in held_loading.text
          and "openai-proxy/other" not in held_loading.text
          and "Start it on the Helm" not in load_msg
          and "Give it a few minutes" not in load_msg,
          f"status={held_loading.status_code} body={held_loading.text[:300]}")
    with mock.patch.object(server.conductor, "_local_model_conflict",
                           lambda *a, **k: dict(conflict)), \
            mock.patch.object(server.conductor, "_day_is_live",
                              lambda *a, **k: False):
        session_names = server._session_schedule_hold(
            "ash", [{"model": "openai-proxy/mine"}])
    check("Q1n2 a Session start still names the being that holds the model",
          isinstance(session_names, str) and "other-home" in session_names
          and "openai-proxy/other" in session_names,
          repr(session_names))
    check("Q1p a hold look that cannot tell leaves today's sentence",
          held_blind.status_code == 409
          and "Start it on the Helm" in blind_msg,
          f"status={held_blind.status_code} body={held_blind.text[:240]}")
    check("Q1g a manifest that cannot be read refuses nothing",
          unreadable is None, repr(unreadable))
    check("Q1h the Session wording: a first model that is not running is "
          "named with the remedy; an API model or no model is not held",
          isinstance(session_words[0], str)
          and session_words[0].startswith("The Session's first model (synthetic-local) "
                                          "is not running, so the Session was not started.")
          and "Helm" in session_words[0] and session_words[1:] == (None, None),
          repr(session_words))


    check("Q1i a provider recorded somewhere other than this machine's port "
          "refuses nothing: the turn is sent, and a Session is not held",
          elsewhere.status_code == 200 and elsewhere_sent == 1
          and elsewhere_session is None,
          f"status={elsewhere.status_code} sent={elsewhere_sent} "
          f"session={elsewhere_session!r}")
    check("Q1j the confirmation is True only for the body's own provider row "
          "at this machine's port; another address, no row, an unreadable or "
          "failing list are all 'cannot tell'",
          confirms == {"good": True, "away": False, "empty": False,
                       "junk": False, "raises": False}, repr(confirms))

    # A server that answers but is still loading: same refusal shape, own code.
    load_id = str(uuid.uuid4())
    load_fake = FakeLetta([
        FakeStream([assistant("after the load", "ql")], post=tail_events()),
    ])
    loading = {"v": True}

    def _still(h, **_k):
        return bool(loading["v"]) and h == handle

    with tempfile.TemporaryDirectory() as td:
        store = TurnStore(Path(td) / "turns.sqlite3", stale_after_s=60)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent}, load_fake, CountingLease()):
                st.enter_context(p)
            for target, name, value in (
                    (server, "_turn_store", lambda: store),
                    (server.being_config, "load", lambda b: {
                        "schema_version": 1, "runtime": {"model": handle}}),
                    (server.local_body, "not_serving", lambda h, **_k: False),
                    (server.local_body, "still_loading", _still),
                    (server.conductor, "_local_model_conflict",
                     lambda *a, **k: None),
                    (server, "_provider_confirms_local", lambda h: True),
                    (server, "_turn_model_handle", lambda *_a, **_k: handle)):
                st.enter_context(mock.patch.object(target, name, value))
            c = TestClient(server.app)
            held = c.post("/api/converse", json={
                "being": being, "conversation": "primary", "turn_id": load_id,
                "message": "one message", "skip_temporal_gap_note": True})
            held_body = held.json() if held.status_code == 409 else {}
            loading["v"] = False
            again = c.post("/api/converse", json={
                "being": being, "conversation": "primary", "turn_id": load_id,
                "message": "one message", "skip_temporal_gap_note": True})
            off_words = None
            with mock.patch.dict(os.environ, {"HEARTH_LOCAL_MODEL_PREFLIGHT": "0"}):
                loading["v"] = True
                off_words = server._turn_model_loading_words(
                    being, agent, {"mode": "implicit"}, None)
    check("Q1k a model that is still loading is refused 409 model_loading, "
          "nothing is sent, and the same turn id runs once it is ready",
          held.status_code == 409 and held_body.get("error") == "model_loading"
          and held_body.get("status") == "model_loading"
          and held_body.get("turn_id") == load_id
          and "still loading" in (held_body.get("message") or "")
          and "nothing was sent" in (held_body.get("message") or "")
          and "Give it a few minutes" in (held_body.get("message") or "")
          and again.status_code == 200
          and _result(again).get("canonical_final_text") == "after the load"
          and off_words is None,
          f"held={held.status_code} {held.text[:180]} again={again.status_code}")


# ── Y: the standing note on the converse path (Stream I, 2026-10-04) ─────────
def case_y():
    """A being whose notes list the agent's CURRENT model handle gets them at the END of the
    [Hearth context] message, directly before the Steward's row; Letta stores that row and every
    visible view hides it; a body behind a warm proxy (listed by alias) gets nothing here."""
    import logging
    import os
    if str(REPO / "ops") not in sys.path:
        sys.path.append(str(REPO / "ops"))
    import standing_note as _sn
    import conversation_history as _ch
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    being, agent = "spine-y", "agent-spine-y"
    other, other_agent = "spine-y-none", "agent-spine-y-none"
    MEMORY_TEXT = "Synthetic memory paragraph for the spine harness."
    MEMORY = "MEMORY\n\n" + MEMORY_TEXT
    GPT4O = ["openai/gpt-4o", "openai/gpt-4o-2024-11-20", "openai/gpt-4o-aug"]
    doc = {being: {"notes": [
        {"heading": "RELATIONAL STYLE", "text": "Synthetic relational paragraph.",
         "aliases": ["qwen3-235b-2507"]},
        {"heading": "MEMORY", "text": MEMORY_TEXT, "aliases": ["qwen3-235b-2507"], "handles": GPT4O}]}}
    runs = [FakeStream([assistant()], post=tail_events()) for _ in range(12)]
    fake, lease = FakeLetta(runs), CountingLease()
    current = {"handle": "openai/gpt-4o-2024-11-20"}
    retrieves: list = []

    def retrieve(**kw):
        retrieves.append(kw.get("agent_id"))
        return types.SimpleNamespace(
            model_dump=lambda mode=None: {"llm_config": {"handle": current["handle"]}})

    fake.agents.retrieve = retrieve
    records: list = []

    class _Rec(logging.Handler):
        def emit(self, record):
            records.append((record.levelno, record.getMessage()))

    rec = _Rec()
    hdr = {"content-type": "application/json"}
    with tempfile.TemporaryDirectory() as td:
        settings = Path(td) / "standing_notes.json"
        stamp = [1_700_000_000]

        def write(data):
            settings.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
            stamp[0] += 10
            os.utime(settings, ns=(stamp[0] * 10**9, stamp[0] * 10**9))

        home = Path(td) / being
        (home / "Memory" / "inbox").mkdir(parents=True)

        def fake_resolve(name, *parts):
            return home.joinpath(*parts)

        write(doc)
        with contextlib.ExitStack() as st:
            for p in make_patches({being: agent, other: other_agent}, fake, lease):
                st.enter_context(p)
            st.enter_context(mock.patch.object(server, "_CONVERSE_NOTES", _sn.ConverseNotes(settings)))
            st.enter_context(mock.patch.object(server.being_config, "resolve_within", fake_resolve))
            st.enter_context(mock.patch.object(server.being_config, "load", lambda n: {}))
            st.enter_context(mock.patch.object(server, "_shared_images_load", lambda b: []))
            server.logger.addHandler(rec)
            st.callback(server.logger.removeHandler, rec)
            # the app's lifespan sets INFO in production; a bare TestClient does not run it
            st.callback(server.logger.setLevel, server.logger.level)
            server.logger.setLevel(logging.INFO)
            c = TestClient(server.app)

            def turn(name=being, skip=True):
                n = len(fake.create_kwargs)
                r = c.post("/api/converse", content=body(name, skip_gap_note=skip), headers=hdr)
                kw = fake.create_kwargs[n] if len(fake.create_kwargs) > n else {}
                return r, list(kw.get("messages") or [])

            r1, m1 = turn()                                              # on GPT-4o (2024-11-20)
            check("Y1 on GPT-4o the note travels in the [Hearth context] row directly before the Steward's",
                  r1.status_code == 200 and m1 == [
                      {"role": "user", "content": "[Hearth context] " + MEMORY},
                      {"role": "user", "content": "hi"}], f"messages={m1!r}")

            # stored as Letta would store it: hidden from /api/history and the export/restore reader
            t0 = _dt(2026, 10, 4, tzinfo=_tz.utc)
            rows = [ev(id="y-note", message_type="user_message", content=m1[0]["content"] if m1 else "",
                       date=t0),
                    ev(id="y-user", message_type="user_message", content="hi", date=t0 + _td(seconds=1)),
                    ev(id="y-asst", message_type="assistant_message", content="Hello there.",
                       date=t0 + _td(seconds=2))]
            fake.persisted_list = lambda: rows
            h = c.get("/api/history", params={"being": being})
            visible = _ch.list_visible_messages(fake, agent, mode="implicit")
            fake.persisted_list = None
            check("Y2 the stored note row is hidden from /api/history and the export's reader",
                  h.status_code == 200
                  and [m["content"] for m in h.json()] == ["hi", "Hello there."]
                  and MEMORY_TEXT not in h.text
                  and [getattr(m, "id", None) for m in visible] == ["y-user", "y-asst"],
                  f"history={h.text[:300]!r}")

            # with another house note on the same channel the standing note is still LAST
            (home / "Memory" / "inbox" / "hands_alpha.md").write_text("x", encoding="utf-8")
            r3, m3 = turn(skip=False)
            note3 = m3[-2]["content"] if len(m3) >= 2 else ""
            check("Y3 beside another house note the standing note comes LAST, right before the Steward's row",
                  r3.status_code == 200 and m3[-1] == {"role": "user", "content": "hi"}
                  and note3.startswith("[Hearth context]") and "inbox/hands_alpha.md" in note3
                  and note3.endswith("\n\n" + MEMORY), f"note={note3!r}")

            current["handle"] = "openai-proxy/qwen3-235b-2507"           # a model swap onto the 235B
            r4, m4 = turn()
            check("Y4 on the Qwen3-235B nothing rides the converse path (its warm proxy sends the note)",
                  r4.status_code == 200 and m4 == [{"role": "user", "content": "hi"}], f"messages={m4!r}")

            current["handle"] = "openai/gpt-4o"                          # swapped back: the next turn has it
            r5, m5 = turn()
            current["handle"] = "anthropic/claude-sonnet-4-6"             # a body that needs nothing
            r6, m6 = turn()
            check("Y5 a model swap changes the result on the very next turn",
                  r5.status_code == 200 and r6.status_code == 200
                  and m5 and m5[0] == {"role": "user", "content": "[Hearth context] " + MEMORY}
                  and m6 == [{"role": "user", "content": "hi"}], f"after={m5!r} / {m6!r}")

            before = len(retrieves)
            r7, m7 = turn(other)
            check("Y6 a being without notes: no note and no model read",
                  r7.status_code == 200 and m7 == [{"role": "user", "content": "hi"}]
                  and len(retrieves) == before, f"messages={m7!r} reads={len(retrieves) - before}")

            current["handle"] = "openai/gpt-4o-2024-11-20"
            mark = len(records)
            write(b'{"' + being.encode() + b'": PRIVATE-SENTINEL')
            r8, m8 = turn()
            r9, m9 = turn()
            warns = [m for lvl, m in records[mark:] if lvl >= logging.WARNING and "standing" in m]
            check("Y7 a malformed file: no note, one bounded log line, no content",
                  r8.status_code == 200 and r9.status_code == 200
                  and m8 == [{"role": "user", "content": "hi"}] and m9 == m8
                  and len(warns) == 1 and "off:malformed" in warns[0] and len(warns[0]) < 200
                  and "PRIVATE-SENTINEL" not in warns[0], f"warnings={warns!r}")
            write(doc)
            r10, m10 = turn()
            check("Y8 repaired: the note is back on the next turn, no restart",
                  r10.status_code == 200 and m10 and m10[0]["content"] == "[Hearth context] " + MEMORY,
                  f"messages={m10!r}")

            # Fix round 1, finding 4: a notes read that cannot FINISH (a stalled disk; another
            # reader stuck on the file) must cost the turn its note, never the turn. Y7's
            # malformed file returns; this reader does not. What is measured is the moment the
            # turn REACHES LETTA: was the read still out then, and how long had the turn waited?
            # (Not the wall time around the request: this harness opens one event loop per
            # request and, closing it, waits for that loop's worker threads; the served app's
            # loop lives as long as the process.) The read is let go the moment the turn has
            # gone out, and again in `finally`; its own cap is far above the bound, so a
            # regression fails here instead of hanging.
            import time as _time
            stall, came_back = threading.Event(), threading.Event()

            class _StalledNotes:
                def refresh(self):
                    try:
                        stall.wait(timeout=8.0)
                    finally:
                        came_back.set()
                    return None

                def has_handles(self, name):
                    return True

                def content_for(self, name, handle):
                    return MEMORY

            sent: list = []                                  # (seconds since the request, had the read come back?)
            began: list = []
            real_create = fake.agents.messages.create

            def create_and_release(**kw):
                sent.append((_time.monotonic() - began[0], came_back.is_set()))
                stall.set()
                return real_create(**kw)

            mark = len(records)
            try:
                with mock.patch.object(server, "_CONVERSE_NOTES", _StalledNotes()), \
                        mock.patch.object(server, "_STANDING_NOTES_TURN_TIMEOUT_S", 0.3, create=True), \
                        mock.patch.object(fake.agents.messages, "create", create_and_release):
                    began.append(_time.monotonic())
                    r12, m12 = turn()
            finally:
                stall.set()
            warns = [m for lvl, m in records[mark:] if lvl >= logging.WARNING and "standing" in m]
            waited, read_was_back = sent[0] if sent else (None, None)
            check("Y12 a notes read that is stuck: the turn reaches Letta without the note while the read "
                  "is still out, in bounded time, with one WARNING naming the type",
                  r12.status_code == 200 and m12 == [{"role": "user", "content": "hi"}]
                  and read_was_back is False and waited is not None and waited < 1.5
                  and warns == ["standing note skipped (TimeoutError)"],
                  f"waited={waited!r}s read_was_back={read_was_back!r} messages={m12!r} warnings={warns!r}")

            # ...and a reader that answers "busy" (another caller holds it on a stuck read): the
            # same fail-open, the type named
            class _BusyNotes:
                def refresh(self):
                    return None

                def has_handles(self, name):
                    raise _sn.NotesBusy("standing notes reader is busy")

            mark = len(records)
            with mock.patch.object(server, "_CONVERSE_NOTES", _BusyNotes()):
                r13, m13 = turn()
            warns = [m for lvl, m in records[mark:] if lvl >= logging.WARNING and "standing" in m]
            check("Y13 a busy notes reader: the turn goes on without the note, one WARNING naming the type",
                  r13.status_code == 200 and m13 == [{"role": "user", "content": "hi"}]
                  and warns == ["standing note skipped (NotesBusy)"], f"messages={m13!r} warnings={warns!r}")

            # a profile thread (dormant, opt-in) runs on its own pinned model when it has one
            fake.conversations.retrieve = lambda cid: types.SimpleNamespace(model="openai/gpt-4o")
            pinned = server._turn_model_handle(agent, "conv-synthetic")
            fake.conversations.retrieve = lambda cid: types.SimpleNamespace(model=None)
            unpinned = server._turn_model_handle(agent, "conv-synthetic")

            def _unreadable(cid):
                raise RuntimeError("synthetic")
            fake.conversations.retrieve = _unreadable
            unreadable = server._turn_model_handle(agent, "conv-synthetic")
            check("Y11 the turn's body: a profile thread's own pin wins, an unpinned thread is the agent's, "
                  "an unreadable one is none (no note)",
                  pinned == "openai/gpt-4o" and unpinned == current["handle"] and unreadable == ""
                  and server._turn_model_handle(agent, None) == current["handle"],
                  f"{pinned!r} {unpinned!r} {unreadable!r}")
    texts = [m for _lvl, m in records]
    check("Y9 the logs carry the being name and counts, never the note's words",
          any(being in m and "standing note" in m for m in texts)
          and not any(MEMORY_TEXT in m or "Synthetic relational" in m for m in texts), f"logs={texts!r}")
    check("Y10 clean release every turn", lease.enters == lease.exits and turn_registry.snapshot() == {})


def case_sv4():
    """A memory save refused by a turn unsettled past five minutes names the
    stuck-turn command, and carries that command whole in its own field."""
    import os
    import sqlite3
    import turn_lease

    being, agent = "spine-sv4", "agent-spine-sv4"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store_path = tmp / "turns.sqlite3"
        store = TurnStore(store_path)
        turn_id = str(uuid.uuid4())
        store.claim(being, "implicit", turn_id, "hash-sv4")
        store.mark_dispatched(being, "implicit", turn_id, owner_pid=_dead_pid())
        with sqlite3.connect(store_path) as db:
            db.execute(
                "UPDATE turn_receipts SET dispatched_at=dispatched_at-301")
        body = {"being": being, "label": "persona", "value": "synthetic",
                "loaded_sha": "a" * 64}
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(
                server, "_resolve_agent_id", lambda _b: agent))
            st.enter_context(mock.patch.object(server, "_turn_store", lambda: store))
            st.enter_context(mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"))
            st.enter_context(mock.patch.dict(
                os.environ, {"HEARTH_TURN_STORE": str(store_path)}))
            resp = TestClient(server.app).post("/api/memory", json=body)
        got = resp.json()
        check("SV4 a memory save with a turn unsettled past five minutes names "
              "the stuck-turn command and carries it whole",
              resp.status_code == 409
              and got.get("error") == "turn_unresolved"
              and "--cancel-stuck" in (got.get("message") or "")
              and got.get("command")
              and "--cancel-stuck" in got["command"]
              and being in got["command"]
              and "\n" not in got["command"],
              f"status={resp.status_code} body={resp.text[:400]!r}")


def case_z0() -> None:
    """O6: importing server runs its .env.letta loader (and config's .env
    reader), so this harness's outcome used to depend on the host's
    configuration. The import now runs inside probes/fixtures/hermetic_env.py
    (the ERR-A/ERR-B pattern): .env.letta is served SYNTHETIC values (a dead
    local port, a placeholder password) and no real .env* file is opened."""
    fx = globals().get("_ENV_FIXTURE")
    check("Z0 server was imported through the hermetic env fixture — .env.letta "
          "served synthetically, no real .env* file opened",
          fx is not None and fx.served >= 1 and not fx.blocked
          and server.LETTA_BASE_URL == "http://127.0.0.1:9",
          f"fixture={'yes' if fx is not None else 'no'} "
          f"served={getattr(fx, 'served', None)} "
          f"blocked={getattr(fx, 'blocked', None)} "
          f"base_url_is_synthetic={server.LETTA_BASE_URL == 'http://127.0.0.1:9'}")


def main() -> int:
    print("converse-spine harness (INN-02)")
    check("H00 server was imported against the synthetic .env.letta (the real "
          "file never read)", _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked,
          f"served={_ENV_FIXTURE.served} blocked={_ENV_FIXTURE.blocked}")

    print("Z0: the import is hermetic (O6)")
    case_z0()
    print("A: disconnect mid-stream — the 409 window is the run's lifetime")
    asyncio.run(case_a())
    print("B: disconnect before the first byte — no permanent leak")
    asyncio.run(case_b())
    print("C: two rapid requests — exactly one dispatches (BUG-26)")
    asyncio.run(case_c())
    print("Cs: the same two requests with a slow worker thread")
    asyncio.run(case_c(slow_worker=0.3, tag="Cs"))
    print("D: producer error — ERR-A redaction")
    case_d()
    print("E: weather-note failure — fail-open")
    case_e()
    print("F: owner cancelled mid-drain — shutdown-robust finally")
    asyncio.run(case_f())
    print("G: busy-day 409 — byte-level wire pin")
    case_g()
    print("H: item C — multi-message turn voices every sentence of both messages")
    case_h()
    print("I: item C control — single-message synthesis byte-identical (no reset)")
    case_i()
    print("I2: R09 — a failing TTS sentence logs metadata only, never its text")
    case_i2_voice_error_log()
    print("J: inbox doorbell — rings once per new arrival, names only (INN-04)")
    case_j()
    print("K: the Almanac — a Steward date rings once on converse (WILD-04)")
    case_k()
    print("KJ: O2-03 — a failed turn does not spend the almanac or the doorbell")
    case_kj()
    print("L: lease fail-closed (HR-002) — unprovable refuses; orphan passes")
    case_l()
    print("M: SSE payload floor (HR-009) — reasoning/tool payloads never cross")
    case_m()
    print("MK: P2-S8 — message keys on the wire are opaque, and match history")
    case_mk()
    print("SM: O2-01 — a compaction summary is never shown as the Steward's words")
    case_sm()
    print("N: persisted read-back mismatch — uncertain and silent")
    case_n()
    print("O: durable turn ID — duplicate/status/conflict")
    case_o()
    print("P: delayed persisted visibility — exact read-back, never redispatch")
    case_p()
    print("Q: staggered and exhausted persisted visibility")
    case_q()
    print("R: error after stop remains terminally uncertain")
    case_r()
    print("S: an undispatched refusal leaves the turn replayable")
    case_s()
    print("T: a turn with nothing said aloud completes silently")
    case_t()
    print("U: read-back tolerates cosmetic whitespace, not different words")
    case_u()
    print("V: the read-back reads a bounded tail, with the full read as fallback")
    case_v()
    print("W: OCT-01 — a turn POST is sent once; a lost acknowledgement is uncertain")
    case_w()
    asyncio.run(case_w_stale())
    print("X: crash recovery (OCT-02) — unresolved turns refuse, then reconcile")
    case_x()
    case_x_refusals()
    case_x_error_events()
    case_x_profile_model()
    case_x_profile_enter()
    case_x_profile_enter_cancel()
    print("Z: P2-O5 — session and Hands start answer the fast turn_unresolved 409")
    case_z()
    print("HP: O2-09 — the history view's first page is one bounded read")
    case_history_first_page()
    print("Q1: a turn for a being whose local model server is not running")
    case_model_not_running()
    print("SV4: a long-stuck turn names the command on a memory save")
    case_sv4()
    print("Y: the standing note on the converse path — API bodies, last in the Hearth note")
    case_y()
    print()
    if _failures:
        print(f"{len(_failures)} FAILED: {_failures}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
