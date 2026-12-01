#!/usr/bin/env python3
"""Hermetic units — scripts/local_body.py (Kimi Q1, 2026-10-11).

"Is this being's local model server provably not running?" is asked before a
Lounge / Telegram turn and a Session start, so it must never say "down" for a
model that is up, or for anything it cannot tell. Pinned here:

  A  the roster table is read from ops/register_llamacpp_providers.py as TEXT
     (never imported): every alias the registrar names has its port; an
     unreadable or malformed file is "nothing known"
  B  not_serving() is True ONLY when a roster llama.cpp handle's server port
     and warm-proxy port are REFUSED on every address; one "up" or one
     "unknown" anywhere is False; API, Ollama, unknown-alias, non-string and
     empty handles are False without a single look
  C  look() against real loopback sockets made here: a listening port is
     "up", a closed one "refused", an address that cannot be reached
     "unknown" — and a look that raises is "unknown"
  D  the two "cannot tell" guards after every look refused: a machine that
     does not have the docker bridge address, and a listener on IPv6 loopback
  E  provider_points_here(): True only for the roster body's own provider row
     recorded at host.docker.internal on the server or proxy port

No Letta, no model, no vault path. The only sockets are loopback ones this
file opens and closes itself.
"""
from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "ops"))

import local_body  # noqa: E402

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


def case_roster() -> None:
    print("A — the roster table, read as text")
    import sys
    ports = local_body.roster_ports()
    check("A0 the roster is read as text: the registrar is not imported",
          "register_llamacpp_providers" not in sys.modules)
    # The registrar's own table, by import, is the truth this must match.
    import register_llamacpp_providers as reg
    want = {alias: port for alias, port in reg.ROSTER.values()}
    check("A1 every alias the registrar names is read with its server port",
          ports == want and len(ports) >= 10, f"read={len(ports)} want={len(want)}")
    check("A2 the proxy offset is the registrar's",
          local_body.PROXY_OFFSET == reg.PROXY_OFFSET)
    with tempfile.TemporaryDirectory() as td:
        missing = Path(td) / "nope.py"
        check("A3 a missing file is 'nothing known'",
              local_body.roster_ports(missing) == {})
        bad = Path(td) / "bad.py"
        bad.write_text("ROSTER = {\n  'k': ('alias', \n", encoding="utf-8")
        check("A4 a file that does not parse is 'nothing known'",
              local_body.roster_ports(bad) == {})
        odd = Path(td) / "odd.py"
        odd.write_text(
            "import os\nROSTER = {'a': ('alias-a', 8101), 'b': ('alias-b', '8102'),\n"
            "          'c': ('alias-c', True), 'd': ('alias-d', 70000), 'e': 'x'}\n",
            encoding="utf-8")
        check("A5 only well-formed (alias, port) rows are kept",
              local_body.roster_ports(odd) == {"alias-a": 8101},
              repr(local_body.roster_ports(odd)))
        computed = Path(td) / "computed.py"
        computed.write_text("ROSTER = build()\n", encoding="utf-8")
        check("A6 a table that is not a literal is 'nothing known' (never run)",
              local_body.roster_ports(computed) == {})
    check("A7 the real table is still read after the odd files (the cache is "
          "per file)", local_body.roster_ports() == want)


