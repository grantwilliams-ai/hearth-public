#!/usr/bin/env python3
"""Probe — SEC-001 per-run (caller-and-target) proxy scope (hermetic unit checks).

Locks the contract of the SEC-001 redesign: the Letta proxy permits a request
ONLY when the caller's per-run Bearer token resolves to the SAME agent the route
targets (caller-AND-target scope) OR the caller is the Steward (Bearer == the real
upstream password). So a Hands run bound to agent A can never reach agent B —
even while B has its own active run. Plus: leak-proof token registration and
per-being launch serialization in server._launch_hands.

Hermetic: no live Letta. Part 1 drives the proxy gate via a FastAPI TestClient
(with a confined fake httpx so the per-cid conversation routes resolve
deterministically). Part 2 imports server and exercises _launch_hands with its
launch-path helpers + subprocess.Popen stubbed.

Run:
    python probes/probe_sec001_proxy_scope_units.py

Cases:
  S01 CROSS-ACTIVE-AGENT (core fix): tokA->A and tokB->B both active; Bearer tokA
      ALLOWED on A's per-agent route, REFUSED on B's — both active at once
  S02 per-cid conversation routes scoped: tokA refused on B's cid (GET + POST) and
      on POST /v1/conversations/?agent_id=B; allowed on its own (GET cid, create)
  S03 lifecycle: register -> allowed, pop -> refused
  S04 Steward override on EMPTY token map allowed; a dummy/random Bearer refused
  S05 PRIV-002 preserved: no raw agent_id/cid in captured logs through these paths
  C01-C07 the conversation-id cache is BOUNDED and eviction never weakens the
      scope (closure audit 2026-10-09, S11 / "CID cache bound"): the door
      remembers at most 256 conversations, least recently USED first out; an
      evicted one is read again from Letta on demand (one read) and answers
      as before; a caller bound to A is refused B's conversation — turn and
      read — before eviction AND after B's entry is evicted and re-resolved,
      with nothing dispatched; B still reaches its own; a turn body naming
      another agent is refused against the re-resolved owner; an id Letta
      does not know is refused and never remembered
  C08-C09 (review of 2026-10-09, the missing contract cases) after eviction
      the owner's TURN is really dispatched — one resolution read, then the
      turn reaches Letta and its stream comes back; the next needs no read —
      while another being's caller is still refused; and a resolution read
      that FAILS (Letta unreachable, an error answer, a malformed answer)
      refuses read and turn, is not remembered, and recovers by itself when
      Letta does
  S06 leak-proof: a launch that fails AFTER Popen but BEFORE monitor-create pops
      the token (no leak) and kills the stray proc
  S07 per-being launch serialization: two concurrent _launch_hands for one being
      -> exactly one proceeds, the other 409 already_active; winner's token intact
  S09-S15 the agent list is scoped (P2-S2 = K18): two synthetic residents A and
      B; a caller bound to A gets ONLY A's row (Letta Code's ?limit=1 preflight
      still non-empty); B's id, name and system text never appear in A's answer,
      and the proxy never even reads B's row for A; a caller with no run scope
      gets 403 (fixed text + ref); the Steward override keeps today's full list;
      the cursors end the page (no endless auto-pagination); no raw id in a log
  S17 the Hands launch passes an allow-listed environment (P2-S10): a synthetic
      HEARTH_SECRET_SENTINEL in the parent env never reaches the cage launcher
  S18-S19 (fix round 3, Grok M2) the rows the caller gets — on the list and on
      GET /v1/agents/{id} — forward only allowed includes (agent.tools,
      agent.tags; never identities / managed_group / secrets, never the legacy
      include_relationships) and are scrubbed before they cross: B's id living
      only in A's identity / managed group / tool metadata never crosses, and no
      secret or tool environment does
  S20-S22 (fix round 4, Codex confirm 3 M1) the PATCH answer is the agent row
      (AgentState) too: the SAME sensitive row answered to a GET and to a
      no-op PATCH {} crosses scrubbed both ways; the Steward override's PATCH
      answer is relayed as is; a 2xx PATCH answer that is not the caller's
      own row is never relayed (502, fixed text + ref)
  D01 (review of 2026-10-09, finding 1) the REAL Hands door app
      (server.proxy_app) carries the proxy's plain-job drain in its shutdown
      handlers, and a full lifespan cycle of that app completes
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import types
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
from wire_answer import send_plain, turn_post, wire_answer  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import letta_proxy  # noqa: E402 — self-contained; no live Letta
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


A_AGENT = "agent-sec001-aaaa-1111-2222-333333333333"
B_AGENT = "agent-sec001-bbbb-4444-5555-666666666666"
CID_A = "conversation-aaaa-1111-2222-3333-444444444444"
CID_B = "conversation-bbbb-5555-6666-7777-888888888888"
STEWARD_PW = "steward-real-pw-DO-NOT-LEAK"

_results: list[tuple[str, bool, str]] = []
_all_log_lines: list[str] = []

# Probe-controlled per-run token map (token -> the one agent_id it may reach).
_tok: dict[str, str] = {}
_CID_AGENT = {CID_A: A_AGENT, CID_B: B_AGENT}


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _all_log_lines.append(record.getMessage())
        except Exception:
            _all_log_lines.append(str(record.msg))


# ── confined fake httpx for the conversation routes (resolve + plain forward) ──
class _FakeResp:
    def __init__(self, status=200, payload=None, content=b'{"ok":true}'):
        self.status_code = status
        self._payload = payload if payload is not None else {"ok": True}
        self.content = content
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._payload


class _FakeAC:
    """Stands in for httpx.AsyncClient for forward_plain + resolve_agent_id.
    GET /v1/conversations/{cid} -> {"agent_id": <map>}; POST create -> {"id": cid};
    any other forward -> 200. conversation_turn's streaming send is never reached
    in these tests (only its DENY path, which returns before any send)."""

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        cid = url.rstrip("/").split("/")[-1]
        return _FakeResp(200, {"agent_id": _CID_AGENT.get(cid)})

    async def request(self, method, url, content=None, headers=None):
        if method == "POST" and url.endswith("/v1/conversations/"):
            return _FakeResp(200, {"id": "conversation-new-9999"})
        return _FakeResp(200, {"ok": True})

    def build_request(self, method, url, content=None, headers=None):
        return types.SimpleNamespace(
            method=method, url=url, content=content, headers=headers)

    async def send(self, req, stream=False):
        return await send_plain(self, req)


def _build_client(*, holds_lease: bool = False) -> TestClient:
    """holds_lease (fix round 4): the lease stand-in hands out a real context
    manager, so a PATCH that passes the field policy reaches the fake upstream
    (the default stand-in hands out none: such a PATCH stops at the lease)."""
    logging.getLogger("hearth.letta_proxy").addHandler(_Capture())
    logging.getLogger("hearth.letta_proxy").setLevel(logging.DEBUG)

    def _turn_lease(name, holder, blocking=False):
        return contextlib.nullcontext() if holds_lease else None

    lease = types.SimpleNamespace(
        resolve_being=lambda aid: {A_AGENT: "wren", B_AGENT: "fox"}.get(aid),
        set_floor=lambda name: None,
        lease_busy=lambda name: False,
        turn_lease=_turn_lease,
        LeaseBusy=RuntimeError,
    )
    router = letta_proxy.create_letta_proxy_router(
        get_lock=lambda aid: asyncio.Lock(),
        strip_reminders=lambda s: s,
        upstream_base_url="http://127.0.0.1:9",
        upstream_password=STEWARD_PW,
        allowed_agent_ids=None,
        agent_for_token=lambda t: _tok.get(t),   # SEC-001 caller-and-target scope
        lease=lease,
    )
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _patch_system(c, agent, bearer=None):
    h = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    return c.patch(f"/v1/agents/{agent}", json={"system": "x"}, headers=h)


def run_gate_tests() -> None:
    c = _build_client()
    _tok.clear()
    _tok["tokA"] = A_AGENT
    _tok["tokB"] = B_AGENT      # BOTH runs active simultaneously

    # S01 — cross-active-agent: tokA reaches A, NOT B (the core fix)
    a_ok = _patch_system(c, A_AGENT, "tokA").status_code      # 403 = gate passed
    b_cross = _patch_system(c, B_AGENT, "tokA").status_code   # 405 = denied
    b_create = c.post("/v1/conversations/", params={"agent_id": B_AGENT},
                      headers={"Authorization": "Bearer tokA"}).status_code  # 403
    _record(
        "S01 cross-active-agent: tokA->A allowed, tokA->B refused",
        a_ok == 403 and b_cross == 405 and b_create == 403,
        f"A={a_ok}(403) B_patch={b_cross}(405) B_create={b_create}(403)",
    )
    try:
        nonascii = c.get(f"/v1/agents/{A_AGENT}",
                         headers={"Authorization": b"Bearer s\xe9cret"})
        nonascii_code = nonascii.status_code
    except Exception as exc:  # noqa: BLE001 — a raise is the defect
        nonascii_code = type(exc).__name__
    _record("P1 a non-ASCII bearer is not the Steward, not a crash",
            nonascii_code in (403, 405), f"code={nonascii_code}")

    # S02 — per-cid conversation routes scoped (confined fake httpx)
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", _FakeAC):
        hA = {"Authorization": "Bearer tokA"}
        hB = {"Authorization": "Bearer tokB"}
        get_cross = c.get(f"/v1/conversations/{CID_B}", headers=hA).status_code   # 403
        post_cross = c.post(f"/v1/conversations/{CID_B}/messages",
                            json={"messages": [{"role": "user", "content": "ok"}]},
                            headers=hA).status_code                               # 403
        get_own = c.get(f"/v1/conversations/{CID_B}", headers=hB).status_code     # 200 allow
        create_own = c.post("/v1/conversations/", params={"agent_id": A_AGENT},
                            headers=hA).status_code                               # 200 allow
    _record(
        "S02 per-cid conversation routes scoped",
        get_cross == 403 and post_cross == 403 and get_own == 200 and create_own == 200,
        f"get_cross={get_cross}(403) post_cross={post_cross}(403) "
        f"get_own={get_own}(200) create_own={create_own}(200)",
    )

    # S03 — lifecycle: register -> allowed, pop -> refused
    _tok.clear()
    _tok["tokC"] = A_AGENT
    allowed = _patch_system(c, A_AGENT, "tokC").status_code     # 403 gate passed
    _tok.pop("tokC", None)
    refused = _patch_system(c, A_AGENT, "tokC").status_code     # 405 denied
    _record(
        "S03 lifecycle register->allowed, pop->refused",
        allowed == 403 and refused == 405,
        f"allowed={allowed}(403) refused={refused}(405)",
    )

    # S04 — Steward override on EMPTY token map; dummy bearer refused
    _tok.clear()
    steward = _patch_system(c, A_AGENT, STEWARD_PW).status_code   # 403 override
    dummy = _patch_system(c, A_AGENT, "hearth-cage-dummy-key").status_code  # 405
    none_auth = _patch_system(c, A_AGENT).status_code            # 405 (no bearer)
    _record(
        "S04 Steward override (empty map) allowed; dummy/none refused",
        steward == 403 and dummy == 405 and none_auth == 405,
        f"steward={steward}(403) dummy={dummy}(405) none={none_auth}(405)",
    )

    # S05 — PRIV-002 preserved: no raw agent_id/cid in any captured log
    forbidden = [A_AGENT, B_AGENT, CID_A, CID_B]
    leaks = [ln for ln in _all_log_lines if any(x in ln for x in forbidden)]
    _record(
        "S05 PRIV-002 preserved: no raw id/cid in logs",
        not leaks,
        f"leaks={[ln[:50] for ln in leaks[:2]]}",
    )


# ── The conversation-id cache: bounded, and eviction never weakens the scope ──
# (closure audit 2026-10-09: S11 / "CID cache bound")
_CID_BOUND = 256    # the door's bound; letta_proxy says why at its cid cache


class _FakeTurnStream:
    """The upstream's answer to a dispatched turn: a two-frame SSE stream."""
    status_code = 200

    async def aiter_raw(self):
        yield b'data: {"message_type": "assistant_message", "content": "ok"}\n\n'
        yield b'data: {"message_type": "stop_reason", "stop_reason": "end_turn"}\n\n'

    async def aclose(self):
        pass


