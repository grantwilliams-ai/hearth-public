"""Canonical, conversation-scoped Letta history helpers.

The caller resolves private agent/conversation IDs. This module keeps the
pagination recipe in one place: ascending visible messages, de-duplicated by
message ID, with no fixed server-side tail mistaken for a complete record.

Two readers, and the difference matters. `list_visible_messages` is the
complete record — history views, export, restore proof. `recent_visible_tail`
is a bounded newest-end look for a caller that only needs to resolve rows it
already knows are the newest ones; it is one request and is NEVER a complete
record.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any


VISIBLE_TYPES = ("user_message", "assistant_message")

# The Hearth's notes to a being (gap, almanac, context weather, doorbell, a
# shared picture) are stored as user rows opening with this tag, the same
# literal as letta_dispatcher.HEARTH_NOTE_TAG. They are the house speaking,
# never the Steward, so no visible-history view shows them — as when they were
# system rows, which VISIBLE_TYPES never included.
HEARTH_NOTE_TAG = "[Hearth context]"


def _conversation_kwargs(agent_id: str, *, mode: str,
                         conversation_id: str | None) -> dict:
    """Resolve one conversation target into list kwargs, or refuse."""
    kwargs: dict = {
        "agent_id": agent_id,
        "include_return_message_types": list(VISIBLE_TYPES),
    }
    if mode == "implicit":
        kwargs["conversation_id"] = "default"
    elif mode == "profile" and conversation_id:
        kwargs["conversation_id"] = conversation_id
    else:
        raise ValueError("invalid or unresolved conversation target")
    return kwargs


def _dedupe_visible(rows) -> list[Any]:
    """Visible rows only, first occurrence of each ID, order preserved."""
    out: list[Any] = []
    seen: set[str] = set()
    for row in rows:
        if getattr(row, "message_type", None) not in VISIBLE_TYPES:
            continue
        if is_hearth_note(row):
            continue
        mid = getattr(row, "id", None)
        if mid is not None:
            if mid in seen:
                continue
            seen.add(mid)
        out.append(row)
    return out


def list_visible_messages(client, agent_id: str, *, mode: str,
                          conversation_id: str | None = None) -> list[Any]:
    """Return one complete conversation oldest-first, with duplicate IDs removed."""
    kwargs = _conversation_kwargs(agent_id, mode=mode,
                                  conversation_id=conversation_id)
    rows = list(client.conversations.messages.list(order="asc", **kwargs))
    return _dedupe_visible(rows)


def recent_visible_tail(client, agent_id: str, *, mode: str,
                        conversation_id: str | None = None,
                        raw_limit: int) -> list[Any]:
    """The newest `raw_limit` RAW rows of one conversation, visible only,
    oldest-first, in exactly ONE request.

    Probed on the installed Letta 0.16.8 (pagination probe, 2026-09-06):

    * `order="desc"` with a `limit` selects the newest K rows and returns them
      ASCENDING inside the page — no reversal here, and none wanted.
    * `limit` counts RAW rows and `include_return_message_types` is applied
      AFTERWARDS, so the returned list can be shorter than `raw_limit` and the
      budget must cover the reasoning / tool_call / tool_return rows a turn
      writes.
    * The page must not be iterated. In desc the SDK auto-pages by
      `after=<last item>`, which is the NEWEST row, so page two is always
      empty: iterating costs a wasted request and silently looks complete.
      `.items` is the one page that was actually fetched.

    This is a bounded look at the newest end, never a complete record. A
    caller that needs the whole conversation calls `list_visible_messages`.
    """
    kwargs = _conversation_kwargs(agent_id, mode=mode,
                                  conversation_id=conversation_id)
    page = client.conversations.messages.list(order="desc", limit=raw_limit,
                                              **kwargs)
    return _dedupe_visible(page.items)


def is_hearth_note(row: Any) -> bool:
    """A stored Hearth note: a user row that opens with HEARTH_NOTE_TAG."""
    return (getattr(row, "message_type", None) == "user_message"
            and message_text(row).startswith(HEARTH_NOTE_TAG))


def message_text(message: Any) -> str:
    """Flatten a Letta visible-message content value without changing its text."""
    content = getattr(message, "content", None) or ""
    if not isinstance(content, list):
        return content
    parts: list[str] = []
    for part in content:
        text = getattr(part, "text", None)
        if text:
            parts.append(text)
    return "".join(parts)


# A compaction summary is stored by Letta 0.16.8 as a user_message — never a
# summary_message (HEARTH_STATE §7) — so its type cannot tell it from the
# Steward's own words. Its content can: Letta wraps the summary as a
# system-alert JSON object (it carries `compaction_stats`, the marker the
# live compaction probe reads), opening with the two sentences below, and the
# Hearth's summary prompt (docs/COMPACTION_PROMPT_KIT_v0.md) opens the summary
# itself with a MEMORY RECORD header.
SUMMARY_ROLE = "summary"
_SUMMARY_OPENERS = (
    "### MEMORY RECORD",
    "Note: prior messages have been hidden from view",
)


def compaction_summary_text(row: Any) -> str | None:
    """The readable text of a stored compaction summary, or None when the row
    is anything else. A history view shows such a row as a memory record
    written at compaction — never as something the Steward said (O2-01)."""
    if getattr(row, "message_type", None) != "user_message":
        return None
    text = message_text(row)
    if not isinstance(text, str):
        return None
    lead = text.lstrip()
    if lead.startswith(_SUMMARY_OPENERS):
        return text
    if not lead.startswith("{"):
        return None
    try:
        data = json.loads(lead)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("type") != "system_alert" and "compaction_stats" not in data:
        return None
    inner = data.get("message")
    # Only the wrapper's own message is shown; its counts and stamps are not.
    return inner if isinstance(inner, str) else ""


# Which model answered a reply. Letta 0.16.8 records it on the reply's step
# (`model_handle` on the wire, `api_model_handle` in the SDK, e.g.
# "anthropic/claude-haiku-4-5"); proven live on a throwaway 2026-10-22, two
# turns either side of a model switch, each reply naming its own model. The
# global step-list route is broken on 0.16.8 (it hands its sort order on as a
# bool and answers 400), so each step is read by id, without retries. The name
# is optional, so a slow Letta must not hold up a history page, an export or
# an exit: at most STEP_READ_WORKERS reads run at once in the whole process, a
# read is admitted only while a slot frees up inside the caller's budget, and
# each runs on a daemon thread, so one left running past its budget holds
# nothing but its slot. A step never changes, so a handle once read is kept
# (oldest dropped first past the cap), even if it arrives late; a failed read
# is not, and is tried again next time. A reply with no step (history brought
# in by a move-in) has no model to name.
_STEP_MODELS: dict[str, str | None] = {}
_STEP_MODELS_MAX = 50_000
_STEP_MODELS_LOCK = threading.Lock()
STEP_READ_WORKERS = 8
_STEP_SLOTS = threading.BoundedSemaphore(STEP_READ_WORKERS)
STEP_READ_TIMEOUT_S = 5.0
STEP_BUDGET_S = 8.0
_UNREAD = object()


def reply_step_id(row: Any) -> str | None:
    """The step that wrote this reply, or None for any other row."""
    if getattr(row, "message_type", None) != "assistant_message":
        return None
    sid = getattr(row, "step_id", None)
    return sid if isinstance(sid, str) and sid else None


def _remember(sid: str, handle: str | None) -> None:
    with _STEP_MODELS_LOCK:
        if sid in _STEP_MODELS:
            return
        while len(_STEP_MODELS) >= _STEP_MODELS_MAX:
            del _STEP_MODELS[next(iter(_STEP_MODELS))]
        _STEP_MODELS[sid] = handle


def step_models(client, step_ids, *,
                budget_s: float = STEP_BUDGET_S) -> dict[str, str | None]:
    """Step id -> the model handle Letta recorded for it. A step not read
    within the budget, or that could not be read, is left out. Synchronous;
    returns by the budget whatever the reads are doing."""
    deadline = time.monotonic() + budget_s
    wanted = {s for s in step_ids if isinstance(s, str) and s}
    out: dict[str, str | None] = {}
    with _STEP_MODELS_LOCK:
        for s in wanted:
            handle = _STEP_MODELS.get(s, _UNREAD)
            if handle is not _UNREAD:
                out[s] = handle
    missing = sorted(wanted - out.keys())
    if not missing:
        return out
    reader = client.with_options(max_retries=0, timeout=STEP_READ_TIMEOUT_S) \
        if hasattr(client, "with_options") else client
    results: queue.SimpleQueue = queue.SimpleQueue()

    def read(sid: str) -> None:
        try:
            handle = getattr(reader.steps.retrieve(sid), "api_model_handle", None)
            handle = handle if isinstance(handle, str) and handle else None
            _remember(sid, handle)
            results.put((sid, True, handle))
        except Exception:
            results.put((sid, False, None))
        finally:
            _STEP_SLOTS.release()

    def take(sid: str, ok: bool, handle: str | None) -> None:
        if ok:
            out[sid] = handle

    started = 0
    for sid in missing:
        left = deadline - time.monotonic()
        if left <= 0 or not _STEP_SLOTS.acquire(timeout=left):
            break
        try:
            threading.Thread(target=read, args=(sid,), daemon=True,
                             name="step-model").start()
        except RuntimeError:
            _STEP_SLOTS.release()
            break
        started += 1
    for _ in range(started):
        left = deadline - time.monotonic()
        try:
            got = results.get(timeout=left) if left > 0 else results.get_nowait()
        except queue.Empty:
            break
        take(*got)
    return out
