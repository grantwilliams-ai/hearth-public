#!/usr/bin/env python3
"""Probe — FIXW6 (deep-scan Wave 6): teardown / registrar / lease / window safety.

Hermetic units (no live Letta, no network, no real /mnt/vault writes — every
module root is monkeypatched to a tempdir and the Letta client is a benign
recorder) pinning the Wave-6 findings. One section per finding; sections land
checkpoint by checkpoint:

  A. BUG-06 — being/probe teardown is BEING-SCOPED across every cleanup surface.
     The sweep set is the STRUCTURAL sleeptime-worker set (members of a group
     THIS being MANAGES) minus registered beings — NOT the raw member∪manager
     union of every group that merely references it; the residual-group delete
     is gated on manager_agent_id == the being's main agent; and the per-being
     tool enumeration keeps only the tools this being owns MOST specifically
     (BUG-44 surface 9). Adversarial trio x / x-2 / prefix-x is exercised across
     the conversation sweep, the group delete, AND the tool enumeration. A
     foreign-managed group co-listing all three siblings loses NONE of their
     conversations/groups/tools to x's teardown.

  B. BUG-07 — the memory/legacy registrars resolve agent_id via the being-YAML
     branch (like register_journal_tool); the probe_agent_id.txt fallback is
     gated on a hearth-probe-* name; a real being with no --agent-id and no YAML
     dies rather than attaching to a stale probe id; archived beings are refused.
     [Checkpoint 3]

  C. BUG-08 — run_session's B4/B5 preflight swaps and the segment-boundary swap
     take the cross-process turn lease (holder "session"); /api/session/start
     refuses (409) when the being is mid-turn. Lease acquisition is recorded and
     asserted to bracket every llm_config/block mutation. [Checkpoint 3]

  D. BUG-09 — local beings are clamped to the 32K window at provision and on a
     swap-onto-local (reduce-only — never enlarged); API targets keep the
     generous clamp; a local already at/under 32K is left alone. [Checkpoint 3]

  G. GPT-NEW-010 — the loud survivor verify now covers BLOCK + TOOL residue, not
     just agent/group/conversation. An own-block delete failure (orphan) or an
     own-tool deregister failure makes cmd_delete die() instead of reporting full
     removal; a SHARED block / a tool still on a live sibling is correctly RETAINED
     (not residue). Drives the REAL cmd_delete with injected delete failures.

Family note: this file is NEW so the conc001 family and the FIXW5 parity harness
(probes/probe_guarded_mutation_parity_units.py) stay BYTE-UNMODIFIED — the
standing deep-scan ground rule.

Run:  .venv/bin/python probes/probe_teardown_registrar_safety_units.py
"""
from __future__ import annotations

import contextlib
import io
import re
import sys
import tempfile
import types
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import being_lifecycle as bl  # noqa: E402
import probe_lifecycle as pl  # noqa: E402
import sleeptime_manager  # noqa: E402
import register_legacy_reader as rlr  # noqa: E402
import register_list_memory_files_tool as rlm  # noqa: E402
import register_chamber_tools as rct  # noqa: E402 — BUG-19 upsert contract
import register_stop_session_tool as rss  # noqa: E402 — BUG-19 upsert contract
import register_hands_tool as rht  # noqa: E402 — BUG-19 upsert contract
import run_session  # noqa: E402
import provisioner  # noqa: E402
import model_swap  # noqa: E402
import manage_router  # noqa: E402
import being_config  # noqa: E402
import orchestra_common as oc_mod  # noqa: E402 — what server / run_session call `oc`
sys.path.insert(0, str(HERE / "fixtures"))
from hermetic_env import synthetic_env_files  # noqa: E402

# Importing server runs its .env.letta loader: serve it from the synthetic,
# exact-path fixture, so this probe neither needs nor reads the real file (and
# a call that escaped its stub could only reach a dead local port).
with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402 — lazy Letta client; never called (stubbed per case)
# Kimi M2: the model switch routes ask the Conductor's one-local-model rule,
# which reads the live program and house; this file is not about it.
server._model_switch_refusal = lambda being, model: None
import asyncio  # noqa: E402
import json  # noqa: E402
from unittest import mock  # noqa: E402
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {name}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


def _capture(fn, *a, **k):
    buf = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        try:
            rv = fn(*a, **k)
        except SystemExit as e:
            rv = ("SystemExit", e.code)
    return rv, buf.getvalue() + err.getvalue()


def _raises_die(fn, *a, **k) -> bool:
    """True iff fn(...) calls die() (raises SystemExit); output suppressed."""
    try:
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            fn(*a, **k)
        return False
    except SystemExit:
        return True


# ── benign Letta recorder (never networks) ──────────────────────────────────
class _Agent:
    def __init__(self, aid: str, name: str):
        self.id = aid
        self.name = name


class _Conv:
    def __init__(self, cid: str):
        self.id = cid


class _Tool:
    def __init__(self, name: str):
        self.name = name
        self.id = "tool-" + name


class _State:
    """Mutable substrate shared by the fake client + the patched REST helpers."""
    def __init__(self):
        # agent_id -> {"name": str, "alive": bool}
        self.agents: dict[str, dict] = {}
        # agent_id -> list[conv_id]
        self.convs: dict[str, list[str]] = {}
        # group_id -> group-row dict (id / manager_agent_id / manager_type / agent_ids)
        self.groups: dict[str, dict] = {}
        # global tool names
        self.tool_names: list[str] = []
        # GPT-NEW-010: block/tool attachment + injectable delete failures.
        # agent_id -> list[block_id]   (a block id shared across agents = attached
        # to more than one -> a delete leaving it still listed elsewhere = retained)
        self.blocks_attached: dict[str, list[str]] = {}
        # agent_id -> list[tool_name]  (a per-being tool still attached to a LIVE
        # agent is correctly SKIPPED by _deregister_tools, not residue)
        self.tools_attached: dict[str, list[str]] = {}
        self.fail_block_ids: set[str] = set()   # blocks.delete(bid) raises for these
        self.fail_tool_ids: set[str] = set()    # tools.delete(tool-<name>) raises
        # R2-002: agents.blocks.list(agent_id) raises for these live agents (an
        # UNREADABLE sibling, distinct from one that simply has an empty list).
        self.fail_block_list_agents: set[str] = set()
        # R2-003: conversations.list(agent_id) raises for these — a VERIFY query
        # that FAILS (the delete-flow sweep is best-effort, so this trips only the
        # final verify -> UNVERIFIABLE, never silently 'no residue').
        self.fail_conv_list_agents: set[str] = set()
        # records
        self.deleted_convs: list[str] = []
        self.deleted_agents: list[str] = []
        self.deleted_groups: list[str] = []
        self.deleted_tools: list[str] = []
        self.deleted_blocks: list[str] = []
        self.disable_calls: list[str] = []


class _Block:
    def __init__(self, bid: str):
        self.id = bid


class _AgentsBlocks:
    def __init__(self, state: _State):
        self._s = state

    def list(self, agent_id):
        if agent_id in self._s.fail_block_list_agents:
            raise RuntimeError(f"simulated blocks.list failure for {agent_id}")
        return [_Block(b) for b in self._s.blocks_attached.get(agent_id, [])]


class _AgentsTools:
    def __init__(self, state: _State):
        self._s = state

    def list(self, agent_id, limit=1000):
        return [_Tool(n) for n in self._s.tools_attached.get(agent_id, [])]


class _Agents:
    def __init__(self, state: _State):
        self._s = state
        self.blocks = _AgentsBlocks(state)
        self.tools = _AgentsTools(state)
        # count_live_turns (probe_lifecycle) iterates this; empty -> 0 live turns.
        # It asks for ascending order since the paging repair (2026-10-12).
        self.messages = types.SimpleNamespace(list=lambda agent_id=None, order=None: [])

    def list(self, name=None, limit=None):
        # server-side EXACT name filter (the real Letta semantics the cascade
        # relies on): only live agents whose name equals `name`.
        out = []
        for aid, meta in self._s.agents.items():
            if not meta["alive"]:
                continue
            if name is None or meta["name"] == name:
                out.append(_Agent(aid, meta["name"]))
        return out

    def retrieve(self, agent_id):
        meta = self._s.agents.get(agent_id)
        if not meta or not meta["alive"]:
            raise RuntimeError("agent not found")
        return _Agent(agent_id, meta["name"])

    def delete(self, agent_id):
        self._s.deleted_agents.append(agent_id)
        if agent_id in self._s.agents:
            self._s.agents[agent_id]["alive"] = False


class _Conversations:
    def __init__(self, state: _State):
        self._s = state

    def list(self, agent_id, limit=500):
        if agent_id in self._s.fail_conv_list_agents:
            raise RuntimeError(f"simulated conversations.list failure for {agent_id}")
        return [_Conv(c) for c in self._s.convs.get(agent_id, [])]

    def delete(self, conv_id):
        self._s.deleted_convs.append(conv_id)
        for cs in self._s.convs.values():
            if conv_id in cs:
                cs.remove(conv_id)


class _Tools:
    def __init__(self, state: _State):
        self._s = state

    def list(self):
        return [_Tool(n) for n in self._s.tool_names]

    def delete(self, tool_id=None):
        # GPT-NEW-010: model a realistic registry — a FAILED delete leaves the
        # tool registered (residue); a successful delete removes it, so a clean
        # teardown shows no survivors.
        if tool_id in self._s.fail_tool_ids:
            raise RuntimeError("simulated tool delete failure")
        self._s.deleted_tools.append(tool_id)
        self._s.tool_names = [n for n in self._s.tool_names
                              if f"tool-{n}" != tool_id]


class _Blocks:
    def __init__(self, state: _State):
        self._s = state

    def delete(self, bid):
        # GPT-NEW-010: a FAILED delete leaves the block attached wherever it was
        # (residue, unless still shared with a live agent); a success detaches it
        # everywhere (gone).
        if bid in self._s.fail_block_ids:
            raise RuntimeError("simulated block delete failure")
        self._s.deleted_blocks.append(bid)
        for lst in self._s.blocks_attached.values():
            if bid in lst:
                lst.remove(bid)


class _FakeClient:
    def __init__(self, state: _State):
        self.agents = _Agents(state)
        self.conversations = _Conversations(state)
        self.tools = _Tools(state)
        self.blocks = _Blocks(state)


# ── section A: BUG-06 teardown being-scope ──────────────────────────────────

def _write_manifest(root: Path, name: str, agent_id: str) -> None:
    (root / f"{name}.yaml").write_text(
        f"schema_version: 1\nstatus: prepared_home\nagent_id: {agent_id}\n",
        encoding="utf-8")