def case_not_serving() -> None:
    print("B — not_serving(): only a provable 'down' is True")
    ports = {"alias-a": 8101}
    handle = "openai-proxy/alias-a"

    def _looks(answers: dict, default="refused"):
        seen: list = []

        def _look(host, port):
            seen.append((host, port))
            return answers.get((host, port), default)
        return _look, seen

    def _here(host):
        return True

    look, seen = _looks({})
    asked = local_body.HOSTS + (local_body.V6_LOOPBACK,)
    check("B1 every look refused -> not serving; the server port and the "
          "proxy port were asked on both addresses, then on IPv6 loopback",
          local_body.not_serving(handle, ports=ports, look_fn=look, local_fn=_here) is True
          and seen == [(h, p) for h in asked for p in (18101, 8101)], repr(seen))
    for host in local_body.HOSTS:
        for port in (8101, 18101):
            for answer in ("up", "unknown"):
                look, _ = _looks({(host, port): answer})
                check(f"B2 {answer} at {host}:{port} -> NOT 'not serving'",
                      local_body.not_serving(handle, ports=ports, look_fn=look,
                                             local_fn=_here) is False)
    look, seen = _looks({(local_body.HOSTS[0], 18101): "up"})
    local_body.not_serving(handle, ports=ports, look_fn=look, local_fn=_here)
    check("B3 a model that is up costs ONE look (the proxy on the bridge)",
          seen == [(local_body.HOSTS[0], 18101)], repr(seen))
    for other in ("openrouter/anthropic/claude-sonnet-5", "ollama/qwen3:32b",
                  "openai-proxy/not-in-the-roster", "openai-proxy/", "", None,
                  42, ["openai-proxy/alias-a"]):
        look, seen = _looks({})
        check(f"B4 {other!r} is never 'not serving', and nothing is looked at",
              local_body.not_serving(other, ports=ports, look_fn=look) is False
              and seen == [], repr(seen))

    def _boom(host, port):
        raise RuntimeError("synthetic")
    check("B5 a look that raises -> NOT 'not serving'",
          local_body.not_serving(handle, ports=ports, look_fn=_boom) is False)
    look, _ = _looks({})
    check("B6 an empty roster (the table could not be read) -> NOT 'not serving'",
          local_body.not_serving(handle, ports={}, look_fn=look) is False)


def case_cannot_tell() -> None:
    print("D — everything refused is still not proof in two cases")
    ports = {"alias-a": 8101}
    handle = "openai-proxy/alias-a"
    refused = lambda host, port: "refused"          # noqa: E731
    check("D1 a machine without the docker bridge address -> cannot tell",
          local_body.not_serving(handle, ports=ports, look_fn=refused,
                                 local_fn=lambda h: False) is False)
    asked: list = []

    def _local(host):
        asked.append(host)
        return True
    local_body.not_serving(handle, ports=ports, look_fn=refused, local_fn=_local)
    check("D2 the address asked about is the bridge, and only once",
          asked == [local_body.BRIDGE], repr(asked))
    for port in (8101, 18101):
        def _v6(host, p, port=port):
            return "up" if (host, p) == (local_body.V6_LOOPBACK, port) else "refused"
        check(f"D3 a listener on IPv6 loopback only (port {port}) -> cannot tell",
              local_body.not_serving(handle, ports=ports, look_fn=_v6,
                                     local_fn=lambda h: True) is False)

    def _no_v6(host, p):
        return "unknown" if host == local_body.V6_LOOPBACK else "refused"
    check("D4 a machine with no IPv6 at all still gets its answer",
          local_body.not_serving(handle, ports=ports, look_fn=_no_v6,
                                 local_fn=lambda h: True) is True)
    check("D5 is_local(): loopback is this machine's; TEST-NET-1 is not; "
          "nonsense is not",
          local_body.is_local("127.0.0.1") is True
          and local_body.is_local("192.0.2.1") is False
          and local_body.is_local("not an address") is False)
    up_seen: list = []

    def _up(host, p):
        up_seen.append((host, p))
        return "up"
    local_body.not_serving(handle, ports=ports, look_fn=_up,
                           local_fn=lambda h: up_seen.append("local") or True)
    check("D6 a model that is up never reaches either guard (still one look)",
          up_seen == [(local_body.BRIDGE, 18101)], repr(up_seen))