class _FakeConvAC(_FakeAC):
    """An upstream that knows its conversations. A create (POST
    /v1/conversations/?agent_id=X) answers a fresh id owned by X. The proxy's
    conversation -> agent resolution read (GET /v1/conversations/{cid}, the
    client's .get) answers the owner, or 404 for an id it does not know, and
    is RECORDED: a remembered conversation asks nothing, a forgotten one asks
    exactly once. Any other forward answers 200.

    `fail` makes that resolution read fail the way Letta can: "raise" (it
    cannot be reached), "500" (it answers an error), "malformed" (a 200 whose
    body is not a conversation). A TURN that is let through is dispatched as
    a short SSE stream; `turns` records each body that reached "Letta"."""
    owner: dict = {}
    resolved: list = []
    turns: list = []
    fail = None

    async def get(self, url, headers=None):
        cid = urlsplit(url).path.rstrip("/").split("/")[-1]
        _FakeConvAC.resolved.append(cid)
        if _FakeConvAC.fail == "raise":
            raise OSError("harness: Letta cannot be reached")
        if _FakeConvAC.fail == "500":
            return _FakeResp(500, {"detail": "harness: upstream error"})
        if _FakeConvAC.fail == "malformed":
            return _FakeResp(200, ["not", "a", "conversation"])
        aid = _FakeConvAC.owner.get(cid)
        return _FakeResp(200 if aid else 404, {"agent_id": aid})

    def build_request(self, method, url, content=None, headers=None):
        if turn_post(types.SimpleNamespace(method=method, url=url)):
            _FakeConvAC.turns.append(content)
        return types.SimpleNamespace(
            method=method, url=url, content=content, headers=headers)

    async def send(self, req, stream=False):
        if turn_post(req):
            return _FakeTurnStream()
        # The resolution read sends only upstream Authorization. The body
        # relay forwards the caller's headers, including the test client's
        # user-agent. Only the resolution read is counted.
        headers = getattr(req, "headers", None) or {}
        names = {str(key).lower() for key in headers}
        if getattr(req, "method", "") == "GET" and "user-agent" in names:
            return wire_answer(await self.request(
                "GET", str(getattr(req, "url", "")),
                headers=headers))
        return await send_plain(self, req)

    async def aclose(self):
        pass

    async def request(self, method, url, content=None, headers=None):
        parts = urlsplit(url)
        if method == "POST" and parts.path.endswith("/v1/conversations/"):
            cid = f"conversation-cid{len(_FakeConvAC.owner):04d}-1111-2222-333333333333"
            _FakeConvAC.owner[cid] = parse_qs(parts.query).get("agent_id", [None])[0]
            payload = {"id": cid}
            return _FakeResp(200, payload, json.dumps(payload).encode())
        return _FakeResp(200, {"ok": True})


