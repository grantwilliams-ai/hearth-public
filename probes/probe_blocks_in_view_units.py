#!/usr/bin/env python3
"""Probe — blocks in view: an agent's memory blocks are in its system message
from its first turn (2026-09-29).

Letta 0.16.8 compiles an agent's system message once, at create, from the
blocks the agent is created with. Attaching a block afterwards does not rebuild
it (agent_manager.attach_block_async), a normal turn never does (the V3 loop
rebuilds only after compaction), and import_file keeps the .af's stored system
message verbatim. The Hearth created every agent bare and attached its blocks
after, so probes, prepared homes and move-in arrivals all started with no
<memory_blocks> in their system message — until the first memory edit, block
PATCH, compaction or recompile. Found live 2026-09-29 (probe
hearth-probe-memnotes-01, the warm proxy's memory-notes test).

Hermetic units (no live Letta, no network, no real /mnt/vault writes — every
module root is redirected to a tempdir). The fake Letta models exactly those
0.16.8 facts, so every P/B/M check below is red on the pre-fix code:

  N0  control: the fake reproduces the bug — with recompile a no-op, a
      provisioned probe's system message carries NO <memory_blocks>.
  P1  provision_probe: the system message carries <memory_blocks> with every
      block's label and value.
  P2  provision_probe: exactly one recompile, after the last block attach.
  P3  provision_probe: a failing recompile rolls back (status partial; the
      probe agent and its blocks deleted).
  B1  provision_being: all four standard blocks in the system message.
  B2  provision_being: one recompile, after the last block attach AND the tool
      bundle.
  B3  provision_being: a failing recompile rolls back the just-created agent.
  M1  move-in: the arrival's system message carries the station-authored
      persona, not the donor's bare head or its placeholder text.
  M2  move-in: the recompile runs after the model apply and before the
      restore-point export; the result records recompiled: true.
  M3  move-in: a failing recompile KEEPS the arrival — verdict unchanged,
      recompiled: false with a ref-token reason, restore point still written.

Across the board (Grant's approval, 2026-09-29 evening) — the other places a
change must reach the being's view (the WBC routes run through a real
create_manage_router + TestClient; the system-prompt gap was confirmed live the
same evening — agents.update(system=) leaves the old instructions in view):

  R1  WBC Add block: the new block is in the being's view (in_view true),
      recompiled once, after the attach.
  R2  WBC Add block, recompile fails: still 200/applied/attached, in_view false
      with a warning, and NO rollback (the block stays attached).
  R3  WBC system prompt: the new instructions are in view (in_view true),
      recompiled once, after the update.
  R4  WBC system prompt, recompile fails: still 200/applied/took, in_view false
      with a warning (a re-run would be refused as a no-op, so never a 500).
  S1  a Session's FIRST temporal_anchor (create + attach): recompiled under the
      session lease; the anchor is in view.
  S2  a later Session (the anchor exists): the PATCH path, no extra recompile
      (Letta's block PATCH rebuilds by itself).
  The sleeptime fake follows Letta: the worker is created seeing every being
  block; a CHANGED value through the global block route (3b's persona write)
  rebuilds every attached agent, an unchanged one is a no-op; attach/detach
  never rebuild.
  T0  control: a first enable whose persona write fails, without a working
      recompile, leaves the worker reading the identity blocks the fence just
      detached.
  T1  first enable (persona write failed): the being sees memory_inbox, the
      worker only memory_inbox + its own persona; both recompiled.
  T2  re-apply after Letta propagated a WBC-added block onto the worker: the
      fence detaches it and the recompile takes it out of the worker's view —
      with its control (no recompile: the unchanged persona write rebuilds
      nothing, so the view keeps it).
  T3  a failed BEING refresh is reported (view_refreshed false) and a retry on
      the SAME world refreshes it — never skipped as "already current".
  T4  a failed WORKER refresh fails closed for real: the apparatus is torn down
      (no group, no worker left to schedule), memory_inbox stays on the being.
  T5  (the second review's regression) a healthy worker; Letta propagates a new
      being block onto it without a rebuild; a repair whose detach of it fails:
      the block is never compiled into the worker's view (the fence is checked
      before anything rebuilds it) and the apparatus is torn down.
  T6-T9 (the third review's regressions) a fence read that cannot complete is
      never treated as safe: a failed read at the early check (being T6, worker
      T7), at step 3 (T8) or at the final check (T9) tears the worker down and
      keeps every being block; only T9 had refreshed the worker first.
  R5  WBC changes on a being with conversation profiles: a warning that its
      profile threads are not refreshed (they keep their own copy —
      HEARTH_STATE §9), truthful whether the default-thread refresh succeeded
      or failed.

Run:  .venv/bin/python probes/probe_blocks_in_view_units.py
"""
from __future__ import annotations

import contextlib
import io
import itertools
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "transporter"))
sys.path.insert(0, str(REPO / "scripts"))

import provisioner  # noqa: E402
import probe_lifecycle  # noqa: E402
import being_config  # noqa: E402
import model_swap  # noqa: E402
import transporter_router  # noqa: E402

# Blocks in view, item 1 (2026-09-30): move-in now holds the being's turn lease.
# Keep every lease file this suite's move-ins create out of the real
# /mnt/vault/orchestra/leases (a temp dir, removed at exit).
transporter_router._ensure_scripts_path()
import turn_lease as _turn_lease  # noqa: E402
import atexit as _atexit  # noqa: E402
import shutil as _shutil  # noqa: E402
_turn_lease.LEASES_DIR = Path(tempfile.mkdtemp(prefix="hearth-test-leases-"))
_atexit.register(_shutil.rmtree, _turn_lease.LEASES_DIR, True)
import station as station_mod  # noqa: E402
import tool_manager  # noqa: E402
import manage_router  # noqa: E402
import run_session  # noqa: E402
import orchestra_common  # noqa: E402 — the turn lease run_session takes
import sleeptime_manager as sm  # noqa: E402

# Stream J (ruling 4): these cases test what happens once Sleeptime may be
# switched on, so the live-check gate counts as open here (its closed
# state is pinned in probe_sleeptime_hold_units.py, G1-G4).
sm.WORKER_RUNS_SEEN_LIVE = True
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import probe_transporter_target_model_units as tm  # noqa: E402 — station fixtures

_results: list[tuple[str, bool, str]] = []

LOCAL = "ollama/m-local"
AUTHORED = "authored persona line for the move-in unit"


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, bool(ok), detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {case}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