def _fresh_substrate() -> _State:
    """Being 'x' (agent-x, worker agent-x-w) + registered siblings x-2 / prefix-x
    (each its own agent). A FOREIGN-managed sleeptime group co-lists x with both
    siblings — the pathological multi-agent group BUG-06 must not over-reach."""
    s = _State()
    s.agents = {
        "agent-x":        {"name": "x", "alive": True},
        "agent-x-w":      {"name": "sleeptime-x", "alive": True},
        "agent-x2":       {"name": "x-2", "alive": True},
        "agent-prefix-x": {"name": "prefix-x", "alive": True},
        "agent-foreign":  {"name": "foreign", "alive": True},
    }
    s.convs = {
        "agent-x":        ["c-x1", "c-x2"],
        "agent-x-w":      ["c-w1"],
        "agent-x2":       ["c-x2a"],
        "agent-prefix-x": ["c-px1"],
        "agent-foreign":  ["c-f1"],
    }
    s.groups = {
        "g-own": {"id": "g-own", "manager_agent_id": "agent-x",
                  "manager_type": "sleeptime",
                  "agent_ids": ["agent-x", "agent-x-w"]},
        "g-foreign": {"id": "g-foreign", "manager_agent_id": "agent-foreign",
                      "manager_type": "sleeptime",
                      "agent_ids": ["agent-foreign", "agent-x",
                                    "agent-x2", "agent-prefix-x"]},
    }
    # per-being tools: each sibling's journal tool + a couple of x's own.
    s.tool_names = [
        "journal_write_x", "chamber_write_x",
        "journal_write_x_2", "journal_write_prefix_x",
    ]
    return s


@contextlib.contextmanager
def _patched(state: _State, beings_root: Path, orch_root: Path):
    """Point being_lifecycle + probe_lifecycle at the fake substrate."""
    def _groups_for(base_url, password, agent_id):
        return [g for g in state.groups.values()
                if agent_id in pl._group_agent_ids(g)]

    def _delete_group(base_url, password, group_id):
        if group_id in state.groups:
            state.deleted_groups.append(group_id)
            del state.groups[group_id]
            return True
        return False

    def _disable(client, live_agent_id):
        state.disable_calls.append(live_agent_id)  # no-op teardown recorder

    saved = {}

    def _save(mod, attr):
        saved[(mod, attr)] = getattr(mod, attr)

    for mod, attr in [(bl, "BEINGS_ROOT"), (pl, "BEINGS_ROOT"),
                      (pl, "ORCHESTRA_ROOT"), (pl, "_letta_groups_for"),
                      (pl, "_letta_delete_group"), (bl, "Letta"),
                      (bl, "turn_lease"), (sleeptime_manager, "disable_sleeptime"),
                      (bl, "LOG_FILE"), (pl, "LOG_FILE")]:
        _save(mod, attr)
    bl.BEINGS_ROOT = beings_root
    pl.BEINGS_ROOT = beings_root
    pl.ORCHESTRA_ROOT = orch_root
    # LOG_FILE constants are bound to the real /mnt/vault paths at import — the
    # lifecycle loggers write there even with BEINGS_ROOT redirected; point them
    # into the tempdir so the probe leaves NO live-log residue (was a pre-existing
    # leak in this harness's section A too).
    bl.LOG_FILE = beings_root / "_lifecycle.log"
    pl.LOG_FILE = beings_root / "_probe_lifecycle.log"
    # TURN_STORE_PATH is bound at import too (from the environment), and BOTH
    # deletes purge the entity's turn-store rows through it (probe_lifecycle
    # always did; being_lifecycle since N6, 2026-10-09): point it into the
    # tempdir so this harness never opens the store the environment names.
    saved[(pl, "TURN_STORE_PATH")] = pl.TURN_STORE_PATH
    pl.TURN_STORE_PATH = beings_root.parent / "turn-store" / "turns.sqlite3"
    pl._letta_groups_for = _groups_for
    pl._letta_delete_group = _delete_group
    bl.Letta = lambda *a, **k: _FakeClient(state)
    bl.turn_lease = lambda *a, **k: contextlib.nullcontext()
    sleeptime_manager.disable_sleeptime = _disable
    # load_env is called through pl.load_env inside being_lifecycle
    _save(pl, "load_env")
    pl.load_env = lambda: {"LETTA_BASE_URL": "http://127.0.0.1:8283",
                           "LETTA_SERVER_PASSWORD": "pw"}
    # R2-003 probe_lifecycle behavioral coverage: drive pl.cmd_delete too — its
    # own Letta + PROBES_DIR must point at the fake substrate / a tempdir.
    _save(pl, "Letta")
    _save(pl, "PROBES_DIR")
    pl.Letta = lambda *a, **k: _FakeClient(state)
    pl.PROBES_DIR = beings_root.parent / "probes_dir"
    pl.PROBES_DIR.mkdir(parents=True, exist_ok=True)
    # A probe delete also REPORTS the probe's posts in the shared Community
    # Space (it reads Board.md and lists the create-only areas) — bound to the
    # real /mnt/vault path at import, like LOG_FILE above. Point it under the
    # fake beings root (absent there = "nothing to report").
    _save(pl, "COMMUNITY_ROOT")
    pl.COMMUNITY_ROOT = beings_root / "_shared" / "CommunitySpace"
    try:
        yield
    finally:
        for (mod, attr), v in saved.items():
            setattr(mod, attr, v)


def _test_bug06(root: Path) -> None:
    beings = root / "beings"
    orch = root / "orchestra"
    beings.mkdir(parents=True, exist_ok=True)
    orch.mkdir(parents=True, exist_ok=True)
    _write_manifest(beings, "x", "agent-x")
    _write_manifest(beings, "x-2", "agent-x2")
    _write_manifest(beings, "prefix-x", "agent-prefix-x")

    s = _fresh_substrate()
    group_rows = [s.groups["g-own"], s.groups["g-foreign"]]

    # -- pure scoping units (document the pre-fix over-reach = RED baseline) --
    raw_union = sorted({a for g in group_rows for a in pl._group_agent_ids(g)
                        if a != "agent-x"})
    check("A: RED baseline — raw member∪manager union DRAGS IN the siblings",
          set(raw_union) == {"agent-x-w", "agent-foreign", "agent-x2",
                             "agent-prefix-x"},
          f"raw_union={raw_union}")

    structural = bl._structural_sleeptime_sidecars(group_rows, "agent-x")
    check("A: GREEN — structural sleeptime set is x's worker ONLY",
          structural == {"agent-x-w"}, f"structural={sorted(structural)}")
    check("A: GREEN — foreign manager + x-2 + prefix-x are NOT in the sweep set",
          not ({"agent-foreign", "agent-x2", "agent-prefix-x"} & structural), "")

    # surface 9: the tool enumeration trio (x / x-2 / prefix-x)
    with _patched(s, beings, orch):
        client = _FakeClient(s)
        raw_x = [t.name for t in pl._get_probe_tools(client, "x")]
        own_x = [t.name for t in bl._own_tools_only("x", pl._get_probe_tools(client, "x"))]
        own_x2 = [t.name for t in bl._own_tools_only("x_2", pl._get_probe_tools(client, "x_2"))]
        own_px = [t.name for t in
                  bl._own_tools_only("prefix_x", pl._get_probe_tools(client, "prefix_x"))]
    check("A: RED — _get_probe_tools('x') over-matches prefix-x's tool",
          "journal_write_prefix_x" in raw_x, f"raw_x={raw_x}")
    check("A: surface-9 — x keeps ONLY its own tools",
          set(own_x) == {"journal_write_x", "chamber_write_x"}, f"own_x={own_x}")
    check("A: surface-9 — x never enumerates prefix-x's or x-2's tool",
          "journal_write_prefix_x" not in own_x
          and "journal_write_x_2" not in own_x, f"own_x={own_x}")
    check("A: surface-9 — x-2 keeps ONLY journal_write_x_2",
          own_x2 == ["journal_write_x_2"], f"own_x2={own_x2}")
    check("A: surface-9 — prefix-x keeps ONLY journal_write_prefix_x",
          own_px == ["journal_write_prefix_x"], f"own_px={own_px}")

    # -- integration: drive the REAL cmd_delete (destructive) for being x --
    # OBS-l: plant x's inert .lease residue (turn_lease is stubbed here, so it
    # is not created for us) — cmd_delete must sweep it once teardown completes.
    (orch / "leases").mkdir(parents=True, exist_ok=True)
    lease_x = orch / "leases" / "x.lease"
    lease_x.write_text("", encoding="utf-8")

    s2 = _fresh_substrate()
    args = types.SimpleNamespace(name="x", confirmed=True, dry_run=False,
                                 external_ack=False)
    with _patched(s2, beings, orch):
        rv, _out = _capture(bl.cmd_delete, args)
    check("A: cmd_delete(x) exits 0 (survivor verify clean)", rv == 0,
          f"rv={rv!r}")
    check("A: OBS-l — x's inert .lease is swept after teardown + flock release",
          not lease_x.exists(), f"lease still present={lease_x.exists()}")
    check("A: conv sweep — ONLY x's + its worker's conversations deleted",
          set(s2.deleted_convs) == {"c-x1", "c-x2", "c-w1"},
          f"deleted_convs={sorted(s2.deleted_convs)}")
    check("A: conv sweep — NO sibling/foreign conversation touched",
          not ({"c-x2a", "c-px1", "c-f1"} & set(s2.deleted_convs)), "")
    check("A: group delete — ONLY the being-managed group removed",
          s2.deleted_groups == ["g-own"], f"deleted_groups={s2.deleted_groups}")
    check("A: group delete — foreign-managed group LEFT in place",
          "g-foreign" not in s2.deleted_groups and "g-foreign" in s2.groups, "")
    check("A: agent delete — ONLY x + its worker deleted",
          set(s2.deleted_agents) == {"agent-x", "agent-x-w"},
          f"deleted_agents={sorted(s2.deleted_agents)}")
    check("A: agent delete — siblings + foreign manager untouched",
          not ({"agent-x2", "agent-prefix-x", "agent-foreign"}
               & set(s2.deleted_agents)), "")
    check("A: tool deregister — ONLY x's own tools removed",
          set(s2.deleted_tools) == {"tool-journal_write_x", "tool-chamber_write_x"},
          f"deleted_tools={sorted(s2.deleted_tools)}")
    check("A: tool deregister — prefix-x's / x-2's tools never removed",
          not ({"tool-journal_write_prefix_x", "tool-journal_write_x_2"}
               & set(s2.deleted_tools)), "")

    # -- dry-run plan reflects the SCOPED counts --
    # (the destructive drive above unlinked x.yaml — restore it for this leg)
    _write_manifest(beings, "x", "agent-x")
    s3 = _fresh_substrate()
    dargs = types.SimpleNamespace(name="x", confirmed=False, dry_run=True,
                                  external_ack=False)
    with _patched(s3, beings, orch):
        rv, out = _capture(bl.cmd_delete, dargs)
    check("A: dry-run plan — worker sidecar(s): 1 (scoped, not 4)",
          "worker sidecar(s):       1" in out, out)
    check("A: dry-run plan — conversations (swept): 3 (x=2 + worker=1)",
          "conversations (swept):   3" in out, out)
    check("A: dry-run makes NO destructive call",
          not s3.deleted_convs and not s3.deleted_agents
          and not s3.deleted_groups and not s3.deleted_tools, "")


# ── section B: BUG-07 registrar resolve_agent_id contract ───────────────────

