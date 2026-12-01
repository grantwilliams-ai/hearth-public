#!/usr/bin/env python3
"""The Hearth's embedding door: one address for every home's archival memory.

Letta sends each archival save and search here (a home's embedding_config
points at http://<bridge>:8731/v1, set by provisioner.EMBEDDING_CONFIG). The
door forwards to the Z13's Qwen3-Embedding-8B (llama.cpp, Thunderbolt) and, if
the Z13 does not answer well, to the desktop's Ollama copy of the SAME weights
pinned to the processor, so a fallback never takes the graphics card from a
local body. Both sides give the same vectors (cosine >= 0.9988, measured
2026-10-22), so a being's memories stay one searchable set whichever side made
them.

What it does to a request, and nothing else:
- drops the caller's Authorization header (Letta sends the house OpenAI key to
  any OpenAI-type embedder; it must never leave this machine);
- fits each input to the model's window: an input over SAFE_BYTES of UTF-8 is
  counted with the Z13's own tokenizer and, past TOKEN_LIMIT tokens, cut to
  exactly its first TOKEN_LIMIT tokens (a longer save is searchable by its
  opening). With the Z13 down, Ollama cuts to its own 8,192-token window
  instead (cosine 0.998 against the Z13's cut, measured 2026-10-22);
- checks the answer: one finite, non-zero, 4096-wide vector per input, in order.
A failed or malformed answer from the Z13 sends this request to the fallback
and skips the Z13 for PRIMARY_RETRY_S; after that ONE request tries the Z13
again while the rest keep using the fallback. The Z13 attempt has its own
PRIMARY_BUDGET_S, and every request ends within TOTAL_DEADLINE_S (a timer
shuts the connection), well inside Letta's own wait for an embedder (3,600 s
since the hearth_llm_timeout patch, which raises the OpenAI client's default
for every Letta call, embeddings included). It logs which
side answered, how many inputs and how long it took — never text, vectors,
headers or exception text.

Outbound calls go straight to the upstream (http.client: no proxy settings,
no redirect followed), and both upstreams must be loopback or private
addresses (checked at start).

Run: python3 scripts/embed_router.py [--listen 172.17.0.1] [--port 8731]
The listen address must pass the façade bridge door's rule
(openai_facade.bridge_bind_refusal): loopback, or the address of a docker
bridge with only virtual members. Anything else is refused at start.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import math
import os
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from openai_facade import bridge_bind_refusal  # noqa: E402 — the one bridge-address rule

PRIMARY_BASE = os.environ.get("HEARTH_EMBED_PRIMARY", "http://192.168.78.1:8730")
FALLBACK_BASE = os.environ.get("HEARTH_EMBED_FALLBACK", "http://127.0.0.1:11434")
FALLBACK_MODEL = os.environ.get("HEARTH_EMBED_FALLBACK_MODEL",
                                "qwen3-embedding:8b-ctx8k-cpu")
EXPECTED_DIM = 4096
TOKEN_LIMIT = 8000            # the window is 8,192; room for the end-of-text token
SAFE_BYTES = TOKEN_LIMIT      # byte-level BPE: never more tokens than UTF-8 bytes
MAX_INPUTS = 64
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_ANSWER_BYTES = 64 * 1024 * 1024
PRIMARY_TIMEOUT_S = 10.0      # a long save takes ~1.5 s on the Z13
PRIMARY_BUDGET_S = 60.0       # the whole Z13 attempt, fitting included
TOKENIZE_TIMEOUT_S = 5.0
TOTAL_DEADLINE_S = 540.0      # the processor needs ~5 min for an 8,000-token save
PRIMARY_RETRY_S = 30.0
PASS_THROUGH_4XX = (400, 413, 422)   # the request itself is wrong; the fallback would agree

_state_lock = threading.Lock()
_primary_down_until = 0.0     # 0.0: the circuit is closed (the Z13 is in use)
_probe_in_flight = False      # the one recovery try is out
_generation = 0               # bumped on every open/close; stale results are ignored
_last = {"primary": "unknown", "fallback": "unknown",
         "status": "degraded", "reason": "no embedding attempted"}
_last_result_at: float | None = None


class Refused(Exception):
    """An answer that is not one good vector per input. Its one argument is a
    fixed sentence from this file, never text from the answer."""


class BadRequest(Exception):
    """A request this door will not forward. Its one argument is a fixed
    sentence from this file, never text from the request."""


class UpstreamStatus(Exception):
    """An upstream answered with a status other than 200 (a 30x included:
    nothing is followed). `code` is the status."""

    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


def check_listen(addr: str) -> str:
    """The door listens where the façade's bridge door may: nowhere else."""
    refusal = bridge_bind_refusal(addr)
    if refusal is not None:
        raise SystemExit(f"refusing to listen on {addr}: {refusal}")
    return addr