def run_cid_cache_tests() -> None:
    hA = {"Authorization": "Bearer tokA"}
    hB = {"Authorization": "Bearer tokB"}

    def create(c, agent, headers):
        r = c.post("/v1/conversations/", params={"agent_id": agent}, headers=headers)
        try:
            return r.json().get("id") if r.status_code == 200 else None
        except ValueError:
            return None

    def read(c, cid, headers):
        return c.get(f"/v1/conversations/{cid}", headers=headers).status_code

    def turn(c, cid, headers, **extra):
        return c.post(f"/v1/conversations/{cid}/messages",
                      json={"messages": [{"role": "user", "content": "ok"}], **extra},
                      headers=headers)

    _tok.clear()
    _tok["tokA"] = A_AGENT
    _tok["tokB"] = B_AGENT      # BOTH runs active simultaneously

    # ── the bound, and which entry goes first ────────────────────────────────
    c = _build_client()
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", _FakeConvAC):
        _FakeConvAC.owner, _FakeConvAC.resolved = {}, []
        cids = [create(c, A_AGENT, hA) for _ in range(_CID_BOUND + 3)]
        made = all(cids) and len(set(cids)) == len(cids)
        # The 256 most recently used: remembered — reading them asks nothing.
        newest = {read(c, cid, hA) for cid in cids[3:]}
        asked_newest = list(_FakeConvAC.resolved)
        # The three older ones were dropped: the first is read again on demand.
        first = read(c, cids[0], hA)
        asked_first = list(_FakeConvAC.resolved)
        again = read(c, cids[0], hA)                 # remembered again
        asked_again = list(_FakeConvAC.resolved)
        # Remembering cids[0] dropped the least recently used one: cids[3].
        dropped = read(c, cids[3], hA)
        asked_dropped = list(_FakeConvAC.resolved)
        # A USE refreshes an entry: cids[5] is read, then one more conversation
        # is created — the one dropped is cids[6], not cids[5].
        kept = read(c, cids[5], hA)
        create(c, A_AGENT, hA)
        kept_again = read(c, cids[5], hA)
        asked_kept = list(_FakeConvAC.resolved)
        gone = read(c, cids[6], hA)
        asked_gone = list(_FakeConvAC.resolved)
    _record(
        f"C01 a create is remembered without a read, and the {_CID_BOUND} most "
        "recently used conversations stay remembered (reading them all asks "
        "Letta nothing)",
        made and newest == {200} and asked_newest == [],
        f"made={made} statuses={newest} resolution_reads={len(asked_newest)}",
    )
    _record(
        f"C02 the cache is BOUNDED at {_CID_BOUND}: an older conversation was "
        "dropped — it is read again from Letta on demand (exactly one read), "
        "answers 200 for its owner, and is remembered again",
        first == 200 and asked_first == [cids[0]]
        and again == 200 and asked_again == [cids[0]],
        f"first={first} reads_after_first={len(asked_first)} again={again} "
        f"reads_after_again={len(asked_again)}",
    )
    _record(
        "C03 the least recently USED entry goes first: remembering one more "
        "dropped exactly the oldest, and an entry that was just used outlives "
        "an older one when the next conversation arrives",
        dropped == 200 and asked_dropped == [cids[0], cids[3]]
        and kept == 200 and kept_again == 200 and asked_kept == [cids[0], cids[3]]
        and gone == 200 and asked_gone == [cids[0], cids[3], cids[6]],
        f"dropped={dropped} kept={kept}/{kept_again} gone={gone} "
        f"reads={[cids.index(x) for x in asked_gone if x in cids]}",
    )

    # ── eviction never weakens the scope ─────────────────────────────────────
    c = _build_client()
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", _FakeConvAC):
        _FakeConvAC.owner, _FakeConvAC.resolved = {}, []
        cid_b = create(c, B_AGENT, hB)              # B's own run makes its conversation
        cid_a = create(c, A_AGENT, hA)
        before = (turn(c, cid_b, hA).status_code, read(c, cid_b, hA),
                  read(c, cid_b, hB), read(c, cid_a, hA))
        asked_before = list(_FakeConvAC.resolved)

        def churn():                                 # A's own run fills the cache
            for _ in range(_CID_BOUND + 1):
                create(c, A_AGENT, hA)
            _FakeConvAC.resolved = []

        churn()                                      # cid_b and cid_a are dropped
        turn_after = turn(c, cid_b, hA)              # re-resolved by the TURN route
        asked_turn = list(_FakeConvAC.resolved)
        read_cached = read(c, cid_b, hA)             # remembered again: still refused
        asked_cached = list(_FakeConvAC.resolved)
        churn()                                      # dropped a second time
        read_after = read(c, cid_b, hA)              # re-resolved by the READ route
        asked_read = list(_FakeConvAC.resolved)
        own_b = read(c, cid_b, hB)                   # B itself, after all that
        own_a = read(c, cid_a, hA)                   # A's own, re-resolved
        asked_own = list(_FakeConvAC.resolved)
        foreign_body = turn(c, cid_a, hA, agent_id=B_AGENT)
        unknown = "conversation-unknown0-1111-2222-333333333333"
        _FakeConvAC.resolved = []
        ghost = [read(c, unknown, hA), read(c, unknown, hA),
                 turn(c, unknown, hA).status_code]
        asked_ghost = list(_FakeConvAC.resolved)
        cross_create = c.post("/v1/conversations/", params={"agent_id": B_AGENT},
                              headers=hA).status_code
    _record(
        "C04 before any eviction: a caller bound to A is refused B's "
        "conversation (turn 403, read 403); B reads its own, A its own; both "
        "were remembered from their creates (no resolution read)",
        bool(cid_a and cid_b) and before == (403, 403, 200, 200)
        and asked_before == [],
        f"before={before} resolution_reads={len(asked_before)}",
    )
    _record(
        "C05 after B's entry is EVICTED (A's own run made "
        f"{_CID_BOUND + 1} conversations): A's turn on B's conversation is "
        "resolved again from Letta (one read) and is STILL refused 403; the "
        "re-remembered entry refuses the read too; evicted a second time, the "
        "read route re-resolves it and refuses 403",
        turn_after.status_code == 403 and asked_turn == [cid_b]
        and read_cached == 403 and asked_cached == [cid_b]
        and read_after == 403 and asked_read == [cid_b],
        f"turn={turn_after.status_code} reads_after_turn={len(asked_turn)} "
        f"read_cached={read_cached} read_after_second_eviction={read_after} "
        f"reads={len(asked_read)}",
    )
    _record(
        "C06 after the evictions each caller still reaches its OWN conversation "
        "(B: 200; A: 200 after one more resolution read), and a turn on A's "
        "own conversation naming B's agent_id in its body is refused 403 "
        "against the re-resolved owner",
        own_b == 200 and own_a == 200 and asked_own == [cid_b, cid_a]
        and foreign_body.status_code == 403
        and "not this conversation's agent" in _detail(foreign_body),
        f"own_b={own_b} own_a={own_a} reads={len(asked_own)} "
        f"foreign_body={foreign_body.status_code}",
    )
    _record(
        "C07 an id Letta does not know is refused 403 on read and turn and is "
        "NEVER remembered (each request asks again); A still cannot create a "
        "conversation for B",
        ghost == [403, 403, 403] and asked_ghost == [unknown] * 3
        and cross_create == 403,
        f"ghost={ghost} reads={len(asked_ghost)} cross_create={cross_create}",
    )

    # ── after eviction a TURN is dispatched, not only a read (fix round 1) ───
    c = _build_client(holds_lease=True)     # a turn that is let through runs
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", _FakeConvAC):
        _FakeConvAC.owner, _FakeConvAC.resolved = {}, []
        _FakeConvAC.turns, _FakeConvAC.fail = [], None
        cid_a = create(c, A_AGENT, hA)
        cid_1, cid_2, cid_3 = (create(c, A_AGENT, hA) for _ in range(3))
        for _ in range(_CID_BOUND + 1):              # all four are dropped
            create(c, A_AGENT, hA)
        _FakeConvAC.resolved = []
        first = turn(c, cid_a, hA)                   # re-resolved, then SENT
        asked_first, sent_first = list(_FakeConvAC.resolved), len(_FakeConvAC.turns)
        second = turn(c, cid_a, hA)                  # remembered: sent, no read
        asked_second, sent_second = list(_FakeConvAC.resolved), len(_FakeConvAC.turns)
        foreign = turn(c, cid_a, hB)                 # B on A's conversation
        sent_foreign = len(_FakeConvAC.turns)

        # ── a resolution that FAILS, then recovers ───────────────────────────
        recovered = {}
        for mode, cid in (("raise", cid_1), ("500", cid_2), ("malformed", cid_3)):
            _FakeConvAC.resolved, _FakeConvAC.turns = [], []
            _FakeConvAC.fail = mode                  # Letta's read fails
            failed = (read(c, cid, hA), turn(c, cid, hA).status_code)
            asked_failed, sent_failed = (list(_FakeConvAC.resolved),
                                         len(_FakeConvAC.turns))
            _FakeConvAC.fail = None                  # ...and recovers
            ok_read = read(c, cid, hA)
            ok_turn = turn(c, cid, hA)
            recovered[mode] = (
                failed == (403, 403) and asked_failed == [cid, cid]
                and sent_failed == 0 and ok_read == 200
                and ok_turn.status_code == 200 and "stop_reason" in ok_turn.text
                and _FakeConvAC.resolved == [cid, cid, cid]
                and len(_FakeConvAC.turns) == 1)
        _FakeConvAC.fail = None
    _record(
        "C08 after eviction the owner's TURN is dispatched, not only a read: "
        "one resolution read, then the turn reaches Letta and its stream "
        "comes back (200); the next turn is sent with no read; another "
        "being's caller is still refused (403) and nothing of its is sent",
        bool(cid_a) and first.status_code == 200 and "stop_reason" in first.text
        and asked_first == [cid_a] and sent_first == 1
        and second.status_code == 200 and asked_second == [cid_a]
        and sent_second == 2 and foreign.status_code == 403 and sent_foreign == 2,
        f"first={first.status_code} reads={len(asked_first)} sent={sent_first} "
        f"second={second.status_code} reads={len(asked_second)} "
        f"sent={sent_second} foreign={foreign.status_code}",
    )
    _record(
        "C09 a resolution that FAILS (Letta unreachable, an error answer, a "
        "malformed answer) refuses the read and the turn (403, nothing sent) "
        "and is NOT remembered; when Letta recovers the same conversation "
        "reads 200 and its turn is dispatched — no restart, no stuck refusal",
        all(recovered.get(m) for m in ("raise", "500", "malformed")),
        f"recovered={recovered}",
    )
    _tok.clear()