def compile_system(system: str, blocks: list[dict]) -> str:
    """The shape Letta 0.16.8 persists (PromptGenerator + Memory.compile's
    standard renderer): the base prompt, a <memory_blocks> section ONLY when
    the agent has blocks, then <memory_metadata>."""
    parts = [system or ""]
    if blocks:
        body = "\n\n".join(f"<{b['label']}>\n<value>\n{b['value']}\n</value>\n"
                           f"</{b['label']}>" for b in blocks)
        parts.append("<memory_blocks>\n" + body + "\n</memory_blocks>")
    parts.append("<memory_metadata>\n- stub\n</memory_metadata>")
    return "\n\n".join(parts)


class _Llm:
    def __init__(self, handle: str):
        self.handle = handle
        self.model = handle
        self.context_window = 128000

    def model_dump(self) -> dict:
        return {"handle": self.handle, "model": self.model,
                "context_window": self.context_window}


class FakeLetta:
    """The client surface provision_probe / provision_being touch, with 0.16.8's
    system-message semantics: create compiles from the blocks it is given,
    attach never rebuilds, recompile rebuilds from the blocks attached now.
    `calls` is the ordered event log the order checks read."""

    def __init__(self, *, fail_recompile: bool = False,
                 recompile_rebuilds: bool = True):
        self.calls: list[str] = []
        self.rows: dict[str, dict] = {}      # block id -> row
        self.state: dict[str, dict] = {}     # agent id -> state
        self.fail_recompile = fail_recompile
        self.recompile_rebuilds = recompile_rebuilds
        self._n = itertools.count(1)
        self.blocks = SimpleNamespace(create=self._block_create,
                                      delete=self._block_delete)
        # Letta seeds its built-in archival pair at start; the home's
        # built-in "archival" bundle attaches them (provisioner.BUILTIN_BUNDLES).
        self.tools = SimpleNamespace(list=lambda **k: [
            SimpleNamespace(id=f"tool-{n}", name=n)
            for n in ("archival_memory_insert", "archival_memory_search")])
        self.agents = SimpleNamespace(
            list=self._list, create=self._create, retrieve=self._retrieve,
            update=self._update, delete=self._delete, recompile=self._recompile,
            blocks=SimpleNamespace(attach=self._attach, detach=self._detach),
            tools=SimpleNamespace(attach=lambda *a, **k: None,
                                  detach=lambda *a, **k: None))

    # blocks
    def _block_create(self, label=None, value="", description="", limit=2000,
                      read_only=False):
        bid = f"block-{next(self._n)}"
        self.rows[bid] = {"label": label, "value": value}
        self.calls.append(f"block-create:{label}")
        return SimpleNamespace(id=bid, label=label)

    def _block_delete(self, bid):
        self.rows.pop(bid, None)
        self.calls.append("block-delete")

    # agents
    def _list(self, name=None, limit=None):
        return [SimpleNamespace(id=a, name=s["name"])
                for a, s in self.state.items() if s["name"] == name]

    def _create(self, name=None, model=None, embedding=None, system=None,
                timezone=None, block_ids=None, **kw):
        aid = f"agent-{next(self._n)}"
        bids = list(block_ids or [])
        self.state[aid] = {"name": name, "system": system, "block_ids": bids,
                           "llm": _Llm(model),
                           "system_message": compile_system(
                               system, [self.rows[b] for b in bids])}
        self.calls.append("create")
        return SimpleNamespace(id=aid, name=name)

    def _retrieve(self, agent_id=None):
        s = self.state[agent_id]
        return SimpleNamespace(id=agent_id, name=s["name"], llm_config=s["llm"],
                               system=s["system"])

    def _update(self, agent_id=None, llm_config=None, name=None, **kw):
        s = self.state[agent_id]
        if llm_config and "context_window" in llm_config:
            s["llm"].context_window = llm_config["context_window"]
        self.calls.append("update")

    def _delete(self, agent_id=None):
        self.state.pop(agent_id, None)
        self.calls.append("delete")

    def _attach(self, bid, agent_id=None):
        # 0.16.8: attach_block_async adds the pivot row and NOTHING else.
        self.state[agent_id]["block_ids"].append(bid)
        self.calls.append(f"attach:{self.rows[bid]['label']}")

    def _detach(self, bid, agent_id=None):
        s = self.state.get(agent_id)
        if s and bid in s["block_ids"]:
            s["block_ids"].remove(bid)

    def _recompile(self, agent_id=None, **kw):
        self.calls.append("recompile")
        if self.fail_recompile:
            raise RuntimeError("recompile boom")
        s = self.state[agent_id]
        text = compile_system(s["system"], [self.rows[b] for b in s["block_ids"]])
        if self.recompile_rebuilds:
            s["system_message"] = text
        return text

    def system_message(self, name: str) -> str:
        return next(s["system_message"] for s in self.state.values()
                    if s["name"] == name)


def _has_blocks(text: str, blocks: list[dict]) -> bool:
    return "<memory_blocks>" in text and all(
        f"<{b['label']}>" in text and b["value"] in text for b in blocks)


def _last(calls: list[str], prefix: str) -> int:
    return max(i for i, c in enumerate(calls) if c.startswith(prefix))


