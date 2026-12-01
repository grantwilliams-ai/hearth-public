#!/usr/bin/env python3
"""Hermetic letta_proxy stream-owner harness (deep-scan BUG-01 rider, FIXW3) —
no live Letta, no network.

Pins the proxy turn's OWNERSHIP: the shared per-agent lock and the cross-process
lease must live exactly as long as the Letta RUN, never as long as the caged
client's connection. Before FIXW3 the release lived in the StreamingResponse
generator's `finally`, so a caged client drop (Hands timeout/kill) freed the
lock while the run kept going — the BUG-01 shape, on the Hands door. The fix
moves acquire+drain+release into ONE owner task with an AWAIT-FREE release; the
StreamingResponse is a disposable relay. Re-coupling the release to the relay,
or holding an await ahead of the release, makes this file fail.

The proxy forwards RAW bytes, so the "upstream Letta run" is faked as a gated
async byte stream (letta_proxy.httpx.AsyncClient is patched): the test controls
when the run ends and when the client disconnects. Mid-stream disconnects go
through a raw ASGI driver (httpx's ASGITransport buffers the whole response and
cannot express one — same reason as test_converse_spine).

Cases:
  A disconnect mid-drain -> the busy window HOLDS (lock+lease still held while the
    owner drains after the client is gone); release STRICTLY after the run's real
    end; a second turn SERIALIZES behind it (exactly one dispatch at a time)
  B disconnect before the first byte -> no leak: released after the run; next ok
  C rapid double-request -> both land, strictly serialized (lease never overlaps)
  D owner cancelled mid-drain (shutdown) -> release EXACTLY once; CancelledError
    surfaces (not swallowed)
  D2 aclose() raises mid-teardown -> the await-free release still runs (the
    double-cancel / BUG-02 sibling: an await ahead of the release can't strand it)
  E idle-timeout -> a dead upstream ends the owner and releases (never pins the lock)
  F busy contract byte-preserved: lock_busy() + lease_busy_resp() 409 bodies exact
  G rider 5: the acquired lock IS the get_lock object; the lease holder is "hands"
  H lease fail-closed (HR-002): a resolver ERROR or a non-LeaseBusy lease-enter
    fault refuses with the sanitized 503 BEFORE any upstream dispatch (never a
    leaseless turn); a PROVEN no-match name still dispatches lease-free (the
    orphan carve-out pinned so the fix can't over-close)
  H2 the plain guarded routes never strand the shared lock (integration review
    I5): a PATCH /v1/agents/{id} or a POST .../recompile cancelled while the
    lease is being entered — at the name resolution, the Steward floor or the
    lease-busy probe, each with the lock already held — leaves the lock free
    once that step returns, and the same door then answers 200 (no restart);
    the busy / unprovable / ordinary exits each release exactly once (byte-exact
    409 / 503 bodies, recompile included); a request cancelled while still
    queued for the lock leaves nothing held; and (fix round 1) in none of
    these cases is the request that went away sent to Letta afterwards
  H3 the plain guarded routes are OWNED (the second half of I5): a PATCH or a
    recompile whose request is cancelled while its exchange with Letta is
    still open neither stops that exchange nor frees the being — the shared
    lock and the lease stay held until Letta ANSWERS (a second request
    meanwhile meets the lock-busy 409 and dispatches nothing), then both are
    released exactly once and the outcome is still logged. What this does
    NOT show is a hold that outlasts an exchange ending WITHOUT an answer:
    H6 pins the durable exclusion after that loss. After the send, a read
    timeout, a lost connection or any other failure releases lock and lease,
    answers the door's sanitized 502 and writes ONE warning under the same
    ref that the outcome is UNKNOWN (the type, never the text) — with or
    without a caller left, and with nothing left for asyncio to report; a
    connection that never opened sent nothing and is not reported so; the
    owner cancelled after the send releases exactly once, surfaces
    CancelledError and records the same unknown outcome (the "upstream"
    there is the very coroutine being cancelled, so it shows only that the
    door keeps no forward of its own running — nothing about Letta); the
    owner cancelled while still ENTERING the lease (the I5 leak, where it
    now lives — a cancelled request no longer reaches those awaits) frees
    the lock at once
  H4 a plain job that is no longer wanted is DROPPED before anything is sent
    (review of 2026-10-09, finding 2): a PATCH or recompile whose request is
    cancelled while it is queued behind the lock — alone, or with its Hands
    run's token revoked as well — is never sent once the lock frees (0
    upstream writes; unchanged main sent none, the first version of this
    branch sent one); a run that ends while its request still waits is
    refused 405, checked once the lock is ours and again immediately before
    the send; a PATCH cancelled during its tool-list read is dropped after
    the read; an abandoned OLD request queued ahead of a NEWER one never
    reaches Letta, so the newer state is the only one written; a request
    that is still wanted is sent exactly once (controls)
  H5 graceful shutdown DRAINS a plain job that was already sent (review of
    2026-10-09, finding 1, the bounded part), driven through the app's real
    ASGI lifespan as uvicorn drives the Hands door: a PATCH or recompile
    already sent to Letta, its request gone, is WAITED for (lock and lease
    held, the job not cancelled) and shutdown completes once Letta has
    answered; a job still queued (nothing sent) is ended at once and sends
    nothing; the wait is bounded by the plain forward's own time limits and
    ends with ONE warning that the outcome is unknown (the handler runs
    twice under the installed FastAPI: the bound and the warning do not
    double); with nothing in flight shutdown is immediate
  H6 durable mutation admission (review finding 1): a separate synthetic task
    keeps applying the PATCH/recompile after timeout or owner cancellation.
    The real common lease refuses another channel until recovery settles the
    receipt. PATCH settles from fresh matching state; an unprovable rebuild
    waits for deliberate confirmation that the old Letta process was stopped.
  I the streaming hard rule (P2-S1, HEARTH_STATE §13): whatever a caged client
    sends, the body that reaches Letta carries streaming: true and
    stream_tokens: true (forced, never refused); a forced flag writes ONE
    bounded warning that names the flag, never the body; a body that already
    streams is forwarded byte for byte; a body that is not a JSON object is
    refused 400 (fixed text + ref) with nothing dispatched; fix round 3: a body
    carrying override_model / override_system is refused 400 before any lock,
    background is pinned false (Letta Code's own turn shape still works), and a
    body agent_id that is not the conversation's agent is refused 403
  J the conversation-create door (fix round 4, Codex confirm 3 M2): the
    two-request bypass — create a conversation carrying model / model_settings /
    context_window_limit, then send an ordinary turn on it — is refused AT THE
    CREATE (403, fixed text + ref, nothing forwarded), so the turn has no
    conversation to run on; Letta Code's own create (inherits the agent's
    model) is forwarded byte for byte and its turn dispatches; explicit nulls
    inherit too; the Steward override may still set a model; a run's create
    body that is not a JSON object -> 400
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import types
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
from wire_answer import send_plain, turn_post  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import httpx  # noqa: E402 — real ReadTimeout/Timeout; only AsyncClient is faked
import letta_proxy  # noqa: E402
from fastapi import FastAPI  # noqa: E402

_failures: list[str] = []

BASE, PW = "http://up", "pw"
AGENT, NAME, CID, TOKEN = "agent-proxy-x", "proxy-x", "conv-x", "tok-x"
PATH = f"/v1/conversations/{CID}/messages"
NEW_CID = "conv-new-j"     # the conversation a create answers (case J)
PAYLOAD = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()

LOCK_BUSY_BODY = {"detail": "letta_proxy: agent busy (lock acquire timed out)"}
LEASE_BUSY_BODY = {"detail": "letta_proxy: agent busy (autonomous day holds "
                             "the turn lease)"}
LEASE_UNPROVABLE_BODY = {"detail": "letta_proxy: cannot verify the agent is "
                                   "free (turn-coordination check failed) — "
                                   "nothing was sent; try again in a moment"}


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _failures.append(name)


# ── the faked upstream (a gated raw-byte Letta run) ───────────────────────────
_CUR: dict = {}   # per-case harness handle (cases run one at a time)


class FakeStream:
    """A raw-byte upstream response. Yields `chunks`, then (if gated) waits on an
    asyncio.Event, then yields `post`, then marks `finished` = the run's real end.
    idle=True raises httpx.ReadTimeout instead of `post` (a dead upstream).
    aclose_raises=True makes aclose() raise CancelledError (the teardown-cancel)."""

    def __init__(self, chunks, *, gate=None, post=None, idle=False,
                 aclose_raises=False, status_code=200):
        self.status_code = status_code
        self._chunks, self._post = list(chunks), list(post or [])
        self._gate, self._idle = gate, idle
        self._aclose_raises = aclose_raises
        self.closed = False
        self.finished = False

    async def aiter_raw(self):
        for c in self._chunks:
            yield c
        if self._gate is not None:
            await self._gate.wait()
        if self._idle:
            raise httpx.ReadTimeout("idle")
        for c in self._post:
            yield c
        self.finished = True

    async def aclose(self):
        self.closed = True
        if self._aclose_raises:
            raise asyncio.CancelledError()   # a cancel landing during teardown


class FakeAsyncClient:
    """Serves the resolve GET (cid -> agent_id), the streaming POST and (case
    J) the plain conversation create, whose body it records."""

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        cid = url.rstrip("/").rsplit("/", 1)[-1]
        aid = _CUR["resolve"].get(cid)
        return types.SimpleNamespace(
            status_code=200 if aid else 404, json=lambda: {"agent_id": aid})

    async def request(self, method, url, content=None, headers=None):
        _CUR.setdefault("creates", []).append(content)  # what reached "Letta"
        return httpx.Response(200, json={"id": NEW_CID, "agent_id": AGENT},
                              request=httpx.Request(method, url))

    def build_request(self, method, url, content=None, headers=None):
        if turn_post(types.SimpleNamespace(method=method, url=url)):
            _CUR.setdefault("bodies", []).append(content)   # what reached "Letta"
        return types.SimpleNamespace(
            method=method, url=url, content=content, headers=headers)

    async def send(self, req, stream=False):
        if not turn_post(req):
            return await send_plain(self, req)
        _CUR["send_calls"] += 1
        s = _CUR["streams"].pop(0)
        _CUR["active"] = s
        return s

    async def aclose(self):
        pass


class CountingLease:
    """Records enters/exits, the holder tag, and peak concurrency (to prove the
    lease never overlaps — the shared lock serialized)."""

    class LeaseBusy(Exception):
        pass

    def __init__(self, names, busy=False):
        self.names, self.busy = names, busy
        self.enters = self.exits = self.cur = self.max = 0
        self.holder = None

    def resolve_being(self, agent_id):
        return self.names.get(agent_id)

    def set_floor(self, name, holder=None):
        pass

    def lease_busy(self, name):
        return self.busy

    def turn_lease(self, name, holder, *, blocking=True):
        self.holder = holder
        outer = self

        class _CM:
            def __enter__(_s):
                outer.enters += 1
                outer.cur += 1
                outer.max = max(outer.max, outer.cur)
                return _s

            def __exit__(_s, *a):
                outer.exits += 1
                outer.cur -= 1
                return False
        return _CM()


def setup(resolve, streams, *, lease_busy=False):
    """Fresh router/app/locks/lease per case (no cid-cache / owner-set bleed)."""
    _CUR.clear()
    _CUR.update(resolve=resolve, streams=list(streams), send_calls=0, active=None)
    # Pre-seed the per-agent locks so the polls never KeyError before the owner
    # first calls get_lock (which would otherwise create the entry lazily).
    locks: dict = {a: asyncio.Lock() for a in set(resolve.values())}

    def get_lock(aid):
        return locks.setdefault(aid, asyncio.Lock())

    lease = CountingLease({AGENT: NAME}, busy=lease_busy)
    router = letta_proxy.create_letta_proxy_router(
        get_lock, lambda s: s, BASE, PW,
        agent_for_token=lambda t: {TOKEN: AGENT}.get(t), lease=lease)
    app = FastAPI()
    app.include_router(router)
    return app, locks, lease, get_lock


class Driver:
    """Raw ASGI client (uvicorn 0.46 spec_version 2.3): sends the body, then
    parks receive() until the test pushes http.disconnect — starlette's
    listen_for_disconnect then cancels the relay, the production disconnect path."""

    def __init__(self, app, path=PATH, payload=PAYLOAD, method="POST", token=None,
                 query=""):
        self.app, self.path, self.payload, self.method = app, path, payload, method
        # H4: only the Steward can PATCH; scoped writes use recompile.
        # H4R2: a run token cannot ask for a recompile either (it is refused
        # before any lock; probes/probe_hands_request_shapes_units.py pins
        # that), so the owner-machinery cases for it use the Steward credential.
        self.token = token if token is not None else (
            PW if method == "PATCH" or path.endswith("/recompile") else TOKEN)
        self.query = query
        self.status = None
        self.chunks: list[bytes] = []
        self.got_chunk = asyncio.Event()
        self._disconnect = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def _run(self):
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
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
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": self.method, "scheme": "http",
            "path": self.path, "raw_path": self.path.encode(),
            "root_path": "", "query_string": self.query.encode(),
            "headers": [(b"content-type", b"application/json"),
                        (b"authorization", b"Bearer " + self.token.encode())],
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8096),
        }
        with contextlib.suppress(BaseException):
            await self.app(scope, receive, send)

    def start(self):
        self.task = asyncio.create_task(self._run())
        return self

    def disconnect(self):
        self._disconnect.set()

    def body_json(self):
        return json.loads(b"".join(self.chunks))


async def poll(cond, timeout=10.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.02)
    return False


# ── A: disconnect mid-drain — the busy window is the run's lifetime ────────────
async def case_a():
    gate = asyncio.Event()
    s1 = FakeStream([b"data: a\n\n"], gate=gate, post=[b"data: b\n\n"])
    s2 = FakeStream([b"data: c\n\n"])            # the queued second turn
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [s1, s2])
        d1 = Driver(app).start()
        await asyncio.wait_for(d1.got_chunk.wait(), 10)
        lock = locks[AGENT]
        check("A0 lock held + lease entered during the drain (client present)",
              lock.locked() and lease.enters == 1 and lease.exits == 0)
        d1.disconnect()
        await asyncio.sleep(0.3)
        check("A1 window HOLDS after disconnect: lock+lease still held, run not done",
              lock.locked() and lease.exits == 0 and not s1.finished,
              f"locked={lock.locked()} exits={lease.exits} fin={s1.finished}")
        # H4R4: the same run token cannot have a second request in flight (429, unread);
        # the lock/lease machinery below is exercised by a second CALLER (the Steward),
        # which is not counted and so still queues on the per-agent lock.
        d3 = Driver(app).start()
        await asyncio.wait_for(d3.task, 10)
        check("A2a a second turn from the SAME run token is refused 429 while the first is held",
              d3.status == 429 and _CUR["send_calls"] == 1,
              f"d3={d3.status} send_calls={_CUR['send_calls']}")
        d2 = Driver(app, token=PW).start()
        await asyncio.sleep(0.2)
        check("A2 second turn SERIALIZES: it has not dispatched (queued on the lock)",
              _CUR["send_calls"] == 1 and d2.status is None,
              f"send_calls={_CUR['send_calls']} d2={d2.status}")
        gate.set()                              # the Letta run finishes
        await poll(lambda: s1.finished and lease.exits >= 1)
        check("A3 released only AFTER the run's real end (not at disconnect)",
              s1.finished and lease.exits >= 1, f"fin={s1.finished} exits={lease.exits}")
        await asyncio.wait_for(d2.task, 10)
        check("A4 the queued second turn then dispatched and completed (200)",
              d2.status == 200 and _CUR["send_calls"] == 2,
              f"d2={d2.status} send_calls={_CUR['send_calls']}")
        check("A5 lease never overlapped (one active turn at a time)", lease.max == 1,
              f"max={lease.max}")


# ── B: disconnect before the first byte — no permanent leak ───────────────────
async def case_b():
    gate = asyncio.Event()
    s1 = FakeStream([], gate=gate, post=[b"data: a\n\n"])   # no byte before the gate
    s2 = FakeStream([b"data: b\n\n"])
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [s1, s2])
        d1 = Driver(app).start()
        await poll(lambda: _CUR["send_calls"] == 1)   # dispatched, awaiting the gate
        d1.disconnect()
        await asyncio.sleep(0.2)
        check("B1 pre-first-byte disconnect: lock still held (owner draining)",
              locks[AGENT].locked() and lease.exits == 0)
        gate.set()
        rel = await poll(lambda: not locks[AGENT].locked() and lease.exits == 1)
        check("B2 released after the run — no permanent 409-brick", rel and s1.finished,
              f"locked={locks[AGENT].locked()} exits={lease.exits} fin={s1.finished}")
        d2 = Driver(app).start()
        await asyncio.wait_for(d2.task, 10)
        check("B3 the next turn succeeds (200, no restart needed)", d2.status == 200,
              f"status={d2.status}")


# ── C: rapid double-request — both land, strictly serialized ──────────────────
async def case_c():
    s1 = FakeStream([b"data: a\n\n"])
    s2 = FakeStream([b"data: b\n\n"])
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [s1, s2])
        d1, d2 = Driver(app).start(), Driver(app, token=PW).start()   # H4R4: a second caller
        await asyncio.wait_for(asyncio.gather(d1.task, d2.task), 10)
        check("C1 both turns completed (200)", d1.status == 200 and d2.status == 200,
              f"d1={d1.status} d2={d2.status}")
        check("C2 both dispatched exactly once each, serialized (lease never overlapped)",
              _CUR["send_calls"] == 2 and lease.enters == 2 and lease.exits == 2
              and lease.max == 1, f"send={_CUR['send_calls']} lease={lease.enters}/"
              f"{lease.exits} max={lease.max}")
        check("C3 lock free at rest", not locks[AGENT].locked())


# ── D: owner cancelled mid-drain — release exactly once, CancelledError surfaces ─
async def case_d():
    gate = asyncio.Event()
    s1 = FakeStream([b"data: a\n\n"], gate=gate, post=[b"data: b\n\n"])
    captured: list = []
    real_ct = asyncio.create_task

    def cap(coro, *a, **k):
        t = real_ct(coro, *a, **k)
        if getattr(coro, "__name__", "") == "_own_stream":
            captured.append(t)
        return t

    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient), \
            mock.patch.object(letta_proxy.asyncio, "create_task", cap):
        app, locks, lease, _ = setup({CID: AGENT}, [s1])
        d1 = Driver(app).start()
        await asyncio.wait_for(d1.got_chunk.wait(), 10)
        await poll(lambda: len(captured) == 1)
        owner = captured[0]
        check("D0 owner draining, lock held", locks[AGENT].locked() and not owner.done())
        owner.cancel()
        surfaced = False
        try:
            await asyncio.wait_for(owner, 5)
        except asyncio.CancelledError:
            surfaced = True
        check("D1 CancelledError surfaces (not swallowed)", surfaced)
        check("D2 release ran despite the cancel: lock free, lease exited exactly once",
              not locks[AGENT].locked() and lease.exits == 1,
              f"locked={locks[AGENT].locked()} exits={lease.exits}")


# ── D2: aclose() raises mid-teardown — the await-free release still runs ───────
async def case_d2():
    s1 = FakeStream([b"data: a\n\n"], aclose_raises=True)   # ungated: drains, then aclose raises
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [s1])
        d1 = Driver(app).start()
        # The run finishes; aclose() raises CancelledError in the finally. The
        # await-free release must STILL run (an await ahead of it can't strand it).
        released = await poll(lambda: not locks[AGENT].locked() and lease.exits == 1)
        check("D2a aclose() raising did NOT strand the lock (BUG-02 sibling closed)",
              released and s1.closed,
              f"locked={locks[AGENT].locked()} exits={lease.exits} closed={s1.closed}")


# ── E: idle-timeout — a dead upstream ends the owner and releases ─────────────
async def case_e():
    s1 = FakeStream([b"data: a\n\n"], idle=True)   # yields a byte, then ReadTimeout
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [s1])
        d1 = Driver(app).start()
        released = await poll(lambda: not locks[AGENT].locked() and lease.exits == 1)
        check("E1 idle-timeout ends the owner and releases (lock never pinned)",
              released, f"locked={locks[AGENT].locked()} exits={lease.exits}")
        # a fresh turn works afterwards
        s2 = FakeStream([b"data: b\n\n"])
        _CUR["streams"].append(s2)
        d2 = Driver(app).start()
        await asyncio.wait_for(d2.task, 10)
        check("E2 next turn works after an idle-timeout release", d2.status == 200,
              f"status={d2.status}")


# ── F: busy contract byte-preserved (lock_busy + lease_busy 409 bodies) ────────
async def case_f():
    # F1: the shared lock is held -> a bounded acquire times out -> lock_busy 409.
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient), \
            mock.patch.object(letta_proxy, "_LOCK_ACQUIRE_TIMEOUT", 0.2):
        app, locks, lease, get_lock = setup({CID: AGENT}, [FakeStream([b"x"])])
        held = get_lock(AGENT)
        await held.acquire()
        d1 = Driver(app).start()
        await asyncio.wait_for(d1.task, 10)
        check("F1 held lock -> 409 with the byte-exact lock_busy body",
              d1.status == 409 and d1.body_json() == LOCK_BUSY_BODY,
              f"status={d1.status} body={d1.chunks!r}")
        held.release()
    # F2: the cross-process lease is busy -> lease_busy 409; the lock is released.
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [FakeStream([b"x"])], lease_busy=True)
        d2 = Driver(app).start()
        await asyncio.wait_for(d2.task, 10)
        check("F2 busy lease -> 409 with the byte-exact lease_busy body",
              d2.status == 409 and d2.body_json() == LEASE_BUSY_BODY,
              f"status={d2.status} body={d2.chunks!r}")
        check("F3 the lock was released on the lease-busy bail (no leak)",
              await poll(lambda: not locks[AGENT].locked()))


# ── G: rider 5 — the acquired lock IS the get_lock object; holder is "hands" ───
async def case_g():
    gate = asyncio.Event()
    s1 = FakeStream([b"data: a\n\n"], gate=gate)
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, get_lock = setup({CID: AGENT}, [s1])
        d1 = Driver(app).start()
        await asyncio.wait_for(d1.got_chunk.wait(), 10)
        check("G1 the acquired lock IS the shared get_lock(agent) object",
              get_lock(AGENT).locked() and get_lock(AGENT) is locks[AGENT])
        check("G2 the cross-process lease holder tag is \"hands\"",
              lease.holder == "hands", f"holder={lease.holder}")
        gate.set()
        await asyncio.wait_for(d1.task, 10)
        await poll(lambda: not locks[AGENT].locked())


# ── H: lease fail-closed (HR-002) — unprovable refuses, proven-orphan passes ──
async def case_h():
    def _raise_oserror(*a, **k):
        raise OSError("harness: lease infrastructure fault")

    # H1: the being-name RESOLVER itself errors -> sanitized 503, ZERO upstream
    # dispatch, lock released. (Pre-HR-002 this dispatched leaseless.)
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [FakeStream([b"x"])])
        lease.resolve_being = _raise_oserror
        d1 = Driver(app).start()
        await asyncio.wait_for(d1.task, 10)
        check("H1 resolver error -> 503 with the byte-exact lease_unprovable "
              "body, nothing dispatched",
              d1.status == 503 and d1.body_json() == LEASE_UNPROVABLE_BODY
              and _CUR["send_calls"] == 0,
              f"status={d1.status} send_calls={_CUR['send_calls']} "
              f"body={d1.chunks!r}")
        check("H2 the lock was released on the refusal (no leak)",
              await poll(lambda: not locks[AGENT].locked()))

    # H3: the name RESOLVED but the lease enter faults (not LeaseBusy) -> same
    # refusal, zero dispatch. (Pre-HR-002: warning + leaseless dispatch.)
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [FakeStream([b"x"])])
        lease.turn_lease = _raise_oserror
        d2 = Driver(app).start()
        await asyncio.wait_for(d2.task, 10)
        check("H3 lease-enter fault for a RESOLVED being -> 503, nothing "
              "dispatched",
              d2.status == 503 and d2.body_json() == LEASE_UNPROVABLE_BODY
              and _CUR["send_calls"] == 0,
              f"status={d2.status} send_calls={_CUR['send_calls']}")
        check("H4 lock released after the lease-enter refusal",
              await poll(lambda: not locks[AGENT].locked()))

    # H5: PLAIN route sibling (PATCH agents) shares enter_lease -> same 503.
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [FakeStream([b"x"])])
        lease.resolve_being = _raise_oserror
        d3 = Driver(app, path=f"/v1/agents/{AGENT}", payload=b"{}",
                    method="PATCH").start()
        await asyncio.wait_for(d3.task, 10)
        check("H5 PATCH route: resolver error -> 503, lock released",
              d3.status == 503 and d3.body_json() == LEASE_UNPROVABLE_BODY
              and await poll(lambda: not locks[AGENT].locked()),
              f"status={d3.status}")

    # H6: PROVEN no-match (resolve_being returns None) -> the orphan carve-out
    # STANDS: the turn dispatches lease-free (no over-closing).
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
        app, locks, lease, _ = setup({CID: AGENT}, [FakeStream([b"data: a\n\n"])])
        lease.resolve_being = lambda aid: None
        d4 = Driver(app).start()
        await asyncio.wait_for(d4.task, 10)
        check("H6 proven no-match -> still dispatches lease-free (carve-out "
              "pinned)",
              d4.status == 200 and _CUR["send_calls"] == 1 and lease.enters == 0,
              f"status={d4.status} send_calls={_CUR['send_calls']} "
              f"enters={lease.enters}")


# ── H2: I5 — the plain guarded routes never strand the shared lock ───────────
AGENT_PATH = f"/v1/agents/{AGENT}"
_PLAIN_ROUTES = (("PATCH", AGENT_PATH, "PATCH"),
                 ("POST", AGENT_PATH + "/recompile", "recompile"))


class PlainRouteClient(FakeAsyncClient):
    """The upstream for the plain guarded routes: a PATCH of an agent or a POST
    .../recompile is recorded (apart from case J's creates) and answered with
    that agent's own row. Case H3: a write that finds _CUR["plain_gate"] set
    stays in flight until that event is set, and then raises
    _CUR["plain_error"] if a case put one there; _CUR["plain_done"] counts
    the writes that completed. Case H4: the PATCH's tool-list read (GET
    .../tools) answers _CUR["tools"] and, when _CUR["tools_gate"] is set,
    stays in flight until that event is set (_CUR["tools_reading"] marks
    it)."""

    async def get(self, url, headers=None):
        if url.split("?", 1)[0].endswith("/tools"):
            gate = _CUR.get("tools_gate")
            if gate is not None:
                _CUR["tools_reading"].set()
                await gate.wait()               # the preflight read is in flight
            return types.SimpleNamespace(
                status_code=200,
                json=lambda: [{"id": t} for t in _CUR.get("tools", [])])
        return await super().get(url, headers=headers)

    async def request(self, method, url, content=None, headers=None):
        path = url.split("?", 1)[0]
        aid = path.split("/v1/agents/", 1)[1].split("/", 1)[0]
        _CUR.setdefault("plain", []).append((method, content))
        gate = _CUR.get("plain_gate")
        if gate is not None:
            await gate.wait()                   # the write is in flight
            if _CUR.get("plain_error") is not None:
                raise _CUR["plain_error"]
        _CUR["plain_done"] = _CUR.get("plain_done", 0) + 1
        return httpx.Response(200, json={"id": aid},
                              request=httpx.Request(method, url))


def _gate_lease_step(lease, step, lock_held):
    """Make one step of the lease entry — "resolve" (the being-name
    resolution), "floor" (the Steward floor) or "probe" (the lease-busy probe)
    — wait in its worker thread, the way the real ones wait on the filesystem,
    the first time it runs with the shared lock ALREADY held. (resolve_being
    also runs once before the lock, for the log label: that call never waits.)
    Returns (inside, let_go): set when the step is waiting / set to end it."""
    import threading
    inside, let_go = threading.Event(), threading.Event()
    resolve, floor, probe = lease.resolve_being, lease.set_floor, lease.lease_busy

    def hold(name):
        if name == step and not inside.is_set() and lock_held():
            inside.set()
            let_go.wait(30)     # a safety net only: the case always sets it

    def resolve_being(agent_id):
        hold("resolve")
        return resolve(agent_id)

    def set_floor(name, holder=None):
        hold("floor")
        return floor(name, holder)

    def lease_busy(name):
        hold("probe")
        return probe(name)

    lease.resolve_being, lease.set_floor = resolve_being, set_floor
    lease.lease_busy = lease_busy
    return inside, let_go


@contextlib.contextmanager
def _plain_owners():
    """The plain routes' owner tasks, in the order the door creates them."""
    captured: list = []
    real_ct = asyncio.create_task

    def cap(coro, *a, **k):
        t = real_ct(coro, *a, **k)
        if getattr(coro, "__name__", "") == "_own_plain":
            captured.append(t)
        return t

    with mock.patch.object(letta_proxy.asyncio, "create_task", cap):
        yield captured