# ── P2-S2 (K18): the agent LIST is scoped to the caller ─────────────────────
# Two synthetic residents. Each row carries its id, its name and a system text;
# none of B's three may ever appear in an answer to a caller bound to A.
A_NAME, B_NAME = "being-a-SENTINEL-name", "being-b-SENTINEL-name"
A_SYSTEM, B_SYSTEM = "SYSTEM-A-SENTINEL-text", "SYSTEM-B-SENTINEL-text"
A_SECRET, B_SECRET = "SECRET-A-ENV-SENTINEL-value", "SECRET-B-ENV-SENTINEL-value"


def _row(me: str, other: str, name: str, system: str, secret: str) -> dict:
    """A synthetic agent row as a by-id read can return it (fix round 3, Grok
    M2): the OTHER agent's id appears only inside nested relationships — an
    identity, a managed group (sleeptime is one), the deprecated group twin and
    a tool's metadata — and the server-side tool environment carries a secret."""
    return {
        "id": me, "name": name, "system": system,
        "tools": [{"id": "tool-sec001-x", "name": "t",
                   "metadata": {"agent_ids": [other]}}],
        "identities": [{"id": "identity-sec001-shared", "agent_ids": [me, other],
                        "block_ids": []}],
        "managed_group": {"id": "group-sec001", "agent_ids": [me, other],
                          "manager_agent_id": other, "manager_type": "sleeptime"},
        "multi_agent_group": {"id": "group-sec001-old", "agent_ids": [other]},
        "secrets": [{"key": "TOOL_TOKEN", "value": secret}],
        "tool_exec_environment_variables": [{"key": "TOOL_TOKEN", "value": secret}],
    }