# ── P/B-blocks — the provisioner ────────────────────────────────────────────
def run_provision_blocks(tmp: Path) -> None:
    beings = tmp / "beings"
    probes = tmp / "probes"
    beings.mkdir()
    probes.mkdir()
    opts = tmp / "model_options.json"
    opts.write_text(json.dumps({"api_models": [], "local_models": [
        {"label": "local", "value": LOCAL}]}), encoding="utf-8")
    tool_events: list[str] = []

    def fake_group(client, agent_id, group, being, ident, result, created):
        client.calls.append(f"tools:{group}")
        result.tools_attached.append(group)
        tool_events.append(group)

    patches = [
        mock.patch.object(provisioner, "BEINGS_ROOT", beings),
        mock.patch.object(provisioner, "PROBES_DIR", probes),
        mock.patch.object(probe_lifecycle, "BEINGS_ROOT", beings),
        mock.patch.object(probe_lifecycle, "PROBES_DIR", probes),
        mock.patch.object(probe_lifecycle, "LOG_FILE", probes / "_lifecycle.log"),
        mock.patch.object(being_config, "BEINGS_ROOT", beings),
        mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts),
        mock.patch.object(provisioner, "_attach_custom_group", fake_group),
    ]
    for p in patches:
        p.start()
    try:
        probe_cfg = {"category": "smoke", "purpose": "unit: blocks in view",
                     "tools": [], "model": LOCAL}

        # N0 — control: a recompile that does not rebuild leaves the bug.
        c = FakeLetta(recompile_rebuilds=False)
        r = provisioner.provision_probe(c, dict(probe_cfg, name="hearth-probe-biv-n0"))
        text = c.system_message("hearth-probe-biv-n0")
        _record("N0 control: attach alone leaves the system message with NO "
                "<memory_blocks> (the fake reproduces 0.16.8)",
                r.status == "ok" and "<memory_blocks>" not in text
                and "<memory_metadata>" in text,
                f"status={r.status} error={r.error}")

        # P1/P2 — the probe path.
        c = FakeLetta()
        r = provisioner.provision_probe(c, dict(probe_cfg, name="hearth-probe-biv-p1"))
        text = c.system_message("hearth-probe-biv-p1")
        _record("P1 provision_probe: every block's label and value is in the "
                "system message",
                r.status == "ok"
                and _has_blocks(text, provisioner.STANDARD_PROBE_BLOCKS),
                f"status={r.status} error={r.error}")
        calls = c.calls
        _record("P2 provision_probe: exactly one recompile, after the last "
                "block attach",
                calls.count("recompile") == 1
                and calls.index("recompile") > _last(calls, "attach:"),
                f"calls={calls}")

        # P3 — a failing recompile rolls the probe back.
        c = FakeLetta(fail_recompile=True)
        r = provisioner.provision_probe(c, dict(probe_cfg, name="hearth-probe-biv-p3"))
        _record("P3 provision_probe: a failing recompile rolls back (partial; "
                "agent and blocks deleted)",
                r.status == "partial" and r.rollback_performed
                and not c.state and not c.rows
                and not (probes / "hearth-probe-biv-p3.yaml").exists(),
                f"status={r.status} agents={len(c.state)} rows={len(c.rows)}")

        # B1/B2 — the prepared-home path (default blocks + default bundle).
        c = FakeLetta()
        tool_events.clear()
        r = provisioner.provision_being(c, {"name": "biv-home-b1", "model": LOCAL})
        text = c.system_message("biv-home-b1")
        _record("B1 provision_being: all four standard blocks are in the "
                "system message",
                r.status == "ok"
                and _has_blocks(text, provisioner.STANDARD_BEING_BLOCKS),
                f"status={r.status} error={r.error}")
        calls = c.calls
        _record("B2 provision_being: one recompile, after the last block "
                "attach and the tool bundle",
                calls.count("recompile") == 1 and bool(tool_events)
                and calls.index("recompile") > _last(calls, "attach:")
                and calls.index("recompile") > _last(calls, "tools:"),
                f"calls={calls}")

        # B3 — a failing recompile rolls back the just-created home.
        c = FakeLetta(fail_recompile=True)
        r = provisioner.provision_being(c, {"name": "biv-home-b3", "model": LOCAL})
        _record("B3 provision_being: a failing recompile rolls back the "
                "just-created agent, blocks and manifest",
                r.status == "partial" and r.rollback_performed
                and not c.state and not c.rows
                and not (beings / "biv-home-b3.yaml").exists(),
                f"status={r.status} agents={len(c.state)} rows={len(c.rows)}")
    finally:
        for p in reversed(patches):
            p.stop()


# ── M-block — move-in ───────────────────────────────────────────────────────
class ArrivalMock(tm.MoveInMock):
    """MoveInMock plus the arrival's system message and blocks as import_file
    lands them: the system message is the .af's stored one (the donor's head),
    the blocks carry the emitted values; recompile rebuilds from the blocks."""

    def __init__(self, af_path: Path, order: list[str], *,
                 fail_recompile: bool = False):
        super().__init__(af_path)
        agent = json.loads(af_path.read_text(encoding="utf-8"))["agents"][0]
        head = agent["messages"][0]["content"][0]["text"]
        self.system_text = head
        self.block_rows = [{"label": b["label"], "value": b["value"]}
                           for b in agent.get("blocks") or []]
        self._base = agent.get("system") or ""
        self._order = order
        self.fail_recompile = fail_recompile
        self.agents.recompile = self._recompile

    def _recompile(self, agent_id=None, **kw):
        self._order.append("recompile")
        if self.fail_recompile:
            raise RuntimeError("recompile boom")
        self.system_text = compile_system(self._base, self.block_rows)
        return self.system_text