def check_upstream(base: str) -> str:
    """An upstream is plain http on a loopback or private IPv4 address."""
    u = urllib.parse.urlsplit(base)
    try:
        ip = ipaddress.IPv4Address(u.hostname or "")
    except ValueError:
        raise SystemExit(f"refusing upstream {base}: not an IPv4 address")
    if u.scheme != "http" or not (ip.is_loopback or ip.is_private) or u.path not in ("", "/"):
        raise SystemExit(f"refusing upstream {base}: loopback or private http only")
    return base.rstrip("/")


def clean_inputs(body: dict) -> list[str]:
    """The request's inputs as a list of 1-64 strings."""
    raw = body.get("input")
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not items or len(items) > MAX_INPUTS:
        raise BadRequest("input must be a string or a list of 1-64 strings")
    if not all(isinstance(t, str) for t in items):
        raise BadRequest("every input must be a string")
    return items


def validate(answer: dict, n: int) -> dict:
    """One finite, non-zero EXPECTED_DIM vector per input, row i at index i."""
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(data, list) or len(data) != n:
        raise Refused("wrong number of vectors")
    for i, row in enumerate(data):
        vec = row.get("embedding") if isinstance(row, dict) else None
        if not isinstance(vec, list) or len(vec) != EXPECTED_DIM:
            raise Refused("wrong vector width")
        if not all(type(x) in (int, float) and math.isfinite(x) for x in vec):
            raise Refused("not a finite vector")
        norm = math.fsum(x * x for x in vec)
        if not (math.isfinite(norm) and norm > 0):
            raise Refused("zero vector")
        if row.get("index") != i:
            raise Refused("vectors out of order")
    return answer


def post(url: str, payload: dict, deadline: float, op_timeout: float) -> dict:
    """POST JSON straight to `url` (plain http.client: no proxy, no redirect).
    Each wait is at most `op_timeout`; at `deadline` a timer shuts the socket,
    so nothing — slow headers, chunk framing, a trickled body — outlasts it."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    u = urllib.parse.urlsplit(url)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80,
                                      timeout=min(op_timeout, left))
    timer = None
    try:
        conn.connect()
        sock = conn.sock

        def cut():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(max(0.0, deadline - time.monotonic()), cut)
        timer.daemon = True
        timer.start()
        conn.request("POST", u.path, body=json.dumps(payload).encode(),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        if resp.status != 200:
            raise UpstreamStatus(resp.status)
        data = resp.read(MAX_ANSWER_BYTES + 1)
        if time.monotonic() >= deadline:
            raise TimeoutError
        if len(data) > MAX_ANSWER_BYTES:
            raise Refused("answer too large")
        return json.loads(data)
    finally:
        if timer is not None:
            timer.cancel()
        conn.close()


def fit(text: str, deadline: float) -> str:
    """`text`, or its first TOKEN_LIMIT tokens by the Z13's own tokenizer."""
    if len(text.encode("utf-8", "surrogatepass")) <= SAFE_BYTES:
        return text
    budget = min(deadline, time.monotonic() + 2 * TOKENIZE_TIMEOUT_S)
    tokens = post(PRIMARY_BASE + "/tokenize", {"content": text}, budget,
                  TOKENIZE_TIMEOUT_S).get("tokens")
    if not isinstance(tokens, list):
        raise Refused("tokenizer answer malformed")
    if len(tokens) <= TOKEN_LIMIT:
        return text
    cut = post(PRIMARY_BASE + "/detokenize", {"tokens": tokens[:TOKEN_LIMIT]}, budget,
               TOKENIZE_TIMEOUT_S).get("content")
    if not isinstance(cut, str) or not cut or not text.startswith(cut):
        raise Refused("tokenizer cut malformed")
    return cut


def _admit_primary() -> tuple[bool, int, bool]:
    """(try the Z13?, the circuit generation it was admitted under, is this the
    one recovery try?). Always while the circuit is closed; once it has been
    open PRIMARY_RETRY_S, exactly one request retries while the rest fall back."""
    global _probe_in_flight
    with _state_lock:
        if _probe_in_flight:
            return False, _generation, False
        if _primary_down_until == 0.0:
            return True, _generation, False
        if time.monotonic() >= _primary_down_until:
            _probe_in_flight = True
            return True, _generation, True
        return False, _generation, False


def _primary_result(ok: bool, generation: int, probing: bool) -> None:
    """Record a Z13 attempt. Only an attempt admitted under the CURRENT
    generation changes the circuit; an older one's late answer is ignored."""
    global _primary_down_until, _probe_in_flight, _generation
    with _state_lock:
        if probing:
            _probe_in_flight = False
        if generation != _generation:
            return
        if ok:
            if _primary_down_until != 0.0:      # the recovery try succeeded
                _primary_down_until = 0.0
                _generation += 1
            _last["primary"] = "up"
        else:
            _primary_down_until = time.monotonic() + PRIMARY_RETRY_S
            _generation += 1
            _last["primary"] = "down"


