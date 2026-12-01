#!/usr/bin/env python3
"""Is a being's LOCAL model server provably not running right now?

The Hearth starts and stops no model: the Helm does. A turn sent to a being
whose llama.cpp server is not up used to be taken anyway — the Steward's
message went into the being's history, Letta reported that the model did not
answer, and the Steward read a failure that could be the model or the being.
This module answers one narrow question from what the house already knows, so
a door can refuse BEFORE a turn is taken and say which model to start:

    not_serving(handle) -> True  only when `handle` is a roster llama.cpp body
                                 (`openai-proxy/<alias>`) and every place its
                                 server or its warm proxy could be listening
                                 answered "connection refused".

Everything else is False — "cannot tell" is never "down":
  - an API model, an Ollama model (Ollama loads a model on demand, so there is
    no "not running" to see), an alias the roster does not name;
  - a look that timed out or failed any other way (an address this host does
    not have, a firewall): only a REFUSED connection counts;
  - a roster table that cannot be read;
  - a machine that does not have the docker bridge address at all (another
    host's layout): a "refused" there would not be this machine's own answer;
  - something listening on the port over IPv6 loopback only.

A second question guards the first. The look is at THIS machine's roster
ports; the model Letta would actually call is wherever Letta's provider for
that body points. The registrar only ever writes
`http://host.docker.internal:<server port or proxy port>/v1`, but a provider
re-pointed by hand — at another machine, at another port — would be serving
while every local roster port refuses. So a caller confirms with

    provider_points_here(handle, rows) -> True only when Letta's own provider
                                 row for that body (`llamacpp-<key>`) is
                                 recorded at one of those two addresses.

and treats anything else (no row, another address, a list it could not read)
as "cannot tell".

What is looked at: the alias's server port from the roster table in
`ops/register_llamacpp_providers.py` (read as text — that file is never
imported or run here) and the warm proxy's port beside it (server + 10000),
on the loopback address and on the docker bridge address the proxy binds
(`ops/warm_proxy.py` DEFAULT_HOST). A refused connect on a local address
returns at once; the first look that is not refused ends the check, so a turn
on a model that IS up pays one local connect. Nothing is sent on that socket,
no model is called, started or stopped.

A second, narrower question is for a server that is up but still loading
weights. llama.cpp answers its port while loading, so the connect above says
"up" and the turn used to be taken and fail. `still_loading` asks that
server's own GET /health once (the server port, not the warm proxy — the
proxy does not pass /health through), with a short timeout. Only HTTP 503
whose error message is exactly "Loading model" counts. A timeout, any other
status, any other body, or an unreadable answer is "cannot tell" and the
turn goes on. A model that is serving pays that one local GET and is never
refused.

Stdlib only. Never raises.
"""
from __future__ import annotations

import ast
import errno
import json
import socket
import time
from pathlib import Path

LLAMACPP_PREFIX = "openai-proxy/"
PROXY_OFFSET = 10000                       # register_llamacpp_providers.PROXY_OFFSET
BRIDGE = "172.17.0.1"                      # the docker bridge: where Letta's container reaches this host
HOSTS = (BRIDGE, "127.0.0.1")              # the bridge (the proxy's bind), loopback
V6_LOOPBACK = "::1"                        # asked last; only "up" there means anything
PROVIDER_HOST = "host.docker.internal"     # register_llamacpp_providers.base_url_for
PROVIDER_PREFIX = "llamacpp-"              # register_llamacpp_providers.provider_name
CONNECT_TIMEOUT_S = 0.25
HEALTH_TIMEOUT_S = 1.5                    # one GET /health; a ready server answers at once
_LOADING_MESSAGE = "Loading model"        # llama.cpp's 503 body while weights load

_ROSTER_FILE = (Path(__file__).resolve().parent.parent
                / "ops" / "register_llamacpp_providers.py")
_cache: dict = {"stamp": None, "table": {}}


def roster_ports(path: Path | None = None) -> dict[str, int]:
    """alias -> server port, from the roster table's literal. {} when the file
    or the table cannot be read. Cached by the file's size and mtime."""
    return {alias: port for alias, (_key, port) in roster_table(path).items()}


