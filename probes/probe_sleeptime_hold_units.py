#!/usr/bin/env python3
"""Stream J (2026-10-10) — every way of switching Sleeptime on ends fenced or off.

Turning Sleeptime on for a being IS the create of a separate worker agent that
Letta gives every one of the being's blocks. A lost answer at that create, a
failure after it, a block added later, or a worker run still going while the
fence is changed could each leave a worker that can read or write the being's
identity blocks.

HERMETIC: a stateful fake Letta world (the being, its worker, their blocks,
the worker's stored view and runs); the REST seams of sleeptime_manager are
replaced; the unfinished-setup record lives in a private turn store in a temp
folder; the lease is a fake. No live Letta, no real agent, nothing under the
live house. Every fake stops after a fixed number of calls.

Cases (red on the code before Stream J, green after):
  H1-H9  R04 — a lost answer at enable: a durable record is written BEFORE the
         create; the next apply, repair or server start reads Letta and drives
         an existing worker to fenced, or proves there is none; never a blind
         second create; the being stays paused while it is unknown.
  RH1-2  the router's answer and Repair with a record pending.

Runner: .venv/bin/python probes/probe_sleeptime_hold_units.py
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(1, str(REPO))

import sleeptime_manager as sm          # noqa: E402
import turn_lease                       # noqa: E402
import turn_store                       # noqa: E402

BEING = "holdunit"
MAIN, WORKER = "agent-main-unit", "agent-worker-unit"     # synthetic
SHARED = ("persona", "self_state", "threads", "human", "memory_inbox")
FORBIDDEN = {"persona", "self_state", "threads", "human"}
MAX_CALLS = 400                     # every fake stops after this many calls

_results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


class Crash(BaseException):
    """The process dies at this point (nothing after it runs)."""


class Blk:
    def __init__(self, bid, label, value=""):
        self.id, self.label, self.value = bid, label, value


class World:
    """The being, its worker (once made), their blocks, the group, the
    worker's stored view (what a recompile last compiled) and its runs."""

    def __init__(self, store, *, worker_exists=False, create_lands=True,
                 lose_answer=None):
        self.store = store
        self.blocks: dict[str, Blk] = {}
        self.attached: dict[str, list[Blk]] = {MAIN: []}
        for lbl in SHARED:
            self._attach(MAIN, self._blk(f"blk-{lbl}", lbl))
        self.group = None
        self.group_visible = True
        self.creates = 0
        self.kinds_at_create = None
        self.create_lands = create_lands
        self.lose_answer = lose_answer      # None | "unknown" | "refused"
        self.letta_started = None           # epoch; None = cannot be read
        self.calls = 0
        self.views: dict[str, str] = {}
        self.runs: list = []                # the worker's active runs
        self.runs_reads = 0
        self.runs_clear_after = None        # the run ends after n reads
        self.runs_fail = False              # runs cannot be listed
        self.propagated: list[str] = []     # blocks Letta also put on the worker
        self.group_reads = 0
        self.group_read_fails = False       # the owned-group listing raises
        self.deleted_agents: set[str] = set()
        self.freq_ok = True
        self.real_setfreq = False           # run the real _set_frequency
        self.freq_transport_fails = False   # its PATCH raises (no answer)
        self.list_fail_on = None            # (agent_id, nth list call) raises
        self.list_counts: dict[str, int] = {}
        self.recompile_noop = False         # returns, but the view is not rebuilt
        self.export_fails = False
        self.group_delete_status = 204
        self.state_read_fails = False       # read_state's strict listing raises
        self.agent_delete_fails = False     # deleting the worker agent raises
        self.agent_delete_crash = False     # ... the process dies right there
        self.kinds_at_group_delete = None   # records open when the group went
        self.flag_mode = "live"             # the being's enable_sleeptime as
                                            # read: "live" | "raise" | False | None
        self.attach_lands_then_raises = False   # the attach lands, its answer fails
        self.bg_runs: list = []             # active runs only background=True shows
        self.runs_full_done = False         # a full page of finished runs
        self.runs_kw: list = []             # each listing's extra arguments
        self.block_delete_fails = False     # a standalone block delete raises
        self.runs_read_hook = None          # called with each listing's timeout
        # An attach of a block to the being, as Letta may treat it:
        #   None     it lands and is answered
        #   "late"   no answer comes; Letta is still applying it (land_late)
        #   "crash"  the same, and the Hearth process dies at the send
        #   "answered_lag"  it lands on the being and is answered, but the
        #            hand-off to the worker comes later (land_late)
        #   an exception instance: raised, and nothing lands
        self.attach_mode = None
        self.late: list[str] = []           # attaches accepted, not yet landed
        self.main_attaches = 0              # attach requests for the being
        # The worker's model (O3-06). Letta makes a worker on the being's
        # own model; Hearth then writes the profile's and reads it back.
        self.models: dict[str, str] = {}
        self.worker_made_on = "synthetic-paid/being-model"
        self.model_write = "ok"             # "ok" | "raises" | "ignored"
        self.model_read_fails = False       # the worker cannot be read back
        self.model_writes = 0
        if worker_exists:
            self.make_worker()

    def tick(self):
        self.calls += 1
        if self.calls > MAX_CALLS:
            raise RuntimeError("fake call budget spent")

    def _blk(self, bid, label):
        self.blocks.setdefault(bid, Blk(bid, label))
        return self.blocks[bid]

    def _attach(self, aid, blk):
        lst = self.attached.setdefault(aid, [])
        if all(b.id != blk.id for b in lst):
            lst.append(blk)

    def land_late(self):
        """Letta finishes the attaches it was still applying: each block
        lands on the being and, as Letta does, on its worker (no view is
        rebuilt). A block deleted meanwhile cannot be attached."""
        for bid in self.late:
            if bid not in self.blocks:
                continue
            self._attach(MAIN, self.blocks[bid])    # no-op when already there
            if WORKER in self.attached and WORKER not in self.deleted_agents:
                self._attach(WORKER, self.blocks[bid])
                self.propagated.append(self.blocks[bid].label)
        self.late = []

    def make_worker(self):
        """What Letta does at enable: a worker with EVERY being block, its
        own job block, and a view compiled from all of them."""
        self.attached[WORKER] = []
        for b in list(self.attached[MAIN]):
            self._attach(WORKER, b)
        self._attach(WORKER, self._blk("blk-worker-persona", "memory_persona"))
        self.deleted_agents.discard(WORKER)
        self.models[WORKER] = self.worker_made_on
        self.group = {"id": "grp-unit", "manager_type": "sleeptime",
                      "manager_agent_id": MAIN, "agent_ids": [MAIN, WORKER],
                      "sleeptime_agent_frequency": 5}
        self.rebuild(WORKER)

    def rebuild(self, aid):
        labels = [b.label for b in self.attached.get(aid, [])]
        self.views[aid] = ("SYSTEM\n<memory_blocks>\n"
                           + "\n".join(f"<{l}>\nvalue\n</{l}>" for l in labels)
                           + "\n</memory_blocks>")

    def worker_shared_labels(self):
        main_ids = {b.id for b in self.attached[MAIN]}
        return {b.label for b in self.attached.get(WORKER, []) if b.id in main_ids}

    def pending(self):
        return [r for r in self.store.unresolved(BEING)
                if r.mutation_kind == "sleeptime"]


class _Page:
    def __init__(self, items):
        self.items = items


class Client:
    def __init__(self, w: World):
        outer = w

        class _AgBlocks:
            def list(self, agent_id=None, **kw):
                outer.tick()
                n = outer.list_counts[agent_id] = outer.list_counts.get(agent_id, 0) + 1
                if outer.list_fail_on == (agent_id, n):
                    raise RuntimeError("simulated block-list failure")
                return list(outer.attached.get(agent_id, []))

            def attach(self, block_id, agent_id=None):
                outer.tick()
                if agent_id == MAIN:
                    outer.main_attaches += 1
                    mode = outer.attach_mode
                    if isinstance(mode, BaseException):
                        raise mode
                    if mode in ("late", "crash"):
                        outer.late.append(block_id)
                        if mode == "crash":
                            raise Crash()
                        e = RuntimeError("simulated: no answer to the attach")
                        e._hearth_write_outcome_unknown = True
                        raise e
                outer._attach(agent_id, outer.blocks[block_id])
                if agent_id == MAIN and outer.attach_mode == "answered_lag":
                    outer.late.append(block_id)
                    return
                # Letta's attach_block_async: a block attached to the being is
                # attached to its sleeptime worker too (neither view rebuilt).
                if agent_id == MAIN and WORKER in outer.attached \
                        and WORKER not in outer.deleted_agents:
                    outer._attach(WORKER, outer.blocks[block_id])
                    outer.propagated.append(outer.blocks[block_id].label)
                if outer.attach_lands_then_raises:
                    e = RuntimeError("simulated: the attach landed, its answer was lost")
                    e._hearth_write_outcome_unknown = True
                    raise e

            def detach(self, block_id, agent_id=None):
                outer.tick()
                outer.attached[agent_id] = [b for b in outer.attached.get(agent_id, [])
                                            if b.id != block_id]

        class _Agents:
            blocks = _AgBlocks()

            def update(self, agent_id=None, enable_sleeptime=None, **kw):
                outer.tick()
                if "model" in kw:
                    outer.model_writes += 1
                    if outer.model_write == "raises":
                        raise RuntimeError("simulated model write failure")
                    if outer.model_write == "ok":
                        outer.models[agent_id] = kw["model"]
                    return
                if enable_sleeptime is True:
                    outer.creates += 1
                    outer.kinds_at_create = [r.mutation_kind for r in
                                             outer.store.unresolved(BEING)]
                    if outer.create_lands:
                        outer.make_worker()
                    if outer.lose_answer:
                        e = RuntimeError("simulated lost answer")
                        e._hearth_write_outcome_unknown = outer.lose_answer == "unknown"
                        raise e

            def recompile(self, agent_id=None, **kw):
                outer.tick()
                if not outer.recompile_noop:
                    outer.rebuild(agent_id)
                return "a return value is never the evidence"

            def delete(self, agent_id=None):
                outer.tick()
                if outer.agent_delete_crash:
                    raise Crash()
                if outer.agent_delete_fails:
                    raise RuntimeError("simulated worker delete failure")
                outer.deleted_agents.add(agent_id)
                outer.attached.pop(agent_id, None)

            def retrieve(self, agent_id=None):
                outer.tick()
                if outer.flag_mode == "raise":
                    raise RuntimeError("simulated transient read failure")
                flag = (outer.group is not None if outer.flag_mode == "live"
                        else outer.flag_mode)
                if agent_id == WORKER and outer.model_read_fails:
                    raise RuntimeError("simulated: the worker cannot be read")
                llm = (SimpleNamespace(handle=outer.models[agent_id], model=None)
                       if agent_id in outer.models else None)
                return SimpleNamespace(enable_sleeptime=flag,
                                       system="S", llm_config=llm,
                                       embedding_config=None)

            def export_file(self, agent_id=None, **kw):
                outer.tick()
                if outer.export_fails:
                    raise RuntimeError("simulated export failure")
                view = outer.views.get(agent_id, "")
                return json.dumps({"agents": [{
                    "in_context_message_ids": ["message-0"],
                    "messages": [{"id": "message-0", "content": view}]}]})

        class _Blocks:
            def create(self, label=None, value="", description="", limit=None, **kw):
                outer.tick()
                blk = outer._blk(f"blk-new-{label}", label)
                blk.value = value or ""
                return blk

            def delete(self, block_id):
                outer.tick()
                if outer.block_delete_fails:
                    raise RuntimeError("simulated block delete failure")
                outer.blocks.pop(block_id, None)

        class _Runs:
            def list(self, agent_id=None, active=None, limit=None, **kw):
                outer.tick()
                outer.runs_reads += 1
                if outer.runs_fail:
                    raise RuntimeError("simulated: runs cannot be listed")
                outer.runs_kw.append(dict(kw))
                if outer.runs_read_hook is not None:
                    outer.runs_read_hook(kw.get("timeout"))
                if outer.runs_clear_after is not None and \
                        outer.runs_reads > outer.runs_clear_after:
                    outer.runs = []
                    outer.bg_runs = []
                if outer.runs_full_done:
                    return _Page([_run("completed") for _ in range(limit or 50)])
                src = outer.bg_runs if kw.get("background") else outer.runs
                return _Page([r for r in src if agent_id == WORKER])

        self.agents = _Agents()
        self.blocks = _Blocks()
        self.runs = _Runs()


@contextlib.contextmanager
def seams(w: World, *, patch_sleep: bool = True, gate_open: bool = True):
    """The REST seams sleeptime_manager reaches outside the SDK client.
    gate_open: the live check of worker-run visibility counts as recorded
    (every case but G1-G4 tests what happens once Sleeptime may be on)."""
    def _owned(main_id, retries=5):
        w.tick()
        w.group_reads += 1
        if w.group_read_fails:
            raise sm.SleeptimeError("could not list sleeptime groups (simulated)")
        return w.group if (w.group and w.group_visible) else None

    def _lenient(main_id, retries=5, *, strict=False):
        w.tick()
        if strict and w.state_read_fails:
            raise sm.SleeptimeError("could not list sleeptime groups (simulated)")
        return w.group if (w.group and w.group_visible) else None

    def _setfreq(group_id, main_id, freq):
        w.tick()
        if w.freq_ok and w.group:
            w.group["sleeptime_agent_frequency"] = freq
        return w.freq_ok

    def _resp(status):
        return SimpleNamespace(status_code=status, json=lambda: [])

    def _get(url, **kw):
        w.tick()
        if "/v1/agents/" in url:
            return _resp(404 if WORKER in w.deleted_agents else 200)
        if "/v1/blocks/" in url:
            return _resp(404 if url.rstrip("/").split("/")[-1] not in w.blocks else 200)
        return _resp(404)

    def _delete(url, **kw):
        w.tick()
        if "/v1/groups/" in url:
            if w.group_delete_status >= 300:
                return _resp(w.group_delete_status)
            w.kinds_at_group_delete = [r.mutation_kind for r in
                                       w.store.unresolved(BEING)]
            w.group = None
        return _resp(204)

    def _patch(url, json=None, **kw):
        w.tick()
        if "/v1/groups/" in url:
            if w.freq_transport_fails:
                raise ConnectionResetError("simulated transport failure")
            if w.group:
                w.group["sleeptime_agent_frequency"] = (
                    json["manager_config"]["sleeptime_agent_frequency"])
        return _resp(200)

    fake_httpx = types.SimpleNamespace(get=_get, delete=_delete, patch=_patch)
    import turn_reconcile
    with contextlib.ExitStack() as stack:
        # Letta's start time comes from the world, never the container runtime
        stack.enter_context(mock.patch.object(
            turn_reconcile, "docker_letta_started_at", lambda: w.letta_started))
        stack.enter_context(mock.patch.object(sm, "_owned_sleeptime_group", _owned))
        stack.enter_context(mock.patch.object(sm, "_agent_sleeptime_group", _lenient))
        if not w.real_setfreq:
            stack.enter_context(mock.patch.object(sm, "_set_frequency", _setfreq))
        stack.enter_context(mock.patch.object(sm, "_rest", lambda: ("http://fake", {})))
        stack.enter_context(mock.patch.object(sm, "httpx", fake_httpx))
        stack.enter_context(mock.patch.object(
            sm, "WORKER_RUNS_SEEN_LIVE", gate_open, create=True))
        if patch_sleep:
            stack.enter_context(mock.patch.object(time, "sleep", lambda s: None))
        else:                               # one look, no wait (route tests)
            stack.enter_context(mock.patch.object(sm, "QUIET_WAIT_S", 0.0))
        yield