def run_movein_block(tmp: Path) -> None:
    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)
    holder: dict = {}
    tc = tm.make_app(holder)
    P = "/api/transporter"
    order: list[str] = []

    def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
        return {"status": "ok", "name": name,
                "results": [dict(r) for r in tm.GOOD_ROWS]}

    def fake_run_script(argv, *, with_stderr=False, pass_fds=()):
        s = " ".join(str(a) for a in argv)
        if "apply_capabilities" in s:
            return (0, "")
        if "export_af_snapshot" in s:
            order.append("restore-export")
            fresh = tmp / "fresh-export.af"
            fresh.write_text("{}", encoding="utf-8")
            return (0, f"output: {fresh}\n", "")
        if "snapshot_create" in s:
            return (0, "snapshot_id: snap-0001\ndirectory: dir\n"
                       "verification: ok\n", "")
        raise AssertionError(f"unexpected script call: {s}")

    def fake_two_step(client, agent_id, target, **kw):
        order.append("swap")
        holder["client"].llm.handle = target
        return {"before": tm.LOCAL_HANDLE, "after": target, "mrt_preserved": True}

    def prep(being: str, *, target: str | None, fail_recompile: bool = False):
        tm.seed_station(stations_root, being)
        # The Steward-authored persona draft (emit re-injects the station's
        # block drafts; an empty slot keeps the donor placeholder).
        r = tc.put(f"{P}/stations/{being}/blocks/persona", json={"text": AUTHORED})
        assert r.status_code == 200, r.text
        if target:
            r = tc.put(f"{P}/stations/{being}/target-model", json={"handle": target})
            assert r.status_code == 200, r.text
        tc.post(f"{P}/stations/{being}/emit/plan", json={})
        r = tc.post(f"{P}/stations/{being}/emit/apply",
                    json={"confirm_phrase": f"EMIT {being}"})
        assert r.status_code == 200, r.text
        tm.plant_rehearsal(stations_root / being)   # T2: a rehearsed warm-start
        mk = ArrivalMock(stations_root / being / "out" / f"{being}-warmstart.af",
                         order, fail_recompile=fail_recompile)
        holder["client"] = mk
        return mk

    def apply(being: str) -> dict:
        order.clear()
        return tc.post(f"{P}/stations/{being}/movein/apply",
                       json={"confirm_phrase": f"MOVE IN {being}"}).json()

    patches = [
        mock.patch.object(transporter_router, "STATIONS_ROOT", stations_root),
        mock.patch.object(station_mod, "STATIONS_ROOT", stations_root),
        mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
        mock.patch.object(tool_manager, "ensure_standard", fake_ensure),
        mock.patch.object(provisioner, "_attach_custom_group", lambda *a, **k: None),
        mock.patch.object(transporter_router, "_run_script", fake_run_script),
        mock.patch.object(model_swap, "two_step_model_swap", fake_two_step),
        mock.patch.object(model_swap, "clamp_window", lambda *a, **k: 200000),
        mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", tm._opts_file(tmp)),
    ]
    for p in patches:
        p.start()
    try:
        # M1 — the arrival sees its own blocks (the station authors persona; the
        # donor carries "donor system prompt" + "placeholder <label>").
        mk = prep("biv-arrival-m1", target=None)
        before = mk.system_text
        j = apply("biv-arrival-m1")
        _record("M1 move-in: the arrival's system message carries its authored "
                "block, not the donor's bare head or placeholder",
                "<memory_blocks>" not in before
                and "<memory_blocks>" in mk.system_text
                and AUTHORED in mk.system_text
                and "placeholder persona" not in mk.system_text
                and j.get("verdict") == "pass",
                f"verdict={j.get('verdict')} reason={j.get('verdict_reason')} "
                f"sm={j.get('system_message')}")

        # M2 — with a target model: swap -> recompile -> restore point.
        mk = prep("biv-arrival-m2", target=tm.API_HANDLE)
        j = apply("biv-arrival-m2")
        _record("M2 move-in: recompile after the model apply, before the "
                "restore-point export; recorded recompiled: true",
                order == ["swap", "recompile", "restore-export"]
                and j.get("system_message") == {"recompiled": True, "reason": None}
                and j.get("verdict") == "pass",
                f"order={order} sm={j.get('system_message')} "
                f"verdict={j.get('verdict')}")

        # M3 — a failing recompile keeps the arrival and says so.
        mk = prep("biv-arrival-m3", target=None, fail_recompile=True)
        j = apply("biv-arrival-m3")
        sm = j.get("system_message") or {}
        _record("M3 move-in: a failing recompile KEEPS the arrival (verdict "
                "unchanged, restore point written) and records why",
                j.get("verdict") == "pass" and sm.get("recompiled") is False
                and str(sm.get("reason")).startswith(
                    "recompile-failed (RuntimeError) [ref ")
                and not mk.deleted
                and (beings_root / "biv-arrival-m3.yaml").is_file()
                and (j.get("restore_point") or {}).get("written") is True,
                f"verdict={j.get('verdict')} sm={sm} deleted={mk.deleted}")
    finally:
        for p in reversed(patches):
            p.stop()


# ── R-block — the WBC routes (Add block, system prompt) ─────────────────────
BEING = "biv-wbc"
AGENT = "agent-biv-wbc-never-in-a-body"


class _RouteLLM:
    handle = "m1"
    model = "m1"

    def model_dump(self, mode=None):
        return {"handle": "m1", "model": "m1"}


class _RouteEmb:
    def model_dump(self, mode=None):
        return {"model": "emb-stub"}


class RouteLetta:
    """The client surface the two WBC routes touch, with 0.16.8's semantics:
    update(system=) stores the prompt but never rebuilds the view; attach never
    rebuilds; recompile rebuilds from the stored prompt + attached blocks."""

    def __init__(self, *, fail_recompile: bool = False):
        self.calls: list[str] = []
        self.system = "OLD INSTRUCTIONS"
        self.attached: list = []
        self.created = None
        self.fail_recompile = fail_recompile
        self.view = compile_system(self.system, [])
        outer = self

        class _AgBlocks:
            def list(self, agent_id=None):
                return list(outer.attached)

            def attach(self, block_id, agent_id=None):
                outer.calls.append("attach")
                outer.attached.append(outer.created)

        class _Blocks:
            def create(self, label=None, value=None, description=None,
                       limit=None, read_only=None):
                outer.calls.append("create")
                outer.created = SimpleNamespace(
                    id="blk-new", label=label, value=value or "", limit=limit,
                    read_only=bool(read_only), description=description or "")
                return outer.created

            def delete(self, block_id):
                outer.calls.append("rollback-delete")

        class _Agents:
            blocks = _AgBlocks()

            def retrieve(self, agent_id=None):
                return SimpleNamespace(system=outer.system, llm_config=_RouteLLM(),
                                       embedding_config=_RouteEmb())

            def update(self, agent_id=None, system=None, **kw):
                outer.calls.append("update")
                if system is not None:
                    outer.system = system          # stored — NOT in view

            def recompile(self, agent_id=None, **kw):
                outer.calls.append("recompile")
                g = outer.guard
                outer.recompile_guarded = bool(g and g.lock_held and g.lease_held)
                if outer.fail_recompile:
                    raise RuntimeError("recompile boom")
                outer.view = compile_system(
                    outer.system, [{"label": b.label, "value": b.value}
                                   for b in outer.attached])
                return outer.view

        self.guard = None
        self.recompile_guarded = None
        self.agents = _Agents()
        self.blocks = _Blocks()


class _Guard:
    """The live server's two guards around a WBC mutation (the shapes the
    conc001 suite fakes): the per-agent lock and the cross-process turn lease."""

    def __init__(self):
        self.lock_held = False
        self.lease_held = False
        self.LeaseBusy = type("LeaseBusy", (Exception,), {})
        guard = self

        class _Lock:
            def locked(self):
                return guard.lock_held

            # Since integration review I1 the guard acquires the lock and
            # hands it to one owned job, which releases it when the job ends.
            async def acquire(self):
                guard.lock_held = True
                return True

            def release(self):
                guard.lock_held = False

            async def __aenter__(self):
                guard.lock_held = True
                return self

            async def __aexit__(self, *exc):
                guard.lock_held = False
                return False

        self.lock = _Lock()

    def lease_busy(self, name):
        return False

    @contextlib.contextmanager
    def turn_lease(self, name, holder, *, blocking=False, **kw):
        self.lease_held = True
        try:
            yield
        finally:
            self.lease_held = False