_ROWS = {
    A_AGENT: _row(A_AGENT, B_AGENT, A_NAME, A_SYSTEM, A_SECRET),
    B_AGENT: _row(B_AGENT, A_AGENT, B_NAME, B_SYSTEM, B_SECRET),
}
_GHOST = "agent-sec001-gone-7777-8888-999999999999"   # bound, but deleted upstream
_B_MARKS = (B_AGENT, B_NAME, B_SYSTEM, B_SECRET)
_A_MARKS = (A_AGENT, A_NAME, A_SYSTEM, A_SECRET)
_STRIPPED_KEYS = ("identities", "managed_group", "multi_agent_group", "secrets",
                  "tool_exec_environment_variables", "agent_ids", "manager_agent_id")


class _FakeListAC:
    """The upstream for the list tests: GET /v1/agents/ answers EVERY row (what
    the old unscoped forward relayed); GET /v1/agents/{id} answers that row, or
    404. Every URL the proxy asks for is recorded."""
    urls: list[str] = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def _answer(self, url):
        _FakeListAC.urls.append(url)
        path = urlsplit(url).path
        if path.rstrip("/") == "/v1/agents":
            rows = list(_ROWS.values())
            return _FakeResp(200, rows, json.dumps(rows).encode())
        if path.startswith("/v1/agents/"):
            row = _ROWS.get(path.rsplit("/", 1)[-1])
            if row is None:
                return _FakeResp(404, {"detail": "nope"}, b'{"detail":"nope"}')
            return _FakeResp(200, row, json.dumps(row).encode())
        return _FakeResp(200, {"ok": True})

    async def get(self, url, headers=None, **kw):
        return self._answer(url)

    async def request(self, method, url, content=None, headers=None, **kw):
        return self._answer(url)

    def build_request(self, method, url, content=None, headers=None):
        return types.SimpleNamespace(
            method=method, url=url, content=content, headers=headers)

    async def send(self, req, stream=False):
        return await send_plain(self, req)


def _ids(resp) -> list | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, list):
        return None
    return [r.get("id") for r in body if isinstance(r, dict)]


def _detail(resp) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    return str(body.get("detail", "")) if isinstance(body, dict) else ""


def _scrubbed(resp) -> bool:
    """No secret, and none of the stripped relationship keys, at any depth;
    the caller's own row otherwise intact."""
    text = resp.text
    try:
        body = resp.json()
    except ValueError:
        return False
    rows = body if isinstance(body, list) else [body]
    own_ok = all(isinstance(r, dict) and r.get("name") in (A_NAME, B_NAME)
                 and r.get("system") in (A_SYSTEM, B_SYSTEM)
                 and isinstance(r.get("tools"), list) for r in rows)
    return (own_ok and A_SECRET not in text and B_SECRET not in text
            and not any(f'"{k}"' in text for k in _STRIPPED_KEYS))