def run_router_ack(tmp: Path) -> None:
    """O3-06 at the route: Apply passes the Steward's confirmation and records
    it; Repair re-uses the recorded one (same worker model only) and never
    passes it silently; the unconfirmed refusal carries what the page needs."""
    import yaml
    model = sm.profile_spec("inbox_only")["model"]
    seen = {}

    def _ok(client, agent_id, profile, **kw):
        seen["ack"] = kw.get("ack_local_worker")
        return {"enabled": True, "frequency": 15, "view_verified": True,
                "view_refreshed": True, "worker_model": model,
                "sleeptime_attached_labels": ["memory_inbox", "memory_persona"]}

    def _unconfirmed(client, agent_id, profile, **kw):
        seen["ack"] = kw.get("ack_local_worker")
        raise sm.SleeptimeLocalWorkerUnconfirmed(model)

    def _manifest(d: Path) -> dict:
        return yaml.safe_load((d / "beings" / f"{BEING}.yaml").read_text(
            encoding="utf-8")).get("sleeptime") or {}

    seen.clear()
    r, _ = _router_post(tmp / "ra1", "sleeptime/apply",
                        {"profile": "inbox_only", "snapshot_id": "snap-1"},
                        enable=_ok)
    check("RA1 Apply without the Steward's yes passes no confirmation to the "
          "engine, and records none",
          r.status_code == 200 and seen.get("ack") is False
          and "local_worker_ack" not in _manifest(tmp / "ra1"),
          f"status={r.status_code} seen={seen} m={_manifest(tmp / 'ra1')}")

    seen.clear()
    r, _ = _router_post(tmp / "ra2", "sleeptime/apply",
                        {"profile": "inbox_only", "snapshot_id": "snap-1",
                         "ack_local_worker": True}, enable=_ok)
    d = r.json()
    check("RA2 Apply with the Steward's yes passes it, answers with the "
          "worker's model, and records which model was confirmed",
          r.status_code == 200 and seen.get("ack") is True
          and d.get("worker_model") == model
          and _manifest(tmp / "ra2").get("local_worker_ack") == model,
          f"status={r.status_code} seen={seen} body={d} "
          f"m={_manifest(tmp / 'ra2')}")

    seen.clear()
    r, _ = _router_post(tmp / "ra3", "sleeptime/apply",
                        {"profile": "inbox_only", "snapshot_id": "snap-1"},
                        enable=_unconfirmed)
    d = r.json()
    check("RA3 an unconfirmed Apply is a 422 that names what to confirm and "
          "the model, in the engine's plain words (so the page can ask)",
          r.status_code == 422 and d.get("applied") is False
          and d.get("needs_ack") == "local_worker"
          and d.get("worker_model") == model
          and d.get("detail") == str(sm.SleeptimeLocalWorkerUnconfirmed(model)),
          f"status={r.status_code} body={d}")

    for tag, recorded, want in (
            ("RA4 Repair with no confirmation on record passes none", None, False),
            ("RA5 Repair re-uses the confirmation recorded for this being",
             model, True),
            ("RA6 a confirmation recorded for a different worker model is "
             "not re-used", "ollama/some-other-model", False)):
        seen.clear()
        ms = {"profile": "inbox_only"}
        if recorded:
            ms["local_worker_ack"] = recorded
        r, _ = _router_post(tmp / tag[:3].lower(), "sleeptime/repair",
                            {"snapshot_id": "snap-1"}, manifest_sleeptime=ms,
                            enable=_ok)
        check(tag, r.status_code == 200 and seen.get("ack") is want,
              f"status={r.status_code} seen={seen}")

    seen.clear()
    r, _ = _router_post(tmp / "ra7", "sleeptime/repair", {"snapshot_id": "snap-1"},
                        manifest_sleeptime={"profile": "inbox_only"},
                        enable=_unconfirmed)
    d = r.json()
    detail = d.get("detail") or ""
    check("RA7 a Repair that would have to make a new local worker with no "
          "confirmation on record is refused with the same plain reason, and "
          "says Apply is where the question is",
          r.status_code == 422 and seen.get("ack") is False
          and detail.startswith(str(sm.SleeptimeLocalWorkerUnconfirmed(model)))
          and detail.endswith("Use Apply to switch Sleeptime on: it asks you "
                              "first."),
          f"status={r.status_code} body={d}")

    with mock.patch.object(sm, "read_state", lambda client, aid: {
            "enabled": True, "frequency": 15, "worker_model": model,
            "sleeptime_attached_labels": ["memory_inbox", "memory_persona"]}):
        r, _ = _router_post(tmp / "ra8", "sleeptime/state", {}, get=True,
                            manifest_sleeptime={"profile": "inbox_only"})
    d = r.json()
    check("RA8 the Sleeptime state names the model the worker is on",
          r.status_code == 200 and d.get("worker_model") == model
          and d.get("enabled") is True, f"status={r.status_code} body={d}")


def hold_for(w: World):
    cls = getattr(sm, "SetupHold", None)
    if cls is None:
        raise AttributeError("sleeptime_manager has no SetupHold")
    return cls(BEING, store=w.store, letta_started_at=lambda: w.letta_started)


def enable(w: World, *, hold=True, profile="inbox_only", gate_open=True, **kw):
    """('ok', state) or ('raise', exc). The Steward's confirmation of a
    worker on a local model is given unless a case withholds it (M5-M8)."""
    kw.setdefault("ack_local_worker", True)
    with seams(w, gate_open=gate_open):
        try:
            if hold:
                kw["hold"] = hold_for(w)
            return "ok", sm.enable_sleeptime(Client(w), MAIN, profile, **kw)
        except Exception as e:      # noqa: BLE001 — the case records the type
            return "raise", e


def is_a(exc, name):
    cls = getattr(sm, name, None)
    return cls is not None and isinstance(exc, cls)


def new_store(tmp: Path, sub: str):
    (tmp / sub).mkdir(parents=True, exist_ok=True)
    path = tmp / sub / "turns.sqlite3"
    return turn_store.TurnStore(path), path


def fenced(w: World) -> bool:
    return w.worker_shared_labels() == {"memory_inbox"}


class FakeLease:
    def __init__(self):
        self.kwargs = []
        self.LeaseBusy = turn_lease.LeaseBusy

    @contextlib.contextmanager
    def __call__(self, being, holder, *, blocking=False, **kw):
        self.kwargs.append(dict(kw, blocking=blocking))
        yield


# ── R04: a lost answer at enable ─────────────────────────────────────────────
def run_r04(tmp: Path) -> None:
    # H0 — the old shape of the flaw, through the old entry point (no
    # record): the answer is lost after Letta made the worker. Before Stream J
    # the error escaped and the worker kept every being block.
    store, _ = new_store(tmp, "h0")
    w = World(store, lose_answer="unknown", create_lands=True)
    kind, res = enable(w, hold=False)
    check("H0 lost answer after Letta made the worker: the worker is found "
          "and fenced, never left carrying the being's blocks",
          kind == "ok" and fenced(w) and w.creates == 1,
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'} "
          f"shared={sorted(w.worker_shared_labels())}")

    # H1 — the create's answer is lost, but Letta made the worker.
    store, _ = new_store(tmp, "h1")
    w = World(store, lose_answer="unknown", create_lands=True)
    kind, res = enable(w)
    check("H1 lost answer, worker made: a record existed BEFORE the create; "
          "the worker is found and fenced; the record is settled; one create",
          kind == "ok" and w.kinds_at_create == ["sleeptime"] and fenced(w)
          and not w.pending() and w.creates == 1,
          f"kind={kind} res={type(res).__name__ if kind == 'raise' else 'ok'} "
          f"at_create={w.kinds_at_create} shared={sorted(w.worker_shared_labels())} "
          f"pending={len(w.pending())} creates={w.creates}")

    # H2 — the create's answer is lost and no worker can be seen yet.
    store, path = new_store(tmp, "h2")
    w = World(store, lose_answer="unknown", create_lands=False)
    kind, res = enable(w)
    unresolved = turn_store.unresolved_count(path, BEING)
    check("H2 lost answer, no worker seen: the setup is held unknown — the "
          "record stays and the being's lease refuses new turns",
          kind == "raise" and is_a(res, "SleeptimeSetupPending")
          and len(w.pending()) == 1 and unresolved >= 1 and w.creates == 1,
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'} "
          f"pending={len(w.pending())} unresolved={unresolved}")

    # H3 — Repair while the create might still land: never a second create.
    w.lose_answer = None
    kind, res = enable(w)
    check("H3 Repair while the lost create may still land: refused as still "
          "unknown, NO second create, record kept",
          kind == "raise" and is_a(res, "SleeptimeSetupPending")
          and w.creates == 1 and len(w.pending()) == 1,
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'} "
          f"creates={w.creates} pending={len(w.pending())}")

    # H4 — the worker appears later; the next Repair finds and fences it.
    w.make_worker()
    kind, res = enable(w)
    check("H4 the worker appears later: the next Repair fences it, rebuilds "
          "its view, settles the record, and never creates",
          kind == "ok" and fenced(w) and not w.pending() and w.creates == 1
          and "<persona>" not in w.views.get(WORKER, "<persona>"),
          f"kind={kind} exc={res if kind == 'raise' else '-'} "
          f"shared={sorted(w.worker_shared_labels())} pending={len(w.pending())} "
          f"creates={w.creates}")

    # H5 — proof of none: Letta restarted after the send was stamped ended.
    store, _ = new_store(tmp, "h5")
    w = World(store, lose_answer="unknown", create_lands=False)
    enable(w)
    w.lose_answer = None
    w.letta_started = time.time() + 5
    kind, res = enable(w, allow_create=False)
    check("H5 proven none (Letta restarted after the lost send, no group): "
          "the record is settled, nothing is created",
          kind == "ok" and res.get("enabled") is False and not w.pending()
          and w.creates == 1,
          f"kind={kind} res={res} pending={len(w.pending())} creates={w.creates}")

    # H6 — a definite refusal at the create: nothing was made, nothing held.
    store, _ = new_store(tmp, "h6")
    w = World(store, lose_answer="refused", create_lands=False)
    kind, res = enable(w)
    check("H6 a definite refusal at the create: the error is reported and the "
          "record is settled (nothing was made)",
          kind == "raise" and not is_a(res, "SleeptimeSetupPending")
          and not w.pending() and w.creates == 1,
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'} "
          f"pending={len(w.pending())}")

    # H7 — server start: the reconcile fences a worker a lost create made.
    store, _ = new_store(tmp, "h7")
    w = World(store, lose_answer="unknown", create_lands=False)
    enable(w)
    w.make_worker()
    lease = FakeLease()
    out = "-"
    with seams(w):
        try:
            out = sm.reconcile_pending(Client(w), BEING, MAIN, profile="inbox_only",
                                       lease=lease, store=w.store,
                                       letta_started_at=lambda: w.letta_started)
        except Exception as e:      # noqa: BLE001
            out = f"raised {type(e).__name__}"
    check("H7 server start: the reconcile takes the lease past the pause, "
          "fences the worker, settles the record, never creates",
          out == "settled" and fenced(w) and not w.pending() and w.creates == 1
          and lease.kwargs and lease.kwargs[0].get("allow_unresolved") is True,
          f"out={out} shared={sorted(w.worker_shared_labels())} "
          f"pending={len(w.pending())} lease={lease.kwargs}")

    # H7b — server start with still no worker and no proof: stays held.
    store, _ = new_store(tmp, "h7b")
    w = World(store, lose_answer="unknown", create_lands=False)
    enable(w)
    out = "-"
    with seams(w):
        try:
            out = sm.reconcile_pending(Client(w), BEING, MAIN, profile="inbox_only",
                                       lease=FakeLease(), store=w.store,
                                       letta_started_at=lambda: None)
        except Exception as e:      # noqa: BLE001
            out = f"raised {type(e).__name__}"
    check("H7b server start, no worker seen and no proof: the record stays "
          "(the being stays paused), nothing is created",
          out == "pending" and len(w.pending()) == 1 and w.creates == 1,
          f"out={out} pending={len(w.pending())} creates={w.creates}")

    # H8 — Letta answered the create, but its group is not listed yet (the
    # listing can lag). An empty listing then is not proof of none: the
    # setup stays held, and a Repair or Apply (the default allow_create, as
    # the routes call it) never sends a second create. Once the group shows,
    # it is fenced.
    store, _ = new_store(tmp, "h8")
    w = World(store, create_lands=True)
    w.group_visible = False
    kind1, res1 = enable(w)
    kind2, res2 = enable(w)                 # Repair / Apply, as routed
    creates_after_repair, pending_after_repair = w.creates, len(w.pending())
    w.group_visible = True
    kind3, res3 = enable(w)
    check("H8 the create answered but its group is not listed yet: held; a "
          "Repair/Apply before it shows sends NO second create and the being "
          "stays paused; once it shows it is fenced",
          kind1 == "raise" and is_a(res1, "SleeptimeSetupPending")
          and kind2 == "raise" and is_a(res2, "SleeptimeSetupPending")
          and creates_after_repair == 1 and pending_after_repair == 1
          and kind3 == "ok" and fenced(w) and not w.pending() and w.creates == 1,
          f"first={kind1}:{type(res1).__name__ if kind1 == 'raise' else '-'} "
          f"second={kind2}:{type(res2).__name__ if kind2 == 'raise' else '-'} "
          f"creates_after_repair={creates_after_repair} "
          f"pending_after_repair={pending_after_repair} third={kind3} "
          f"creates={w.creates}")

    # H8b — the same lag at server start: the reconcile (never creates) must
    # not settle the record on the empty listing either; the being stays
    # paused until the group shows or Letta's restart proves none.
    store, _ = new_store(tmp, "h8b")
    w = World(store, create_lands=True)
    w.group_visible = False
    enable(w)
    out = "-"
    with seams(w):
        try:
            out = sm.reconcile_pending(Client(w), BEING, MAIN, profile="inbox_only",
                                       lease=FakeLease(), store=w.store,
                                       letta_started_at=lambda: None)
        except Exception as e:      # noqa: BLE001
            out = f"raised {type(e).__name__}"
    check("H8b server start with the answered create's group not listed yet: "
          "'pending', the record kept (the worker it made is not freed)",
          out == "pending" and len(w.pending()) == 1 and w.creates == 1,
          f"out={out} pending={len(w.pending())} creates={w.creates}")

    # H9 — profile off (Disable, or a manifest that says off) with a record.
    store, _ = new_store(tmp, "h9")
    w = World(store, lose_answer="unknown", create_lands=False)
    enable(w)
    kind1, res1 = enable(w, profile="off")
    w.make_worker()
    kind2, res2 = enable(w, profile="off")
    check("H9 off with a record pending: refused while the create may still "
          "land; once the worker shows it is torn down (verified) and the "
          "record settles",
          kind1 == "raise" and is_a(res1, "SleeptimeSetupPending")
          and kind2 == "ok" and w.group is None and WORKER in w.deleted_agents
          and not w.pending(),
          f"first={kind1}:{type(res1).__name__ if kind1 == 'raise' else '-'} "
          f"second={kind2}:{res2 if kind2 == 'raise' else 'ok'} "
          f"pending={len(w.pending())}")


