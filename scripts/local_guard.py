"""local_guard.py — refuse what a web page on another site asks of this loopback app.

Security audit 2026-10-29, fix 2. The same file is copied, unchanged, next to each local app
(Helm v2, Helm v3, the Hearth, Hermesline); compare them with sha256sum. The rules follow
Hearthline's CrossSiteGuard (2026-10-16) and add the Host check Hearthline gets from Starlette:

* Host: the name the request was sent to must be this machine's own (localhost, 127.0.0.1, ::1)
  or one the app adds (Hermesline: its Tailscale *.ts.net name). Any other name means a page used
  its own domain to reach this port (DNS rebinding): refused with 400 before any route runs.
* Writes (every method except GET, HEAD and OPTIONS): the page the browser names in Origin (or,
  without Origin, in Referer) must be this app's own page — the same host and port as the Host
  header — or one of the app's extra origins. Any other page, "null" or a malformed address
  included, is refused with 403 and nothing is done. The scheme is not compared: Tailscale Serve
  takes the phone's https and hands it to the app as http under the same Host. X-Forwarded-Host
  is not trusted (Serve keeps the real Host; review 2026-10-29).
* Neither Origin nor Referer: browsers name the page on a cross-site write, so the caller is
  taken not to be a web page (curl, a script on this desktop, another local service, the tests). It is let
  through as before, unless a browser's own Sec-Fetch-Site says another site sent it.

Reads (GET) are not asked about Origin: they change nothing here, and the browser still keeps
the answer from another site's page because these apps send no permissive CORS header.
Plain Python, no dependencies: `refusal()` serves http.server (Helm v3); `LocalGuard` is the
ASGI wrapper for the FastAPI apps.
"""
from __future__ import annotations

import json
import logging
from urllib.parse import urlparse

log = logging.getLogger("local_guard")

OWN_HOSTS = ("localhost", "127.0.0.1", "::1")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
HOST_WORDS = "This address is not one of this app's own, so the request was refused."
CROSS_SITE_WORDS = ("This request came from a page that is not this app's own, "
                    "so it was refused. Nothing was done.")


def _hostname(host: str) -> str:
    """The bare name in a Host header: no port, no IPv6 brackets, lower case."""
    host = (host or "").strip().lower()
    if host.startswith("["):
        return host[1:host.find("]")] if "]" in host else host[1:]
    return host.rsplit(":", 1)[0].rstrip(".") if host.count(":") == 1 else host.rstrip(".")


def _host_allowed(name: str, extra_hosts) -> bool:
    for allowed in (*OWN_HOSTS, *extra_hosts):
        allowed = allowed.lower()
        if allowed.startswith("*."):
            if name.endswith(allowed[1:]) and len(name) > len(allowed) - 1:
                return True
        elif name == allowed:
            return True
    return False


def _page_of(value: str) -> str:
    """The page an Origin or Referer names, as "scheme://host[:port]" in lower case;
    "" when it names none ("null", empty, or not an http(s) address)."""
    try:
        u = urlparse((value or "").strip())
        if u.scheme not in ("http", "https") or not u.hostname:
            return ""
        u.port  # raises ValueError on a malformed port
    except ValueError:
        return ""
    return f"{u.scheme}://{u.netloc}".lower()


def _page_netloc(page: str) -> str:
    """host[:port] of a page from _page_of(), without its scheme's default port."""
    scheme, _, netloc = page.partition("://")
    default = ":443" if scheme == "https" else ":80"
    return netloc[: -len(default)] if netloc.endswith(default) else netloc


def _host_netloc(host: str) -> str:
    """host[:port] of a Host header, without a default port (its scheme is not known here)."""
    host = (host or "").strip().lower()
    for default in (":80", ":443"):
        if host.endswith(default):
            return host[: -len(default)]
    return host


def refusal(method: str, header, extra_hosts=(), extra_origins=()):
    """(status, words) when this request must be refused, else None.
    `header(name)` returns a header's value or None; names are asked in lower case."""
    host = header("host") or ""
    if host and not _host_allowed(_hostname(host), extra_hosts):
        return 400, HOST_WORDS, f"host={_hostname(host)}"
    if (method or "").upper() in SAFE_METHODS:
        return None
    sent, named = (header("origin") or "").strip(), "origin"
    if not sent:
        sent, named = (header("referer") or "").strip(), "referer"
    if not sent:
        site = (header("sec-fetch-site") or "").strip().lower()
        if site in ("cross-site", "same-site"):
            return 403, CROSS_SITE_WORDS, f"no origin, sec-fetch-site={site}"
        return None
    page = _page_of(sent)
    if not page:
        return 403, CROSS_SITE_WORDS, f"{named} names no page"
    if page in {o.rstrip("/").lower() for o in extra_origins}:
        return None
    netloc = _page_netloc(page)
    if host and _host_netloc(host) == netloc:
        return None
    return 403, CROSS_SITE_WORDS, f"{named} host={netloc}"


class LocalGuard:
    """ASGI wrapper: asks refusal() before any route (or other middleware) sees the request.
    A request that is let through is passed on exactly as it came."""

    def __init__(self, app, extra_hosts=(), extra_origins=()):
        self.app = app
        self.extra_hosts = tuple(extra_hosts)
        self.extra_origins = tuple(extra_origins)

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = {}
            for k, v in scope.get("headers") or []:
                headers.setdefault(k.decode("latin-1").lower(), v.decode("latin-1"))
            method = scope.get("method", "GET") if scope["type"] == "http" else "WEBSOCKET"
            why = refusal(method, headers.get, self.extra_hosts, self.extra_origins)
            if why:
                status, words, detail = why
                # Method and reason only: a request path can carry a file or being name.
                log.warning("local_guard refused %s (%s)", method, detail)
                if scope["type"] == "websocket":
                    await receive()
                    await send({"type": "websocket.close", "code": 1008})
                    return
                body = json.dumps({"detail": words, "note": "local_guard_refused",
                                   "ok": False}).encode()
                await send({"type": "http.response.start", "status": status,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