def _test_bug07(root: Path) -> None:
    beings = root / "beings07"
    beings.mkdir(parents=True, exist_ok=True)
    (beings / "real-being.yaml").write_text(
        "schema_version: 1\nstatus: prepared_home\nagent_id: agent-real\n",
        encoding="utf-8")
    (beings / "arch-being.yaml").write_text(
        "schema_version: 1\nstatus: archived\nagent_id: agent-arch\n",
        encoding="utf-8")
    probe_file = root / "probe_agent_id.txt"
    probe_file.write_text("agent-from-probe-file\n", encoding="utf-8")

    for label, mod in (("legacy_reader", rlr), ("list_memory", rlm)):
        with mock.patch.object(mod, "BEINGS_ROOT", beings), \
                mock.patch.object(mod, "PROBE_ID_FILE", probe_file):
            check(f"B[{label}]: being-YAML agent_id wins (no --agent-id)",
                  mod.resolve_agent_id(None, "real-being") == "agent-real")
            check(f"B[{label}]: --agent-id takes precedence over YAML",
                  mod.resolve_agent_id("agent-cli", "real-being") == "agent-cli")
            # a REAL being, no YAML, no --agent-id -> DIE, never read the probe file
            check(f"B[{label}]: no YAML + non-probe name -> dies (no stale probe id)",
                  _raises_die(mod.resolve_agent_id, None, "ghost-being"),
                  "must refuse rather than attach to probe_agent_id.txt")
            # a probe name still gets the probe_agent_id.txt fallback
            check(f"B[{label}]: hearth-probe-* name -> probe_agent_id.txt fallback",
                  mod.resolve_agent_id(None, "hearth-probe-x")
                  == "agent-from-probe-file")
            check(f"B[{label}]: is_being_archived True for an archived being",
                  mod.is_being_archived("arch-being") is True)
            check(f"B[{label}]: is_being_archived False for a live being",
                  mod.is_being_archived("real-being") is False)


# ── section C: BUG-08 Session preflight/segment swaps under the turn lease ───

class _LeaseTracker:
    def __init__(self):
        self.held = False
        self.enters = 0

    def turn_lease(self, being, holder, blocking=True, timeout_s=None):
        tracker = self

        @contextlib.contextmanager
        def _cm():
            tracker.held = True
            tracker.enters += 1
            try:
                yield
            finally:
                tracker.held = False
        return _cm()


class _PFBlocks:
    """B5 temporal_anchor store: retrieve/update, records held-state on write."""
    def __init__(self, rec, tracker):
        self.value = None
        self.rec = rec
        self.tracker = tracker

    def retrieve(self, label, agent_id=None):
        return types.SimpleNamespace(value=self.value, read_only=False)

    def update(self, label, agent_id=None, value=None):
        self.rec.append(("block_update", self.tracker.held))
        self.value = value


class _PFClient:
    def __init__(self, rec, tracker):
        self.agents = types.SimpleNamespace(blocks=_PFBlocks(rec, tracker))
        self.blocks = types.SimpleNamespace(
            create=lambda **k: types.SimpleNamespace(id="b1"))


def _test_bug08(root: Path) -> None:
    scp_dir = root / "sc08"
    scp_dir.mkdir(parents=True, exist_ok=True)
    schedule = [{"model": "ollama/m", "turns": 2}]

    # -- C1: preflight (B4 swap + B5 block) mutate UNDER the lease --
    tracker = _LeaseTracker()
    rec: list = []

    # being= : the Session swap passes the being on to the shared post-swap
    # step (P2-O2); these recorders replace the whole swap, so they only accept it.
    def _rec_swap(client, agent_id, target, dry_run=False, being=None):
        rec.append(("swap", tracker.held, target))
        return {"before": "m0", "after": target, "mrt_preserved": True}

    common = [
        mock.patch.object(being_config, "load",
                          lambda b: {"schema_version": 1, "status": "active"}),
        mock.patch.object(being_config, "agent_id_for", lambda b: "agent-x"),
        mock.patch.object(being_config, "capability",
                          lambda b, cap, default=False: True),
        mock.patch.object(being_config, "redact", lambda x: "REDACTED"),
        mock.patch.object(run_session, "session_control_path",
                          lambda b: scp_dir / f"{b}.json"),
        mock.patch.object(run_session, "two_step_model_swap", _rec_swap),
        mock.patch.object(run_session, "local_model_hold", lambda *a, **k: None),
    ]
    with contextlib.ExitStack() as st:
        for p in common:
            st.enter_context(p)
        st.enter_context(mock.patch.object(oc_mod, "turn_lease",
                                           tracker.turn_lease))
        _capture(run_session.preflight, _PFClient(rec, tracker), "wave6",
                 schedule, "hi", False)
    check("C: preflight acquired the turn lease", tracker.enters >= 1,
          f"enters={tracker.enters}")
    check("C: B4 model swap ran UNDER the lease (held)",
          ("swap", True, "ollama/m") in rec, f"rec={rec}")
    check("C: B5 temporal_anchor mutation ran UNDER the lease (held)",
          ("block_update", True) in rec, f"rec={rec}")
    check("C: lease released after preflight", tracker.held is False)

    # -- C2: dry-run preflight takes NO lease and mutates no block --
    tracker2 = _LeaseTracker()
    rec2: list = []

    def _rec_swap2(client, agent_id, target, dry_run=False, being=None):
        rec2.append(("swap", tracker2.held, dry_run))
        return {"before": "m0", "after": target, "mrt_preserved": True}

    with contextlib.ExitStack() as st:
        for p in common[:5]:
            st.enter_context(p)
        st.enter_context(mock.patch.object(run_session, "two_step_model_swap",
                                           _rec_swap2))
        st.enter_context(mock.patch.object(oc_mod, "turn_lease",
                                           tracker2.turn_lease))
        _capture(run_session.preflight, _PFClient(rec2, tracker2), "wave6",
                 schedule, "hi", True)
    check("C: dry-run preflight takes NO lease", tracker2.enters == 0,
          f"enters={tracker2.enters}")
    check("C: dry-run preflight makes no temporal_anchor mutation",
          not any(e[0] == "block_update" for e in rec2), f"rec2={rec2}")

    # -- C3: the segment-boundary swap runs UNDER the lease --
    tracker3 = _LeaseTracker()
    rec3: list = []

    def _rec_swap3(client, agent_id, target, dry_run=False, being=None):
        rec3.append(("swap", tracker3.held, target))
        return {"before": "m0", "after": target, "mrt_preserved": True}

    handoff = root / "handoff.txt"
    handoff.write_text("reserved handoff turn\n", encoding="utf-8")
    ctx = {"agent_id": "agent-x", "session_id": "s1",
           "started_at": "2026-01-01T00:00:00Z", "last_updated": None}
    schedule2 = [{"model": "ollama/a", "turns": 1},
                 {"model": "ollama/b", "turns": 1}]
    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(run_session, "session_control_path",
                                           lambda b: scp_dir / f"{b}.json"))
        st.enter_context(mock.patch.object(run_session, "two_step_model_swap",
                                           _rec_swap3))
        st.enter_context(mock.patch.object(run_session, "local_model_hold",
                                           lambda *a, **k: None))
        st.enter_context(mock.patch.object(run_session, "stream_turn",
                                           lambda *a, **k: ("", None)))
        st.enter_context(mock.patch.object(run_session, "read_stop_requested",
                                           lambda scp: False))
        st.enter_context(mock.patch.object(run_session, "HANDOFF_TEMPLATE_PATH",
                                           handoff))
        st.enter_context(mock.patch.object(oc_mod, "turn_lease",
                                           tracker3.turn_lease))
        _capture(run_session.run_session, _PFClient(rec3, tracker3), ctx,
                 "wave6", schedule2, "hi", False)
    check("C: segment-boundary swap ran UNDER the lease (held)",
          ("swap", True, "ollama/b") in rec3, f"rec3={rec3}")

    # -- C4: /api/session/start refuses (409) with the exact being_busy bytes --
    req = types.SimpleNamespace(
        being="wave6x", schedule=[{"model": "ollama/m", "turns": 1}],
        opening_prompt="hi", audio=False)
    start_common = [
        mock.patch.object(server, "_safe_being_name", lambda n: True),
        # Each file its own path (the run log and session_control used to
        # share one here; an unreadable session_control now refuses a start —
        # Kimi L10 — and a run log is not a session record).
        mock.patch.object(being_config, "resolve_within",
                          lambda *a, **k: root / str(a[-1])),
        mock.patch.object(being_config, "load", lambda b: {"status": "active"}),
        mock.patch.object(being_config, "capability",
                          lambda b, c, default=False: True),
        mock.patch.object(server, "_runner_running_for", lambda b: False),
    ]
    with contextlib.ExitStack() as st:
        for p in start_common:
            st.enter_context(p)
        st.enter_context(mock.patch.object(oc_mod, "lease_busy", lambda b: True))
        resp = asyncio.run(server.session_start(req))
    check("C: session/start returns 409 when lease_busy",
          getattr(resp, "status_code", None) == 409,
          f"status={getattr(resp, 'status_code', None)}")
    body = json.loads(bytes(resp.body))
    expect_body = {
        "error": "being_busy",
        "message": ("wave6x is currently mid-turn on another surface (the "
                    "Lounge, Telegram, an Orchestra day, or a Hands run) — "
                    "try again once it is idle"),
    }
    check("C: session/start 409 body is the exact being_busy bytes",
          body == expect_body, f"body={body}")

    # -- C5: NOT busy -> the route proceeds past the gate (spawn stubbed) --
    with contextlib.ExitStack() as st:
        for p in start_common:
            st.enter_context(p)
        st.enter_context(mock.patch.object(oc_mod, "lease_busy", lambda b: False))
        st.enter_context(mock.patch.object(server, "_session_schedule_hold",
                                           lambda *a, **k: None))
        # BUG-57: session_start now feeds the prompt on the child's stdin, so
        # the stubbed Popen must expose a writable/closable stdin.
        st.enter_context(mock.patch(
            "subprocess.Popen",
            lambda *a, **k: types.SimpleNamespace(
                pid=4242,
                stdin=types.SimpleNamespace(write=lambda b: len(b),
                                            close=lambda: None))))
        st.enter_context(mock.patch.object(server, "_write_session_control_atomic",
                                           lambda b, p: None))
        resp2 = asyncio.run(server.session_start(req))
    check("C: session/start proceeds when NOT busy (a gate, not always-409)",
          isinstance(resp2, dict) and resp2.get("ok") is True, f"resp2={resp2}")


# ── section D: BUG-09 local beings clamped to the 32K window ─────────────────

class _StubLLM:
    def __init__(self, cw=128000):
        self.context_window = cw
        self.handle = "ollama/m-old"
        self.model = "ollama/m-old"
        self.max_tokens = 4096
        self.max_reasoning_tokens = 1024

    def model_dump(self):
        return {"context_window": self.context_window, "handle": self.handle,
                "model": self.model, "max_tokens": self.max_tokens,
                "max_reasoning_tokens": self.max_reasoning_tokens}


