#!/usr/bin/env python3
"""Probe — CONC-001 mutation lock + lease parity on /model/apply + /runtime/apply.

Hermetic backend unit test (no Letta, no real entity, no /mnt/vault writes):
build create_manage_router(...) with a stub client, an INJECTED get_lock, and an
INJECTED lease bundle, driven over a FastAPI TestClient. Mirrors
probes/probe_model_favorites_units.py / probe_large_input_policy_units.py — but,
unlike those, it INJECTS get_lock + lease so the new concurrency guard is exercised
(those let both default to None, which is the graceful-degrade path checked here as
case G).

Locks the contract CONC-001 adds (brief §4/§6/§7): the live model/runtime mutation
acquires the in-process turn lock AND honours the cross-process turn lease, refusing
a clean 409 when either is busy — while never holding the lock across the snapshot /
preparatory work.

Covers BOTH routes (model_apply, runtime_apply) with the brief §8 matrix:
  1. In-process lock busy            -> 409, NO mutation, lock never acquired.
  2. Lease busy (lease_busy True)    -> 409, NO mutation, lock acquired+released,
                                        turn_lease never entered.
  2b. Lease flips busy at acquire    -> turn_lease raises LeaseBusy -> 409 (the
      (TOCTOU)                          authoritative gate), NO mutation.
  3. Success acquires BOTH first     -> 200; the mutation observes lock held AND
                                        lease held; both released afterwards.
  4. Exception during mutation       -> sanitized 500 (no leak); both released.
  5. Read-back failure               -> existing read-back-failure response
                                        (runtime: 200 + warning; model: mrt flag
                                        False); both released.
  6. No lock across the snapshot     -> the snapshot step observes the lock
                                        UNLOCKED; the request still succeeds (200).
  G. Graceful degrade                -> no get_lock + no lease injected (the existing
                                        unit-probe construction) still applies (200),
                                        never a surprise 409.
Plus a leak scan: the stub agent_id never appears in any response body.

HR-008 (same-handle repair): model_apply's bare handle-equality 400 blocked the
helper's BUG-21 partial-swap repair — the exact "re-run to converge" the mid-swap
500 advertises. The no-op check is now desired-state: a same-handle request
PROCEEDS (through the unchanged gates) when the agent needs repair (non-adaptive
handle with MRT zeroed, or a stale overlay-corrected max_tokens); a true no-op
keeps today's 400 byte-same. Cases (real two_step_model_swap over the stub):
  a. same handle, non-adaptive, MRT=0     -> 200; the restore update is recorded
                                             and MRT reads back restored.
  b. same handle, MRT>0, max_tokens fine  -> 400 no-op, byte-same body (pin).
  c. same handle, adaptive-only, MRT=0    -> 400 no-op (never arms a budget).
  c2. same handle, adaptive-only, MRT=1024 -> 200; one write, reads back 0 (R03).
  d. same handle, stale max_tokens vs the
     overlay's corrected max output       -> 200; the corrected value applied.
  e. /model/plan mirrors the predicate    -> repair-needed same-handle is
                                             eligible; a true no-op still blocks
                                             with the byte-same reason.
"""

from __future__ import annotations

import contextlib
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

import being_config       # noqa: E402  (sys.path adjusted above)
import manage_router      # noqa: E402
import turn_lease         # noqa: E402 — the real LeaseUnresolved type (case 2c)
import turn_store as turn_store_mod  # noqa: E402 — TurnStoreUnreadable (case 2d)
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import yaml  # noqa: E402


AGENT_ID = "agent-SECRET-DO-NOT-LEAK-123"
BEING = "anya"
CURRENT_MODEL = "ollama/conc-current"
TARGET_MODEL = "ollama/conc-target"

# The exact §6 refusal detail the guard must return (em-dash included).
BUSY_DETAIL = (f"cannot apply while {BEING} is active (mid-turn, in a session, "
               "held by Orchestra, or mid Hands turn) — try again in a moment")

UNREADABLE_DETAIL = (f"Cannot apply to {BEING} yet: the house is still checking "
                     "an earlier turn or change. Nothing was changed.")

_results: list[tuple[str, bool, str]] = []
_LEAK_NEEDLES: list[str] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


# ── fakes for the two real guards ──────────────────────────────────────────
class FakeLock:
    """Mimics the asyncio.Lock surface the routes use: .locked(), then
    acquire() / release() — since integration review I1 the guard acquires the
    lock and HANDS it to one owned job, which releases it when the job ends
    (it no longer sits in an `async with` in the request coroutine). The async
    context manager is kept for the routes that still use it. A free lock
    'acquires' at once (no event loop needed)."""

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
    """Mirrors the injected lease bundle (lease_busy / turn_lease / LeaseBusy)."""

    def __init__(self, busy: bool = False, raise_on_acquire: bool = False,
                 unresolved: bool = False, unreadable: bool = False) -> None:
        self._unreadable = unreadable
        self._busy = busy
        self._raise = raise_on_acquire
        self._unresolved = unresolved
        self.held = False
        self.busy_checks = 0
        self.enter_count = 0
        self.exit_count = 0
        # The unresolved case raises the REAL type, as the real bundle does.
        self.LeaseBusy = turn_lease.LeaseBusy if unresolved else FakeLeaseBusy

    def lease_busy(self, name: str) -> bool:
        self.busy_checks += 1
        return self._busy

    @contextmanager
    def turn_lease(self, name, holder, *, blocking=False, **kw):
        assert holder in ("wbc-mutation", "wbc-export"), holder
        assert blocking is False
        if self._unreadable:                 # the lease could not read the store
            raise turn_store_mod.TurnStoreUnreadable(
                "turn store unreadable (synthetic)")
        if self._unresolved:                 # flock free, an interrupted turn unsettled
            raise turn_lease.LeaseUnresolved(name, 1)
        if self._raise:                      # lease grabbed between pre-check + acquire
            raise self.LeaseBusy("race: lease busy at acquire")
        self.held = True
        self.enter_count += 1
        try:
            yield
        finally:
            self.held = False
            self.exit_count += 1


# ── stub Letta client ──────────────────────────────────────────────────────
class _LLM:
    def __init__(self, handle=CURRENT_MODEL, temperature=0.7,
                 max_tokens=4096, max_reasoning_tokens=1024) -> None:
        self.handle = handle
        self.model = handle
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.max_reasoning_tokens = max_reasoning_tokens

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "temperature": self.temperature, "max_tokens": self.max_tokens,
                "max_reasoning_tokens": self.max_reasoning_tokens}


class _State:
    def __init__(self, llm=None, emb="emb-stub-v1") -> None:
        self.llm_config = llm if llm is not None else _LLM()
        self.embedding_config = emb


class _Agents:
    def __init__(self, on_mutation=None, raise_on_update=False,
                 ignore_updates=False, initial_llm=None) -> None:
        self._base = _State(initial_llm)
        self._stored = None
        self.on_mutation = on_mutation
        self.raise_on_update = raise_on_update
        self.ignore_updates = ignore_updates      # read-back never reflects the write
        self.update_calls: list[dict] = []

    def retrieve(self, agent_id=None):            # non-None -> live_state "ok"
        if self._stored is not None and not self.ignore_updates:
            return self._stored
        return self._base

    def update(self, agent_id=None, model=None, llm_config=None):
        if self.on_mutation is not None:          # runtime mutation seam
            self.on_mutation()
        self.update_calls.append({"model": model, "llm_config": llm_config})
        if self.raise_on_update:
            raise RuntimeError("simulated Letta failure")
        if llm_config is not None:
            self._stored = _State(_LLM(
                handle=llm_config.get("handle", CURRENT_MODEL),
                temperature=llm_config.get("temperature"),
                max_tokens=llm_config.get("max_tokens"),
                max_reasoning_tokens=llm_config.get("max_reasoning_tokens")))

    def list(self):
        return []