# ── R05 / item 2(c): every failure after the worker exists ends verified safe ─
def safe_off(w: World) -> bool:
    """Verified off: no group, the worker agent deleted."""
    return w.group is None and WORKER in w.deleted_agents


def view_clean(w: World) -> bool:
    """The worker's STORED view (what Letta would run it with) carries no
    being block but its allowed one."""
    view = w.views.get(WORKER, "")
    return "<memory_inbox>" in view and not any(f"<{l}>" in view for l in FORBIDDEN)


def run_r05(tmp: Path) -> None:
    def fresh(sub, **knobs):
        store, _ = new_store(tmp, sub)
        w = World(store)
        for k, v in knobs.items():
            setattr(w, k, v)
        return w

    # F1 — the cadence write is refused after the worker exists.
    w = fresh("f1", freq_ok=False)
    kind, res = enable(w)
    check("F1 cadence write refused: torn down and verified gone, the answer "
          "says switched off, the record settled (the being is not paused)",
          kind == "raise" and is_a(res, "SleeptimeTornDown") and safe_off(w)
          and "switched off" in str(res) and not w.pending(),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'} "
          f"group={'gone' if w.group is None else 'present'} pending={len(w.pending())}")

    # F2 — the cadence PATCH itself raises (no answer at all).
    w = fresh("f2", real_setfreq=True, freq_transport_fails=True)
    kind, res = enable(w)
    check("F2 cadence PATCH raises in transport: handled, torn down and "
          "verified gone",
          kind == "raise" and is_a(res, "SleeptimeTornDown") and safe_off(w)
          and not w.pending(),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'}: "
          f"{res if kind == 'raise' else ''} group={'gone' if w.group is None else 'present'}")

    # F3 — the persona step's block read fails (it sat outside any guard).
    w = fresh("f3", list_fail_on=(WORKER, 3))
    kind, res = enable(w)
    ok3 = ((kind == "ok" and fenced(w) and view_clean(w) and res.get("view_verified") is True)
           or (kind == "raise" and is_a(res, "SleeptimeTornDown") and safe_off(w)))
    check("F3 the persona step's read fails: the run still ends verified safe "
          "(fenced with the stored view checked, or verified off)",
          ok3 and not w.pending(),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'} "
          f"view_clean={view_clean(w)} group={'gone' if w.group is None else 'present'}")

    # F4 — the recompile answers, but the stored view still carries every
    # being block: only the export read-back can tell.
    w = fresh("f4", recompile_noop=True)
    kind, res = enable(w)
    check("F4 the recompile answered but the stored view is stale: the export "
          "read-back catches it and the worker is torn down (verified)",
          kind == "raise" and is_a(res, "SleeptimeTornDown") and safe_off(w)
          and not w.pending(),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else 'returned success'} "
          f"group={'gone' if w.group is None else 'present'}")

    # F5 — the stored view cannot be read back.
    w = fresh("f5", export_fails=True)
    kind, res = enable(w)
    check("F5 the stored view cannot be read back: unknown is not safe — torn "
          "down (verified)",
          kind == "raise" and is_a(res, "SleeptimeTornDown") and safe_off(w),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else 'returned success'}")

    # F6 — a failure after the worker exists AND the teardown fails too.
    w = fresh("f6", freq_ok=False, group_delete_status=500)
    kind, res = enable(w)
    check("F6 the teardown fails too: reported as not safe, and the record "
          "stays so the being stays paused until Repair",
          kind == "raise" and is_a(res, "SleeptimeUnsafe")
          and not is_a(res, "SleeptimeTornDown") and len(w.pending()) == 1,
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'} "
          f"pending={len(w.pending())}")

    # F7 — the final state read cannot complete.
    w = fresh("f7", state_read_fails=True)
    kind, res = enable(w)
    check("F7 the final state read fails: unverified is not safe — torn down "
          "(verified)",
          kind == "raise" and is_a(res, "SleeptimeTornDown") and safe_off(w),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'}")

    # F8 — the ordinary success: fenced, and the stored view verified.
    w = fresh("f8")
    kind, res = enable(w)
    check("F8 success is reported only with the stored view read back and "
          "verified (fenced: memory_inbox and its own job block only)",
          kind == "ok" and fenced(w) and view_clean(w)
          and res.get("view_verified") is True and not w.pending(),
          f"kind={kind} res={res if kind == 'ok' else type(res).__name__}")


def _run(status="running", age_s=0.0):
    from datetime import datetime, timezone
    return SimpleNamespace(status=status, created_at=datetime.fromtimestamp(
        time.time() - age_s, tz=timezone.utc))


def _unfenced_worker(tmp: Path, sub: str, **knobs) -> World:
    """A being whose worker exists and still carries every being block (a
    Repair's starting point), with a worker run in flight unless knobs say."""
    store, _ = new_store(tmp, sub)
    w = World(store, worker_exists=True)
    w.runs = [_run()]
    for k, v in knobs.items():
        setattr(w, k, v)
    return w


def run_quiet(tmp: Path) -> None:
    """Item 2b: Repair and teardown never race a worker run. The caller's
    lease already stopped new scheduling; a run in flight is waited for
    (bounded) or refused, and runs that cannot be seen refuse too."""
    allowed = sm.QUIET_WAIT_S // sm.QUIET_POLL_S + 1 if hasattr(sm, "QUIET_WAIT_S") else 0

    w = _unfenced_worker(tmp, "q1")
    before = set(w.worker_shared_labels())
    kind, res = enable(w)
    check("Q1 Repair while a worker run stays active: refused busy after a "
          "bounded wait — the fence untouched, no record written",
          kind == "raise" and is_a(res, "SleeptimeBusy")
          and not getattr(res, "unknown", True)
          and w.worker_shared_labels() == before and w.group is not None
          and not w.pending() and 1 < w.runs_reads <= allowed,
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else 'returned'} "
          f"shared={sorted(w.worker_shared_labels())} reads={w.runs_reads}")

    w = _unfenced_worker(tmp, "q2", runs_clear_after=2)
    kind, res = enable(w)
    # reads: two polls see the run; the third shows none, then the
    # background listing (Grok MEDIUM 4) shows none too -> 4
    check("Q2 Repair while a worker run is finishing: waits for it, then "
          "fences (stored view verified)",
          kind == "ok" and fenced(w) and res.get("view_verified") is True
          and w.runs_reads == 4,
          f"kind={kind} reads={w.runs_reads} "
          f"res={res if kind == 'ok' else type(res).__name__}")

    w = _unfenced_worker(tmp, "q3", runs=[], runs_fail=True)
    before = set(w.worker_shared_labels())
    kind, res = enable(w)
    check("Q3 Letta does not show the worker's runs: an honest busy refusal "
          "(unknown), nothing touched",
          kind == "raise" and is_a(res, "SleeptimeBusy")
          and getattr(res, "unknown", False) is True
          and w.worker_shared_labels() == before and not w.pending(),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else 'returned'}")

    w = _unfenced_worker(tmp, "q4")
    with seams(w):
        try:
            sm.disable_sleeptime(Client(w), MAIN, quiesce=True,
                                 letta_started_at=lambda: None)
            kind, res = "ok", None
        except Exception as e:      # noqa: BLE001
            kind, res = "raise", e
    check("Q4 Disable while a worker run stays active: refused busy, the "
          "group and the worker untouched",
          kind == "raise" and is_a(res, "SleeptimeBusy") and w.group is not None
          and WORKER not in w.deleted_agents,
          f"kind={kind} exc={type(res).__name__ if res else '-'}")

    w = _unfenced_worker(tmp, "q5", runs=[_run(age_s=3600)])
    w.letta_started = time.time() - 60
    kind, res = enable(w)
    w2 = _unfenced_worker(tmp, "q5b", runs=[_run(age_s=3600)])
    kind2, res2 = enable(w2)            # Letta's start time cannot be read
    check("Q5 a run left 'running' from before Letta last started cannot be "
          "running and does not block Repair; with Letta's start unknown it "
          "still refuses",
          kind == "ok" and fenced(w)
          and kind2 == "raise" and is_a(res2, "SleeptimeBusy"),
          f"kind={kind} kind2={kind2}")

    w = _unfenced_worker(tmp, "q6")
    w.store.begin_mutation(BEING, kind="sleeptime", fields={
        "phase": "fence", "profile": "inbox_only", "worker": WORKER,
        "private_blocks": []})
    lease = FakeLease()
    with seams(w):
        out = sm.reconcile_pending(Client(w), BEING, MAIN, profile="inbox_only",
                                   lease=lease, store=w.store,
                                   letta_started_at=lambda: None)
    check("Q6 the reconcile meets a worker run: 'busy', the record kept (the "
          "being stays paused)",
          out == "busy" and len(w.pending()) == 1,
          f"out={out} pending={len(w.pending())}")

    # Q6b — Grok LOW 5: the start pass cannot fence, tears the worker down
    # and verifies it gone. That is settled, not "stays paused".
    w = _unfenced_worker(tmp, "q6b", runs=[])
    w.freq_ok = False
    w.store.begin_mutation(BEING, kind="sleeptime", fields={
        "phase": "fence", "profile": "inbox_only", "worker": WORKER,
        "private_blocks": []})
    with seams(w):
        try:
            out = sm.reconcile_pending(Client(w), BEING, MAIN,
                                       profile="inbox_only", lease=FakeLease(),
                                       store=w.store,
                                       letta_started_at=lambda: None)
        except Exception as e:      # noqa: BLE001
            out = f"raised {type(e).__name__}"
    check("Q6b the start pass cannot fence, so it tears the worker down "
          "(verified gone): it reports 'settled', nothing left pending",
          out == "settled" and safe_off(w) and not w.pending(),
          f"out={out} pending={len(w.pending())} worker_gone={WORKER in w.deleted_agents}")

    store, _ = new_store(tmp, "q7")
    w = World(store)
    w.freq_ok = False
    kind, res = enable(w)               # a first enable: no worker before it
    check("Q7 a first enable checks no runs (no worker existed) and its "
          "failure teardown does not wait (same lease, just made)",
          kind == "raise" and is_a(res, "SleeptimeTornDown")
          and w.runs_reads == 0,
          f"kind={kind} reads={w.runs_reads}")

    # Q8/Q9 — Grok MEDIUM 4: a run only the background listing shows, and a
    # full page that shows nothing live, are no proof of quiet.
    w = _unfenced_worker(tmp, "q8", runs=[], bg_runs=[_run()])
    before = set(w.worker_shared_labels())
    kind, res = enable(w)
    asked_bg = any(k.get("background") is True for k in w.runs_kw)
    check("Q8 a worker run that only the background=True listing shows: "
          "Repair refuses busy, nothing touched",
          kind == "raise" and is_a(res, "SleeptimeBusy")
          and not getattr(res, "unknown", True) and asked_bg
          and w.worker_shared_labels() == before and not w.pending(),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else 'returned'} "
          f"asked_background={asked_bg}")

    w = _unfenced_worker(tmp, "q9", runs=[], runs_full_done=True)
    before = set(w.worker_shared_labels())
    kind, res = enable(w)
    timed = bool(w.runs_kw) and all(
        isinstance(k.get("timeout"), (int, float)) and k["timeout"] > 0
        for k in w.runs_kw)
    check("Q9 a full page of finished runs (the next page unread): busy, "
          "unknown, nothing touched; every runs listing carries its own "
          "timeout",
          kind == "raise" and is_a(res, "SleeptimeBusy")
          and getattr(res, "unknown", False) is True and timed
          and w.worker_shared_labels() == before and not w.pending(),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else 'returned'} "
          f"unknown={getattr(res, 'unknown', None)} timed={timed}")

    # Q10 — review round 2 (Sol MEDIUM 2 / Grok MEDIUM 1): Q5 and Q8 in one
    # world. A run left 'running' from before Letta's last start is in the
    # plain listing; a run going NOW shows only with background=True. The
    # stale one must not stand in for the background look.
    def _stale_and_background(sub):
        w = _unfenced_worker(tmp, sub, runs=[_run(age_s=3600)], bg_runs=[_run()])
        w.letta_started = time.time() - 60
        return w

    w = _stale_and_background("q10")
    before = set(w.worker_shared_labels())
    kind, res = enable(w)
    asked_bg = any(k.get("background") is True for k in w.runs_kw)
    check("Q10 a stale foreground run plus a live background-only run: the "
          "background listing is still asked, Repair refuses busy, nothing "
          "touched, nothing created",
          kind == "raise" and is_a(res, "SleeptimeBusy") and asked_bg
          and w.worker_shared_labels() == before and w.creates == 0
          and not w.pending(),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else 'returned'} "
          f"asked_background={asked_bg} "
          f"shared_unchanged={w.worker_shared_labels() == before}")

    w = _stale_and_background("q10b")
    with seams(w):
        try:
            sm.disable_sleeptime(Client(w), MAIN, quiesce=True,
                                 letta_started_at=lambda: w.letta_started)
            kind, res = "ok", None
        except Exception as e:      # noqa: BLE001
            kind, res = "raise", e
    check("Q10b the same world at Disable: refused busy, the group and the "
          "worker untouched",
          kind == "raise" and is_a(res, "SleeptimeBusy") and w.group is not None
          and WORKER not in w.deleted_agents,
          f"kind={kind} exc={type(res).__name__ if res else '-'}")

    # Q10c — the background listing gets the same stale rule: a background
    # run from before Letta's last start cannot be running either.
    w = _unfenced_worker(tmp, "q10c", runs=[_run(age_s=3600)],
                         bg_runs=[_run(age_s=3600)])
    w.letta_started = time.time() - 60
    kind, res = enable(w)
    check("Q10c stale runs in BOTH listings do not block Repair (each is "
          "from before Letta last started); both listings were read",
          kind == "ok" and fenced(w)
          and any(k.get("background") is True for k in w.runs_kw),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else '-'}")

    # Q11 — review round 2 (Sol LOW 3): the wait is a bound on ELAPSED time,
    # not on sleeps. Sol's case: a background-only run, and every listing
    # slow. A controlled clock: each listing takes 9 s (or its own timeout,
    # then fails, when that is shorter); a sleep moves the clock.
    clock = {"t": 5000.0}

    def _slow_read(timeout):
        allowed = 9.0 if not isinstance(timeout, (int, float)) else float(timeout)
        clock["t"] += min(9.0, max(0.0, allowed))
        if allowed < 9.0:
            raise TimeoutError("simulated: the listing ran out of time")

    w = _unfenced_worker(tmp, "q11", runs=[], bg_runs=[_run()],
                         runs_read_hook=_slow_read)
    before = set(w.worker_shared_labels())
    limit = getattr(sm, "QUIET_WAIT_S", 20.0) + getattr(sm, "_RUNS_TIMEOUT_S", 10.0)
    with seams(w), \
            mock.patch.object(sm, "_now", lambda: clock["t"], create=True), \
            mock.patch.object(time, "sleep",
                              lambda s: clock.__setitem__("t", clock["t"] + s)):
        try:
            sm._worker_quiet(Client(w), WORKER, letta_started_at=lambda: None)
            kind, res = "ok", None
        except Exception as e:      # noqa: BLE001
            kind, res = "raise", e
    took = clock["t"] - 5000.0
    check("Q11 slow listings and a background-only run: the whole check ends "
          "within the wait plus one listing's time (elapsed, by a controlled "
          "clock) — busy, nothing touched",
          kind == "raise" and is_a(res, "SleeptimeBusy") and took <= limit
          and w.worker_shared_labels() == before,
          f"kind={kind} exc={type(res).__name__ if res else '-'} "
          f"elapsed={took:.0f}s limit={limit:.0f}s reads={w.runs_reads}")

    # Q11b — a listing that hangs is given up on by the wall clock (an
    # HTTP timeout bounds silence, not the whole answer). The fake hangs for
    # one real second at most, so the old code is bounded here too.
    import threading

    def _hang(timeout):
        threading.Event().wait(1.0)

    w = _unfenced_worker(tmp, "q11b", runs_read_hook=_hang)
    t0 = time.monotonic()
    with seams(w, patch_sleep=False), mock.patch.object(sm, "_RUNS_TIMEOUT_S", 0.2):
        try:
            sm._worker_quiet(Client(w), WORKER, letta_started_at=lambda: None)
            kind, res = "ok", None
        except Exception as e:      # noqa: BLE001
            kind, res = "raise", e
    real = time.monotonic() - t0
    check("Q11b a listing that hangs past its time is abandoned by the wall "
          "clock: busy, unknown, well before the hang ends",
          kind == "raise" and is_a(res, "SleeptimeBusy")
          and getattr(res, "unknown", False) is True and real < 0.7,
          f"kind={kind} unknown={getattr(res, 'unknown', None)} real={real:.2f}s")