class _WinClient:
    """Records every context_window write and reflects it on read-back."""
    def __init__(self, cw=128000, block_id="b1"):
        self.updates: list[int] = []
        self.llm = _StubLLM(cw)
        outer = self
        self.agents = types.SimpleNamespace(
            create=lambda **k: types.SimpleNamespace(id="agent-x"),
            retrieve=lambda agent_id=None: types.SimpleNamespace(llm_config=outer.llm),
            update=self._update,
            delete=lambda agent_id=None, **k: None,
            list=lambda name=None, **k: [],  # name-uniqueness check -> unique
            blocks=types.SimpleNamespace(attach=lambda *a, **k: None,
                                         list=lambda **k: []),
        )
        # blocks.create returns no id -> provision stops cleanly right AFTER the
        # window branch (the window clamp is the only thing under test here).
        self.blocks = types.SimpleNamespace(
            create=lambda **k: types.SimpleNamespace(id=block_id),
            delete=lambda *a, **k: None)

    def _update(self, agent_id=None, llm_config=None, model=None, **k):
        if llm_config and "context_window" in llm_config:
            if llm_config["context_window"] != self.llm.context_window:
                self.updates.append(llm_config["context_window"])
            self.llm.context_window = llm_config["context_window"]
        if llm_config and "temperature" in llm_config:
            self.temps = getattr(self, "temps", []) + [llm_config["temperature"]]
            self.llm.temperature = llm_config["temperature"]


class _WinClientLC(_WinClient):
    """_WinClient plus a registry: models.list() answers max_context_window=reg
    for openai-proxy/x (reg=None -> the registry cannot say)."""
    def __init__(self, cw=131072, reg=131072, block_id="b1"):
        super().__init__(cw=cw, block_id=block_id)
        self.llm.handle = "openai-proxy/x"
        self.models = types.SimpleNamespace(list=lambda: [
            types.SimpleNamespace(handle="openai-proxy/x", max_context_window=reg)])


def _test_bug09(root: Path) -> None:
    # R2-001 fallout (found by residue_report, 2026-07-16): the real
    # provisioners now take the per-being lifecycle lock at
    # provisioner.BEINGS_ROOT, so this section's provision_* calls dropped
    # .{wbapi,wbbad,wblocal,hearth-probe-wl}.lock dotfiles on the LIVE
    # beings root on EVERY suite run. Redirect the root for the whole section.
    lock_root = root / "beings_bug09"
    lock_root.mkdir(parents=True, exist_ok=True)
    with mock.patch.object(provisioner, "BEINGS_ROOT", lock_root):
        _run_bug09(root)


def _run_bug09(root: Path) -> None:
    # -- D1: local_target_window reduce-only contract --
    ltw = model_swap.local_target_window
    cases = [
        ("128000 -> 32768 (arch-max local default)", ltw(128000), 32768),
        ("16000 -> None (already small; left alone)", ltw(16000), None),
        ("exactly 32768 -> None", ltw(32768), None),
        ("override 65536 reduces from 128000", ltw(128000, 65536), 65536),
        ("override 200000 (>= current) -> None (never enlarge)",
         ltw(128000, 200000), None),
        ("non-int current -> None", ltw(None), None),
    ]
    for label, got, want in cases:
        check(f"D: local_target_window {label}", got == want, f"got={got}")

    # -- D2: _clamp_local_window writes 32768 via the full-dict round-trip --
    res = provisioner.ProvisionResult(status="ok", name="x", kind="being")
    c = _WinClient(cw=128000)
    provisioner._clamp_local_window(c, "agent-x", {}, res)
    check("D: _clamp_local_window writes context_window=32768 for a 128000 local",
          c.updates == [32768], f"updates={c.updates}")
    c2 = _WinClient(cw=16000)
    provisioner._clamp_local_window(c2, "agent-x", {}, res)
    check("D: _clamp_local_window leaves an already-small (16000) local alone",
          c2.updates == [], f"updates={c2.updates}")
    c3 = _WinClient(cw=128000)
    provisioner._clamp_local_window(c3, "agent-x", {"context_window": 65536}, res)
    check("D: _clamp_local_window honors a cfg override (reduce to 65536)",
          c3.updates == [65536], f"updates={c3.updates}")

    # -- D4 (2026-09-12): a llama.cpp handle follows its served window --
    ltc = model_swap.llamacpp_target_window
    for label, got, want in [
        ("131072 -> 118000 (served minus 12288 headroom, floor to 1000)",
         ltc(131072), 118000),
        ("65536 -> 53000", ltc(65536), 53000),
        ("override 100000 under the ceiling is honored", ltc(131072, 100000), 100000),
        ("override 200000 is capped at the ceiling", ltc(131072, 200000), 118000),
        ("non-int -> None", ltc(None), None),
        ("tiny registry (8192) -> None (under the 4096 floor)", ltc(8192), None),
    ]:
        check(f"D4: llamacpp_target_window {label}", got == want, f"got={got}")
    check("D4: is_llamacpp_handle recognises openai-proxy/ only",
          model_swap.is_llamacpp_handle("openai-proxy/x")
          and not model_swap.is_llamacpp_handle("ollama/x")
          and not model_swap.is_llamacpp_handle(None), "")
    c4 = _WinClientLC(cw=131072, reg=131072)
    provisioner._clamp_local_window(c4, "agent-x", {"model": "openai-proxy/x"}, res)
    check("D4: _clamp_local_window sets 118000 for a llama.cpp handle registered at 131072",
          c4.updates == [118000], f"updates={c4.updates}")
    c5 = _WinClientLC(cw=32768, reg=131072)
    check("D4: local_window_target ENLARGES a 32768 being swapped onto a 128K llama.cpp handle",
          model_swap.local_window_target(c5, "openai-proxy/x", 32768) == 118000, "")
    c6 = _WinClientLC(cw=131072, reg=None)
    check("D4: registry unreadable -> falls back to the create-time window",
          model_swap.local_window_target(c6, "openai-proxy/x", 131072) == 118000, "")
    check("D4: an already-right llama.cpp window is left alone (None)",
          model_swap.local_window_target(c5, "openai-proxy/x", 118000) is None, "")
    check("D4: an Ollama handle still follows the reduce-only 32768 rule",
          model_swap.local_window_target(c6, "ollama/x", 128000) == 32768, "")
    # -- D5 (2026-09-12): the card's sampling rides the same step --
    prof = model_swap.llamacpp_profile("openai-proxy/qwen3-235b-2507")
    check("D5: the 235B's card profile is temperature 0.7 (instruct-only)",
          prof is not None and prof.get("temperature") == 0.7, f"prof={prof}")
    check("D5: no profile for an Ollama handle or an unknown alias",
          model_swap.llamacpp_profile("ollama/x") is None
          and model_swap.llamacpp_profile("openai-proxy/no-such-alias") is None, "")
    c7 = _WinClientLC(cw=131072, reg=131072); c7.llm.handle = "openai-proxy/qwen3-235b-2507"
    c7.llm.temperature = 1.0
    t = model_swap.apply_llamacpp_profile(c7, "agent-x")
    check("D5: apply_llamacpp_profile writes 0.7 over Letta's 1.0 default (full-dict, handle kept)",
          t == 0.7 and getattr(c7, "temps", []) == [0.7] and c7.llm.handle == "openai-proxy/qwen3-235b-2507", f"t={t} temps={getattr(c7,'temps',None)}")
    check("D5: a second apply is a no-op",
          model_swap.apply_llamacpp_profile(c7, "agent-x") is None and getattr(c7, "temps", []) == [0.7], "")
    c8 = _WinClientLC(cw=131072, reg=131072); c8.llm.handle = "openai-proxy/gemma4-26b-a4b"; c8.llm.temperature = 1.0
    check("D5: a card that says 1.0 leaves Letta's 1.0 alone",
          model_swap.apply_llamacpp_profile(c8, "agent-x") is None, "")
    res5 = provisioner.ProvisionResult(status="ok", name="x", kind="being")
    c9 = _WinClientLC(cw=131072, reg=131072); c9.llm.handle = "openai-proxy/qwen3-235b-2507"; c9.llm.temperature = 1.0
    provisioner._clamp_local_window(c9, "agent-x", {"model": "openai-proxy/qwen3-235b-2507"}, res5)
    check("D5: create applies window AND temperature, and says so",
          c9.updates == [118000] and getattr(c9, "temps", []) == [0.7]
          and any("temperature set to 0.7" in w for w in res5.warnings), f"updates={c9.updates} temps={getattr(c9,'temps',None)} warnings={res5.warnings}")

    # -- D3: provision_being lands a LOCAL at 32768 --
    cb = _WinClient(cw=128000, block_id=None)  # block_id=None halts after window
    _capture(provisioner.provision_being, cb,
             {"name": "wblocal", "model": "ollama/m-local"})
    check("D: provision_being clamps a LOCAL to 32768", cb.updates == [32768],
          f"updates={cb.updates}")

    # -- D4: provision_probe lands a LOCAL at 32768 (separate entry point) --
    cp = _WinClient(cw=128000, block_id=None)
    _capture(provisioner.provision_probe, cp,
             {"name": "hearth-probe-wl", "category": "smoke",
              "purpose": "window clamp check", "model": "ollama/m-local",
              "tools": []})
    check("D: provision_probe clamps a LOCAL to 32768", cp.updates == [32768],
          f"updates={cp.updates}")

    # -- D5: the API path is UNCHANGED (no 32K local clamp) --
    ca = _WinClient(cw=128000, block_id=None)
    with mock.patch.object(model_swap, "clamp_window", lambda *a, **k: None):
        _capture(provisioner.provision_being, ca,
                 {"name": "wbapi", "model": "anthropic/claude-opus-4-6"})
    check("D: provision_being on an API model does NOT apply the 32K local clamp",
          32768 not in ca.updates, f"updates={ca.updates}")

    # -- D-BUG42: a label-less memory_block fails cleanly in step-1, BEFORE any
    #    agent is created (was a post-create KeyError -> rollback / 500). --
    cbad = _WinClient(cw=128000, block_id=None)
    _creates: list[int] = []
    _orig_create = cbad.agents.create
    cbad.agents.create = lambda **k: (_creates.append(1), _orig_create(**k))[1]
    rvbad, _obad = _capture(
        provisioner.provision_being, cbad,
        {"name": "wbbad", "model": "ollama/m-local",
         "memory_blocks": [{"value": "no label here"}]})
    _sbad = getattr(rvbad, "status", rvbad)
    check("D: BUG-42 label-less memory_block -> failed in step-1, no agent created",
          _sbad == "failed" and cbad.updates == [] and _creates == [],
          f"status={_sbad} updates={cbad.updates} creates={len(_creates)}")

    # -- D6: swap-onto-local via manage_router model/apply clamps to 32768 --
    beings = root / "beings09"
    beings.mkdir(parents=True, exist_ok=True)
    (beings / "wave6m.yaml").write_text(
        "schema_version: 1\nstatus: prepared_home\nagent_id: agent-x\n",
        encoding="utf-8")
    LOCAL = "ollama/mistral-small:24b"
    # model_swap's settlement step reads the menu file itself: give it one
    # that names this fixture's local body, so trimming the real menu
    # (2026-10-24: every Ollama chat row left it) does not change this case.
    menu = root / "model_options09.json"
    menu.write_text(json.dumps({"api_models": [],
                                "local_models": [{"value": LOCAL}]}),
                    encoding="utf-8")
    client = _WinClient(cw=128000)

    def _swap(cl, agent_id, target, **kw):
        # the swap resets context_window to the new local's raw arch default
        client.llm.context_window = 128000
        client.llm.handle = target
        client.llm.model = target
        return {"before": "ollama/m-old", "after": target, "mrt_preserved": True}

    class _PermLock:
        def __init__(self):
            self._locked = False

        def locked(self):
            return self._locked

        # Since integration review I1 the guard acquires the lock and hands
        # it to one owned job, which releases it when the job ends.
        async def acquire(self):
            self._locked = True
            return True

        def release(self):
            self._locked = False

        async def __aenter__(self):
            self._locked = True
            return self

        async def __aexit__(self, *e):
            self._locked = False
            return False

    class _PermLease:
        LeaseBusy = type("LeaseBusy", (Exception,), {})

        def lease_busy(self, name):
            return False

        @contextlib.contextmanager
        def turn_lease(self, name, holder, **kw):
            yield

    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(being_config, "BEINGS_ROOT", beings))
        st.enter_context(mock.patch.object(
            manage_router, "_snapshot_gate", lambda *a, **k: ("snap-1", None)))
        st.enter_context(mock.patch.object(
            manage_router, "_load_model_allowlist", lambda: {LOCAL}))
        st.enter_context(mock.patch.object(
            model_swap, "_MODEL_OPTIONS_PATH", menu))
        st.enter_context(mock.patch.object(
            manage_router, "_derive_governance",
            lambda **k: {"purpose_profile": "prepared_home",
                         "lifecycle_state": "active"}))
        st.enter_context(mock.patch.object(
            manage_router, "_model_of", lambda state: "ollama/m-old"))
        # _retrieve / _resolve are closures inside create_manage_router — they run
        # for real off the fake client + the wave6m.yaml manifest written above.
        st.enter_context(mock.patch.object(
            model_swap, "two_step_model_swap", _swap))
        router = manage_router.create_manage_router(
            client=client, get_lock=(lambda aid: _PermLock()),
            lease=_PermLease(), beings_root=beings,
            probes_root=root / "p09", backups_root=root / "b09")
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        resp = TestClient(app).post(
            "/api/manage/agents/wave6m/model/apply",
            json={"confirm_name": "wave6m",
                  "confirm_phrase": "MODEL wave6m", "model": LOCAL})
    ok = resp.status_code == 200
    check("D: swap-onto-local via model/apply returns 200", ok, resp.text[:200])
    check("D: swap-onto-local (WBC model/apply) clamps context_window to 32768",
          32768 in client.updates
          and (resp.json().get("context_window_after") == 32768 if ok else False),
          f"updates={client.updates} body={resp.text[:160]}")

    # -- D7: the LOUNGE route (/api/agent/model) swap-onto-local clamps too --
    # (parity: the Lounge dropdown must not be the one unclamped swap surface.)
    import turn_lease as _tl
    lbeings = root / "beings09l"
    lbeings.mkdir(parents=True, exist_ok=True)
    (lbeings / "wave6l.yaml").write_text(
        "schema_version: 1\nstatus: active\nagent_id: agent-x\nname: wave6l\n",
        encoding="utf-8")
    (root / "leases09l").mkdir(parents=True, exist_ok=True)
    lclient = _WinClient(cw=128000)

    def _lswap(cl, agent_id, target, **kw):
        lclient.llm.context_window = 128000  # swap resets to the local arch default
        lclient.llm.handle = target
        lclient.llm.model = target
        return {"before": "ollama/m-old", "after": target, "mrt_preserved": True}

    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(being_config, "BEINGS_ROOT", lbeings))
        st.enter_context(mock.patch.object(_tl, "LEASES_DIR", root / "leases09l"))
        st.enter_context(mock.patch.object(server, "client", lclient))
        st.enter_context(mock.patch.object(server, "_model_allowlist",
                                           lambda: {LOCAL}))
        st.enter_context(mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                                           menu))
        st.enter_context(mock.patch.object(server, "_archived_agent_ids",
                                           lambda: set()))
        st.enter_context(mock.patch.object(server, "_snapshot_gate",
                                           lambda *a, **k: (None, None)))
        st.enter_context(mock.patch.object(model_swap, "two_step_model_swap",
                                           _lswap))
        lresp = TestClient(server.app).post(
            "/api/agent/model", json={"being": "wave6l", "model": LOCAL})
    lok = lresp.status_code == 200
    check("D: Lounge route (/api/agent/model) swap-onto-local clamps to 32768",
          lok and lresp.json().get("context_window_after") == 32768
          and 32768 in lclient.updates,
          f"status={lresp.status_code} updates={lclient.updates} "
          f"body={lresp.text[:160]}")


