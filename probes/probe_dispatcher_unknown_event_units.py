#!/usr/bin/env python3
"""PRIV-003 — Offline unit proof that the dispatcher never leaks unknown events.

Drives letta_dispatcher.stream_message with a FAKE in-process Letta client (no
network, no real Letta). The fake client's .agents.messages.create(...) returns a
context-manager/iterable yielding fake event objects. Proves:

  * an event whose message_type is NOT in KNOWN_EVENT_TYPES is yielded with
    event_type="unknown" and content=None (redacted) — never str(event);
  * a sensitive-looking payload on that event does NOT appear anywhere in the
    yielded dict (the leak vector the old str(event) path would have exposed);
  * a known event (assistant_message) still yields its content normally, proving
    the change is narrow.

HR-009 extension — the same posture on KNOWN sensitive types:

  * reasoning_message, hidden_reasoning_message, tool_return_message,
    summary_message, and system_message events carrying a sensitive payload
    are yielded with content=None (typed metadata only: event_type +
    message_id survive) — the payload appears NOWHERE in the yielded dict;
  * tool_call_message still yields the tool NAME (the one cue consumer),
    never args;
  * stop_reason keeps its reason string; assistant content is untouched.

Bland synthetic events only. THROWAWAY unit probe; offline-safe.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import letta_dispatcher as D  # noqa: E402

PASS: list[str] = []
FAILS: list[str] = []


def ok(label, cond, detail=""):
    (PASS if cond else FAILS).append(label)
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


# A distinctive marker that must NEVER survive into a yielded unknown dict.
SECRET = "SECRET_LEAK_MARKER_a1b2c3"


class FakeEvent:
    """Minimal stand-in for a Letta streaming event. __repr__/__str__ embed every
    attribute, mirroring how a real pydantic event stringifies — so str(event) on
    the unknown event WOULD expose SECRET (the behavior being removed)."""

    def __init__(self, message_type, **attrs):
        self.message_type = message_type
        for k, v in attrs.items():
            setattr(self, k, v)

    def __repr__(self):
        body = ", ".join(f"{k}={v!r}" for k, v in sorted(vars(self).items()))
        return f"FakeEvent({body})"

    __str__ = __repr__


class FakeStream:
    """Context manager whose __enter__ returns an iterator over the events,
    matching `with client...create(...) as stream: for event in stream:`."""

    def __init__(self, events):
        self._events = events

    def __enter__(self):
        return iter(self._events)

    def __exit__(self, *exc):
        return False


class FakeMessages:
    def __init__(self, events):
        self._events = events
        self.create_kwargs = None

    def create(self, **kwargs):
        self.create_kwargs = kwargs
        return FakeStream(self._events)


class FakeAgents:
    def __init__(self, events):
        self.messages = FakeMessages(events)


class FakeClient:
    """Only the agents.messages.create path is exercised (conversation_id=None)."""

    def __init__(self, events):
        self.agents = FakeAgents(events)


async def drain(events):
    client = FakeClient(events)
    out = []
    async for ev in D.stream_message(client, "agent-test", "hi"):
        out.append(ev)
    return out


def main() -> int:
    known = FakeEvent("assistant_message", id="msg-a1", content="Hello from the being.")
    unknown = FakeEvent(
        "brand_new_secret_event",                       # NOT in KNOWN_EVENT_TYPES
        id="msg-u1",                                    # benign id (legit message_id passthrough)
        tool_return=f"tool output {SECRET}",            # sensitive payload #1
        internal_agent_ref=f"agent-{SECRET}",           # sensitive payload #2 (raw id-like)
        reasoning=f"hidden chain of thought {SECRET}",  # sensitive payload #3
    )
    stop = FakeEvent("stop_reason", id="msg-s1", stop_reason="end_turn")

    # Sanity: the chosen message_type really is unknown, and the fake unknown
    # event DOES stringify to include the secret — so the old str(event) path
    # would truly have leaked it. Keeps the redaction assertions meaningful.
    ok("the fake event's type is genuinely unknown to the dispatcher",
       "brand_new_secret_event" not in D.KNOWN_EVENT_TYPES)
    ok("fake unknown event stringifies WITH the secret (models the leak vector)",
       SECRET in str(unknown))

    yielded = asyncio.run(drain([known, unknown, stop]))

    by_type: dict[str, list[dict]] = {}
    for d in yielded:
        by_type.setdefault(d["event_type"], []).append(d)

    # --- unknown event: redacted ---
    unk = by_type.get("unknown", [])
    ok("exactly one 'unknown' event yielded", len(unk) == 1, f"got {len(unk)}")
    u = unk[0] if unk else {}
    ok("unknown event content is None (redacted, not str(event))",
       u.get("content", "MISSING") is None, repr(u.get("content", "MISSING")))
    ok("unknown event keeps message_id passthrough (benign id only)",
       u.get("message_id") == "msg-u1", repr(u.get("message_id")))
    ok("unknown event is not marked complete", u.get("is_complete") is False)
    # The secret must not appear ANYWHERE in the yielded unknown dict.
    ok("secret absent from the serialized unknown dict",
       SECRET not in json.dumps(u), "json.dumps(unknown) carries no payload")
    ok("secret absent from every value of the unknown dict",
       all(SECRET not in str(v) for v in u.values()),
       repr({k: u.get(k) for k in u}))

    # --- known event still works (proves the change is narrow) ---
    am = by_type.get("assistant_message", [])
    ok("assistant_message still yielded with its full content",
       len(am) == 1 and am[0].get("content") == "Hello from the being.",
       repr(am[0].get("content") if am else None))
    ok("assistant_message delta is the content on first arrival",
       bool(am) and am[0].get("delta") == "Hello from the being.")

    # --- HR-009: KNOWN sensitive types are typed metadata, content=None ---
    sensitive = [
        FakeEvent("reasoning_message", id="msg-r1",
                  content=f"private chain of thought {SECRET}"),
        FakeEvent("hidden_reasoning_message", id="msg-hr1",
                  content=f"redacted reasoning {SECRET}"),
        FakeEvent("tool_return_message", id="msg-tr1",
                  tool_return=f"raw tool output {SECRET}",
                  content=f"raw tool output {SECRET}"),
        FakeEvent("summary_message", id="msg-sm1",
                  content=f"compaction summary {SECRET}"),
        FakeEvent("system_message", id="msg-sy1",
                  content=f"system note {SECRET}"),
    ]
    tool_call = FakeEvent(
        "tool_call_message", id="msg-tc1",
        tool_call=FakeEvent("", name="journal_write",
                            arguments=f'{{"text": "{SECRET}"}}'))
    known2 = FakeEvent("assistant_message", id="msg-a2", content="Still here.")
    stop2 = FakeEvent("stop_reason", id="msg-s2", stop_reason="end_turn")

    yielded2 = asyncio.run(drain(sensitive + [tool_call, known2, stop2]))
    by_type2: dict[str, list[dict]] = {}
    for d in yielded2:
        by_type2.setdefault(d["event_type"], []).append(d)

    for ev in sensitive:
        rows = by_type2.get(ev.message_type, [])
        ok(f"HR-009 {ev.message_type} yielded as typed metadata (content=None)",
           len(rows) == 1 and rows[0].get("content") is None,
           repr(rows[0].get("content")) if rows else "MISSING")
        ok(f"HR-009 {ev.message_type} keeps its message_id",
           bool(rows) and rows[0].get("message_id") == ev.id)
        ok(f"HR-009 secret absent from the whole {ev.message_type} dict",
           bool(rows) and SECRET not in json.dumps(rows[0]))
    tc_rows = by_type2.get("tool_call_message", [])
    ok("HR-009 tool_call_message keeps the tool NAME (the cue consumer)",
       len(tc_rows) == 1 and tc_rows[0].get("content") == "journal_write",
       repr(tc_rows[0].get("content")) if tc_rows else "MISSING")
    ok("HR-009 tool-call ARGUMENTS never cross (secret absent)",
       bool(tc_rows) and SECRET not in json.dumps(tc_rows[0]))
    ok("HR-009 stop_reason keeps its reason string",
       by_type2.get("stop_reason", [{}])[0].get("content") == "end_turn")
    ok("HR-009 assistant content untouched by the redaction",
       by_type2.get("assistant_message", [{}])[0].get("content")
       == "Still here.")
    ok("HR-009 the secret appears NOWHERE in the full yielded stream",
       all(SECRET not in json.dumps(d) for d in yielded2))

    print("\n" + "=" * 60)
    print(f"PRIV-003 RESULT: {len(PASS)} PASS, {len(FAILS)} FAIL")
    for f in FAILS:
        print("   FAILED:", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