def run_router_quiet(tmp: Path) -> None:
    def _busy(unknown):
        def _f(client, agent_id, profile, **kw):
            cls = getattr(sm, "SleeptimeBusy", None)
            if cls is None:
                raise sm.SleeptimeError("simulated busy")
            raise cls("simulated", unknown=unknown)
        return _f

    r, _ = _router_post(tmp / "rq1", "sleeptime/repair", {"snapshot_id": "snap-1"},
                        manifest_sleeptime={"profile": "inbox_only"},
                        enable=_busy(False))
    d = r.json()
    r2, _ = _router_post(tmp / "rq1b", "sleeptime/apply",
                         {"profile": "inbox_only", "snapshot_id": "snap-1"},
                         enable=_busy(True))
    d2 = r2.json()
    check("RQ1 a busy worker is a plain 409, nothing changed; runs that "
          "cannot be seen say so",
          r.status_code == 409 and d.get("applied") is False
          and "running right now" in (d.get("detail") or "")
          and "nothing was changed" in (d.get("detail") or "")
          and r2.status_code == 409
          and "did not show" in (d2.get("detail") or ""),
          f"repair={r.status_code} {d} apply={r2.status_code} {d2}")

    seen = {}

    def _off(client, agent_id, profile, **kw):
        seen["profile"] = profile
        seen["hold"] = kw.get("hold") is not None
        return {"enabled": False, "frequency": None, "sleeptime_attached_labels": []}
    r, _ = _router_post(tmp / "rq2", "sleeptime/disable", {"snapshot_id": "snap-1"},
                        enable=_off)
    check("RQ2 Disable always takes the recorded off path (its record is "
          "written before anything is torn down; the off path waits for, or "
          "refuses on, a worker run — T4)",
          r.status_code == 200 and seen.get("profile") == "off"
          and seen.get("hold") is True,
          f"status={r.status_code} seen={seen}")


# ── teardown: a worker the record saw is proven gone only by id ──────────────
def run_teardown(tmp: Path) -> None:
    """Review (Sol MEDIUM 3): a teardown that deletes the group and then
    fails, or dies, must not forget the worker. The record carries what it
    is tearing down, written before the first change; a later pass finishes
    from it and clears the pause only when that worker reads back gone."""
    # T1 — the worker delete fails; Disable is pressed again.
    w = _fenced_world(tmp, "t1")
    w.agent_delete_fails = True
    k1, r1 = enable(w, profile="off")
    pend1 = len(w.pending())
    k2, r2 = enable(w, profile="off")
    pend2, alive2 = len(w.pending()), WORKER not in w.deleted_agents
    w.agent_delete_fails = False
    k3, r3 = enable(w, profile="off")
    check("T1 the worker delete fails: Disable is not 'off' and the being stays "
          "paused; pressed again it is still not 'off' (the worker survives); "
          "once the delete works it is verified gone and the pause clears",
          k1 == "raise" and pend1 >= 1 and k2 == "raise" and pend2 >= 1
          and alive2 and k3 == "ok" and WORKER in w.deleted_agents
          and not w.pending(),
          f"first={k1}:{type(r1).__name__ if k1 == 'raise' else 'off'} pending={pend1} "
          f"second={k2}:{type(r2).__name__ if k2 == 'raise' else 'off'} "
          f"pending={pend2} worker_alive={alive2} third={k3} "
          f"pending={len(w.pending())}")

    # T2 — the process dies right after the group delete.
    w = _fenced_world(tmp, "t2")
    w.agent_delete_crash = True
    crashed = False
    with seams(w):
        try:
            sm.enable_sleeptime(Client(w), MAIN, "off", hold=hold_for(w))
        except Crash:
            crashed = True
        except Exception:           # noqa: BLE001
            pass
    pend_crash = len(w.pending())
    at_delete = w.kinds_at_group_delete
    w.agent_delete_crash = False
    k, r = enable(w, profile="off")         # a new process: Disable or start
    check("T2 the process dies right after the group delete: the record was "
          "written before it; the next pass finds the worker from the record, "
          "deletes it and its own block, verifies both gone, then clears",
          crashed and at_delete == ["sleeptime"] and pend_crash >= 1
          and k == "ok" and WORKER in w.deleted_agents
          and "blk-worker-persona" not in w.blocks and not w.pending(),
          f"crashed={crashed} at_group_delete={at_delete} pending={pend_crash} "
          f"next={k}:{type(r).__name__ if k == 'raise' else 'off'} "
          f"worker_gone={WORKER in w.deleted_agents} "
          f"pending={len(w.pending())}")

    # T3 — a worker the record saw, whose group vanished, is not "none".
    store, _ = new_store(tmp, "t3")
    w = World(store, worker_exists=False)
    w.freq_ok, w.group_delete_status = False, 500
    k0, r0 = enable(w)                      # fails after the worker exists
    held = len(w.pending())
    w.group = None                          # the group goes; the worker stays
    w.freq_ok, w.group_delete_status = True, 204
    out = "-"
    with seams(w):
        try:
            out = sm.reconcile_pending(Client(w), BEING, MAIN, profile="inbox_only",
                                       lease=FakeLease(), store=w.store,
                                       letta_started_at=lambda: None)
        except Exception as e:      # noqa: BLE001
            out = f"raised {type(e).__name__}"
    check("T3 the group vanished but the worker the record saw is still there: "
          "an empty group listing does not clear the pause; the worker is "
          "removed by id and verified gone first",
          k0 == "raise" and held == 1 and WORKER in w.deleted_agents
          and out == "settled" and not w.pending() and w.creates == 1,
          f"first={k0}:{type(r0).__name__ if k0 == 'raise' else '-'} held={held} "
          f"out={out} worker_gone={WORKER in w.deleted_agents} "
          f"pending={len(w.pending())}")

    # T5 — the record keeps ids only: anything else is refused by the store.
    store, _ = new_store(tmp, "t5")
    refused = []
    for bad in ({"phase": "fence", "profile": "inbox_only", "worker": WORKER,
                 "private_blocks": ["a block value with spaces"]},
                {"phase": "fence", "profile": "inbox_only",
                 "worker": "x" * 200, "private_blocks": []},
                {"phase": "fence", "profile": "inbox_only", "worker": WORKER,
                 "private_blocks": [], "value": "text"}):
        try:
            store.begin_mutation(BEING, kind="sleeptime", fields=bad)
            refused.append(False)
        except ValueError:
            refused.append(True)
    check("T5 a Sleeptime record keeps the phase, the profile and ids only: "
          "a value, an over-long id or an extra field is refused",
          refused == [True, True, True] and not store.unresolved(BEING),
          f"refused={refused}")

    # T4 — a worker run in flight still refuses the durable Disable.
    w = _fenced_world(tmp, "t4")
    w.runs = [_run()]
    k, r = enable(w, profile="off")
    check("T4 Disable through the recorded path still waits for, or refuses "
          "on, a worker run: busy, the group and worker untouched",
          k == "raise" and is_a(r, "SleeptimeBusy") and w.group is not None
          and WORKER not in w.deleted_agents,
          f"kind={k} exc={type(r).__name__ if k == 'raise' else '-'}")


def run_reconcile_wiring(tmp: Path) -> None:
    """The generic turn reconciler never settles a sleeptime record (a Letta
    restart proves only that its create is no longer in flight); the Lounge
    and Finish checking point to Repair; the server's start pass drives it."""
    import turn_reconcile

    store, _ = new_store(tmp, "h10")
    w = World(store, lose_answer="unknown", create_lands=False)
    enable(w)
    rec = turn_reconcile.Reconciler(
        store=store, letta=SimpleNamespace(), resolve_agent_id=lambda n: MAIN,
        lease=FakeLease(), letta_started_at=lambda: time.time() + 60)
    report = rec.reconcile_being(BEING)
    notice = turn_reconcile.mutation_notice(store, BEING) or {}
    fin = turn_reconcile.finish_checking(
        BEING, store=store, letta=SimpleNamespace(), resolve_agent_id=lambda n: MAIN,
        lease=FakeLease(), letta_started_at=lambda: time.time() + 60)
    check("H10 the generic reconciler and Finish checking leave the record "
          "alone even after a Letta restart; the Lounge says Repair, no button",
          len(w.pending()) == 1 and not report.pending
          and "Repair" in (notice.get("message") or "") and notice.get("action") is None
          and fin.result != "settled" and "Repair" in fin.message,
          f"pending={len(w.pending())} report_pending={report.pending} "
          f"notice={notice} finish={fin.result}")

    # H11 — the server's start pass (the lifespan schedules it).
    import being_config
    import server
    store, _ = new_store(tmp, "h11")
    w = World(store, lose_answer="unknown", create_lands=False)
    enable(w)
    w.make_worker()
    lease = FakeLease()
    with seams(w), \
            mock.patch.object(server, "_turn_store", lambda: store), \
            mock.patch.object(server, "client", Client(w)), \
            mock.patch.object(server.oc, "turn_lease", lease), \
            mock.patch.object(being_config, "agent_id_for", lambda n: MAIN), \
            mock.patch.object(being_config, "sleeptime_profile", lambda n: "inbox_only"), \
            mock.patch.object(being_config, "sleeptime_focus", lambda n: None), \
            mock.patch.object(being_config, "sleeptime_frequency", lambda n: None):
        try:
            getattr(server, "_sleeptime_reconcile_pass")()
            ran = True
        except Exception as e:      # noqa: BLE001
            ran = f"{type(e).__name__}"
    src = (REPO / "server.py").read_text(encoding="utf-8")
    life = src[src.find("async def lifespan("):src.find("yield", src.find("async def lifespan("))]
    check("H11 server start: the start pass finds the being, fences the worker "
          "a lost create made, and settles the record; the lifespan runs it",
          ran is True and fenced(w) and not w.pending() and w.creates == 1
          and "_sleeptime_reconcile_at_start()" in life,
          f"ran={ran} shared={sorted(w.worker_shared_labels())} "
          f"pending={len(w.pending())}")


