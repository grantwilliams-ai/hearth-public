#!/usr/bin/env python3
"""GPT-NEW-009 — enable_sleeptime must fail CLOSED unless the block fence
converges to the requested state.

sleeptime_manager.enable_sleeptime's FENCE (detach every non-allowed shared
being-block from the worker, attach the allowed set) is best-effort per op
(try/except: pass), then it returned read_state() WITHOUT verifying the worker's
actual attached being-block set matched the requested allowed targets. So a
swallowed detach failure (a forbidden identity block like persona/self_state/
threads stays attached to the worker) or a failed attach was reported as SUCCESS.

HERMETIC + SAFE: a stateful FAKE Letta client models the main + worker agents and
their attached blocks; the REST seams (`_agent_sleeptime_group`, `_set_frequency`,
`_rest`, `httpx`) are monkeypatched. NO live Letta, NO real agent, NO /mnt/vault
write. Standalone main(); registered in SAFE_OFFLINE_TESTS after a hermeticity
snapshot-diff.

Red-then-green on the SAME enable_sleeptime (no fix marker): current code swallows
a fence failure and returns success (RED — the diverged cases do NOT raise); fixed
code re-reads and raises SleeptimeError on non-convergence (GREEN).

Cases:
  C   converged — fence holds, cadence sets, enabled -> returns success (control;
      passes both pre- and post-fix; proves the check is not too strict).
  D1  a forbidden being-block's detach FAILS (persona stays on the worker) ->
      RED returns success with persona leaked; GREEN raises (leaked=['persona']).
  D2  an allowed target's attach FAILS (memory_inbox never attaches) ->
      RED returns success with the target missing; GREEN raises (missing).
  D3  cadence read-back drift (_set_frequency returns ok but the live group freq
      differs) -> GREEN raises on condition (d), beyond BUG-45's write-check.
  R   caller wiring: manage_router persists the manifest ONLY in the route builder,
      downstream of a successful runner, so a raise -> applied:false, no persist.

Runner: .venv/bin/python probes/probe_sleeptime_convergence_units.py
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import sleeptime_manager as sm          # noqa: E402

# Stream J (ruling 4): these cases test what happens once Sleeptime may be
# switched on, so the live-check gate counts as open here (its closed
# state is pinned in probe_sleeptime_hold_units.py, G1-G4).
sm.WORKER_RUNS_SEEN_LIVE = True

_results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ── a stateful fake Letta world (main + worker agents, their attached blocks) ──
class FakeBlock:
    def __init__(self, bid, label, value=""):
        self.id, self.label, self.value = bid, label, value
        self.read_only = False


class World:
    def __init__(self):
        self.blocks: dict[str, FakeBlock] = {}
        self.attached: dict[str, list[FakeBlock]] = {}
        self.main_id, self.worker_id = "agent-main", "agent-worker"
        self.fail_detach = None      # block id whose detach raises
        self.fail_attach = None      # block id whose attach raises
        self.freq_ok = True          # _set_frequency return value
        self.freq_drift = False      # if True, live group freq != requested
        self.group = None
        self.views: dict[str, list[str]] = {}   # stored view, rebuilt by recompile
        self.models: dict[str, str] = {}        # each agent's model, as written
        self._n = 0

    def add(self, agent_id: str, label: str, bid=None):
        bid = bid or f"blk-{label}"
        blk = self.blocks.get(bid) or FakeBlock(bid, label)
        self.blocks[bid] = blk
        lst = self.attached.setdefault(agent_id, [])
        if all(b.id != bid for b in lst):
            lst.append(blk)
        return bid


class _AgentBlocks:
    def __init__(self, w): self.w = w
    def list(self, agent_id):
        return list(self.w.attached.get(agent_id, []))
    def attach(self, block_id, agent_id):
        if self.w.fail_attach == block_id:
            raise RuntimeError("simulated attach failure")
        blk = self.w.blocks[block_id]
        lst = self.w.attached.setdefault(agent_id, [])
        if all(b.id != block_id for b in lst):
            lst.append(blk)
    def detach(self, block_id, agent_id):
        if self.w.fail_detach == block_id:
            raise RuntimeError("simulated detach failure")
        self.w.attached[agent_id] = [b for b in self.w.attached.get(agent_id, [])
                                     if b.id != block_id]


class _Agents:
    def __init__(self, w):
        self.w = w
        self.blocks = _AgentBlocks(w)
    def update(self, agent_id, **kw):    # enable_sleeptime: no-op; model: kept
        if "model" in kw:
            self.w.models[agent_id] = kw["model"]
        return None

    def retrieve(self, agent_id=None):   # the worker's model read back (O3-06)
        return types.SimpleNamespace(llm_config=types.SimpleNamespace(
            handle=self.w.models.get(agent_id), model=None))

    def recompile(self, agent_id=None, **kw):   # step 5b's view refresh (2026-09-29;
        self.w.views[agent_id] = sorted(        # its semantics: blocks_in_view_units)
            b.label for b in self.w.attached.get(agent_id, []))
        return ""

    def export_file(self, agent_id=None, **kw):  # the stored view read back (R05)
        body = "\n".join(f"<{l}>" for l in self.w.views.get(agent_id, []))
        return json.dumps({"agents": [{
            "in_context_message_ids": ["m0"],
            "messages": [{"id": "m0", "content":
                          f"<memory_blocks>\n{body}\n</memory_blocks>"}]}]})


class _TopBlocks:
    def __init__(self, w): self.w = w
    def create(self, label, value, description, limit):
        self.w._n += 1
        bid = f"blk-new-{label}-{self.w._n}"
        self.w.blocks[bid] = FakeBlock(bid, label, value)
        return self.w.blocks[bid]


class _Runs:                            # the worker's runs (item 2b): none active
    def list(self, agent_id=None, active=None, limit=None, **kw):
        return types.SimpleNamespace(items=[])


class FakeClient:
    def __init__(self, w):
        self.agents = _Agents(w)
        self.blocks = _TopBlocks(w)
        self.runs = _Runs()


def _fresh_world(worker_has_inbox=True) -> World:
    """Pre-fence state: the being's blocks on main; the worker (Letta shares all
    main blocks on enable) carries them too, plus its OWN private memory_persona.
    inbox_only's only allowed target is memory_inbox; persona/self_state/threads
    are the protected floor + human is another shared being block."""
    w = World()
    for lbl in ("persona", "self_state", "threads", "human", "memory_inbox"):
        w.add(w.main_id, lbl)                      # shared being blocks (blk-<lbl>)
    for lbl in ("persona", "self_state", "threads", "human"):
        w.add(w.worker_id, lbl, bid=f"blk-{lbl}")  # same ids -> shared with main
    if worker_has_inbox:
        w.add(w.worker_id, "memory_inbox", bid="blk-memory_inbox")
    w.add(w.worker_id, "memory_persona", bid="blk-worker-persona")  # worker-private
    w.group = {"id": "grp-1", "manager_type": "sleeptime",
               "manager_agent_id": w.main_id,
               "agent_ids": [w.main_id, w.worker_id],
               "sleeptime_agent_frequency": None}
    return w


def _run_enable(w: World):
    """Enable inbox_only under the fake world. Returns ('ok', state) or
    ('raise', exc)."""
    try:
        st = sm.enable_sleeptime(FakeClient(w), w.main_id, "inbox_only",
                                 ack_local_worker=True)
        return ("ok", st)
    except sm.SleeptimeError as e:
        return ("raise", e)


def main() -> int:
    saved = {"group": sm._agent_sleeptime_group, "setfreq": sm._set_frequency,
             "rest": sm._rest, "httpx": sm.httpx,
             "after_create": sm._group_after_create}
    # active world reference for the monkeypatched seams (rebound per case)
    box = {"w": None}

    def _fake_group(main_id, retries=5, *, strict=False):
        return box["w"].group

    def _fake_setfreq(group_id, main_id, freq):
        w = box["w"]
        if w.freq_ok:
            w.group["sleeptime_agent_frequency"] = (freq + 99) if w.freq_drift else freq
        return w.freq_ok

    fake_httpx = types.SimpleNamespace(
        patch=lambda *a, **k: types.SimpleNamespace(status_code=200),
        get=lambda *a, **k: types.SimpleNamespace(status_code=200, json=lambda: []))

    try:
        sm._agent_sleeptime_group = _fake_group
        # The look for the group after the create (strict matcher since
        # 2026-10-11) sees the same fake world as the display read.
        sm._group_after_create = lambda main_id, retries=5: box["w"].group
        sm._set_frequency = _fake_setfreq
        sm._rest = lambda: ("http://fake", {})
        sm.httpx = fake_httpx

        # ===== C. converged -> success (control: neither too strict nor a leak) =
        box["w"] = _fresh_world(worker_has_inbox=True)
        kind, res = _run_enable(box["w"])
        labels = res.get("sleeptime_attached_labels", []) if kind == "ok" else []
        check("C converged -> returns success (enabled, freq 15, inbox attached)",
              kind == "ok" and res.get("enabled") is True
              and res.get("frequency") == 15 and "memory_inbox" in labels,
              f"kind={kind} freq={res.get('frequency') if kind=='ok' else '-'} labels={labels}")
        check("C converged -> NO identity block leaked to the worker",
              kind == "ok" and not ({"persona", "self_state", "threads", "human"}
                                    & set(labels)),
              f"labels={labels}")

        # ===== D1. forbidden detach FAILS (persona stays) -> must fail closed ===
        w = _fresh_world(worker_has_inbox=True)
        w.fail_detach = "blk-persona"
        box["w"] = w
        kind, res = _run_enable(w)
        # RED (pre-fix): kind=='ok' and 'persona' leaked in the success labels.
        red_detail = (f"returned success; labels={res.get('sleeptime_attached_labels')}"
                      if kind == "ok" else f"raised: {res}")
        check("D1 forbidden persona detach fails -> enable RAISES (fence leak)",
              kind == "raise" and "leaked" in str(res) and "persona" in str(res),
              red_detail)

        # ===== D2. allowed target attach FAILS (inbox missing) -> fail closed ==
        w = _fresh_world(worker_has_inbox=False)   # inbox not yet on the worker
        w.fail_attach = "blk-memory_inbox"
        box["w"] = w
        kind, res = _run_enable(w)
        red_detail = (f"returned success; labels={res.get('sleeptime_attached_labels')}"
                      if kind == "ok" else f"raised: {res}")
        check("D2 allowed memory_inbox attach fails -> enable RAISES (missing)",
              kind == "raise" and "missing" in str(res) and "memory_inbox" in str(res),
              red_detail)

        # ===== D3. cadence read-back drift -> fail closed on condition (d) ======
        w = _fresh_world(worker_has_inbox=True)
        w.freq_ok = True          # _set_frequency 'succeeds' (BUG-45 check passes)
        w.freq_drift = True        # but the live group freq differs from requested
        box["w"] = w
        kind, res = _run_enable(w)
        red_detail = (f"returned success; freq={res.get('frequency')}"
                      if kind == "ok" else f"raised: {res}")
        check("D3 cadence read-back drift -> enable RAISES (freq did not converge)",
              kind == "raise" and "cadence" in str(res),
              red_detail)

        # ═════ E. R2-005 — DISABLE must fail closed the same way ═════
        # disable_sleeptime tears down destructively; success must be proven,
        # never assumed. A stateful REST fake models the group/agent/block
        # endpoints; the strict _owned_sleeptime_group (post-fix) runs REAL
        # against it. getattr-guarded so pre-fix code records FAILs, not a
        # crash (the helper does not exist pre-fix).

        class _RestWorld:
            """Models Letta's REST surface for disable: /v1/groups/ listing,
            group DELETE, agent GET, block GET. Configurable failures."""
            def __init__(self, w, *, group_delete_status=204,
                         listing_fails=False, worker_lingers=False,
                         block_lingers=False):
                self.w = w
                self.group_delete_status = group_delete_status
                self.listing_fails = listing_fails
                self.worker_lingers = worker_lingers
                self.block_lingers = block_lingers
                self.deleted_group_ids: list[str] = []

            def _resp(self, status, body=None):
                return types.SimpleNamespace(status_code=status,
                                             json=lambda: body if body is not None else [])

            def get(self, url, **kw):
                if self.listing_fails and "/v1/groups" in url:
                    raise RuntimeError("simulated listing failure")
                if "/v1/groups" in url:
                    groups = []
                    if self.w.group and self.w.group["id"] not in self.deleted_group_ids:
                        groups.append(self.w.group)
                    return self._resp(200, groups)
                if "/v1/agents/" in url:
                    if self.worker_lingers:
                        return self._resp(200, {})
                    return self._resp(404)
                if "/v1/blocks/" in url:
                    if self.block_lingers:
                        return self._resp(200, {})
                    return self._resp(404)
                return self._resp(404)

            def delete(self, url, **kw):
                if "/v1/groups/" in url:
                    if self.group_delete_status < 300:
                        self.deleted_group_ids.append(url.rstrip("/").split("/")[-1])
                    return self._resp(self.group_delete_status)
                return self._resp(204)

            def patch(self, *a, **kw):
                return self._resp(200)

        def _run_disable(w, rest):
            sm.httpx = rest
            box["w"] = w   # pre-fix code paths read the lenient fake matcher
            try:
                st = sm.disable_sleeptime(FakeClient(w), w.main_id)
                return ("ok", st)
            except sm.SleeptimeError as e:
                return ("raise", e)

        # E1 control: clean teardown -> success, group deleted, disabled shape.
        w = _fresh_world(worker_has_inbox=True)
        rest = _RestWorld(w)
        kind, res = _run_disable(w, rest)
        check("E1 R2-005 control: clean disable -> success (proven disabled)",
              kind == "ok" and res.get("enabled") is False
              and rest.deleted_group_ids == ["grp-1"],
              f"kind={kind} deleted={rest.deleted_group_ids}"
              + (f" err={res}" if kind == "raise" else ""))

        # E2: the group DELETE fails (HTTP 500) -> disable RAISES.
        # RED pre-fix: the status was discarded and disable returned success.
        w = _fresh_world(worker_has_inbox=True)
        kind, res = _run_disable(w, _RestWorld(w, group_delete_status=500))
        check("E2 R2-005: group DELETE 500 -> disable RAISES (was silent success)",
              kind == "raise" and "group delete failed" in str(res),
              f"kind={kind} res={res}")

        # E3: the convergence listing is unreadable -> RAISES (unknown is never
        # 'disabled'). RED pre-fix: read_state turned this into enabled:false.
        w = _fresh_world(worker_has_inbox=True)

        class _ListingDiesAfterDelete(_RestWorld):
            def get(self, url, **kw):
                if "/v1/groups" in url and self.deleted_group_ids:
                    raise RuntimeError("simulated post-delete listing failure")
                return super().get(url, **kw)
        kind, res = _run_disable(w, _ListingDiesAfterDelete(w))
        check("E3 R2-005: unreadable convergence listing -> RAISES (never "
              "reads as disabled)",
              kind == "raise" and "could not list" in str(res),
              f"kind={kind} res={res}")

        # E4: the worker agent survives teardown -> RAISES.
        w = _fresh_world(worker_has_inbox=True)
        kind, res = _run_disable(w, _RestWorld(w, worker_lingers=True))
        check("E4 R2-005: worker agent still present -> disable RAISES",
              kind == "raise" and "worker agent still present" in str(res),
              f"kind={kind} res={res}")

        # E5: a worker-private block survives -> RAISES (residue honesty).
        w = _fresh_world(worker_has_inbox=True)
        kind, res = _run_disable(w, _RestWorld(w, block_lingers=True))
        check("E5 R2-005: worker-private block survives -> disable RAISES",
              kind == "raise" and "block survived" in str(res),
              f"kind={kind} res={res}")

        # E6: a group this agent does NOT manage (participant only) is NEVER
        # torn down. RED pre-fix: the lenient contains-match selected and
        # deleted the foreign group.
        w = _fresh_world(worker_has_inbox=True)
        w.group = {**w.group, "manager_agent_id": "agent-foreign"}
        rest = _RestWorld(w)
        kind, res = _run_disable(w, rest)
        check("E6 R2-005: a foreign-managed group is never deleted by disable",
              kind == "ok" and rest.deleted_group_ids == [],
              f"kind={kind} deleted={rest.deleted_group_ids}"
              + (f" err={res}" if kind == "raise" else ""))

        # E7: shared being blocks (memory_inbox + the floor) SURVIVE a clean
        # disable — only the worker-private block is deleted.
        w = _fresh_world(worker_has_inbox=True)
        deleted_blocks: list[str] = []
        fc = FakeClient(w)
        fc.blocks.delete = lambda bid: deleted_blocks.append(bid)
        sm.httpx = _RestWorld(w)
        box["w"] = w
        try:
            sm.disable_sleeptime(fc, w.main_id)
            e7_ok = deleted_blocks == ["blk-worker-persona"]
        except sm.SleeptimeError:
            e7_ok = False
        check("E7 R2-005: only the worker-PRIVATE block is deleted (being "
              "blocks survive)",
              e7_ok, f"deleted={deleted_blocks}")

        # ═════ B8 — read_state distinguishes an UNREADABLE listing from disabled.
        # The state route needs to show "unreachable" rather than a false
        # "disabled" for a being whose sleeptime is merely unreadable. Run the
        # REAL _agent_sleeptime_group against the httpx seam (like E3), then
        # restore the lenient fake the E-block / enable-path cases rely on.
        sm._agent_sleeptime_group = saved["group"]
        try:
            w = _fresh_world(worker_has_inbox=True)
            box["w"] = w
            sm.httpx = _RestWorld(w)                        # a live group listing
            st = sm.read_state(FakeClient(w), w.main_id)
            check("B8 read_state control: a live group reads enabled",
                  st.get("enabled") is True, f"st={st}")

            sm.httpx = _RestWorld(w, listing_fails=True)    # listing never succeeds
            raised = False
            try:
                sm.read_state(FakeClient(w), w.main_id)
            except sm.SleeptimeError:
                raised = True
            check("B8 read_state RAISES on an unreadable group listing "
                  "(unknown is never 'disabled'; pre-fix returned enabled:false)",
                  raised, "expected SleeptimeError")
        finally:
            sm._agent_sleeptime_group = _fake_group
            sm.httpx = fake_httpx

        # ===== R. caller wiring: persist only after a successful runner =========
        # (Structural — the caller is unchanged, so this holds pre- and post-fix.)
        # A raised SleeptimeError reaches _sleeptime_op._mutate's mid-cascade catch,
        # which returns applied:false BEFORE the success `build(eng, agent_id)` line;
        # and sleeptime_apply persists the manifest ONLY inside its _build — so a
        # raise -> no build -> no manifest persist (no live/manifest drift).
        # Scoped to the sleeptime functions (find() alone hits _tool_op's twins).
        src = (REPO / "scripts" / "manage_router.py").read_text(encoding="utf-8")
        i_op = src.find("async def _sleeptime_op(")
        op_src = src[i_op:src.find("@router.post", i_op + 1)] if i_op != -1 else ""
        i_runner = op_src.find("eng = runner(agent_id, hold)")   # the real assignment
        i_build = op_src.find("content=build(eng, agent_id)")  # the real 200 call
        i_err = op_src.find("except sleeptime_manager.SleeptimeError as e:")
        err_to_build = op_src[i_err:i_build] if (i_err != -1 and i_build != -1) else ""
        # Stream J: the failed-partway answer is built by _partway() (its
        # words say when the being is paused); it is still applied:false.
        i_pw = op_src.find("def _partway(")
        pw_src = op_src[i_pw:op_src.find("\n        def ", i_pw + 1)] if i_pw != -1 else ""
        err_applied_false = ('"applied": False' in err_to_build
                             or ("return _partway()" in err_to_build
                                 and '"applied": False' in pw_src))
        err_returns = ("return JSONResponse" in err_to_build
                       or "return _partway()" in err_to_build)

        i_apply = src.find("async def sleeptime_apply(")
        apply_src = src[i_apply:src.find("@router.post", i_apply + 1)] if i_apply != -1 else ""
        i_bdef = apply_src.find("def _build(")
        i_persist = apply_src.find("_persist_sleeptime_profile(")

        check("R _sleeptime_op: runner runs before the success build (persist post-success)",
              0 <= i_runner < i_build, f"runner@{i_runner} build@{i_build}")
        check("R _sleeptime_op: a raised SleeptimeError returns applied:false before build",
              i_err != -1 and err_applied_false and err_returns,
              f"applied_false={err_applied_false} returns={err_returns}")
        check("R sleeptime_apply persists the manifest only inside _build (post-success)",
              i_bdef != -1 and i_persist != -1 and i_bdef < i_persist,
              f"build_def@{i_bdef} persist@{i_persist}")

    finally:
        sm._agent_sleeptime_group = saved["group"]
        sm._group_after_create = saved["after_create"]
        sm._set_frequency = saved["setfreq"]
        sm._rest = saved["rest"]
        sm.httpx = saved["httpx"]

    passed = sum(1 for _, ok, _ in _results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(_results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
