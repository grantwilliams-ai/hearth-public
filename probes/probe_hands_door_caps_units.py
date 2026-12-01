#!/usr/bin/env python3
"""R07 and R10: bound the Hands door's response bytes, and say why a budget ended a run.

A slow client and a gone client are fakes that stop after a fixed number of
bytes. Neither is an endless producer. The old door queues every byte of one
turn and reads a non-streaming body whole; these checks fail there and pass
once delivery is bounded and a disconnected client’s bytes are discarded.
The remote turn is still drained, and the lock is still held until it ends.
"""
from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import sys
import types
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import httpx
import letta_proxy as door
from fastapi import FastAPI

AGENT = "agent-synthetic-door"
TOKEN = "tok-synthetic-door"
CID = "conv-synthetic-door"
BODY = json.dumps({
    "messages": [{"role": "user", "content": "ok"}],
    "streaming": True,
    "stream_tokens": True,
}).encode()


def _frame(text: str) -> bytes:
    payload = json.dumps({"message_type": "assistant_message", "content": text})
    return f"data: {payload}\n\n".encode()


def _wire_json(payload, status=200):
    body = json.dumps(payload).encode()

    class _Wire:
        status_code = status
        headers = {"content-type": "application/json"}

        async def aiter_raw(self):
            if body:
                yield body

        async def aclose(self):
            return None

    return _Wire()


def _is_turn_post(req) -> bool:
    return (getattr(req, "method", "") == "POST"
            and str(getattr(req, "url", "")).rstrip("/").endswith("/messages"))


class _Lease:
    class LeaseBusy(Exception):
        pass

    def __init__(self) -> None:
        self.enters = 0
        self.exits = 0

    def resolve_being(self, aid):
        return "synthetic-home" if aid == AGENT else None

    def set_floor(self, name):
        return None

    def lease_busy(self, name):
        return False

    def turn_lease(self, name, holder, *, blocking=True):
        outer = self

        class _CM:
            def __enter__(self):
                outer.enters += 1
                return self

            def __exit__(self, *exc):
                outer.exits += 1
                return False

        return _CM()