class _StubClient:
    def __init__(self, **kw) -> None:
        self.agents = _Agents(**kw)


def _write_being(beings_root: Path, name: str) -> None:
    """A prepared-home manifest: status 'active' -> lifecycle 'active', so the
    apply lifecycle gate is reachable (same shape as the UI-001 probe)."""
    beings_root.mkdir(parents=True, exist_ok=True)
    (beings_root / f"{name}.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "status": "active",
                        "agent_id": AGENT_ID, "name": name}),
        encoding="utf-8",
    )


def drive(route: str, *, inject_lock=True, inject_lease=True,
          lock_locked=False, lease_busy=False, lease_raise=False,
          lease_unresolved=False, lease_unreadable=False,
          fail_mutation=False, readback_fail=False, patch_snapshot=False,
          req_model=TARGET_MODEL, current=CURRENT_MODEL, initial_llm=None,
          real_swap=False, corrected=None, plan=False, swap_takes=True):
    """Build + drive one apply request. Returns (resp, obs, lock, leaseobj, stub).

    HR-008 knobs: req_model/current pick the requested vs live handle (equal ->
    the same-handle path); initial_llm seeds the stub's live llm_config;
    real_swap=True drives the REAL model_swap.two_step_model_swap over the stub
    (instead of the fake seam) so the repair branch itself is exercised;
    corrected stands in for the overlay (corrected_max_output -> that value);
    plan=True GETs /model/plan instead of POSTing the apply.

    The fake swap seam MOVES the stub's live handle, as a real swap does —
    swap_takes=False is the swap Letta acknowledged without the model
    changing (the shared step must then refuse to settle: integration review
    I1). obs["manifest_after"] is the being's settings file after the call."""
    obs = {"mutation_called": False, "lock_held_during_mutation": None,
           "lease_held_during_mutation": None, "lock_held_during_snapshot": None,
           "manifest_after": None}
    lock = FakeLock(locked=lock_locked)
    leaseobj = FakeLease(busy=lease_busy, raise_on_acquire=lease_raise,
                         unresolved=lease_unresolved,
                         unreadable=lease_unreadable)

    def record_mutation():
        obs["mutation_called"] = True
        obs["lock_held_during_mutation"] = lock.locked()
        obs["lease_held_during_mutation"] = leaseobj.held

    stub = _StubClient(
        on_mutation=(record_mutation if route == "runtime" else None),
        raise_on_update=(fail_mutation if route == "runtime" else False),
        ignore_updates=(readback_fail if route == "runtime" else False),
        initial_llm=initial_llm,
    )

    def fake_two_step(client, agent_id, target, **kw):  # model mutation seam
        record_mutation()
        if fail_mutation:
            raise RuntimeError("simulated swap failure")
        if swap_takes:
            for st in (stub.agents._base, stub.agents._stored):
                if st is not None:
                    st.llm_config.handle = st.llm_config.model = target
        return {"before": CURRENT_MODEL, "after": target,
                "mrt_preserved": (not readback_fail)}

    def fake_snapshot_gate(name, kind, supplied, p_root):
        obs["lock_held_during_snapshot"] = lock.locked()
        return ("conc-snap-1", None)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        probes_root = tmp / "probes"
        backups_root = tmp / "backups"
        _write_being(beings_root, BEING)

        allow = {CURRENT_MODEL, TARGET_MODEL, req_model, current}
        # Stream J1 fix rounds 8/9: the shared post-swap step reads a body's
        # kind from the curated list itself and takes the local rule only for
        # a handle the list names — so the synthetic handles this fixture
        # treats as local (is_api_model -> False below) are listed as local.
        import json as _json
        roster = tmp / "conc-roster.json"
        roster.write_text(_json.dumps({
            "api_models": [],
            "local_models": [{"value": h} for h in sorted(
                h for h in allow if isinstance(h, str) and h)]}),
            encoding="utf-8")
        patches = [
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router.model_swap, "_MODEL_OPTIONS_PATH",
                              roster),
            mock.patch.object(manage_router, "_load_model_allowlist",
                              lambda: allow),
            mock.patch.object(manage_router, "_model_of",
                              lambda state: current),
            mock.patch.object(manage_router.model_swap, "is_api_model",
                              lambda handle: False),
            # Overlay stand-in (HR-008): one patch reaches the route predicate
            # AND the helper's repair branch (same module attribute).
            mock.patch.object(manage_router.model_swap, "corrected_max_output",
                              lambda handle: corrected),
        ]
        if not real_swap:
            patches.append(mock.patch.object(
                manage_router.model_swap, "two_step_model_swap", fake_two_step))
        if patch_snapshot:
            patches.append(mock.patch.object(manage_router, "_snapshot_gate",
                                             fake_snapshot_gate))

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            router = manage_router.create_manage_router(
                client=stub,
                get_lock=((lambda aid: lock) if inject_lock else None),
                lease=(leaseobj if inject_lease else None),
                beings_root=beings_root,
                probes_root=probes_root,
                backups_root=backups_root,
            )
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            c = TestClient(app)
            if plan:
                resp = c.get(f"/api/manage/agents/{BEING}/model/plan",
                             params={"model": req_model})
            elif route == "model":
                resp = c.post(f"/api/manage/agents/{BEING}/model/apply",
                              json={"confirm_name": BEING,
                                    "confirm_phrase": f"MODEL {BEING}",
                                    "model": req_model})
            elif route == "restore":
                resp = c.post(f"/api/manage/agents/{BEING}/restore-point/apply")
            elif route == "export":
                resp = c.post(f"/api/manage/agents/{BEING}/chat-history-export/apply")
            else:
                resp = c.post(f"/api/manage/agents/{BEING}/runtime/apply",
                              json={"confirm_name": BEING,
                                    "confirm_phrase": f"RUNTIME {BEING}",
                                    "temperature": 0.9})
            obs["manifest_after"] = yaml.safe_load(
                (beings_root / f"{BEING}.yaml").read_text(encoding="utf-8"))
    _LEAK_NEEDLES.append(resp.text)
    return resp, obs, lock, leaseobj, stub


def _is_busy_409(resp) -> bool:
    if resp.status_code != 409:
        return False
    d = resp.json()
    return (d.get("status") == "refused" and d.get("name") == BEING
            and d.get("applied") is False and d.get("detail") == BUSY_DETAIL)


