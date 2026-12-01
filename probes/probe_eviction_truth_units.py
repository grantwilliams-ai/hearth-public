#!/usr/bin/env python3
"""Probe — the Hearth never tells a being its history left its context when it
did not (Stream N8, 2026-10-09). Hermetic: no live Letta, no network, no vault.

The defect this pins: "history beyond context" used to be decided by comparing
two LENGTHS — the in-context list (`message_ids`) against the number of items
`agents.messages.list` returns. Letta lists ONE stored reply as several typed
items under ONE id (its reasoning, its text, its tool call), so a being on any
thinking model read as evicted with nothing evicted: the Well-Being Center said
"compaction has happened", and past the fill gate the being itself was told the
earliest part of its conversation had moved out of its live window. A second
cause sat behind the first: the listing was agent-wide, and a Hands run or a
profile is a separate Letta conversation whose rows are never in `message_ids`.

Each part drives the real code:

  A  the truth table — a small Letta emulator (rules read from the Letta 0.16.8
     source: `limit` counts stored rows, every item carries its row's id,
     `conversation_id=default` is the agent's own thread) answered through the
     REAL installed letta_client over httpx.MockTransport, so the SDK's query
     string, paging and typed parsing are the production ones;
  B  the Well-Being Center read-back (`GET …/config`, `…/compaction/manual/plan`)
     over that same real client;
  C  the manual-compaction apply route's before/after counts;
  D  the converse path's context-weather block in server.py (the being-facing
     note, the Steward's mirror notice, the sidecar state file);
  E  where the sidecar lives, so teardown takes it;
  F  the restore proof's cross-check against /config.

Run:  .venv/bin/python probes/probe_eviction_truth_units.py
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE))
sys.path.append(str(HERE / "fixtures"))

import httpx  # noqa: E402
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import being_config  # noqa: E402
import manage_router  # noqa: E402
import probe_lifecycle  # noqa: E402
import restore_proof_capture  # noqa: E402
import letta_mock_upstream as lmu  # noqa: E402 — HermeticLetta + the synthetic key
import probe_conc001_inprocess_routes_lock_lease_units as conc  # noqa: E402
import test_converse_spine as spine  # noqa: E402 — imports server under the synthetic env

server = spine.server
NS = types.SimpleNamespace

AGENT = "agent-SYNTHETIC-EVICTION-TRUTH-0001"
HOME = "eviction-check-01"
SIDE_THREAD = "conv-SYNTHETIC-SIDE-THREAD-0001"
EVICTION_WORDS = "moved out of your live window"

_results: list[tuple[str, bool, str]] = []
_bodies: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


# ── A small Letta: stored rows in, listed items out ─────────────────────────
def message_id(n: int) -> str:
    return f"message-00000000-0000-4000-8000-{n:012x}"


class Row:
    """One STORED message — one row of Letta's message table."""

    def __init__(self, seq: int, role: str, *, reasoning=None, text=None,
                 hidden=None, tools=None, thread=None, suppressed=False):
        self.seq = seq
        self.id = message_id(seq)
        self.role = role
        self.reasoning, self.text, self.hidden = reasoning, text, hidden
        self.tools = tools              # None, or a list of tool names
        self.thread = thread            # None = the agent's own (default) thread
        self.suppressed = suppressed    # designated assistant-message tool return
        self.date = (datetime(2026, 1, 1, tzinfo=timezone.utc)
                     + timedelta(minutes=seq)).isoformat()

    def items(self) -> list[dict]:
        """What `to_letta_messages` makes of this row for a letta_v1_agent
        (text is the assistant message): every item carries the ROW's id."""
        base = {"id": self.id, "date": self.date}
        out: list[dict] = []
        if self.role == "system":
            out.append({**base, "message_type": "system_message",
                        "content": self.text or "synthetic system prompt"})
        elif self.role in ("user", "summary"):
            # A compaction summary lists as a user_message, never a summary_message.
            out.append({**base, "message_type": "user_message",
                        "content": self.text or "synthetic line"})
        elif self.role == "tool" and not self.suppressed:
            out.append({**base, "message_type": "tool_return_message",
                        "status": "success", "tool_call_id": "call-synthetic",
                        "tool_return": "ok"})
        elif self.role == "assistant":
            if self.reasoning is not None:
                out.append({**base, "message_type": "reasoning_message",
                            "reasoning": self.reasoning, "source": "reasoner_model"})
            if self.hidden is not None:
                out.append({**base, "message_type": "hidden_reasoning_message",
                            "state": self.hidden})
            if self.text is not None:
                out.append({**base, "message_type": "assistant_message",
                            "content": self.text})
            if self.tools:
                calls = [{"name": n, "arguments": "{}", "tool_call_id": f"call-{i}"}
                         for i, n in enumerate(self.tools)]
                # ONE tool_call_message carries every call of the reply.
                out.append({**base, "message_type": "tool_call_message",
                            "tool_call": calls[0], "tool_calls": calls})
        for index, it in enumerate(out):
            it["otid"] = f"{self.id}-{index}"
        return out


class LettaStore:
    """The message table of one agent plus its in-context list, served over
    HTTP the way Letta 0.16.8 serves it. `requests` records every request the
    SDK sent."""

    def __init__(self, window: int = 32768):
        self.rows: list[Row] = []
        self.in_context: list[str] = []      # agent.message_ids (the default thread)
        self.requests: list[tuple[str, str, dict]] = []
        self.listing_status = 200
        self.window = window

    def add(self, role: str, *, in_context: bool = True, thread=None, **parts) -> Row:
        r = Row(len(self.rows), role, thread=thread, **parts)
        self.rows.append(r)
        if in_context and thread is None:
            self.in_context.append(r.id)
        return r

    def compact(self, keep: int) -> None:
        """A compaction as 0.16.8 does it: nothing is deleted; one summary row
        is stored and the in-context list becomes system + summary + the newest
        `keep` rows."""
        kept = self.in_context[1:][-keep:] if keep else []
        summary = self.add("summary", in_context=False, text="synthetic summary")
        self.in_context = [self.in_context[0], summary.id] + kept

    def listing_requests(self) -> list[dict]:
        return [p for m, path, p in self.requests
                if m == "GET" and path.endswith("/messages")]

    # -- the wire ----------------------------------------------------------
    def _list(self, params) -> list[dict]:
        rows = list(self.rows)
        conv = params.get("conversation_id")
        if conv == "default":                      # the agent's own thread only
            rows = [r for r in rows if r.thread is None]
        elif conv:
            rows = [r for r in rows if r.thread == conv]
        by_id = {r.id: r.seq for r in self.rows}
        if params.get("after"):
            rows = [r for r in rows if r.seq > by_id[params["after"]]]
        if params.get("before"):
            rows = [r for r in rows if r.seq < by_id[params["before"]]]
        limit = int(params.get("limit", 100))      # the limit counts STORED rows
        order = params.get("order", "desc")
        page = rows[:limit] if order == "asc" else (rows[-limit:] if limit else [])
        out = [it for r in page for it in r.items()]   # oldest first in the page
        wanted = params.get_list("include_return_message_types")
        if wanted:
            out = [it for it in out if it["message_type"] in wanted]
        return out

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.rstrip("/")
        self.requests.append((request.method, path, dict(request.url.params)))
        if request.method != "GET":
            return httpx.Response(405, json={"detail": "hermetic: read-only"})
        if path == f"/v1/agents/{AGENT}":
            return httpx.Response(200, json={
                "id": AGENT, "name": HOME, "agent_type": "letta_v1_agent",
                "system": "synthetic system prompt",
                "message_ids": list(self.in_context),
                "llm_config": {"model": "synthetic-model",
                               "model_endpoint_type": "openai",
                               "context_window": self.window}})
        if path in (f"/v1/agents/{AGENT}/tools",
                    f"/v1/agents/{AGENT}/core-memory/blocks"):
            return httpx.Response(200, json=[])
        if path == f"/v1/agents/{AGENT}/messages":
            if self.listing_status != 200:
                return httpx.Response(self.listing_status,
                                      json={"detail": "hermetic: listing unavailable"})
            return httpx.Response(200, json=self._list(request.url.params))
        return httpx.Response(404, json={"detail": "hermetic: not served"})

    def client(self) -> lmu.HermeticLetta:
        http = httpx.Client(transport=httpx.MockTransport(self.handler))
        return lmu.HermeticLetta(base_url=lmu.BASE_URL, api_key=lmu.SYNTHETIC_KEY,
                                 http_client=http)