def _route(tmp: Path, client, path: str, body: dict, *, profiles: bool = False):
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)
    manifest = {"schema_version": 1, "status": "active", "agent_id": AGENT,
                "name": BEING}
    if profiles:
        manifest["conversation_profiles"] = [
            {"key": "primary", "label": "primary", "conversation_id": None,
             "model": "m1"}]
    (beings_root / f"{BEING}.yaml").write_text(yaml.safe_dump(manifest),
                                               encoding="utf-8")
    guard = _Guard()
    client.guard = guard
    # Add block always looks up a Sleeptime worker first (Stream J): a
    # successful listing that shows none, never a live read.
    with mock.patch.object(being_config, "BEINGS_ROOT", beings_root), \
            mock.patch.object(manage_router, "_snapshot_gate",
                              lambda name, kind, supplied, p_root: ("snap-1", None)), \
            mock.patch.object(sm, "_owned_sleeptime_group",
                              lambda main_id, retries=5: None):
        router = manage_router.create_manage_router(
            client=client, get_lock=lambda aid: guard.lock, lease=guard,
            beings_root=beings_root, probes_root=tmp / "probes",
            backups_root=tmp / "backups")
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        return TestClient(app).post(f"/api/manage/agents/{BEING}/{path}", json=body)


def run_route_block(tmp: Path) -> None:
    add = {"confirm_name": BEING, "confirm_phrase": f"ADD BLOCK {BEING}",
           "label": "biv_note", "value": "a bland note for the unit",
           "description": "d", "limit": 5000}
    sysreq = {"confirm_name": BEING, "confirm_phrase": f"INSTRUCTIONS {BEING}",
              "system": "NEW INSTRUCTIONS FOR THE UNIT"}

    c = RouteLetta()
    r = _route(tmp / "r1", c, "blocks/create/apply", add)
    d = r.json() if r.status_code == 200 else {}
    _record("R1 WBC Add block: the new block is in the being's view, one "
            "recompile after the attach, under the lock + turn lease",
            r.status_code == 200 and d.get("attached") is True
            and d.get("in_view") is True and "warning" not in d
            and "<biv_note>" in c.view and add["value"] in c.view
            and c.calls.count("recompile") == 1
            and c.calls.index("recompile") > c.calls.index("attach")
            and c.recompile_guarded is True,
            f"status={r.status_code} in_view={d.get('in_view')} calls={c.calls} "
            f"guarded={c.recompile_guarded}")

    c = RouteLetta(fail_recompile=True)
    r = _route(tmp / "r2", c, "blocks/create/apply", add)
    d = r.json() if r.status_code == 200 else {}
    _record("R2 WBC Add block, recompile fails: applied + attached, in_view "
            "false with a warning, no rollback",
            r.status_code == 200 and d.get("applied") is True
            and d.get("attached") is True and d.get("in_view") is False
            and "not yet in the being's view" in (d.get("warning") or "")
            and "rollback-delete" not in c.calls and len(c.attached) == 1,
            f"status={r.status_code} d={ {k: d.get(k) for k in ('applied', 'attached', 'in_view')} } "
            f"calls={c.calls}")

    c = RouteLetta()
    r = _route(tmp / "r3", c, "system/apply", sysreq)
    d = r.json() if r.status_code == 200 else {}
    _record("R3 WBC system prompt: the new instructions are in view, one "
            "recompile after the update, under the lock + turn lease",
            r.status_code == 200 and d.get("took") is True
            and d.get("in_view") is True and "warning" not in d
            and sysreq["system"] in c.view and "OLD INSTRUCTIONS" not in c.view
            and c.calls == ["update", "recompile"]
            and c.recompile_guarded is True,
            f"status={r.status_code} in_view={d.get('in_view')} calls={c.calls} "
            f"guarded={c.recompile_guarded}")

    c = RouteLetta(fail_recompile=True)
    r = _route(tmp / "r4", c, "system/apply", sysreq)
    d = r.json() if r.status_code == 200 else {}
    _record("R4 WBC system prompt, recompile fails: applied + took, in_view "
            "false with a warning (never a 500)",
            r.status_code == 200 and d.get("applied") is True
            and d.get("took") is True and d.get("in_view") is False
            and "not yet in the being's view" in (d.get("warning") or "")
            and "OLD INSTRUCTIONS" in c.view,
            f"status={r.status_code} in_view={d.get('in_view')} warning={d.get('warning')}")

    ok5 = True
    detail5 = []
    for sub, path, body in (("r5a", "blocks/create/apply", add),
                            ("r5b", "system/apply", sysreq)):
        c = RouteLetta()
        r = _route(tmp / sub, c, path, body, profiles=True)
        d = r.json() if r.status_code == 200 else {}
        ok5 = ok5 and (r.status_code == 200 and d.get("in_view") is True
                       and "profile threads" in (d.get("warning") or ""))
        detail5.append(f"{path}: status={r.status_code} warning={d.get('warning')}")
    for sub, path, body in (("r5c", "blocks/create/apply", add),
                            ("r5d", "system/apply", sysreq)):
        c = RouteLetta(fail_recompile=True)
        r = _route(tmp / sub, c, path, body, profiles=True)
        d = r.json() if r.status_code == 200 else {}
        w5 = d.get("warning") or ""
        ok5 = ok5 and (r.status_code == 200 and d.get("in_view") is False
                       and "not yet in the being's view" in w5
                       and "profile threads" in w5 and "was refreshed" not in w5)
        detail5.append(f"{path} (failed): status={r.status_code} warning={w5}")
    _record("R5 WBC changes on a being with conversation profiles: a warning "
            "that its profile threads are not refreshed, worded truthfully "
            "whether the default-thread refresh succeeded or failed",
            ok5, "; ".join(detail5))


# ── S-block — a Session's temporal_anchor (run_session preflight B5) ─────────
class _NotFound(Exception):
    status_code = 404