def run_route(route: str) -> None:
    print(f"── {route}_apply ──")

    # 1. in-process lock busy -> 409, no mutation, lock never acquired.
    resp, obs, lock, lease, stub = drive(route, lock_locked=True)
    _record(f"{route} 1 lock busy -> 409, no mutation",
            _is_busy_409(resp) and obs["mutation_called"] is False
            and lock.acquire_count == 0,
            f"status={resp.status_code} mutated={obs['mutation_called']} "
            f"acquired={lock.acquire_count}")

    # 2. lease busy -> 409, no mutation; lock acquired+released, lease not entered.
    resp, obs, lock, lease, stub = drive(route, lease_busy=True)
    _record(f"{route} 2 lease busy -> 409, no mutation",
            _is_busy_409(resp) and obs["mutation_called"] is False
            and lock.acquire_count >= 1 and lock.release_count >= 1
            and lock.locked() is False and lease.enter_count == 0,
            f"status={resp.status_code} mutated={obs['mutation_called']} "
            f"lock_rel={lock.release_count} lease_enter={lease.enter_count}")

    # 2b. lease flips busy AT acquire (TOCTOU) -> turn_lease raises LeaseBusy -> 409.
    resp, obs, lock, lease, stub = drive(route, lease_raise=True)
    _record(f"{route} 2b lease TOCTOU (turn_lease raises) -> 409",
            _is_busy_409(resp) and obs["mutation_called"] is False
            and lease.busy_checks >= 1 and lease.enter_count == 0
            and lock.locked() is False,
            f"status={resp.status_code} mutated={obs['mutation_called']}")

    # 2c. nobody is mid-turn, but an interrupted turn is unsettled (the lease
    #     raises LeaseUnresolved, a LeaseBusy subclass): NOT the bare "is
    #     active … try again in a moment" line — the refusal says a turn was
    #     interrupted and nothing was changed, and carries the page's marker.
    resp, obs, lock, lease, stub = drive(route, lease_unresolved=True)
    d = resp.json() if resp.status_code == 409 else {}
    detail = d.get("detail") or ""
    _record(f"{route} 2c interrupted turn unsettled -> 409 that says so, not 'busy'",
            resp.status_code == 409 and d.get("applied") is False
            and d.get("turn_unresolved") is True
            and "interrupted" in detail and "Nothing was changed" in detail
            and "is active" not in detail and "try again in a moment" not in detail
            and obs["mutation_called"] is False and lock.locked() is False,
            f"status={resp.status_code} body={d}")

    # 2d. the lease cannot read the turn store (TurnStoreUnreadable — NOT a
    #     LeaseBusy): the designed refusal, never a bare 500 "internal error".
    resp, obs, lock, lease, stub = drive(route, lease_unreadable=True)
    d = resp.json() if resp.status_code == 409 else {}
    _record(f"{route} 2d turn store unreadable at the lease -> 409 'still checking "
            "an earlier turn or change. Nothing was changed.', no mutation",
            resp.status_code == 409 and d.get("applied") is False
            and d.get("turn_unresolved") is True and d.get("detail") == UNREADABLE_DETAIL
            and obs["mutation_called"] is False and lock.locked() is False,
            f"status={resp.status_code} body={resp.text[:200]}")

    # 3. success acquires BOTH before mutating; both released afterwards.
    resp, obs, lock, lease, stub = drive(route)
    d = resp.json() if resp.status_code == 200 else {}
    _record(f"{route} 3 success holds lock+lease during mutation",
            resp.status_code == 200 and d.get("applied") is True
            and obs["mutation_called"] is True
            and obs["lock_held_during_mutation"] is True
            and obs["lease_held_during_mutation"] is True
            and lock.locked() is False and lock.release_count >= 1
            and lease.held is False and lease.enter_count >= 1
            and lease.exit_count >= 1,
            f"status={resp.status_code} lock@mut={obs['lock_held_during_mutation']} "
            f"lease@mut={obs['lease_held_during_mutation']} "
            f"lock_rel={lock.release_count} lease_exit={lease.exit_count}")

    # 4. exception during mutation -> sanitized 500 (no leak); both released.
    resp, obs, lock, lease, stub = drive(route, fail_mutation=True)
    d = resp.json() if resp.status_code == 500 else {}
    sanitized = (resp.status_code == 500 and d.get("applied") is False
                 and "partway" in (d.get("detail") or "")
                 and AGENT_ID not in resp.text)
    _record(f"{route} 4 mutation raises -> sanitized 500, both released",
            sanitized and obs["mutation_called"] is True
            and lock.locked() is False and lock.release_count >= 1
            and lease.held is False and lease.exit_count >= 1,
            f"status={resp.status_code} mutated={obs['mutation_called']} "
            f"lock_rel={lock.release_count} lease_exit={lease.exit_count}")

    # 5. read-back failure; both released. runtime: a value that did not
    #    stick is 500 applied false (the model-apply rule), not a 200.
    #    model: the swap's reasoning budget did not read back (mrt_preserved
    #    False). That used to ride a 200 "Model changed." as a flag while the
    #    shared step cleared the owed marker (integration review I7); it is
    #    now the unfinished-change 500 naming reasoning-failed, with the
    #    settlement still owed for the model.
    resp, obs, lock, lease, stub = drive(route, readback_fail=True)
    d = resp.json() if resp.status_code in (200, 500) else {}
    if route == "runtime":
        readback_ok = (resp.status_code == 500
                       and d.get("applied") is False
                       and "did not read back" in (d.get("detail") or "")
                       and "Runtime settings changed" not in resp.text)
    else:
        rt = (obs["manifest_after"] or {}).get("runtime") or {}
        readback_ok = (
            resp.status_code == 500 and d.get("applied") is False
            and d.get("settlement_owed") is True
            and d.get("reason") == "reasoning-failed (NotApplied)"
            and d.get("detail") == (
                "the model is set, but its reasoning budget did not settle "
                "(reasoning-failed (NotApplied)) — apply the same model again "
                "to finish it")
            and "Model changed" not in resp.text
            and rt.get("model") == TARGET_MODEL
            and (rt.get("model_pending") or {}).get("handle") == TARGET_MODEL)
    _record(f"{route} 5 read-back failure -> "
            + ("500 applied false, not a success sentence" if route == "runtime"
               else "500 reasoning-failed, settlement owed (I7)")
            + ", both released",
            readback_ok and lock.locked() is False and lock.release_count >= 1
            and lease.held is False and lease.exit_count >= 1,
            f"status={resp.status_code} body={resp.text[:260]} "
            f"lock_rel={lock.release_count} lease_exit={lease.exit_count}")

    # 6. no lock across the snapshot; request still succeeds.
    resp, obs, lock, lease, stub = drive(route, patch_snapshot=True)
    d = resp.json() if resp.status_code == 200 else {}
    _record(f"{route} 6 snapshot runs lock-free; mutation under lock",
            resp.status_code == 200 and d.get("applied") is True
            and obs["lock_held_during_snapshot"] is False
            and obs["lock_held_during_mutation"] is True
            and d.get("snapshot_id") == "conc-snap-1",
            f"status={resp.status_code} lock@snap={obs['lock_held_during_snapshot']} "
            f"lock@mut={obs['lock_held_during_mutation']} snap={d.get('snapshot_id')}")

    # G. graceful degrade: no get_lock + no lease injected -> still applies (200).
    resp, obs, lock, lease, stub = drive(route, inject_lock=False,
                                         inject_lease=False)
    d = resp.json() if resp.status_code == 200 else {}
    _record(f"{route} G no lock/lease injected -> applies (no surprise 409)",
            resp.status_code == 200 and d.get("applied") is True
            and obs["mutation_called"] is True,
            f"status={resp.status_code} mutated={obs['mutation_called']}")


def _noop_400(resp) -> bool:
    """The pinned same-handle 400 no-op body — byte-same before and after
    HR-008 (a TRUE no-op keeps today's contract exactly)."""
    return (resp.status_code == 400
            and resp.json() == {"detail": "requested model equals the "
                                          "current model (no-op)"})


