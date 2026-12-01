"""Frozen control-flow oracle from warm_proxy.py at hearth main 8da2461.

Only the original parsing, prepare and handler methods; transport/state methods
and atomic prompt persistence are exercised on a socket-free WarmProxy harness.
Do not update alongside the feature: this pins the off-path baseline.
"""
from __future__ import annotations
import hashlib
import json
import logging
import re
import time
from typing import Optional
from warm_proxy import persist_prompt

ANON_KEY = "anon"
_AGENT_ID_LINE = re.compile(r"^\s*-\s*AGENT_ID:\s*(\S+)\s*$", re.MULTILINE)
log = logging.getLogger("warm_proxy")

def being_key_for(agent_id: str) -> str:
    """The on-disk / in-log stand-in for an agent id: sha256[:16]. One way."""
    return hashlib.sha256(agent_id.encode("utf-8")).hexdigest()[:16]

def _message_text(content) -> str:
    """The text of an OpenAI message content: a string, or a list of parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                out.append(part["text"])
        return "\n".join(out)
    return ""

def being_key_from_body(body) -> str:
    """Derive the being key from a parsed chat-completions body: the AGENT_ID
    line of the first system message's <memory_metadata> block. "anon" when
    there is none — an anon turn is forwarded but never persisted."""
    try:
        for msg in body.get("messages") or []:
            if not isinstance(msg, dict) or msg.get("role") != "system":
                continue
            m = _AGENT_ID_LINE.search(_message_text(msg.get("content")))
            if m:
                return being_key_for(m.group(1))
            break
    except Exception:  # noqa: BLE001 — a malformed body is anon, not an error
        pass
    return ANON_KEY

def _tool_name(tool) -> str:
    if isinstance(tool, dict):
        fn = tool.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str):
            return fn["name"]
    return ""

def sort_tools(raw: bytes) -> tuple[bytes, Optional[dict]]:
    """(forward bytes, parsed body). The tool list is sorted by function name
    (stable). When the body is not JSON, has no tool list, or the list is
    already in order, the ORIGINAL bytes go out untouched."""
    try:
        body = json.loads(raw)
    except Exception:  # noqa: BLE001
        return raw, None
    if not isinstance(body, dict):
        return raw, None
    tools = body.get("tools")
    if not isinstance(tools, list):
        return raw, body
    ordered = sorted(tools, key=_tool_name)
    if ordered == tools:
        return raw, body
    body["tools"] = ordered
    # allow_nan=False: a body carrying NaN/Infinity (not JSON; Letta never sends
    # one) raises here and is forwarded untouched, like any body we cannot
    # re-serialise faithfully — never rewritten into something the target reads
    # differently from what the caller sent.
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"), body

def prepare_turn(self, raw: bytes) -> tuple[str, bytes]:
    """Sort tools, derive the key, remember + persist the prompt. Returns
    (key, bytes to forward). Never raises: on any trouble the original
    bytes go out and the key is anon."""
    try:
        forward, body = sort_tools(raw)
    except Exception as e:  # noqa: BLE001
        log.warning("tool sort skipped: %s", type(e).__name__)
        return ANON_KEY, raw
    key = being_key_from_body(body) if body is not None else ANON_KEY
    if key != ANON_KEY:
        with self._meta:
            self.last_prompts[key] = forward
            self.last_used[key] = time.time()
        try:
            persist_prompt(self.cfg.alias_dir, key, forward)
        except Exception as e:  # noqa: BLE001
            log.warning("persist key=%s failed=%s", key, type(e).__name__)
    return key, forward

def _chat(self, raw: bytes) -> None:
    p = self.proxy
    key, forward = p.prepare_turn(raw)
    p.enter_turn(key)
    try:
        t0 = time.monotonic()
        try:
            p.before_forward(key)
        except Exception as e:  # noqa: BLE001
            log.warning("restore step skipped key=%s error=%s", key, type(e).__name__)
        ok, status = self._forward(forward)
        log.info("turn key=%s status=%d ok=%s prompt_bytes=%d seconds=%.1f", key, status, ok, len(forward),
                 time.monotonic() - t0)
        try:
            p.after_forward(key, ok and status == 200)
        except Exception as e:  # noqa: BLE001
            log.warning("save step skipped key=%s error=%s", key, type(e).__name__)
    finally:
        p.leave_turn()