# ── the router: the answer, and Repair with a record pending ─────────────────
def _router_post(tmp: Path, path: str, body: dict, *, manifest_sleeptime=None,
                 enable=None, client=None, get=False):
    import yaml
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import being_config
    import manage_router

    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)
    manifest = {"schema_version": 1, "status": "active", "agent_id": MAIN,
                "name": BEING}
    if manifest_sleeptime:
        manifest["sleeptime"] = manifest_sleeptime
    (beings_root / f"{BEING}.yaml").write_text(yaml.safe_dump(manifest),
                                               encoding="utf-8")
    lease_calls = []

    class _Lease:
        LeaseBusy = turn_lease.LeaseBusy

        def lease_busy(self, name):
            return False

        @contextlib.contextmanager
        def turn_lease(self, name, holder, *, blocking=False, **kw):
            lease_calls.append(dict(kw))
            yield

    client = client or SimpleNamespace(agents=SimpleNamespace(
        retrieve=lambda agent_id=None: SimpleNamespace(
            system="S", llm_config=None, embedding_config=None,
            enable_sleeptime=False)))
    patches = [mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
               mock.patch.object(manage_router, "_snapshot_gate",
                                 lambda *a, **k: ("snap-1", None)),
               mock.patch.object(manage_router, "_persist_sleeptime_profile",
                                 lambda *a, **k: True)]
    if enable is not None:
        patches.append(mock.patch.object(sm, "enable_sleeptime", enable))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        router = manage_router.create_manage_router(
            client=client, lease=_Lease(), beings_root=beings_root,
            probes_root=tmp / "probes", backups_root=tmp / "backups")
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        url = f"/api/manage/agents/{BEING}/{path}"
        r = TestClient(app).get(url) if get else TestClient(app).post(url, json=body)
    return r, lease_calls


def run_router(tmp: Path) -> None:
    store = turn_store.TurnStore(turn_lease.turn_store_path())

    def _pending_raise(client, agent_id, profile, **kw):
        raise getattr(sm, "SleeptimeSetupPending", sm.SleeptimeError)(
            "simulated unknown setup")

    r, _ = _router_post(tmp / "rh1", "sleeptime/apply",
                        {"profile": "inbox_only", "snapshot_id": "snap-1"},
                        enable=_pending_raise)
    d = r.json()
    detail = d.get("detail") or ""
    check("RH1 apply whose setup is unknown: 500, applied unknown, the being "
          "is paused, the one way on is Repair (never 'apply only if none')",
          r.status_code == 500 and d.get("applied") is None
          and d.get("outcome") == "unknown" and "Repair" in detail
          and "paused" in detail and "apply only if" not in detail
          and len(detail) <= 200,
          f"status={r.status_code} body={d}")

    src = (REPO / "scripts" / "manage_router.py").read_text(encoding="utf-8")
    check("RH1b the old sentence that forbade the fencing re-apply is gone",
          "apply only if no worker is shown" not in src and
          "no worker is shown" not in src, "")

    # B4a — inbox create fails before any worker write: the record is settled,
    # so the being is not paused. The paused sentence would be false.
    import httpx
    from letta_client import APIConnectionError
    b4a_store, b4a_path = new_store(tmp, "b4a")
    w = World(b4a_store)
    w.attached[MAIN] = [b for b in w.attached[MAIN] if b.label != "memory_inbox"]
    c = Client(w)

    def _inbox_create(*_a, **_k):
        err = APIConnectionError(request=httpx.Request(
            "POST", "http://letta.hermetic/v1/blocks"))
        err._hearth_write_outcome_unknown = True
        raise err

    c.blocks.create = _inbox_create
    with seams(w, patch_sleep=False), \
            mock.patch.object(turn_lease, "turn_store_path", lambda: b4a_path):
        r, _ = _router_post(tmp / "b4a", "sleeptime/apply",
                            {"profile": "inbox_only", "snapshot_id": "snap-1",
                             "ack_local_worker": True},
                            client=c)
    d = r.json()
    detail = d.get("detail") or ""
    pending = [row for row in b4a_store.unresolved(BEING)
               if row.mutation_kind == "sleeptime"]
    check("B4a an inbox create that fails before any worker write says the "
          "being is not paused and no worker was made, and leaves no hold",
          r.status_code == 500 and d.get("applied") is False
          and "not paused" in detail and "No worker was made" in detail
          and "nothing was changed" not in detail
          and "paused until" not in detail and pending == [],
          f"status={r.status_code} body={d} pending={len(pending)}")

    seen = {}
    try:
        store.begin_mutation(BEING, kind="sleeptime", fields={
            "phase": "create", "profile": "inbox_only", "worker": None,
            "private_blocks": []})
        seeded = True
    except Exception as e:      # noqa: BLE001
        seeded = f"{type(e).__name__}"

    def _settle(client, agent_id, profile, **kw):
        seen["profile"] = profile
        seen["hold"] = kw.get("hold") is not None
        h = kw.get("hold")
        if h is not None:
            h.settle(applied=False)
        return {"enabled": False, "frequency": None, "sleeptime_attached_labels": []}

    r, lease_calls = _router_post(tmp / "rh2", "sleeptime/repair",
                                  {"snapshot_id": "snap-1"}, enable=_settle)
    check("RH2 Repair with a record pending runs even when the manifest says "
          "off: past the pause (allow_unresolved), with the record handed in",
          seeded is True and r.status_code == 200 and seen.get("profile") == "off"
          and seen.get("hold") is True
          and lease_calls and lease_calls[0].get("allow_unresolved") is True
          and not [x for x in store.unresolved(BEING) if x.mutation_kind],
          f"seeded={seeded} status={r.status_code} seen={seen} lease={lease_calls}")


def run_router_r05(tmp: Path) -> None:
    def _raiser(name):
        def _f(client, agent_id, profile, **kw):
            raise getattr(sm, name, sm.SleeptimeError)("simulated")
        return _f

    r, _ = _router_post(tmp / "rf1", "sleeptime/apply",
                        {"profile": "inbox_only", "snapshot_id": "snap-1"},
                        enable=_raiser("SleeptimeTornDown"))
    d = r.json()
    check("RF1 a failure ended in a verified teardown: the answer says it is "
          "switched off, in plain words",
          r.status_code == 500 and d.get("applied") is False
          and d.get("safe_state") == "off"
          and "switched off" in (d.get("detail") or "")
          and "re-run" not in (d.get("detail") or ""),
          f"status={r.status_code} body={d}")

    r, _ = _router_post(tmp / "rf2", "sleeptime/apply",
                        {"profile": "inbox_only", "snapshot_id": "snap-1"},
                        enable=_raiser("SleeptimeUnsafe"))
    d = r.json()
    check("RF2 neither fenced nor off could be verified: the answer says the "
          "being is paused and to press Repair",
          r.status_code == 500 and d.get("safe_state") == "unknown"
          and "paused" in (d.get("detail") or "")
          and "Repair" in (d.get("detail") or ""),
          f"status={r.status_code} body={d}")

    def _ok(client, agent_id, profile, **kw):
        return {"enabled": True, "frequency": 15, "view_verified": True,
                "view_refreshed": True,
                "sleeptime_attached_labels": ["memory_inbox", "memory_persona"]}
    r, _ = _router_post(tmp / "rf3", "sleeptime/apply",
                        {"profile": "inbox_only", "snapshot_id": "snap-1"},
                        enable=_ok)
    d = r.json()
    check("RF3 success says fenced, with the worker's stored view checked",
          r.status_code == 200 and d.get("safe_state") == "fenced"
          and d.get("view_verified") is True,
          f"status={r.status_code} body={d}")


ADD = {"confirm_name": BEING, "confirm_phrase": f"ADD BLOCK {BEING}",
       "label": "note", "value": "a bland note for the unit",
       "description": "d", "limit": 5000}


def _worker_reads(w: World, label: str) -> bool:
    return f"<{label}>" in w.views.get(WORKER, "")


def _fenced_world(tmp: Path, sub: str) -> World:
    store, _ = new_store(tmp, sub)
    w = World(store)
    kind, _res = enable(w)                  # a healthy, fenced worker first
    assert kind == "ok" and fenced(w), "setup: enable did not fence"
    return w


def _add_block(w: World, tmp: Path, sub: str, manifest_sleeptime):
    with seams(w, patch_sleep=False), \
            mock.patch.object(turn_lease, "turn_store_path", lambda: w.store.path):
        r, _ = _router_post(tmp / sub, "blocks/create/apply", ADD,
                            manifest_sleeptime=manifest_sleeptime,
                            client=Client(w))
    return r, (r.json() if r.headers.get("content-type", "").startswith(
        "application/json") else {})


def _preflight(w: World, tmp: Path, sub: str, on: dict):
    """A Session's preflight (B5: the first temporal anchor) over the fake
    world. Returns (exit code or None, stderr text, anchors made)."""
    import run_session
    import being_config
    import orchestra_common
    (tmp / sub).mkdir(parents=True, exist_ok=True)
    c = Client(w)
    anchors = {}

    def _retrieve(label, agent_id=None):
        if label in anchors:
            return anchors[label]
        e = RuntimeError("no block")
        e.status_code = 404
        raise e

    def _create(label=None, value="", description="", read_only=None, **kw):
        blk = w._blk(f"blk-new-{label}", label)
        blk.value, blk.read_only = value, bool(read_only)
        anchors[label] = blk
        return blk
    c.agents.blocks.retrieve = _retrieve
    c.blocks.create = _create

    @contextlib.contextmanager
    def _lease(being, holder, blocking=True, timeout_s=None, **kw):
        yield
    patches = [
        mock.patch.object(being_config, "load", lambda b: {
            "schema_version": 1, "status": "active", "sleeptime": on}),
        mock.patch.object(being_config, "agent_id_for", lambda b: MAIN),
        mock.patch.object(being_config, "capability",
                          lambda b, cap, default=False: True),
        mock.patch.object(being_config, "redact", lambda x: "REDACTED"),
        mock.patch.object(run_session, "session_control_path",
                          lambda b: tmp / sub / f"{b}.json"),
        mock.patch.object(run_session, "two_step_model_swap",
                          lambda *a, **k: {"before": "m0", "after": "ollama/m",
                                           "mrt_preserved": True}),
        mock.patch.object(run_session, "local_model_hold", lambda *a, **k: None),
        mock.patch.object(orchestra_common, "turn_lease", _lease),
        mock.patch.object(turn_lease, "turn_store_path", lambda: w.store.path),
    ]
    err = io.StringIO()
    exited = None
    with contextlib.ExitStack() as st:
        for p in patches:
            st.enter_context(p)
        st.enter_context(seams(w, patch_sleep=False))
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            try:
                run_session.preflight(c, BEING, [{"model": "ollama/m", "turns": 2}],
                                      "hi", False)
            except SystemExit as e:
                exited = e.code
            except Exception as e:      # noqa: BLE001 — reported, not raised
                exited = f"raised {type(e).__name__}"
    return exited, err.getvalue(), anchors


def run_block_add(tmp: Path) -> None:
    """Item 2a: a block added to the being lands on its worker too (Letta);
    the WBC Add block route and a Session's first anchor re-fence it."""
    on = {"profile": "inbox_only"}

    w = _fenced_world(tmp, "w1")
    r, d = _add_block(w, tmp, "w1", on)
    check("W1 WBC Add block with Sleeptime on: Letta put the block on the "
          "worker too; the route re-fences it — the worker neither holds nor "
          "reads it, the stored view checked, the answer says fenced",
          r.status_code == 200 and d.get("applied") is True
          and "note" in w.propagated and fenced(w)
          and not _worker_reads(w, "note") and d.get("sleeptime") == "fenced"
          and not w.pending() and "note" in {b.label for b in w.attached[MAIN]},
          f"status={r.status_code} sleeptime={d.get('sleeptime')} "
          f"propagated={w.propagated} shared={sorted(w.worker_shared_labels())}")

    w = _fenced_world(tmp, "w2")
    w.runs = [_run()]
    r, d = _add_block(w, tmp, "w2", on)
    check("W2 WBC Add block while a worker run is in flight: a plain 409, "
          "nothing created or attached",
          r.status_code == 409 and "running right now" in (d.get("detail") or "")
          and "blk-new-note" not in w.blocks
          and "note" not in {b.label for b in w.attached[MAIN]},
          f"status={r.status_code} body={d}")

    w = _fenced_world(tmp, "w3")
    w.freq_ok = False                       # the re-fence cannot converge
    r, d = _add_block(w, tmp, "w3", on)
    check("W3 the re-fence after Add block fails: the block is kept, Sleeptime "
          "is switched off (checked), and the answer says so",
          r.status_code == 200 and d.get("applied") is True
          and d.get("sleeptime") == "switched_off"
          and "switched off" in (d.get("warning") or "") and safe_off(w)
          and not w.pending(),
          f"status={r.status_code} sleeptime={d.get('sleeptime')} "
          f"warning={d.get('warning')}")

    store, _ = new_store(tmp, "w4")
    w = World(store)
    r, d = _add_block(w, tmp, "w4", None)
    check("W4 a being with Sleeptime off (the default) and no worker: one "
          "group read shows none, no sleeptime key — Add block unchanged",
          r.status_code == 200 and w.group_reads == 1 and "sleeptime" not in d
          and not w.pending(),
          f"status={r.status_code} reads={w.group_reads} keys={sorted(d)}")

    # W6/W7 — the manifest says off (its write failed after a good enable),
    # the worker is live; the being's own flag is no proof either way.
    for case, mode in (("W6", "raise"), ("W7", False), ("W7b", None)):
        w = _fenced_world(tmp, case.lower())
        w.flag_mode, w.group_reads = mode, 0
        r, d = _add_block(w, tmp, case.lower(), None)
        held_note = "note" in w.worker_shared_labels()
        check(f"{case} manifest off, a live worker, the being's flag read as "
              f"{'a failed read' if mode == 'raise' else repr(mode)}: the worker "
              "is still looked up, and after the add it holds no new block "
              "(re-fenced, or torn down to match the manifest)",
              r.status_code == 200 and w.group_reads >= 1 and not held_note
              and d.get("sleeptime") in ("fenced", "off") and not w.pending(),
              f"status={r.status_code} sleeptime={d.get('sleeptime')} "
              f"reads={w.group_reads} worker_holds_note={held_note} "
              f"pending={len(w.pending())}")

    w = _fenced_world(tmp, "w5")
    w.group_read_fails = True
    r, d = _add_block(w, tmp, "w5", on)
    check("W5 Sleeptime on but its worker cannot be looked up: refused, "
          "nothing created",
          r.status_code == 422 and "nothing was changed" in (d.get("detail") or "")
          and "blk-new-note" not in w.blocks,
          f"status={r.status_code} body={d}")

    w = _fenced_world(tmp, "s1")
    code, err, anchors = _preflight(w, tmp, "s1", on)
    check("S1 a Session's first temporal anchor with Sleeptime on: Letta put "
          "it on the worker too; preflight re-fences it (the worker neither "
          "holds nor reads it)",
          code is None and "temporal_anchor" in anchors
          and "temporal_anchor" in w.propagated and fenced(w)
          and not _worker_reads(w, "temporal_anchor") and not w.pending(),
          f"exit={code} err={err.strip()[:160]} propagated={w.propagated} "
          f"shared={sorted(w.worker_shared_labels())}")

    w = _fenced_world(tmp, "s2")
    w.runs = [_run()]
    code, err, anchors = _preflight(w, tmp, "s2", on)
    check("S2 the first anchor while a worker run is in flight: the Session "
          "stops before adding it, and says why",
          code == 1 and "temporal_anchor" not in anchors
          and "running" in err,
          f"exit={code} err={err.strip()[:160]}")

    # S3 — Sol HIGH 1 on the Session path: the anchor's attach lands, then
    # its answer fails. The worker holds the anchor; preflight re-fences it.
    w = _fenced_world(tmp, "s3")
    w.attach_lands_then_raises = True
    code, err, anchors = _preflight(w, tmp, "s3", on)
    check("S3 the first anchor's attach lands and then fails: the Session "
          "stops, and the worker was re-fenced first (it neither holds nor "
          "reads the anchor; nothing left pending)",
          code == 1 and "could not be attached" in err
          and "temporal_anchor" in w.propagated
          and "temporal_anchor" not in w.worker_shared_labels()
          and not _worker_reads(w, "temporal_anchor") and not w.pending(),
          f"exit={code} err={err.strip()[:160]} "
          f"shared={sorted(w.worker_shared_labels())} pending={len(w.pending())}")