# ── section E: BUG-19 registrars refresh tool source (unconditional upsert) ──
# The three registrars that used to print [EXISTS] and reuse a pre-existing
# global tool WITHOUT re-upserting its source (register_chamber_tools,
# register_stop_session_tool, register_hands_tool). A being-tool source fix
# (e.g. BUG-47's symlink skip) could therefore never deploy on a re-run. The
# lattice pattern is the reference: detach the being's attached copies,
# unconditionally upsert (refresh source), re-attach. Each registrar's main()
# live-run path is driven against a fake client whose tool set ALREADY holds
# the rendered tools (the [EXISTS] trigger). Contract: upsert fires for EVERY
# rendered tool even when it pre-exists; the attached copy is detached then
# re-attached so the fresh source binds.

_DEF19 = re.compile(r"def\s+(\w+)\s*\(")


class _Tool19:
    __slots__ = ("id", "name")

    def __init__(self, tid: str, name: str):
        self.id = tid
        self.name = name


class _State19:
    def __init__(self):
        self.global_tools: dict[str, _Tool19] = {}  # name -> tool
        self.attached: list[_Tool19] = []
        self.upserted: list[str] = []        # recorder: names upserted
        self.detached: list[str] = []        # recorder: tool ids detached
        self.attached_calls: list[str] = []  # recorder: tool ids attached
        self._n = 0

    def reset_recorders(self) -> None:
        self.upserted, self.detached, self.attached_calls = [], [], []


class _GlobalTools19:
    def __init__(self, s: _State19):
        self.s = s

    def list(self, name=None, limit=None):
        return list(self.s.global_tools.values())

    def upsert(self, source_code=None, **kw):  # **kw: OCT-06 return_char_limit
        m = _DEF19.search(source_code or "")
        name = m.group(1) if m else None
        self.s.upserted.append(name)
        t = self.s.global_tools.get(name)
        if t is None:  # upsert-by-name: id stable on refresh, new on create
            self.s._n += 1
            t = _Tool19(f"tool-{self.s._n}", name)
            self.s.global_tools[name] = t
        return t


class _AgentTools19:
    def __init__(self, s: _State19):
        self.s = s

    def list(self, agent_id=None, limit=1000):
        return list(self.s.attached)

    def detach(self, tool_id, agent_id=None):
        self.s.detached.append(tool_id)
        self.s.attached = [t for t in self.s.attached if t.id != tool_id]

    def attach(self, tool_id, agent_id=None):
        self.s.attached_calls.append(tool_id)
        if not any(t.id == tool_id for t in self.s.attached):
            for t in self.s.global_tools.values():
                if t.id == tool_id:
                    self.s.attached.append(t)
                    break


class _Agents19:
    def __init__(self, s: _State19):
        self.tools = _AgentTools19(s)


class _FakeClient19:
    def __init__(self, s: _State19):
        self.tools = _GlobalTools19(s)
        self.agents = _Agents19(s)


@contextlib.contextmanager
def _patched19(mod, state: _State19, being: str, tmp: Path):
    saved: dict = {}
    for attr in ("Letta", "load_env", "resolve_agent_id_from_yaml"):
        saved[attr] = getattr(mod, attr)
    mod.Letta = lambda *a, **k: _FakeClient19(state)
    mod.load_env = lambda: {"LETTA_BASE_URL": "http://127.0.0.1:8283",
                            "LETTA_SERVER_PASSWORD": "pw"}
    mod.resolve_agent_id_from_yaml = lambda being: "agent-1"
    if hasattr(mod, "BEINGS_ROOT"):
        saved["BEINGS_ROOT"] = mod.BEINGS_ROOT
        mod.BEINGS_ROOT = tmp / "beings"
    saved_argv = sys.argv
    sys.argv = ["prog", "--being", being]
    try:
        yield
    finally:
        for k, v in saved.items():
            setattr(mod, k, v)
        sys.argv = saved_argv


def _test_bug19(root: Path) -> None:
    for label, mod in (("chamber", rct), ("stop_session", rss), ("hands", rht)):
        tmp = root / f"reg19_{label}"
        tmp.mkdir(parents=True, exist_ok=True)
        state = _State19()
        being = "wave-f-reg-check"

        # Phase 1: empty substrate -> CREATE + attach every rendered tool.
        with _patched19(mod, state, being, tmp):
            rv, _out = _capture(mod.main)
        primed = {t.name for t in state.attached}
        check(f"E[{label}]: first run created + attached every rendered tool",
              rv == 0 and len(primed) >= 1 and set(state.upserted) == primed,
              f"rv={rv} primed={sorted(primed)} upserted={sorted(str(x) for x in state.upserted)}")

        # Phase 2: the [EXISTS] scenario — re-run against the primed substrate.
        state.reset_recorders()
        with _patched19(mod, state, being, tmp):
            rv2, _out2 = _capture(mod.main)
        check(f"E[{label}]: re-run UPSERTS every pre-existing tool (source refresh)",
              rv2 == 0 and set(state.upserted) == primed
              and len(state.upserted) == len(primed),
              f"rv={rv2} upserted={sorted(str(x) for x in state.upserted)} want={sorted(primed)}")
        check(f"E[{label}]: re-run DETACHES each attached copy before re-attach",
              len(state.detached) == len(primed),
              f"detached={len(state.detached)} want={len(primed)}")
        check(f"E[{label}]: re-run RE-ATTACHES every rendered tool",
              len(state.attached_calls) == len(primed),
              f"attached_calls={len(state.attached_calls)} want={len(primed)}")


# ── section G: GPT-NEW-010 — teardown fails closed on block/tool residue ─────

def _residue_state(*, own_blocks, own_tool, fail_block=None, fail_tool=None,
                   sibling=None, shared_block=None, own_tool_on_sibling=False):
    """Being res/agent-res with its own block(s) + tool, optionally a LIVE
    sibling that shares a block and/or co-holds res's tool (correctly retained),
    and optional injected delete failures. No sleeptime group -> no sidecar sweep,
    so the sibling stays alive through res's teardown."""
    s = _State()
    s.agents = {"agent-res": {"name": "res", "alive": True}}
    s.blocks_attached = {"agent-res": list(own_blocks)}
    s.tool_names = [own_tool]
    if sibling:
        s.agents[sibling] = {"name": "sib", "alive": True}
        if shared_block:
            s.blocks_attached["agent-res"].append(shared_block)
            s.blocks_attached[sibling] = [shared_block]
        if own_tool_on_sibling:
            s.tools_attached[sibling] = [own_tool]   # res's tool co-attached to sib
    if fail_block:
        s.fail_block_ids = {fail_block}
    if fail_tool:
        s.fail_tool_ids = {fail_tool}
    return s