def run_list_scope_tests() -> None:
    c = _build_client()
    _tok.clear()
    _tok["tokA"] = A_AGENT
    _tok["tokB"] = B_AGENT
    _tok["tokGhost"] = _GHOST
    hA = {"Authorization": "Bearer tokA"}
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", _FakeListAC):
        _FakeListAC.urls = []
        first = c.get("/v1/agents/", params={"limit": 1}, headers=hA)
        a_urls = list(_FakeListAC.urls)
        whole = c.get("/v1/agents/", headers=hA)
        b_own = c.get("/v1/agents/", headers={"Authorization": "Bearer tokB"})
        after_own = c.get("/v1/agents/", params={"after": A_AGENT}, headers=hA)
        before_own = c.get("/v1/agents/", params={"before": A_AGENT}, headers=hA)
        zero = c.get("/v1/agents/", params={"limit": 0}, headers=hA)
        ghost = c.get("/v1/agents/", params={"limit": 1},
                      headers={"Authorization": "Bearer tokGhost"})
        _FakeListAC.urls = []
        # Fix round 3 (Grok M2): includes that would embed another agent or a
        # secret, and the legacy include_relationships, beside an allowed one.
        shaped = c.get("/v1/agents/", params=[
            ("include", "agent.tools"), ("include", "agent.identities"),
            ("include", "agent.managed_group"), ("include", "agent.secrets"),
            ("include_relationships", "identities"), ("name", B_NAME)],
            headers=hA)
        shaped_urls = list(_FakeListAC.urls)
        _FakeListAC.urls = []
        by_id = c.get(f"/v1/agents/{A_AGENT}", params=[
            ("include", "agent.secrets"), ("include", "agent.identities"),
            ("include", "agent.tags"), ("include_relationships", "identities")],
            headers=hA)
        by_id_urls = list(_FakeListAC.urls)
        refused = {
            "no bearer": c.get("/v1/agents/", params={"limit": 1}),
            "the cage's dummy key": c.get(
                "/v1/agents/", headers={"Authorization": "Bearer hearth-cage-dummy-key"}),
            "an ended run's token": c.get(
                "/v1/agents/", headers={"Authorization": "Bearer tokEnded"}),
        }
        steward = c.get("/v1/agents/", params={"limit": 50},
                        headers={"Authorization": f"Bearer {STEWARD_PW}"})

    _record(
        "S09 a caller bound to A: ?limit=1 answers 200 with exactly A's row (the "
        "Letta Code preflight stays non-empty); B's id, name and system text are "
        "nowhere in the answer",
        first.status_code == 200 and _ids(first) == [A_AGENT]
        and not any(m in first.text for m in _B_MARKS),
        f"status={first.status_code} ids={_ids(first)} "
        f"b_leak={[m for m in _B_MARKS if m in first.text]}",
    )
    _record(
        "S10 the whole list for A is [A]; for B it is [B] — each caller sees only "
        "itself",
        _ids(whole) == [A_AGENT] and not any(m in whole.text for m in _B_MARKS)
        and _ids(b_own) == [B_AGENT] and not any(m in b_own.text for m in _A_MARKS),
        f"A={_ids(whole)} B={_ids(b_own)}",
    )
    a_paths = [urlsplit(u).path for u in a_urls]
    _record(
        "S11 the proxy never even READS B's row for A (no list-all, no B fetch)",
        a_paths and all(p.rstrip("/") != "/v1/agents" for p in a_paths)
        and not any(B_AGENT in u for u in a_urls),
        f"urls={a_paths}",
    )
    refused_ok = all(
        r.status_code == 403
        and _detail(r).startswith("letta_proxy:") and "(ref: " in _detail(r)
        and not any(m in r.text for m in _A_MARKS + _B_MARKS)
        for r in refused.values())
    _record(
        "S12 a caller with no run scope (no bearer, the dummy key, an ended run's "
        "token) gets 403 with fixed text + ref and no row",
        refused_ok,
        "; ".join(f"{k}={r.status_code}" for k, r in refused.items()),
    )
    steward_q = [parse_qs(urlsplit(u).query) for u in _FakeListAC.urls
                 if urlsplit(u).path.rstrip("/") == "/v1/agents"]
    _record(
        "S13 the Steward override keeps today's behaviour: the upstream list, "
        "unfiltered, with the Steward's own query",
        steward.status_code == 200 and _ids(steward) == [A_AGENT, B_AGENT]
        and {"limit": ["50"]} in steward_q,
        f"status={steward.status_code} ids={_ids(steward)} q={steward_q}",
    )
    _record(
        "S14 the cursors end the scoped page (after/before its only row -> []) "
        "and limit=0 -> []; a bound agent deleted upstream lists as []",
        _ids(after_own) == [] and _ids(before_own) == [] and _ids(zero) == []
        and ghost.status_code == 200 and _ids(ghost) == [],
        f"after={_ids(after_own)} before={_ids(before_own)} zero={_ids(zero)} "
        f"ghost={ghost.status_code}/{_ids(ghost)}",
    )
    shaped_q = [parse_qs(urlsplit(u).query) for u in shaped_urls]
    _record(
        "S16 only an allowed include (agent.tools) travels to the caller's own "
        "read — agent.identities / managed_group / secrets and the legacy "
        "include_relationships are dropped; a row-choosing filter (name=<B's "
        "name>) is not forwarded and finds no B",
        _ids(shaped) == [A_AGENT] and shaped_q == [{"include": ["agent.tools"]}]
        and not any(m in shaped.text for m in _B_MARKS),
        f"ids={_ids(shaped)} q={shaped_q}",
    )

    _record(
        "S18 every scoped answer is scrubbed before it crosses: no identities, "
        "managed group, group twin, secrets or tool environment, and no nested "
        "agent_ids / manager_agent_id — the other agent's id that lives only "
        "there never crosses; the caller's own row is otherwise intact",
        all(_scrubbed(r) for r in (first, whole, b_own, shaped)),
        f"first={_scrubbed(first)} whole={_scrubbed(whole)} "
        f"b_own={_scrubbed(b_own)} shaped={_scrubbed(shaped)}",
    )
    by_id_q = [parse_qs(urlsplit(u).query) for u in by_id_urls]
    _record(
        "S19 GET /v1/agents/{own id} takes the same rules: only an allowed include "
        "(agent.tags) is forwarded, and the row is scrubbed (no B id, no secret, "
        "no relationship keys)",
        by_id.status_code == 200 and isinstance(by_id.json(), dict)
        and by_id.json().get("id") == A_AGENT
        and by_id_q == [{"include": ["agent.tags"]}]
        and not any(m in by_id.text for m in _B_MARKS) and _scrubbed(by_id),
        f"status={by_id.status_code} q={by_id_q} "
        f"b_leak={[m for m in _B_MARKS if m in by_id.text]} "
        f"scrubbed={_scrubbed(by_id)}",
    )
    leaks = [ln for ln in _all_log_lines
             if any(x in ln for x in (A_AGENT, B_AGENT, _GHOST))]
    _record(
        "S15 PRIV-002 on the list route: no raw agent id in any log line",
        not leaks, f"leaks={[ln[:60] for ln in leaks[:2]]}",
    )
    _tok.clear()


# ── Fix round 4 (Codex confirm 3, M1): the PATCH answer is the row too ──
class _FakeOtherRowAC(_FakeListAC):
    """An upstream whose PATCH answer is not the caller's row (B's row)."""

    async def request(self, method, url, content=None, headers=None, **kw):
        _FakeListAC.urls.append(url)
        row = _ROWS[B_AGENT]
        return _FakeResp(200, row, json.dumps(row).encode())