def roster_table(path: Path | None = None) -> dict[str, tuple[str, int]]:
    """alias -> (roster key, server port). The key names Letta's provider for
    that body (`llamacpp-<key>`). {} when the file or table cannot be read."""
    path = path or _ROSTER_FILE
    try:
        st = path.stat()
        stamp = (str(path), st.st_size, st.st_mtime_ns)
        if _cache["stamp"] == stamp:
            return dict(_cache["table"])
        ports: dict[str, tuple[str, int]] = {}
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            target = (node.target if isinstance(node, ast.AnnAssign)
                      else node.targets[0] if isinstance(node, ast.Assign)
                      and len(node.targets) == 1 else None)
            if not (isinstance(target, ast.Name) and target.id == "ROSTER"
                    and node.value is not None):
                continue
            table = ast.literal_eval(node.value)
            for key, entry in table.items() if isinstance(table, dict) else ():
                if (isinstance(key, str) and key
                        and isinstance(entry, tuple) and len(entry) == 2
                        and isinstance(entry[0], str)
                        and isinstance(entry[1], int)
                        and not isinstance(entry[1], bool)
                        and 0 < entry[1] < 65536 - PROXY_OFFSET):
                    ports[entry[0]] = (key, entry[1])
        _cache["stamp"], _cache["table"] = stamp, dict(ports)
        return ports
    except Exception:  # noqa: BLE001 — unreadable table: nothing is known
        return {}


def look(host: str, port: int) -> str:
    """One connect, nothing sent: "up", "refused", or "unknown"."""
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S):
            return "up"
    except ConnectionRefusedError:
        return "refused"
    except Exception:  # noqa: BLE001 — a timeout, no route, anything else
        return "unknown"


def is_local(host: str) -> bool:
    """Does THIS machine have the IPv4 address `host`? (A socket can be bound
    to an address only if the machine has it; nothing listens, nothing is
    sent.) Without it a connect to that address leaves the machine, and a
    "refused" would be somebody else's answer."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host, 0))
        return True
    except Exception:  # noqa: BLE001
        return False


def alias_of(handle) -> str | None:
    """The llama.cpp alias a handle carries, or None for any other handle."""
    if isinstance(handle, str) and handle.startswith(LLAMACPP_PREFIX):
        return handle[len(LLAMACPP_PREFIX):] or None
    return None


def not_serving(handle, *, ports: dict | None = None, look_fn=None,
                local_fn=None) -> bool:
    """True only when `handle`'s llama.cpp server is PROVABLY not running on
    this machine (module docstring). `ports`, `look_fn` and `local_fn` are
    test seams."""
    try:
        alias = alias_of(handle)
        if alias is None:
            return False
        port = (roster_ports() if ports is None else ports).get(alias)
        if not port:
            return False
        ask = look_fn or look
        for host in HOSTS:
            for p in (port + PROXY_OFFSET, port):
                if ask(host, p) != "refused":
                    return False
        # Everything refused. Two reasons that still is not proof, asked only
        # now so a model that is up keeps paying one connect:
        if not (local_fn or is_local)(BRIDGE):
            return False       # not this machine's layout: cannot tell
        for p in (port + PROXY_OFFSET, port):
            if ask(V6_LOOPBACK, p) == "up":
                return False   # it listens, over IPv6 only: cannot tell
        return True
    except Exception:  # noqa: BLE001
        return False


def _is_loading_body(raw: bytes) -> bool:
    """True only for llama.cpp's own loading error. Anything else is not."""
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001 — unreadable, not JSON, not text
        return False
    err = parsed.get("error") if isinstance(parsed, dict) else None
    msg = err.get("message") if isinstance(err, dict) else None
    return msg == _LOADING_MESSAGE


def _deadline_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _status_and_length(head: bytes) -> tuple[int | None, int | None]:
    lines = head.split(b"\r\n")
    status = None
    if lines:
        parts = lines[0].split()
        if len(parts) >= 2 and parts[1].isdigit():
            status = int(parts[1])
    length = None
    for line in lines[1:]:
        if line.lower().startswith(b"content-length:"):
            try:
                length = int(line.split(b":", 1)[1].strip())
            except ValueError:
                length = None
    return status, length