def _embedding_result(ok: bool, reason: str | None = None, *, fallback: bool = False) -> None:
    """Last completed attempt, using only fixed reasons or exception type names."""
    global _last_result_at
    with _state_lock:
        _last_result_at = time.monotonic()
        _last["status"] = "ok" if ok else "degraded"
        _last["reason"] = reason
        if fallback:
            _last["fallback"] = "up" if ok else "down"


def embed(inputs: list[str], model: str) -> tuple[dict, str]:
    """Answer from the Z13, or from the fallback when the Z13 cannot. The Z13
    attempt has its own PRIMARY_BUDGET_S inside the whole-request deadline, so
    a slow Z13 always leaves the fallback time to answer."""
    deadline = time.monotonic() + TOTAL_DEADLINE_S
    n = len(inputs)
    use_primary, generation, probing = _admit_primary()
    if use_primary:
        primary_deadline = min(deadline, time.monotonic() + PRIMARY_BUDGET_S)
        try:
            fitted = [fit(t, primary_deadline) for t in inputs]
            answer = validate(post(PRIMARY_BASE + "/v1/embeddings",
                                   {"model": model, "input": fitted},
                                   primary_deadline, PRIMARY_TIMEOUT_S), n)
            _primary_result(True, generation, probing)
            _embedding_result(True)
            return answer, "z13"
        except UpstreamStatus as e:
            if e.code in PASS_THROUGH_4XX:
                _primary_result(True, generation, probing)   # the Z13 answered; the request is wrong
                _embedding_result(True, f"last request refused (http {e.code})")
                raise
            reason = f"http {e.code}"
        except Refused as e:
            reason = e.args[0]
        except Exception as e:
            reason = type(e).__name__
        _primary_result(False, generation, probing)
        print(f"z13 not used ({reason}); fallback for {PRIMARY_RETRY_S:.0f} s", flush=True)
    try:
        answer = validate(post(FALLBACK_BASE + "/v1/embeddings",
                               {"model": FALLBACK_MODEL, "input": inputs},
                               deadline, TOTAL_DEADLINE_S), n)
    except Exception as e:
        _embedding_result(False, type(e).__name__, fallback=True)
        raise
    _embedding_result(True, fallback=True)
    return answer, "desktop"


class Door(BaseHTTPRequestHandler):
    server_version = "hearth-embed-router"

    def log_message(self, *args):   # the default line names the client and path
        pass

    def _reply(self, code: int, obj: dict) -> None:
        out = json.dumps(obj).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        except OSError:
            print("caller left before the answer was sent", flush=True)

    def do_GET(self):
        if self.path.rstrip("/") in ("/health", "/v1/health"):
            with _state_lock:
                age = (None if _last_result_at is None else
                       round(max(0.0, time.monotonic() - _last_result_at), 1))
                state = {**_last, "last_result_age_s": age}
            self._reply(200, state)
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") not in ("/v1/embeddings", "/embeddings"):
            self._reply(404, {"error": "not found"})
            return
        try:
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise BadRequest("Content-Length must be a number")
            if not 0 < size <= MAX_BODY_BYTES:
                raise BadRequest("body missing or too large")
            try:
                body = json.loads(self.rfile.read(size))
            except ValueError:
                raise BadRequest("body must be JSON")
            if not isinstance(body, dict):
                raise BadRequest("body must be a JSON object")
            inputs = clean_inputs(body)
        except BadRequest as e:
            self._reply(400, {"error": e.args[0]})
            return
        started = time.monotonic()
        try:
            answer, side = embed(inputs, str(body.get("model") or "qwen3-embedding-8b"))
        except UpstreamStatus as e:
            if e.code in PASS_THROUGH_4XX:
                print(f"refused by the embedder (http {e.code}), {len(inputs)} input(s)",
                      flush=True)
                self._reply(400, {"error": f"the embedder refused the request (http {e.code})"})
            else:
                print(f"no embedder answered (http {e.code}), {len(inputs)} input(s)",
                      flush=True)
                self._reply(502, {"error": "no embedder answered"})
            return
        except Exception as e:
            print(f"no embedder answered ({type(e).__name__}), {len(inputs)} input(s)", flush=True)
            self._reply(502, {"error": "no embedder answered"})
            return
        print(f"{side} {len(inputs)} input(s) {round((time.monotonic() - started) * 1000)} ms",
              flush=True)
        self._reply(200, answer)


class DoorServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # The stdlib default prints a traceback (exception text) to stderr.
        print(f"request ended early ({type(sys.exc_info()[1]).__name__})", flush=True)


def main(argv: list[str] | None = None) -> int:
    global PRIMARY_BASE, FALLBACK_BASE
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--listen", default="172.17.0.1")
    ap.add_argument("--port", type=int, default=8731)
    args = ap.parse_args(argv)
    host = check_listen(args.listen)
    PRIMARY_BASE = check_upstream(PRIMARY_BASE)
    FALLBACK_BASE = check_upstream(FALLBACK_BASE)
    server = DoorServer((host, args.port), Door)
    print(f"embedding door on {host}:{args.port} (z13 first, desktop fallback)", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