def run_hr008() -> None:
    print("── HR-008 same-handle repair (model_apply + /model/plan) ──")
    ADAPT = next(iter(manage_router.model_swap.ADAPTIVE_ONLY_HANDLES))
    NOOP_REASON = "requested model equals the current model (no-op)"

    # a. same handle, non-adaptive, MRT zeroed (a prior swap failed after step 1
    #    and before step 2) -> proceeds through the unchanged gates; the
    #    helper's BUG-21 branch records the restore and MRT reads back restored.
    resp, obs, lock, lease, stub = drive(
        "model", req_model=CURRENT_MODEL,
        initial_llm=_LLM(max_reasoning_tokens=0), real_swap=True)
    d = resp.json() if resp.status_code == 200 else {}
    restores = [u for u in stub.agents.update_calls
                if u["llm_config"] is not None
                and u["llm_config"].get("max_reasoning_tokens") == 1024]
    after = stub.agents.retrieve()
    _record("HR-008 a same-handle MRT=0 -> 200, restore recorded, MRT restored",
            resp.status_code == 200 and d.get("applied") is True
            and d.get("max_reasoning_tokens_preserved") is True
            and len(restores) == 1
            and after.llm_config.max_reasoning_tokens == 1024,
            f"status={resp.status_code} restores={len(restores)} "
            f"mrt_after={getattr(after.llm_config, 'max_reasoning_tokens', None)}")

    # b. same handle, MRT>0, max_tokens fine -> the surviving TRUE no-op,
    #    byte-same 400 body, and NO update ever issued.
    resp, obs, lock, lease, stub = drive(
        "model", req_model=CURRENT_MODEL, real_swap=True)
    _record("HR-008 b same-handle MRT>0 -> 400 no-op byte-same (pin)",
            _noop_400(resp) and stub.agents.update_calls == [],
            f"status={resp.status_code} body={resp.text} "
            f"updates={len(stub.agents.update_calls)}")

    # c. same handle, adaptive-only, MRT=0 -> 400 no-op (MRT=0 is the DESIRED
    #    state for adaptive-only handles; a repair must never arm a budget).
    resp, obs, lock, lease, stub = drive(
        "model", req_model=ADAPT, current=ADAPT,
        initial_llm=_LLM(handle=ADAPT, max_reasoning_tokens=0), real_swap=True)
    _record("HR-008 c same-handle adaptive-only MRT=0 -> 400 no-op (never arms)",
            _noop_400(resp) and stub.agents.update_calls == [],
            f"status={resp.status_code} body={resp.text} "
            f"updates={len(stub.agents.update_calls)}")

    # c2. R03: same handle, adaptive-only, an ARMED budget (1024 — every turn
    #     would 400) with no pending marker -> 200 repair: ONE write, reads
    #     back 0; and /model/plan calls it eligible, not a no-op.
    resp, obs, lock, lease, stub = drive(
        "model", req_model=ADAPT, current=ADAPT,
        initial_llm=_LLM(handle=ADAPT, max_reasoning_tokens=1024),
        real_swap=True)
    d = resp.json() if resp.status_code == 200 else {}
    writes = [u for u in stub.agents.update_calls if u["llm_config"] is not None]
    after = stub.agents.retrieve()
    _record("HR-008 c2 same-handle adaptive-only MRT=1024 -> 200, one write, "
            "reads back 0 (R03)",
            resp.status_code == 200 and d.get("applied") is True
            and len(writes) == 1
            and writes[0]["llm_config"].get("max_reasoning_tokens") == 0
            and after.llm_config.max_reasoning_tokens == 0,
            f"status={resp.status_code} body={resp.text[:200]} "
            f"writes={len(writes)} "
            f"mrt_after={getattr(after.llm_config, 'max_reasoning_tokens', None)}")
    resp, *_ = drive("model", req_model=ADAPT, current=ADAPT,
                     initial_llm=_LLM(handle=ADAPT, max_reasoning_tokens=1024),
                     real_swap=True, plan=True)
    d = resp.json() if resp.status_code == 200 else {}
    _record("HR-008 c2 /model/plan: adaptive-only holding 1024 is repair-"
            "eligible (R03)",
            resp.status_code == 200
            and d.get("eligible_for_live_apply") is True
            and d.get("blocking_reasons") == [],
            f"status={resp.status_code} reasons={d.get('blocking_reasons')}")

    # d. same handle, healthy MRT, but max_tokens differs from the overlay's
    #    corrected max output (the 16384-on-gpt-5.5/5.6 shape) -> 200 with the
    #    corrected value applied and MRT untouched.
    resp, obs, lock, lease, stub = drive(
        "model", req_model=CURRENT_MODEL,
        initial_llm=_LLM(max_reasoning_tokens=1024, max_tokens=16384),
        real_swap=True, corrected=128000)
    d = resp.json() if resp.status_code == 200 else {}
    fixed = [u for u in stub.agents.update_calls
             if u["llm_config"] is not None
             and u["llm_config"].get("max_tokens") == 128000]
    after = stub.agents.retrieve()
    _record("HR-008 d same-handle stale max_tokens -> 200, corrected applied",
            resp.status_code == 200 and d.get("applied") is True
            and len(fixed) == 1
            and after.llm_config.max_tokens == 128000
            and after.llm_config.max_reasoning_tokens == 1024,
            f"status={resp.status_code} fixed={len(fixed)} "
            f"max_tokens_after={getattr(after.llm_config, 'max_tokens', None)}")

    # e. /model/plan stays symmetric with the apply predicate: a repair-needed
    #    same-handle request is eligible; a true no-op still blocks with the
    #    byte-same reason.
    resp, *_ = drive("model", req_model=CURRENT_MODEL,
                     initial_llm=_LLM(max_reasoning_tokens=0),
                     real_swap=True, plan=True)
    d = resp.json() if resp.status_code == 200 else {}
    plan_repair_ok = (resp.status_code == 200
                      and d.get("eligible_for_live_apply") is True
                      and d.get("blocking_reasons") == [])
    resp2, *_ = drive("model", req_model=CURRENT_MODEL, real_swap=True,
                      plan=True)
    d2 = resp2.json() if resp2.status_code == 200 else {}
    plan_noop_ok = (resp2.status_code == 200
                    and d2.get("eligible_for_live_apply") is False
                    and d2.get("blocking_reasons") == [NOOP_REASON])
    _record("HR-008 e /model/plan mirrors the predicate (repair eligible, "
            "true no-op blocked byte-same)",
            plan_repair_ok and plan_noop_ok,
            f"repair={d.get('blocking_reasons')} noop={d2.get('blocking_reasons')}")


class _SettleLLM:
    """An llm_config with every field the shared post-swap step reads."""

    def __init__(self, handle, cw, mt, temp, mrt) -> None:
        self.handle = self.model = handle
        self.context_window = cw
        self.max_tokens = mt
        self.temperature = temp
        self.max_reasoning_tokens = mrt

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "context_window": self.context_window,
                "max_tokens": self.max_tokens, "temperature": self.temperature,
                "max_reasoning_tokens": self.max_reasoning_tokens}


class _SettleClient:
    """Letta stand-in for the real two-step swap + shared post-swap step: a
    naked update(model=) moves the handle and re-derives the window from the
    registry, max_tokens 16384, temperature 1.0, MRT 0 (the 0.16.8 shape); a
    full-dict update honours the dict — except a temperature change while
    `ignore_temp` is set (acknowledged, not applied)."""

    def __init__(self, cfg, registry) -> None:
        from types import SimpleNamespace as NS
        self.cfg = cfg
        self.ignore_temp = False
        self.n_updates = 0
        outer = self

        def _retrieve(agent_id=None):
            return NS(llm_config=outer.cfg, embedding_config="emb-stub-v1")

        def _update(agent_id=None, model=None, llm_config=None):
            outer.n_updates += 1
            if model is not None:
                outer.cfg = _SettleLLM(model, registry.get(model, 32768), 16384,
                                       1.0, 0)
            elif isinstance(llm_config, dict):
                d = llm_config
                temp = d.get("temperature")
                if outer.ignore_temp and temp != outer.cfg.temperature:
                    temp = outer.cfg.temperature
                outer.cfg = _SettleLLM(d.get("handle"), d.get("context_window"),
                                       d.get("max_tokens"), temp,
                                       d.get("max_reasoning_tokens"))

        self.agents = NS(retrieve=_retrieve, update=_update)
        self.models = NS(list=lambda: [NS(handle=h, max_context_window=m)
                                       for h, m in registry.items()])