async def _cancel_entering_lease(method: str, path: str, step: str) -> dict:
    """One request on a plain guarded route, cancelled while `step` of the
    lease entry is waiting with the shared lock held; then the same route
    again, uncancelled. Returns what was seen."""
    out: dict = {}
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", PlainRouteClient), \
            _plain_owners() as owners:
        app, locks, lease, _ = setup({CID: AGENT}, [])
        lock = locks[AGENT]
        inside, let_go = _gate_lease_step(lease, step, lock.locked)
        d = Driver(app, path=path, payload=b"{}", method=method).start()
        try:
            out["inside"] = await poll(inside.is_set)
            out["held_at_cancel"] = lock.locked()
            d.task.cancel()
            await asyncio.wait({d.task}, timeout=10)
            out["request_ended"] = d.task.done()
        finally:
            let_go.set()        # the waiting step returns: nothing left running
        if owners:              # the door's own job for that request has ended
            await asyncio.wait(owners, timeout=10)
        # Once that step has returned (and any work the door still owns has
        # ended) the lock must be free. Unchanged, it stayed held for good.
        out["free"] = await poll(lambda: not lock.locked(), 2.0)
        out["lease_balanced"] = lease.enters == lease.exits
        # ...and the request that went away was never sent to Letta.
        out["writes_for_cancelled"] = len(_CUR.get("plain", []))
        # The door still answers: the same route, uncancelled (a short lock
        # wait, so a stranded lock reads as its 409 at once, not after 300 s).
        with mock.patch.object(letta_proxy, "_LOCK_ACQUIRE_TIMEOUT", 0.3):
            d2 = Driver(app, path=path, payload=b"{}", method=method).start()
            await asyncio.wait_for(d2.task, 10)
        out["next_status"] = d2.status
        out["free_at_rest"] = await poll(lambda: not lock.locked(), 2.0)
        out["lease_balanced_at_rest"] = lease.enters == lease.exits
    return out