def run_patch_answer_tests() -> None:
    c = _build_client(holds_lease=True)
    _tok.clear()
    _tok["tokA"] = A_AGENT
    hA = {"Authorization": "Bearer tokA"}
    start = len(_all_log_lines)
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", _FakeListAC):
        _FakeListAC.urls = []
        got = c.get(f"/v1/agents/{A_AGENT}", headers=hA)
        patched = c.patch(f"/v1/agents/{A_AGENT}", json={}, headers=hA)
        sent = [u for u in _FakeListAC.urls]
        steward = c.patch(f"/v1/agents/{A_AGENT}", json={},
                          headers={"Authorization": f"Bearer {STEWARD_PW}"})
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", _FakeOtherRowAC):
        wrong = c.patch(f"/v1/agents/{A_AGENT}", json={}, headers=hA)

    def _json(resp):
        try:
            return resp.json()
        except ValueError:
            return None

    _record(
        "S20 agent reads stay scrubbed; a run's empty PATCH is refused before upstream",
        got.status_code == 200 and _scrubbed(got) and patched.status_code == 403
        and not any(m in patched.text for m in _B_MARKS) and len(sent) == 1,
        f"get={got.status_code} patch={patched.status_code} upstream_calls={len(sent)}",
    )
    _record(
        "S21 the Steward override's PATCH answer is relayed as is (today's "
        "behaviour)",
        steward.status_code == 200 and _json(steward) == _ROWS[A_AGENT],
        f"status={steward.status_code} as_is={_json(steward) == _ROWS[A_AGENT]}",
    )
    leaks = [ln for ln in _all_log_lines[start:]
             if any(x in ln for x in (A_AGENT, B_AGENT, A_SECRET, B_SECRET))]
    _record(
        "S22 a run PATCH is refused before any other row can be obtained; no raw id "
        "or secret in any log line of S20-S22",
        wrong.status_code == 403
        and "(ref: " in _detail(wrong)
        and not any(m in wrong.text for m in _B_MARKS) and not leaks,
        f"status={wrong.status_code} detail={_detail(wrong)[:60]!r} "
        f"b_leak={[m for m in _B_MARKS if m in wrong.text]} "
        f"log_leaks={[ln[:60] for ln in leaks[:2]]}",
    )
    _tok.clear()


# ── Part 2: server._launch_hands leak-proofing + serialization ──
class _StubStdin:
    # SEC-002: _launch_hands now feeds the prompt to proc.stdin then closes it.
    def write(self, b):
        return len(b)

    def close(self):
        pass


class _FakeProc:
    def __init__(self):
        self.pid = os.getpid()      # a real, alive pid so hands_active_from_control is True
        self.killed = False
        self.stdin = _StubStdin()   # SEC-002: launcher writes the prompt here

    def poll(self):
        return None                 # "alive"

    def kill(self):
        self.killed = True

    def wait(self):
        return 0


async def _run_launch_tests() -> None:
    import server  # noqa: E402 — lazy Letta client; offline-safe import
    import manage_router  # noqa: E402 — GPT-NEW-002 identity seam (patched below)

    BEING = "hearth-probe-sec001x"
    AGENT = "agent-sec001-launch-aaaa-bbbb-cccccccccccc"

    def _common_patches(stack, control_store, write_fn, popen_fn, monitor_fn):
        stack.enter_context(mock.patch.object(
            server, "_hands_resolve_manifest", lambda b: ({"agent_id": AGENT}, True)))
        stack.enter_context(mock.patch.object(
            server, "_hands_eligibility", lambda cfg, isp: (True, "active")))
        stack.enter_context(mock.patch.object(
            server, "hands_enabled", lambda cfg: (True, "default")))
        stack.enter_context(mock.patch.object(server, "hands_preflight", lambda b: {}))
        stack.enter_context(mock.patch.object(server, "hands_preflight_ok", lambda pf: True))
        stack.enter_context(mock.patch.object(
            server, "read_hands_control", lambda b: control_store.get(b, {})))
        # GPT-NEW-002: the Part-2 fake process (pid=os.getpid(), not a real cage)
        # can't satisfy the new pid+starttime+cage-cmdline identity check, so the
        # already-active launch guard's hands_active_from_control would read the
        # written control as NOT ours. These tests exercise launch SERIALIZATION,
        # not identity, so stub the identity predicate True for the fake run.
        stack.enter_context(mock.patch.object(
            manage_router, "_hands_proc_is_ours", lambda *a, **k: True))
        stack.enter_context(mock.patch.object(server, "_write_hands_record", write_fn))
        stack.enter_context(mock.patch.object(
            server, "hands_runs_dir", lambda b: Path(_TMP) / b))
        stack.enter_context(mock.patch.object(server.subprocess, "Popen", popen_fn))
        if monitor_fn is not None:
            stack.enter_context(mock.patch.object(server, "_hands_monitor", monitor_fn))

    import tempfile
    from contextlib import ExitStack
    global _TMP
    _TMP = tempfile.mkdtemp(prefix="sec001-probe-")

    # S06 — leak-proof: launch fails AFTER Popen, BEFORE monitor-create -> token
    # popped + stray proc killed. Force a NON-OSError from the record write (which
    # the inner try only catches for OSError) so it propagates to the BaseException
    # guard -> proc.kill() + finally pops the token.
    server._hands_run_tokens.clear()
    fake_proc = _FakeProc()

    def _raise_write(b, rid, rec):
        raise ValueError("forced post-Popen failure")

    with ExitStack() as stack:
        _common_patches(stack, {}, _raise_write, lambda *a, **k: fake_proc, None)
        raised = False
        try:
            await server._launch_hands(BEING, direction="", label="")
        except ValueError:
            raised = True
    _record(
        "S06 leak-proof: post-Popen failure pops token + kills proc",
        raised and not server._hands_run_tokens and fake_proc.killed,
        f"raised={raised} tokens={len(server._hands_run_tokens)} killed={fake_proc.killed}",
    )

    # S07 — per-being launch serialization: two concurrent launches, same being.
    server._hands_run_tokens.clear()
    control_store: dict = {}

    def _store_write(b, rid, rec):
        control_store[b] = rec      # marks the being active (status running, pid alive)

    async def _noop_monitor(*a, **k):
        return                      # don't pop/overwrite during the test

    with ExitStack() as stack:
        _common_patches(stack, control_store, _store_write,
                        lambda *a, **k: _FakeProc(), _noop_monitor)
        r1, r2 = await asyncio.gather(
            server._launch_hands(BEING, direction="", label=""),
            server._launch_hands(BEING, direction="", label=""),
        )
    oks = [r for r in (r1, r2) if r.get("ok")]
    losers = [r for r in (r1, r2) if not r.get("ok")]
    winner_token_ok = (len(server._hands_run_tokens) == 1
                       and list(server._hands_run_tokens.values()) == [AGENT])
    _record(
        "S07 same-being double-launch serialized (one wins, one 409)",
        len(oks) == 1 and len(losers) == 1
        and losers[0].get("error") == "already_active"
        and losers[0].get("status") == 409
        and winner_token_ok,
        f"oks={len(oks)} loser={losers[0].get('error')}/{losers[0].get('status')} "
        f"winner_token_ok={winner_token_ok}",
    )
    server._hands_run_tokens.clear()

    # S17 — P2-S10: the cage launcher gets an ALLOW-LISTED environment, never
    # the server's whole one. Synthetic sentinels stand in for what a server
    # environment could carry (a secret, the upstream password's variable).
    cap: dict = {}

    def _capture_popen(*a, **k):
        cap["env"] = dict(k.get("env") or {})
        return _FakeProc()

    parent_env = {"HEARTH_SECRET_SENTINEL": "sentinel-S10-DO-NOT-PASS",
                  "LETTA_SERVER_PASSWORD": "pw-S10-DO-NOT-PASS",
                  "PATH": "/usr/bin:/bin", "HOME": "/home/core",
                  "LANG": "C.UTF-8"}
    with ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, parent_env))
        _common_patches(stack, {}, lambda b, rid, rec: None, _capture_popen,
                        _noop_monitor)
        res = await server._launch_hands(BEING, direction="", label="")
    env = cap.get("env", {})
    _record(
        "S17 P2-S10 the cage launch env is an allow-list: PATH/HOME/LANG and the "
        "run's own token + agent pass; HEARTH_SECRET_SENTINEL and the password "
        "variable never reach the child",
        bool(res.get("ok")) and "HEARTH_SECRET_SENTINEL" not in env
        and "LETTA_SERVER_PASSWORD" not in env
        and not any("DO-NOT-PASS" in str(v) for v in env.values())
        and env.get("PATH") == "/usr/bin:/bin" and env.get("HOME") == "/home/core"
        and env.get("LANG") == "C.UTF-8"
        and env.get("HEARTH_HANDS_AGENT_ID") == AGENT
        and env.get("HEARTH_HANDS_TOKEN") in server._hands_run_tokens,
        f"ok={res.get('ok')} sentinel_passed={'HEARTH_SECRET_SENTINEL' in env} "
        f"password_var_passed={'LETTA_SERVER_PASSWORD' in env} n_vars={len(env)}",
    )
    server._hands_run_tokens.clear()