def run_settlement_owed() -> None:
    """Codex's confirming pass on J3, finding 2: after a post-swap part fails
    (here the llama.cpp card temperature acknowledges but does not stick), the
    shared step leaves runtime.model_pending for the handle and the Session log
    sends the Steward to re-apply in the Well-Being Center. That re-apply is a
    SAME-handle request with the reasoning budget and output cap already right,
    so the HR-008 gate used to answer the byte-same 400 no-op. Now a matching
    pending settlement is a repair: /model/plan is eligible, /model/apply
    settles under the lock + lease (manifest read fresh) and the marker clears;
    with nothing owed, the same request is the byte-same 400 again."""
    print("── settlement owed: the WBC same-handle repair (plan + apply) ──")
    import model_swap
    llama = "openai-proxy/conc-llama"
    registry = {CURRENT_MODEL: 32768, llama: 131072}
    noop = {"detail": "requested model equals the current model (no-op)"}
    lock, leaseobj = FakeLock(), FakeLease()
    stub = _SettleClient(_SettleLLM(CURRENT_MODEL, 32768, 4096, 0.7, 1024),
                         registry)
    stub.ignore_temp = True                      # the first apply's sampling
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        _write_being(beings_root, BEING)
        (tmp / "mo.json").write_text(
            '{"api_models": [], "local_models": [{"value": "%s"}]}' % llama,
            encoding="utf-8")
        (tmp / "prof.json").write_text(
            '{"aliases": {"conc-llama": {"temperature": 0.6}}}', encoding="utf-8")
        (tmp / "ov.json").write_text(
            '{"models": {"conc-llama": {"max_output_tokens": 8192}}}',
            encoding="utf-8")

        def _pending():
            doc = yaml.safe_load((beings_root / f"{BEING}.yaml")
                                 .read_text(encoding="utf-8"))
            return ((doc.get("runtime") or {}).get("model_pending") or {}) \
                .get("handle")

        patches = [
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router, "_load_model_allowlist",
                              lambda: {CURRENT_MODEL, llama}),
            mock.patch.object(manage_router, "_snapshot_gate",
                              lambda *a, **k: ("conc-snap-settle", None)),
            mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", tmp / "mo.json"),
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                              tmp / "prof.json"),
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", tmp / "ov.json"),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            router = manage_router.create_manage_router(
                client=stub, get_lock=(lambda aid: lock), lease=leaseobj,
                beings_root=beings_root, probes_root=tmp / "probes",
                backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            c = TestClient(app)
            body = {"confirm_name": BEING, "confirm_phrase": f"MODEL {BEING}",
                    "model": llama}

            # 1. the swap onto the llama.cpp body lands, its temperature does not.
            r1 = c.post(f"/api/manage/agents/{BEING}/model/apply", json=body)
            owed_1 = _pending()
            temp_1 = stub.cfg.temperature

            # 2. sampling writes work again: the plan and the apply repair it.
            stub.ignore_temp = False
            p2 = c.get(f"/api/manage/agents/{BEING}/model/plan",
                       params={"model": llama})
            d2 = p2.json() if p2.status_code == 200 else {}
            held = {}
            real_post = model_swap.apply_post_swap_settings
            real_load = being_config.load
            loads_locked: list[bool] = []

            def _rec_post(*a, **k):
                held["lock"], held["lease"] = lock.locked(), leaseobj.held
                return real_post(*a, **k)

            def _rec_load(b):
                loads_locked.append(lock.locked() and leaseobj.held)
                return real_load(b)

            with mock.patch.object(model_swap, "apply_post_swap_settings",
                                   _rec_post), \
                    mock.patch.object(being_config, "load", _rec_load):
                r3 = c.post(f"/api/manage/agents/{BEING}/model/apply", json=body)
            owed_3 = _pending()
            settled_3 = (stub.cfg.handle, stub.cfg.context_window,
                         stub.cfg.max_tokens, stub.cfg.temperature,
                         stub.cfg.max_reasoning_tokens)

            # 3. nothing owed any more: the same request is the true no-op.
            n_before = stub.n_updates
            r4 = c.post(f"/api/manage/agents/{BEING}/model/apply", json=body)
    _LEAK_NEEDLES.extend([r1.text, p2.text, r3.text, r4.text])
    # Stream J1 fix round 4 (Codex confirm 3, finding 2): the answer follows
    # the settlement — an unsettled temperature is not "Model changed.".
    b1 = r1.json() if r1.status_code in (200, 500) else {}
    _record("settlement owed a: a swap whose card temperature did not stick "
            "-> not a success (500, applied false, temperature-failed "
            "(NotApplied)), and the settlement is left OWED for the handle",
            r1.status_code == 500 and b1.get("applied") is False
            and str(b1.get("reason")).startswith(
                "temperature-failed (NotApplied)")
            and owed_1 == llama and temp_1 == 1.0,
            f"status={r1.status_code} body={r1.text[:160]} owed={owed_1} "
            f"temp={temp_1}")
    _record("settlement owed b: /model/plan on the same handle is ELIGIBLE "
            "while the settlement is owed",
            p2.status_code == 200 and d2.get("eligible_for_live_apply") is True
            and d2.get("blocking_reasons") == [],
            f"status={p2.status_code} blocking={d2.get('blocking_reasons')}")
    _record("settlement owed c: /model/apply on the same handle settles under "
            "the lock + lease (the manifest read fresh there) -> 200, "
            "temperature 0.6, window 118000, output 8192, the marker cleared",
            r3.status_code == 200
            and settled_3 == (llama, 118000, 8192, 0.6, 1024)
            and owed_3 is None
            and held == {"lock": True, "lease": True}
            and True in loads_locked,
            f"status={r3.status_code} body={r3.text[:160]} "
            f"settled={settled_3} owed={owed_3} held={held} "
            f"loads_under_lock={loads_locked}")
    _record("settlement owed d: with nothing owed, the same request is the "
            "byte-same 400 no-op (no write)",
            r4.status_code == 400 and r4.json() == noop
            and stub.n_updates == n_before,
            f"status={r4.status_code} body={r4.text} "
            f"updates={stub.n_updates - n_before}")


class _Killed(Exception):
    """The worker dies between the swap and the settling step (a deploy
    restart, a dropped worker): raised in place of the post-swap step."""