def thinking_home(turns: int = 6) -> LettaStore:
    """Never compacted; every reply reasons first, so each lists as two items."""
    s = LettaStore()
    s.add("system")
    for i in range(turns):
        s.add("user", text=f"synthetic question {i}")
        s.add("assistant", reasoning="synthetic reasoning", text=f"synthetic answer {i}")
    return s


def tool_home() -> LettaStore:
    """Never compacted; every way a reply can split, plus the Hearth's own
    hidden note row and a tool return."""
    s = LettaStore()
    s.add("system")
    s.add("user", text="[Hearth context] synthetic house note")   # its own row
    s.add("user", text="synthetic question")
    s.add("assistant", reasoning="synthetic reasoning", tools=["find_in_memory"])
    s.add("tool")
    s.add("assistant", text="synthetic aside", tools=["journal_write", "journal_read"])
    s.add("tool")
    s.add("assistant", reasoning="r", text="synthetic answer", tools=["chamber_read"])
    s.add("tool")
    s.add("assistant", hidden="redacted", text="synthetic answer")
    s.add("assistant", text="synthetic closing")
    return s


def wbc(store: LettaStore, tail: str = "config"):
    """GET a Well-Being Center read-back for HOME over the real SDK."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings = tmp / "beings"
        beings.mkdir()
        (beings / f"{HOME}.yaml").write_text(yaml.safe_dump(
            {"schema_version": 1, "status": "active", "agent_id": AGENT,
             "name": HOME}), encoding="utf-8")
        with mock.patch.object(being_config, "BEINGS_ROOT", beings):
            router = manage_router.create_manage_router(
                client=store.client(), beings_root=beings,
                probes_root=tmp / "probes", backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            resp = TestClient(app).get(f"/api/manage/agents/{HOME}/{tail}")
    _bodies.append(resp.text)
    return resp.json() if resp.status_code == 200 else {"_status": resp.status_code}


def show(d: dict) -> str:
    return (f"live={d.get('message_count', d.get('live_message_count'))} "
            f"persisted={d.get('persisted_message_count')} "
            f"capped={d.get('persisted_count_capped')} "
            f"compaction={d.get('compaction_likely_occurred')!r}")


# ── A: the truth table, through the real SDK ────────────────────────────────
def part_a() -> None:
    print("A — what Letta lists for each kind of stored message (real SDK)")
    s = tool_home()
    s.add("assistant")                                   # an EMPTY reply: stored, in context
    s.add("system", thread=SIDE_THREAD, in_context=False)   # another thread's own system row
    s.add("user", thread=SIDE_THREAD, in_context=False, text="synthetic side line")
    c = s.client()

    listed = list(c.agents.messages.list(agent_id=AGENT, limit=1000,
                                         conversation_id="default"))
    by_row: dict[str, list[str]] = {}
    for m in listed:
        by_row.setdefault(m.id, []).append(m.message_type)
    kinds = [by_row.get(r.id, []) for r in s.rows]
    check("A1 system prompt row -> one system_message", kinds[0] == ["system_message"])
    check("A2 a Hearth note and a human message -> one user_message each, own ids",
          kinds[1] == ["user_message"] and kinds[2] == ["user_message"]
          and s.rows[1].id != s.rows[2].id)
    check("A3 reasoning + tool call -> two items, ONE id",
          kinds[3] == ["reasoning_message", "tool_call_message"], f"{kinds[3]}")
    check("A4 a tool return is a row of its own -> one tool_return_message",
          kinds[4] == ["tool_return_message"] and s.rows[4].id != s.rows[3].id)
    check("A5 text + two parallel tool calls -> assistant_message + ONE tool_call_message",
          kinds[5] == ["assistant_message", "tool_call_message"], f"{kinds[5]}")
    check("A6 reasoning + text + tool call -> three items, ONE id",
          kinds[7] == ["reasoning_message", "assistant_message", "tool_call_message"],
          f"{kinds[7]}")
    check("A7 hidden reasoning + text -> two items, ONE id",
          kinds[9] == ["hidden_reasoning_message", "assistant_message"], f"{kinds[9]}")
    check("A8 a plain reply -> one assistant_message", kinds[10] == ["assistant_message"])
    check("A9 an empty reply is stored and in context but lists as NOTHING",
          kinds[11] == [] and s.rows[11].id in s.in_context)
    check("A10 the default-thread listing leaves the other thread's rows out",
          kinds[12] == [] and kinds[13] == [])
    check("A11 the SDK parsed the split reply into typed objects sharing the id",
          [type(m).__name__ for m in listed if m.id == s.rows[7].id]
          == ["ReasoningMessage", "AssistantMessage", "ToolCallMessage"])
    check("A12 no listed item says which thread it belongs to",
          all(not hasattr(m, "conversation_id") for m in listed))

    reqs = s.listing_requests()
    check("A13 iterating the page costs two requests; the second asks for rows "
          "after the newest and gets none",
          len(reqs) == 2 and "after" not in reqs[0]
          and reqs[1].get("after") == listed[-1].id, f"{reqs}")

    everything = list(c.agents.messages.list(agent_id=AGENT, limit=1000))
    check("A14 the UNSCOPED listing is agent-wide: the other thread's rows appear",
          {m.id for m in everything} - {m.id for m in listed}
          == {s.rows[12].id, s.rows[13].id})

    newest = list(c.agents.messages.list(agent_id=AGENT, limit=5,
                                         conversation_id="default"))
    check("A15 limit counts STORED rows: the newest 5 rows come back as 7 items "
          "(one reply splits in three, the empty one lists as nothing)",
          [m.message_type for m in newest]
          == ["reasoning_message", "assistant_message", "tool_call_message",
              "tool_return_message", "hidden_reasoning_message",
              "assistant_message", "assistant_message"],
          f"{[m.message_type for m in newest]}")

    c2 = thinking_home(turns=2)
    c2.compact(keep=2)
    after = list(c2.client().agents.messages.list(agent_id=AGENT, limit=1000,
                                                  conversation_id="default"))
    summary_id = c2.in_context[1]
    check("A16 a compaction deletes nothing and stores ONE summary row, listed "
          "as a user_message under a new id",
          [m.message_type for m in after if m.id == summary_id] == ["user_message"]
          and len({m.id for m in after}) == 6 and len(c2.in_context) == 4)


# ── B: the Well-Being Center read-back ──────────────────────────────────────
def part_b() -> None:
    print("B — the Well-Being Center read-back (/config, manual plan)")
    s = thinking_home(turns=6)                 # 13 stored messages, 19 listed items
    d = wbc(s)
    check("B1 never compacted, six thinking replies: stored == in context (13)",
          d.get("message_count") == 13 and d.get("persisted_message_count") == 13,
          show(d))
    check("B2 never compacted, six thinking replies: compaction has NOT happened",
          d.get("compaction_likely_occurred") is False, show(d))
    check("B3 the count is not capped", d.get("persisted_count_capped") is False, show(d))
    sent = s.listing_requests()
    check("B4 the stored-history read asks for the being's main thread, 1,000 rows",
          bool(sent) and sent[0].get("conversation_id") == "default"
          and sent[0].get("limit") == "1000", f"{sent[:1]}")
    plan = wbc(s, "compaction/manual/plan")
    check("B5 the manual-compaction plan counts stored messages too (13 / 13)",
          plan.get("live_message_count") == 13
          and plan.get("persisted_message_count") == 13, show(plan))

    d = wbc(tool_home())                       # 11 stored messages, 16 listed items
    check("B6 tool calls, tool returns, hidden reasoning, a Hearth note: 11 / 11, no compaction",
          d.get("message_count") == 11 and d.get("persisted_message_count") == 11
          and d.get("compaction_likely_occurred") is False, show(d))

    s = tool_home()
    s.add("assistant")                         # an empty reply: in context, never listed
    d = wbc(s)
    check("B7 an in-context message the listing does not show is not an eviction",
          d.get("message_count") == 12 and d.get("persisted_message_count") == 11
          and d.get("compaction_likely_occurred") is None
          and d.get("persisted_count_capped") is True, show(d))

    s = thinking_home(turns=6)
    s.compact(keep=4)                          # 14 stored, 6 in context
    d = wbc(s)
    check("B8 a REAL compaction is still detected (6 in context, 14 stored)",
          d.get("message_count") == 6 and d.get("persisted_message_count") == 14
          and d.get("compaction_likely_occurred") is True, show(d))
    check("B9 the horizon still resolves from the same read",
          isinstance(d.get("oldest_in_context_at"), str)
          and d.get("oldest_in_context_approx") is False,
          f"at={d.get('oldest_in_context_at')!r} approx={d.get('oldest_in_context_approx')!r}")

    s = LettaStore()                           # no reasoning anywhere: threads alone
    s.add("system")
    for i in range(4):
        s.add("user", text=f"synthetic question {i}")
        s.add("assistant", text=f"synthetic answer {i}")
    s.add("system", thread=SIDE_THREAD, in_context=False)   # a Hands run / a profile:
    s.add("user", thread=SIDE_THREAD, in_context=False, text="synthetic side line")
    s.add("assistant", thread=SIDE_THREAD, in_context=False, text="synthetic side reply")
    d = wbc(s)
    check("B10 another conversation thread on the agent is not an eviction (9 / 9)",
          d.get("message_count") == 9 and d.get("persisted_message_count") == 9
          and d.get("compaction_likely_occurred") is False, show(d))

    s = LettaStore()                           # 1,201 stored rows, 81 in context
    s.add("system")
    for i in range(1200):
        s.add("user", text="synthetic line", in_context=(i >= 1120))
    d = wbc(s)
    check("B11 capped listing, outsiders on the page: beyond is PROVEN, count is a floor",
          d.get("persisted_message_count") == 1000
          and d.get("persisted_count_capped") is True
          and d.get("compaction_likely_occurred") is True, show(d))
    check("B12 capped listing marks the horizon approximate",
          d.get("oldest_in_context_approx") is True)

    s = LettaStore()                           # 1,201 stored rows, all in context
    s.add("system")
    for i in range(1200):
        s.add("user", text="synthetic line")
    d = wbc(s)
    check("B13 capped listing, the whole page in context: UNKNOWN — not 'yes', not 'no'",
          d.get("persisted_message_count") == 1000
          and d.get("persisted_count_capped") is True
          and d.get("compaction_likely_occurred") is None, show(d))

    s = LettaStore()                           # 600 thinking replies = 1,200 items
    s.add("system")
    for i in range(600):
        s.add("assistant", reasoning="r", text="synthetic answer")
    d = wbc(s)
    check("B14 the cap counts messages: 601 stored messages listed as 1,201 items "
          "are not capped and not an eviction",
          d.get("persisted_message_count") == 601
          and d.get("persisted_count_capped") is False
          and d.get("compaction_likely_occurred") is False, show(d))

    s = thinking_home(turns=2)
    s.listing_status = 500
    with mock.patch.object(manage_router.logger, "disabled", True):
        d = wbc(s)
    check("B15 the listing unavailable: counts unknown, compaction unknown — never 'yes'",
          d.get("message_count") == 5 and d.get("persisted_message_count") is None
          and d.get("compaction_likely_occurred") is None, show(d))

    leaks = [b for b in _bodies if AGENT in b or "message-0000" in b or "synthetic answer" in b]
    check("B16 no agent id, message id or message text in any read-back body",
          not leaks, f"leaks={len(leaks)}")


# ── C: the manual-compaction apply route ────────────────────────────────────
def _manual_compact_factory():
    """conc001's compaction client, with a stored history whose one reply
    carries reasoning: 3 stored messages listed as 4 items; compact() stores
    one summary row and keeps everything recent."""
    c = conc._CompClient()
    rows = [NS(id="m1", message_type="user_message"),
            NS(id="m2", message_type="reasoning_message"),
            NS(id="m2", message_type="assistant_message"),
            NS(id="m3", message_type="user_message")]
    c.listing_kwargs = []

    def _list(**kw):
        c.listing_kwargs.append(kw)
        return list(rows[:1] if kw.get("order") == "asc" else rows)

    def _compact(agent_id=None, timeout=None):
        c.mutations.append(("compact",))
        c.message_ids = ["s1"] + c.message_ids
        rows.append(NS(id="s1", message_type="user_message"))
        return NS(num_messages_before=3, num_messages_after=4, summary="S")

    c.agents.messages.list = _list
    c.agents.messages.compact = _compact
    return c


def part_c() -> None:
    print("C — the manual-compaction apply route")
    spec = conc._ROUTES["compaction_manual"]
    orig = spec["client"]
    spec["client"] = _manual_compact_factory
    try:
        resp, client, _lock, _lease = conc.drive("compaction_manual")
    finally:
        spec["client"] = orig
    d = resp.json() if resp.status_code == 200 else {"_status": resp.status_code}
    check("C1 before/after count stored messages (3 -> 4), not listed items (4 -> 5)",
          d.get("persisted_before") == 3 and d.get("persisted_after") == 4,
          f"before={d.get('persisted_before')} after={d.get('persisted_after')}")
    check("C2 the originals are still reported kept",
          d.get("durable") is True and d.get("summary_inserted") is True
          and d.get("recent_kept") is True, f"durable={d.get('durable')!r}")
    check("C3 before/after pages and boundary checks all ask for the being's main thread",
          len(client.listing_kwargs) == 4
          and all(k.get("conversation_id") == "default" for k in client.listing_kwargs),
          f"{client.listing_kwargs}")


# ── D: the converse path — what the being is told ───────────────────────────
class _Warnings(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def converse(tag: str, *, in_context, listing, turns: int = 1, prior_state=None,
             window: int = 32768, card_enabled: bool = False,
             context_sequence=None, restart_before=()):
    """Run `turns` Lounge turns for a being whose agent holds `in_context` and
    whose stored history is `listing(kwargs)`. Returns what each turn sent the
    being, what the Steward's stream carried, the sidecar afterwards, the
    stored-history reads made, and any warning logged."""
    being, agent = f"eviction-{tag}", f"agent-SYNTHETIC-EVICTION-{tag}"
    runs = [spine.FakeStream([spine.assistant()], post=spine.tail_events())
            for _ in range(turns)]
    fake, lease = spine.FakeLetta(runs), spine.CountingLease()
    reads: list[dict] = []

    def _list(**kw):
        if kw.get("include_return_message_types"):
            return []                    # the gap note's own look at the last reply
        reads.append(kw)
        rows = listing(kw)
        if kw.get("order") == "asc" and rows:
            # The oldest raw row can split into several items under one id.
            return [m for m in rows if m.id == rows[0].id]
        return rows

    fake.agents.messages.list = _list
    turn_index = 0
    fake.agents.retrieve = lambda **kw: NS(
        message_ids=list(context_sequence[turn_index]
                         if context_sequence is not None else in_context),
        llm_config=NS(context_window=window))
    server._LAST_CONTEXT_TOKENS.pop(agent, None)
    counts = getattr(server, "_LAST_CONTEXT_COUNTS", {})
    counts.pop(agent, None)
    caught = _Warnings()
    replies = []
    cards = []
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / being
        (home / "Steward").mkdir(parents=True)
        sidecar = home / "Steward" / "context_weather_state.json"
        if prior_state is not None:
            sidecar.write_text(json.dumps(prior_state), encoding="utf-8")

        def fake_resolve(name, *parts):
            return home.joinpath(*parts)

        with contextlib.ExitStack() as st:
            for p in spine.make_patches({being: agent}, fake, lease):
                st.enter_context(p)
            st.enter_context(mock.patch.object(
                server.being_config, "resolve_within", fake_resolve))
            st.enter_context(mock.patch.object(
                server.being_config, "BEINGS_ROOT", Path(td)))
            st.enter_context(mock.patch.object(
                server.config, "CONTEXT_WEATHER_FILE_ENABLED", card_enabled))
            st.enter_context(mock.patch.object(
                server, "_weather_file_write", lambda name, body: cards.append(body)))
            server.logger.addHandler(caught)
            try:
                c = TestClient(server.app)
                for turn_index in range(turns):
                    if turn_index in restart_before:
                        server._LAST_CONTEXT_TOKENS.pop(agent, None)
                        counts.pop(agent, None)
                    replies.append(c.post(
                        "/api/converse",
                        content=spine.body(being, skip_gap_note=False),
                        headers={"content-type": "application/json"}))
            finally:
                server.logger.removeHandler(caught)
        state = (json.loads(sidecar.read_text(encoding="utf-8"))
                 if sidecar.is_file() else None)
    notes = [spine._note_texts(kw) for kw in fake.create_kwargs]
    notices = [[e for e in spine.sse_events_from_text(r.text)
                if e.get("event_type") == "system_notice"
                and e.get("notice") == "context_weather"] for r in replies]
    return NS(notes=notes, notices=notices, state=state, reads=reads, cards=cards,
              warnings=[w for w in caught.lines if "context weather" in w],
              ok=all(r.status_code == 200 for r in replies)
              and fake.create_calls == turns)


def part_j() -> None:
    """W2: manual route -> durable flag -> real main-thread note path."""
    print("J — one history check after manual compaction or a count drop")
    rows = [NS(id=f"w2-{i}", message_type="user_message") for i in range(16)]
    original_ids = [r.id for r in rows]
    compacted_ids = [original_ids[0], "w2-summary"] + original_ids[-10:]
    expected_note = (
        "[Hearth context] Context weather: the earliest part of this "
        "conversation has moved out of your live window — you're holding "
        "roughly the last 12 messages. Everything remains durably in your "
        "record. find_in_memory('a phrase you remember') or read_legacy_history "
        "searches what has been saved to your Memory files; recent "
        "conversation is added there when the Steward exports it, so ask "
        "if something you need is not found.")

    def manual(*, fail=False, readback_fail=False, save_fail=False):
        c = conc._CompClient()
        c.message_ids = list(original_ids)
        stored = list(rows)
        def compact(**kw):
            if fail:
                raise RuntimeError("synthetic compact failure")
            c.message_ids = list(compacted_ids)
            stored.append(NS(id="w2-summary", message_type="user_message"))
            if readback_fail:
                c.agents.retrieve = mock.Mock(side_effect=RuntimeError("synthetic readback failure"))
            return NS(num_messages_before=16, num_messages_after=12, summary="synthetic")
        c.agents.messages.compact = compact
        c.agents.messages.list = lambda **kw: list(
            stored[:1] if kw.get("order") == "asc" else stored)
        saved = []
        real_write = being_config.atomic_write_text
        def write(path, text):
            if Path(path).name == "context_weather_state.json":
                if save_fail:
                    raise OSError("synthetic sidecar failure")
                saved.append(json.loads(text))
            return real_write(path, text)
        spec = conc._ROUTES["compaction_manual"]
        with mock.patch.dict(spec, client=lambda: c), \
                mock.patch.object(being_config, "atomic_write_text", write), \
                mock.patch.object(manage_router.logger, "disabled", True):
            response, _, _, _ = conc.drive("compaction_manual")
        return response, saved[-1] if saved else {}

    response, pending = manual()
    check("J1 successful low-fill manual compact saves a pending check",
          response.status_code == 200 and pending.get("force_beyond_check") is True)
    for tag, restarting in (("manual-low", ()), ("manual-restart", (0,))):
        r = converse(tag, in_context=compacted_ids,
                     listing=lambda _: rows + [NS(id="w2-summary")],
                     turns=2, prior_state=pending, restart_before=restarting)
        check(f"J2 {tag}: next turn gets the byte-identical note exactly once",
              r.ok and expected_note in r.notes[0]
              and not _told_evicted(r.notes[1]))
        check(f"J3 {tag}: one bounded history read, then none",
              len(r.reads) == 2 and r.reads[0].get("limit") == 1000
              and r.reads[1].get("order") == "asc"
              and not r.state.get("force_beyond_check"))
    def failed_read(_):
        raise RuntimeError("synthetic history read failure")
    r = converse("manual-read-fail", in_context=compacted_ids,
                 listing=failed_read, turns=2, prior_state=pending)
    check("J4 failed forced read is consumed, turn runs, no invented note or retry",
          r.ok and len(r.reads) == 1 and not any(map(_told_evicted, r.notes))
          and not r.state.get("force_beyond_check"))
    r = converse("manual-no-outsider", in_context=compacted_ids,
                 listing=lambda _: [NS(id=i) for i in compacted_ids],
                 turns=2, prior_state=pending)
    check("J5 successful negative forced read clears flag without announcing",
          r.ok and len(r.reads) == 2 and not any(map(_told_evicted, r.notes))
          and not r.state.get("force_beyond_check"))
    r = converse("automatic-drop", in_context=original_ids,
                 context_sequence=[original_ids, compacted_ids, compacted_ids],
                 listing=lambda _: rows + [NS(id="w2-summary")], turns=3)
    check("J6 low-fill automatic drop forces one read and one note",
          r.ok and len(r.reads) == 2 and not _told_evicted(r.notes[0])
          and expected_note in r.notes[1] and not _told_evicted(r.notes[2]))
    r = converse("automatic-fail", in_context=original_ids,
                 context_sequence=[original_ids, compacted_ids, compacted_ids],
                 listing=failed_read, turns=3)
    check("J7 failed count-drop read is not retried on a steady ordinary turn",
          r.ok and len(r.reads) == 1 and not any(map(_told_evicted, r.notes)))
    r = converse("ordinary", in_context=original_ids,
                 context_sequence=[original_ids, original_ids, original_ids + ["w2-new"]],
                 listing=failed_read, turns=3)
    check("J8 ordinary low-fill turns make NO stored-history listing call",
          r.ok and r.reads == [] and not r.warnings)
    r = converse("automatic-restart", in_context=original_ids,
                 context_sequence=[original_ids, compacted_ids],
                 listing=failed_read, turns=2, restart_before=(1,))
    check("J9 restart loses automatic-drop comparison and does not invent a read",
          r.ok and r.reads == [] and not any(map(_told_evicted, r.notes)))
    response, failed_pending = manual(fail=True)
    check("J10 failed manual compact does not queue a history check",
          response.status_code == 500 and not failed_pending)
    response, pending_after_readback_failure = manual(readback_fail=True)
    check("J11 successful compact still queues check when later read-back fails",
          response.status_code == 500
          and pending_after_readback_failure.get("force_beyond_check") is True)
    response, failed_pending = manual(save_fail=True)
    check("J12 failed reminder save surfaces plain-language warning after compaction",
          response.status_code == 200 and not failed_pending
          and "reminder" in response.json().get("warning", ""))


def _told_evicted(texts: list[str]) -> bool:
    return any(EVICTION_WORDS in t for t in texts)


def _main_thread(n_pairs: int, *, reasoning: bool) -> tuple[list, list]:
    """(listed items, in-context ids) for a never-compacted main thread:
    a system row, n_pairs question/answer pairs, one more question."""
    listed = [NS(id="sys", message_type="system_message")]
    ids = ["sys"]
    for i in range(n_pairs):
        listed.append(NS(id=f"u{i}", message_type="user_message"))
        if reasoning:
            listed.append(NS(id=f"a{i}", message_type="reasoning_message"))
        listed.append(NS(id=f"a{i}", message_type="assistant_message"))
        ids += [f"u{i}", f"a{i}"]
    listed.append(NS(id="u-last", message_type="user_message"))
    ids.append("u-last")
    return listed, ids


def part_d() -> None:
    print("D — the converse path: what the being is told")

    # D1: 80 stored messages, 39 of them thinking replies -> 119 listed items.
    listed, ids = _main_thread(39, reasoning=True)
    r = converse("thinking", in_context=ids, listing=lambda kw: list(listed))
    check("D1 the turn ran and the weather block did not fail open",
          r.ok and not r.warnings and r.state is not None, f"warnings={r.warnings}")
    check("D2 a never-compacted thinking being is NOT told its history left",
          not _told_evicted(r.notes[0]), f"notes={len(r.notes[0])}")
    check("D3 the Steward's stream carries no eviction notice",
          not any(n.get("kind") == "eviction" for n in r.notices[0]),
          f"{r.notices[0]}")
    check("D4 the sidecar is not latched and counts 80 stored messages",
          (r.state or {}).get("history_beyond_context") is False
          and (r.state or {}).get("persisted_count") == 80
          and (r.state or {}).get("live_count") == 80, f"{r.state}")
    check("D5 newest page and oldest boundary check, scoped to the being's main thread",
          len(r.reads) == 2 and all(k.get("conversation_id") == "default" for k in r.reads)
          and r.reads[0].get("limit") == 1000, f"{r.reads}")

    # D6: no reasoning at all; a second conversation thread on the same agent.
    main, ids = _main_thread(39, reasoning=False)
    side = [NS(id="side-sys", message_type="system_message"),
            NS(id="side-u", message_type="user_message"),
            NS(id="side-a", message_type="assistant_message")]
    r = converse("threads", in_context=ids,
                 listing=lambda kw: list(main) + ([] if kw.get("conversation_id")
                                                  == "default" else list(side)))
    check("D6 another thread's rows (a Hands run, a profile) are not an eviction",
          r.ok and not r.warnings and not _told_evicted(r.notes[0])
          and (r.state or {}).get("history_beyond_context") is False,
          f"state={r.state} warnings={r.warnings}")

    # D7: a REAL compaction — 142 stored + the summary; system + summary + 78 in mind.
    full, all_ids = _main_thread(70, reasoning=True)
    full.append(NS(id="summary", message_type="user_message"))
    kept = ["sys", "summary"] + all_ids[-78:]
    r = converse("evicted", in_context=kept, listing=lambda kw: list(full), turns=2)
    check("D7 a real compaction IS told, in the Steward-approved words",
          r.ok and not r.warnings and _told_evicted(r.notes[0])
          and any("roughly the last 80 messages" in t for t in r.notes[0]),
          f"notes={r.notes[0]}")
    check("D8 the Steward's stream carries exactly one eviction notice",
          [n.get("kind") for n in r.notices[0]] == ["eviction"]
          and r.notices[0][0].get("live_count") == 80, f"{r.notices[0]}")
    check("D9 the sidecar is latched and counts 143 stored messages",
          (r.state or {}).get("history_beyond_context") is True
          and (r.state or {}).get("persisted_count") == 143, f"{r.state}")
    check("D10 told ONCE: the next turn is silent and reads no history",
          not _told_evicted(r.notes[1]) and not r.notices[1] and len(r.reads) == 2,
          f"reads={len(r.reads)} notices={r.notices[1]}")

    # D11: the listing fails — the turn still runs, nothing is asserted.
    def _boom(kw):
        raise RuntimeError("hermetic: listing unavailable")

    listed, ids = _main_thread(39, reasoning=True)
    r = converse("failopen", in_context=ids, listing=_boom)
    check("D11 a failed read is fail-open: the turn runs, no note, no latch written",
          r.ok and not _told_evicted(r.notes[0]) and r.state is None
          and len(r.warnings) == 1, f"state={r.state} warnings={r.warnings}")

    # D12: a sidecar latched by the OLD count comparison, on a being that has
    # never been compacted, at the turn its fill crosses 70% (152 in mind).
    listed, ids = _main_thread(75, reasoning=True)
    wrong = {"schema": 1, "zone": "comfortable", "history_beyond_context": True,
             "live_count": 81, "persisted_count": 121, "persisted_capped": False,
             "fill_estimate": 0.396, "fill_source": "turns_estimate",
             "last_note_at": "2026-10-09T14:00:00+00:00",
             "updated_at": "2026-10-09T14:00:00+00:00"}
    r = converse("relatch", in_context=ids, listing=lambda kw: list(listed),
                 prior_state=wrong)
    check("D12 a wrongly latched sidecar is re-read when the zone moves, and clears",
          r.ok and not r.warnings and len(r.reads) == 2
          and (r.state or {}).get("history_beyond_context") is False
          and (r.state or {}).get("zone") == "approaching", f"{r.state}")
    check("D13 that turn carries the 70% note and no eviction note",
          any("roughly 70%" in t for t in r.notes[0]) and not _told_evicted(r.notes[0])
          and [n.get("kind") for n in r.notices[0]] == ["zone"], f"{r.notices[0]}")


# ── E: the sidecar lives where teardown takes it ────────────────────────────
def part_e() -> None:
    print("E — the sidecar and teardown")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / HOME / "Steward").mkdir(parents=True)
        with mock.patch.object(server.being_config, "BEINGS_ROOT", root):
            path = server._weather_state_path(HOME)
            server._weather_state_save(HOME, {"schema": 1, "zone": "comfortable",
                                              "history_beyond_context": True})
            loaded = server._weather_state_load(HOME)
        check("E1 the latch file is <home>/Steward/context_weather_state.json — "
              "inside the folder a being teardown removes whole",
              path == (root / HOME / "Steward" / "context_weather_state.json").resolve()
              and loaded.get("history_beyond_context") is True, f"{path}")
        artifacts = root / "artifacts"
        with contextlib.redirect_stdout(None):
            probe_lifecycle._drain_scaffold_subdir(
                "Steward", root / HOME / "Steward", artifacts)
        check("E2 a probe teardown drains it out with the rest of Steward/",
              not (root / HOME / "Steward").exists()
              and (artifacts / "context_weather_state.json").is_file())
        with mock.patch.object(server.being_config, "BEINGS_ROOT", root):
            check("E3 with the file gone the next turn starts from an empty state",
                  server._weather_state_load(HOME) == {})


# ── F: the restore proof's cross-check against /config ─────────────────────
def _capture(listed: list, config_count, main_listed=None, config_capped=False,
             message_list=None):
    fake = NS(
        agents=NS(
            retrieve=lambda **_: NS(system="", llm_config=None, embedding_config=None),
            blocks=NS(list=lambda **_: []), tools=NS(list=lambda **_: []),
            passages=NS(list=lambda **_: []),
            messages=NS(list=lambda **kw: list(main_listed if
                kw.get("conversation_id") == "default" and main_listed is not None
                else listed))),
        conversations=NS(messages=NS(list=lambda **_: [])))
    if message_list is not None:
        fake.agents.messages.list = message_list
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "proof.json"
        with mock.patch.object(restore_proof_capture, "Letta", lambda **_: fake), \
             mock.patch.object(restore_proof_capture, "load_env",
                               lambda: {"LETTA_SERVER_PASSWORD": "synthetic"}), \
             mock.patch.object(restore_proof_capture, "BEINGS_ROOT", Path(td)), \
             mock.patch.object(restore_proof_capture, "_resolve_thread_cids",
                               lambda name, explicit: {}), \
             mock.patch.object(restore_proof_capture, "_config_persisted",
                               lambda name, base_url: (config_count, config_capped)), \
             contextlib.redirect_stdout(io.StringIO()):
            code = restore_proof_capture.capture(
                "synthetic", out, None, "http://invalid", agent_id="synthetic-agent")
        return code, json.loads(out.read_text(encoding="utf-8"))["history"]


def part_f() -> None:
    print("F — the restore proof's cross-check against /config")
    def it(mid, kind):
        return NS(id=mid, message_type=kind, content="synthetic")

    thinking = [it("sys", "system_message"), it("u1", "user_message"),
                it("a1", "reasoning_message"), it("a1", "assistant_message")]
    code, h = _capture(thinking, 3)            # /config: 3 stored messages
    check("F1 a thinking reply is not a list/config mismatch (4 items, 3 messages)",
          code == 0 and h["persisted_count_from_list"] == 4
          and h.get("stored_count_from_list") == 3
          and h["persisted_count_mismatch"] is False,
          f"stored={h.get('stored_count_from_list')!r} "
          f"mismatch={h.get('persisted_count_mismatch')!r}")
    code, h = _capture(thinking, 9)            # the proof's own listing came up short
    check("F2 a listing that shows FEWER messages than /config is still a mismatch",
          code == 0 and h["persisted_count_mismatch"] is True)
    side = thinking + [it("side-sys", "system_message"), it("side-u", "user_message")]
    code, h = _capture(side, 3, main_listed=thinking)
    check("F3 another thread's rows in the agent-wide listing are not a mismatch",
          code == 0 and h["persisted_count_mismatch"] is False)
    code, h = _capture(thinking, 4)            # 4 items, but only 3 messages
    check("F4 listed fragments cannot hide a short listing (4 items, 3 messages, "
          "/config says 4)",
          code == 0 and h["persisted_count_mismatch"] is True)

    # Real SDK paging, including a side thread absent from the manifest:
    # removing older side rows must never disappear behind the newest 100.
    s = LettaStore()
    for i in range(50):
        s.add("user", text=f"synthetic main {i}")
    for i in range(200):
        s.add("user", thread=SIDE_THREAD, text=f"synthetic side {i}")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        paths = [root / "pre.json", root / "post.json"]
        with mock.patch.object(restore_proof_capture, "Letta", lambda **_: s.client()), \
             mock.patch.object(restore_proof_capture, "load_env",
                               lambda: {"LETTA_SERVER_PASSWORD": "synthetic"}), \
             mock.patch.object(restore_proof_capture, "BEINGS_ROOT", root), \
             mock.patch.object(restore_proof_capture, "_resolve_thread_cids", lambda *_: {}), \
             mock.patch.object(restore_proof_capture, "_all_passages", lambda *_: []), \
             mock.patch.object(restore_proof_capture, "_config_persisted", lambda *_: (50, False)), \
             contextlib.redirect_stdout(io.StringIO()):
            restore_proof_capture.capture("synthetic", paths[0], None, "http://invalid", agent_id=AGENT)
            del s.rows[50:60]
            restore_proof_capture.capture("synthetic", paths[1], None, "http://invalid", agent_id=AGENT)
            verdict = restore_proof_capture.compare(*paths)
            db_verdict = restore_proof_capture.compare(*paths, db_only=True)
            same_verdicts = [restore_proof_capture.compare(paths[0], paths[0], db_only=mode)
                             for mode in (False, True)]
            legacy = json.loads(paths[0].read_text())
            legacy["history"].pop("enumeration_complete", None)
            legacy["history"].pop("main_enumeration_complete", None)
            legacy_path = root / "legacy.json"
            legacy_path.write_text(json.dumps(legacy))
            legacy_verdicts = [restore_proof_capture.compare(paths[0], legacy_path, db_only=mode)
                               for mode in (False, True)]
        pre, post = [json.loads(p.read_text())["history"] for p in paths]
        check("F5 restore capture traverses all 250 then 240 stored rows through the SDK",
              pre["stored_count_from_list"] == 250 and post["stored_count_from_list"] == 240,
              f"pre={pre['stored_count_from_list']} post={post['stored_count_from_list']}")
        check("F6 like-scope config cross-check stays clean with an unmanifested side thread",
              not pre["persisted_count_mismatch"] and not post["persisted_count_mismatch"]
              and pre.get("main_stored_count_from_list") == 50
              and post.get("main_stored_count_from_list") == 50)
        check("F7 older side-thread loss fails both full and DB-only restore comparison",
              verdict == 1 and db_verdict == 1, f"compare={verdict} db_only={db_verdict}")
        reqs = s.listing_requests()
        check("F8 restore SDK requests oldest-first enumeration and newest boundaries",
              all(r.get("order") == "asc" or
                  (r.get("order") == "desc" and r.get("limit") == "1") for r in reqs)
              and any(r.get("conversation_id") == "default" for r in reqs), f"{reqs}")
        check("F11 complete unchanged history verifies coverage and PASSes both modes",
              pre.get("enumeration_complete") is True
              and pre.get("main_enumeration_complete") is True
              and same_verdicts == [0, 0], f"compare={same_verdicts}")
        check("F12 older captures without coverage evidence cannot PASS either mode",
              legacy_verdicts == [1, 1], f"compare={legacy_verdicts}")
    code, h = _capture(thinking, 2)
    check("F9 an uncapped main-thread excess is a mismatch too",
          code == 0 and h["persisted_count_mismatch"] is True)
    code, h = _capture(thinking, 2, config_capped=True)
    check("F10 a capped config count is a lower bound, not equality",
          code == 0 and h["persisted_count_mismatch"] is False
          and h.get("main_stored_count_from_list") == 3)


def part_g() -> None:
    print("G — raw cap, invisible rows, and an existing true eviction latch")
    import context_weather as cw
    for invisible in ("empty reply", "suppressed tool return"):
        s = LettaStore()
        s.add("system")
        for i in range(200):
            s.add("user", in_context=False, text=f"synthetic old {i}")
        for i in range(1000):
            if i == 500:
                if invisible == "empty reply":
                    s.add("assistant")
                else:
                    s.add("tool", suppressed=True)
            else:
                s.add("user", text=f"synthetic recent {i}")
        listed = list(s.client().agents.messages.list(
            **cw.stored_listing_kwargs(AGENT, 1000)))
        reading = cw.stored_vs_context(listed, s.in_context, 1000)
        check(f"G1 {invisible}: 999 visible identities do not prove raw-page exhaustion",
              reading == (999, True, None), f"reading={reading}")
        prior = {"zone": "near", "history_beyond_context": True,
                 "live_count": 1001, "persisted_count": 1201,
                 "persisted_capped": False}
        note, state = cw.assess(400000, 1001, reading[0], reading[1], prior,
                                beyond=reading[2], now_iso="2026-10-09T16:00:00+00:00")
        check(f"G2 {invisible}: downward crossing preserves a true latch",
              state["history_beyond_context"] is True and note is None,
              f"latch={state['history_beyond_context']}")
        d = wbc(s)
        check(f"G3 {invisible}: WBC exposes lower-bound count, unknown eviction, approximate horizon",
              d.get("persisted_message_count") == 999
              and d.get("persisted_count_capped") is True
              and d.get("compaction_likely_occurred") is None
              and d.get("oldest_in_context_approx") is True, show(d))
        r = converse("invisible", in_context=s.in_context, listing=lambda _: listed,
                     prior_state=prior, window=400000)
        check(f"G4 {invisible}: real converse keeps the latch without repeating an eviction note",
              r.ok and not r.warnings and len(r.reads) == 2
              and (r.state or {}).get("history_beyond_context") is True
              and not _told_evicted(r.notes[0]), f"state={r.state}")
        def factory():
            c = conc._CompClient()
            c.message_ids = list(s.in_context)
            c.agents.messages.list = lambda **_: listed
            return c
        spec = conc._ROUTES["compaction_manual"]
        orig = spec["client"]
        spec["client"] = factory
        try:
            resp, *_ = conc.drive("compaction_manual")
        finally:
            spec["client"] = orig
        d = resp.json()
        check(f"G5 {invisible}: manual compaction never certifies durability from an incomplete count",
              resp.status_code == 200 and d.get("durable") is None,
              f"durable={d.get('durable')}")

    s = LettaStore()
    s.add("assistant", in_context=False)  # oldest raw row is invisible
    for i in range(3):
        s.add("user", text=f"synthetic recent {i}")
    d = wbc(s)
    check("G6 a short page covering every live id still needs independent oldest-row evidence",
          d.get("persisted_message_count") == 3
          and d.get("persisted_count_capped") is True
          and d.get("compaction_likely_occurred") is None, show(d))

    for compacted in (False, True):
        s = thinking_home(turns=2)
        if compacted:
            s.compact(keep=2)
        c = s.client()
        original = c.agents.messages.list
        def boundary_fails(**kw):
            if kw.get("order") == "asc":
                raise RuntimeError("synthetic boundary failure")
            return original(**kw)
        with mock.patch.object(c.agents.messages, "list", boundary_fails), \
             mock.patch.object(s, "client", return_value=c), \
             mock.patch.object(manage_router.logger, "disabled", True):
            d = wbc(s)
        check(f"G7 boundary failure, compacted={compacted}: preserve the page and its positive evidence",
              d.get("persisted_message_count") == (6 if compacted else 5)
              and d.get("persisted_count_capped") is True
              and d.get("compaction_likely_occurred") is (True if compacted else None), show(d))


def part_h() -> None:
    print("H — the Well-Being Center describes the fields it actually reads")
    page = (REPO / "being-manager.html").read_text(encoding="utf-8")
    memory = page.split("function renderConversationMemoryReadout(", 1)[1].split(
        "function renderCompactionReadout(", 1)[0]
    summary = page.split("function renderSummaryDisplayReadout(", 1)[1].split(
        "// ─── Context & Runtime:", 1)[0]
    check("H1 the persisted count label describes the main conversation scope",
          "Saved messages in the main conversation" in memory
          and "full saved history" not in memory)
    check("H2 eviction is described by context membership, not a count gap",
          "History outside live context" in memory and "live < persisted" not in memory)
    check("H3 summary explanation does not describe the identity signal as a count gap",
          "reports whether saved messages are outside live context" in summary
          and "live-vs-persisted count gap" not in summary)


def part_i() -> None:
    print("I — confirming review: invisible pages and optional card wiring")
    for scratch in (False, True):
        s = LettaStore()
        for i in range(50):
            s.add("user", text=f"synthetic main {i}")
        for _ in range(100):
            s.add("assistant", thread=SIDE_THREAD)
        for i in range(100):
            s.add("user", thread=SIDE_THREAD, text=f"synthetic visible tail {i}")
        with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
            root = Path(td)
            paths = [root / "pre.json", root / "post.json"]
            st.enter_context(mock.patch.object(restore_proof_capture, "Letta", lambda **_: s.client()))
            st.enter_context(mock.patch.object(restore_proof_capture, "load_env",
                                              lambda: {"LETTA_SERVER_PASSWORD": "synthetic"}))
            st.enter_context(mock.patch.object(restore_proof_capture, "BEINGS_ROOT", root))
            st.enter_context(mock.patch.object(restore_proof_capture, "_resolve_thread_cids", lambda *_: {}))
            st.enter_context(mock.patch.object(restore_proof_capture, "_all_passages", lambda *_: []))
            st.enter_context(mock.patch.object(restore_proof_capture, "_config_persisted", lambda *_: (50, False)))
            with contextlib.redirect_stdout(io.StringIO()):
                for index, path in enumerate(paths):
                    if index:
                        del s.rows[190:200]  # ten visible rows in the middle of the tail
                    restore_proof_capture.capture(
                        "synthetic", path, None, "http://invalid", agent_id=AGENT,
                        letta_base_url="http://scratch.invalid" if scratch else None,
                        letta_api_key="synthetic" if scratch else None)
                verdict = restore_proof_capture.compare(*paths, db_only=scratch)
            histories = [json.loads(p.read_text())["history"] for p in paths]
            mode = "scratch DB-only" if scratch else "full"
            check(f"I1 {mode}: invisible page leaves aggregate coverage unverified",
                  all(h.get("enumeration_complete") is False for h in histories),
                  f"captured={[h['stored_count_from_list'] for h in histories]}")
            check(f"I2 {mode}: omitted visible-tail loss cannot PASS restore proof",
                  verdict == 1, f"compare={verdict}")
            if scratch:
                check("I3 scratch captures actually omit the config cross-check",
                      all(h["config_persisted_count"] is None for h in histories))

    # Aggregate paging succeeds via interleaved side rows; main paging still
    # stops at its own invisible page, and a config lower bound cannot prove it.
    s = LettaStore()
    for _ in range(50):
        s.add("user")
    for _ in range(100):
        s.add("assistant")
        s.add("user", thread=SIDE_THREAD)
    for _ in range(100):
        s.add("user")
    # Reuse the capture fixture but feed SDK pages through its message-list seam.
    sdk_list = s.client().agents.messages.list
    code, h = _capture([], 50, config_capped=True,
                       message_list=lambda agent_id, **kw: sdk_list(agent_id=AGENT, **kw))
    check("I4 complete aggregate cannot certify an incomplete main enumeration",
          code == 0 and h.get("enumeration_complete") is True
          and h.get("main_enumeration_complete") is False
          and h["persisted_count_mismatch"] is True, str(h.get("main_enumeration_complete")))

    for boundary in ("invisible", "unavailable", "outside"):
        def listing(agent_id, **kw):
            if kw.get("order") == "desc":
                if boundary == "unavailable":
                    raise RuntimeError("synthetic boundary failure")
                return [] if boundary == "invisible" else [NS(id="synthetic-unseen")]
            return [NS(id="synthetic-visible", message_type="user_message", content="synthetic")]
        code, h = _capture([], 1, message_list=listing)
        check(f"I6 {boundary} newest boundary cannot verify either enumeration",
              code == 0 and h.get("enumeration_complete") is False
              and h.get("main_enumeration_complete") is False
              and h["persisted_count_mismatch"] is True)

    s = thinking_home(39)
    rows = s.client().agents.messages.list(agent_id=AGENT, limit=1000).items
    mids = s.in_context
    outcome = converse("card-horizon", in_context=mids, listing=lambda _: rows,
                       card_enabled=True)
    horizon = server.context_weather.oldest_in_context(rows, mids)
    check("I5 enabled card receives the dated converse history horizon",
          outcome.ok and not outcome.warnings and len(outcome.cards) == 1
          and f"In mind back to about {horizon}" in outcome.cards[0],
          f"cards={len(outcome.cards)} horizon_present="
          f"{bool(outcome.cards and 'In mind back to about' in outcome.cards[0])}")


def main() -> int:
    print("Probe — eviction truth (N8): identities, not list lengths")
    for part in (part_a, part_b, part_c, part_d, part_e, part_f, part_g, part_h, part_i, part_j):
        part()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{total} checks passed" if passed == total
          else f"{passed}/{total} passed — {total - passed} FAILED")
    for name, ok, _ in _results:
        if not ok:
            print(f"  FAILED: {name}")
    print("=" * 60)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