def case_provider() -> None:
    print("E — provider_points_here(): where Letta would really call")
    table = {"alias-a": ("keya", 8101), "alias-b": ("keyb", 8102)}
    handle = "openai-proxy/alias-a"

    def _rows(*urls, name="llamacpp-keya"):
        return [{"name": "llamacpp-keyb", "base_url": "http://host.docker.internal:18102/v1"},
                {"name": "openai", "base_url": None}] + [
                    {"name": name, "base_url": u} for u in urls]

    def _ok(rows, h=handle):
        return local_body.provider_points_here(h, rows, table=table)
    check("E1 the provider at the warm proxy's port, or at the server port "
          "(with or without a trailing slash) -> points here",
          _ok(_rows("http://host.docker.internal:18101/v1")) is True
          and _ok(_rows("http://host.docker.internal:8101/v1")) is True
          and _ok(_rows("http://host.docker.internal:18101/v1/")) is True)
    for label, url in (
            ("another machine", "http://192.168.50.7:18101/v1"),
            ("another machine by name", "http://z13.local:8101/v1"),
            ("another port on this machine", "http://host.docker.internal:9000/v1"),
            ("another body's port", "http://host.docker.internal:18102/v1"),
            ("loopback (Letta's own container)", "http://127.0.0.1:18101/v1"),
            ("https", "https://host.docker.internal:18101/v1"),
            ("no address recorded", None),
            ("an address that is not text", 18101)):
        check(f"E2 the provider recorded at {label} -> cannot tell",
              _ok(_rows(url)) is False, repr(url))
    check("E3 no provider row for that body -> cannot tell",
          _ok(_rows()) is False
          and _ok(_rows("http://host.docker.internal:18101/v1",
                        name="llamacpp-other")) is False)
    check("E4 two rows of that name that disagree -> cannot tell",
          _ok(_rows("http://host.docker.internal:18101/v1",
                    "http://192.168.50.7:18101/v1")) is False)
    for bad in (None, {}, "rows", 7, [None, "x", 3]):
        check(f"E5 a provider list that is {bad!r} -> cannot tell",
              _ok(bad) is False)
    for other in ("openrouter/anthropic/claude-sonnet-5", "ollama/qwen3:32b",
                  "openai-proxy/not-in-the-roster", "", None, 42):
        check(f"E6 {other!r} is not a roster body -> False",
              _ok(_rows("http://host.docker.internal:18101/v1"), other) is False)
    import register_llamacpp_providers as reg
    real = local_body.roster_table()
    check("E7 the table names every roster key, and the two addresses are "
          "exactly the ones the registrar writes",
          real == {alias: (key, port) for key, (alias, port) in reg.ROSTER.items()}
          and all(local_body.provider_points_here(
              reg.handle_for(key),
              [{"name": reg.provider_name(key),
                "base_url": reg.base_url_for(key, direct)}])
              for key in reg.ROSTER for direct in (False, True)),
          repr(sorted(real)[:3]))


def case_look() -> None:
    print("C — look(): real loopback sockets made here")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        check("C1 a listening port is 'up'",
              local_body.look("127.0.0.1", port) == "up")
    finally:
        srv.close()
    check("C2 the same port once closed is 'refused'",
          local_body.look("127.0.0.1", port) == "refused",
          local_body.look("127.0.0.1", port))
    # TEST-NET-1 (RFC 5737) is never routed: a timeout or "no route", never a
    # refusal. Bounded by CONNECT_TIMEOUT_S.
    check("C3 an address that cannot be reached is 'unknown', never 'refused'",
          local_body.look("192.0.2.1", 9) == "unknown")
    check("C4 the wait for one look is short",
          0 < local_body.CONNECT_TIMEOUT_S <= 0.5)


