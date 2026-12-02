#!/usr/bin/env python3
"""Units for the warm proxy (`ops/warm_proxy.py`, WARM_WAKE_PLAN Phase 1).

The proxy sits between Letta and ONE llama-server and does four small jobs
around a turn without ever changing the model's answer: sorts the tool list so
Letta's reordering cannot invalidate the server's prompt cache; remembers each
being's last prompt (RAM + a 0600 file keyed by a HASH of the agent id); asks
the server to RESTORE that being's saved slot before a turn when the slot holds
someone else's prompt; asks it to SAVE the slot after a turn; and, when the
server comes up, warms the most recently used being's prompt on the clock.
Every one of those steps is best-effort: a failure is logged (type names and
numbers only) and the turn proceeds unchanged.

What these units pin, against a FAKE llama-server that runs in-process:

  - tool sorting: `tools` is forwarded sorted by function name; a request with
    no tools (or with tools already sorted) is forwarded BYTE-IDENTICAL; every
    other field of a sorted request is unchanged
  - SSE passthrough: the bytes the client receives are exactly the frames the
    fake emitted, including a multi-frame usage tail; non-stream responses pass
    with their status and content-type
  - being key: sha256(agent id)[:16]; the persisted file is `<key>.json`, 0600,
    in a 0700 alias dir; NO filename under the state dir carries the raw id;
    a request with no AGENT_ID line is key "anon" and persists nothing
  - restore-before-forward fires only when the slot key differs AND the .bin
    exists, and lands before the chat call
  - save-after-turn fires after the stream ends, never overlaps a chat call the
    fake is serving, and is skipped ONLY when every request waiting is the same
    being's (the slot continues); two residents alternating queued turns get a
    save before EVERY switch and a restore before every chat once a .bin exists
  - save guards: a nearly full volume skips the save with a WARNING and the
    turn is untouched; a save that answers 200 but lands outside the state dir
    (the target's --slot-save-path is not <state-dir>/<alias>) is one WARNING
  - warm-on-start: replay (max_tokens 1, stream false) when only a .json
    exists; restore when a .bin exists; fires on the down->up transition and
    not before; a down transition forgets the slot key
  - /slots failures (HTTP 500, dropped connection) never change the turn's
    result; a target that is down answers the caller 502
  - /warm/status carries the documented shape

HERMETIC + SAFE: everything binds 127.0.0.1 on ephemeral ports; the state dir
is a tmp tree; the agent id is a uuid minted for this run (never a real one);
nothing under /mnt/vault is read or written; no docker, no systemd, no Letta.

Runner: .venv/bin/python3 probes/probe_warm_proxy_units.py
"""
from __future__ import annotations

import dataclasses
import hashlib
import http.client
import http.server
import json
import logging
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "ops"))

import warm_proxy  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


# ---------------------------------------------------------------------------
# The fake llama-server
# ---------------------------------------------------------------------------

SSE_FRAMES = [
    b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}\n\n',
    b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Hel"}}]}\n\n',
    b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"lo."}}]}\n\n',
    b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    # the usage tail llama-server emits with stream_options.include_usage —
    # two frames after the finish, then the sentinel
    b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":[],"usage":{"prompt_tokens":40,"completion_tokens":3,"total_tokens":43},"timings":{"prompt_n":40,"prompt_ms":12.5}}\n\n',
    b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","choices":[]}\n\n',
    b"data: [DONE]\n\n",
]
NONSTREAM_BODY = json.dumps({
    "id": "chatcmpl-2", "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 40, "completion_tokens": 1, "total_tokens": 41},
}).encode()


class FakeLlama:
    """An in-process stand-in for llama-server. `save_dir` is where slot files
    land (the proxy assumes it is <state-dir>/<alias>, exactly as documented)."""

    def __init__(self, save_dir: Path):
        self.save_dir = save_dir
        self.calls: list[dict] = []          # every request the fake served
        self.lock = threading.Lock()
        self.health_up = True
        self.slots_mode = "ok"               # ok | 500 | drop
        self.chat_gate: threading.Event | None = None  # when set: chat waits on it
        self.chat_started = threading.Event()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler_class())
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def record(self, kind: str, **detail) -> dict:
        entry = {"kind": kind, "t0": time.monotonic(), "t1": None, **detail}
        with self.lock:
            self.calls.append(entry)
        return entry

    def of(self, kind: str) -> list[dict]:
        with self.lock:
            return [c for c in self.calls if c["kind"] == kind]

    def reset(self):
        with self.lock:
            self.calls.clear()

    def _handler_class(self):
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, status: int, obj) -> None:
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def do_GET(self):
                path = urllib.parse.urlsplit(self.path).path
                if path == "/health":
                    e = fake.record("health")
                    if fake.health_up:
                        self._json(200, {"status": "ok"})
                    else:
                        self._json(503, {"error": {"code": 503, "message": "Loading model", "type": "unavailable_error"}})
                    e["t1"] = time.monotonic()
                elif path == "/props":
                    fake.record("props")["t1"] = time.monotonic()
                    self._json(200, {"default_generation_settings": {"n_ctx": 131072}, "total_slots": 1})
                elif path == "/v1/models":
                    fake.record("models")["t1"] = time.monotonic()
                    self._json(200, {"object": "list", "data": [{"id": "fake-model", "object": "model"}]})
                else:
                    self._json(404, {"error": "not found"})

            def do_POST(self):
                split = urllib.parse.urlsplit(self.path)
                raw = self._body()
                if split.path == "/tokenize":
                    fake.record("tokenize", size=len(raw))["t1"] = time.monotonic()
                    self._json(200, {"tokens": [1, 2, 3]})
                    return
                if split.path == "/v1/chat/completions":
                    self._chat(raw)
                    return
                if split.path.startswith("/slots/"):
                    self._slots(split, raw)
                    return
                self._json(404, {"error": "not found"})

            def _chat(self, raw: bytes) -> None:
                try:
                    body = json.loads(raw)
                except Exception:
                    body = None
                e = fake.record("chat", raw=raw, body=body,
                                headers={k.lower(): v for k, v in self.headers.items()})
                fake.chat_started.set()
                gate = fake.chat_gate
                if gate is not None:
                    gate.wait(20)
                # t1 is stamped just BEFORE the final write that lets the client
                # proceed: the proxy may read that write and issue its next call
                # before this thread runs another line, so a stamp after the
                # write can land later than the next call's t0 (a rare, real
                # flake). Early by microseconds, never late.
                if body and body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    for frame in SSE_FRAMES:
                        self.wfile.write(f"{len(frame):X}\r\n".encode() + frame + b"\r\n")
                        self.wfile.flush()
                        time.sleep(0.005)
                    e["t1"] = time.monotonic()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(NONSTREAM_BODY)))
                    self.end_headers()
                    e["t1"] = time.monotonic()
                    self.wfile.write(NONSTREAM_BODY)

            def _slots(self, split, raw: bytes) -> None:
                action = urllib.parse.parse_qs(split.query).get("action", [""])[0]
                try:
                    filename = json.loads(raw).get("filename")
                except Exception:
                    filename = None
                e = fake.record("slot", action=action, filename=filename)
                mode = fake.slots_mode
                if mode == "drop":
                    # close without answering: the client sees a dropped connection
                    self.close_connection = True
                    e["t1"] = time.monotonic()
                    return
                if mode == "500":
                    status, reply = 500, {"error": {"code": 500, "message": "disk full", "type": "server_error"}}
                elif not filename or "/" in filename or filename.startswith("."):
                    status, reply = 400, {"error": {"code": 400, "message": "Invalid filename", "type": "invalid_request_error"}}
                else:
                    target = fake.save_dir / filename
                    if action == "save":
                        time.sleep(0.02)  # a save takes a moment, like the real thing
                        target.write_bytes(b"KV:" + filename.encode())
                        status, reply = 200, {"id_slot": 0, "filename": filename, "n_saved": 40, "n_written": 4096,
                                              "timings": {"save_ms": 20.0}}
                    elif action == "restore":
                        if target.exists():
                            status, reply = 200, {"id_slot": 0, "filename": filename, "n_restored": 40, "n_read": 4096,
                                                  "timings": {"restore_ms": 5.0}}
                        else:
                            status, reply = 400, {"error": {"code": 400, "message": "Unable to restore slot, no available space in KV cache or invalid slot save file", "type": "invalid_request_error"}}
                    elif action == "erase":
                        status, reply = 200, {"id_slot": 0, "n_erased": 40}
                    else:
                        status, reply = 400, {"error": {"code": 400, "message": "Invalid action", "type": "invalid_request_error"}}
                # stamped before the answer is written, for the reason given in _chat
                e["t1"] = time.monotonic()
                self._json(status, reply)

        return H


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