def run_killed_after_swap() -> None:
    """Grok's manual review of J3, finding 2: the WBC wrote no settlement-owed
    marker before its swap, so a kill after two_step_model_swap returned and
    before the shared step left the being on the new handle at the swap's raw
    window and Letta's temperature with NO marker — and the same-handle re-apply
    then answered the byte-same 400 no-op. Now the marker goes in before the
    swap; a marker that cannot be written refuses the apply (nothing changed)."""
    print("── killed after the swap: the marker lets the WBC finish it ──")
    import model_swap
    llama = "openai-proxy/conc-llama"
    registry = {CURRENT_MODEL: 32768, llama: 131072}
    lock, leaseobj = FakeLock(), FakeLease()
    # Two independent Lettas: one for the refused apply (a), one for the
    # killed swap and its repair (b, c).
    stub0 = _SettleClient(_SettleLLM(CURRENT_MODEL, 32768, 4096, 0.7, 1024),
                          registry)
    stub = _SettleClient(_SettleLLM(CURRENT_MODEL, 32768, 4096, 0.7, 1024),
                         registry)
    body = {"confirm_name": BEING, "confirm_phrase": f"MODEL {BEING}",
            "model": llama}
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        _write_being(beings_root, BEING)
        (tmp / "mo.json").write_text(
            '{"api_models": [], "local_models": [{"value": "%s"}]}' % llama,
            encoding="utf-8")
        (tmp / "prof.json").write_text(
            '{"aliases": {"conc-llama": {"temperature": 0.6}}}', encoding="utf-8")
        (tmp / "ov.json").write_text(
            '{"models": {"conc-llama": {"max_output_tokens": 8192}}}',
            encoding="utf-8")

        def _pending():
            doc = yaml.safe_load((beings_root / f"{BEING}.yaml")
                                 .read_text(encoding="utf-8"))
            return ((doc.get("runtime") or {}).get("model_pending") or {}) \
                .get("handle")

        def _killed(*a, **k):
            raise _Killed("synthetic kill between the swap and the step")

        def _no_mark(*a, **k):
            raise OSError("synthetic manifest write failure")

        patches = [
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router, "_load_model_allowlist",
                              lambda: {CURRENT_MODEL, llama}),
            mock.patch.object(manage_router, "_snapshot_gate",
                              lambda *a, **k: ("conc-snap-kill", None)),
            mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", tmp / "mo.json"),
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                              tmp / "prof.json"),
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", tmp / "ov.json"),
        ]
        def _client_for(letta):
            router = manage_router.create_manage_router(
                client=letta, get_lock=(lambda aid: lock), lease=leaseobj,
                beings_root=beings_root, probes_root=tmp / "probes",
                backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            return TestClient(app)

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)

            # 0. a marker that cannot be written: the apply is refused and the
            #    swap never starts.
            with mock.patch.object(model_swap, "mark_settlement_pending",
                                   _no_mark, create=True):
                r0 = _client_for(stub0).post(
                    f"/api/manage/agents/{BEING}/model/apply", json=body)
            refused = (r0.status_code, stub0.n_updates, stub0.cfg.handle)
            _write_being(beings_root, BEING)          # a clean manifest again
            c = _client_for(stub)

            # 1. the swap lands, then the worker is killed before the step.
            killed = False
            with mock.patch.object(model_swap, "apply_post_swap_settings",
                                   _killed):
                try:
                    c.post(f"/api/manage/agents/{BEING}/model/apply", json=body)
                except _Killed:
                    killed = True
            after_kill = (stub.cfg.handle, stub.cfg.context_window,
                          stub.cfg.temperature, _pending())

            # 2. the Steward re-applies the same model in the WBC.
            r2 = c.post(f"/api/manage/agents/{BEING}/model/apply", json=body)
            settled = (stub.cfg.handle, stub.cfg.context_window,
                       stub.cfg.max_tokens, stub.cfg.temperature,
                       stub.cfg.max_reasoning_tokens)
            owed_2 = _pending()
    _LEAK_NEEDLES.extend([r0.text, r2.text])
    _record("killed a: a settlement marker that cannot be written refuses the "
            "apply BEFORE the swap (422, no Letta write, still on the old model)",
            refused == (422, 0, CURRENT_MODEL), f"refused={refused}")
    _record("killed b: a swap killed before the settling step leaves the being "
            "on the new model at the raw window AND the settlement OWED",
            killed and after_kill == (llama, 131072, 1.0, llama),
            f"killed={killed} after_kill={after_kill}")
    _record("killed c: the same-model WBC re-apply goes through and finishes "
            "the window and the card temperature, then clears the marker",
            r2.status_code == 200
            and settled == (llama, 118000, 8192, 0.6, 1024) and owed_2 is None,
            f"status={r2.status_code} body={r2.text[:160]} settled={settled} "
            f"owed={owed_2}")


class _MovingLease(FakeLease):
    """A lease whose ENTRY moves one settings file out of beings_root and whose
    exit puts it back: a home caught between the lock-free preparation and the
    mutation by a non-atomic manual replacement (the file briefly not there)."""

    def __init__(self, path: Path, aside: Path) -> None:
        super().__init__()
        self.path, self.aside = path, aside
        self.gone_inside = None                  # the file was absent in there

    @contextmanager
    def turn_lease(self, name, holder, *, blocking=False, **kw):
        with FakeLease.turn_lease(self, name, holder, blocking=blocking, **kw):
            self.path.replace(self.aside)
            self.gone_inside = not self.path.exists()
            try:
                yield
            finally:
                self.aside.replace(self.path)


def run_manifest_gone_at_lease() -> None:
    """Codex's confirming pass 4 on J3, finding 1: the WBC exempted from the
    settlement-owed marker ANY request whose settings file under beings_root
    was missing at mutation time. Meant for a probe resolved from probes_root
    (no settings file to record into), it also waved through a home whose file
    went missing between the lock-free preparation and the lease: the swap ran
    with no marker, so a kill before the settling step left nothing owed and
    the same-model re-apply was the 400 no-op. Now the exemption keys on where
    the request was RESOLVED: a request resolved from a settings file under
    beings_root (a home, or a probe's status:probe scaffold) must write the
    marker and refuses (422, no Letta write) when it cannot, file gone or not;
    only a probe resolved from probes_root goes ahead without one."""
    print("── settings file gone at the lease: only a probes_root probe is "
          "exempt from the marker ──")
    import model_swap
    llama = "openai-proxy/conc-llama"
    registry = {CURRENT_MODEL: 32768, llama: 131072}
    scaffold_probe = "conc-probe-scaffold"       # status:probe file in beings_root
    bare_probe = "conc-probe-bare"               # probes_root manifest only
    lock = FakeLock()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root, probes_root = tmp / "beings", tmp / "probes"
        aside = tmp / "aside"
        aside.mkdir()
        probes_root.mkdir()
        _write_being(beings_root, BEING)
        (beings_root / f"{scaffold_probe}.yaml").write_text(
            yaml.safe_dump({"schema_version": 1, "agent_id": AGENT_ID,
                            "status": "probe"}), encoding="utf-8")
        for p in (scaffold_probe, bare_probe):
            (probes_root / f"{p}.yaml").write_text(
                yaml.safe_dump({"agent_id": AGENT_ID, "status": "active",
                                "name": p}), encoding="utf-8")
        (tmp / "mo.json").write_text(
            '{"api_models": [], "local_models": [{"value": "%s"}]}' % llama,
            encoding="utf-8")
        (tmp / "prof.json").write_text(
            '{"aliases": {"conc-llama": {"temperature": 0.6}}}', encoding="utf-8")
        (tmp / "ov.json").write_text(
            '{"models": {"conc-llama": {"max_output_tokens": 8192}}}',
            encoding="utf-8")

        def _pending(who):
            doc = yaml.safe_load((beings_root / f"{who}.yaml")
                                 .read_text(encoding="utf-8"))
            return ((doc.get("runtime") or {}).get("model_pending") or {}) \
                .get("handle")

        def _stub():
            return _SettleClient(_SettleLLM(CURRENT_MODEL, 32768, 4096, 0.7,
                                            1024), registry)

        def _apply(letta, leaseobj, who):
            router = manage_router.create_manage_router(
                client=letta, get_lock=(lambda aid: lock), lease=leaseobj,
                beings_root=beings_root, probes_root=probes_root,
                backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            return TestClient(app).post(
                f"/api/manage/agents/{who}/model/apply",
                json={"confirm_name": who, "confirm_phrase": f"MODEL {who}",
                      "model": llama})

        patches = [
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router, "_load_model_allowlist",
                              lambda: {CURRENT_MODEL, llama}),
            mock.patch.object(manage_router, "_snapshot_gate",
                              lambda *a, **k: ("conc-snap-gone", None)),
            mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", tmp / "mo.json"),
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                              tmp / "prof.json"),
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", tmp / "ov.json"),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)

            # a. the home resolves from its settings file; the file is gone
            #    when the lease is taken.
            home = _stub()
            home_lease = _MovingLease(beings_root / f"{BEING}.yaml",
                                      aside / f"{BEING}.yaml")
            ra = _apply(home, home_lease, BEING)
            gone_a = (ra.status_code, home.n_updates, home.cfg.handle,
                      home_lease.gone_inside)
            owed_a = _pending(BEING)

            # b. the file is back: the same request goes through and settles.
            rb = _apply(home, FakeLease(), BEING)
            settled_b = (home.cfg.handle, home.cfg.context_window,
                         home.cfg.max_tokens, home.cfg.temperature,
                         home.cfg.max_reasoning_tokens)
            owed_b = _pending(BEING)

            # c. a probe whose status:probe scaffold in beings_root resolved
            #    the request is a settings-file request too.
            scaf = _stub()
            scaf_lease = _MovingLease(beings_root / f"{scaffold_probe}.yaml",
                                      aside / f"{scaffold_probe}.yaml")
            rc = _apply(scaf, scaf_lease, scaffold_probe)
            gone_c = (rc.status_code, scaf.n_updates, scaf.cfg.handle,
                      scaf_lease.gone_inside)

            # d. a probe resolved from probes_root (no settings file under
            #    beings_root at all) still applies, with no marker.
            bare = _stub()
            rd = _apply(bare, FakeLease(), bare_probe)
            dd = rd.json() if rd.status_code == 200 else {}
            bare_file = (beings_root / f"{bare_probe}.yaml").exists()
    _LEAK_NEEDLES.extend([ra.text, rb.text, rc.text, rd.text])
    refusal = {"status": "refused", "name": BEING, "applied": False,
               "detail": "the being's settings file could not record the "
                         "change in progress — nothing was changed"}
    _record("gone a: a home whose settings file went missing between the "
            "preparation and the lease -> 422 (the sanitized refusal), NO "
            "Letta write, still on the old model",
            gone_a == (422, 0, CURRENT_MODEL, True) and ra.json() == refusal
            and owed_a is None,
            f"gone={gone_a} body={ra.text[:160]} owed={owed_a}")
    _record("gone b: with the file back, the same request goes through and "
            "settles (window 118000, output 8192, temperature 0.6), nothing "
            "owed",
            rb.status_code == 200
            and settled_b == (llama, 118000, 8192, 0.6, 1024)
            and owed_b is None,
            f"status={rb.status_code} body={rb.text[:160]} "
            f"settled={settled_b} owed={owed_b}")
    _record("gone c: a probe resolved from its status:probe scaffold in "
            "beings_root is held to the marker too -> 422, NO Letta write",
            gone_c == (422, 0, CURRENT_MODEL, True)
            and rc.json().get("status") == "refused",
            f"gone={gone_c} body={rc.text[:160]}")
    _record("gone d: a probe resolved from probes_root (no settings file "
            "under beings_root) still applies -> 200, swapped, "
            "manifest_recorded=false, no settings file made for it",
            rd.status_code == 200 and bare.cfg.handle == llama
            and dd.get("manifest_recorded") is False and not bare_file,
            f"status={rd.status_code} body={rd.text[:160]} "
            f"handle={bare.cfg.handle} file_made={bare_file}")