class _FixedStream(httpx.AsyncByteStream):
    """Yields a fixed list, then stops. Counts how many chunks were pulled."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)
        self.yielded = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.yielded += 1
            yield chunk

    async def aclose(self) -> None:
        return None


class DoorCapTests(unittest.TestCase):
    def _router(self, client_cls, lease=None):
        locks: dict = {}

        def get_lock(aid):
            return locks.setdefault(aid, asyncio.Lock())

        router = door.create_letta_proxy_router(
            get_lock, lambda s: s, "http://up.test", "synthetic-password",
            agent_for_token=lambda t: AGENT if t == TOKEN else None,
            lease=lease)
        return router, locks

    def test_slow_client_ends_delivery_and_still_drains(self):
        frames = [_frame(f"part-{i}") for i in range(3)] + [_frame("BACKLOG-TAIL")]
        produced = asyncio.Event()
        pulled = {"n": 0}
        wire: list[bytes] = []

        class Upstream:
            status_code = 200

            async def aiter_raw(self):
                for chunk in frames:
                    pulled["n"] += 1
                    yield chunk
                produced.set()

            async def aclose(self):
                return None

        class Client:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None):
                return types.SimpleNamespace(
                    status_code=200, json=lambda: {"agent_id": AGENT})

            def build_request(self, method, url, content=None, headers=None):
                return types.SimpleNamespace(
                    method=method, url=url, content=content, headers=headers)

            async def send(self, req, stream=False):
                if not _is_turn_post(req):
                    return _wire_json({"agent_id": AGENT})
                return Upstream()

            async def aclose(self):
                return None

        lease = _Lease()

        async def scenario():
            router, locks = self._router(Client, lease)
            app = FastAPI()
            app.include_router(router)
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": BODY, "more_body": False}
                await asyncio.Event().wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message.get("type") == "http.response.body":
                    await produced.wait()
                    body = message.get("body") or b""
                    if body:
                        wire.append(body)

            path = f"/v1/conversations/{CID}/messages"
            request = asyncio.create_task(app(
                {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": path, "raw_path": path.encode(), "root_path": "",
                 "query_string": b"",
                 "headers": [(b"content-type", b"application/json"),
                             (b"authorization", b"Bearer " + TOKEN.encode())],
                 "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8096)},
                receive, send))
            await asyncio.wait_for(request, 5)
            owners = [t for t in asyncio.all_tasks()
                      if str(getattr(t.get_coro(), "__qualname__", "")).endswith("_own_stream")]
            if owners and not owners[0].done():
                await asyncio.wait_for(owners[0], 5)
            return locks.get(AGENT)

        with mock.patch.object(door.httpx, "AsyncClient", Client), \
                mock.patch.object(door, "_RESPONSE_CAP", 80, create=True), \
                mock.patch.object(door.logger, "disabled", True):
            lock = asyncio.run(scenario())
        joined = b"".join(wire)
        self.assertNotIn(b"BACKLOG-TAIL", joined,
                         f"slow client was handed the whole turn ({len(joined)} bytes)")
        self.assertIn(b"door's limit", joined)
        self.assertEqual(pulled["n"], len(frames), "the remote turn was not drained")
        self.assertFalse(lock.locked(), "the turn lock was released early or leaked")
        self.assertEqual((lease.enters, lease.exits), (1, 1))

    def test_a_client_that_keeps_reading_is_not_capped(self):
        frames = []
        for i in range(5):
            text = f"n{i}" + "x" * 8
            frame = _frame(text)
            self.assertEqual(len(frame), 70, len(frame))
            frames.append(frame)
        wire: list[bytes] = []
        reading = asyncio.Event()

        class Upstream:
            status_code = 200

            async def aiter_raw(self):
                yield frames[0]
                await reading.wait()
                for chunk in frames[1:]:
                    await asyncio.sleep(0)
                    yield chunk

            async def aclose(self):
                return None

        class Client:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None):
                return types.SimpleNamespace(
                    status_code=200, json=lambda: {"agent_id": AGENT})

            def build_request(self, method, url, content=None, headers=None):
                return types.SimpleNamespace(
                    method=method, url=url, content=content, headers=headers)

            async def send(self, req, stream=False):
                if not _is_turn_post(req):
                    return _wire_json({"agent_id": AGENT})
                return Upstream()

            async def aclose(self):
                return None

        lease = _Lease()

        async def scenario():
            router, locks = self._router(Client, lease)
            app = FastAPI()
            app.include_router(router)
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": BODY, "more_body": False}
                await asyncio.Event().wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message.get("type") == "http.response.body":
                    body = message.get("body") or b""
                    if body:
                        wire.append(body)
                        reading.set()

            path = f"/v1/conversations/{CID}/messages"
            request = asyncio.create_task(app(
                {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": path, "raw_path": path.encode(), "root_path": "",
                 "query_string": b"",
                 "headers": [(b"content-type", b"application/json"),
                             (b"authorization", b"Bearer " + TOKEN.encode())],
                 "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8096)},
                receive, send))
            await asyncio.wait_for(request, 5)
            owners = [t for t in asyncio.all_tasks()
                      if str(getattr(t.get_coro(), "__qualname__", "")).endswith("_own_stream")]
            if owners and not owners[0].done():
                await asyncio.wait_for(owners[0], 5)
            return locks.get(AGENT)

        with mock.patch.object(door.httpx, "AsyncClient", Client), \
                mock.patch.object(door, "_RESPONSE_CAP", 80, create=True), \
                mock.patch.object(door.logger, "disabled", True):
            lock = asyncio.run(scenario())
        joined = b"".join(wire)
        for frame in frames:
            self.assertIn(frame, joined)
        self.assertNotIn(b"door's limit", joined)
        self.assertFalse(lock.locked())
        self.assertEqual(lease.exits, 1)

    def test_gone_client_discards_delivery_and_keeps_the_turn(self):
        first = _frame("hello")
        sentinel = _frame("GONE-SENTINEL")
        first_out = asyncio.Event()
        go = asyncio.Event()
        drained = asyncio.Event()
        held = {"at_sentinel": None}
        queued: list = []
        real_put = asyncio.Queue.put_nowait

        def spy(queue, item):
            queued.append(item)
            return real_put(queue, item)

        class Upstream:
            status_code = 200

            async def aiter_raw(self):
                yield first
                first_out.set()
                await go.wait()
                held["at_sentinel"] = lease.enters == 1 and lease.exits == 0
                yield sentinel
                drained.set()

            async def aclose(self):
                return None

        class Client:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None):
                return types.SimpleNamespace(
                    status_code=200, json=lambda: {"agent_id": AGENT})

            def build_request(self, method, url, content=None, headers=None):
                return types.SimpleNamespace(
                    method=method, url=url, content=content, headers=headers)

            async def send(self, req, stream=False):
                if not _is_turn_post(req):
                    return _wire_json({"agent_id": AGENT})
                return Upstream()

            async def aclose(self):
                return None

        lease = _Lease()
        started = asyncio.Event()

        async def scenario():
            router, locks = self._router(Client, lease)
            app = FastAPI()
            app.include_router(router)
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": BODY, "more_body": False}
                await asyncio.Event().wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message.get("type") == "http.response.body" and message.get("body"):
                    started.set()

            path = f"/v1/conversations/{CID}/messages"
            request = asyncio.create_task(app(
                {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": path, "raw_path": path.encode(), "root_path": "",
                 "query_string": b"",
                 "headers": [(b"content-type", b"application/json"),
                             (b"authorization", b"Bearer " + TOKEN.encode())],
                 "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8096)},
                receive, send))
            try:
                await asyncio.wait_for(started.wait(), 5)
                request.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(request, 2)
            finally:
                go.set()
            await asyncio.wait_for(drained.wait(), 5)
            owners = [t for t in asyncio.all_tasks()
                      if str(getattr(t.get_coro(), "__qualname__", "")).endswith("_own_stream")]
            if owners and not owners[0].done():
                await asyncio.wait_for(owners[0], 5)
            return locks.get(AGENT)

        with mock.patch.object(door.httpx, "AsyncClient", Client), \
                mock.patch.object(asyncio.Queue, "put_nowait", spy), \
                mock.patch.object(door.logger, "disabled", True):
            lock = asyncio.run(scenario())
        kept = b"".join(item for item in queued if isinstance(item, (bytes, bytearray)))
        self.assertNotIn(b"GONE-SENTINEL", kept,
                         "a gone client’s later bytes were still queued")
        self.assertTrue(held["at_sentinel"], "ownership was released before the turn ended")
        self.assertTrue(drained.is_set())
        self.assertFalse(lock.locked())
        self.assertEqual(lease.exits, 1)

    def test_gone_while_send_is_blocked_discards_later_bytes(self):
        first = _frame("hello")
        sentinel = _frame("GONE-SENTINEL")
        blocked = asyncio.Event()
        go = asyncio.Event()
        drained = asyncio.Event()
        queued: list = []
        real_put = asyncio.Queue.put_nowait

        def spy(queue, item):
            queued.append(item)
            return real_put(queue, item)

        class Upstream:
            status_code = 200

            async def aiter_raw(self):
                yield first
                await go.wait()
                yield sentinel
                drained.set()

            async def aclose(self):
                return None

        class Client:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None):
                return types.SimpleNamespace(
                    status_code=200, json=lambda: {"agent_id": AGENT})

            def build_request(self, method, url, content=None, headers=None):
                return types.SimpleNamespace(
                    method=method, url=url, content=content, headers=headers)

            async def send(self, req, stream=False):
                if not _is_turn_post(req):
                    return _wire_json({"agent_id": AGENT})
                return Upstream()

            async def aclose(self):
                return None

        lease = _Lease()

        async def scenario():
            router, locks = self._router(Client, lease)
            app = FastAPI()
            app.include_router(router)
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": BODY, "more_body": False}
                await asyncio.Event().wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message.get("type") == "http.response.body" and message.get("body"):
                    blocked.set()
                    await asyncio.Event().wait()

            path = f"/v1/conversations/{CID}/messages"
            request = asyncio.create_task(app(
                {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": path, "raw_path": path.encode(), "root_path": "",
                 "query_string": b"",
                 "headers": [(b"content-type", b"application/json"),
                             (b"authorization", b"Bearer " + TOKEN.encode())],
                 "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8096)},
                receive, send))
            await asyncio.wait_for(blocked.wait(), 5)
            request.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(request, 2)
            go.set()
            await asyncio.wait_for(drained.wait(), 5)
            owners = [t for t in asyncio.all_tasks()
                      if str(getattr(t.get_coro(), "__qualname__", "")).endswith("_own_stream")]
            if owners and not owners[0].done():
                await asyncio.wait_for(owners[0], 5)
            return locks.get(AGENT)

        with mock.patch.object(door.httpx, "AsyncClient", Client), \
                mock.patch.object(asyncio.Queue, "put_nowait", spy), \
                mock.patch.object(door.logger, "disabled", True):
            lock = asyncio.run(scenario())
        kept = b"".join(item for item in queued if isinstance(item, (bytes, bytearray)))
        self.assertNotIn(b"GONE-SENTINEL", kept,
                         "a client gone while send was blocked still queued later bytes")
        self.assertFalse(lock.locked())
        self.assertEqual(lease.exits, 1)

    def test_cancel_before_headers_does_not_keep_later_bytes(self):
        sentinel = _frame("GONE-SENTINEL")
        started = asyncio.Event()
        release = asyncio.Event()
        drained = asyncio.Event()
        held = {"at_sentinel": None}
        queued: list = []
        real_put = asyncio.Queue.put_nowait

        def spy(queue, item):
            queued.append(item)
            return real_put(queue, item)

        class Upstream:
            status_code = 200

            async def aiter_raw(self):
                held["at_sentinel"] = lease.enters == 1 and lease.exits == 0
                yield sentinel
                drained.set()

            async def aclose(self):
                return None

        class Client:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None):
                return types.SimpleNamespace(
                    status_code=200, json=lambda: {"agent_id": AGENT})

            def build_request(self, method, url, content=None, headers=None):
                return types.SimpleNamespace(
                    method=method, url=url, content=content, headers=headers)

            async def send(self, req, stream=False):
                if not _is_turn_post(req):
                    return _wire_json({"agent_id": AGENT})
                started.set()
                await release.wait()
                return Upstream()

            async def aclose(self):
                return None

        lease = _Lease()

        async def scenario():
            router, locks = self._router(Client, lease)
            app = FastAPI()
            app.include_router(router)
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": BODY, "more_body": False}
                await asyncio.Event().wait()
                return {"type": "http.disconnect"}

            async def send(message):
                return None

            path = f"/v1/conversations/{CID}/messages"
            request = asyncio.create_task(app(
                {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": path, "raw_path": path.encode(), "root_path": "",
                 "query_string": b"",
                 "headers": [(b"content-type", b"application/json"),
                             (b"authorization", b"Bearer " + TOKEN.encode())],
                 "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8096)},
                receive, send))
            await asyncio.wait_for(started.wait(), 5)
            request.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(request, 2)
            release.set()
            await asyncio.wait_for(drained.wait(), 5)
            owners = [t for t in asyncio.all_tasks()
                      if str(getattr(t.get_coro(), "__qualname__", "")).endswith("_own_stream")]
            if owners and not owners[0].done():
                await asyncio.wait_for(owners[0], 5)
            return locks.get(AGENT)

        with mock.patch.object(door.httpx, "AsyncClient", Client), \
                mock.patch.object(asyncio.Queue, "put_nowait", spy), \
                mock.patch.object(door.logger, "disabled", True):
            lock = asyncio.run(scenario())
        kept = b"".join(item for item in queued if isinstance(item, (bytes, bytearray)))
        self.assertNotIn(b"GONE-SENTINEL", kept,
                         "a client cancelled before headers still queued later bytes")
        self.assertTrue(held["at_sentinel"], "ownership was released before the turn ended")
        self.assertFalse(lock.locked())
        self.assertEqual(lease.exits, 1)

    def _plain(self, stream, *, headers=None):
        transport_stream = stream

        class Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return httpx.Response(
                    200, headers=headers, stream=transport_stream)

        real = httpx.AsyncClient

        def factory(*a, **k):
            k = dict(k)
            k["transport"] = Transport()
            return real(*a, **k)

        async def scenario():
            router, _locks = self._router(factory)
            app = FastAPI()
            app.include_router(router)
            # The door's client class is patched; this caller must stay the
            # real one or it would hit the upstream fake instead of the app.
            async with real(transport=httpx.ASGITransport(app=app),
                            base_url="http://door") as client:
                return await client.get("/v1/health")

        with mock.patch.object(door.httpx, "AsyncClient", factory), \
                mock.patch.object(door, "_RESPONSE_CAP", 50, create=True), \
                mock.patch.object(door.logger, "disabled", True):
            return asyncio.run(scenario())

    def test_nonstreaming_read_stops_at_the_cap(self):
        chunks = [b"a" * 40, b"b" * 40, b"TAIL" + b"c" * 36]
        stream = _FixedStream(chunks)
        response = self._plain(stream)
        self.assertEqual(
            (response.status_code, stream.yielded), (502, 2),
            f"status={response.status_code} yielded={stream.yielded} "
            f"body={response.content[:120]!r}")
        self.assertNotIn(b"TAIL", response.content)
        self.assertNotIn(b"a" * 40, response.content)

    def test_a_body_within_the_cap_is_relayed(self):
        stream = _FixedStream([b"ok-body"])
        response = self._plain(stream)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok-body")
        self.assertEqual(stream.yielded, 1)

    def test_declared_oversize_is_not_read(self):
        stream = _FixedStream([b"x" * 30, b"y" * 30])
        response = self._plain(stream, headers={"content-length": "1000"})
        self.assertEqual(
            (response.status_code, stream.yielded), (502, 0),
            f"status={response.status_code} yielded={stream.yielded}")
        self.assertNotIn(b"xxx", response.content)

    def test_gzip_json_is_decoded_not_relayed_raw(self):
        """A capped read must not hand gzip bytes to a JSON client."""
        raw = b'{"ok":true}'
        gz = gzip.compress(raw)
        self.assertLess(len(gz), 50)
        stream = _FixedStream([gz])
        response = self._plain(stream, headers={
            "content-type": "application/json",
            "content-encoding": "gzip",
        })
        self.assertEqual(response.status_code, 200, response.content[:80])
        self.assertEqual(response.content, raw)
        self.assertIsNone(response.headers.get("content-encoding"))
        self.assertFalse(response.content.startswith(b"\x1f\x8b"))
        self.assertEqual(stream.yielded, 1)

    def test_gzip_that_decodes_over_the_cap_is_not_kept(self):
        plain = b"z" * 80
        gz = gzip.compress(plain)
        self.assertLess(len(gz), 50)
        self.assertGreater(len(plain), 50)
        stream = _FixedStream([gz, b"TAIL-NOT-READ"])
        response = self._plain(stream, headers={
            "content-type": "application/json",
            "content-encoding": "gzip",
        })
        self.assertEqual(response.status_code, 502, response.content[:80])
        self.assertNotIn(plain[:20], response.content)
        self.assertFalse(response.content.startswith(b"\x1f\x8b"))
        self.assertEqual(stream.yielded, 1)

    def test_unknown_encoding_is_refused_without_reading(self):
        body = b'{"ok":true}'
        stream = _FixedStream([body, b"tail"])
        response = self._plain(stream, headers={
            "content-type": "application/json",
            "content-encoding": "mystery",
        })
        self.assertEqual(response.status_code, 502, response.content[:80])
        self.assertNotEqual(response.content, body)
        self.assertNotIn(b"ok", response.content)
        self.assertEqual(stream.yielded, 0)

    def test_deflate_json_is_decoded(self):
        raw = b'{"ok":true}'
        comp = zlib.compress(raw)
        self.assertLess(len(comp), 50)
        stream = _FixedStream([comp])
        response = self._plain(stream, headers={
            "content-type": "application/json",
            "content-encoding": "deflate",
        })
        self.assertEqual(response.status_code, 200, response.content[:80])
        self.assertEqual(response.content, raw)

    def test_gzip_agent_row_is_decoded_json(self):
        row = json.dumps({"id": AGENT, "name": "synthetic-home"}).encode()
        gz = gzip.compress(row)
        stream = _FixedStream([gz])

        class Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json",
                             "content-encoding": "gzip"},
                    stream=stream)

        real = httpx.AsyncClient

        def factory(*a, **k):
            k = dict(k)
            k["transport"] = Transport()
            return real(*a, **k)

        async def scenario():
            router, _locks = self._router(factory)
            app = FastAPI()
            app.include_router(router)
            async with real(transport=httpx.ASGITransport(app=app),
                            base_url="http://door") as client:
                return await client.get(
                    f"/v1/agents/{AGENT}",
                    headers={"authorization": f"Bearer {TOKEN}"})

        with mock.patch.object(door.httpx, "AsyncClient", factory), \
                mock.patch.object(door.logger, "disabled", True):
            response = asyncio.run(scenario())
        self.assertEqual(response.status_code, 200, response.content[:160])
        self.assertIn(AGENT.encode(), response.content)
        self.assertFalse(response.content.startswith(b"\x1f\x8b"))

    def test_gzip_conversation_read_still_starts_the_turn(self):
        conv = gzip.compress(json.dumps({"agent_id": AGENT}).encode())
        frame = _frame("hello")

        class Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                path = request.url.path
                if path.rstrip("/").endswith(f"/conversations/{CID}"):
                    return httpx.Response(
                        200,
                        headers={"content-type": "application/json",
                                 "content-encoding": "gzip"},
                        stream=_FixedStream([conv]))
                if path.endswith("/messages"):
                    return httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        stream=_FixedStream([frame]))
                return httpx.Response(404, stream=_FixedStream([b"nope"]))

        real = httpx.AsyncClient

        def factory(*a, **k):
            k = dict(k)
            k["transport"] = Transport()
            return real(*a, **k)

        lease = _Lease()

        async def scenario():
            router, locks = self._router(factory, lease)
            app = FastAPI()
            app.include_router(router)
            async with real(transport=httpx.ASGITransport(app=app),
                            base_url="http://door") as client:
                response = await asyncio.wait_for(client.post(
                    f"/v1/conversations/{CID}/messages",
                    content=BODY,
                    headers={"authorization": f"Bearer {TOKEN}",
                             "content-type": "application/json"}), 5)
                return response.status_code, response.content, locks.get(AGENT)

        with mock.patch.object(door.httpx, "AsyncClient", factory), \
                mock.patch.object(door.logger, "disabled", True):
            status, body, lock = asyncio.run(scenario())
        self.assertEqual(status, 200, body[:200])
        self.assertIn(b"hello", body)
        self.assertFalse(body.startswith(b"\x1f\x8b"))
        self.assertFalse(lock.locked())
        self.assertEqual(lease.exits, 1)


class DecoderTrailTests(unittest.TestCase):
    """A finished gzip or deflate member must not keep later wire bytes."""

    def test_trailing_chunks_are_refused_and_not_retained(self):
        decoder = door._BoundedDecoder("gzip")
        kept = bytearray()
        body = gzip.compress(b'{"ok":true}')
        self.assertTrue(decoder.absorb(body, kept, 50))
        self.assertEqual(bytes(kept), b'{"ok":true}')
        refused = [decoder.absorb(b"x" * 20, kept, 50) for _ in range(4)]
        self.assertEqual(refused, [False, False, False, False])
        self.assertEqual(bytes(kept), b'{"ok":true}')
        self.assertEqual(len(decoder._dec.unused_data), 0)

    def test_trailing_bytes_in_the_same_chunk_are_refused(self):
        decoder = door._BoundedDecoder("gzip")
        kept = bytearray()
        blob = gzip.compress(b'{"ok":true}') + (b"x" * 20)
        self.assertFalse(decoder.absorb(blob, kept, 50))
        self.assertNotIn(b"x", bytes(kept))
        self.assertEqual(len(decoder._dec.unused_data), 0)
        self.assertFalse(decoder.absorb(b"y" * 20, kept, 50))
        self.assertEqual(len(decoder._dec.unused_data), 0)

    def test_a_second_gzip_member_is_refused(self):
        decoder = door._BoundedDecoder("gzip")
        kept = bytearray()
        blob = gzip.compress(b'{"ok":') + gzip.compress(b'true}')
        self.assertFalse(decoder.absorb(blob, kept, 50))
        self.assertNotEqual(bytes(kept), b'{"ok":')
        self.assertEqual(len(decoder._dec.unused_data), 0)

    def test_an_unfinished_gzip_stream_is_refused_at_finish(self):
        decoder = door._BoundedDecoder("gzip")
        kept = bytearray()
        body = gzip.compress(b'{"ok":true}')[:-5]
        self.assertTrue(decoder.absorb(body, kept, 50))
        self.assertFalse(decoder.finish(kept, 50))

    def test_trailing_deflate_chunks_are_not_retained(self):
        decoder = door._BoundedDecoder("deflate")
        kept = bytearray()
        body = zlib.compress(b'{"ok":true}')
        self.assertTrue(decoder.absorb(body, kept, 50))
        self.assertEqual(bytes(kept), b'{"ok":true}')
        self.assertFalse(decoder.absorb(b"x" * 20, kept, 50))
        self.assertEqual(bytes(kept), b'{"ok":true}')
        self.assertEqual(len(decoder._dec.unused_data), 0)

    def test_a_split_gzip_member_still_decodes(self):
        raw = b'{"ok":true}'
        body = gzip.compress(raw)
        decoder = door._BoundedDecoder("gzip")
        kept = bytearray()
        mid = len(body) // 2
        self.assertTrue(decoder.absorb(body[:mid], kept, 50))
        self.assertTrue(decoder.absorb(body[mid:], kept, 50))
        self.assertTrue(decoder.finish(kept, 50))
        self.assertEqual(bytes(kept), raw)
        self.assertEqual(len(decoder._dec.unused_data), 0)

    def test_a_trailing_chunk_stops_the_capped_read(self):
        body = gzip.compress(b'{"ok":true}')
        stream = _FixedStream([body, b"x" * 20, b"y" * 20, b"TAIL"])
        response = DoorCapTests()._plain(stream, headers={
            "content-type": "application/json",
            "content-encoding": "gzip",
        })
        self.assertEqual(response.status_code, 502, response.content[:80])
        self.assertNotIn(b"ok", response.content)
        self.assertNotIn(b"TAIL", response.content)
        self.assertEqual(stream.yielded, 2)


class ExchangeInterfaceTests(unittest.TestCase):
    def test_a_non_httpx_client_is_read_through_send(self):
        pulled = {"n": 0}
        chunks = [b"a" * 40, b"b" * 40, b"TAIL"]

        class Response:
            status_code = 200
            headers = {"content-type": "application/json"}

            async def aiter_raw(self):
                for chunk in chunks:
                    pulled["n"] += 1
                    yield chunk

            async def aclose(self):
                return None

        class Client:
            def build_request(self, method, url, content=None, headers=None):
                return types.SimpleNamespace(
                    method=method, url=url, content=content, headers=headers)

            async def send(self, request, stream=False):
                return Response()

        async def scenario():
            with mock.patch.object(door, "_RESPONSE_CAP", 50, create=True):
                return await door._exchange(Client(), "GET", "http://up.test/v1/health")

        result = asyncio.run(scenario())
        self.assertTrue(getattr(result, "too_big", False), type(result))
        self.assertEqual(pulled["n"], 2)
        self.assertEqual(result.content, b"")


class PreflightCapTests(unittest.TestCase):
    """The tools page and the pre-send image are capped reads too."""

    def test_preflight_reads_stop_at_the_cap(self):
        from fastapi.testclient import TestClient

        pulled = {"tools": 0, "image": 0}
        chunks = [b"a" * 40, b"b" * 40, b"TAIL" + b"c" * 36]

        class Stream(httpx.AsyncByteStream):
            def __init__(self, key: str) -> None:
                self.key = key

            async def __aiter__(self):
                for chunk in chunks:
                    pulled[self.key] += 1
                    yield chunk

            async def aclose(self) -> None:
                return None

        class Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                path = request.url.path
                if request.method == "GET" and path.endswith("/tools"):
                    return httpx.Response(200, stream=Stream("tools"))
                if request.method == "GET" and "/agents/" in path:
                    return httpx.Response(200, stream=Stream("image"))
                return httpx.Response(
                    200, json={"id": AGENT},
                    headers={"content-type": "application/json"})

        real = httpx.AsyncClient

        def factory(*a, **k):
            k = dict(k)
            k["transport"] = Transport()
            return real(*a, **k)

        locks: dict = {}

        def get_lock(aid):
            return locks.setdefault(aid, asyncio.Lock())

        router = door.create_letta_proxy_router(
            get_lock, lambda s: s, "http://up.test", "synthetic-password",
            lease=_Lease())
        app = FastAPI()
        app.include_router(router)
        header = {"Authorization": "Bearer synthetic-password"}
        with mock.patch.object(door.httpx, "AsyncClient", factory), \
                mock.patch.object(door, "_RESPONSE_CAP", 50, create=True), \
                mock.patch.object(door.logger, "disabled", True):
            client = TestClient(app)
            client.patch(f"/v1/agents/{AGENT}", json={"tool_ids": ["t-synthetic"]},
                         headers=header)
            client.patch(f"/v1/agents/{AGENT}", json={"description": "x"},
                         headers=header)
        self.assertEqual(pulled["tools"], 2, pulled)
        self.assertEqual(pulled["image"], 2, pulled)
        self.assertLess(pulled["tools"], len(chunks))
        self.assertLess(pulled["image"], len(chunks))


class BacklogTests(unittest.TestCase):
    def test_mark_gone_drops_the_backlog_at_once(self):
        queue = asyncio.Queue()
        delivery = door._Delivery(queue, object(), 80, "who=synthetic")
        delivery.admit(b"x" * 40)
        delivery.admit(b"y" * 40)
        self.assertEqual(delivery.backlog, 80)
        self.assertEqual(queue.qsize(), 2)
        delivery.mark_gone()
        self.assertTrue(delivery.gone)
        self.assertEqual(delivery.backlog, 0)
        self.assertTrue(queue.empty())
        delivery.admit(b"z" * 10)
        self.assertTrue(queue.empty())
        self.assertEqual(delivery.backlog, 0)


class FrameBufferTests(unittest.TestCase):
    """R07: the SSE splitter must not hold an unfinished frame without a cap."""

    def _relay(self, cap=50, *, gone=False, ended=False, observer=None):
        queue = asyncio.Queue()
        end = object()
        delivery = door._Delivery(queue, end, cap, "who=synthetic")
        if gone:
            delivery.mark_gone()
        if ended:
            delivery.ended = True
        relay = door._Relay(queue, ok=True, who="who=synthetic",
                            observer=observer, delivery=delivery)
        return relay, delivery, queue, end

    def test_unterminated_frame_does_not_grow_past_the_cap(self):
        relay, delivery, queue, end = self._relay()
        for _ in range(4):
            relay.put(b"x" * 20)
        self.assertLessEqual(len(relay._filter._buf), 50)
        self.assertNotIn(b"x" * 20, bytes(relay._filter._buf))
        self.assertTrue(delivery.ended)
        held = b"".join(item for item in list(queue._queue)
                        if isinstance(item, (bytes, bytearray)))
        self.assertIn(b"door's limit", held)
        self.assertNotIn(b"xxxx", held)
        self.assertIn(end, list(queue._queue))

    def test_unterminated_frame_is_capped_after_the_client_is_gone(self):
        relay, delivery, queue, _end = self._relay(gone=True)
        for _ in range(4):
            relay.put(b"x" * 20)
        self.assertLessEqual(len(relay._filter._buf), 50)
        self.assertNotIn(b"x" * 20, bytes(relay._filter._buf))
        self.assertEqual(delivery.backlog, 0)
        self.assertTrue(queue.empty())

    def test_unterminated_frame_is_capped_after_delivery_ended(self):
        relay, _delivery, queue, _end = self._relay(ended=True)
        for _ in range(4):
            relay.put(b"x" * 20)
        self.assertLessEqual(len(relay._filter._buf), 50)
        self.assertNotIn(b"x" * 20, bytes(relay._filter._buf))
        self.assertTrue(queue.empty())

    def test_a_later_frame_is_observed_but_not_delivered(self):
        seen = {"errors": 0, "events": []}

        class Obs:
            def error(self, run_id):
                seen["errors"] += 1

            def event(self, obj):
                seen["events"].append(obj)

        relay, delivery, queue, _end = self._relay(cap=80, observer=Obs())
        later = _frame("later")
        self.assertLess(len(later), 80)
        relay.put(b"x" * 100)
        relay.put(b"\n\n" + later)
        self.assertGreaterEqual(seen["errors"], 1)
        self.assertEqual([obj.get("content") for obj in seen["events"]],
                         ["later"])
        held = b"".join(item for item in list(queue._queue)
                        if isinstance(item, (bytes, bytearray)))
        self.assertIn(b"door's limit", held)
        self.assertNotIn(b"later", held)
        self.assertTrue(delivery.ended)
        self.assertLessEqual(len(relay._filter._buf), 80)

    def test_a_later_frame_in_the_same_chunk_is_not_delivered(self):
        seen = {"errors": 0, "events": []}

        class Obs:
            def error(self, run_id):
                seen["errors"] += 1

            def event(self, obj):
                seen["events"].append(obj)

        relay, delivery, queue, end = self._relay(cap=80, observer=Obs())
        stop = b"data: " + json.dumps({
            "message_type": "stop_reason",
            "stop_reason": "end_turn",
        }).encode() + b"\n\n"
        self.assertLess(len(stop), 80)
        relay.put(b"x" * 100 + b"\n\n" + stop)
        relay.close()
        self.assertGreaterEqual(seen["errors"], 1)
        self.assertEqual(
            [obj.get("message_type") for obj in seen["events"]],
            ["stop_reason"])
        items = list(queue._queue)
        bodies = [item for item in items
                  if isinstance(item, (bytes, bytearray))]
        self.assertEqual(len(bodies), 1, bodies)
        self.assertIn(b"door's limit", bodies[0])
        self.assertNotIn(b"stop_reason", bodies[0])
        self.assertNotIn(b"end_turn", bodies[0])
        self.assertIs(items[-1], end)
        self.assertTrue(delivery.ended)

    def test_a_frame_before_overflow_in_the_same_chunk_is_still_delivered(self):
        relay, _delivery, queue, end = self._relay(cap=80)
        early = _frame("early")
        stop = b"data: " + json.dumps({
            "message_type": "stop_reason",
            "stop_reason": "end_turn",
        }).encode() + b"\n\n"
        self.assertLess(len(early) + len(stop), 160)
        relay.put(early + (b"x" * 100) + b"\n\n" + stop)
        relay.close()
        items = list(queue._queue)
        bodies = [item for item in items
                  if isinstance(item, (bytes, bytearray))]
        joined = b"".join(bodies)
        self.assertIn(b"early", joined)
        self.assertNotIn(b"stop_reason", joined)
        self.assertIn(b"door's limit", joined)
        self.assertLess(joined.index(b"early"), joined.index(b"door's limit"))
        self.assertIs(items[-1], end)

    def test_a_frame_under_the_cap_is_still_relayed(self):
        frame = _frame("ok")
        self.assertLess(len(frame), 80)
        relay, delivery, queue, _end = self._relay(cap=80)
        relay.put(frame)
        self.assertFalse(delivery.ended)
        self.assertEqual(queue.get_nowait(), frame)
        self.assertEqual(len(relay._filter._buf), 0)


class LogReasonTests(unittest.TestCase):
    """A refusal's log line names the cause, not a neighbouring one."""

    def _health(self, stream, headers):
        class Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return httpx.Response(200, headers=headers, stream=stream)

        real = httpx.AsyncClient

        def factory(*a, **k):
            k = dict(k)
            k["transport"] = Transport()
            return real(*a, **k)

        async def scenario():
            router, _locks = DoorCapTests()._router(factory)
            app = FastAPI()
            app.include_router(router)
            async with real(transport=httpx.ASGITransport(app=app),
                            base_url="http://door") as client:
                return await client.get("/v1/health")

        with mock.patch.object(door.httpx, "AsyncClient", factory), \
                mock.patch.object(door, "_RESPONSE_CAP", 50, create=True):
            return asyncio.run(scenario())

    def test_an_unsupported_encoding_is_not_logged_as_too_large(self):
        stream = _FixedStream([b'{"ok":true}'])
        with self.assertLogs("hearth.letta_proxy", level="WARNING") as logs:
            response = self._health(stream, {
                "content-type": "application/json",
                "content-encoding": "mystery",
            })
        text = "\n".join(logs.output)
        self.assertEqual(response.status_code, 502, response.content[:80])
        self.assertNotIn("too large", text)
        self.assertIn("encoding not accepted", text)
        self.assertNotIn("mystery", text)
        self.assertEqual(stream.yielded, 0)

    def test_an_oversize_body_is_still_logged_as_too_large(self):
        stream = _FixedStream([b"a" * 40, b"b" * 40])
        with self.assertLogs("hearth.letta_proxy", level="WARNING") as logs:
            response = self._health(stream, {"content-type": "application/json"})
        text = "\n".join(logs.output)
        self.assertEqual(response.status_code, 502, response.content[:80])
        self.assertIn("too large", text)
        self.assertNotIn("encoding not accepted", text)

    def test_an_oversized_frame_is_not_logged_as_a_backlog(self):
        with self.assertLogs("hearth.letta_proxy", level="WARNING") as logs:
            relay, _delivery, queue, end = FrameBufferTests()._relay(cap=80)
            relay.put(b"x" * 100)
        text = "\n".join(logs.output)
        self.assertNotIn("unread backlog", text)
        self.assertIn("one frame over the cap", text)
        bodies = [item for item in list(queue._queue)
                  if isinstance(item, (bytes, bytearray))]
        self.assertEqual(len(bodies), 1)
        self.assertIn(b"door's limit", bodies[0])
        self.assertIs(list(queue._queue)[-1], end)

    def test_a_backlog_over_the_cap_is_still_logged_as_a_backlog(self):
        queue = asyncio.Queue()
        delivery = door._Delivery(queue, object(), 80, "who=synthetic")
        with self.assertLogs("hearth.letta_proxy", level="WARNING") as logs:
            delivery.admit(b"x" * 40)
            delivery.admit(b"y" * 50)
        text = "\n".join(logs.output)
        self.assertIn("unread backlog", text)
        self.assertNotIn("one frame over the cap", text)
        self.assertTrue(delivery.ended)