def run_block_add_hold(tmp: Path) -> None:
    """Sol HIGH 1 / Grok MEDIUM 3: an attach hands the worker the block, so
    the durable record is written BEFORE it, under the lock and lease."""
    on = {"profile": "inbox_only"}

    # BA1 — the crash gap: guard, attach, then the process dies before the
    # re-fence. The record must already be there, naming the worker.
    w = _fenced_world(tmp, "ba1")
    c = Client(w)
    with seams(w), mock.patch.object(
            sm, "_manifest_sleeptime", lambda b: ("inbox_only", None, None)), \
            mock.patch.object(turn_lease, "turn_store_path", lambda: w.store.path):
        spec = sm.block_add_guard(c, BEING, MAIN)   # the production call
        blk = w._blk("blk-new-note", "note")    # the block create (fake world)
        c.agents.blocks.attach(blk.id, agent_id=MAIN)
    rows = w.pending()
    names_worker = WORKER in hold_for(w).inventory(rows)
    held_before = "note" in w.worker_shared_labels()
    with seams(w):
        out = sm.reconcile_pending(c, BEING, MAIN, profile="inbox_only",
                                   lease=FakeLease(), store=w.store,
                                   letta_started_at=lambda: None)
    check("BA1 the guard writes the being's record BEFORE the attach: a crash "
          "right after the attach leaves it pending (naming the worker), and "
          "the start pass then re-fences the worker",
          spec is not None and len(rows) == 1 and names_worker and held_before
          and out == "settled" and fenced(w)
          and "note" not in w.worker_shared_labels() and not w.pending(),
          f"pending_after_attach={len(rows)} names_worker={names_worker} "
          f"reconcile={out} shared={sorted(w.worker_shared_labels())}")

    # BA2 — WBC: the attach lands, its answer fails, the rollback delete
    # fails too. Never "rolled back"; the worker is re-fenced first.
    w = _fenced_world(tmp, "ba2")
    w.attach_lands_then_raises = w.block_delete_fails = True
    r, d = _add_block(w, tmp, "ba2", on)
    check("BA2 WBC attach lands then fails and the block cannot be removed: "
          "the answer says it could not tell (never 'rolled back'), and the "
          "worker was re-fenced (holds no new block, nothing pending)",
          r.status_code == 500 and d.get("applied") is None
          and d.get("outcome") == "unknown"
          and "rolled back" not in (d.get("detail") or "")
          and d.get("sleeptime") == "fenced"
          and "note" not in w.worker_shared_labels() and not w.pending(),
          f"status={r.status_code} detail={d.get('detail')} "
          f"sleeptime={d.get('sleeptime')} "
          f"shared={sorted(w.worker_shared_labels())} pending={len(w.pending())}")

    # BA3 — the record cannot be written: refused, nothing created.
    w = _fenced_world(tmp, "ba3")

    def _refuse(self, *a, **k):
        raise RuntimeError("simulated turn store failure")
    with mock.patch.object(turn_store.TurnStore, "begin_mutation", _refuse):
        r, d = _add_block(w, tmp, "ba3", on)
    check("BA3 the being's record cannot be written before the add: refused "
          "with nothing changed (no block created)",
          r.status_code == 422 and "nothing was changed" in (d.get("detail") or "")
          and "blk-new-note" not in w.blocks,
          f"status={r.status_code} body={d}")

    # BA4 — no attach is sent (the block create fails): the record is
    # cleared again, the being is not left paused.
    w = _fenced_world(tmp, "ba4")
    c = Client(w)

    def _create_fails(*a, **k):
        raise RuntimeError("simulated create refusal")
    c.blocks.create = _create_fails
    with seams(w, patch_sleep=False), \
            mock.patch.object(turn_lease, "turn_store_path", lambda: w.store.path):
        r, _ = _router_post(tmp / "ba4", "blocks/create/apply", ADD,
                            manifest_sleeptime=on, client=c)
    d = r.json()
    check("BA4 the block create fails (no attach sent): the record the guard "
          "wrote is cleared, nothing pending, the answer unchanged",
          r.status_code == 500 and d.get("applied") is False
          and "sleeptime" not in d and not w.pending(),
          f"status={r.status_code} body={d} pending={len(w.pending())}")


# ── an attach that lands AFTER recovery (review round 2, Sol HIGH 1) ─────────
def refused(w: World) -> bool:
    """Would every channel's turn lease refuse this being now? (The one seam
    every surface shares: an unresolved record in the turn store.)"""
    with mock.patch.object(turn_lease, "turn_store_path", lambda: w.store.path):
        return turn_lease.unresolved_turns(BEING) > 0


def _send_attach(c, block_id, spec):
    """The attach step as the two callers send it (before this fix: the
    plain SDK attach)."""
    held = getattr(sm, "attach_block_held", None)
    if held is not None:
        return held(c, MAIN, block_id, spec)
    return c.agents.blocks.attach(block_id, agent_id=MAIN)


def _repair(w: World, c, profile="inbox_only"):
    with seams(w):
        try:
            return "ok", sm.enable_sleeptime(c, MAIN, profile, hold=hold_for(w),
                                             ack_local_worker=True)
        except Exception as e:      # noqa: BLE001
            return "raise", e


def _status_error(code: int):
    """What the one-shot SDK client raises for an HTTP answer of `code`."""
    import httpx as real_httpx
    import letta_client
    cls = letta_client.ConflictError if code == 409 else letta_client.InternalServerError
    e = cls("simulated", body=None, response=real_httpx.Response(
        code, request=real_httpx.Request("POST", "http://fake.invalid/")))
    e._hearth_write_outcome_unknown = True      # it was handed to Letta
    return e


def _guard_then_attach(w: World, c, *, before_refence=None):
    """block_add_guard, the block create (fake world), the attach, and —
    unless the process 'died' — the re-fence the callers run next."""
    out, died = None, False
    with seams(w), mock.patch.object(
            sm, "_manifest_sleeptime", lambda b: ("inbox_only", None, None)), \
            mock.patch.object(turn_lease, "turn_store_path", lambda: w.store.path):
        spec = sm.block_add_guard(c, BEING, MAIN)
        blk = w._blk("blk-new-note", "note")
        try:
            _send_attach(c, blk.id, spec)
        except Crash:
            died = True
        except Exception:           # noqa: BLE001 — the callers go on to re-fence
            pass
        if not died:
            if before_refence is not None:
                before_refence()
            out = sm.refence_after_block_add(c, BEING, MAIN, spec)
    return out, died