async def case_h2():
    for method, path, route in _PLAIN_ROUTES:
        for step, what in (("resolve", "name resolution"),
                           ("floor", "Steward floor"),
                           ("probe", "lease-busy probe")):
            out = await _cancel_entering_lease(method, path, step)
            check(f"H2a {route}: the cancel lands at the {what}, with the shared "
                  "lock already held, and the request ends",
                  out["inside"] and out["held_at_cancel"] and out["request_ended"],
                  f"out={out}")
            check(f"H2b {route} cancelled at the {what}: the shared lock is NOT "
                  "stranded — free once that step has returned, nothing left held",
                  out["free"] and out["lease_balanced"], f"out={out}")
            check(f"H2c {route} after that cancel: the same door answers 200 (no "
                  "restart) and is free at rest",
                  out["next_status"] == 200 and out["free_at_rest"]
                  and out["lease_balanced_at_rest"], f"out={out}")
            check(f"H2i {route} cancelled at the {what}: the request that went "
                  "away is NEVER sent to Letta (dropped before dispatch)",
                  out["writes_for_cancelled"] == 0,
                  f"upstream_writes={out['writes_for_cancelled']}")

    def _raise_oserror(*a, **k):
        raise OSError("harness: lease infrastructure fault")

    # Every exit of the guarded span releases exactly once (a second release
    # of an asyncio.Lock raises, which would read as a 500 here).
    for method, path, route in _PLAIN_ROUTES:
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, _ = setup({CID: AGENT}, [], lease_busy=True)
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            await asyncio.wait_for(d.task, 10)
            free = await poll(lambda: not locks[AGENT].locked(), 2.0)
            check(f"H2d {route}: a busy lease -> 409 with the byte-exact "
                  "lease_busy body; nothing forwarded; lock free",
                  d.status == 409 and d.body_json() == LEASE_BUSY_BODY
                  and not _CUR.get("plain") and lease.enters == 0 and free,
                  f"status={d.status} body={d.chunks!r} plain={_CUR.get('plain')}")
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, _ = setup({CID: AGENT}, [])
            lease.resolve_being = _raise_oserror
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            await asyncio.wait_for(d.task, 10)
            free = await poll(lambda: not locks[AGENT].locked(), 2.0)
            check(f"H2e {route}: a resolver error -> 503 with the byte-exact "
                  "lease_unprovable body; nothing forwarded; lock free",
                  d.status == 503 and d.body_json() == LEASE_UNPROVABLE_BODY
                  and not _CUR.get("plain") and free,
                  f"status={d.status} body={d.chunks!r} plain={_CUR.get('plain')}")
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, _ = setup({CID: AGENT}, [])
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            await asyncio.wait_for(d.task, 10)
            free = await poll(lambda: not locks[AGENT].locked(), 2.0)
            check(f"H2f {route}: the ordinary path -> 200, forwarded once under "
                  "the \"hands\" lease, lease and lock each released exactly once",
                  d.status == 200 and _CUR.get("plain") == [(method, b"{}")]
                  and lease.enters == 1 and lease.exits == 1
                  and lease.holder == "hands" and free,
                  f"status={d.status} plain={_CUR.get('plain')} "
                  f"lease={lease.enters}/{lease.exits} holder={lease.holder}")

    # A request cancelled while still QUEUED for the lock leaves nothing held —
    # and is never sent: once the lock frees, the door drops it (fix round 1;
    # this check used to look only at the lock ending free, which a late,
    # unwanted write satisfies too).
    for method, path, route in _PLAIN_ROUTES:
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", PlainRouteClient), \
                _plain_owners() as owners:
            app, locks, lease, get_lock = setup({CID: AGENT}, [])
            held = get_lock(AGENT)
            await held.acquire()                 # another surface's turn
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            await asyncio.sleep(0.2)
            queued = d.status is None and not d.task.done()
            d.task.cancel()
            await asyncio.wait({d.task}, timeout=10)
            held.release()                       # that turn ends
            if owners:                           # the abandoned job has ended
                await asyncio.wait(owners, timeout=10)
            free = await poll(lambda: not locks[AGENT].locked(), 2.0)
            unwanted = len(_CUR.get("plain", []))
            entered = lease.enters
            d2 = Driver(app, path=path, payload=b"{}", method=method).start()
            await asyncio.wait_for(d2.task, 10)
            free_at_rest = await poll(lambda: not locks[AGENT].locked(), 2.0)
            check(f"H2g {route} cancelled while queued for the lock: it is NEVER "
                  "sent to Letta once the lock frees (0 upstream writes, the "
                  "lease not even entered), nothing is left held, and the next "
                  "request answers 200 with its own single write",
                  queued and unwanted == 0 and entered == 0 and free
                  and d2.status == 200 and free_at_rest
                  and lease.enters == lease.exits == 1
                  and _CUR.get("plain") == [(method, b"{}")],
                  f"queued={queued} unwanted_writes={unwanted} "
                  f"lease_entered_for_it={entered} free={free} next={d2.status} "
                  f"lease={lease.enters}/{lease.exits} writes={_CUR.get('plain')}")

    # The lock goes even if the lease's own exit raises (it never does in
    # practice: turn_lease swallows its unlock errors — pinned all the same).
    for method, path, route in _PLAIN_ROUTES:
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, _ = setup({CID: AGENT}, [])

            class _ExitRaises:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    raise OSError("harness: the lease's exit failed")

            lease.turn_lease = lambda name, holder, *, blocking=True: _ExitRaises()
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            await asyncio.wait_for(d.task, 10)
            free = await poll(lambda: not locks[AGENT].locked(), 2.0)
            check(f"H2h {route}: a lease whose exit raises still leaves the "
                  "shared lock free (the failed release answers 500, never 2xx)",
                  free and d.status == 500, f"free={free} status={d.status}")