class BudgetReasonTests(unittest.TestCase):
    """R10: the Steward's status and Hands card say which budget ended a run."""

    def test_each_budget_kind_is_a_code_and_its_fixed_sentence(self):
        import server
        import manage_router
        from fastapi.testclient import TestClient
        from hands_cage import BUDGET_EXIT_CODES, BUDGET_NOTES

        being = "synthetic-home"
        sentinel = "private-sentinel-not-a-reason"

        async def status_for(control):
            with ExitStack() as stack:
                for name, value in (
                        ("_hands_resolve_manifest",
                         lambda b: ({"agent_id": "agent-synthetic"}, True)),
                        ("_hands_eligibility", lambda cfg, isp: (True, "active")),
                        ("hands_enabled", lambda cfg: (True, "default")),
                        ("hands_preflight", lambda b: {}),
                        ("hands_preflight_ok", lambda pf: True),
                        ("read_hands_control", lambda b: dict(control)),
                        ("hands_active_from_control", lambda c: False),
                        ("hands_is_stale", lambda c: False)):
                    stack.enter_context(mock.patch.object(server, name, value))
                return await server.hands_status(being)

        from contextlib import ExitStack
        missing = []
        for reason, sentence in BUDGET_NOTES.items():
            control = {
                "run_id": "20261010T120000Z-synthetic",
                "label": "",
                "status": "error",
                "started_at": "2026-10-10T12:00:00+00:00",
                "ended_at": "2026-10-10T12:00:03+00:00",
                "return_code": BUDGET_EXIT_CODES[reason],
                "stdout_bytes": 0,
                "stderr_bytes": 0,
                "turns": 1,
                "termination_reason": reason,
                "stderr": sentinel,
            }
            last = asyncio.run(status_for(control)).get("last_run") or {}
            if last.get("termination_reason") != reason or last.get("termination_note") != sentence:
                missing.append((reason, last.get("termination_reason"), last.get("termination_note")))
            if sentinel in json.dumps(last):
                missing.append((reason, "leaked", sentinel))
        self.assertEqual(missing, [], f"status dropped a budget reason: {missing}")

        free = asyncio.run(status_for({
            "run_id": "20261010T120000Z-synthetic",
            "status": "error",
            "return_code": 1,
            "termination_reason": sentinel,
            "turns": 0,
        }))
        free_last = free.get("last_run") or {}
        self.assertIsNone(free_last.get("termination_reason"))
        self.assertIsNone(free_last.get("termination_note"))
        self.assertNotIn(sentinel, json.dumps(free_last))

        import tempfile
        from pathlib import Path as _Path
        wbc_missing = []
        with tempfile.TemporaryDirectory() as td:
            root = _Path(td)
            probes_root = root / "probes"
            probes_root.mkdir()
            (probes_root / f"{being}.yaml").write_text(
                f"name: {being}\nagent_id: agent-synthetic\nstatus: live\n", "utf-8")
            hands = root / "beings" / being / "Hands"
            hands.mkdir(parents=True)
            control_path = hands / "hands_control.json"

            def no_scaffold(name):
                raise FileNotFoundError(name)

            app = None
            with mock.patch.object(manage_router.being_config, "load", no_scaffold), \
                    mock.patch.object(manage_router, "_hands_proxy_reachable",
                                      lambda *a, **k: True):
                app = FastAPI()
                app.include_router(manage_router.create_manage_router(
                    client=None, beings_root=root / "beings",
                    probes_root=probes_root), prefix="/api/manage")
                client = TestClient(app)
                for reason, sentence in BUDGET_NOTES.items():
                    control_path.write_text(json.dumps({
                        "run_id": "20261010T120000Z-aabbccdd",
                        "status": "error",
                        "return_code": BUDGET_EXIT_CODES[reason],
                        "turns": 1,
                        "termination_reason": reason,
                        "stderr": sentinel,
                    }), encoding="utf-8")
                    body = client.get(f"/api/manage/agents/{being}/hands/state").json()
                    last = body.get("last_run") or {}
                    if (last.get("termination_reason") != reason
                            or last.get("termination_note") != sentence
                            or sentinel in json.dumps(last)):
                        wbc_missing.append((reason, last.get("termination_reason"),
                                            last.get("termination_note")))
                control_path.write_text(json.dumps({
                    "run_id": "20261010T120000Z-aabbccdd",
                    "status": "error",
                    "return_code": 1,
                    "termination_reason": sentinel,
                }), encoding="utf-8")
                leaked = client.get(f"/api/manage/agents/{being}/hands/state").json()
        self.assertEqual(wbc_missing, [], f"Well-Being Center dropped a reason: {wbc_missing}")
        wbc_last = (leaked.get("last_run") or {})
        self.assertIsNone(wbc_last.get("termination_reason"))
        self.assertNotIn(sentinel, json.dumps(wbc_last))

    def test_the_card_shows_the_fixed_sentence_only(self):
        card = Path(__file__).resolve().parents[1].joinpath("being-manager.html").read_text(encoding="utf-8")
        hands = card[card.index("function renderHandsCard"):card.index("function loadSessionsSwitch")]
        self.assertIn("lr.termination_note", hands)
        self.assertIn("Why it ended", hands)
        self.assertNotIn("lr.stderr", hands)
        self.assertNotIn("termination_reason", hands.split("Why it ended")[0][-200:])


if __name__ == "__main__":
    unittest.main()