def run_late_attach(tmp: Path) -> None:
    """Sol's reproduction: Letta accepts the attach, no answer comes, the
    callers recover at once (the worker still looks fenced), and only then
    does Letta put the block on the being and on its worker. The record
    must outlive that gap, in every caller and across a restart, and every
    channel must stay refused throughout it."""
    on = {"profile": "inbox_only"}
    Pending = getattr(sm, "SleeptimeSetupPending", sm.SleeptimeError)

    # LA1 — the engine path both callers take.
    w = _fenced_world(tmp, "la1")
    w.attach_mode = "late"
    c = Client(w)
    out, _ = _guard_then_attach(w, c)
    at_answer = (len(w.pending()), refused(w))
    k_gap, r_gap = _repair(w, c)             # Repair pressed during the gap
    in_gap = (len(w.pending()), refused(w), fenced(w))
    w.land_late()                            # Letta finishes the attach
    after_commit = (len(w.pending()), refused(w), "note" in w.worker_shared_labels())
    k_fix, r_fix = _repair(w, c)
    check("LA1 an unanswered attach that lands after recovery: the answer "
          "says it may still be landing, the record stays through a Repair "
          "in the gap and through the late landing (every channel refused), "
          "and the Repair after it re-fences, reads back and settles",
          out == "landing" and at_answer[0] >= 1 and at_answer[1]
          and k_gap == "raise" and isinstance(r_gap, Pending)
          and getattr(r_gap, "block_add", False)
          and in_gap[0] >= 1 and in_gap[1] and in_gap[2]
          and after_commit[0] >= 1 and after_commit[1] and after_commit[2]
          and k_fix == "ok" and fenced(w) and not _worker_reads(w, "note")
          and r_fix.get("view_verified") is True and not w.pending()
          and not refused(w),
          f"outcome={out} pending_at_answer={at_answer[0]} "
          f"repair_in_gap={k_gap}:{type(r_gap).__name__ if k_gap == 'raise' else 'ok'} "
          f"pending_after_commit={after_commit[0]} "
          f"worker_holds_note={after_commit[2]} final={k_fix} "
          f"pending_end={len(w.pending())}")

    # LA1c — review round 3 (Grok MEDIUM 1): the attach IS answered, but
    # Letta's hand-off of the block to the worker comes after the answer.
    # An answer is neither proof: the record must stay until the block is
    # seen on the worker.
    w = _fenced_world(tmp, "la1c")
    w.attach_mode = "answered_lag"
    c = Client(w)
    out, _ = _guard_then_attach(w, c)
    at_fence = (len(w.pending()), refused(w), "note" in w.worker_shared_labels())
    w.land_late()
    after_land = (len(w.pending()), refused(w), "note" in w.worker_shared_labels())
    k_fix, r_fix = _repair(w, c)
    check("LA1c an ANSWERED attach whose hand-off to the worker lags: the "
          "answer alone does not close the record — 'landing', every channel "
          "refused until the block is seen on the worker; then Repair "
          "re-fences, reads back and settles",
          out == "landing" and at_fence[0] >= 1 and at_fence[1] and not at_fence[2]
          and after_land[0] >= 1 and after_land[1] and after_land[2]
          and k_fix == "ok" and fenced(w) and not _worker_reads(w, "note")
          and not w.pending() and not refused(w),
          f"outcome={out} pending_at_fence={at_fence[0]} refused={at_fence[1]} "
          f"after_late_land=(pending={after_land[0]}, worker_holds={after_land[2]}) "
          f"final={k_fix} pending_end={len(w.pending())}")

    # LA1d — review round 3 (Sol MEDIUM 1): the attach record is written,
    # then retiring the old fence record fails once (the store recovers at
    # once). The attach must still be sent and its outcome handled; ordinary
    # recovery must finish with no restart of the Hearth.
    import sqlite3
    w = _fenced_world(tmp, "la1d")
    c = Client(w)
    real_settle = turn_store.TurnStore.settle_mutation
    fails = {"left": 1}

    def _settle_fails_once(self, *a, **k):
        if fails["left"]:
            fails["left"] -= 1
            raise sqlite3.OperationalError("simulated: database is locked")
        return real_settle(self, *a, **k)

    with seams(w), mock.patch.object(
            sm, "_manifest_sleeptime", lambda b: ("inbox_only", None, None)), \
            mock.patch.object(turn_lease, "turn_store_path", lambda: w.store.path):
        spec = sm.block_add_guard(c, BEING, MAIN)
        blk = w._blk("blk-new-note", "note")
        with mock.patch.object(turn_store.TurnStore, "settle_mutation",
                               _settle_fails_once):
            try:
                _send_attach(c, blk.id, spec)
                pre_send = "sent"
            except Exception as e:      # noqa: BLE001
                pre_send = type(e).__name__
        out = sm.refence_after_block_add(c, BEING, MAIN, spec)
    if w.main_attaches == 0:
        w.blocks.pop("blk-new-note", None)   # the caller's rollback
    w.letta_started = time.time() + 5        # even a restart of Letta ...
    k1, _r1 = _repair(w, c)
    k2, _r2 = _repair(w, c)                  # ... and Repair pressed twice
    stamps = [r.mutation_abandoned_at is not None for r in w.pending()]
    check("LA1d one store failure while retiring the old record, after the "
          "attach record is written: the attach is still sent once and "
          "handled, and recovery finishes without a Hearth restart (no "
          "never-sent attach record left behind)",
          pre_send == "sent" and w.main_attaches == 1 and fails["left"] == 0
          and out == "fenced" and k1 == "ok" and k2 == "ok"
          and not w.pending() and not refused(w) and fenced(w),
          f"attach={pre_send} sends={w.main_attaches} outcome={out} "
          f"repair={k1},{k2} pending={len(w.pending())} "
          f"unstamped_left={stamps.count(False)}")

    # LA1e — review round 3 (Sol LOW 2): the guard saw the worker, the attach
    # was refused by Letta (over), and the re-fence's one group listing comes
    # back empty. That is not a request to switch Sleeptime off.
    w = _fenced_world(tmp, "la1e")
    w.attach_mode = _status_error(409)
    c = Client(w)
    out, _ = _guard_then_attach(
        w, c, before_refence=lambda: setattr(w, "group_visible", False))
    check("LA1e the re-fence after a block add finds no group listed although "
          "the guard had just seen the worker: nothing is deleted and nothing "
          "is called 'off' — the being is paused for Repair",
          out == "paused" and WORKER not in w.deleted_agents
          and len(w.pending()) >= 1 and refused(w),
          f"outcome={out} worker_deleted={WORKER in w.deleted_agents} "
          f"pending={len(w.pending())}")

    # LA1b — it never lands; only Letta's restart after the send ended
    # proves it cannot. A fence that looks right is not that proof.
    w = _fenced_world(tmp, "la1b")
    w.attach_mode = "late"
    c = Client(w)
    out, _ = _guard_then_attach(w, c)
    w.letta_started = time.time() - 60       # Letta started BEFORE the send
    k_old, r_old = _repair(w, c)
    kept = len(w.pending())
    w.letta_started = time.time() + 5        # ... and has restarted since
    w.late = []                              # a restart drops what was in flight
    k_new, r_new = _repair(w, c)
    check("LA1b an unanswered attach that never lands: Repair cannot clear "
          "it while Letta has not restarted since (the fence looks right "
          "throughout); after Letta's restart it re-fences and settles",
          out == "landing" and k_old == "raise" and isinstance(r_old, Pending)
          and kept >= 1 and k_new == "ok" and fenced(w) and not w.pending(),
          f"outcome={out} before_restart={k_old}:"
          f"{type(r_old).__name__ if k_old == 'raise' else 'ok'} kept={kept} "
          f"after_restart={k_new} pending_end={len(w.pending())}")

    # LA2 — the Well-Being Center's Add block, the rollback delete failing
    # too (Sol's WBC sequence).
    w = _fenced_world(tmp, "la2")
    w.attach_mode, w.block_delete_fails = "late", True
    r, d = _add_block(w, tmp, "la2", on)
    gap = (len(w.pending()), refused(w))
    w.land_late()
    held = ("note" in w.worker_shared_labels(), len(w.pending()), refused(w))
    k_fix, _r = _repair(w, Client(w))
    check("LA2 WBC Add block, attach unanswered and landing late: the answer "
          "says the block may still be landing and the being is paused; "
          "every channel stays refused until Repair re-fences after it lands",
          r.status_code == 500 and d.get("sleeptime") == "landing"
          and d.get("outcome") == "unknown"
          and "may still be landing" in (d.get("detail") or "")
          and "paused" in (d.get("detail") or "")
          and len(d.get("detail") or "") <= 200
          and gap[0] >= 1 and gap[1] and held[0] and held[1] >= 1 and held[2]
          and k_fix == "ok" and fenced(w) and not _worker_reads(w, "note")
          and not w.pending(),
          f"status={r.status_code} sleeptime={d.get('sleeptime')} "
          f"pending_in_gap={gap[0]} worker_holds_note={held[0]} "
          f"pending_after_commit={held[1]} final={k_fix} "
          f"pending_end={len(w.pending())}")

    # LA2b — the same with the rollback delete working: the block is gone,
    # but the attach is still unanswered, so the being stays paused until
    # Letta's restart proves it over.
    w = _fenced_world(tmp, "la2b")
    w.attach_mode = "late"
    r, d = _add_block(w, tmp, "la2b", on)
    gap = (len(w.pending()), refused(w))
    w.land_late()                            # nothing to land: the block is gone
    w.letta_started = time.time() + 5
    k_fix, _r = _repair(w, Client(w))
    check("LA2b WBC Add block, attach unanswered, the block removed again: "
          "still paused (the attach is not proven over) until Letta has "
          "restarted; then Repair settles",
          r.status_code == 500 and d.get("applied") is None
          and "may still be landing" in (d.get("detail") or "")
          and "blk-new-note" not in w.blocks
          and d.get("sleeptime") == "landing" and gap[0] >= 1 and gap[1]
          and k_fix == "ok" and fenced(w) and not w.pending(),
          f"status={r.status_code} applied={d.get('applied')} "
          f"sleeptime={d.get('sleeptime')} pending_in_gap={gap[0]} final={k_fix}")

    # LA3 — a Session's first anchor.
    w = _fenced_world(tmp, "la3")
    w.attach_mode = "late"
    code, err, _anchors = _preflight(w, tmp, "la3", on)
    gap = (len(w.pending()), refused(w))
    w.land_late()
    held = ("temporal_anchor" in w.worker_shared_labels(), len(w.pending()),
            refused(w))
    k_fix, _r = _repair(w, Client(w))
    check("LA3 a Session's first anchor, attach unanswered and landing late: "
          "the Session stops and says the being is paused; every channel "
          "stays refused until Repair re-fences after it lands",
          code == 1 and "may still be landing" in err and gap[0] >= 1 and gap[1]
          and held[0] and held[1] >= 1 and held[2]
          and k_fix == "ok" and fenced(w)
          and not _worker_reads(w, "temporal_anchor") and not w.pending(),
          f"exit={code} err={err.strip()[:110]} pending_in_gap={gap[0]} "
          f"worker_holds_anchor={held[0]} pending_after_commit={held[1]} "
          f"final={k_fix}")

    # LA4 — the Hearth dies at the send; the start pass runs before Letta
    # has finished the attach.
    def _crashed(sub):
        w = _fenced_world(tmp, sub)
        w.attach_mode = "crash"
        c = Client(w)
        _out, died = _guard_then_attach(w, c)
        # the new process: a dead sender's records are stamped as ended
        for row in w.pending():
            w.store.abandon_mutation(row.being, row.conversation_key, row.turn_id)
        return w, c, died

    def _start_pass(w, c):
        with seams(w):
            return sm.reconcile_pending(c, BEING, MAIN, profile="inbox_only",
                                        lease=FakeLease(), store=w.store,
                                        letta_started_at=lambda: w.letta_started)

    w, c, died = _crashed("la4")
    w.letta_started = time.time() - 60       # Letta did not restart
    first = _start_pass(w, c)
    gap = (len(w.pending()), refused(w))
    w.land_late()
    held = ("note" in w.worker_shared_labels(), len(w.pending()), refused(w))
    second = _start_pass(w, c)
    check("LA4 the Hearth dies at the attach and restarts before Letta has "
          "finished it: the start pass does not clear the record (the fence "
          "looks right); the being stays paused through the late landing; "
          "the next pass re-fences and settles",
          died and first == "pending" and gap[0] >= 1 and gap[1]
          and held[0] and held[1] >= 1 and held[2]
          and second == "settled" and fenced(w)
          and not _worker_reads(w, "note") and not w.pending(),
          f"died={died} first_pass={first} pending_in_gap={gap[0]} "
          f"worker_holds_note={held[0]} pending_after_commit={held[1]} "
          f"second_pass={second}")

    w, c, died = _crashed("la4b")
    w.late = []                              # Letta restarted: nothing in flight
    w.letta_started = time.time() + 5
    out = _start_pass(w, c)
    check("LA4b the same, but Letta itself restarted after the send ended: "
          "the attach can no longer land, so the start pass re-fences and "
          "settles",
          died and out == "settled" and fenced(w) and not w.pending(),
          f"died={died} pass={out} pending={len(w.pending())}")

    w = _fenced_world(tmp, "la4c")
    w.attach_mode = "crash"
    c = Client(w)
    _out, died = _guard_then_attach(w, c)    # no stamp: the send never 'ended'
    w.letta_started = time.time() + 5
    out = _start_pass(w, c)
    check("LA4c a restart of Letta without the record's 'send ended' stamp "
          "is not proof: the record stays",
          died and out == "pending" and len(w.pending()) >= 1,
          f"died={died} pass={out} pending={len(w.pending())}")

    # LA5 — which failed attaches are over, and which may still land.
    w = _fenced_world(tmp, "la5")
    w.attach_mode = _status_error(409)       # Letta answered: refused
    out409, _ = _guard_then_attach(w, Client(w))
    p409 = len(w.pending())
    w = _fenced_world(tmp, "la5b")
    w.attach_mode = _status_error(500)       # a server error: not proven over
    out500, _ = _guard_then_attach(w, Client(w))
    p500 = len(w.pending())
    check("LA5 an attach Letta refused (a 4xx answer) is over: re-fenced and "
          "settled at once; a server error is not proven over: paused",
          out409 == "fenced" and p409 == 0 and out500 == "landing" and p500 >= 1,
          f"refused_4xx={out409} pending={p409} server_error={out500} pending={p500}")

    # LA6 — the attach is sent once, through the one-shot client copy, and
    # the record is in the attach phase, naming the block, when it is sent.
    class _OneShotSpy:
        def __init__(self, base, world):
            self._base, self._w = base, world
            self.attach_opts, self.phase_at_send = [], None

        def __getattr__(self, name):
            return getattr(self._base, name)

        def with_options(self, **kw):
            spy = self

            class _Blocks:
                def __getattr__(self, name):
                    return getattr(spy._base.agents.blocks, name)

                def attach(self, block_id, agent_id=None):
                    spy.attach_opts.append(dict(kw))
                    spy.phase_at_send = [
                        (json.loads(r.mutation_hashes).get("phase"),
                         json.loads(r.mutation_hashes).get("attaching"))
                        for r in spy._w.pending()]
                    return spy._base.agents.blocks.attach(block_id, agent_id=agent_id)

            class _Agents:
                blocks = _Blocks()

                def __getattr__(self, name):
                    return getattr(spy._base.agents, name)

            return SimpleNamespace(agents=_Agents(), blocks=spy._base.blocks,
                                   runs=spy._base.runs, _client=SimpleNamespace(),
                                   request=lambda *a, **k: None)

    w = _fenced_world(tmp, "la6")
    spy = _OneShotSpy(Client(w), w)
    out, _ = _guard_then_attach(w, spy)
    srcs = {rel: (REPO / rel).read_text(encoding="utf-8")
            for rel in ("scripts/manage_router.py", "scripts/run_session.py")}
    plain = [rel for rel, src in srcs.items()
             if "blocks.attach(new_id" in src or "attach_block_held(" not in src]
    check("LA6 the attach is sent once, with no SDK retry, and the record is "
          "in the attach phase naming the block when it goes; both callers "
          "send it that way",
          spy.attach_opts == [{"max_retries": 0}] and w.main_attaches == 1
          and spy.phase_at_send == [("attach", "blk-new-note")]
          and out == "fenced" and not w.pending() and not plain,
          f"one_shot={spy.attach_opts} sends={w.main_attaches} "
          f"record_at_send={spy.phase_at_send} outcome={out} plain_callers={plain}")

    # LA7 — Disable pressed during the gap: the worker goes (verified), but
    # the record stays until the attach is proven over — a worker made
    # again meanwhile could be handed the block.
    w = _fenced_world(tmp, "la7")
    w.attach_mode = "late"
    c = Client(w)
    out, _ = _guard_then_attach(w, c)
    k_off, r_off = _repair(w, c, profile="off")
    gap = (safe_off(w), len(w.pending()), refused(w))
    w.land_late()
    w.letta_started = time.time() + 5
    k_end, _r = _repair(w, c, profile="off")
    check("LA7 Disable during the gap: the worker is removed (checked) and "
          "the being stays paused until the attach is proven over; then "
          "Disable settles",
          out == "landing" and k_off == "raise" and isinstance(r_off, Pending)
          and gap[0] and gap[1] >= 1 and gap[2]
          and k_end == "ok" and not w.pending() and not refused(w),
          f"outcome={out} disable={k_off}:"
          f"{type(r_off).__name__ if k_off == 'raise' else 'ok'} "
          f"worker_gone={gap[0]} pending_in_gap={gap[1]} end={k_end} "
          f"pending_end={len(w.pending())}")

    # LA8 — the record's attach phase: the store takes the block's id with
    # that phase only, and never anything that is not an id.
    store, _ = new_store(tmp, "la8")
    base = {"profile": "inbox_only", "worker": WORKER, "private_blocks": []}
    verdicts = []
    for fields in ({**base, "phase": "attach", "attaching": "blk-new-note"},
                   {**base, "phase": "attach"},
                   {**base, "phase": "attach", "attaching": "a value, not an id"},
                   {**base, "phase": "fence", "attaching": "blk-new-note"}):
        try:
            store.begin_mutation(BEING, kind="sleeptime", fields=fields)
            verdicts.append("kept")
        except ValueError:
            verdicts.append("refused")
    check("LA8 the attach phase names exactly one block id; without it, with "
          "text that is not an id, or on another phase, the store refuses",
          verdicts == ["kept", "refused", "refused", "refused"],
          f"verdicts={verdicts}")

    # LA9 — Repair's answer for this state, in plain words.
    def _landing(client, agent_id, profile, **kw):
        try:
            raise Pending("simulated", block_add=True)
        except TypeError:           # before the fix: no such distinction
            raise Pending("simulated") from None
    r, _ = _router_post(tmp / "la9", "sleeptime/repair", {"snapshot_id": "snap-1"},
                        manifest_sleeptime=on, enable=_landing)
    d = r.json()
    detail = d.get("detail") or ""
    check("LA9 Repair while a block add may still be landing: says so, says "
          "the being is paused and what to do, and does not talk about a "
          "worker that may have been set up",
          r.status_code == 500 and d.get("applied") is None
          and "may still be landing" in detail and "paused" in detail
          and "Repair" in detail and "second worker" not in detail
          and len(detail) <= 200,
          f"status={r.status_code} detail={detail}")