def case_loading() -> None:
    print("F — still_loading(): only an unmistakable loading answer")
    handle = "openai-proxy/alias-a"
    ports = {"alias-a": 8101}
    asked: list = []

    def _scripted(answers):
        asked.clear()

        def _ask(host, port):
            asked.append((host, port))
            return answers.get((host, port), "refused")
        return _ask

    bridge = (local_body.BRIDGE, 8101)
    loop = ("127.0.0.1", 8101)
    proxy = (local_body.BRIDGE, 18101)
    check("F1 a refused server port is not loading, and the proxy port is "
          "never asked",
          local_body.still_loading(handle, ports=ports,
                                    health_fn=_scripted({})) is False
          and bridge in asked and proxy not in asked
          and all(p == 8101 for _, p in asked))
    check("F2 a 503 Loading model on the server port is loading, one ask",
          local_body.still_loading(
              handle, ports=ports,
              health_fn=_scripted({bridge: "loading"})) is True
          and asked == [bridge])
    check("F3 a ready server is not loading, and is not asked twice",
          local_body.still_loading(
              handle, ports=ports,
              health_fn=_scripted({bridge: "ready"})) is False
          and asked == [bridge])
    check("F4 a timeout (unknown) is cannot tell, and does not try a second host",
          local_body.still_loading(
              handle, ports=ports,
              health_fn=_scripted({bridge: "unknown"})) is False
          and asked == [bridge])
    check("F5 a refused bridge and a ready loopback is not loading",
          local_body.still_loading(
              handle, ports=ports,
              health_fn=_scripted({bridge: "refused", loop: "ready"})) is False
          and asked == [bridge, loop])
    def _boom(*_a):
        raise OSError("x")

    check("F6 an API handle, an unknown alias, and a raising look are not loading",
          local_body.still_loading("ollama/qwen3:32b", ports=ports,
                                    health_fn=_scripted({bridge: "loading"})) is False
          and local_body.still_loading(handle, ports={},
                                        health_fn=_scripted({})) is False
          and local_body.still_loading(handle, ports=ports, health_fn=_boom) is False)
    check("F7 the health wait is the short bound",
          local_body.HEALTH_TIMEOUT_S == 1.5)

    class _H(BaseHTTPRequestHandler):
        body = b""
        status = 200

        def do_GET(self):
            data = type(self).body
            self.send_response(type(self).status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_a):
            pass

    def _serve(status, body):
        _H.status = status
        _H.body = body
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        return srv

    loading_body = json.dumps(
        {"error": {"code": 503, "message": "Loading model",
                   "type": "unavailable_error"}}).encode()
    srv = _serve(503, loading_body)
    try:
        port = srv.server_address[1]
        check("F8 a real 503 Loading model body is loading",
              local_body.server_health("127.0.0.1", port, timeout=1.0) == "loading")
        _H.status, _H.body = 200, b'{"status":"ok"}'
        check("F9 a real 200 is ready, even if the body mentions loading",
              local_body.server_health("127.0.0.1", port, timeout=1.0) == "ready")
        _H.body = b'{"error":{"message":"Loading model"}}'
        check("F10 a 200 whose body says Loading model is still ready",
              local_body.server_health("127.0.0.1", port, timeout=1.0) == "ready")
        _H.status, _H.body = 503, b'{"error":{"message":"busy"}}'
        check("F11 a 503 with any other body is cannot tell",
              local_body.server_health("127.0.0.1", port, timeout=1.0) == "unknown")
        _H.status, _H.body = 503, b"not json Loading model"
        check("F12 a garbage body is cannot tell",
              local_body.server_health("127.0.0.1", port, timeout=1.0) == "unknown")
        _H.status, _H.body = 500, loading_body
        check("F13 Loading model on any other status is cannot tell",
              local_body.server_health("127.0.0.1", port, timeout=1.0) == "unknown")
    finally:
        srv.shutdown()
        srv.server_close()
    closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed.bind(("127.0.0.1", 0))
    wrong = closed.getsockname()[1]
    closed.close()
    check("F14 a wrong (closed) port is refused, not loading",
          local_body.server_health("127.0.0.1", wrong, timeout=0.4) == "refused")
    hung = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    hung.bind(("127.0.0.1", 0))
    hung.listen(1)
    hang_port = hung.getsockname()[1]
    try:
        check("F15 a port that accepts and never answers is cannot tell",
              local_body.server_health("127.0.0.1", hang_port, timeout=0.3)
              == "unknown")
    finally:
        hung.close()


def _trickle(chunks, gap):
    """One loopback server: read the request, send chunks with sleeps between
    them, then hold the socket a moment. Closed by the caller."""
    stop = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def run():
        conn = None
        try:
            srv.settimeout(3)
            conn, _ = srv.accept()
            conn.settimeout(1)
            try:
                conn.recv(2048)
            except Exception:
                pass
            for i, chunk in enumerate(chunks):
                if stop.is_set():
                    break
                if i and gap:
                    left = gap
                    while left > 0 and not stop.is_set():
                        time.sleep(min(0.05, left))
                        left -= 0.05
                if stop.is_set():
                    break
                conn.sendall(chunk)
            end = time.monotonic() + 0.4
            while time.monotonic() < end and not stop.is_set():
                time.sleep(0.05)
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return srv, port, thread, stop