# ── H3: the plain guarded routes are OWNED — the lock and lease end with the ──
#     door's EXCHANGE with Letta (its answer, or the door giving up), never
#     with the request. An exchange that ends without an answer proves nothing
#     about what Letta did: see H3g and the durable admission case H6.
_H3_SENTINEL = "SENTINEL-H3-private-upstream-words"


@contextlib.contextmanager
def _proxy_log():
    cap = _LogCapture()
    lg = logging.getLogger("hearth.letta_proxy")
    old_level = lg.level
    lg.addHandler(cap)
    lg.setLevel(logging.DEBUG)
    try:
        yield cap
    finally:
        lg.removeHandler(cap)
        lg.setLevel(old_level)


async def _cancel_mid_write(method: str, path: str, *, fail=None) -> dict:
    """One request on a plain guarded route, cancelled while its upstream write
    is in flight; a second request meanwhile; then the write ends (fail: it
    raises that exception instead of answering). Returns what was seen."""
    import gc
    out: dict = {}
    loop = asyncio.get_running_loop()
    unretrieved: list = []
    old_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unretrieved.append(
        str(ctx.get("message"))))
    try:
        with _proxy_log() as cap, mock.patch.object(
                letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, _ = setup({CID: AGENT}, [])
            lock = locks[AGENT]
            gate = _CUR["plain_gate"] = asyncio.Event()
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            try:
                out["in_flight"] = await poll(
                    lambda: len(_CUR.get("plain", [])) == 1)
                d.task.cancel()
                await asyncio.wait({d.task}, timeout=10)
                out["request_ended"] = d.task.done()
                await asyncio.sleep(0.1)
                # The request is gone; Letta may still be applying the write.
                out["lock_held"] = lock.locked()
                out["lease_held"] = lease.enters == 1 and lease.exits == 0
                out["write_ended_early"] = _CUR.get("plain_done", 0) != 0
                # A second request for the same being meanwhile. (Its own write
                # would not wait: only the first one holds the gate.)
                _CUR["plain_gate"] = None
                with mock.patch.object(letta_proxy, "_LOCK_ACQUIRE_TIMEOUT", 0.2):
                    d2 = Driver(app, path=path, payload=b"{}", method=method).start()
                    await asyncio.wait_for(d2.task, 10)
                out["second_status"] = d2.status
                out["second_body"] = d2.body_json() if d2.chunks else None
                out["writes_meanwhile"] = len(_CUR.get("plain", []))
                if fail is not None:
                    _CUR["plain_error"] = fail
            finally:
                gate.set()                  # the first write ends
            out["released"] = await poll(
                lambda: not lock.locked() and lease.enters == lease.exits, 5.0)
            _CUR["plain_error"] = None
            out["lease"] = (lease.enters, lease.exits)
            out["writes_completed"] = _CUR.get("plain_done", 0)
            d3 = Driver(app, path=path, payload=b"{}", method=method).start()
            await asyncio.wait_for(d3.task, 10)
            out["next_status"] = d3.status
            out["free_at_rest"] = await poll(lambda: not lock.locked(), 2.0)
            out["log"] = list(cap.records)
        del d, d2, d3
        gc.collect()
        await asyncio.sleep(0)
        out["asyncio_reports"] = list(unretrieved)
    finally:
        loop.set_exception_handler(old_handler)
    return out


async def case_h3():
    for method, path, route in _PLAIN_ROUTES:
        allow = ("ALLOW PATCH /v1/agents" if method == "PATCH"
                 else "ALLOW POST /v1/agents/recompile")
        out = await _cancel_mid_write(method, path)
        check(f"H3a {route}: the request is cancelled while its exchange with "
              "Letta is still open (sent, not yet answered)",
              out["in_flight"] and out["request_ended"]
              and not out["write_ended_early"], f"out={out}")
        check(f"H3b {route}: after the cancel the shared lock AND the lease are "
              "STILL held — Letta has not answered yet",
              out["lock_held"] and out["lease_held"],
              f"lock_held={out['lock_held']} lease_held={out['lease_held']}")
        check(f"H3c {route}: a second request meanwhile meets the lock-busy 409 "
              "and dispatches nothing",
              out["second_status"] == 409 and out["second_body"] == LOCK_BUSY_BODY
              and out["writes_meanwhile"] == 1,
              f"second={out['second_status']} writes={out['writes_meanwhile']}")
        allow_lines = [m for _lvl, m in out["log"] if allow in m and "-> 200" in m]
        check(f"H3d {route}: once Letta ANSWERS, lock and lease are released "
              "exactly once, the outcome is still logged, and the door answers "
              "200 again",
              out["released"] and out["lease"] == (1, 1)
              and out["writes_completed"] == 1 and len(allow_lines) >= 1
              and out["next_status"] == 200 and out["free_at_rest"],
              f"released={out['released']} lease={out['lease']} "
              f"completed={out['writes_completed']} allow={len(allow_lines)} "
              f"next={out['next_status']}")

        out = await _cancel_mid_write(method, path,
                                      fail=RuntimeError(_H3_SENTINEL))
        lines = [m for lvl, m in out["log"]
                 if lvl >= logging.WARNING and "UNKNOWN" in m]
        check(f"H3e {route}: an exchange that ends WITHOUT an answer after its "
              "request is gone still releases lock and lease, and writes ONE "
              "warning under a ref that the outcome is UNKNOWN, naming the "
              "failure's type — never its text; asyncio is left nothing to "
              "report",
              out["lock_held"] and out["released"] and out["lease"] == (1, 1)
              and len(lines) == 1 and "RuntimeError" in lines[0]
              and "[ref=" in lines[0]
              and not any(_H3_SENTINEL in m for _lvl, m in out["log"])
              and out["asyncio_reports"] == [] and out["next_status"] == 200,
              f"released={out['released']} lease={out['lease']} lines={lines!r} "
              f"asyncio={out['asyncio_reports']!r} next={out['next_status']}")

        # A failure that is NOT an unknown outcome (the connection never
        # opened), its request gone: nobody is left to answer, so the owner
        # still leaves ONE bounded line — the type under a ref, never the text.
        out = await _cancel_mid_write(method, path,
                                      fail=httpx.ConnectError(_H3_SENTINEL))
        errors = [m for lvl, m in out["log"] if lvl >= logging.ERROR]
        check(f"H3j {route}: a connection that never opened, its request gone: "
              "ONE bounded line names the failure's type (never its text), no "
              "\"outcome UNKNOWN\" is claimed, lock and lease are released, "
              "and asyncio is left nothing to report",
              out["released"] and out["lease"] == (1, 1) and len(errors) == 1
              and "type=httpx.ConnectError" in errors[0]
              and not any("UNKNOWN" in m for _lvl, m in out["log"])
              and not any(_H3_SENTINEL in m for _lvl, m in out["log"])
              and out["asyncio_reports"] == [] and out["next_status"] == 200,
              f"released={out['released']} lease={out['lease']} "
              f"errors={errors!r} asyncio={out['asyncio_reports']!r}")

    # The owner itself cancelled after the send (the process ending past the
    # shutdown drain's bound): release exactly once, its CancelledError
    # surfaces, the waiting request ends with it — and the record says the
    # outcome is unknown.
    captured: list = []
    real_ct = asyncio.create_task

    def cap_owner(coro, *a, **k):
        t = real_ct(coro, *a, **k)
        if getattr(coro, "__name__", "") == "_own_plain":
            captured.append(t)
        return t

    for method, path, route in _PLAIN_ROUTES:
        captured.clear()
        with _proxy_log() as cap, mock.patch.object(
                letta_proxy.httpx, "AsyncClient", PlainRouteClient), \
                mock.patch.object(letta_proxy.asyncio, "create_task", cap_owner):
            app, locks, lease, _ = setup({CID: AGENT}, [])
            gate = _CUR["plain_gate"] = asyncio.Event()
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            try:
                in_flight = await poll(lambda: len(_CUR.get("plain", [])) == 1)
                owned = len(captured) == 1
                surfaced = False
                if owned:
                    captured[0].cancel()
                    try:
                        await asyncio.wait_for(captured[0], 5)
                    except asyncio.CancelledError:
                        surfaced = True
                    await asyncio.wait({d.task}, timeout=10)
            finally:
                gate.set()
                if not d.task.done():           # the unchanged door: no owner
                    await asyncio.wait({d.task}, timeout=10)
            free = await poll(lambda: not locks[AGENT].locked(), 2.0)
            # The door keeps no task of its OWN running behind the release: its
            # forward ended with its owner. (That is all this shows. The
            # "upstream" here is the very coroutine that was cancelled, so it
            # says NOTHING about whether Letta went on applying the write —
            # see case H6's independent upstream task for that.)
            await asyncio.sleep(0.1)
            detached = _CUR.get("plain_done", 0)
            unknown = [m for lvl, m in cap.records
                       if lvl >= logging.WARNING and "UNKNOWN" in m]
            check(f"H3f {route}: the owner cancelled after the send surfaces "
                  "CancelledError, releases lock and lease exactly once, ends "
                  "the waiting request, keeps no forward of the door's own "
                  "running behind the release, and records under a ref that "
                  "the write's outcome is UNKNOWN (nothing here shows what "
                  "Letta did with it)",
                  in_flight and owned and surfaced and free
                  and (lease.enters, lease.exits) == (1, 1) and d.task.done()
                  and detached == 0 and len(unknown) == 1
                  and "CancelledError" in unknown[0] and "[ref=" in unknown[0],
                  f"in_flight={in_flight} owned={owned} surfaced={surfaced} "
                  f"free={free} lease={lease.enters}/{lease.exits} "
                  f"door_forwards_left={detached} unknown_lines={unknown!r}")

    # The owner cancelled while it is still ENTERING the lease, the shared lock
    # already held — the I5 leak itself, at the place it now lives: a cancelled
    # REQUEST no longer reaches these awaits (case H2 runs to the owner's end),
    # so the owner's own cancellation is what must not strand the lock.
    for method, path, route in _PLAIN_ROUTES:
        for step, what in (("resolve", "name resolution"),
                           ("floor", "Steward floor"),
                           ("probe", "lease-busy probe")):
            captured.clear()
            with mock.patch.object(letta_proxy.httpx, "AsyncClient",
                                   PlainRouteClient), \
                    mock.patch.object(letta_proxy.asyncio, "create_task", cap_owner):
                app, locks, lease, _ = setup({CID: AGENT}, [])
                lock = locks[AGENT]
                inside, let_go = _gate_lease_step(lease, step, lock.locked)
                d = Driver(app, path=path, payload=b"{}", method=method).start()
                try:
                    at_step = await poll(inside.is_set)
                    held = lock.locked()
                    owned = len(captured) == 1
                    surfaced = False
                    if owned:
                        captured[0].cancel()
                        try:
                            await asyncio.wait_for(captured[0], 5)
                        except asyncio.CancelledError:
                            surfaced = True
                        await asyncio.wait({d.task}, timeout=10)
                    # Free already — before the waiting step has even returned.
                    free_at_once = not lock.locked()
                finally:
                    let_go.set()
                    if not d.task.done():       # the unchanged door: no owner
                        await asyncio.wait({d.task}, timeout=10)
                free = await poll(lambda: not lock.locked(), 2.0)
                check(f"H3h {route}: the OWNER cancelled at the {what}, the "
                      "shared lock already held: CancelledError surfaces, the "
                      "lock is free at once, nothing is left held and no write "
                      "was sent",
                      at_step and held and owned and surfaced and free_at_once
                      and free and lease.enters == lease.exits
                      and not _CUR.get("plain") and d.task.done(),
                      f"at_step={at_step} held={held} owned={owned} "
                      f"surfaced={surfaced} free_at_once={free_at_once} "
                      f"free={free} lease={lease.enters}/{lease.exits} "
                      f"writes={_CUR.get('plain')}")

    # The exchange ends WITHOUT an answer while the request is still there (a
    # read timeout, a lost connection, any failure after the send): the door
    # does not pretend the write ended. One warning under a ref says the
    # outcome is UNKNOWN; the caller gets the door's sanitized 502 with that
    # same ref; lock and lease are released (nothing more can be learned).
    for method, path, route in _PLAIN_ROUTES:
        for failure in (httpx.ReadTimeout(_H3_SENTINEL),
                        httpx.RemoteProtocolError(_H3_SENTINEL),
                        httpx.ReadError(_H3_SENTINEL),
                        RuntimeError(_H3_SENTINEL)):
            kind = type(failure).__name__
            with _proxy_log() as cap, mock.patch.object(
                    letta_proxy.httpx, "AsyncClient", PlainRouteClient):
                app, locks, lease, _ = setup({CID: AGENT}, [])
                gate = _CUR["plain_gate"] = asyncio.Event()
                _CUR["plain_error"] = failure
                gate.set()                      # the exchange fails at once
                d = Driver(app, path=path, payload=b"{}", method=method).start()
                await asyncio.wait_for(d.task, 10)
                free = await poll(lambda: not locks[AGENT].locked(), 2.0)
                detail = _detail_of(d)
                ref = detail.rsplit("(ref: ", 1)[-1].rstrip(")")
                unknown = [m for lvl, m in cap.records
                           if lvl >= logging.WARNING and "UNKNOWN" in m]
                check(f"H3g {route}, no answer after the send ({kind}), the "
                      "request still there: the caller gets the door's "
                      "sanitized 502 + ref; ONE warning under that same ref "
                      "says the outcome is UNKNOWN and names the type, never "
                      "the text; lock and lease released exactly once",
                      d.status == 502
                      and detail.startswith(
                          "letta_proxy: upstream error (HTTP 502) (ref: ")
                      and len(unknown) == 1 and f"[ref={ref}]" in unknown[0]
                      and kind in unknown[0]
                      and _H3_SENTINEL not in detail
                      and not any(_H3_SENTINEL in m for _l, m in cap.records)
                      and free and (lease.enters, lease.exits) == (1, 1),
                      f"status={d.status} detail={detail!r} unknown={unknown!r} "
                      f"lease={lease.enters}/{lease.exits} free={free}")

        # ...but a connection that never OPENED sent nothing: that is not an
        # unknown outcome, and the request gets the failure as before.
        for failure in (httpx.ConnectError(_H3_SENTINEL),
                        httpx.ConnectTimeout(_H3_SENTINEL)):
            kind = type(failure).__name__
            with _proxy_log() as cap, mock.patch.object(
                    letta_proxy.httpx, "AsyncClient", PlainRouteClient):
                app, locks, lease, _ = setup({CID: AGENT}, [])
                gate = _CUR["plain_gate"] = asyncio.Event()
                _CUR["plain_error"] = failure
                gate.set()
                d = Driver(app, path=path, payload=b"{}", method=method).start()
                await asyncio.wait_for(d.task, 10)
                free = await poll(lambda: not locks[AGENT].locked(), 2.0)
                unknown = [m for _lvl, m in cap.records if "UNKNOWN" in m]
                check(f"H3i {route}, the connection never opened ({kind}): "
                      "nothing was sent, so no \"outcome UNKNOWN\" is recorded; "
                      "the request gets the failure as before (500) and lock "
                      "and lease are released exactly once",
                      d.status == 500 and unknown == [] and free
                      and (lease.enters, lease.exits) == (1, 1),
                      f"status={d.status} unknown={unknown!r} "
                      f"lease={lease.enters}/{lease.exits} free={free}")


# ── H4: a job that is no longer wanted is DROPPED before anything is sent ────
#     (review of 2026-10-09, finding 2 — the PM's ruling: drop it)
BLOCK_405_BODY = {"detail": "letta_proxy: method/path/agent not in allow-list"}


def _setup_run():
    """setup(), with a token map the case can change: a Hands run that ends
    has its token removed (server.py pops it from _hands_run_tokens)."""
    _CUR.clear()
    _CUR.update(resolve={CID: AGENT}, streams=[], send_calls=0, active=None)
    locks: dict = {AGENT: asyncio.Lock()}

    def get_lock(aid):
        return locks.setdefault(aid, asyncio.Lock())

    lease = CountingLease({AGENT: NAME})
    tokens = {TOKEN: AGENT}
    router = letta_proxy.create_letta_proxy_router(
        get_lock, lambda s: s, BASE, PW,
        agent_for_token=lambda t: tokens.get(t), lease=lease)
    app = FastAPI()
    app.include_router(router)
    return app, locks, lease, get_lock, tokens


def _writes() -> list:
    """The bodies of the upstream mutations sent so far, in order."""
    return [content for _method, content in _CUR.get("plain", [])]


async def case_h4():
    # Scope-loss checks apply to recompile; run-scoped PATCH is refused up front.
    for method, path, route in (r for r in _PLAIN_ROUTES if r[0] != "PATCH"):
        # 1. Cancelled while still QUEUED for the lock — alone, and with its
        #    Hands run ended as well (the review's reproduction: unchanged main
        #    sent nothing here; the first version of this branch sent one).
        for revoke, how in ((False, "its request cancelled"),
                            (True, "its request cancelled AND its run's token "
                                   "revoked")):
            with _proxy_log() as cap, _plain_owners() as owners, mock.patch.object(
                    letta_proxy.httpx, "AsyncClient", PlainRouteClient):
                app, locks, lease, get_lock, tokens = _setup_run()
                held = get_lock(AGENT)
                await held.acquire()                # another surface's turn
                d = Driver(app, path=path, payload=b"{}", method=method).start()
                queued = await poll(lambda: len(owners) == 1) and d.status is None
                await asyncio.sleep(0.05)
                d.task.cancel()
                await asyncio.wait({d.task}, timeout=10)
                if revoke:
                    tokens.clear()                  # the run is over
                held.release()                      # that turn ends
                await asyncio.wait(owners, timeout=10)
                free = await poll(lambda: not locks[AGENT].locked(), 2.0)
                dropped = [m for _lvl, m in cap.records
                           if "dropped before dispatch" in m]
                check(f"H4a {route} queued behind the lock, then {how}: once the "
                      "lock frees NOTHING is sent to Letta (0 upstream writes), "
                      "the lease is not even entered, the lock is free, and one "
                      "line records the drop",
                      queued and _writes() == [] and lease.enters == 0 and free
                      and len(dropped) == 1,
                      f"queued={queued} writes={len(_writes())} "
                      f"lease={lease.enters}/{lease.exits} free={free} "
                      f"drop_lines={len(dropped)}")

        # 2. H4R2: a run's token cannot ask for a recompile at all. Before this
        #    round the door re-checked the run's scope once the lock was ours
        #    (the old H4b/H4c); now the refusal comes first, before any lock,
        #    lease or upstream byte, and a token that has ended meets the
        #    door's ordinary 405 (the agent is no longer its own).
        with _plain_owners() as owners, mock.patch.object(
                letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, get_lock, tokens = _setup_run()
            held = get_lock(AGENT)
            await held.acquire()                    # a lock that would make it queue
            d = Driver(app, path=path, payload=b"{}", method=method, token=TOKEN).start()
            await asyncio.wait_for(d.task, 10)
            held.release()
            check(f"H4b {route} for a run's token: refused 403 at once with the "
                  "door's recompile refusal, even with the lock busy: no owner "
                  "task, 0 upstream writes, the lease not entered",
                  d.status == 403 and b"cannot ask for a recompile" in b"".join(d.chunks)
                  and not owners and _writes() == [] and lease.enters == 0,
                  f"status={d.status} owners={len(owners)} writes={len(_writes())} "
                  f"lease={lease.enters}/{lease.exits}")

        with mock.patch.object(letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, get_lock, tokens = _setup_run()
            tokens.clear()                          # the run is over
            d = Driver(app, path=path, payload=b"{}", method=method, token=TOKEN).start()
            await asyncio.wait_for(d.task, 10)
            check(f"H4c {route}: a token whose run is over is refused 405 with "
                  "the door's own block body, 0 upstream writes, no lease",
                  d.status == 405 and d.body_json() == BLOCK_405_BODY
                  and _writes() == [] and lease.enters == 0 and not locks[AGENT].locked(),
                  f"status={d.status} writes={len(_writes())} lease={lease.enters}/{lease.exits}")

        # 4. A newer state in between: an old request (A) queued and then
        #    abandoned, a newer one (B) queued behind it. Only B reaches Letta.
        old = json.dumps({"description": "old-A"}).encode()
        new = json.dumps({"description": "new-B"}).encode()
        with _plain_owners() as owners, mock.patch.object(
                letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, get_lock, tokens = _setup_run()
            held = get_lock(AGENT)
            await held.acquire()
            a = Driver(app, path=path, payload=old, method=method).start()
            await poll(lambda: len(owners) == 1)
            b = Driver(app, path=path, payload=new, method=method).start()
            await poll(lambda: len(owners) == 2)
            await asyncio.sleep(0.05)
            a.task.cancel()                         # A's caller is gone
            await asyncio.wait({a.task}, timeout=10)
            held.release()
            await asyncio.wait_for(b.task, 10)
            await asyncio.wait(owners, timeout=10)
            free = await poll(lambda: not locks[AGENT].locked(), 2.0)
            check(f"H4d {route}: an abandoned OLD request queued ahead of a NEWER "
                  "one never overwrites it — Letta receives the newer body and "
                  "only that (the old one is never sent)",
                  b.status == 200 and _writes() == [new] and free
                  and (lease.enters, lease.exits) == (1, 1),
                  f"b={b.status} writes={_writes()!r} "
                  f"lease={lease.enters}/{lease.exits}")

        # 5. Control: a queued request that is still wanted IS sent, once.
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, get_lock, tokens = _setup_run()
            held = get_lock(AGENT)
            await held.acquire()
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            await asyncio.sleep(0.2)
            still_queued = d.status is None and _writes() == []
            held.release()
            await asyncio.wait_for(d.task, 10)
            check(f"H4e {route} control: a queued request whose caller is still "
                  "there, and still in scope, is sent once the lock frees (200, "
                  "exactly one write)",
                  still_queued and d.status == 200 and _writes() == [b"{}"]
                  and (lease.enters, lease.exits) == (1, 1),
                  f"queued={still_queued} status={d.status} writes={_writes()!r}")

    # 6. PATCH only — cancelled during its tool-list read (the preflight that
    #    runs under the lock + lease, before the forward).
    tools = ["tool-h4-one", "tool-h4-two"]
    body = json.dumps({"tool_ids": tools}).encode()
    with _plain_owners() as owners, mock.patch.object(
            letta_proxy.httpx, "AsyncClient", PlainRouteClient):
        app, locks, lease, get_lock, tokens = _setup_run()
        _CUR["tools"] = tools
        _CUR["tools_reading"] = asyncio.Event()
        gate = _CUR["tools_gate"] = asyncio.Event()
        d = Driver(app, path=AGENT_PATH, payload=body, method="PATCH").start()
        try:
            await asyncio.wait_for(_CUR["tools_reading"].wait(), 10)
            under = locks[AGENT].locked() and (lease.enters, lease.exits) == (1, 0)
            d.task.cancel()
            await asyncio.wait({d.task}, timeout=10)
        finally:
            gate.set()                              # the tool-list read returns
        await asyncio.wait(owners, timeout=10)
        free = await poll(lambda: not locks[AGENT].locked(), 2.0)
        check("H4f PATCH cancelled during its tool-list read (lock and lease "
              "already held): the read finishes, then the PATCH is DROPPED — 0 "
              "upstream writes — and lease and lock are released",
              under and _writes() == [] and (lease.enters, lease.exits) == (1, 1)
              and free,
              f"under_lock_and_lease={under} writes={len(_writes())} "
              f"lease={lease.enters}/{lease.exits} free={free}")
        _CUR["tools_gate"] = None
        d2 = Driver(app, path=AGENT_PATH, payload=body, method="PATCH").start()
        await asyncio.wait_for(d2.task, 10)
        check("H4g PATCH control: the same tool_ids PATCH, its caller still "
              "there, is checked and forwarded (200, one write)",
              d2.status == 200 and _writes() == [body],
              f"status={d2.status} writes={_writes()!r}")


# ── H5: graceful shutdown DRAINS a plain job that was already sent ───────────
#     (review of 2026-10-09, finding 1, the bounded part)
class Lifespan:
    """The app's ASGI lifespan, driven the way uvicorn drives the Hands door:
    startup when the server starts; shutdown after it has waited for the open
    requests, and before the loop is torn down."""

    def __init__(self, app):
        self._to_app: asyncio.Queue = asyncio.Queue()
        self._from_app: asyncio.Queue = asyncio.Queue()
        self._task = asyncio.create_task(app(
            {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"},
             "state": {}}, self._to_app.get, self._from_app.put))

    async def startup(self) -> str:
        await self._to_app.put({"type": "lifespan.startup"})
        return (await asyncio.wait_for(self._from_app.get(), 10))["type"]

    def shutdown(self) -> asyncio.Task:
        """Begin the shutdown; the task ends when the app has finished it."""
        async def _go():
            await self._to_app.put({"type": "lifespan.shutdown"})
            message = await self._from_app.get()
            await self._task
            return message["type"]
        return asyncio.create_task(_go())


async def case_h5():
    loop = asyncio.get_running_loop()
    for method, path, route in _PLAIN_ROUTES:
        allow = ("ALLOW PATCH /v1/agents" if method == "PATCH"
                 else "ALLOW POST /v1/agents/recompile")

        # 1. Already sent, its request gone: shutdown WAITS for it.
        with _proxy_log() as cap, _plain_owners() as owners, mock.patch.object(
                letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, _ = setup({CID: AGENT}, [])
            lock = locks[AGENT]
            life = Lifespan(app)
            started = await life.startup()
            gate = _CUR["plain_gate"] = asyncio.Event()
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            try:
                in_flight = await poll(lambda: len(_CUR.get("plain", [])) == 1)
                d.task.cancel()                     # its request goes away
                await asyncio.wait({d.task}, timeout=10)
                stopping = life.shutdown()          # the Hearth is stopping
                await asyncio.sleep(0.3)
                waits = (not stopping.done() and lock.locked()
                         and (lease.enters, lease.exits) == (1, 0)
                         and _CUR.get("plain_done", 0) == 0
                         and bool(owners) and not owners[0].done())
            finally:
                gate.set()                          # Letta answers
            ended = await asyncio.wait_for(stopping, 10)
            free = await poll(lambda: not lock.locked(), 2.0)
            check(f"H5a {route} already sent, its request gone, the Hearth "
                  "stopping: shutdown WAITS for it (lock and lease still held, "
                  "the job not cancelled) and completes once Letta has answered "
                  "— the write ran to its answer and its outcome is on record",
                  started == "lifespan.startup.complete" and in_flight and waits
                  and ended == "lifespan.shutdown.complete"
                  and _CUR.get("plain_done", 0) == 1 and not owners[0].cancelled()
                  and (lease.enters, lease.exits) == (1, 1) and free
                  and any(allow in m and "-> 200" in m for _l, m in cap.records),
                  f"in_flight={in_flight} waits={waits} ended={ended!r} "
                  f"done={_CUR.get('plain_done', 0)} "
                  f"lease={lease.enters}/{lease.exits} free={free}")

        # 2. Still queued (nothing sent), its request gone: released at once.
        with _plain_owners() as owners, mock.patch.object(
                letta_proxy.httpx, "AsyncClient", PlainRouteClient):
            app, locks, lease, get_lock = setup({CID: AGENT}, [])
            life = Lifespan(app)
            await life.startup()
            held = get_lock(AGENT)
            await held.acquire()                    # another surface's turn
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            await poll(lambda: len(owners) == 1)
            await asyncio.sleep(0.05)
            d.task.cancel()
            await asyncio.wait({d.task}, timeout=10)
            t0 = loop.time()
            ended = await asyncio.wait_for(life.shutdown(), 10)
            took = loop.time() - t0
            gone_at_once = bool(owners) and owners[0].done()
            held.release()
            await asyncio.sleep(0.05)
            check(f"H5b {route} still queued behind the lock (nothing sent), "
                  "its request gone, the Hearth stopping: shutdown does not "
                  "wait for it — it is ended at once, holds nothing, and "
                  "nothing is sent",
                  ended == "lifespan.shutdown.complete" and took < 1.0
                  and gone_at_once and _writes() == [] and lease.enters == 0
                  and not locks[AGENT].locked(),
                  f"ended={ended!r} took={took:.2f}s gone_at_once={gone_at_once} "
                  f"writes={len(_writes())} lease={lease.enters}/{lease.exits}")

        # 3. The wait is bounded: a write Letta never answers.
        with _proxy_log() as cap, _plain_owners() as owners, mock.patch.object(
                letta_proxy.httpx, "AsyncClient", PlainRouteClient), \
                mock.patch.object(letta_proxy, "_PLAIN_TIMEOUT",
                                  httpx.Timeout(0.4, connect=0.2)):
            app, locks, lease, _ = setup({CID: AGENT}, [])
            life = Lifespan(app)
            await life.startup()
            gate = _CUR["plain_gate"] = asyncio.Event()
            d = Driver(app, path=path, payload=b"{}", method=method).start()
            try:
                await poll(lambda: len(_CUR.get("plain", [])) == 1)
                d.task.cancel()
                await asyncio.wait({d.task}, timeout=10)
                t0 = loop.time()
                ended = await asyncio.wait_for(life.shutdown(), 10)
                took = loop.time() - t0
                still_running = bool(owners) and not owners[0].done()
                unknown = [m for lvl, m in cap.records
                           if lvl >= logging.WARNING and "UNKNOWN" in m]
            finally:
                gate.set()
            await asyncio.wait(owners, timeout=10)
            check(f"H5c {route}: the wait is BOUNDED by the plain forward's own "
                  "time limits (connect + read): a write Letta never answers "
                  "stops holding the shutdown after that long, with one "
                  "warning that its outcome is UNKNOWN; the job is not "
                  "cancelled by the wait",
                  ended == "lifespan.shutdown.complete" and 0.5 <= took < 5.0
                  and still_running and len(unknown) == 1
                  and "[ref=" in unknown[0],
                  f"ended={ended!r} took={took:.2f}s still_running={still_running}"
                  f" warnings={unknown!r}")

    # 4. Nothing in flight: shutdown is immediate.
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", PlainRouteClient):
        app, locks, lease, _ = setup({CID: AGENT}, [])
        d = Driver(app, path=AGENT_PATH, payload=b"{}", method="PATCH").start()
        await asyncio.wait_for(d.task, 10)          # an ordinary PATCH, finished
        life = Lifespan(app)
        await life.startup()
        t0 = loop.time()
        ended = await asyncio.wait_for(life.shutdown(), 10)
        check("H5d with no plain job in flight the door's shutdown is immediate",
              ended == "lifespan.shutdown.complete" and loop.time() - t0 < 0.5
              and d.status == 200,
              f"ended={ended!r} took={loop.time() - t0:.2f}s status={d.status}")


# ── H6: durable exclusion after the exchange is lost (review finding 1) ─────
# The reviewer's reproduction, kept runnable: Letta ACCEPTS the write and goes
# on applying it by itself; the door's exchange then ends without an answer (a
# read timeout, or the owner cancelled). Through the REAL turn lease in a
# private directory, a second channel must stay refused while Letta is still
# working. Only established settlement admits it afterward. The synthetic
# completion is observable to this test; a real unanswered recompile has no
# completion token and needs a proven restart after abandonment.
class _AcceptedThenSilent(PlainRouteClient):
    """Letta accepts the mutation and keeps applying it on its own (a task
    that ends only when the case sets _CUR["remote_done"]); the door's own
    exchange then ends without an answer: _CUR["transport_failure"] is raised,
    or — when it is None — nothing ever comes back. Its agent row (the PATCH's
    pre-send image) carries an old value and an old update stamp."""

    async def get(self, url, headers=None):
        if url.split("?", 1)[0].endswith(f"/v1/agents/{AGENT}"):
            return types.SimpleNamespace(status_code=200, json=lambda: {
                "id": AGENT, "description": "synthetic old value",
                "updated_at": "2020-01-01T00:00:00Z"})
        return await super().get(url, headers=headers)

    async def request(self, method, url, content=None, headers=None):
        _CUR.setdefault("plain", []).append((method, content))

        async def applying():
            await _CUR["remote_done"].wait()

        # The restarted process can be the one that ACCEPTS this very write.
        import time
        _CUR["restart_before_acceptance"] = time.time()
        await asyncio.sleep(.005)
        _CUR["remote"] = asyncio.ensure_future(applying())
        _CUR["accepted"].set()
        if _CUR.get("transport_failure") is not None:
            raise _CUR["transport_failure"]
        await asyncio.Event().wait()            # ended only by cancellation


async def _remote_outlives_exchange(method: str, path: str, how: str) -> dict:
    import os
    import tempfile
    import turn_lease
    import turn_store
    import turn_reconcile
    from datetime import datetime, timezone
    out: dict = {}
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(turn_lease, "LEASES_DIR",
                                           Path(td) / "leases"))
        st.enter_context(mock.patch.dict(os.environ, {
            "HEARTH_TURN_STORE": str(Path(td) / "state" / "turns.sqlite3")}))
        st.enter_context(mock.patch.object(letta_proxy.httpx, "AsyncClient",
                                           _AcceptedThenSilent))
        owners = st.enter_context(_plain_owners())
        cap = st.enter_context(_proxy_log())
        _CUR.clear()
        _CUR.update(resolve={CID: AGENT}, streams=[], send_calls=0, active=None,
                    remote_done=asyncio.Event(), accepted=asyncio.Event(),
                    transport_failure=(httpx.ReadTimeout("read timed out")
                                       if how == "timeout" else None))
        locks: dict = {AGENT: asyncio.Lock()}
        lease = types.SimpleNamespace(          # the REAL cross-process lease
            resolve_being=lambda aid: NAME, set_floor=lambda name: None,
            lease_busy=turn_lease.lease_busy, turn_lease=turn_lease.turn_lease,
            LeaseBusy=turn_lease.LeaseBusy)
        router = letta_proxy.create_letta_proxy_router(
            lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
            BASE, PW, agent_for_token=lambda t: {TOKEN: AGENT}.get(t),
            lease=lease)
        app = FastAPI()
        app.include_router(router)
        payload = b'{"description":"synthetic settled value"}' if method == "PATCH" else b"{}"
        d = Driver(app, path=path, payload=payload, method=method).start()
        try:
            await asyncio.wait_for(_CUR["accepted"].wait(), 10)
            if how == "cancelled":
                await asyncio.sleep(0.05)
                out["held_while_open"] = (locks[AGENT].locked()
                                          and turn_lease.lease_busy(NAME))
                owners[0].cancel()
            await asyncio.wait({d.task}, timeout=10)
            await asyncio.wait(owners, timeout=10)
            out["status"] = d.status
            out["lock_free"] = not locks[AGENT].locked()
            out["remote_still_active"] = not _CUR["remote"].done()
            try:
                with turn_lease.turn_lease(NAME, "session", blocking=False):
                    out["second_channel_admitted"] = True
            except turn_lease.LeaseBusy:
                out["second_channel_admitted"] = False
            out["unknown"] = [m for lvl, m in cap.records
                              if lvl >= logging.WARNING and "UNKNOWN" in m]
            out["durable"] = len(turn_store.TurnStore(
                turn_lease.turn_store_path()).unresolved(NAME)) == 1
            store = turn_store.TurnStore(turn_lease.turn_store_path())
            old_reader = types.SimpleNamespace(agents=types.SimpleNamespace(
                retrieve=lambda *_a, **_kw: types.SimpleNamespace(
                    description="synthetic old value",
                    updated_at=datetime(2020, 1, 1, tzinfo=timezone.utc))))
            early = turn_reconcile.finish_checking(
                NAME, store=store, letta=old_reader, resolve_agent_id=lambda _: AGENT,
                letta_started_at=lambda: _CUR["restart_before_acceptance"])
            out["early_finish"] = early.result
            early_sweep = turn_reconcile.Reconciler(
                store=store, letta=old_reader, resolve_agent_id=lambda _: AGENT,
                letta_started_at=lambda: _CUR["restart_before_acceptance"])
            out["early_sweep_remaining"] = early_sweep.reconcile_being(NAME).remaining
            out["remote_active_after_recovery"] = not _CUR["remote"].done()
            try:
                with turn_lease.turn_lease(NAME, "telegram", blocking=False):
                    out["early_admitted"] = True
            except turn_lease.LeaseBusy:
                out["early_admitted"] = False
        finally:
            _CUR["remote_done"].set()
            await asyncio.wait({_CUR["remote"]}, timeout=5)
        store = turn_store.TurnStore(turn_lease.turn_store_path())
        reader = types.SimpleNamespace(agents=types.SimpleNamespace(
            retrieve=lambda *_a, **_kw: types.SimpleNamespace(
                description="synthetic settled value",
                updated_at=datetime.now(timezone.utc))))
        recovery = turn_reconcile.Reconciler(
            store=store, letta=reader, resolve_agent_id=lambda _: AGENT)
        recovery.reconcile_being(NAME)
        if method == "POST" and store.unresolved(NAME):
            # The synthetic upstream has ended. A real lost rebuild has no
            # completion token: an agent reread alone cannot clear it. A
            # process start AFTER abandonment does, as UNCERTAIN, through the
            # same check used by the sweep and the Lounge control.
            out["recompile_waits_for_confirmation"] = True
            finished = turn_reconcile.finish_checking(
                NAME, store=store, letta=reader, resolve_agent_id=lambda _: AGENT,
                letta_started_at=lambda: datetime.now(timezone.utc).timestamp())
            out["finish_checking"] = finished.result
        try:
            with turn_lease.turn_lease(NAME, "session", blocking=False):
                out["after_settlement_admitted"] = True
        except turn_lease.LeaseBusy:
            out["after_settlement_admitted"] = False
    return out


async def case_h6():
    for method, path, route in _PLAIN_ROUTES:
        for how, what in (("timeout", "the door's read of Letta's answer times "
                                      "out"),
                          ("cancelled", "the owner is cancelled after the send")):
            out = await _remote_outlives_exchange(method, path, how)
            check(f"H6 {route}, {what}: a durable pending mutation refuses "
                  "the second channel while Letta is still applying the write",
                  out["lock_free"] and out["remote_still_active"]
                  and out["second_channel_admitted"] is False
                  and out["durable"] and out["after_settlement_admitted"]
                  and out["early_finish"] == "unproven"
                  and out["early_sweep_remaining"] == 1
                  and out["remote_active_after_recovery"] and not out["early_admitted"]
                  and (method == "PATCH" or (out.get("recompile_waits_for_confirmation")
                                             and out.get("finish_checking") == "released"))
                  and len(out["unknown"]) == 1
                  and (out["status"] == 502 if how == "timeout"
                       else out.get("held_while_open") is True),
                  f"out={ {k: v for k, v in out.items() if k != 'unknown'} } "
                  f"unknown_lines={len(out['unknown'])}")


# ── I: P2-S1 — the turn door forces the streaming hard rule (§13) ─────────────
_S1_SENTINEL = "SENTINEL-S1-private-turn-words"


class _LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[tuple[int, str]] = []

    def emit(self, record):
        self.records.append((record.levelno, record.getMessage()))


async def _s1_turn(payload: bytes):
    """One caged turn whose body is `payload`. Returns (driver, the bodies the
    fake upstream received, the proxy's log lines, the lock was free after)."""
    cap = _LogCapture()
    lg = logging.getLogger("hearth.letta_proxy")
    old_level = lg.level
    lg.addHandler(cap)
    lg.setLevel(logging.DEBUG)
    try:
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
            app, locks, lease, _ = setup(
                {CID: AGENT}, [FakeStream([b'data: {"message_type": "ping"}\n\n'])])
            d = Driver(app, payload=payload).start()
            await asyncio.wait_for(d.task, 10)
            free = await poll(lambda: not locks.get(AGENT, asyncio.Lock()).locked())
            return d, list(_CUR.get("bodies", [])), list(cap.records), free
    finally:
        lg.removeHandler(cap)
        lg.setLevel(old_level)


def _sent_json(bodies):
    try:
        return json.loads(bodies[0]) if bodies else None
    except (TypeError, ValueError):
        return None


def _warnings(records):
    return [m for lvl, m in records if lvl >= logging.WARNING]


async def case_i():
    msgs = [{"role": "user", "content": _S1_SENTINEL}]

    # I1: a hand-crafted non-streaming turn (the case being closed): forced.
    d, bodies, logs, free = await _s1_turn(
        json.dumps({"messages": msgs, "streaming": False}).encode())
    sent = _sent_json(bodies)
    check("I1 streaming:false from the cage reaches Letta as streaming:true + "
          "stream_tokens:true (forced, not refused); the turn still streams",
          d.status == 200 and isinstance(sent, dict)
          and sent.get("streaming") is True and sent.get("stream_tokens") is True
          and sent.get("messages") == msgs,
          f"status={d.status} sent={sent!r}")
    forced_lines = [m for m in _warnings(logs) if "streaming" in m]
    check("I2 the forced flag writes ONE bounded warning naming the flag — "
          "never the body's words",
          len(forced_lines) == 1 and not any(_S1_SENTINEL in m for _, m in logs),
          f"warnings={_warnings(logs)!r}")

    # I3: missing flags are still forced to the bool true. Non-bools are
    # unsupported client shapes and now meet H4's content-free refusal.
    d, bodies, logs, _ = await _s1_turn(
        json.dumps({"messages": msgs}).encode())
    sent = _sent_json(bodies)
    check("I3 a body with the flags missing is forced to "
          "streaming:true, stream_tokens:true",
          d.status == 200 and isinstance(sent, dict)
          and sent.get("streaming") is True and sent.get("stream_tokens") is True,
          f"status={d.status} sent={sent!r}")

    # I4: Letta Code's own shape (already streaming) is forwarded byte for byte.
    raw = json.dumps({"messages": msgs, "streaming": True,
                      "stream_tokens": True}).encode()
    d, bodies, logs, _ = await _s1_turn(raw)
    check("I4 a body that already streams is forwarded byte-identical, with no "
          "forcing warning",
          d.status == 200 and bodies == [raw]
          and not [m for m in _warnings(logs) if "streaming" in m],
          f"status={d.status} same={bodies == [raw]} warnings={_warnings(logs)!r}")

    # I5/I6: a body that is not a JSON object is refused before any dispatch.
    for label, payload in (("not JSON at all", b"not json " + _S1_SENTINEL.encode()),
                           ("a JSON array", b'["' + _S1_SENTINEL.encode() + b'"]')):
        d, bodies, logs, free = await _s1_turn(payload)
        try:
            detail = d.body_json().get("detail", "")
        except (ValueError, AttributeError):
            detail = ""
        check(f"I5 {label} -> 400 with fixed text + ref; nothing dispatched; the "
              "lock is free; the body's words are in neither the answer nor the log",
              d.status == 400 and detail.startswith("Hands cannot send this message shape")
              and "(ref: " in detail and _S1_SENTINEL not in detail
              and _CUR["send_calls"] == 0 and free
              and not any(_S1_SENTINEL in m for _, m in logs),
              f"status={d.status} detail={detail!r} sends={_CUR['send_calls']} "
              f"free={free}")

    # Fix round 3 (Grok M1): the turn-body fields the same Bearer could send.
    flags = {"streaming": True, "stream_tokens": True}
    model_sentinel = "openai/SENTINEL-S1-model"
    for field, value in (("override_model", model_sentinel),
                         ("override_system", _S1_SENTINEL)):
        d, bodies, logs, free = await _s1_turn(
            json.dumps({"messages": msgs, **flags, field: value}).encode())
        try:
            detail = d.body_json().get("detail", "")
        except (ValueError, AttributeError):
            detail = ""
        check(f"I6 a turn carrying {field} -> 400 with content-free text + "
              "ref); nothing dispatched; the lock is free; the value is in neither "
              "the answer nor the log",
              d.status == 400 and detail.startswith("Hands cannot send this message shape")
              and "(ref: " in detail
              and _CUR["send_calls"] == 0 and free
              and not any(value in m for _, m in logs) and value not in detail,
              f"status={d.status} detail={detail!r} sends={_CUR['send_calls']}")

    # background: every Letta Code turn sends it (its request builder defaults it
    # to true), so the door PINS it false — the run must end with the stream the
    # owner drains — rather than refusing every Hands turn.
    letta_code_shape = {"messages": msgs, "streaming": True, "stream_tokens": True,
                        "include_pings": True, "background": True,
                        "client_skills": [], "client_tools": [],
                        "include_compaction_messages": True}
    d, bodies, logs, _ = await _s1_turn(json.dumps(letta_code_shape).encode())
    sent = _sent_json(bodies)
    forced_bg = [m for m in _warnings(logs) if "background" in m]
    check("I7 Letta Code's own turn shape (background: true) is forwarded with "
          "background pinned false, every other field unchanged, one warning "
          "naming the flag",
          d.status == 200 and isinstance(sent, dict)
          and sent.get("background") is False
          and {k: v for k, v in sent.items() if k != "background"}
          == {k: v for k, v in letta_code_shape.items() if k != "background"}
          and len(forced_bg) == 1,
          f"status={d.status} sent={sent!r} warnings={_warnings(logs)!r}")

    # agent_id: only this conversation's own agent may ride the body.
    d, bodies, logs, free = await _s1_turn(json.dumps(
        {"messages": msgs, **flags, "agent_id": "agent-SOMEONE-ELSE"}).encode())
    try:
        detail = d.body_json().get("detail", "")
    except (ValueError, AttributeError):
        detail = ""
    check("I8 a body agent_id that is not the conversation's agent -> 403 (fixed "
          "text + ref); nothing dispatched; the lock is free",
          d.status == 403 and "(ref: " in detail and _CUR["send_calls"] == 0 and free
          and "agent-SOMEONE-ELSE" not in detail
          and not any("agent-SOMEONE-ELSE" in m for _, m in logs),
          f"status={d.status} detail={detail!r} sends={_CUR['send_calls']}")
    own = json.dumps({"messages": msgs, **flags, "agent_id": AGENT}).encode()
    d, bodies, logs, _ = await _s1_turn(own)
    check("I9 control: a body agent_id equal to the conversation's agent is "
          "forwarded unchanged",
          d.status == 200 and bodies == [own],
          f"status={d.status} same={bodies == [own]}")


# ── J: fix round 4 — the conversation-create door (Codex confirm 3, M2) ──────
_J_MODEL = "openai/SENTINEL-J-model"


async def _create_then_turn(create_body: bytes, *, token=TOKEN):
    """The two-request sequence on ONE router: create a conversation for the
    run's agent with `create_body`, then send an ordinary turn (no override)
    to the conversation the create would have made. Returns (create driver,
    turn driver, the create bodies that reached the fake upstream, the turn
    dispatches, the proxy's log lines)."""
    cap = _LogCapture()
    lg = logging.getLogger("hearth.letta_proxy")
    old_level = lg.level
    lg.addHandler(cap)
    lg.setLevel(logging.DEBUG)
    try:
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
            app, _locks, _lease, _ = setup(
                {CID: AGENT}, [FakeStream([b'data: {"message_type": "ping"}\n\n'])])
            c = Driver(app, path="/v1/conversations/", payload=create_body,
                       token=token, query=f"agent_id={AGENT}").start()
            await asyncio.wait_for(c.task, 10)
            t = Driver(app, path=f"/v1/conversations/{NEW_CID}/messages").start()
            await asyncio.wait_for(t.task, 10)
            return (c, t, list(_CUR.get("creates", [])), _CUR["send_calls"],
                    list(cap.records))
    finally:
        lg.removeHandler(cap)
        lg.setLevel(old_level)


def _detail_of(d) -> str:
    try:
        return str(d.body_json().get("detail", ""))
    except (ValueError, AttributeError):
        return ""


async def case_j():
    letta_code = {"isolated_block_labels": ["skills"]}   # its headless create
    for field, value, mark in (
            ("model", _J_MODEL, _J_MODEL),
            ("model_settings", {"provider_type": "openai", "temperature": 0.1,
                                "note": "SENTINEL-J-settings"}, "SENTINEL-J-settings"),
            ("context_window_limit", 7654321, "7654321")):
        c, t, creates, sends, logs = await _create_then_turn(
            json.dumps({**letta_code, field: value}).encode())
        detail = _detail_of(c)
        check(f"J1 a run's create carrying {field}, then an ordinary turn: refused "
              "AT THE CREATE (403 naming the field, fixed text + ref; nothing "
              "forwarded), so the turn has no conversation (403, nothing "
              "dispatched); the value is in neither the answer nor the log",
              c.status == 403 and detail.startswith("letta_proxy:")
              and field in detail and "(ref: " in detail and mark not in detail
              and creates == [] and t.status == 403 and sends == 0
              and not any(mark in m for _, m in logs),
              f"create={c.status} detail={detail!r} forwarded={len(creates)} "
              f"turn={t.status} sends={sends}")

    raw = json.dumps(letta_code).encode()
    c, t, creates, sends, logs = await _create_then_turn(raw)
    check("J2 control: Letta Code's own create (it inherits the agent's model) "
          "is forwarded byte for byte, and the ordinary turn on the new "
          "conversation dispatches",
          c.status == 200 and creates == [raw] and t.status == 200 and sends == 1,
          f"create={c.status} same={creates == [raw]} turn={t.status} sends={sends}")

    raw = json.dumps({**letta_code, "model": None, "model_settings": None,
                      "context_window_limit": None}).encode()
    c, t, creates, sends, _ = await _create_then_turn(raw)
    # H4R2: the door takes only the keys the real client's create carries
    # (isolated_block_labels, hidden, summary). Explicit nulls for the model
    # fields were allowed before; the client never sends them, so they are now
    # refused like any other key (403, nothing forwarded). The harness shows
    # the real client's create still passes.
    check("J3 explicit nulls for the model fields are keys the client never "
          "sends: refused 403, nothing forwarded",
          c.status == 403 and creates == [],
          f"create={c.status} forwarded={len(creates)}")

    raw = json.dumps({"model": _J_MODEL}).encode()
    c, t, creates, sends, _ = await _create_then_turn(raw, token=PW)
    check("J4 the Steward override's create may still set a model (forwarded "
          "unchanged — today's behaviour)",
          c.status == 200 and creates == [raw],
          f"create={c.status} same={creates == [raw]}")

    for label, payload in (("not JSON at all", b"not json"),
                           ("a JSON array", b'["model"]')):
        c, t, creates, sends, _ = await _create_then_turn(payload)
        detail = _detail_of(c)
        check(f"J5 a run's create body that is {label} -> 400, fixed text + ref; "
              "nothing forwarded",
              c.status == 400 and detail.startswith("letta_proxy:")
              and "(ref: " in detail and creates == [],
              f"create={c.status} detail={detail!r} forwarded={len(creates)}")
    c, t, creates, sends, _ = await _create_then_turn(b"")
    check("J6 a run's create with an empty body still forwards (nothing to "
          "inherit around)",
          c.status == 200 and creates == [b""],
          f"create={c.status} forwarded={creates!r}")


async def main() -> int:
    for name, case in [("A disconnect mid-drain", case_a),
                       ("B pre-first-byte disconnect", case_b),
                       ("C rapid double-request", case_c),
                       ("D owner cancelled mid-drain", case_d),
                       ("D2 aclose raises mid-teardown", case_d2),
                       ("E idle-timeout release", case_e),
                       ("F busy contract byte-preserved", case_f),
                       ("G shared lock + holder=hands", case_g),
                       ("H lease fail-closed (HR-002)", case_h),
                       ("H2 plain routes never strand the lock (I5)", case_h2),
                       ("H3 plain routes are owned (I5, second half)", case_h3),
                       ("H4 an unwanted plain job is dropped before dispatch",
                        case_h4),
                       ("H5 shutdown drains a plain job already sent", case_h5),
                       ("H6 durable admission outlives the door's exchange", case_h6),
                       ("I streaming hard rule (P2-S1)", case_i),
                       ("J conversation-create door (fix round 4)", case_j)]:
        print(f"case {name}")
        await case()
    print()
    if _failures:
        print(f"FAIL — {len(_failures)} check(s): {_failures}")
        return 1
    print("ALL PASS — proxy turn ownership tracks the run, not the connection.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