# ── the gate: no new worker until the live check is recorded (ruling 4) ──────
def run_gate(tmp: Path) -> None:
    """Whether Letta shows a worker's own run while it runs cannot be
    settled offline, and 'no run listed' is what Repair, Disable and Add
    block take as quiet. Until that is checked against a running Letta and
    recorded, no worker is made — so that inference is never relied on."""
    src = (REPO / "scripts" / "sleeptime_manager.py").read_text(encoding="utf-8")
    check("G1 the gate is open: the recorded result of the live check "
          "(passed 2026-10-11) is 'seen' in the source",
          "\nWORKER_RUNS_SEEN_LIVE = True" in src,
          "expected the line 'WORKER_RUNS_SEEN_LIVE = True'")

    store, _ = new_store(tmp, "g2")
    w = World(store)
    kind, res = enable(w, gate_open=False)
    check("G2 with the gate closed a first enable is refused before anything "
          "is sent or recorded: no create, no record, a plain 'nothing was "
          "changed' refusal",
          kind == "raise" and is_a(res, "SleeptimeValidationError")
          and w.creates == 0 and w.group is None and not w.pending()
          and "nothing was changed" in str(res).lower()
          and "live" in str(res).lower(),
          f"kind={kind} exc={type(res).__name__ if kind == 'raise' else 'returned'} "
          f"creates={w.creates} pending={len(w.pending())}")

    # G3 — a worker that already exists can still be fenced and removed.
    w = _unfenced_worker(tmp, "g3", runs=[])
    kind, res = enable(w, gate_open=False)
    w2 = _fenced_world(tmp, "g3b")
    kind2, res2 = enable(w2, profile="off", gate_open=False)
    check("G3 the gate stops only a NEW worker: Repair still fences one that "
          "exists, and Disable still removes it (checked)",
          kind == "ok" and fenced(w) and w.creates == 0
          and kind2 == "ok" and safe_off(w2),
          f"repair={kind} disable={kind2}")

    # G4 — the Well-Being Center's Apply says it in plain words.
    def _closed(client, agent_id, profile, **kw):
        cls = getattr(sm, "SleeptimeNotYet", None)
        if cls is None:
            return {"enabled": True, "frequency": 15,
                    "sleeptime_attached_labels": ["memory_inbox"]}
        raise cls()
    r, _ = _router_post(tmp / "g4", "sleeptime/apply",
                        {"profile": "inbox_only", "snapshot_id": "snap-1"},
                        enable=_closed)
    d = r.json()
    detail = d.get("detail") or ""
    check("G4 Apply with the gate closed: a plain 422 refusal, nothing "
          "changed, short enough for the card",
          r.status_code == 422 and d.get("applied") is False
          and "cannot be switched on yet" in detail
          and "nothing was changed" in detail.lower() and len(detail) <= 200,
          f"status={r.status_code} detail={detail}")


def run_gate_after_recovery(tmp: Path) -> None:
    """Review round 3 (Sol LOW 3): with the gate closed, Repair may first
    finish an earlier setup — remove a worker no group lists and clear its
    record. The refusal that follows must say that, not 'nothing changed'."""
    w = _fenced_world(tmp, "g5")
    w.store.begin_mutation(BEING, kind="sleeptime", fields={
        "phase": "fence", "profile": "inbox_only", "worker": WORKER,
        "private_blocks": []})
    w.group_visible = False
    made = w.creates                         # the set-up's own first enable
    kind, res = enable(w, gate_open=False)
    text = str(res)
    check("G5 gate closed, and recovery removed a worker first: the refusal "
          "says the worker was removed and Sleeptime is off, never 'nothing "
          "was changed'; still short, still no new worker",
          kind == "raise" and is_a(res, "SleeptimeNotYet")
          and WORKER in w.deleted_agents and not w.pending() and w.creates == made
          and "nothing was changed" not in text.lower()
          and "removed" in text and "off" in text
          and len("repair refused: " + text) <= 200,
          f"kind={kind} worker_deleted={WORKER in w.deleted_agents} "
          f"pending={len(w.pending())} new_creates={w.creates - made} "
          f"length={len('repair refused: ' + text)} words={text}")


def run_callers(tmp: Path) -> None:
    """Every production caller that can switch Sleeptime ON hands in the
    being's record (the provisioner too)."""
    import ast
    missing = []
    for rel in ("scripts/provisioner.py", "scripts/manage_router.py"):
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and ast.unparse(node.func).endswith(
                    "enable_sleeptime") and not any(k.arg == "hold" for k in node.keywords)):
                missing.append(f"{rel}:{node.lineno}")
    check("H12 every production enable_sleeptime call passes the record "
          "(hold=)", not missing, ", ".join(missing))


def run_worker_model(tmp: Path) -> None:
    """O3-06 / K-S2 (2026-10-11): the worker's model is read back, shown, and
    never a surprise. Letta makes a worker on the being's own model; the
    profile's model is written, then READ BACK — a worker found on anything
    else is torn down. Making a worker on a model that loads on this computer
    needs the Steward's confirmation."""
    want = sm.profile_spec("inbox_only")["model"]

    store, _ = new_store(tmp, "m1")
    w = World(store)
    kind, res = enable(w)
    check("M1 a first enable: the worker's model is written, read back, and "
          "returned (worker_model) with the fence",
          kind == "ok" and res.get("worker_model") == want
          and w.models.get(WORKER) == want and fenced(w) and not w.pending(),
          f"kind={kind} res={res if kind == 'ok' else type(res).__name__}")

    with seams(w):
        shown = sm.read_state(Client(w), MAIN)
    check("M2 the status the card reads names the worker's model",
          shown.get("enabled") is True and shown.get("worker_model") == want,
          f"shown={shown}")

    for sub, mode in (("m3a", "ignored"), ("m3b", "raises")):
        store, _ = new_store(tmp, sub)
        w = World(store)
        w.model_write = mode
        kind, res = enable(w)
        check(f"M3 the model write {mode} and the worker is still on the "
              "being's model: Sleeptime is NOT left on — the worker is torn "
              "down (checked), the being's blocks are kept, nothing pending",
              kind == "raise" and is_a(res, "SleeptimeTornDown")
              and safe_off(w) and not w.pending()
              and "model" in str(res) and w.worker_made_on in str(res),
              f"kind={kind} exc={type(res).__name__} words={res}")

    store, _ = new_store(tmp, "m4")
    w = World(store)
    w.model_read_fails = True
    kind, res = enable(w)
    check("M4 the worker's model cannot be read back: unknown is never "
          "safe — torn down (checked), not reported as on",
          kind == "raise" and is_a(res, "SleeptimeTornDown") and safe_off(w)
          and not w.pending(),
          f"kind={kind} exc={type(res).__name__}")

    # A re-fence of a worker already on the right model does not need the
    # write to succeed (e.g. the local model server is down at server start).
    w = _fenced_world(tmp, "m4b")
    w.model_write = "raises"
    kind, res = enable(w, allow_create=False)
    check("M4b a worker already on the profile's model is re-fenced even "
          "when the model write fails: the read-back decides",
          kind == "ok" and res.get("worker_model") == want and fenced(w),
          f"kind={kind} res={res if kind == 'ok' else res}")

    # ── the Steward's confirmation ──
    check("M5 the profile's worker model is one that loads on this computer "
          "(and a hosted handle is not)",
          sm.model_is_local_body(want)
          and sm.model_is_local_body("openai-proxy/some-body")
          and not sm.model_is_local_body("anthropic/some-model")
          and not sm.model_is_local_body(None), f"want={want}")
    cat = {c["profile"]: c for c in sm.catalog_summary()}
    check("M5b the catalog the card reads names each profile's worker model "
          "and says whether it loads on this computer (off has none)",
          cat["inbox_only"].get("worker_model") == want
          and cat["inbox_only"].get("worker_local") is True
          and cat["off"].get("worker_model") is None
          and cat["off"].get("worker_local") is False,
          f"inbox_only={cat.get('inbox_only')} off={cat.get('off')}")

    store, _ = new_store(tmp, "m6")
    w = World(store)
    kind, res = enable(w, ack_local_worker=False)
    text = str(res)
    check("M6 switching on without the confirmation is refused before "
          "anything is sent or recorded: no create, no record, no block "
          "added; the words name the model and the graphics card",
          kind == "raise" and is_a(res, "SleeptimeLocalWorkerUnconfirmed")
          and is_a(res, "SleeptimeValidationError")
          and w.creates == 0 and w.group is None and not w.pending()
          and w.main_attaches == 0 and w.model_writes == 0
          and getattr(res, "needs_ack", None) == "local_worker"
          and getattr(res, "worker_model", None) == want
          and want in text and "graphics card" in text
          and "nothing was changed" in text.lower()
          and len("apply refused: " + text) <= 260,
          f"kind={kind} exc={type(res).__name__} creates={w.creates} "
          f"length={len('apply refused: ' + text)} words={text}")

    kind, res = enable(w, ack_local_worker=True)
    check("M7 the same call with the confirmation switches it on",
          kind == "ok" and fenced(w) and w.creates == 1
          and res.get("worker_model") == want,
          f"kind={kind}")

    # A worker that already exists needs no confirmation to be fenced,
    # repaired, re-fenced after a block add, or removed.
    w = _unfenced_worker(tmp, "m8", runs=[])
    kind, res = enable(w, ack_local_worker=False)
    w2 = _fenced_world(tmp, "m8b")
    kind2, res2 = enable(w2, profile="off", ack_local_worker=False)
    w3 = World(new_store(tmp, "m8c")[0])
    kind3, res3 = enable(w3, ack_local_worker=False, allow_create=False)
    check("M8 no confirmation is asked to repair or remove a worker that "
          "exists, nor of a call that never creates",
          kind == "ok" and fenced(w) and w.creates == 0
          and kind2 == "ok" and safe_off(w2)
          and kind3 == "ok" and res3.get("enabled") is False and w3.creates == 0,
          f"repair={kind} disable={kind2} never_creates={kind3}")

    # Repair with a record pending still finishes the earlier setup first;
    # the refusal that follows says so (as the gate's does, G5).
    w = _fenced_world(tmp, "m10")
    w.store.begin_mutation(BEING, kind="sleeptime", fields={
        "phase": "fence", "profile": "inbox_only", "worker": WORKER,
        "private_blocks": []})
    w.group_visible = False
    made = w.creates
    kind, res = enable(w, ack_local_worker=False)
    text = str(res)
    check("M10 unconfirmed, and recovery removed a worker first: the being "
          "is not left paused; the refusal says the worker was removed, "
          "never 'nothing was changed'; no new worker",
          kind == "raise" and is_a(res, "SleeptimeLocalWorkerUnconfirmed")
          and WORKER in w.deleted_agents and not w.pending()
          and w.creates == made and "nothing was changed" not in text.lower()
          and "removed" in text and want in text,
          f"kind={kind} exc={type(res).__name__} pending={len(w.pending())} "
          f"words={text}")

    # The route does not pass the confirmation yet: Apply is a plain 422.
    def _unconfirmed(client, agent_id, profile, **kw):
        raise sm.SleeptimeLocalWorkerUnconfirmed(want)
    r, _ = _router_post(tmp / "m9", "sleeptime/apply",
                        {"profile": "inbox_only", "snapshot_id": "snap-1"},
                        enable=_unconfirmed)
    d = r.json()
    check("M9 Apply without the confirmation: a plain 422 refusal, nothing "
          "changed, the model named",
          r.status_code == 422 and d.get("applied") is False
          and want in (d.get("detail") or "")
          and "graphics card" in (d.get("detail") or ""),
          f"status={r.status_code} detail={d.get('detail')}")


def run_own_group_only(tmp: Path) -> None:
    """Kimi LOW (2026-10-11): after the create, only the group this being
    MANAGES is taken for its own. A group another being manages that merely
    lists this one must never be picked, or that being's worker would be
    fenced to this being's profile."""
    foreign = {"id": "grp-other", "manager_type": "sleeptime",
               "manager_agent_id": "agent-other-unit",
               "agent_ids": ["agent-other-unit", MAIN, "agent-other-worker"]}
    own = {"id": "grp-unit", "manager_type": "sleeptime",
           "manager_agent_id": MAIN, "agent_ids": [MAIN, WORKER]}
    box = {"groups": [foreign], "gets": 0}

    def _get(url, **kw):
        box["gets"] += 1
        if box["gets"] > MAX_CALLS:
            raise RuntimeError("fake call budget spent")
        return SimpleNamespace(status_code=200, json=lambda: list(box["groups"]))

    with mock.patch.object(sm, "_rest", lambda: ("http://fake", {})), \
            mock.patch.object(sm, "httpx", types.SimpleNamespace(get=_get)), \
            mock.patch.object(time, "sleep", lambda s: None):
        lenient = sm._agent_sleeptime_group(MAIN, retries=1)
        got_foreign = sm._group_after_create(MAIN)
        got_lost = sm._group_after_lost_answer(MAIN)
        box["groups"] = [foreign, own]
        got_own = sm._group_after_create(MAIN)
    check("K1 control: the lenient matcher does pick a group another being "
          "manages (that is why it is not used after a create)",
          (lenient or {}).get("id") == "grp-other", f"lenient={lenient}")
    check("K2 after a create (answered or its answer lost) a group another "
          "being manages is never taken for this being's own",
          got_foreign is None and got_lost is None,
          f"answered={got_foreign} lost={got_lost}")
    check("K3 the being's own group is found beside the other one",
          (got_own or {}).get("id") == "grp-unit", f"got={got_own}")
    import ast
    import inspect
    held = ast.unparse(ast.parse(inspect.getsource(sm._enable_held)))
    check("K4 the create path no longer reads the lenient matcher",
          "_agent_sleeptime_group" not in held
          and "_group_after_create" in held, "")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="sleeptime-hold-") as td:
        tmp = Path(td)
        for block in (run_r04, run_r05, run_quiet, run_teardown,
                      run_reconcile_wiring,
                      run_router, run_router_r05, run_router_ack, run_router_quiet,
                      run_block_add, run_block_add_hold, run_late_attach,
                      run_gate, run_gate_after_recovery, run_callers,
                      run_own_group_only, run_worker_model):
            try:
                block(tmp)
            except Exception as e:      # noqa: BLE001 — a crash is a FAIL, not a hang
                check(f"{block.__name__} ran to the end", False,
                      f"{type(e).__name__}: {e}")
    passed = sum(1 for _, ok, _ in _results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(_results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