def run_swap_did_not_take() -> None:
    """Integration review I1 (second half): the swap is acknowledged but the
    being is still on its previous model. The shared post-swap step used to
    write the REQUESTED model's settings and manifest record onto whatever it
    found, and the route answered "Model changed.". Now the step refuses and
    the route says the change did not take — nothing written, the marker
    written before the swap left owed, the identical request the retry."""
    print("── I1: a swap that did not take is not settled ──")
    resp, obs, lock, lease, stub = drive("model", swap_takes=False)
    d = resp.json() if resp.status_code == 500 else {}
    rt = (obs["manifest_after"] or {}).get("runtime") or {}
    _record("I1 swap acknowledged but the live model unchanged -> 500 "
            "swap-failed (HandleMismatch), applied false, settlement owed, "
            "never 'Model changed.'",
            resp.status_code == 500 and d.get("applied") is False
            and d.get("settlement_owed") is True
            and d.get("reason") == "swap-failed (HandleMismatch)"
            and d.get("manifest_recorded") is False
            and "did not take" in (d.get("detail") or "")
            and "Model changed" not in resp.text,
            f"status={resp.status_code} body={resp.text[:300]}")
    _record("I1 … no setting written for the model the being is not on; the "
            "settings file does not name it as the being's model; its marker "
            "stays owed; lock and lease released",
            stub.agents.update_calls == []
            and stub.agents.retrieve().llm_config.handle == CURRENT_MODEL
            and rt.get("model") != TARGET_MODEL
            and (rt.get("model_pending") or {}).get("handle") == TARGET_MODEL
            and lock.locked() is False and lease.held is False,
            f"updates={stub.agents.update_calls} runtime={rt} "
            f"lock={lock.locked()} lease={lease.held}")


def run_plan_fit_warning() -> None:
    """O4-05: /model/plan warns when the being holds more in mind than the
    window it would have on the target — from the measured context size when
    the server supplies it, else a rough estimate from the message count. A
    warning only: it never blocks, and a failed check leaves the plan whole."""
    import json as _json
    from types import SimpleNamespace as _NS
    print("── O4-05 /model/plan: more in mind than the target's window holds ──")
    BIG, SMALL_API = "openai-proxy/plan-big-body", "openai/plan-small-window"

    def plan(*, measured="none", message_ids=0, registry_down=False,
             target=SMALL_API, current=BIG):
        def _models():
            if registry_down:
                raise ConnectionError("registry down")
            return [_NS(handle=SMALL_API, model=SMALL_API, max_context_window=128_000,
                        context_window=128_000, max_tokens=16_384),
                    _NS(handle=BIG, model=BIG, max_context_window=262_144,
                        context_window=262_144, max_tokens=8_192)]
        state = _NS(llm_config=_NS(handle=current, model=current,
                                   context_window=249_000, max_tokens=8_192),
                    message_ids=[f"m{i}" for i in range(message_ids)])
        stub = _NS(agents=_NS(retrieve=lambda agent_id=None: state),
                   models=_NS(list=_models))
        asked = []
        kw = {}
        if measured != "none":
            def _tokens(agent_id):
                asked.append(agent_id)
                return measured
            kw["context_tokens"] = _tokens
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _write_being(tmp / "beings", BEING)
            roster = tmp / "roster.json"
            roster.write_text(_json.dumps({
                "api_models": [{"value": SMALL_API}],
                "local_models": [{"value": BIG}]}), encoding="utf-8")
            with mock.patch.object(being_config, "BEINGS_ROOT", tmp / "beings"), \
                    mock.patch.object(manage_router.model_swap,
                                      "_MODEL_OPTIONS_PATH", roster), \
                    mock.patch.object(manage_router.model_swap,
                                      "corrected_max_output", lambda h: None), \
                    mock.patch.object(manage_router, "_load_model_allowlist",
                                      lambda: {SMALL_API, BIG}):
                router = manage_router.create_manage_router(
                    client=stub, beings_root=tmp / "beings",
                    probes_root=tmp / "probes", backups_root=tmp / "backups", **kw)
                app = FastAPI()
                app.include_router(router, prefix="/api/manage")
                resp = TestClient(app).get(
                    f"/api/manage/agents/{BEING}/model/plan", params={"model": target})
        return resp, asked

    # a. measured 170,000 in mind; the target would give 96,000 -> warned, in
    #    plain words with both numbers; still eligible (a warning, not a gate).
    r, asked = plan(measured=170_000, message_ids=40)
    d = r.json()
    w = d.get("window_warning") or ""
    _record("O4-05 a: 170,000 in mind onto a 96,000 window -> a plain warning naming "
            "both numbers and the being; the plan stays eligible",
            r.status_code == 200 and d.get("planned_window") == 96_000
            and d.get("context_estimate_tokens") == 170_000
            and d.get("context_estimate_rough") is False
            and "170,000" in w and "96,000" in w and BEING in w
            and "Compact first" in w and "estimate" not in w
            and d.get("eligible_for_live_apply") is True
            and d.get("blocking_reasons") == [], r.text[:400])
    _record("O4-05 a: the measured size was asked for by the being's own agent id, "
            "and no id reaches the response",
            asked == [AGENT_ID] and AGENT_ID not in r.text, f"{asked}")

    # b. it fits -> no warning, the numbers still shown.
    r, _ = plan(measured=50_000)
    d = r.json()
    _record("O4-05 b: 50,000 in mind fits 96,000 -> no warning",
            r.status_code == 200 and d.get("window_warning") is None
            and d.get("planned_window") == 96_000
            and d.get("context_estimate_tokens") == 50_000, r.text[:300])

    # c. no measured size (not wired, or none yet since a restart): the rough
    #    estimate from the message count, and the words say it is one.
    est = 800 * manage_router.context_weather.TOKENS_PER_MESSAGE_EST
    for tag, measured in (("not wired", "none"), ("none yet", None), ("zero", 0)):
        r, _ = plan(measured=measured, message_ids=800)
        d = r.json()
        w = d.get("window_warning") or ""
        _record(f"O4-05 c ({tag}): 800 messages -> a rough estimate, said as one",
                r.status_code == 200 and d.get("context_estimate_tokens") == est
                and d.get("context_estimate_rough") is True and est > 96_000
                and f"{est:,}" in w and "roughly" in w and "estimate" in w,
                r.text[:400])
    r, _ = plan(message_ids=100)
    _record("O4-05 c: 100 messages (a small estimate) -> no warning",
            r.status_code == 200 and r.json().get("window_warning") is None,
            r.text[:300])

    # d. the registry cannot be read -> no window, no warning, the plan whole.
    r, _ = plan(measured=170_000, registry_down=True)
    d = r.json()
    _record("O4-05 d: registry unreadable -> planned_window null, no warning, plan intact",
            r.status_code == 200 and d.get("planned_window") is None
            and d.get("window_warning") is None
            and d.get("eligible_for_live_apply") is True, r.text[:300])

    # e. switching UP to the bigger body never warns.
    r, _ = plan(measured=90_000, target=BIG, current=SMALL_API)
    d = r.json()
    _record("O4-05 e: 90,000 in mind onto the 249,000 body -> no warning",
            r.status_code == 200 and d.get("planned_window") == 249_000
            and d.get("window_warning") is None, r.text[:300])