def _test_gpt_new_010(root: Path) -> None:
    beings = root / "beings010"
    orch = root / "orchestra010"
    beings.mkdir(parents=True, exist_ok=True)
    orch.mkdir(parents=True, exist_ok=True)

    def _drive(state):
        _write_manifest(beings, "res", "agent-res")   # teardown unlinks it each run
        args = types.SimpleNamespace(name="res", confirmed=True, dry_run=False,
                                     external_ack=False)
        with _patched(state, beings, orch):
            return _capture(bl.cmd_delete, args)

    # G1 — clean teardown: own blocks + own tool all delete -> full removal (0).
    s = _residue_state(own_blocks=["blk-res-1", "blk-res-2"],
                       own_tool="journal_write_res")
    rv, _out = _drive(s)
    check("G1 clean teardown (own blocks + tool all removed) -> exits 0", rv == 0,
          f"rv={rv!r}")
    check("G1 the being's own blocks + tool were actually deleted",
          set(s.deleted_blocks) == {"blk-res-1", "blk-res-2"}
          and s.deleted_tools == ["tool-journal_write_res"],
          f"blocks={s.deleted_blocks} tools={s.deleted_tools}")

    # G2 — own-BLOCK delete FAILS (orphan survives) -> die (residue: block).
    s = _residue_state(own_blocks=["blk-res-own"], own_tool="journal_write_res",
                       fail_block="blk-res-own")
    rv, out = _drive(s)
    check("G2 own-block delete fails (orphan) -> teardown DIES (RED reported "
          "full removal)", rv == ("SystemExit", 2), f"rv={rv!r}")
    check("G2 the die names block residue ('block(s)')",
          "verification failed" in out.lower() and "block(s)" in out.lower(),
          out[-160:])

    # G3 — own-TOOL deregister FAILS (still registered) -> die (residue: tool).
    s = _residue_state(own_blocks=["blk-res-1"], own_tool="journal_write_res",
                       fail_tool="tool-journal_write_res")
    rv, out = _drive(s)
    check("G3 own-tool deregister fails (still registered) -> teardown DIES",
          rv == ("SystemExit", 2), f"rv={rv!r}")
    check("G3 the die names tool residue ('tool(s)')",
          "verification failed" in out.lower() and "tool(s)" in out.lower(),
          out[-160:])

    # G4 — a SHARED block + res's tool, each still on a LIVE sibling (delete
    #      refused / deregister skipped): correctly RETAINED, NOT residue -> 0.
    #      (Proves the check is not too strict.)
    _write_manifest(beings, "sib", "agent-sib")
    s = _residue_state(own_blocks=["blk-res-1"], own_tool="journal_write_res",
                       sibling="agent-sib", shared_block="blk-shared",
                       fail_block="blk-shared", own_tool_on_sibling=True)
    rv, out = _drive(s)
    check("G4 shared block + tool retained on a live sibling -> NOT residue (0)",
          rv == 0, f"rv={rv!r} tail={out[-160:]}")
    check("G4 the shared block + the sibling-held tool were NOT deleted",
          "blk-shared" not in s.deleted_blocks
          and "tool-journal_write_res" not in s.deleted_tools,
          f"del_blocks={s.deleted_blocks} del_tools={s.deleted_tools}")
    check("G4 the being's OWN (unshared) block WAS removed",
          "blk-res-1" in s.deleted_blocks, f"del_blocks={s.deleted_blocks}")

    check("G containment: teardown roots stay under the tempdir",
          str(beings).startswith(str(root)) and str(orch).startswith(str(root)),
          "")


# ── section H: FIP-1 — never delete a block another live agent still holds ───

def _test_fip1(root: Path) -> None:
    """FIP-1: client.blocks.delete is a GLOBAL delete (empirically proven), so
    teardown must RETAIN a captured block still attached to another live agent and
    remove only the being's OWN blocks. This is DISTINCT from G4, which rigs the
    shared block's delete to FAIL (testing 010's verify): here NO fail is injected,
    so blocks.delete would SUCCEED (globally) if called — a pre-fix teardown would
    silently DESTROY the sibling's block. That cross-being data loss is what FIP-1
    guards. Fake Letta; no live agents."""
    beings = root / "beingsF1"
    orch = root / "orchestraF1"
    beings.mkdir(parents=True, exist_ok=True)
    orch.mkdir(parents=True, exist_ok=True)
    _write_manifest(beings, "sib", "agent-sib")   # a different being's live agent

    def _drive(state):
        _write_manifest(beings, "res", "agent-res")   # teardown unlinks it each run
        args = types.SimpleNamespace(name="res", confirmed=True, dry_run=False,
                                     external_ack=False)
        with _patched(state, beings, orch):
            return _capture(bl.cmd_delete, args)

    # res owns blk-res-own (only res holds it); blk-shared is on res AND a LIVE
    # sibling. NO fail_block — the delete would SUCCEED (global) if called, so a
    # pre-fix teardown deletes blk-shared and destroys it for agent-sib (RED). The
    # FIP-1 fix retains it because agent-sib (still live after res's teardown) holds
    # it. res has no sleeptime group, so the sibling is never swept.
    s = _residue_state(own_blocks=["blk-res-own"], own_tool="journal_write_res",
                       sibling="agent-sib", shared_block="blk-shared")
    rv, out = _drive(s)
    check("H1 FIP-1: teardown with a live-shared block exits 0 (retained, not "
          "residue — verify not tripped)", rv == 0, f"rv={rv!r} tail={out[-160:]}")
    check("H1 FIP-1 SAFETY: the live-shared block was RETAINED, NOT deleted "
          "(no cross-being data loss)", "blk-shared" not in s.deleted_blocks,
          f"del_blocks={s.deleted_blocks}")
    check("H1 FIP-1: the shared block is STILL attached to the live sibling",
          s.blocks_attached.get("agent-sib") == ["blk-shared"],
          f"sib_blocks={s.blocks_attached.get('agent-sib')}")
    check("H1 FIP-1 CONTROL: the being's OWN (unshared) block WAS deleted "
          "(cleanup keeps its teeth)", "blk-res-own" in s.deleted_blocks,
          f"del_blocks={s.deleted_blocks}")


# ── section I: R2-002 — all-or-nothing attachment enumeration ────────────────

def _raises_exc(fn, *a) -> bool:
    try:
        fn(*a)
        return False
    except Exception:
        return True


def _test_r2_002(root: Path) -> None:
    """R2-002: a PARTIAL attachment inventory (one live sibling's blocks.list
    THROWS while others succeed) must NOT let a block that sibling holds fall
    through to the GLOBAL client.blocks.delete. Enumeration is all-or-nothing:
    unreadable -> retain everything (delete none) AND the teardown verdict is
    INCOMPLETE, never 'full removal'. Empty list != unreadable. Fake Letta."""
    beings = root / "beingsR2"
    orch = root / "orchR2"
    beings.mkdir(parents=True, exist_ok=True)
    orch.mkdir(parents=True, exist_ok=True)

    # I1 — unit (BOTH implementations): an EMPTY list is fine (nothing attached);
    #      a THROW from any one live agent makes the whole inventory RAISE.
    s = _State()
    s.agents = {"a1": {"name": "a1", "alive": True},
                "a2": {"name": "a2", "alive": True}}
    s.blocks_attached = {"a1": ["blk-1"], "a2": []}     # a2 legitimately empty
    cl = _FakeClient(s)
    check("I1 empty list is NOT 'unreadable' — bl enumeration succeeds",
          not _raises_exc(bl._attached_block_ids, cl))
    check("I1 empty list is NOT 'unreadable' — pl enumeration succeeds",
          not _raises_exc(pl._attached_block_ids, cl))
    s.fail_block_list_agents = {"a2"}                   # a2 now THROWS
    check("I1 being_lifecycle._attached_block_ids RAISES on a partial inventory",
          _raises_exc(bl._attached_block_ids, cl))
    check("I1 probe_lifecycle._attached_block_ids RAISES on a partial inventory",
          _raises_exc(pl._attached_block_ids, cl))

    # I2 — behavioral (being_lifecycle): res owns blk-shared that a LIVE sibling
    #      also holds; the sibling's blocks.list THROWS during the recheck. The
    #      global mine (delete blk-shared, destroying the sibling's copy) must be
    #      defused: NO blocks.delete at all, and the teardown DIES incomplete.
    _write_manifest(beings, "res", "agent-res")
    s = _State()
    s.agents = {"agent-res": {"name": "res", "alive": True},
                "agent-sib": {"name": "sib", "alive": True}}
    s.blocks_attached = {"agent-res": ["blk-shared"], "agent-sib": ["blk-shared"]}
    s.fail_block_list_agents = {"agent-sib"}            # the unreadable sibling
    args = types.SimpleNamespace(name="res", confirmed=True, dry_run=False,
                                 external_ack=False)
    with _patched(s, beings, orch):
        rv, out = _capture(bl.cmd_delete, args)
    check("I2 partial inventory -> teardown DIES incomplete (not full removal)",
          rv == ("SystemExit", 2), f"rv={rv!r} tail={out[-160:]}")
    check("I2 the die names the incomplete inventory",
          "attachment inventory incomplete" in out.lower(), out[-200:])
    check("I2 NO blocks.delete was called at all (the global mine is defused)",
          s.deleted_blocks == [], f"deleted_blocks={s.deleted_blocks}")
    check("I2 the shared block is STILL attached to the live sibling",
          s.blocks_attached.get("agent-sib") == ["blk-shared"],
          f"sib blocks={s.blocks_attached.get('agent-sib')}")


# ── section J: R2-003 — teardown must not claim success it hasn't verified ────