class SessionLetta:
    """preflight's B5 surface: blocks.retrieve (404 until the anchor exists),
    blocks.create + agents.blocks.attach, agents.blocks.update (a PATCH, which
    Letta rebuilds by itself), agents.recompile — each records whether the
    session lease was held."""

    def __init__(self, lease, *, anchor_exists: bool):
        self.calls: list[tuple[str, bool]] = []
        self.anchor = SimpleNamespace(id="blk-anchor", label="temporal_anchor",
                                      value="old anchor", read_only=False) \
            if anchor_exists else None
        self.attached = [self.anchor] if anchor_exists else []
        self.view = compile_system("SYS", [{"label": b.label, "value": b.value}
                                           for b in self.attached])
        outer = self

        def _rebuild():
            outer.view = compile_system("SYS", [{"label": b.label, "value": b.value}
                                                for b in outer.attached])

        class _AgBlocks:
            def retrieve(self, label, agent_id=None):
                if outer.anchor is None or outer.anchor not in outer.attached:
                    raise _NotFound("no block")
                return outer.anchor

            def update(self, label, agent_id=None, value=None):
                outer.calls.append(("update", lease.held))
                outer.anchor.value = value
                _rebuild()                       # the agent-scoped PATCH rebuilds

            def attach(self, block_id, agent_id=None):
                outer.calls.append(("attach", lease.held))
                outer.attached.append(outer.anchor)

        class _Blocks:
            def create(self, label=None, value=None, description=None, read_only=None):
                outer.calls.append(("create", lease.held))
                outer.anchor = SimpleNamespace(id="blk-anchor", label=label,
                                               value=value, read_only=bool(read_only))
                return outer.anchor

        class _Agents:
            blocks = _AgBlocks()

            def recompile(self, agent_id=None, **kw):
                outer.calls.append(("recompile", lease.held))
                _rebuild()

        self.agents = _Agents()
        self.blocks = _Blocks()


class _Lease:
    def __init__(self):
        self.held = False

    def turn_lease(self, being, holder, blocking=True, timeout_s=None):
        @contextlib.contextmanager
        def _cm():
            self.held = True
            try:
                yield
            finally:
                self.held = False
        return _cm()


def _preflight(tmp: Path, client, lease) -> None:
    tmp.mkdir(parents=True, exist_ok=True)       # session_control lives here
    patches = [
        mock.patch.object(being_config, "load",
                          lambda b: {"schema_version": 1, "status": "active"}),
        mock.patch.object(being_config, "agent_id_for", lambda b: "agent-s"),
        mock.patch.object(being_config, "capability",
                          lambda b, cap, default=False: True),
        mock.patch.object(being_config, "redact", lambda x: "REDACTED"),
        mock.patch.object(run_session, "session_control_path",
                          lambda b: tmp / f"{b}.json"),
        mock.patch.object(run_session, "two_step_model_swap",
                          lambda *a, **k: {"before": "m0", "after": "ollama/m",
                                           "mrt_preserved": True}),
        mock.patch.object(run_session, "local_model_hold", lambda *a, **k: None),
        mock.patch.object(orchestra_common, "turn_lease", lease.turn_lease),
        # a first anchor looks up a Sleeptime worker first (Stream J): none
        mock.patch.object(sm, "_owned_sleeptime_group",
                          lambda main_id, retries=5: None),
    ]
    with contextlib.ExitStack() as st:
        for p in patches:
            st.enter_context(p)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                run_session.preflight(client, "biv-session",
                                      [{"model": "ollama/m", "turns": 2}], "hi", False)
            except SystemExit:
                pass


def run_session_block(tmp: Path) -> None:
    lease = _Lease()
    c = SessionLetta(lease, anchor_exists=False)
    _preflight(tmp / "s1", c, lease)
    names = [n for n, _ in c.calls]
    _record("S1 a Session's first temporal_anchor: created, attached, recompiled "
            "under the session lease; the anchor is in view",
            names == ["create", "attach", "recompile"]
            and all(held for _, held in c.calls)
            and "<temporal_anchor>" in c.view,
            f"calls={c.calls}")

    lease = _Lease()
    c = SessionLetta(lease, anchor_exists=True)
    _preflight(tmp / "s2", c, lease)
    names = [n for n, _ in c.calls]
    _record("S2 a later Session (the anchor exists): the PATCH path, no extra "
            "recompile",
            names == ["update"] and "old anchor" not in c.view
            and "<temporal_anchor>" in c.view,
            f"calls={c.calls}")


# ── T-block — sleeptime enable (the being's inbox + the worker's fence) ──────
IDENTITY = ("persona", "human", "self_state", "threads")
LETTA_DEFAULT_WORKER_PERSONA = "letta default sleeptime persona"