def run_argv_absence_test() -> None:
    """S08 — the regression guard for exactly what Codex caught: the per-run token
    must reach the cage env-to-env (bwrap --args FD), NEVER on argv (SEC-002)."""
    import hands_cage  # scripts/ is on sys.path
    SENT = "sentinel-RUNTOKEN-xyz-DO-NOT-LEAK"

    argv = hands_cage._build_bwrap_argv(
        args_fd=7,
        chamber=Path("/x/Chamber"), lattice=Path("/x/Lattice"),
        memory=Path("/x/Memory"), home=Path("/tmp/home"),
        bridge_dir=Path("/tmp/br"), cage_boot="boot",
        command=["bash", "-c", "echo"],
    )
    payload = hands_cage._args_fd_payload(SENT)

    token_on_argv = any(SENT in str(a) for a in argv)
    args_fd_ref = "--args" in argv and "7" in argv
    key_value_on_argv = "LETTA_API_KEY" in argv     # the setenv triple moved to the fd
    payload_carries = (SENT.encode() in payload and b"LETTA_API_KEY" in payload)

    # _api_key sources the token from HEARTH_HANDS_TOKEN env, else the constant dummy.
    with mock.patch.dict(os.environ, {"HEARTH_HANDS_TOKEN": SENT}):
        k_env = hands_cage._api_key()
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("HEARTH_HANDS_TOKEN", None)
        k_dummy = hands_cage._api_key()

    _record(
        "S08 per-run token NOT on argv (delivered via bwrap --args fd)",
        not token_on_argv and args_fd_ref and not key_value_on_argv
        and payload_carries and k_env == SENT and k_dummy == hands_cage.DUMMY_KEY,
        f"token_on_argv={token_on_argv} args_fd_ref={args_fd_ref} "
        f"key_on_argv={key_value_on_argv} payload_ok={payload_carries} "
        f"env_src={k_env == SENT} dummy_src={k_dummy == hands_cage.DUMMY_KEY}",
    )


def run_door_shutdown_wiring() -> None:
    """D01 — the REAL Hands door (server.proxy_app, as server.py composes it)
    carries the proxy's plain-job drain: uvicorn sends that app its lifespan
    shutdown after waiting for the open requests, and that is when a PATCH or
    recompile already sent to Letta must be waited for (review of 2026-10-09,
    finding 1; the drain itself is pinned in test_letta_proxy_spine H5)."""
    import server  # noqa: E402 — imported by the launch tests above

    async def cycle() -> list:
        to_app: asyncio.Queue = asyncio.Queue()
        from_app: asyncio.Queue = asyncio.Queue()
        task = asyncio.create_task(server.proxy_app(
            {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"},
             "state": {}}, to_app.get, from_app.put))
        seen = []
        for message in ("lifespan.startup", "lifespan.shutdown"):
            await to_app.put({"type": message})
            seen.append((await asyncio.wait_for(from_app.get(), 10))["type"])
        await asyncio.wait_for(task, 10)
        return seen

    names = [getattr(h, "__name__", "")
             for h in server.proxy_app.router.on_shutdown]
    try:
        seen = asyncio.run(cycle())
    except Exception as e:  # noqa: BLE001 — the failure IS the observation
        seen = [f"{type(e).__name__}"]
    _record(
        "D01 the real Hands door app runs the proxy's plain-job drain at its "
        "lifespan shutdown (the handler is on server.proxy_app, and a full "
        "startup/shutdown cycle of that app completes)",
        "drain_plain_owners" in names
        and seen == ["lifespan.startup.complete", "lifespan.shutdown.complete"],
        f"shutdown_handlers={names} lifespan={seen}",
    )


def run() -> None:
    run_gate_tests()
    # H4R2: a run token may make only a few conversations (the real client makes
    # one). The cache-bound cases fill the cache with hundreds of creates from one
    # token, so the cap is lifted for them alone; the cap itself is pinned in
    # probes/probe_hands_request_shapes_units.py.
    with mock.patch.object(letta_proxy, "_MAX_CREATES_PER_TOKEN", 10 ** 6):
        run_cid_cache_tests()
    run_list_scope_tests()
    run_patch_answer_tests()
    run_argv_absence_test()
    asyncio.run(_run_launch_tests())
    run_door_shutdown_wiring()


def main() -> int:
    print("Probe — SEC-001 per-run (caller-and-target) proxy scope (hermetic units)")
    run()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print()
    if passed == total:
        print(f"ALL {total} CHECKS PASSED")
        return 0
    print(f"{passed}/{total} passed — {total - passed} FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
