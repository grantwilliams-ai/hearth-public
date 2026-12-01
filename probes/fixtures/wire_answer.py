"""Turn an already-built fake answer into the streamed body the door reads."""
from __future__ import annotations

import json


def turn_post(req) -> bool:
    return (getattr(req, "method", "") == "POST"
            and str(getattr(req, "url", "")).rstrip("/").endswith("/messages"))


def wire_answer(raw):
    payload = None
    if callable(getattr(raw, "json", None)):
        try:
            payload = raw.json()
        except Exception:
            payload = None
    content = getattr(raw, "content", None)
    body = None
    if isinstance(content, (bytes, bytearray)) and content:
        try:
            parsed = json.loads(content)
        except Exception:
            parsed = None
        if payload is None or parsed == payload:
            body = bytes(content)
    if body is None and payload is not None:
        body = json.dumps(payload).encode()
    if body is None:
        body = b""
    status = getattr(raw, "status_code", 200)
    hdrs = getattr(raw, "headers", None) or {"content-type": "application/json"}

    class _Wire:
        status_code = status
        headers = hdrs

        async def aiter_raw(_self):
            if body:
                yield body

        async def aclose(_self):
            return None

    return _Wire()


async def send_plain(client, req):
    method = getattr(req, "method", "GET")
    url = getattr(req, "url", "")
    headers = getattr(req, "headers", None)
    content = getattr(req, "content", None)
    if method == "GET":
        raw = await client.get(url, headers=headers)
    else:
        raw = await client.request(method, url, content=content, headers=headers)
    return wire_answer(raw)