class SleepWorld:
    """A being (main) and, once sleeptime is switched on, its worker — each with
    attached blocks and a stored view, modelled on Letta 0.16.8: the worker is
    created with EVERY main block plus its own memory_persona, compiled into its
    view at create; attach/detach never rebuild; a CHANGED block value written
    through the global block route rebuilds every agent attached to it (an
    unchanged one is a no-op); recompile rebuilds from attachments."""

    def __init__(self, *, inbox_on_main: bool, recompile_works: bool = True,
                 raise_for: tuple = (), persona_patch_fails: bool = False):
        self.main, self.worker = "agent-main", None
        self.blocks = {f"blk-{l}": SimpleNamespace(id=f"blk-{l}", label=l, value=l)
                       for l in IDENTITY}
        self.attached = {self.main: [self.blocks[f"blk-{l}"] for l in IDENTITY]}
        if inbox_on_main:
            self._add_inbox()
        self.views = {self.main: self._labels(self.main)}
        self.recompiles: list[str] = []
        self.recompile_works = recompile_works
        self.raise_for = set(raise_for)
        self.persona_patch_fails = persona_patch_fails
        self.fail_detach: set = set()
        self.fail_list: dict = {}          # "being"/"worker" -> {nth list call to fail}
        self._list_calls = {"being": 0, "worker": 0}
        self.group = None
        self._n = 0

    def _add_inbox(self):
        self.blocks["blk-memory_inbox"] = SimpleNamespace(
            id="blk-memory_inbox", label="memory_inbox", value="")
        self.attached[self.main].append(self.blocks["blk-memory_inbox"])

    def _labels(self, aid):
        return sorted(b.label for b in self.attached.get(aid, []))

    def rebuild(self, aid):
        self.views[aid] = self._labels(aid)

    def enable(self):                               # agents.update(enable_sleeptime=True)
        if self.worker:
            return
        self.worker = "agent-worker"
        self.blocks["blk-worker-persona"] = SimpleNamespace(
            id="blk-worker-persona", label="memory_persona",
            value=LETTA_DEFAULT_WORKER_PERSONA)
        self.attached[self.worker] = list(self.attached[self.main]) + [
            self.blocks["blk-worker-persona"]]
        self.rebuild(self.worker)
        self.group = {"id": "grp-1", "manager_type": "sleeptime",
                      "manager_agent_id": self.main,
                      "agent_ids": [self.main, self.worker],
                      "sleeptime_agent_frequency": None}

    def propagate_to_worker(self, label, *, later_rebuild: bool = True):
        """Letta's attach_block_async also attaches a block added to the being
        onto its sleeptime worker (and rebuilds neither). later_rebuild: some
        later rebuild of the worker has since compiled it into its view."""
        bid = f"blk-{label}"
        self.blocks[bid] = SimpleNamespace(id=bid, label=label, value=label)
        self.attached[self.main].append(self.blocks[bid])
        self.attached[self.worker].append(self.blocks[bid])
        if later_rebuild:
            self.views[self.worker] = self._labels(self.worker)

    # the REST seams sleeptime_manager reaches over httpx
    def http_get(self, url, **k):
        if url.endswith("/v1/groups/"):
            return SimpleNamespace(status_code=200,
                                   json=lambda: [self.group] if self.group else [])
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        if "/v1/agents/" in url:
            return SimpleNamespace(status_code=200 if tail in self.attached else 404,
                                   json=lambda: {})
        if "/v1/blocks/" in url:
            return SimpleNamespace(status_code=200 if tail in self.blocks else 404,
                                   json=lambda: {})
        return SimpleNamespace(status_code=404, json=lambda: {})

    def http_delete(self, url, **k):
        if "/v1/groups/" in url:
            self.group = None
        return SimpleNamespace(status_code=204)

    def http_patch(self, url, json=None, **k):
        if self.persona_patch_fails:
            raise RuntimeError("persona write failed")
        bid = url.rstrip("/").rsplit("/", 1)[-1]
        blk = self.blocks[bid]
        value = (json or {}).get("value")
        if value is not None and value != blk.value:          # changed -> rebuild
            blk.value = value
            for aid, lst in self.attached.items():
                if any(b.id == bid for b in lst):
                    self.rebuild(aid)
        return SimpleNamespace(status_code=200)


class _SleepClient:
    def __init__(self, w: SleepWorld):
        _models: dict = {}

        class _AgBlocks:
            def list(self, agent_id):
                who = "being" if agent_id == w.main else "worker"
                w._list_calls[who] += 1
                if w._list_calls[who] in w.fail_list.get(who, ()):
                    raise RuntimeError("transient read failure")
                return list(w.attached.get(agent_id, []))

            def attach(self, block_id, agent_id):
                lst = w.attached.setdefault(agent_id, [])
                if all(b.id != block_id for b in lst):
                    lst.append(w.blocks[block_id])

            def detach(self, block_id, agent_id):
                if block_id in w.fail_detach:
                    raise RuntimeError("detach failed")
                w.attached[agent_id] = [b for b in w.attached.get(agent_id, [])
                                        if b.id != block_id]

        class _Agents:
            blocks = _AgBlocks()

            def update(self, agent_id, **kw):
                if kw.get("enable_sleeptime"):
                    w.enable()
                if "model" in kw:           # the worker's model, as written
                    _models[agent_id] = kw["model"]

            def retrieve(self, agent_id=None):   # ... and read back (O3-06)
                return SimpleNamespace(llm_config=SimpleNamespace(
                    handle=_models.get(agent_id), model=None))

            def delete(self, agent_id=None):
                w.attached.pop(agent_id, None)
                w.views.pop(agent_id, None)
                if agent_id == w.worker:
                    w.worker = None

            def export_file(self, agent_id=None, **kw):
                # the STORED view read back (Letta's export: the in-context
                # system message, its <memory_blocks> section a <label> line
                # per block) — never the recompile's return value
                body = "\n".join(f"<{l}>" for l in w.views.get(agent_id, []))
                return json.dumps({"agents": [{
                    "in_context_message_ids": ["m0"],
                    "messages": [{"id": "m0", "content":
                                  f"<memory_blocks>\n{body}\n</memory_blocks>"}]}]})

            def recompile(self, agent_id=None, **kw):
                who = "being" if agent_id == w.main else "worker"
                w.recompiles.append(who)
                if who in w.raise_for:
                    raise RuntimeError("recompile boom")
                if w.recompile_works:
                    w.rebuild(agent_id)

        class _Blocks:
            def create(self, label, value, description, limit):
                w._n += 1
                bid = f"blk-new-{label}-{w._n}"
                w.blocks[bid] = SimpleNamespace(id=bid, label=label, value=value)
                return w.blocks[bid]

            def delete(self, bid):
                w.blocks.pop(bid, None)

        class _Runs:                    # the worker's runs (item 2b): none active
            def list(self, agent_id=None, active=None, limit=None, **kw):
                return SimpleNamespace(items=[])

        self.agents = _Agents()
        self.blocks = _Blocks()
        self.runs = _Runs()


def _enable(w: SleepWorld, *, verify: bool = True):
    def _group(main_id, retries=5, *, strict=False):
        return w.group

    def _setfreq(group_id, main_id, freq):
        w.group["sleeptime_agent_frequency"] = freq
        return True

    fake_httpx = SimpleNamespace(get=w.http_get, delete=w.http_delete,
                                 patch=w.http_patch)
    with mock.patch.object(sm, "_agent_sleeptime_group", _group), \
            mock.patch.object(sm, "_set_frequency", _setfreq), \
            mock.patch.object(sm, "_rest", lambda: ("http://fake", {})), \
            mock.patch.object(sm, "httpx", fake_httpx), \
            contextlib.ExitStack() as stack:
        if not verify:                              # the pre-R05 path, as a control
            stack.enter_context(mock.patch.object(
                sm, "_verify_worker_view", lambda *a, **k: None))
        try:
            return sm.enable_sleeptime(_SleepClient(w), w.main, "inbox_only",
                                       ack_local_worker=True)
        except sm.SleeptimeError as e:
            return {"error": str(e)}
        except Exception as e:  # noqa: BLE001 — an escape without teardown
            return {"error": f"escaped {type(e).__name__}: {e}"}


FENCED = ["memory_inbox", "memory_persona"]