AGENT_ID = "agent-" + str(uuid.uuid4())      # synthetic, minted per run
AGENT_ID_2 = "agent-" + str(uuid.uuid4())
KEY = hashlib.sha256(AGENT_ID.encode()).hexdigest()[:16]
KEY_2 = hashlib.sha256(AGENT_ID_2.encode()).hexdigest()[:16]
ALIAS = "fake-26b"

TOOLS_UNSORTED = [
    {"type": "function", "function": {"name": "send_message", "description": "c", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "archival_memory_search", "description": "a", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "core_memory_replace", "description": "b", "parameters": {"type": "object", "properties": {"label": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "conversation_search", "description": "b2", "parameters": {"type": "object", "properties": {}}}},
]


def system_text(agent_id: str | None) -> str:
    lines = ["<memory_metadata>", "- The current time is: 2026-09-13 10:00:00 AM UTC+0000"]
    if agent_id:
        lines.append(f"- AGENT_ID: {agent_id}")
    lines += ["- Memory blocks were last modified: never", "</memory_metadata>"]
    return "You are a helpful assistant.\n\n" + "\n".join(lines)


def letta_body(agent_id: str | None, tools=None, stream: bool = True, user_text: str = "hello") -> dict:
    body = {
        "model": "fake-model",
        "messages": [
            {"role": "system", "content": system_text(agent_id)},
            {"role": "user", "content": user_text},
        ],
        "tool_choice": "auto",
        "max_completion_tokens": 4096,
        "temperature": 1.0,
        "stream": stream,
        "parallel_tool_calls": False,
        "user": "user-" + str(uuid.uuid4()),
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    if tools is not None:
        body["tools"] = tools
    return body


def request(port: int, method: str, path: str, body: bytes | None = None, headers: dict | None = None,
            timeout: float = 30.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    hdrs = dict(headers or {})
    if body is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/json"
    conn.request(method, path, body=body, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    out = (resp.status, {k.lower(): v for k, v in resp.getheaders()}, data)
    conn.close()
    return out


def raw_request(port: int, method: str, path: str, body: bytes, timeout: float = 30.0) -> bytes:
    """The wire bytes of a response, so chunked framing can be inspected."""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    req = (f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
           f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body
    s.sendall(req)
    chunks = []
    while True:
        b = s.recv(65536)
        if not b:
            break
        chunks.append(b)
    s.close()
    return b"".join(chunks)


def chat(port: int, body: dict, timeout: float = 30.0):
    return request(port, "POST", "/v1/chat/completions", json.dumps(body).encode(), timeout=timeout)


def status(port: int) -> dict:
    st, _, data = request(port, "GET", "/warm/status")
    assert st == 200, st
    return json.loads(data)


def wait_for(pred, seconds: float = 5.0, step: float = 0.02) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_proxy(fake_port: int, state_dir: Path, **overrides):
    # save_idle_seconds=0 keeps the save-after-every-turn shape the ordering cases
    # (5, 6, 6b, 7, 7b) pin; case 6c covers the idle policy that is the default.
    kw = dict(listen_host="127.0.0.1", listen_port=0, target_host="127.0.0.1", target_port=fake_port,
              alias=ALIAS, state_dir=state_dir, warm_on_start=False, save=True,
              turn_timeout=20.0, slot_timeout=5.0, health_interval=0.1, save_idle_seconds=0.0)
    kw.update(overrides)
    cfg = warm_proxy.Config(**kw)
    server, proxy = warm_proxy.build_server(cfg)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    proxy.start()
    return server, proxy, server.server_address[1]


def stop_proxy(server, proxy):
    try:
        proxy.stop()
    finally:
        server.shutdown()
        server.server_close()


def overlaps(a: dict, b: dict) -> bool:
    a1 = a["t1"] if a["t1"] is not None else float("inf")
    b1 = b["t1"] if b["t1"] is not None else float("inf")
    return a["t0"] < b1 and b["t0"] < a1


def files_under(root: Path) -> list[Path]:
    return [p for p in root.rglob("*")]


def run_case(name, fn):
    print(f"\n{name}")
    try:
        fn()
    except Exception as e:  # noqa: BLE001 — one crashed case must not hide the rest
        check(f"{name}: no exception", False, f"{type(e).__name__}: {e}")
        traceback.print_exc()


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------

def case_agent_id_anchor():
    def key(content):
        return warm_proxy.being_key_from_body({"messages": [{"role": "system", "content": content}]})
    terminal = "<memory_metadata>\n- AGENT_ID: synthetic-current\n</memory_metadata>"
    expected = warm_proxy.being_key_for("synthetic-current")
    check("terminal metadata wins over block ID", key("- AGENT_ID: synthetic-block\n\n" + terminal) == expected)
    check("terminal metadata wins over earlier section", key(terminal.replace("synthetic-current", "synthetic-old") + "\n\n" + terminal) == expected)
    check("terminal metadata works in content parts", key([{"type": "text", "text": "- AGENT_ID: synthetic-block"}, {"type": "text", "text": terminal}]) == expected)
    check("bare ID is anon", key("- AGENT_ID: synthetic-block") == warm_proxy.ANON_KEY)
    check("text after the metadata keeps the key", key(terminal + "\n\n<available_skills>\nalpha\n</available_skills>") == expected)
    check("unclosed metadata is anon", key("<memory_metadata>\n- AGENT_ID: synthetic-current\n") == warm_proxy.ANON_KEY)
    check("duplicate terminal IDs are anon", key(terminal.replace("\n</", "\n- AGENT_ID: synthetic-other\n</")) == warm_proxy.ANON_KEY)
    check("missing ID is anon", key("<memory_metadata>\nalpha\n</memory_metadata>") == warm_proxy.ANON_KEY)
    check("only first system message supplies identity", warm_proxy.being_key_from_body({"messages": [
        {"role": "system", "content": "alpha"}, {"role": "system", "content": terminal}]}) == warm_proxy.ANON_KEY)


def _below_save_floor() -> str | None:
    """The proxy skips every slot save when its state volume has less free than
    its floor (Config.min_free_gb). The cases run their state folder under the
    temp folder with that default floor; below it no save can land and most
    cases cannot pass. Same rule as WarmProxy's own check."""
    floor_gb = next(f.default for f in dataclasses.fields(warm_proxy.Config)
                    if f.name == "min_free_gb")
    fs = os.statvfs(tempfile.gettempdir())
    free = fs.f_bavail * fs.f_frsize
    if free < floor_gb * (1 << 30):
        return (f"the temp folder {tempfile.gettempdir()} has {free / (1 << 30):.1f} GiB free; "
                f"the warm proxy saves no slot below its {floor_gb:g} GiB floor, which most "
                f"cases here need")
    return None


def main() -> int:
    short = _below_save_floor()
    if short:
        osk.skip(short)
        return osk.exit_code(False)
    run_case("0. agent identity from the last metadata section", case_agent_id_anchor)
    tmp = Path(tempfile.mkdtemp(prefix="warm-proxy-units-"))
    state_dir = tmp / "state"
    alias_dir = state_dir / ALIAS
    alias_dir.mkdir(parents=True)
    fake = FakeLlama(alias_dir)
    server, proxy, port = start_proxy(fake.port, state_dir)
    # let the watcher take its first health reading (tolerant: a proxy without
    # /warm/status simply gets no grace period)
    def _up():
        try:
            return status(port)["target_up"] is True
        except Exception:  # noqa: BLE001
            return True
    wait_for(_up, 3)

    # ---- 1. tool sorting -----------------------------------------------------
    def case_tool_sorting():
        fake.reset()
        st, hdrs, data = chat(port, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
        check("sorted turn answers 200", st == 200, str(st))
        got = fake.of("chat")
        check("one chat reached the fake", len(got) == 1, str(len(got)))
        fwd = got[0]["body"]
        names = [t["function"]["name"] for t in fwd["tools"]]
        check("tools forwarded sorted by function name", names == sorted(names), str(names))
        orig = letta_body(AGENT_ID, tools=TOOLS_UNSORTED)
        for k in orig:
            if k == "tools":
                continue
            check(f"field {k} unchanged", json.dumps(fwd.get(k), sort_keys=True) == json.dumps(orig[k], sort_keys=True) or k == "user")
        # `user` carries a fresh uuid per letta_body call; compare it on the same object
        check("no field added or dropped", set(fwd) == set(orig), str(set(fwd) ^ set(orig)))
        check("sorted tool set equals original tool set",
              sorted(json.dumps(t, sort_keys=True) for t in fwd["tools"])
              == sorted(json.dumps(t, sort_keys=True) for t in orig["tools"]))

        # a request with no tools is forwarded byte-identical
        fake.reset()
        raw = json.dumps(letta_body(AGENT_ID, tools=None), indent=1).encode()  # odd formatting on purpose
        st, _, _ = request(port, "POST", "/v1/chat/completions", raw)
        got = fake.of("chat")
        check("no-tools request forwarded byte-identical", got and got[0]["raw"] == raw)

        # tools already sorted: also byte-identical (the proxy touches nothing)
        fake.reset()
        already = sorted(TOOLS_UNSORTED, key=lambda t: t["function"]["name"])
        raw = json.dumps(letta_body(AGENT_ID, tools=already), indent=2).encode()
        request(port, "POST", "/v1/chat/completions", raw)
        got = fake.of("chat")
        check("already-sorted tools forwarded byte-identical", got and got[0]["raw"] == raw)

        # a non-JSON body still goes through untouched (and the fake answers as it likes)
        fake.reset()
        st, _, _ = request(port, "POST", "/v1/chat/completions", b"not json at all")
        got = fake.of("chat")
        check("non-JSON body forwarded untouched", got and got[0]["raw"] == b"not json at all")
        check("non-JSON turn passes the target's status through", st == 200, str(st))

    run_case("1. tool sorting", case_tool_sorting)

    # ---- 2. SSE passthrough byte-exact --------------------------------------
    def case_sse():
        fake.reset()
        fake.slots_mode = "ok"
        body = json.dumps(letta_body(AGENT_ID, tools=TOOLS_UNSORTED)).encode()
        st, hdrs, data = request(port, "POST", "/v1/chat/completions", body)
        check("SSE status 200", st == 200, str(st))
        check("SSE content-type passed through", "text/event-stream" in hdrs.get("content-type", ""), hdrs.get("content-type"))
        check("SSE bytes byte-exact incl. usage tail", data == b"".join(SSE_FRAMES),
              f"{len(data)} vs {len(b''.join(SSE_FRAMES))}")
        wire = raw_request(port, "POST", "/v1/chat/completions", body)
        head, _, rest = wire.partition(b"\r\n\r\n")
        check("SSE goes out chunked", b"transfer-encoding: chunked" in head.lower())
        check("SSE wire ends with the terminating chunk", rest.endswith(b"0\r\n\r\n"))
        check("SSE wire carries every frame", all(f in rest for f in SSE_FRAMES))
        # a wire chunk never splits a frame's bytes incorrectly: de-chunk by hand
        pos, out = 0, b""
        while True:
            nl = rest.index(b"\r\n", pos)
            n = int(rest[pos:nl], 16)
            if n == 0:
                break
            out += rest[nl + 2: nl + 2 + n]
            pos = nl + 2 + n + 2
        check("hand-dechunked wire equals the frames", out == b"".join(SSE_FRAMES))

    run_case("2. SSE passthrough", case_sse)

    # ---- 3. non-stream passthrough -------------------------------------------
    def case_nonstream():
        fake.reset()
        st, hdrs, data = chat(port, letta_body(AGENT_ID, tools=TOOLS_UNSORTED, stream=False))
        check("non-stream status 200", st == 200, str(st))
        check("non-stream content-type passed", hdrs.get("content-type", "").startswith("application/json"), hdrs.get("content-type"))
        check("non-stream body byte-exact", data == NONSTREAM_BODY)
        check("non-stream content-length set", hdrs.get("content-length") == str(len(NONSTREAM_BODY)))
        st, _, data = request(port, "GET", "/props")
        check("GET /props passes through", st == 200 and json.loads(data)["total_slots"] == 1)
        st, _, data = request(port, "GET", "/v1/models")
        check("GET /v1/models passes through", st == 200 and json.loads(data)["data"][0]["id"] == "fake-model")
        st, _, data = request(port, "POST", "/tokenize", b'{"content":"hi"}')
        check("POST /tokenize passes through", st == 200 and json.loads(data)["tokens"] == [1, 2, 3])
        st, _, _ = request(port, "GET", "/nope")
        check("target 404 passes through as 404", st == 404, str(st))

    run_case("3. non-stream passthrough", case_nonstream)

    # ---- 4. being key + persistence ------------------------------------------
    def case_key_persistence():
        jf = alias_dir / f"{KEY}.json"
        check("last prompt persisted as <sha256[:16]>.json", jf.is_file(), str(jf.name))
        if jf.is_file():
            mode = stat.S_IMODE(jf.stat().st_mode)
            check("prompt file is 0600", mode == 0o600, oct(mode))
            saved = json.loads(jf.read_bytes())
            check("persisted prompt is the SORTED body",
                  [t["function"]["name"] for t in saved["tools"]] == sorted(t["function"]["name"] for t in TOOLS_UNSORTED))
        dmode = stat.S_IMODE(alias_dir.stat().st_mode)
        check("alias dir is 0700", dmode == 0o700, oct(dmode))
        smode = stat.S_IMODE(state_dir.stat().st_mode)
        check("state dir is 0700", smode == 0o700, oct(smode))
        uuid_part = AGENT_ID.split("agent-", 1)[1]
        leaks = [p for p in files_under(state_dir) if AGENT_ID in p.name or uuid_part in p.name]
        check("no filename under the state dir carries the raw agent id", not leaks, str([p.name for p in leaks]))
        check("key derivation matches sha256(agent id)[:16]", warm_proxy.being_key_for(AGENT_ID) == KEY)
        # the id is found inside a content-parts list too (OpenAI content parts)
        parts_body = letta_body(AGENT_ID_2, tools=TOOLS_UNSORTED)
        parts_body["messages"][0]["content"] = [{"type": "text", "text": system_text(AGENT_ID_2)}]
        check("key found in content-parts system message", warm_proxy.being_key_from_body(parts_body) == KEY_2)
        check("no AGENT_ID line -> anon", warm_proxy.being_key_from_body(letta_body(None)) == "anon")
        # anon turn: nothing persisted, no slot ops
        fake.reset()
        before = set(files_under(state_dir))
        st, _, data = chat(port, letta_body(None, tools=TOOLS_UNSORTED))
        check("anon turn still answers", st == 200 and data == b"".join(SSE_FRAMES))
        check("anon turn persists nothing", set(files_under(state_dir)) == before)
        check("anon turn makes no slot call", not fake.of("slot"))
        check("status shows the slot holds anon", status(port)["current_slot_key"] == "anon")

    run_case("4. being key + persistence", case_key_persistence)

    # ---- 5. restore-before-forward / save-after-turn ordering ----------------
    def case_restore_save():
        # clean slate for the slot files
        for p in alias_dir.glob("*.bin"):
            p.unlink()
        proxy.current_slot_key = None
        fake.reset()
        st, _, data = chat(port, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
        check("A: turn ok", st == 200 and data == b"".join(SSE_FRAMES))
        wait_for(lambda: any(c["t1"] for c in fake.of("slot")), 3)
        slots = fake.of("slot")
        check("A: no restore when no .bin exists", not [s for s in slots if s["action"] == "restore"], str(slots))
        saves = [s for s in slots if s["action"] == "save"]
        check("A: one save after the turn", len(saves) == 1 and saves[0]["filename"] == f"{KEY}.bin", str(saves))
        chats = fake.of("chat")
        check("A: save lands AFTER the chat finished", saves and chats and saves[0]["t0"] >= chats[0]["t1"])
        check("A: <key>.bin now on disk", (alias_dir / f"{KEY}.bin").is_file())
        # the fake stamps its t1 before the proxy has read the reply and chmod'd:
        # wait for the mode rather than racing it
        def _binmode():
            return stat.S_IMODE((alias_dir / f"{KEY}.bin").stat().st_mode)
        wait_for(lambda: _binmode() == 0o600, 3)
        check("A: the saved .bin is tightened to 0600", _binmode() == 0o600, oct(_binmode()))
        check("A: status slot key = key", status(port)["current_slot_key"] == KEY)

        fake.reset()
        chat(port, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
        wait_for(lambda: any(c["t1"] for c in fake.of("slot")), 3)
        check("B: same key again -> no restore", not [s for s in fake.of("slot") if s["action"] == "restore"])

        fake.reset()
        chat(port, letta_body(AGENT_ID_2, tools=TOOLS_UNSORTED))
        wait_for(lambda: any(c["t1"] for c in fake.of("slot")), 3)
        check("C: other key with no .bin -> no restore", not [s for s in fake.of("slot") if s["action"] == "restore"])
        check("C: other key saved its own .bin", (alias_dir / f"{KEY_2}.bin").is_file())
        check("C: status slot key = key2", status(port)["current_slot_key"] == KEY_2)

        fake.reset()
        st, _, data = chat(port, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
        wait_for(lambda: len([s for s in fake.of("slot") if s["t1"]]) >= 2, 3)
        restores = [s for s in fake.of("slot") if s["action"] == "restore"]
        chats = fake.of("chat")
        check("D: differing key with .bin -> restore fires", len(restores) == 1 and restores[0]["filename"] == f"{KEY}.bin", str(restores))
        check("D: restore lands BEFORE the chat", restores and chats and restores[0]["t1"] <= chats[0]["t0"])
        check("D: turn result unchanged", st == 200 and data == b"".join(SSE_FRAMES))
        check("D: known keys counted", status(port)["known_keys"] >= 2, str(status(port)))

    run_case("5. restore-before-forward / save-after-turn", case_restore_save)

    # ---- 6. queued turns: the save is skipped ONLY when the slot continues ----
    def queued_turns(label: str, pattern: list[str]) -> dict[int, tuple]:
        """Run the turns of `pattern` (agent ids, in order) so that each one is
        queued at the proxy while the previous is still being served by the
        fake — the shape of two residents talking on one server. Returns the
        clients' (status, headers, body) by turn index; the fake's call log
        holds the chats and slot ops with their timings."""
        fake.reset()
        fake.chat_gate = threading.Event()
        fake.chat_started.clear()
        results: dict[int, tuple] = {}
        threads: list[threading.Thread] = []

        def go(i, agent_id):
            results[i] = chat(port, letta_body(agent_id, tools=TOOLS_UNSORTED))

        for i, agent_id in enumerate(pattern):
            t = threading.Thread(target=go, args=(i, agent_id), daemon=True)
            t.start()
            threads.append(t)
            if i == 0:
                check(f"{label}: turn 0 reached the fake", fake.chat_started.wait(5))
                continue
            check(f"{label}: turn {i} is queued at the proxy behind turn {i - 1}",
                  wait_for(lambda: status(port)["waiting"] == 1, 5))
            # release the previous turn behind a fresh gate, so THIS turn is
            # held at the fake in its turn and the next one can queue behind it
            gate, fake.chat_gate = fake.chat_gate, threading.Event()
            fake.chat_started.clear()
            gate.set()
            check(f"{label}: turn {i} reached the fake after turn {i - 1} finished", fake.chat_started.wait(10))
        fake.chat_gate.set()
        fake.chat_gate = None
        for t in threads:
            t.join(15)
        n = len(pattern)
        wait_for(lambda: len(fake.of("chat")) == n and all(c["t1"] for c in fake.of("chat")), 5)
        wait_for(lambda: any(s["action"] == "save" and s["t1"] and s["t0"] >= fake.of("chat")[-1]["t1"]
                             for s in fake.of("slot")), 3)
        time.sleep(0.1)
        check(f"{label}: every queued turn got the exact frames",
              all(results.get(i, (0, 0, b""))[2] == b"".join(SSE_FRAMES) for i in range(n)))
        chats, slots = fake.of("chat"), fake.of("slot")
        check(f"{label}: no slot call overlaps a chat the fake was serving",
              not any(overlaps(s, c) for s in slots for c in chats))
        check(f"{label}: chats themselves did not overlap (single slot, serialized)",
              len(chats) == n and not any(overlaps(chats[i], chats[i + 1]) for i in range(n - 1)))
        check(f"{label}: waiting count back to 0", status(port)["waiting"] == 0)
        return results

    def case_same_being_waiting():
        # A in flight, A queued: the slot continues, so the first save is
        # skipped and the last turn saves once.
        queued_turns("A,A", [AGENT_ID, AGENT_ID])
        slots = fake.of("slot")
        saves = [s for s in slots if s["action"] == "save"]
        check("A,A: only the last turn saved (the first skipped: the same being was waiting)",
              len(saves) == 1 and saves[0]["filename"] == f"{KEY}.bin", str([(s["action"], s["filename"]) for s in slots]))
        check("A,A: no restore between two turns of the same being", not [s for s in slots if s["action"] == "restore"])

    run_case("6. save never overlaps / skipped only when the same being waits", case_same_being_waiting)

    # ---- 6b. two residents alternating: a save lands before EVERY switch -------
    def case_alternating():
        # The case the review found: A and B alternate, each queued before the
        # previous turn finishes. The outgoing being's slot MUST be saved
        # before the slot key changes, or no .bin ever exists for the being
        # being switched away from and every switch is a cold re-read.
        for p in alias_dir.glob("*.bin"):
            p.unlink()
        proxy.current_slot_key = None
        pattern = [AGENT_ID, AGENT_ID_2] * 4
        keys = [KEY, KEY_2] * 4
        queued_turns("A,B x4", pattern)
        chats, slots = fake.of("chat"), fake.of("slot")
        saves = [s for s in slots if s["action"] == "save"]
        restores = [s for s in slots if s["action"] == "restore"]
        for i in range(len(pattern) - 1):
            between = [s for s in saves if s["filename"] == f"{keys[i]}.bin"
                       and s["t0"] >= chats[i]["t1"] and s["t1"] is not None and s["t1"] <= chats[i + 1]["t0"]]
            check(f"A,B x4: turn {i} ({'A' if i % 2 == 0 else 'B'}) saved its slot before the switch to turn {i + 1}",
                  len(between) == 1, str([(s["action"], s["filename"]) for s in slots]))
        for i in range(2, len(pattern)):
            # from the second switch on, the incoming being's .bin exists: restore
            between = [s for s in restores if s["filename"] == f"{keys[i]}.bin"
                       and s["t0"] >= chats[i - 1]["t1"] and s["t1"] is not None and s["t1"] <= chats[i]["t0"]]
            check(f"A,B x4: turn {i} restored its own slot before its chat", len(between) == 1)
        check("A,B x4: the first two turns had nothing to restore",
              not [s for s in restores if s["t0"] < chats[1]["t0"]])
        check("A,B x4: one save per turn, none skipped", len(saves) == len(pattern), str(len(saves)))
        check("A,B x4: both beings' .bin on disk at the end",
              (alias_dir / f"{KEY}.bin").is_file() and (alias_dir / f"{KEY_2}.bin").is_file())
        check("A,B x4: the slot holds the last being", status(port)["current_slot_key"] == KEY_2)

    run_case("6b. two residents alternating queued turns: save before every switch", case_alternating)

    # ---- 6c. the idle save (the default policy) ------------------------------
    def case_idle_save():
        # Phase 2 measured the save at 20 s (GLM-Flash, 5.5 GB) to ~40 s (235B,
        # 10 GB): a save after EVERY request stalled the next request of a tool
        # loop by that much (turn C's 20.8 s TTFT on GLM-Flash was the save
        # after turn B). The default now: the slot is DIRTY after a turn and is
        # saved when the being has been quiet for --save-idle-seconds, or right
        # before the slot changes hands. Here idle = 0.4 s.
        IDLE = 0.4
        sd = tmp / "state-idle"
        fake_i = FakeLlama(sd / ALIAS)
        s6, p6, port6 = start_proxy(fake_i.port, sd, save_idle_seconds=IDLE)
        try:
            wait_for(lambda: status(port6)["target_up"] is True, 3)
            st = status(port6)
            check("idle: status carries the policy", st.get("save_idle_seconds") == IDLE and st.get("dirty_key") is None and st.get("saves") == 0, str(st))
            # (1) one turn: no save right away; the save lands once the being is quiet
            fake_i.reset()
            st_, _, data = chat(port6, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
            check("idle (1): turn ok", st_ == 200 and data == b"".join(SSE_FRAMES))
            time.sleep(IDLE / 4)
            check("idle (1): no save right after the turn", not [x for x in fake_i.of("slot") if x["action"] == "save"])
            check("idle (1): the slot is marked dirty for the being", status(port6)["dirty_key"] == KEY, str(status(port6)))
            check("idle (1): the save lands after the quiet period",
                  wait_for(lambda: any(x["action"] == "save" and x["t1"] for x in fake_i.of("slot")), IDLE * 5))
            saves = [x for x in fake_i.of("slot") if x["action"] == "save"]
            chats = fake_i.of("chat")
            check("idle (1): exactly one save, for this being, after the chat", len(saves) == 1 and saves[0]["filename"] == f"{KEY}.bin" and saves[0]["t0"] >= chats[0]["t1"] + IDLE * 0.9, str(saves))
            check("idle (1): dirty cleared, saves counted", wait_for(lambda: status(port6)["dirty_key"] is None and status(port6)["saves"] == 1, 2), str(status(port6)))
            check("idle (1): <key>.bin on disk", (sd / ALIAS / f"{KEY}.bin").is_file())
            # (2) a tool loop: three quick requests of the same being -> ONE save, after the last
            fake_i.reset()
            for _ in range(3):
                chat(port6, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
                time.sleep(IDLE / 4)
            check("idle (2): no save between the quick requests", not [x for x in fake_i.of("slot") if x["action"] == "save"])
            check("idle (2): one save after the loop goes quiet",
                  wait_for(lambda: len([x for x in fake_i.of("slot") if x["action"] == "save" and x["t1"]]) == 1, IDLE * 5))
            time.sleep(IDLE * 2)
            saves = [x for x in fake_i.of("slot") if x["action"] == "save"]
            check("idle (2): still exactly one save (three requests, one file write)", len(saves) == 1 and saves[0]["t0"] >= fake_i.of("chat")[-1]["t1"], str(len(saves)))
            check("idle (2): no restore for the same being", not [x for x in fake_i.of("slot") if x["action"] == "restore"])
            # (3) a switch before the quiet period: the outgoing being is saved BEFORE the other's chat
            fake_i.reset()
            chat(port6, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
            time.sleep(IDLE / 4)
            chat(port6, letta_body(AGENT_ID_2, tools=TOOLS_UNSORTED))
            slots = fake_i.of("slot")
            chats = fake_i.of("chat")
            sv = [x for x in slots if x["action"] == "save" and x["filename"] == f"{KEY}.bin"]
            check("idle (3): the outgoing being's slot was saved before the switch",
                  len(sv) == 1 and sv[0]["t0"] >= chats[0]["t1"] and sv[0]["t1"] is not None and sv[0]["t1"] <= chats[1]["t0"], str([(x["action"], x["filename"]) for x in slots]))
            check("idle (3): no restore for the newcomer (no .bin yet)", not [x for x in slots if x["action"] == "restore"])
            check("idle (3): the newcomer is now the dirty one", status(port6)["dirty_key"] == KEY_2, str(status(port6)))
            check("idle (3): the newcomer's idle save lands", wait_for(lambda: (sd / ALIAS / f"{KEY_2}.bin").is_file() and status(port6)["dirty_key"] is None, IDLE * 5))
            # (3b) back to the first being: restore fires (its .bin exists), nothing to flush
            fake_i.reset()
            chat(port6, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
            slots = fake_i.of("slot")
            check("idle (3b): switching back restores the first being's slot before its chat",
                  [x["action"] for x in slots] == ["restore"] and slots[0]["t1"] <= fake_i.of("chat")[0]["t0"], str([(x["action"], x["filename"]) for x in slots]))
            wait_for(lambda: status(port6)["dirty_key"] is None, IDLE * 5)
            # (4) an anonymous request (no agent id) overwrites the slot: the dirty being is saved first
            fake_i.reset()
            chat(port6, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
            time.sleep(IDLE / 4)
            chat(port6, letta_body(None, tools=TOOLS_UNSORTED))
            slots = fake_i.of("slot")
            chats = fake_i.of("chat")
            sv = [x for x in slots if x["action"] == "save"]
            check("idle (4): the dirty being is saved before an anonymous request takes the slot",
                  len(sv) == 1 and sv[0]["filename"] == f"{KEY}.bin" and sv[0]["t1"] is not None and sv[0]["t1"] <= chats[1]["t0"], str([(x["action"], x["filename"]) for x in slots]))
            check("idle (4): nothing dirty after an anonymous turn", status(port6)["dirty_key"] is None, str(status(port6)))
            time.sleep(IDLE * 2)
            check("idle (4): and no idle save follows it", len([x for x in fake_i.of("slot") if x["action"] == "save"]) == 1)
            # (5) the target goes down while dirty: nothing to save, no call attempted
            fake_i.reset()
            chat(port6, letta_body(AGENT_ID_2, tools=TOOLS_UNSORTED))
            check("idle (5): dirty after the turn", status(port6)["dirty_key"] == KEY_2)
            fake_i.health_up = False
            check("idle (5): the proxy sees the target down", wait_for(lambda: status(port6)["target_up"] is False, 3))
            check("idle (5): dirty cleared with the target", status(port6)["dirty_key"] is None, str(status(port6)))
            time.sleep(IDLE * 2)
            check("idle (5): no save was attempted", not [x for x in fake_i.of("slot") if x["action"] == "save"], str([(x["action"], x["filename"]) for x in fake_i.of("slot")]))
            fake_i.health_up = True
            wait_for(lambda: status(port6)["target_up"] is True, 3)
            time.sleep(IDLE * 2)
            check("idle (5): and none after it comes back", not [x for x in fake_i.of("slot") if x["action"] == "save"])
            # (6) no chat ever overlapped a slot op
            allc, alls = fake_i.of("chat"), fake_i.of("slot")
            check("idle (6): no slot op overlapped a chat", not any(overlaps(a, b) for a in alls for b in allc))
        finally:
            stop_proxy(s6, p6)
            fake_i.stop()

        # (7) warm-on-start with only a .json: the replay leaves state no .bin holds -> idle save writes it;
        #     with a .bin newer than the .json (a saved slot): restore+replay, nothing dirty, no save
        sd7 = tmp / "state-idle-warm"
        body = json.dumps(letta_body(AGENT_ID, tools=sorted(TOOLS_UNSORTED, key=lambda t: t["function"]["name"]))).encode()
        warm_proxy.persist_prompt(sd7 / ALIAS, KEY, body)
        fake7 = FakeLlama(sd7 / ALIAS)
        s7, p7, port7 = start_proxy(fake7.port, sd7, warm_on_start=True, save_idle_seconds=IDLE)
        try:
            check("idle (7a): the replay fired", wait_for(lambda: any(c["t1"] for c in fake7.of("chat")), 5))
            check("idle (7a): replay-only warm leaves the slot dirty", wait_for(lambda: status(port7)["dirty_key"] == KEY, 2), str(status(port7)))
            check("idle (7a): the idle save writes the missing .bin", wait_for(lambda: (sd7 / ALIAS / f"{KEY}.bin").is_file() and status(port7)["dirty_key"] is None, IDLE * 6))
        finally:
            stop_proxy(s7, p7)
        # now the .bin is newer than the .json: a second start restores and stays clean
        fake7.reset()
        s8, p8, port8 = start_proxy(fake7.port, sd7, warm_on_start=True, save_idle_seconds=IDLE)
        try:
            check("idle (7b): restore+replay", wait_for(lambda: (status(port8).get("last_warm") or {}).get("kind") == "restore+replay", 5), str(status(port8)))
            time.sleep(IDLE * 2)
            check("idle (7b): nothing dirty after a restore, no save", status(port8)["dirty_key"] is None and not [x for x in fake7.of("slot") if x["action"] == "save"], str([(x["action"], x["filename"]) for x in fake7.of("slot")]))
        finally:
            stop_proxy(s8, p8)
            fake7.stop()

    run_case("6c. the idle save (default): one save when the being goes quiet, always before a switch", case_idle_save)

    # ---- 7. /slots failures never change the turn ---------------------------
    def case_slot_failures():
        for mode in ("500", "drop"):
            fake.reset()
            fake.slots_mode = mode
            proxy.current_slot_key = None  # force a restore attempt (key.bin exists)
            st, hdrs, data = chat(port, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
            wait_for(lambda: len(fake.of("slot")) >= 2, 3)
            time.sleep(0.05)
            actions = [s["action"] for s in fake.of("slot")]
            check(f"/slots {mode}: restore AND save were attempted", actions == ["restore", "save"], str(actions))
            check(f"/slots {mode}: turn result unchanged", st == 200 and data == b"".join(SSE_FRAMES), str(st))
            check(f"/slots {mode}: slot key still set after the successful forward", status(port)["current_slot_key"] == KEY)
        fake.slots_mode = "ok"
        # --no-save: no save call at all
        s2, p2, port2 = start_proxy(fake.port, state_dir, save=False)
        try:
            fake.reset()
            st, _, data = chat(port2, letta_body(AGENT_ID_2, tools=TOOLS_UNSORTED))
            time.sleep(0.1)
            check("--no-save: turn ok", st == 200 and data == b"".join(SSE_FRAMES))
            check("--no-save: no save call", not [s for s in fake.of("slot") if s["action"] == "save"])
        finally:
            stop_proxy(s2, p2)

    run_case("7. /slots failures never change the turn", case_slot_failures)

    # ---- 7b. save guards: low free space skips; a save landing outside warns --
    class LogTap(logging.Handler):
        def __init__(self):
            super().__init__(level=logging.DEBUG)
            self.records: list[logging.LogRecord] = []

        def emit(self, record):
            self.records.append(record)

        def text(self) -> str:
            return "\n".join(r.getMessage() for r in self.records)

        def warnings(self, needle: str) -> list[logging.LogRecord]:
            return [r for r in self.records if r.levelno >= logging.WARNING and needle in r.getMessage()]

    def case_save_guards():
        tap = LogTap()
        warm_proxy.log.addHandler(tap)
        warm_proxy.log.setLevel(logging.DEBUG)
        try:
            # (a) the volume is nearly full: the save is skipped with a WARNING,
            # the turn is untouched, nothing partial is written
            fake.reset()
            proxy.current_slot_key = KEY_2          # no restore this turn
            before = (alias_dir / f"{KEY_2}.bin").stat().st_mtime_ns
            proxy.free_bytes = lambda: 1024          # shadow the instance's probe
            try:
                st, _, data = chat(port, letta_body(AGENT_ID_2, tools=TOOLS_UNSORTED))
                time.sleep(0.1)
            finally:
                del proxy.free_bytes
            check("low free space: turn ok", st == 200 and data == b"".join(SSE_FRAMES))
            check("low free space: no save call reached the target", not [s for s in fake.of("slot") if s["action"] == "save"])
            check("low free space: the existing .bin is untouched", (alias_dir / f"{KEY_2}.bin").stat().st_mtime_ns == before)
            check("low free space: a WARNING names the reason", bool(tap.warnings("low_free_space")), tap.text()[-300:])
            check("low free space: the slot key still reads current (the slot itself is fine)",
                  status(port)["current_slot_key"] == KEY_2)
            # a healthy volume saves again
            fake.reset()
            chat(port, letta_body(AGENT_ID_2, tools=TOOLS_UNSORTED))
            check("free space back: the next turn saves", wait_for(lambda: any(s["action"] == "save" and s["t1"] for s in fake.of("slot")), 3))
            # (b) the target's --slot-save-path is NOT <state-dir>/<alias>: the
            # save answers 200 but no .bin appears beside the .json — the proxy
            # says so in one WARNING (Phase 2 would otherwise see restore never fire)
            elsewhere = tmp / "elsewhere"
            elsewhere.mkdir()
            fake2 = FakeLlama(elsewhere)
            s4, p4, port4 = start_proxy(fake2.port, tmp / "state-outside")
            try:
                tap.records.clear()
                st, _, data = chat(port4, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
                wait_for(lambda: any(s["action"] == "save" and s["t1"] for s in fake2.of("slot")), 3)
                time.sleep(0.1)
                check("save elsewhere: turn ok", st == 200 and data == b"".join(SSE_FRAMES))
                check("save elsewhere: the save answered 200 and the file landed in the server's own dir",
                      (elsewhere / f"{KEY}.bin").is_file())
                check("save elsewhere: no .bin in the proxy's alias dir", not (tmp / "state-outside" / ALIAS / f"{KEY}.bin").exists())
                check("save elsewhere: a WARNING says the save landed outside the state dir",
                      bool(tap.warnings("outside")), tap.text()[-300:])
            finally:
                stop_proxy(s4, p4)
                fake2.stop()
            check("save guards: no log line carries a raw agent id", AGENT_ID not in tap.text() and AGENT_ID_2 not in tap.text())
            check("save guards: no log line carries prompt text", "helpful assistant" not in tap.text())
        finally:
            warm_proxy.log.removeHandler(tap)
            warm_proxy.log.setLevel(logging.NOTSET)

    run_case("7b. save guards: low free space / save landing outside the state dir", case_save_guards)

    # ---- 8. target down -> 502 -----------------------------------------------
    def case_target_down():
        dead = free_port()
        s3, p3, port3 = start_proxy(dead, tmp / "state-down")
        try:
            st, hdrs, data = chat(port3, letta_body(AGENT_ID, tools=TOOLS_UNSORTED))
            check("target down: chat answers 502", st == 502, str(st))
            check("target down: 502 body is JSON, not an invented answer",
                  hdrs.get("content-type", "").startswith("application/json") and b"choices" not in data)
            st, _, _ = request(port3, "GET", "/health")
            check("target down: GET passes the 502 too", st == 502, str(st))
            check("target down: status target_up false", wait_for(lambda: status(port3)["target_up"] is False, 3))
        finally:
            stop_proxy(s3, p3)

    run_case("8. target down -> 502", case_target_down)

    # ---- 9. warm-on-start -----------------------------------------------------
    def case_warm_on_start():
        # (a) only a .json exists -> replay with max_tokens 1, stream false
        sd = tmp / "state-warm-a"
        body = json.dumps(letta_body(AGENT_ID, tools=sorted(TOOLS_UNSORTED, key=lambda t: t["function"]["name"]))).encode()
        warm_proxy.persist_prompt(sd / ALIAS, KEY, body)
        fake_a = FakeLlama(sd / ALIAS)
        s4, p4, port4 = start_proxy(fake_a.port, sd, warm_on_start=True)
        try:
            check("(a) replay fired", wait_for(lambda: any(c["t1"] for c in fake_a.of("chat")), 5))
            c = fake_a.of("chat")[0]["body"]
            check("(a) replay uses max_tokens 1", c.get("max_tokens") == 1 and "max_completion_tokens" not in c, str({k: c.get(k) for k in ("max_tokens", "max_completion_tokens")}))
            check("(a) replay is non-streaming", c.get("stream") is False and "stream_options" not in c)
            check("(a) replay carries the same messages",
                  json.dumps(c["messages"]) == json.dumps(json.loads(body)["messages"]))
            check("(a) no restore attempted without a .bin", not [s for s in fake_a.of("slot") if s["action"] == "restore"])
            st = status(port4)
            ok = wait_for(lambda: status(port4)["last_warm"] is not None, 3)
            st = status(port4)
            check("(a) last_warm kind=replay ok=True", ok and st["last_warm"]["kind"] == "replay" and st["last_warm"]["ok"] is True, str(st["last_warm"]))
            check("(a) current_slot_key set by the warm", st["current_slot_key"] == KEY)
        finally:
            stop_proxy(s4, p4)
            fake_a.stop()

        # (b) a .bin exists -> restore THEN replay (Phase 0: a restored slot is not reused
        # on the DeltaNet/SWA models, so the replay is the warm there; elsewhere it is cheap)
        sd = tmp / "state-warm-b"
        warm_proxy.persist_prompt(sd / ALIAS, KEY, body)
        (sd / ALIAS / f"{KEY}.bin").write_bytes(b"KV")
        # an older other being must not win the "most recent" pick
        warm_proxy.persist_prompt(sd / ALIAS, KEY_2, body)
        old = time.time() - 3600
        os.utime(sd / ALIAS / f"{KEY_2}.json", (old, old))
        fake_b = FakeLlama(sd / ALIAS)
        s5, p5, port5 = start_proxy(fake_b.port, sd, warm_on_start=True)
        try:
            check("(b) restore fired", wait_for(lambda: any(s["t1"] for s in fake_b.of("slot") if s["action"] == "restore"), 5))
            r = [s for s in fake_b.of("slot") if s["action"] == "restore"]
            check("(b) restored the most recently used key", r and r[0]["filename"] == f"{KEY}.bin", str(r))
            check("(b) replay fired after the restore", wait_for(lambda: any(c["t1"] for c in fake_b.of("chat")), 5))
            rs = [s for s in fake_b.of("slot") if s["action"] == "restore"]
            ch = fake_b.of("chat")
            check("(b) the restore completed before the replay began", rs and ch and rs[0]["t1"] <= ch[0]["t0"], "")
            st = status(port5)
            check("(b) last_warm kind=restore+replay ok=True", st["last_warm"] and st["last_warm"]["kind"] == "restore+replay" and st["last_warm"]["ok"] is True, str(st["last_warm"]))
            check("(b) current_slot_key set by the restore", st["current_slot_key"] == KEY)
        finally:
            stop_proxy(s5, p5)
            fake_b.stop()

        # (c) target down at start: no warm until it comes up; down again forgets the key
        sd = tmp / "state-warm-c"
        warm_proxy.persist_prompt(sd / ALIAS, KEY, body)
        fake_c = FakeLlama(sd / ALIAS)
        fake_c.health_up = False
        s6, p6, port6 = start_proxy(fake_c.port, sd, warm_on_start=True)
        try:
            time.sleep(0.4)
            check("(c) no warm while the target reports down", not fake_c.of("chat") and status(port6)["target_up"] is False)
            fake_c.health_up = True
            check("(c) warm fires on the down->up transition", wait_for(lambda: any(c["t1"] for c in fake_c.of("chat")), 5))
            wait_for(lambda: status(port6)["current_slot_key"] == KEY, 3)
            check("(c) slot key set", status(port6)["current_slot_key"] == KEY)
            fake_c.health_up = False
            check("(c) a down transition forgets the slot key",
                  wait_for(lambda: status(port6)["target_up"] is False and status(port6)["current_slot_key"] is None, 3))
            n_before = len(fake_c.of("chat"))
            fake_c.health_up = True
            check("(c) the next up warms again", wait_for(lambda: len(fake_c.of("chat")) > n_before, 5))
        finally:
            stop_proxy(s6, p6)
            fake_c.stop()

        # (d) warm-on-start with an empty state dir does nothing and does not crash
        sd = tmp / "state-warm-d"
        fake_d = FakeLlama(sd / ALIAS)
        s7, p7, port7 = start_proxy(fake_d.port, sd, warm_on_start=True)
        try:
            time.sleep(0.3)
            check("(d) nothing to warm -> no chat, no slot call", not fake_d.of("chat") and not fake_d.of("slot"))
            check("(d) status still answers", status(port7)["target_up"] is True)
        finally:
            stop_proxy(s7, p7)
            fake_d.stop()

    run_case("9. warm-on-start", case_warm_on_start)

    # ---- 10. /warm/status shape -----------------------------------------------
    def case_status_shape():
        st = status(port)
        for k in ("alias", "current_slot_key", "known_keys", "last_warm", "target_up", "waiting"):
            check(f"status has {k}", k in st)
        check("status alias", st.get("alias") == ALIAS)
        check("status known_keys is an int", isinstance(st.get("known_keys"), int))
        check("status target_up is a bool", isinstance(st.get("target_up"), bool))
        lw = st.get("last_warm")
        check("status last_warm is None or {kind, seconds, ok}",
              lw is None or all(k in lw for k in ("kind", "seconds", "ok")), str(lw))
        text = json.dumps(st)
        check("status never carries a raw agent id", AGENT_ID not in text and AGENT_ID_2 not in text)
        st2, _, _ = request(port, "GET", "/warm/other")
        check("other /warm/ paths are 404 on the proxy", st2 == 404, str(st2))

    run_case("10. /warm/status shape", case_status_shape)

    stop_proxy(server, proxy)
    fake.stop()

    # ---- 11. the module never logs prompt text or raw ids (source contract) --
    def case_source_contract():
        src = (REPO / "ops" / "warm_proxy.py").read_text(encoding="utf-8")
        check("stdlib only: no third-party imports",
              not any(f"import {m}" in src for m in ("httpx", "requests", "fastapi", "aiohttp", "flask")))
        check("logs by exception TYPE name, never str(e)", "type(e).__name__" in src or "type(exc).__name__" in src)

    run_case("11. source contract", case_source_contract)

    fails = [r for r in _results if not r[1]]
    print(f"\n{len(_results) - len(fails)} passed, {len(fails)} failed")
    for name, _, detail in fails:
        print(f"  FAIL {name}" + (f" — {detail}" if detail else ""))
    return osk.exit_code(bool(fails))


if __name__ == "__main__":
    sys.exit(main())
