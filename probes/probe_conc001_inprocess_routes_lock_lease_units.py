#!/usr/bin/env python3
"""Probe — CONC-B/C + CONC-D: every gated apply route in manage_router now
routes its LIVE mutation through the shared _guarded_mutation helper
(hold_lease=True).

Hermetic backend unit test (no Letta, no real entity, no /mnt/vault writes):
build create_manage_router(...) with a stub client, an INJECTED get_lock, and an
INJECTED lease bundle, driven over a FastAPI TestClient. Same harness family as
probes/probe_conc001_mutation_lock_lease_units.py (which covers model/runtime);
this one covers the three routes CONC-B/C converted:

  - capability_apply   (was NO lock at all)   -> holder "capability-apply"
  - system_apply       (was .locked()-only)   -> holder "system-apply"
  - context_window_apply (was .locked()-only) -> holder "context-window-apply"

and the eight CONC-D converted (each was .locked()-only, no lease):

  - block_apply             -> holder "block-apply"
  - block_create_apply      -> holder "block-create"
  - block_metadata_apply    -> holder "block-metadata"
  - _tool_op (via tools/attach; ONE guard covers attach/detach/repair/
    ensure-standard)        -> holder "tool-op"
  - _sleeptime_op (via sleeptime/apply; ONE guard covers apply/disable/
    repair)                 -> holder "sleeptime-op"
  - compaction_apply        -> holder "compaction-apply"
  - compaction_prompt_apply -> holder "compaction-prompt"
  - compaction_manual_apply -> holder "compaction-manual"

and the Steward's switch for autonomous Sessions (2026-10-09, pre-move-in
close-out N6) — a manifest-only flag, guarded like the rest:

  - autonomous_sessions_apply -> holder "autonomous-sessions-apply" (its live
    mutation is the manifest write; the stub client raises on ANY Letta touch)

Per route, the brief's matrix:
  1. lock busy   -> sanitized 409, NO live mutation, lock never acquired.
  2. lease busy  -> sanitized 409, NO live mutation, lock acquired+released,
                    turn_lease never entered.
  3. free        -> 200; the live mutation ran; the route entered turn_lease with
                    the CORRECT holder; lock + lease both released after; the
                    route's success fields (spec "expect") read back unchanged.
  G. graceful degrade -> no get_lock + no lease injected still applies (200),
                    same unchanged success fields.
Plus: the standalone .locked() check was removed from every converted route (the
busy-409 is now the unified _busy_409 shape, not the old "cannot edit mid-turn"),
and a leak scan (the stub agent_id never appears in any response body).
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO))

import being_config        # noqa: E402
import manage_router       # noqa: E402
import apply_capabilities  # noqa: E402
import tool_manager        # noqa: E402
import sleeptime_manager   # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import yaml  # noqa: E402

AGENT_ID = "agent-SECRET-DO-NOT-LEAK-CONCBC"
BEING = "anya"

BUSY_DETAIL = (f"cannot apply while {BEING} is active (mid-turn, in a session, "
               "held by Orchestra, or mid Hands turn) — try again in a moment")

_results: list[tuple[str, bool, str]] = []
_LEAK_NEEDLES: list[str] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


# ── the two real guards (same shapes as the model/runtime probe) ────────────
class FakeLock:
    """The asyncio.Lock surface the guard uses: .locked(), then acquire() /
    release() — since integration review I1 the guard hands the lock to one
    owned job, which releases it when the job ends (no `async with` in the
    request coroutine). The async context manager is kept for other routes."""

    def __init__(self, locked: bool = False) -> None:
        self._locked = locked
        self.acquire_count = 0
        self.release_count = 0

    def locked(self) -> bool:
        return self._locked

    async def acquire(self):
        self._locked = True
        self.acquire_count += 1
        return True

    def release(self) -> None:
        self._locked = False
        self.release_count += 1

    async def __aenter__(self):
        self._locked = True
        self.acquire_count += 1
        return self

    async def __aexit__(self, *exc):
        self._locked = False
        self.release_count += 1
        return False


class FakeLeaseBusy(Exception):
    pass


class FakeLease:
    def __init__(self, busy: bool = False, expected_holder: str = "") -> None:
        self._busy = busy
        self._holder = expected_holder
        self.held = False
        self.busy_checks = 0
        self.enter_count = 0
        self.exit_count = 0
        self.LeaseBusy = FakeLeaseBusy

    def lease_busy(self, name: str) -> bool:
        self.busy_checks += 1
        return self._busy

    @contextmanager
    def turn_lease(self, name, holder, *, blocking=False, **kw):
        assert holder == self._holder, f"holder {holder!r} != {self._holder!r}"
        assert blocking is False
        self.held = True
        self.enter_count += 1
        try:
            yield
        finally:
            self.held = False
            self.exit_count += 1


# ── per-route stub clients (each reaches its mutation through the gates) ─────
class _Emb:
    def model_dump(self, mode=None):
        return {"model": "emb-stub"}


class _Tool:
    def __init__(self, tid, name):
        self.id = tid
        self.name = name


class _CapClient:
    """capability_apply: before=[] (nothing attached); registry has the
    web_search tools; attach/detach record the live mutation."""
    def __init__(self):
        self.mutations = []
        outer = self

        class _AgTools:
            def list(self, agent_id=None, limit=None):
                return []                       # before + after both empty
            def attach(self, tool_id, agent_id=None):
                outer.mutations.append(("attach", tool_id))
            def detach(self, tool_id, agent_id=None):
                outer.mutations.append(("detach", tool_id))

        class _Agents:
            tools = _AgTools()

        class _Reg:
            def list(self):
                return [_Tool("t-web", "web_search"),
                        _Tool("t-fetch", "read_webpage")]

            def upsert(self, source_code=None, **kwargs):
                # the web capability registers its page reader before attaching it
                return _Tool("t-fetch", "read_webpage")

        self.agents = _Agents()
        self.tools = _Reg()


class _LLM:
    def __init__(self, cw=32000):
        self.handle = "m1"
        self.model = "m1"
        self.context_window = cw
        self.temperature = 0.7
        self.max_tokens = 4096
        self.max_reasoning_tokens = 1024
        self.enable_reasoner = False
        self.reasoning_effort = None
        self.put_inner_thoughts_in_kwargs = False
        self.parallel_tool_calls = False

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "context_window": self.context_window,
                "temperature": self.temperature, "max_tokens": self.max_tokens,
                "max_reasoning_tokens": self.max_reasoning_tokens,
                "enable_reasoner": self.enable_reasoner,
                "reasoning_effort": self.reasoning_effort,
                "put_inner_thoughts_in_kwargs": self.put_inner_thoughts_in_kwargs,
                "parallel_tool_calls": self.parallel_tool_calls}


class _SysState:
    def __init__(self, system="OLD"):
        self.system = system
        self.llm_config = _LLM()
        self.embedding_config = _Emb()


class _SysClient:
    """system_apply: retrieve returns state; update(system=) records + swaps."""
    def __init__(self):
        self.mutations = []
        self.state = _SysState("OLD")
        outer = self

        class _Agents:
            def retrieve(self, agent_id=None):
                return outer.state
            def update(self, agent_id=None, system=None, llm_config=None):
                outer.mutations.append(("update", system))
                if system is not None:
                    outer.state = _SysState(system=system)

        self.agents = _Agents()


class _CwState:
    def __init__(self, cw=32000):
        self.llm_config = _LLM(cw=cw)
        self.embedding_config = _Emb()


class _CwClient:
    """context_window_apply: retrieve returns state; update(llm_config=) records
    + swaps; models.list()=[] (model_max comes via the patched verdict)."""
    def __init__(self):
        self.mutations = []
        self.state = _CwState(32000)
        outer = self

        class _Agents:
            def retrieve(self, agent_id=None):
                return outer.state
            def update(self, agent_id=None, llm_config=None):
                outer.mutations.append(("update", llm_config))
                if llm_config is not None:
                    outer.state = _CwState(cw=llm_config["context_window"])

        class _Models:
            def list(self):
                return []

        self.agents = _Agents()
        self.models = _Models()


# ── CONC-D stub clients ──────────────────────────────────────────────────────
class _Block:
    def __init__(self, label="notes", value="OLD", limit=2000,
                 read_only=False, description="d"):
        self.label = label
        self.value = value
        self.limit = limit
        self.read_only = read_only
        self.description = description


class _BlockClient:
    """block_apply + block_metadata_apply: one attached block ('notes');
    blocks.update records the live mutation and applies value/metadata kwargs
    so the read-back sees the change."""
    def __init__(self):
        self.mutations = []
        self.block = _Block()
        outer = self

        class _AgBlocks:
            def list(self, agent_id=None):
                return [outer.block]

            def update(self, agent_id=None, block_label=None, value=None, **kw):
                outer.mutations.append(("update", block_label))
                if value is not None:
                    outer.block.value = value
                for k, v in kw.items():
                    setattr(outer.block, k, v)

        class _Agents:
            blocks = _AgBlocks()

        self.agents = _Agents()


class _BlockCreateClient:
    """block_create_apply: no blocks attached; blocks.create + agents.blocks
    .attach record the live mutation; the read-back list sees the new block."""
    def __init__(self):
        self.mutations = []
        self.attached = []
        self.created = None
        outer = self

        class _AgBlocks:
            def list(self, agent_id=None):
                return list(outer.attached)

            def attach(self, block_id, agent_id=None):
                outer.mutations.append(("attach", block_id))
                outer.attached.append(outer.created)

        class _Blocks:
            def create(self, label=None, value=None, description=None,
                       limit=None, read_only=None):
                outer.mutations.append(("create", label))
                blk = _Block(label=label, value=value or "", limit=limit,
                             read_only=bool(read_only),
                             description=description or "")
                blk.id = "blk-1"
                outer.created = blk
                return blk

            def delete(self, block_id):
                outer.mutations.append(("rollback-delete", block_id))

        class _Agents:
            blocks = _AgBlocks()

        self.agents = _Agents()
        self.blocks = _Blocks()


class _ToolClient:
    """tools/attach (_tool_op): nothing attached before/after; the live engine
    op itself is the patched tool_manager.attach_bundle, which records into
    client.mutations."""
    def __init__(self):
        self.mutations = []

        class _AgTools:
            def list(self, agent_id=None, limit=None):
                return []

        class _Agents:
            tools = _AgTools()

        self.agents = _Agents()


class _SleepClient:
    """sleeptime/apply (_sleeptime_op): retrieve passes the live-state probe;
    the live engine cascade is the patched sleeptime_manager.enable_sleeptime,
    which records into client.mutations."""
    def __init__(self):
        self.mutations = []

        class _Agents:
            def retrieve(self, agent_id=None):
                return _SysState("SYS")

        self.agents = _Agents()


class _NoLettaClient:
    """autonomous_sessions_apply: the route makes NO Letta call — the flag is a
    Hearth-side permission, not a tool. Any attribute but the recorder list is
    a Letta touch and raises (a 500 in the route, so the case fails loudly). The
    live mutation — the manifest write — is recorded into `mutations` by the
    drive() patch on being_config.set_capability."""
    def __init__(self):
        self.mutations = []

    def __getattr__(self, name):
        raise AssertionError(f"Letta was touched: client.{name}")


class _CompSettings:
    def __init__(self, d):
        self._d = dict(d)

    def model_dump(self, mode=None):
        return dict(self._d)


class _CompState:
    def __init__(self, comp, message_ids):
        self.compaction_settings = _CompSettings(comp)
        self.llm_config = _LLM()
        self.embedding_config = _Emb()
        self.system = "SYS"
        self.message_ids = list(message_ids)


class _CompClient:
    """compaction_apply / prompt / manual: retrieve reflects a stateful
    compaction dict; update(compaction_settings=…) MERGES (the 0.16.8 field-
    merge semantics); messages.compact inserts a summary id + one persisted
    row (durable, recent kept)."""
    def __init__(self):
        self.mutations = []
        self.comp = {"mode": "sliding_window", "sliding_window_percentage": 0.3,
                     "clip_chars": 50000, "model": "m1", "prompt": "OLD PROMPT",
                     "model_settings": None}
        self.message_ids = ["m1", "m2", "m3"]
        self.persisted = [{"id": mid} for mid in self.message_ids]
        outer = self

        class _AgBlocks:
            def list(self, agent_id=None):
                return []

        class _AgTools:
            def list(self, agent_id=None, limit=None):
                return []

        class _AgMessages:
            def list(self, agent_id=None, limit=None, conversation_id=None, order=None):
                # the stored-history read names the being's main thread
                # (context_weather.stored_listing_kwargs)
                return list(outer.persisted[:limit] if order == "asc"
                            else outer.persisted[-limit:] if limit
                            else outer.persisted)

            def compact(self, agent_id=None, timeout=None):
                outer.mutations.append(("compact",))
                outer.message_ids = ["s1"] + outer.message_ids
                outer.persisted = outer.persisted + [{"id": "s1"}]

                class _R:
                    num_messages_before = 3
                    num_messages_after = 4
                    summary = "S"
                return _R()

        class _Agents:
            blocks = _AgBlocks()
            tools = _AgTools()
            messages = _AgMessages()

            def retrieve(self, agent_id=None):
                return _CompState(outer.comp, outer.message_ids)

            def update(self, agent_id=None, compaction_settings=None, **kw):
                outer.mutations.append(("update", compaction_settings))
                if compaction_settings:
                    outer.comp.update(compaction_settings)

        self.agents = _Agents()


_PASS_VERDICT = {"positive_int": True, "unknown_max": False, "below_floor": False,
                 "over_max": False, "no_op": False, "floor": 4096,
                 # the real verdict's full shape (the apply re-checks in_range
                 # under the guard since 2026-10-08, J1 fix round 1)
                 "in_range": True, "would_change": True}

_ROUTES = {
    "capability": {
        "client": _CapClient,
        "holder": "capability-apply",
        "path": f"/api/manage/agents/{BEING}/capabilities/apply",
        "body": {"confirm_name": BEING, "confirm_phrase": f"APPLY {BEING}"},
    },
    "system": {
        "client": _SysClient,
        "holder": "system-apply",
        "path": f"/api/manage/agents/{BEING}/system/apply",
        "body": {"confirm_name": BEING, "confirm_phrase": f"INSTRUCTIONS {BEING}",
                 "system": "NEW SYSTEM PROMPT"},
    },
    "context": {
        "client": _CwClient,
        "holder": "context-window-apply",
        "path": f"/api/manage/agents/{BEING}/context-window/apply",
        "body": {"confirm_name": BEING, "confirm_phrase": f"CONTEXT {BEING}",
                 "context_window": 64000},
    },
    # ── CONC-D routes. "expect" = success fields that must read back unchanged.
    "block": {
        "client": _BlockClient,
        "holder": "block-apply",
        "path": f"/api/manage/agents/{BEING}/blocks/notes/apply",
        "body": {"confirm_name": BEING, "confirm_phrase": f"BLOCK {BEING}",
                 "label": "notes", "value": "NEW",
                 # O4-06: the digest of the text the page loaded (_Block's "OLD")
                 "loaded_sha": __import__("hashlib").sha256(b"OLD").hexdigest()},
        "expect": {"status": "ok", "applied": True, "label": "notes",
                   "character_count": 3, "limit": 2000,
                   "message": "Block updated."},
    },
    "block_create": {
        "client": _BlockCreateClient,
        "holder": "block-create",
        "path": f"/api/manage/agents/{BEING}/blocks/create/apply",
        "body": {"confirm_name": BEING, "confirm_phrase": f"ADD BLOCK {BEING}",
                 "label": "scratch", "value": "v", "description": "d",
                 "limit": 5000},
        "expect": {"status": "ok", "applied": True, "attached": True,
                   "block_count_before": 0, "block_count_after": 1,
                   "message": "Memory block created and attached."},
    },
    "block_metadata": {
        "client": _BlockClient,
        "holder": "block-metadata",
        "path": f"/api/manage/agents/{BEING}/blocks/notes/metadata/apply",
        "body": {"confirm_name": BEING, "confirm_phrase": f"BLOCK META {BEING}",
                 "label": "notes", "description": "NEW DESC"},
        "expect": {"status": "ok", "applied": True,
                   "changed_fields": ["description"],
                   "value_length": 3, "value_length_preserved": True,
                   "metadata_verified": True,
                   "message": "Block metadata updated."},
    },
    "tools": {
        "client": _ToolClient,
        "holder": "tool-op",
        "path": f"/api/manage/agents/{BEING}/tools/attach",
        "body": {"bundle": "journal"},
        "expect": {"status": "ok", "applied": True, "action": "attach",
                   "bundle": "journal",
                   "message": "Attached bundle 'journal'."},
    },
    "sleeptime": {
        "client": _SleepClient,
        "holder": "sleeptime-op",
        "path": f"/api/manage/agents/{BEING}/sleeptime/apply",
        "body": {"profile": "inbox_only"},
        "expect": {"status": "ok", "applied": True, "profile": "inbox_only",
                   "enabled": True},
    },
    "compaction": {
        "client": _CompClient,
        "holder": "compaction-apply",
        "path": f"/api/manage/agents/{BEING}/compaction/apply",
        "body": {"confirm_name": BEING, "confirm_phrase": f"COMPACTION {BEING}",
                 "clip_chars": 60000},
        "expect": {"status": "ok", "applied": True, "changed": True,
                   "changed_fields": ["clip_chars"],
                   "message": "Compaction settings updated."},
    },
    "compaction_prompt": {
        "client": _CompClient,
        "holder": "compaction-prompt",
        "path": f"/api/manage/agents/{BEING}/compaction/prompt/apply",
        "body": {"confirm_name": BEING,
                 "confirm_phrase": f"SUMMARY PROMPT {BEING}",
                 "prompt": "NEW PROMPT"},
        "expect": {"status": "ok", "applied": True, "changed": True,
                   "prompt_took": True,
                   "message": "Compaction summary prompt updated."},
    },
    "compaction_manual": {
        "client": _CompClient,
        "holder": "compaction-manual",
        "path": f"/api/manage/agents/{BEING}/compaction/manual/apply",
        "body": {"confirm_name": BEING,
                 "confirm_phrase": f"COMPACT-NOW {BEING}"},
        "expect": {"status": "ok", "applied": True,
                   "live_before": 3, "live_after": 4,
                   "persisted_before": 3, "persisted_after": 4,
                   "summary_inserted": True, "recent_kept": True,
                   "durable": True,
                   "message": "Conversation compacted."},
    },
    # ── the autonomous-Sessions switch (N6, 2026-10-09): one manifest flag,
    #    persisted under the same lock + lease as every route above.
    "autonomous_sessions": {
        "client": _NoLettaClient,
        "holder": "autonomous-sessions-apply",
        "path": f"/api/manage/agents/{BEING}/autonomous-sessions/apply",
        "body": {"confirm_name": BEING,
                 "enabled": True},
        "expect": {"status": "ok", "applied": True, "enabled": True,
                   "enabled_before": False, "changed": True,
                   "message": f"Autonomous sessions are ON for {BEING}."},
    },
}


def _write_being(beings_root: Path) -> None:
    beings_root.mkdir(parents=True, exist_ok=True)
    (beings_root / f"{BEING}.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "status": "active",
                        "agent_id": AGENT_ID, "name": BEING}),
        encoding="utf-8")


def drive(route: str, *, inject_lock=True, inject_lease=True,
          lock_locked=False, lease_busy=False):
    spec = _ROUTES[route]
    lock = FakeLock(locked=lock_locked)
    lease = FakeLease(busy=lease_busy, expected_holder=spec["holder"])
    client = spec["client"]()

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        _write_being(beings_root)

        patches = [
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router, "_snapshot_gate",
                              lambda name, kind, supplied, p_root: ("snap-1", None)),
        ]
        if route == "block_create":
            # Add block looks up a Sleeptime worker first (Stream J): a
            # successful listing that shows none, never a live read.
            patches.append(mock.patch.object(
                sleeptime_manager, "_owned_sleeptime_group",
                lambda main_id, retries=5: None))
        if route == "capability":
            patches.append(mock.patch.object(
                being_config, "capability",
                lambda name, cap, default=False: cap == "web_search"))
        if route == "context":
            patches.append(mock.patch.object(manage_router, "_model_of",
                                             lambda state: "m1"))
            patches.append(mock.patch.object(
                manage_router, "_context_window_verdict",
                lambda *a, **k: dict(_PASS_VERDICT)))
        if route == "tools":
            # The live engine op _tool_op guards; it records into the stub
            # client so the shared mutation assertions work unchanged.
            def _fake_attach(client_, agent_id, name, ident, bundle):
                client_.mutations.append(("attach_bundle", bundle))
                return {"attached": ["journal_write_x"],
                        "manifest_persisted": True}
            patches.append(mock.patch.object(tool_manager, "attach_bundle",
                                             _fake_attach))
        if route == "sleeptime":
            # The live engine cascade _sleeptime_op guards; records likewise.
            def _fake_enable(client_, agent_id, profile, focus=None,
                             frequency=None, **kw):   # hold= (Stream J)
                client_.mutations.append(("enable_sleeptime", profile))
                return {"enabled": True, "frequency": 15,
                        "sleeptime_attached_labels": ["memory_inbox"]}
            patches.append(mock.patch.object(
                sleeptime_manager, "enable_sleeptime", _fake_enable))
            patches.append(mock.patch.object(
                manage_router, "_persist_sleeptime_profile",
                lambda *a, **k: True))
        if route == "compaction":
            # Hermetic summarizer-model allow-list (never read the repo file).
            patches.append(mock.patch.object(
                manage_router, "_load_model_allowlist", lambda: {"m1"}))
        if route == "autonomous_sessions":
            # The live mutation this route guards is the manifest write; record
            # it into the stub client (calling through to the real writer) so
            # the shared mutation assertions work unchanged.
            _real_set = being_config.set_capability

            def _rec_set(name_, cap, value):
                client.mutations.append(("set_capability", cap, value))
                return _real_set(name_, cap, value)
            patches.append(mock.patch.object(
                being_config, "set_capability", _rec_set))

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            router = manage_router.create_manage_router(
                client=client,
                get_lock=((lambda aid: lock) if inject_lock else None),
                lease=(lease if inject_lease else None),
                beings_root=beings_root,
                probes_root=tmp / "probes",
                backups_root=tmp / "backups",
            )
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            resp = TestClient(app).post(spec["path"], json=spec["body"])
    _LEAK_NEEDLES.append(resp.text)
    return resp, client, lock, lease


def _is_busy_409(resp) -> bool:
    if resp.status_code != 409:
        return False
    d = resp.json()
    return (d.get("status") == "refused" and d.get("name") == BEING
            and d.get("applied") is False and d.get("detail") == BUSY_DETAIL)


def _expect_ok(spec: dict, d: dict) -> bool:
    """Route-specific success fields (spec 'expect') must read back EXACTLY —
    the WBC parses these; a conversion must never change a success field."""
    return all(d.get(k) == v for k, v in (spec.get("expect") or {}).items())


def run_route(route: str) -> None:
    spec = _ROUTES[route]
    print(f"── {route}_apply ──")

    # 1. lock busy -> 409, no mutation, lock never acquired.
    resp, client, lock, lease = drive(route, lock_locked=True)
    _record(f"{route} 1 lock busy -> 409, no mutation",
            _is_busy_409(resp) and not client.mutations
            and lock.acquire_count == 0 and lease.enter_count == 0,
            f"status={resp.status_code} muts={len(client.mutations)} "
            f"acq={lock.acquire_count}")

    # 2. lease busy -> 409, no mutation; lock acquired+released, lease not entered.
    resp, client, lock, lease = drive(route, lease_busy=True)
    _record(f"{route} 2 lease busy -> 409, no mutation",
            _is_busy_409(resp) and not client.mutations
            and lock.acquire_count >= 1 and lock.release_count >= 1
            and lock.locked() is False and lease.enter_count == 0,
            f"status={resp.status_code} muts={len(client.mutations)} "
            f"lock_rel={lock.release_count} lease_enter={lease.enter_count}")

    # 3. free -> 200, mutation ran, correct holder, both released, success
    #    fields byte-stable (spec "expect").
    resp, client, lock, lease = drive(route)
    d = resp.json() if resp.status_code == 200 else {}
    _record(f"{route} 3 free -> 200, mutation under lock+lease, both released",
            resp.status_code == 200 and d.get("applied") is True
            and len(client.mutations) >= 1
            and lock.locked() is False and lock.release_count >= 1
            and lease.held is False and lease.enter_count >= 1
            and lease.exit_count >= 1 and _expect_ok(spec, d),
            f"status={resp.status_code} muts={len(client.mutations)} "
            f"lease_enter={lease.enter_count} lock_rel={lock.release_count} "
            f"fields_ok={_expect_ok(spec, d)}")

    # G. graceful degrade: no lock + no lease injected -> still applies (200).
    resp, client, lock, lease = drive(route, inject_lock=False, inject_lease=False)
    d = resp.json() if resp.status_code == 200 else {}
    _record(f"{route} G no lock/lease injected -> applies (no surprise 409)",
            resp.status_code == 200 and d.get("applied") is True
            and len(client.mutations) >= 1 and _expect_ok(spec, d),
            f"status={resp.status_code} muts={len(client.mutations)} "
            f"fields_ok={_expect_ok(spec, d)}")


def _drive_sleeptime(path: str, body: dict, *, enable_fn=None, extra_patches=None):
    """Build the manage router with a stub client + injected lock/lease and POST
    to a sleeptime route. enable_fn overrides sleeptime_manager.enable_sleeptime."""
    lock = FakeLock(locked=False)
    lease = FakeLease(busy=False, expected_holder="sleeptime-op")
    client = _SleepClient()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        _write_being(beings_root)
        patches = [
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router, "_snapshot_gate",
                              lambda name, kind, supplied, p_root: ("snap-1", None)),
            mock.patch.object(manage_router, "_persist_sleeptime_profile",
                              lambda *a, **k: True),
        ]
        if enable_fn is not None:
            patches.append(mock.patch.object(
                sleeptime_manager, "enable_sleeptime", enable_fn))
        patches.extend(extra_patches or [])
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            router = manage_router.create_manage_router(
                client=client, get_lock=(lambda aid: lock), lease=lease,
                beings_root=beings_root, probes_root=tmp / "probes",
                backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            resp = TestClient(app).post(path, json=body)
    _LEAK_NEEDLES.append(resp.text)
    return resp, client


def _test_bug22() -> None:
    """BUG-22: a MID-CASCADE SleeptimeError (a partial apply) reads as 500
    'failed partway'; a PRE-mutation SleeptimeValidationError reads as 422
    'refused'; and repair reconciles a manifest-off / live-group drift."""
    print("── sleeptime BUG-22 error classification ──")
    apply_path = f"/api/manage/agents/{BEING}/sleeptime/apply"
    repair_path = f"/api/manage/agents/{BEING}/sleeptime/repair"
    _VErr = getattr(sleeptime_manager, "SleeptimeValidationError",
                    sleeptime_manager.SleeptimeError)

    # (1) MID-CASCADE: record a mutation, THEN raise a plain SleeptimeError.
    def _enable_partial(client_, agent_id, profile, focus=None, frequency=None, **kw):
        client_.mutations.append(("enable_sleeptime", profile))
        raise sleeptime_manager.SleeptimeError("sleeptime group not found after enable")
    resp, client = _drive_sleeptime(apply_path, {"profile": "inbox_only"},
                                    enable_fn=_enable_partial)
    d = resp.json()
    _record("BUG-22 mid-cascade SleeptimeError -> 500 'failed partway' (not refused)",
            resp.status_code == 500 and d.get("status") == "error"
            and d.get("applied") is False
            and "failed partway" in (d.get("detail") or "")
            and len(client.mutations) == 1,
            f"status={resp.status_code} muts={len(client.mutations)} d={d}")

    # (2) PRE-MUTATION: raise a validation error with NO mutation -> 422 refused.
    def _enable_reject(client_, agent_id, profile, focus=None, frequency=None, **kw):
        raise _VErr("profile 'inbox_only' has no non-protected targets")
    resp, client = _drive_sleeptime(apply_path, {"profile": "inbox_only"},
                                    enable_fn=_enable_reject)
    d = resp.json()
    _record("BUG-22 pre-mutation validation error -> 422 'refused', no mutation",
            resp.status_code == 422 and d.get("status") == "refused"
            and d.get("applied") is False and not client.mutations,
            f"status={resp.status_code} muts={len(client.mutations)} d={d}")

    # (3) REPAIR under manifest-off: a LIVE group -> PROCEED; none -> 400.
    def _enable_ok(client_, agent_id, profile, focus=None, frequency=None, **kw):
        client_.mutations.append(("enable_sleeptime", profile))
        return {"enabled": False, "frequency": None, "sleeptime_attached_labels": []}
    off_patch = mock.patch.object(manage_router, "_current_sleeptime_profile",
                                  lambda name: "off")
    live_patch = mock.patch.object(sleeptime_manager, "read_state",
                                   lambda client_, aid: {"enabled": True})
    resp, client = _drive_sleeptime(repair_path, {}, enable_fn=_enable_ok,
                                    extra_patches=[off_patch, live_patch])
    _record("BUG-22 repair under manifest-off WITH a live group -> proceeds (200)",
            resp.status_code == 200
            and client.mutations == [("enable_sleeptime", "off")],
            f"status={resp.status_code} muts={client.mutations} body={resp.text[:150]}")

    dead_patch = mock.patch.object(sleeptime_manager, "read_state",
                                   lambda client_, aid: {"enabled": False})
    resp, client = _drive_sleeptime(repair_path, {}, enable_fn=_enable_ok,
                                    extra_patches=[off_patch, dead_patch])
    _record("BUG-22 repair under manifest-off with NO live group -> 400, no mutation",
            resp.status_code == 400 and not client.mutations,
            f"status={resp.status_code} muts={client.mutations}")


def _test_bug28_manage() -> None:
    """BUG-28: manage_router.agent_preservation runs its blocking FS reads
    (manifest resolve + two artifact globs) OFF the event loop — it calls
    asyncio.to_thread. Starlette runs an async route inline (no framework
    to_thread), so a call means the route offloaded its own body."""
    print("── manage BUG-28 preservation off-loop ──")
    lock = FakeLock(locked=False)
    lease = FakeLease(busy=False, expected_holder="preservation")
    client = _SleepClient()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        _write_being(beings_root)
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root):
            router = manage_router.create_manage_router(
                client=client, get_lock=(lambda aid: lock), lease=lease,
                beings_root=beings_root, probes_root=tmp / "probes",
                backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            real_tt = manage_router.asyncio.to_thread
            with mock.patch.object(manage_router.asyncio, "to_thread",
                                   side_effect=real_tt) as mtt:
                resp = TestClient(app).get(
                    f"/api/manage/agents/{BEING}/preservation")
    _LEAK_NEEDLES.append(resp.text)
    _record("BUG-28 agent_preservation offloads its FS reads to a thread",
            resp.status_code == 200 and mtt.call_count >= 1,
            f"status={resp.status_code} to_thread_calls={mtt.call_count}")


def _test_obs_g() -> None:
    """OBS-g: a capability apply courtesy-refreshes the generated kit (INN-06's
    fifth kit-visible mutation)."""
    rec: list[str] = []
    with mock.patch.object(manage_router.render_orientation, "refresh_generated",
                           lambda client, name, aid: (rec.append(name), False)[1]):
        resp, client, lock, lease = drive("capability")
    _record("OBS-g capability apply courtesy-refreshes the generated kit",
            resp.status_code == 200 and rec == [BEING],
            f"status={resp.status_code} refresh_calls={rec}")


def _test_obs_h() -> None:
    """OBS-h: a chat-history export (201) courtesy-refreshes the WILD-03
    preservation-facts sidecar."""
    rec: list[str] = []
    lock = FakeLock(locked=False)
    # The export now runs under the being's turn lease (holder "wbc-export").
    lease = FakeLease(busy=False, expected_holder="wbc-export")
    client = _SleepClient()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        _write_being(beings_root)

        def _fake_run(argv, **kw):
            return subprocess.CompletedProcess(argv, 0, stdout="messages: 5",
                                               stderr="")
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root), \
                mock.patch.object(manage_router.render_orientation,
                                  "refresh_continuity",
                                  lambda name: rec.append(name)), \
                mock.patch.object(manage_router.subprocess, "run", _fake_run):
            router = manage_router.create_manage_router(
                client=client, get_lock=(lambda aid: lock), lease=lease,
                beings_root=beings_root, probes_root=tmp / "probes",
                backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            resp = TestClient(app).post(
                f"/api/manage/agents/{BEING}/chat-history-export/apply")
    _LEAK_NEEDLES.append(resp.text)
    _record("OBS-h chat-history export courtesy-refreshes the WILD-03 sidecar",
            resp.status_code == 201 and rec == [BEING],
            f"status={resp.status_code} refresh_calls={rec} body={resp.text[:120]}")


def run() -> None:
    for route in _ROUTES:
        run_route(route)
    _test_bug22()
    _test_bug28_manage()
    _test_obs_g()
    _test_obs_h()
    leaked = [b for b in _LEAK_NEEDLES if AGENT_ID in b]
    _record("leak scan (no agent_id in any response body)",
            not leaked, f"leaks={len(leaked)}")


def main() -> int:
    print("Probe — CONC-B/C in-process apply routes lock+lease (manage_router)")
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