def _test_r2_003(root: Path) -> None:
    """R2-003 (being_lifecycle): (a) REFUSE when the initial ownership inventory
    is unreadable, before any destructive call; (b) a verification QUERY that
    RAISES is UNVERIFIABLE, never silently 'no residue'; (c) verify the substrate
    BEFORE removing the scaffold/manifest recovery anchors, so a failed teardown
    leaves an inspectable, retryable home. Fake Letta."""
    beings = root / "beingsR3"
    orch = root / "orchR3"
    beings.mkdir(parents=True, exist_ok=True)
    orch.mkdir(parents=True, exist_ok=True)

    def _args():
        return types.SimpleNamespace(name="res", confirmed=True, dry_run=False,
                                     external_ack=False)

    def _seed_res():
        _write_manifest(beings, "res", "agent-res")
        (beings / "res").mkdir(exist_ok=True)          # a scaffold dir to guard

    # J1 — REFUSE when the being's OWN attachment inventory is unreadable, in the
    #      read-only phase, before ANY destructive call.
    _seed_res()
    s = _State()
    s.agents = {"agent-res": {"name": "res", "alive": True}}
    s.blocks_attached = {"agent-res": ["blk-res-1"]}
    s.fail_block_list_agents = {"agent-res"}            # OWN inventory unreadable
    with _patched(s, beings, orch):
        rv, out = _capture(bl.cmd_delete, _args())
    check("J1 unreadable initial inventory -> REFUSES (exits non-zero)",
          rv == ("SystemExit", 2), f"rv={rv!r} tail={out[-160:]}")
    check("J1 refusal names the unreadable ownership inventory",
          "ownership inventory is unreadable" in out.lower(), out[-200:])
    check("J1 nothing destroyed — no agent/block delete, anchors intact",
          s.deleted_agents == [] and s.deleted_blocks == []
          and (beings / "res.yaml").exists() and (beings / "res").exists(),
          f"del_agents={s.deleted_agents} del_blocks={s.deleted_blocks}")

    # J2 — a VERIFY query that RAISES = UNVERIFIABLE (not 'no residue'), and the
    #      recovery anchors are still present (verify ran BEFORE anchor removal).
    _seed_res()
    s = _State()
    s.agents = {"agent-res": {"name": "res", "alive": True}}
    s.blocks_attached = {"agent-res": []}
    s.fail_conv_list_agents = {"agent-res"}            # verify's conv query FAILS
    with _patched(s, beings, orch):
        rv, out = _capture(bl.cmd_delete, _args())
    check("J2 verify-query failure -> teardown DIES unverifiable (not success)",
          rv == ("SystemExit", 2), f"rv={rv!r} tail={out[-200:]}")
    check("J2 the die is explicitly UNVERIFIABLE (never silently 'no residue')",
          "unverifiable" in out.lower(), out[-200:])
    check("J2 ORDERING: manifest + scaffold STILL EXIST after a failed verify",
          (beings / "res.yaml").exists() and (beings / "res").exists(),
          f"manifest={(beings/'res.yaml').exists()} scaffold={(beings/'res').exists()}")

    # J3 — RESIDUE present (own-block delete FAILS -> unshared orphan) -> die
    #      naming it; ORDERING: the recovery anchors are still present for retry.
    _seed_res()
    s = _State()
    s.agents = {"agent-res": {"name": "res", "alive": True}}
    s.blocks_attached = {"agent-res": ["blk-res-own"]}
    s.fail_block_ids = {"blk-res-own"}                 # delete throws -> orphan
    with _patched(s, beings, orch):
        rv, out = _capture(bl.cmd_delete, _args())
    check("J3 orphan residue -> teardown DIES naming block residue",
          rv == ("SystemExit", 2) and "block(s)" in out.lower(),
          f"rv={rv!r} tail={out[-200:]}")
    check("J3 ORDERING: manifest + scaffold STILL EXIST after a residue die",
          (beings / "res.yaml").exists() and (beings / "res").exists(),
          f"manifest={(beings/'res.yaml').exists()} scaffold={(beings/'res').exists()}")

    # J4 — CLEAN teardown (own block + tool all removed) with a scaffold dir
    #      present -> exits 0 AND the anchors ARE removed (the reorder didn't
    #      break the happy path).
    _seed_res()
    s = _residue_state(own_blocks=["blk-res-1"], own_tool="journal_write_res")
    s.agents["agent-res"] = {"name": "res", "alive": True}
    with _patched(s, beings, orch):
        rv, _out = _capture(bl.cmd_delete, _args())
    check("J4 clean teardown with a scaffold dir -> exits 0", rv == 0, f"rv={rv!r}")
    check("J4 on success the anchors ARE removed (manifest + scaffold gone)",
          not (beings / "res.yaml").exists() and not (beings / "res").exists(),
          f"manifest={(beings/'res.yaml').exists()} scaffold={(beings/'res').exists()}")

    # J5 — AGENT ALREADY GONE (residue cleanup / retry): the teardown COMPLETES,
    #      removes the home, and honestly reports block residue UNKNOWN — NOT a
    #      false "full removal", NOT an unretryable refusal. AGENT-GONE is NOT the
    #      same as INVENTORY-UNREADABLE.
    _seed_res()
    s = _State()                                   # NO live agent named 'res'
    with _patched(s, beings, orch):
        rv, out = _capture(bl.cmd_delete, _args())
    check("J5 agent-gone -> teardown COMPLETES (exits 0, retryable)", rv == 0,
          f"rv={rv!r} tail={out[-200:]}")
    check("J5 agent-gone reports block residue UNVERIFIED (not full removal)",
          "block residue could not be verified" in out.lower(), out[-200:])
    check("J5 agent-gone still removes the home (manifest + scaffold gone)",
          not (beings / "res.yaml").exists() and not (beings / "res").exists(),
          f"manifest={(beings/'res.yaml').exists()} scaffold={(beings/'res').exists()}")

    # J6 — RETRYABILITY: a run-1 failure (agent deleted, THEN a verify-query
    #      fails) followed by a run-2 retry reaches a COMPLETED state (no trap).
    _seed_res()
    s = _State()
    s.agents = {"agent-res": {"name": "res", "alive": True}}
    s.blocks_attached = {"agent-res": []}
    s.fail_conv_list_agents = {"agent-res"}        # run-1 verify conv query fails
    with _patched(s, beings, orch):
        rv1, out1 = _capture(bl.cmd_delete, _args())
        manifest_after_run1 = (beings / "res.yaml").exists()   # capture BEFORE run 2
        rv2, out2 = _capture(bl.cmd_delete, _args())   # retry; agent now gone
    check("J6 run-1 dies unverifiable with anchors intact",
          rv1 == ("SystemExit", 2) and manifest_after_run1,
          f"rv1={rv1!r} manifest_after_run1={manifest_after_run1}")
    check("J6 run-2 retry COMPLETES (agent now gone) -> exits 0, home removed",
          rv2 == 0 and not (beings / "res.yaml").exists(),
          f"rv2={rv2!r} tail={out2[-200:]}")
    check("J6 run-2 honestly reports block residue unverified",
          "block residue could not be verified" in out2.lower(), out2[-200:])


# ── section K: R2-003 mirrored into probe_lifecycle (behavioral) ─────────────

def _drive_probe(state, beings, orch, *, name="hearth-probe-res", agent="agent-res",
                 status="active"):
    """Drive probe_lifecycle.cmd_delete against the fake substrate. Writes the
    probe MANIFEST (PROBES_DIR — load_manifest) + the being SCAFFOLD (BEINGS_ROOT,
    status 'probe' — _cleanup_probe_scaffold). Returns (rv, out, manifest_path)."""
    with _patched(state, beings, orch):
        mpath = pl.PROBES_DIR / f"{name}.yaml"
        mpath.write_text(
            f"schema_version: 1\nstatus: {status}\nagent_id: {agent}\n"
            "category: payload\nmax_turns: 10\nturn_count: 0\n", encoding="utf-8")
        (beings / name).mkdir(parents=True, exist_ok=True)
        (beings / f"{name}.yaml").write_text(
            f"schema_version: 1\nstatus: probe\nagent_id: {agent}\n", encoding="utf-8")
        args = types.SimpleNamespace(name=name, force=False, dry_run=False)
        rv, out = _capture(pl.cmd_delete, args)
    return rv, out, mpath


def _test_r2_003_probe(root: Path) -> None:
    """R2-003 mirrored COMPLETELY into probe_lifecycle — the transporter
    donor-probe teardown path, which GPT noted 010 never behaviorally tested.
    Fake Letta; no live agents."""
    beings = root / "beingsPK"
    orch = root / "orchPK"
    beings.mkdir(parents=True, exist_ok=True)
    orch.mkdir(parents=True, exist_ok=True)

    # K1 — REFUSE when the probe's OWN inventory is unreadable, before the agent
    #      delete; the manifest anchor stays for retry.
    s = _State()
    s.agents = {"agent-res": {"name": "hearth-probe-res", "alive": True}}
    s.blocks_attached = {"agent-res": ["blk-1"]}
    s.fail_block_list_agents = {"agent-res"}
    rv, out, mpath = _drive_probe(s, beings, orch)
    check("K1 pl unreadable inventory -> REFUSES (exits non-zero)",
          rv == ("SystemExit", 2), f"rv={rv!r} tail={out[-160:]}")
    check("K1 pl nothing destroyed — agent not deleted, manifest intact",
          s.deleted_agents == [] and s.deleted_blocks == [] and mpath.exists(),
          f"del_agents={s.deleted_agents} manifest={mpath.exists()}")

    # K2 — probe_lifecycle now VERIFIES block residue (it never did): an orphan
    #      (own-block delete fails, unshared) -> die naming block(s); ORDERING:
    #      the manifest anchor still EXISTS (verify ran before its removal).
    s = _State()
    s.agents = {"agent-res": {"name": "hearth-probe-res", "alive": True}}
    s.blocks_attached = {"agent-res": ["blk-res-own"]}
    s.fail_block_ids = {"blk-res-own"}
    rv, out, mpath = _drive_probe(s, beings, orch)
    check("K2 pl orphan block residue -> DIES naming block(s) (010 mirrored)",
          rv == ("SystemExit", 2) and "block(s)" in out.lower(),
          f"rv={rv!r} tail={out[-200:]}")
    check("K2 pl ORDERING: the manifest anchor STILL EXISTS after a residue die",
          mpath.exists(), f"manifest={mpath.exists()}")

    # K3 — a verify QUERY that fails -> UNVERIFIABLE, not success; manifest kept.
    s = _State()
    s.agents = {"agent-res": {"name": "hearth-probe-res", "alive": True}}
    s.blocks_attached = {"agent-res": []}
    s.fail_conv_list_agents = {"agent-res"}
    rv, out, mpath = _drive_probe(s, beings, orch)
    check("K3 pl verify-query failure -> DIES unverifiable (not success)",
          rv == ("SystemExit", 2) and "unverifiable" in out.lower(),
          f"rv={rv!r} tail={out[-200:]}")
    check("K3 pl ORDERING: the manifest anchor STILL EXISTS", mpath.exists())

    # K4 — a clean probe teardown -> exits 0 AND the manifest anchor is removed
    #      (the reorder didn't break the happy path).
    s = _State()
    s.agents = {"agent-res": {"name": "hearth-probe-res", "alive": True}}
    s.blocks_attached = {"agent-res": ["blk-res-1"]}
    rv, out, mpath = _drive_probe(s, beings, orch)
    check("K4 pl clean teardown -> exits 0", rv == 0, f"rv={rv!r} tail={out[-200:]}")
    check("K4 pl on success the manifest anchor is removed", not mpath.exists())

    # K5 — AGENT ALREADY GONE (retryability). probe_lifecycle handles a manifest
    #      whose agent vanished via a deliberate two-step path: (a) QUARANTINE the
    #      contradiction (active YAML, no live agent — investigate), then (b)
    #      residue-clean the quarantined probe. Both steps are honest (no false
    #      full removal) and the sequence completes — it is NOT a trap.
    s = _State()                                   # no live agent
    rv, out, mpath = _drive_probe(s, beings, orch, status="active")
    check("K5a pl agent-gone + active -> QUARANTINES (contradiction gate, rv 2)",
          rv == ("SystemExit", 2) and "quarantin" in out.lower(),
          f"rv={rv!r} tail={out[-200:]}")
    check("K5a pl the manifest is KEPT (not a false full removal)", mpath.exists())

    s = _State()                                   # no live agent
    rv, out, mpath = _drive_probe(s, beings, orch, status="quarantined")
    check("K5b pl quarantined + agent-gone -> residue-cleaned, COMPLETES (rv 0)",
          rv == 0, f"rv={rv!r} tail={out[-200:]}")
    check("K5b pl reports block residue UNVERIFIED (not a verified full removal)",
          "block residue could not be verified" in out.lower(), out[-300:])
    check("K5b pl removes the manifest anchor (residue cleaned)", not mpath.exists())


# ── section L: R2-001 — being_lifecycle holds the per-being lifecycle lock ────