def case_health_deadline() -> None:
    print("F — one deadline across a slow health answer")
    # Headers that keep arriving inside each socket wait, but not inside the
    # total deadline. A few bytes, short sleeps. The call must give up.
    slow_head = [b"HTTP/1.1", b" 503 ", b"Slow\r\n", b"Content-Length: 8\r\n\r\n"]
    srv, port, thread, stop = _trickle(slow_head, 0.2)
    try:
        t0 = time.monotonic()
        got = local_body.server_health("127.0.0.1", port, timeout=0.35)
        elapsed = time.monotonic() - t0
        check("F16 a slow header is cannot tell, inside the deadline",
              got == "unknown" and elapsed < 0.8,
              f"got={got} elapsed={elapsed:.2f}")
    finally:
        stop.set()
        srv.close()
        thread.join(timeout=2)
    body = b"abcdefgh"
    head = (b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n")
    srv, port, thread, stop = _trickle(
        [head, body[:2], body[2:4], body[4:6], body[6:]], 0.2)
    try:
        t0 = time.monotonic()
        got = local_body.server_health("127.0.0.1", port, timeout=0.35)
        elapsed = time.monotonic() - t0
        check("F17 a slow 503 body is cannot tell, inside the deadline",
              got == "unknown" and elapsed < 0.8,
              f"got={got} elapsed={elapsed:.2f}")
    finally:
        stop.set()
        srv.close()
        thread.join(timeout=2)
    head200 = b"HTTP/1.0 200 OK\r\nContent-Length: 12\r\n\r\n"
    srv, port, thread, stop = _trickle(
        [head200, b"xxxx", b"yyyy", b"zzzz"], 0.25)
    try:
        t0 = time.monotonic()
        got = local_body.server_health("127.0.0.1", port, timeout=1.5)
        elapsed = time.monotonic() - t0
        check("F18 a 200 returns ready without reading a slow body",
              got == "ready" and elapsed < 0.4,
              f"got={got} elapsed={elapsed:.2f}")
    finally:
        stop.set()
        srv.close()
        thread.join(timeout=2)


def case_late_loading_answer() -> None:
    """A transport that hands back a complete loading body after the deadline
    must not refuse the turn. The clock is still inside the budget until that
    last receive returns."""
    print("F — a loading answer that arrives after the deadline")
    from unittest import mock

    body = json.dumps(
        {"error": {"code": 503, "message": "Loading model",
                   "type": "unavailable_error"}}).encode()
    payload = (b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: "
               + str(len(body)).encode() + b"\r\n\r\n" + body)
    clock = {"t": 1000.0}

    class _Sock:
        def settimeout(self, _t):
            pass

        def sendall(self, _data):
            pass

        def recv(self, n):
            chunk = payload[:n]
            rest = payload[n:]
            if not rest:
                clock["t"] = 1001.6
            return chunk

        def close(self):
            pass

    def _connect(*_a, **_k):
        return _Sock()

    with mock.patch.object(local_body.time, "monotonic", lambda: clock["t"]), \
            mock.patch.object(local_body.socket, "create_connection", _connect):
        got = local_body.server_health("127.0.0.1", 9, timeout=1.5)
    check("F19 a complete loading answer delivered after the deadline "
          "is cannot tell, so the turn goes on",
          got == "unknown", f"got={got}")


def main() -> int:
    print("probe_local_body_units — is a local model server provably down")
    case_roster()
    case_not_serving()
    case_cannot_tell()
    case_provider()
    case_look()
    case_loading()
    case_health_deadline()
    case_late_loading_answer()
    print("PASS  0 failed" if not _fails else f"FAIL  {_fails} failed")
    return 0 if not _fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