def run_every_handler_words_unresolved() -> None:
    """Source pin: every place manage_router catches LeaseBusy also tells the
    unresolved case apart (LeaseUnresolved is a LeaseBusy subclass, so a bare
    handler would answer an interrupted turn with the 'busy, try again' line)."""
    print("── every LeaseBusy handler ──")
    lines = (SCRIPTS / "manage_router.py").read_text(encoding="utf-8").splitlines()
    sites = [i for i, ln in enumerate(lines)
             if ln.lstrip().startswith("except") and "LeaseBusy" in ln]
    bare = [i + 1 for i in sites
            if not any("LeaseUnresolved" in x for x in lines[max(0, i - 6):i + 4])]
    _record("every `except …LeaseBusy` in manage_router handles LeaseUnresolved "
            "beside it", len(sites) >= 3 and not bare,
            f"handlers={len(sites)} bare at lines {bare}")


def run_long_unsettled_turn_words() -> None:
    """The refusal's words for an interrupted turn, by how long it has waited:
    fresh -> "it clears by itself"; past five minutes that is no longer the
    whole truth, and the line says where the command is shown (the Lounge)."""
    print("── an interrupted turn: the refusal's words, fresh and long-waiting ──")
    import json
    import os
    import sqlite3
    import turn_reconcile
    import turn_store

    name = "a-being-with-a-long-name"          # 24 characters: the length bound
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "turns.sqlite3"
        store = turn_store.TurnStore(path)
        store.claim(name, "implicit", "t-stuck", "hash-t-stuck")
        store.mark_dispatched(name, "implicit", "t-stuck", owner_pid=1,
                              conversation_target="implicit",
                              dispatch_hash=turn_store.dispatch_hash("synthetic"))
        with mock.patch.dict(os.environ, {"HEARTH_TURN_STORE": str(path)}):
            fresh = json.loads(manage_router._pending_change_409(name).body)
            con = sqlite3.connect(str(path))
            con.execute("UPDATE turn_receipts SET dispatched_at = dispatched_at - 7200")
            con.commit()
            con.close()
            aged_ok = turn_reconcile.stuck_turn_notice(store, name) is not None
            old = json.loads(manage_router._pending_change_409(name).body)
    _record("an interrupted turn under five minutes old: 'It clears by itself once "
            "Letta shows that turn has ended', marked turn_unresolved",
            fresh.get("turn_unresolved") is True
            and "It clears by itself once Letta shows that turn has ended"
            in fresh.get("detail", ""), f"body={fresh}")
    d = old.get("detail", "")
    _record("the same turn two hours on: no 'clears by itself' — paused, nothing "
            "changed, and where the command is shown; one line that fits the "
            "page uncut (<= 190 characters for a 24-character name), no id",
            aged_ok and old.get("turn_unresolved") is True and old.get("applied") is False
            and "clears by itself" not in d and f"{name} is paused" in d
            and "Nothing was changed." in d
            and f"Send {name} a message in the Lounge to see the command to run." in d
            and len(d) <= 190 and "\n" not in d and "t-stuck" not in d,
            f"aged={aged_ok} len={len(d)} body={old}")


def run_unreadable_store_other_routes() -> None:
    """Kimi K3 F1 (2026-10-11): the two lease holds outside _guarded_mutation."""
    print("── turn store unreadable: Create restore point and the chat export ──")
    resp, obs, lock, lease, stub = drive("restore", lease_unreadable=True)
    d = resp.json() if resp.status_code == 409 else {}
    _record("restore point: turn store unreadable at the lease -> the same 409, "
            "nothing exported, lock released",
            resp.status_code == 409 and d.get("turn_unresolved") is True
            and d.get("detail") == UNREADABLE_DETAIL and lock.locked() is False,
            f"status={resp.status_code} body={resp.text[:200]}")
    resp, obs, lock, lease, stub = drive("export", lease_unreadable=True)
    d = resp.json() if resp.status_code == 409 else {}
    words = (f"cannot export from {BEING} yet: the house is still checking an "
             "earlier turn or change — nothing was exported")
    _record("chat export: turn store unreadable at the lease -> 409 in the export's "
            "own shape (not 500 'could not start'), nothing exported, and a "
            "second try is not told 'already running'",
            resp.status_code == 409 and d.get("exported") is False
            and d.get("error") == words and d.get("detail") == words,
            f"status={resp.status_code} body={resp.text[:200]}")
    # The conservative sentence even when a second read of the store would
    # find nothing to name: the refusal must not say "it clears by itself".
    import json
    body = json.loads(manage_router._pending_change_409(BEING, unreadable=True).body)
    _record("the unreadable refusal never reads the store again and never says "
            "'clears by itself'",
            body.get("detail") == UNREADABLE_DETAIL and body.get("turn_unresolved") is True)
    lines = (SCRIPTS / "manage_router.py").read_text(encoding="utf-8").splitlines()
    takes = [i for i, ln in enumerate(lines) if "lease.turn_lease(" in ln]
    bare = [i + 1 for i in takes
            if not any("TurnStoreUnreadable" in x for x in lines[i:i + 16])]
    _record("every place manage_router takes the lease also catches an unreadable "
            "turn store", len(takes) >= 3 and not bare,
            f"takes={len(takes)} without the catch at lines {bare}")


def run() -> None:
    run_every_handler_words_unresolved()
    run_unreadable_store_other_routes()
    run_long_unsettled_turn_words()
    run_plan_fit_warning()
    run_route("model")
    run_route("runtime")
    run_hr008()
    run_settlement_owed()
    run_killed_after_swap()
    run_manifest_gone_at_lease()
    run_swap_did_not_take()
    leaked = [b for b in _LEAK_NEEDLES if AGENT_ID in b]
    _record("leak scan (no agent_id in any response body)",
            not leaked, f"leaks={len(leaked)}")


def main() -> int:
    print("Probe — CONC-001 mutation lock + lease parity (manage_router)")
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