def _test_r2_001_lock(root: Path) -> None:
    """R2-001: being_lifecycle.cmd_delete holds the per-being LIFECYCLE lock across
    the teardown, so a concurrent creator/destroyer of this being makes it REFUSE
    (die busy) rather than interleave and destroy each other's work. Deterministic:
    hold the lock from an independent fd; a short timeout keeps the test fast."""
    import being_config
    import file_lock
    import fcntl as _fcntl
    import os as _os
    beings = root / "beingsL"
    orch = root / "orchL"
    beings.mkdir(parents=True, exist_ok=True)
    orch.mkdir(parents=True, exist_ok=True)
    _write_manifest(beings, "res", "agent-res")
    s = _State()
    s.agents = {"agent-res": {"name": "res", "alive": True}}
    saved_to = being_config.LIFECYCLE_LOCK_TIMEOUT_S
    being_config.LIFECYCLE_LOCK_TIMEOUT_S = 0.3
    lp = file_lock.lock_path_for(beings / "res")   # <beings>/.res.lock
    fd = _os.open(str(lp), _os.O_RDWR | _os.O_CREAT, 0o664)
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        with _patched(s, beings, orch):
            rv, out = _capture(bl.cmd_delete, types.SimpleNamespace(
                name="res", confirmed=True, dry_run=False, external_ack=False))
        check("L being_lifecycle.cmd_delete REFUSES (dies busy) under a held "
              "lifecycle lock", rv == ("SystemExit", 2)
              and "another creator or destroyer" in out.lower(),
              f"rv={rv!r} tail={out[-160:]}")
        check("L nothing was destroyed under the held lock (agent still live)",
              s.deleted_agents == [], f"del_agents={s.deleted_agents}")
    finally:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
        except OSError:
            pass
        _os.close(fd)
        being_config.LIFECYCLE_LOCK_TIMEOUT_S = saved_to


# ── section M: HR-007 — provision rollback deletes ONLY rows it created ──────
# _attach_custom_group used to append EVERY tools.upsert-returned id to
# created_tool_ids, but upsert-by-name returns the EXISTING row's stable id
# when the name is already registered (the §E contract) — so provisioner.
# _rollback's unconditional tools.delete could GLOBALLY delete a pre-existing
# row out from under a live agent (the FIP-1 mechanism, tools edition). Fix
# under test: (a) tracking is ownership-filtered against a pre-upsert registry
# snapshot (the upsert itself stays unconditional — the BUG-19 source-refresh
# contract); (b) _rollback mirrors probe_lifecycle._deregister_tools: skip any
# tracked id still attached to a live agent, and an unreadable attachment
# inventory retains ALL of them (fail closed). A stale pre-existing row is
# RETAINED for sweep_orphan_tools — never deleted by a rollback that did not
# create it.

class _StateM(_State19):
    """§E substrate + a live-agent roster, per-agent attachment map, and a
    global tools.delete recorder — the surfaces the HR-007 guard reads."""

    def __init__(self):
        super().__init__()
        self.live: dict[str, bool] = {}                  # agent_id -> alive
        self.agent_tools: dict[str, list[_Tool19]] = {}  # agent_id -> rows
        self.deleted_tool_ids: list[str] = []
        self.fail_inventory = False   # agents.tools.list raises (fail-closed leg)


class _GlobalToolsM(_GlobalTools19):
    def delete(self, tool_id=None):
        # a GLOBAL delete (the FIP-1 mechanism): the row disappears for every
        # agent still holding it — exactly why rollback must own-filter + guard.
        self.s.deleted_tool_ids.append(tool_id)
        self.s.global_tools = {n: t for n, t in self.s.global_tools.items()
                               if t.id != tool_id}
        for rows in self.s.agent_tools.values():
            rows[:] = [t for t in rows if t.id != tool_id]


class _AgentToolsM:
    def __init__(self, s: _StateM):
        self.s = s

    def list(self, agent_id=None, limit=1000):
        if self.s.fail_inventory:
            raise RuntimeError("simulated attachment inventory failure")
        return list(self.s.agent_tools.get(agent_id, []))

    def attach(self, tool_id, agent_id=None):
        rows = self.s.agent_tools.setdefault(agent_id, [])
        if not any(t.id == tool_id for t in rows):
            for t in self.s.global_tools.values():
                if t.id == tool_id:
                    rows.append(t)
                    break

    def detach(self, tool_id, agent_id=None):
        self.s.agent_tools[agent_id] = [
            t for t in self.s.agent_tools.get(agent_id, []) if t.id != tool_id]


class _AgentsM:
    def __init__(self, s: _StateM):
        self.s = s
        self.tools = _AgentToolsM(s)

    def list(self, name=None, limit=None):
        return [_Agent(aid, aid) for aid, alive in self.s.live.items() if alive]

    def delete(self, agent_id=None):
        self.s.live[agent_id] = False
        self.s.agent_tools.pop(agent_id, None)


class _FakeClientM:
    def __init__(self, s: _StateM):
        self.tools = _GlobalToolsM(s)
        self.agents = _AgentsM(s)


def _seed_tool_m(state: _StateM, name: str,
                 attach_to: str | None = None) -> _Tool19:
    """Pre-register a global row (a stable PRE-EXISTING id the upsert will
    return unchanged), optionally attached to a live agent."""
    t = _Tool19(f"tool-pre-{name}", name)
    state.global_tools[name] = t
    if attach_to:
        state.agent_tools.setdefault(attach_to, []).append(t)
    return t


def _drive_hr007(state: _StateM, *, fail_inventory_at_rollback=False):
    """Provision-then-fail: render + upsert + attach the journal group onto a
    fresh agent (the real provisioner call path), then drive the real _rollback
    with the tracked ids — the exact mid-flight-failure sequence under audit."""
    being = "hr7-home"
    ident = provisioner._journal.sanitize_being_identifier(being)
    client = _FakeClientM(state)
    state.live["agent-new"] = True
    res = provisioner.ProvisionResult(status="ok", name=being, kind="being")
    res.agent_created = True   # provision sets it right after agents.create
    created: list = []
    provisioner._attach_custom_group(
        client, "agent-new", "journal", being, ident, res, created)
    if fail_inventory_at_rollback:
        state.fail_inventory = True
    provisioner._rollback(client, name=being, kind="being",
                          agent_id="agent-new", block_ids=[],
                          tool_ids=created, created_paths=[], result=res)
    return res, created


def _test_hr007() -> None:
    # M1 — a PRE-EXISTING per-being-named row attached to a live SIBLING agent
    #      survives a provision rollback. Pre-fix: upsert returned its stable
    #      id, the tracker claimed it, and rollback globally deleted it (RED).
    s = _StateM()
    s.live["agent-sib"] = True
    pre = _seed_tool_m(s, "journal_write_hr7_home", attach_to="agent-sib")
    res, created = _drive_hr007(s)
    check("M1 HR-007: upsert + attach stay unconditional (both tools attached)",
          set(res.tools_attached) == {"journal_read_hr7_home",
                                      "journal_write_hr7_home"},
          f"tools_attached={sorted(res.tools_attached)}")
    check("M1 HR-007: the pre-existing row's stable id is NOT tracked as created",
          pre.id not in created, f"created={created}")
    check("M1 HR-007 SAFETY: the pre-existing row SURVIVES rollback (never "
          "globally deleted)",
          pre.id not in s.deleted_tool_ids
          and "journal_write_hr7_home" in s.global_tools,
          f"deleted={s.deleted_tool_ids}")
    check("M1 HR-007: the pre-existing row is STILL attached to the sibling",
          any(t.id == pre.id for t in s.agent_tools.get("agent-sib", [])),
          f"sib_rows={[t.name for t in s.agent_tools.get('agent-sib', [])]}")
    check("M1 HR-007 CONTROL: the genuinely-new row WAS deleted (rollback "
          "keeps its teeth)",
          "journal_read_hr7_home" not in s.global_tools
          and len(created) == 1 and created[0] in s.deleted_tool_ids,
          f"created={created} deleted={s.deleted_tool_ids}")

    # M2 — all-new render: rollback still returns the registry to ZERO rows
    #      (the T2 no-orphans promise is not weakened by the filter).
    s = _StateM()
    res, created = _drive_hr007(s)
    check("M2 HR-007: an all-new render tracks every rendered row",
          len(created) == 2, f"created={created}")
    check("M2 HR-007: rollback of an all-new render leaves ZERO tool rows",
          s.global_tools == {} and set(s.deleted_tool_ids) == set(created),
          f"registry={sorted(s.global_tools)} deleted={s.deleted_tool_ids}")
    check("M2 HR-007: no rollback errors on the clean path",
          res.rollback_errors == [], f"errors={res.rollback_errors}")

    # M3 — a STALE UNATTACHED same-name row (prior partial cleanup): RETAINED —
    #      a rollback deletes only what THIS call created; stale orphans are
    #      sweep_orphan_tools' deliberate job.
    s = _StateM()
    stale = _seed_tool_m(s, "journal_write_hr7_home")   # attached to nobody
    _res, _created = _drive_hr007(s)
    check("M3 HR-007: a stale unattached same-name row is RETAINED (sweep's "
          "job, not rollback's)",
          stale.id not in s.deleted_tool_ids
          and "journal_write_hr7_home" in s.global_tools,
          f"deleted={s.deleted_tool_ids}")
    check("M3 HR-007 CONTROL: the new sibling-name row was still cleaned",
          "journal_read_hr7_home" not in s.global_tools,
          f"registry={sorted(s.global_tools)}")

    # M4 — FAIL CLOSED: the attachment inventory read throws during rollback ->
    #      NO tools.delete fires at all and exactly one rollback_error records
    #      the unreadable inventory (a regenerable orphan beats a global delete
    #      running blind).
    s = _StateM()
    s.live["agent-sib"] = True                     # a live agent to enumerate
    _seed_tool_m(s, "chamber_write_hr7_home", attach_to="agent-sib")
    res, created = _drive_hr007(s, fail_inventory_at_rollback=True)
    check("M4 HR-007 fail-closed: NO tools.delete fires on an unreadable "
          "attachment inventory",
          s.deleted_tool_ids == [], f"deleted={s.deleted_tool_ids}")
    check("M4 HR-007 fail-closed: exactly one rollback_error names the "
          "unreadable inventory",
          len(res.rollback_errors) == 1
          and "inventory" in res.rollback_errors[0].lower(),
          f"errors={res.rollback_errors}")
    check("M4 HR-007 fail-closed: the tracked new rows are all retained",
          all(any(t.id == cid for t in s.global_tools.values())
              for cid in created),
          f"created={created} registry={sorted(s.global_tools)}")


def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    try:
        _test_bug06(root)
        _test_bug07(root)
        _test_bug08(root)
        _test_bug09(root)
        _test_bug19(root)
        _test_gpt_new_010(root)
        _test_fip1(root)
        _test_r2_002(root)
        _test_r2_003(root)
        _test_r2_003_probe(root)
        _test_r2_001_lock(root)
        _test_hr007()
    finally:
        tmp.cleanup()
    check("ENV the server import went through the synthetic env fixture (the "
          "real file never read)",
          _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked,
          f"served={_ENV_FIXTURE.served} blocked={_ENV_FIXTURE.blocked}")

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