def run_sleeptime_block() -> None:
    w = SleepWorld(inbox_on_main=False, recompile_works=False, persona_patch_fails=True)
    _enable(w, verify=False)
    _record("T0 control: a first enable whose persona write fails, without a "
            "working recompile and without the stored-view read-back, leaves "
            "the worker reading the identity blocks the fence detached",
            set(IDENTITY) <= set(w.views.get(w.worker, []))
            and set(IDENTITY).isdisjoint(w._labels(w.worker)),
            f"worker view={w.views.get(w.worker)} attached={w._labels(w.worker)}")

    w = SleepWorld(inbox_on_main=False, recompile_works=False, persona_patch_fails=True)
    st = _enable(w)
    _record("T0b the same world with the stored-view read-back (R05): the stale "
            "view is caught and the worker torn down, never reported fenced",
            "stored view did not match" in str(st.get("error") or "")
            and "switched off" in str(st.get("error") or "")
            and w.group is None and w.worker is None,
            f"st={st} group={w.group} worker={w.worker}")

    w = SleepWorld(inbox_on_main=False, persona_patch_fails=True)
    st = _enable(w)
    _record("T1 sleeptime first enable (persona write failed): the being sees "
            "memory_inbox, the worker only its fenced set; both recompiled",
            st.get("enabled") is True and st.get("view_refreshed") is True
            and "memory_inbox" in w.views[w.main] and w.views[w.worker] == FENCED
            and sorted(w.recompiles) == ["being", "worker"],
            f"st={st} being={w.views[w.main]} worker={w.views.get(w.worker)} "
            f"recompiles={w.recompiles}")

    w = SleepWorld(inbox_on_main=False)
    _enable(w)                                      # a healthy first enable
    w.propagate_to_worker("notes")                  # a later WBC Add block
    w_ctrl_view_before = list(w.views[w.worker])
    w.recompile_works = False
    _enable(w, verify=False)                        # re-apply, same focus (control)
    ctrl_stale = "notes" in w.views[w.worker]
    w.recompile_works = True
    w.recompiles.clear()
    st = _enable(w)
    _record("T2 sleeptime re-apply after Letta propagated a new block onto the "
            "worker: the fence detaches it and the recompile takes it out of the "
            "worker's view (without it the view keeps it — the persona write is "
            "unchanged, so nothing else rebuilds)",
            "notes" in w_ctrl_view_before and ctrl_stale
            and st.get("enabled") is True and w.views[w.worker] == FENCED
            and sorted(w.recompiles) == ["being", "worker"],
            f"ctrl_before={w_ctrl_view_before} ctrl_stale={ctrl_stale} st={st} "
            f"worker={w.views.get(w.worker)} recompiles={w.recompiles}")

    w = SleepWorld(inbox_on_main=False, raise_for=("being",))
    st = _enable(w)
    first_ok = (st.get("enabled") is True and st.get("view_refreshed") is False
                and "memory_inbox" not in w.views[w.main]
                and w.views[w.worker] == FENCED)
    w.raise_for.clear()
    st2 = _enable(w)                                # the retry, same world
    _record("T3 sleeptime: a failed being refresh is reported (view_refreshed "
            "false), and a retry on the same world refreshes it — never skipped "
            "as already current",
            first_ok and st2.get("view_refreshed") is True
            and "memory_inbox" in w.views[w.main],
            f"first={st} retry={st2} being={w.views[w.main]}")

    w = SleepWorld(inbox_on_main=False, raise_for=("worker",))
    st = _enable(w)
    _record("T4 sleeptime: a failed worker refresh fails CLOSED — the apparatus "
            "is torn down (no group, no worker left to schedule), the being keeps "
            "memory_inbox, and the error says it was switched off",
            "switched off" in str(st.get("error") or "")
            and w.group is None and w.worker is None
            and "agent-worker" not in w.attached
            and "memory_inbox" in w._labels(w.main),
            f"st={st} group={w.group} worker={w.worker}")

    w = SleepWorld(inbox_on_main=False)
    _enable(w)                                      # a healthy, fenced worker
    healthy = list(w.views[w.worker])
    w.propagate_to_worker("notes", later_rebuild=False)   # attached, not yet in view
    w.fail_detach.add("blk-notes")                  # the repair's detach fails
    w.recompiles.clear()
    st = _enable(w)                                 # repair, same focus
    _record("T5 a repair whose fence detach fails never publishes the forbidden "
            "block into the worker's view, and tears the worker down",
            healthy == FENCED and "leaked=['notes']" in str(st.get("error") or "")
            and "switched off" in str(st.get("error") or "")
            and "worker" not in w.recompiles
            and w.group is None and w.worker is None
            and {"memory_inbox", "notes"} <= set(w._labels(w.main)),
            f"st={st} recompiles={w.recompiles} group={w.group} worker={w.worker}")

    # T6-T9 — a fence read that cannot complete is never treated as safe. A
    # FIRST enable lists the being's blocks: 1 inbox ensure, 2 step-3 read,
    # 3 the early check, 4 the final check; and the worker's: 1 step-3 read,
    # 2 the early check, 3 the persona loop, 4 read_state, 5 the final check.
    being_all = set(IDENTITY) | {"memory_inbox"}
    for case, who, nth, expect, refreshed in (
            ("T6", "being", 3, "could not verify the sleeptime block fence", False),
            ("T7", "worker", 2, "could not verify the sleeptime block fence", False),
            ("T8", "worker", 1, "could not read the sleeptime worker's blocks", False),
            ("T9", "being", 4, "could not verify the sleeptime block fence", True)):
        w = SleepWorld(inbox_on_main=False)
        w.fail_list = {who: {nth}}
        st = _enable(w)
        err = str(st.get("error") or "")
        _record(f"{case} a first enable whose {who} read #{nth} fails (the "
                + {"T6": "early check", "T7": "early check", "T8": "step-3 read",
                   "T9": "final check"}[case]
                + ") tears the worker down and keeps every being block",
                expect in err and "switched off" in err
                and w.group is None and w.worker is None
                and being_all <= set(w._labels(w.main))
                and (("worker" in w.recompiles) is refreshed),
                f"st={st} recompiles={w.recompiles} group={w.group} worker={w.worker}")


def main() -> int:
    print("Probe — blocks in view (system message from the first turn)")
    with tempfile.TemporaryDirectory() as td:
        run_provision_blocks(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_movein_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_route_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_session_block(Path(td))
    run_sleeptime_block()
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