def server_health(host: str, port: int, timeout: float = HEALTH_TIMEOUT_S) -> str:
    """One GET /health on the server port. Never raises.

    One monotonic deadline covers the connect, the headers and a bounded
    body read. A 200, or any status other than 503, returns at once without
    reading the body. "loading" only for HTTP 503 whose error message is
    exactly "Loading model" and whose body arrived before the deadline.
    "ready" for 200. "refused" for a refused connect. An expired deadline,
    a timeout, any other status, any other body, or an unreadable answer
    is "unknown" — the turn goes on."""
    deadline = time.monotonic() + float(timeout)
    sock = None
    try:
        sock = socket.create_connection((host, int(port)),
                                        timeout=_deadline_left(deadline))
        sock.settimeout(_deadline_left(deadline))
        host_b = str(host).encode("ascii", "replace")
        sock.sendall(b"GET /health HTTP/1.0\r\nHost: " + host_b
                     + b"\r\nConnection: close\r\n\r\n")
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 8192:
            sock.settimeout(_deadline_left(deadline))
            chunk = sock.recv(min(256, 8192 - len(buf)))
            if not chunk:
                break
            buf += chunk
        if b"\r\n\r\n" not in buf:
            return "unknown"
        head, rest = buf.split(b"\r\n\r\n", 1)
        status, length = _status_and_length(head)
        if status == 200:
            return "ready"
        if status != 503:
            return "unknown"
        need = 4096 if length is None else min(max(length, 0), 4096)
        body = rest
        while len(body) < need:
            sock.settimeout(_deadline_left(deadline))
            chunk = sock.recv(min(256, need - len(body)))
            if not chunk:
                break
            body += chunk
        if length is not None and len(body) < min(length, 4096):
            return "unknown"
        # The last receive can return after the deadline (the socket wait
        # ended late). A loading answer that missed it is not a refusal.
        if time.monotonic() >= deadline:
            return "unknown"
        if _is_loading_body(body[:4096]):
            return "loading"
        return "unknown"
    except ConnectionRefusedError:
        return "refused"
    except TimeoutError:
        return "unknown"
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.ECONNREFUSED:
            return "refused"
        return "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass


def still_loading(handle, *, ports: dict | None = None, health_fn=None) -> bool:
    """True only when `handle`'s llama.cpp SERVER port answers that it is
    still loading. The warm proxy is not asked: it does not pass /health
    through. A refused connect on the bridge is not an answer, so loopback
    is asked once. A timeout, any other answer, or a second look is
    "cannot tell" — False, and the turn goes on. A model that is serving
    pays one local GET and is never refused. Never raises. `ports` and
    `health_fn` are test seams; `health_fn(host, port)` returns the same
    words as `server_health`."""
    try:
        alias = alias_of(handle)
        if alias is None:
            return False
        port = (roster_ports() if ports is None else ports).get(alias)
        if not port:
            return False
        ask = health_fn or server_health
        for host in (BRIDGE, "127.0.0.1"):
            answer = ask(host, port)
            if answer == "loading":
                return True
            if answer == "ready":
                return False
            if answer == "refused":
                continue
            return False
        return False
    except Exception:  # noqa: BLE001
        return False


def provider_points_here(handle, rows, *, table: dict | None = None) -> bool:
    """True only when `rows` — Letta's provider list, as dicts — holds the
    provider for `handle`'s roster body (`llamacpp-<key>`) recorded at this
    machine's own address for it: `http://host.docker.internal:<port>/v1`
    with the server port or the warm proxy's. Anything else is False: not a
    roster llama.cpp handle, no such row, a row at another host or port, two
    rows of that name that disagree, rows that are not a list. Never raises."""
    try:
        alias = alias_of(handle)
        entry = (roster_table() if table is None else table).get(alias)
        if alias is None or not entry or not isinstance(rows, (list, tuple)):
            return False
        key, port = entry
        here = {f"http://{PROVIDER_HOST}:{p}/v1" for p in (port, port + PROXY_OFFSET)}
        urls = [row.get("base_url") for row in rows
                if isinstance(row, dict) and row.get("name") == PROVIDER_PREFIX + key]
        return bool(urls) and all(
            isinstance(u, str) and u.rstrip("/") in here for u in urls)
    except Exception:  # noqa: BLE001
        return False
