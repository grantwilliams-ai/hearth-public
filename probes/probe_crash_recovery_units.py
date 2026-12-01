#!/usr/bin/env python3
"""OCT-02 crash recovery — hermetic units (no live Letta, no vault writes).

A Hearth that dies mid-turn releases its flock and loses its in-memory turn
registry while the Letta run keeps executing (probed on the installed 0.16.8,
2026-10-03: a client-side abandon — after the first event or before any — left
the run `running` to `completed`). The turn store's dispatch receipt is the
evidence that survives. These checks pin what is built on it:

  L  the turn lease refuses a being whose store records an UNRESOLVED turn
     (dispatched, run not seen to end; or an open row from before receipts, of
     unknown dispatch), as LeaseUnresolved — a LeaseBusy, so every existing
     `except LeaseBusy` refuses safely; only the reconciler may take it
     (allow_unresolved=True); a blocking waiter does not hold the flock between
     polls; an unreadable store refuses (never reads as zero); finished rows
     from before receipts never refuse
  E  every lease entry point refuses with ZERO upstream writes: a Session turn,
     an autonomous-day turn, the WBC model apply, the being-delete CLI and the
     Hands proxy (the Lounge/Telegram converse door and the profile model
     switch are pinned in scripts/test_converse_spine.py case X); each control
     (the same call once the turn is settled) proceeds
  P  every producer's receipt survives its own process being SIGKILLed after
     Letta accepted the turn
  D  the dispatcher reports the run id from the first event carrying one
     (pings included) without changing the event dicts it yields
  R  the reconciler (scripts/turn_reconcile.py) settles turns from Letta run
     evidence only: running -> still refused even past 900 s; completed -> the
     run's own assistant text read to a VERIFIED end, zero generation POSTs;
     failed/cancelled -> failed before any text is read; a run whose id was
     never recorded is adopted only on identity (its conversation, created at
     or after the stamp, carrying exactly the sent text, not another turn's
     run, matching no other open turn, nothing else active there); no proven
     run -> stays unresolved (a list miss is never proof); a 404 frees a turn
     only when nothing in its conversation is active; a legacy profile row's
     unknown thread matches nothing; Letta unreachable -> stays unresolved; a
     live owner's lease is never overridden; bounded re-checks; private logs
  S  the Steward's deliberate --cancel-stuck (typed twice; --no-being only for
     a name with no configuration AND no Letta agent; a second look before
     anything is recorded failed; an answer that arrived is kept)
  X  Cancel stuck never settles a durable hold (a compaction, a Sleeptime
     setup, a Hands change), whenever in the command it appears
  C  a cancelled Hands owner (graceful shutdown) keeps its receipt open
  W  the Hands proxy reads its own SSE events, never a byte substring; an error
     is never recorded completed
  H  an HTTP answer before any stream event: a 4xx refusal (not 408/429) is
     failed and settled; a 5xx/408/429 or a stream that ends before the run's
     stop event keeps the receipt open, on every door

Every path is redirected into a TemporaryDirectory (leases, beings, the turn
store via HEARTH_TURN_STORE). Raw ids in this file are synthetic sentinels.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
from argparse import Namespace
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
from wire_answer import send_plain, turn_post  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import turn_lease  # noqa: E402
import turn_store  # noqa: E402
from turn_store import TurnStore  # noqa: E402

_failures: list[str] = []

BEING = "recovery-fixture"
AGENT_ID = "agent-SYNTHETIC-RECOVERY-0001"
RUN_ID = "run-SYNTHETIC-RECOVERY-0001"


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _failures.append(name)


def dead_pid() -> int:
    """A pid that is certainly not running: a child that has already exited."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


@contextlib.contextmanager
def isolated():
    """A temp lease dir + turn store, wired the way production finds them."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        store_path = tmp / "state" / "turns.sqlite3"
        with mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"), \
                mock.patch.dict(os.environ, {"HEARTH_TURN_STORE": str(store_path)}):
            yield tmp, store_path


DISPATCH_TEXT = "synthetic question"


def seed_unresolved(store_path: Path, being: str = BEING, *, turn_id: str = "t-crashed",
                    run_id: str | None = RUN_ID, owner_pid: int | None = None,
                    conversation_target: str = "implicit",
                    dispatch_text: str = DISPATCH_TEXT) -> TurnStore:
    """The state a crash leaves: a dispatched turn whose owner died mid-run. The
    receipt records where the turn went (its conversation target) and a hash of
    exactly what was sent."""
    store = TurnStore(store_path, stale_after_s=900)
    store.claim(being, "implicit", turn_id, "hash-" + turn_id)
    store.mark_dispatched(being, "implicit", turn_id,
                          owner_pid=owner_pid if owner_pid is not None else dead_pid(),
                          conversation_target=conversation_target,
                          dispatch_hash=turn_store.dispatch_hash(dispatch_text))
    if run_id:
        store.record_run_id(being, "implicit", turn_id, run_id)
    return store


def try_lease(being: str = BEING, **kw):
    """Enter + exit the real lease once. Returns ("acquired", None) or the error."""
    try:
        with turn_lease.turn_lease(being, "probe", **kw):
            return "acquired", None
    except BaseException as e:   # noqa: BLE001 — the class IS the observation
        return type(e).__name__, e


# ── L: the lease seam ──────────────────────────────────────────────────────────
def section_l() -> None:
    with isolated() as (tmp, store_path):
        check("L1 no store file yet -> the lease is free (a fresh host never bricks)",
              try_lease()[0] == "acquired")
        store = seed_unresolved(store_path)
        outcome, err = try_lease()
        check("L2a an unresolved remote turn refuses the lease as LeaseUnresolved",
              outcome == "LeaseUnresolved", f"outcome={outcome}")
        check("L2b LeaseUnresolved is a LeaseBusy (every existing except refuses safely)",
              isinstance(err, turn_lease.LeaseBusy))
        check("L2c the refusal names no raw id",
              err is not None and RUN_ID not in str(err) and "run-" not in str(err))
        check("L2d the refusal leaves the flock free (no leaked hold)",
              turn_lease.lease_busy(BEING) is False)
        check("L2e the count helper agrees", turn_lease.unresolved_turns(BEING) == 1)
        check("L3 the reconciler (allow_unresolved=True) may take the lease",
              try_lease(allow_unresolved=True)[0] == "acquired")
        check("L3b another being is unaffected", try_lease("other-fixture")[0] == "acquired")

        # L4 — a blocking waiter (Sessions, the day-runner) polls WITHOUT holding
        # the flock, so the reconciler can get in, settle the turn, and the
        # waiter is then admitted inside its own timeout.
        result: dict = {}

        def waiter():
            t0 = time.monotonic()
            result["outcome"] = try_lease(blocking=True, timeout_s=6.0, poll_s=0.05)[0]
            result["waited"] = time.monotonic() - t0

        th = threading.Thread(target=waiter)
        th.start()
        time.sleep(0.3)
        reconciler_in = False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not reconciler_in:
            try:
                with turn_lease.turn_lease(BEING, "reconcile", allow_unresolved=True):
                    reconciler_in = True
                    store.resolve(BEING, "implicit", "t-crashed", state="completed",
                                  safe_status="completed", final_text="synthetic")
            except turn_lease.LeaseBusy:
                time.sleep(0.01)
        th.join(10)
        check("L4a a blocking waiter does not hold the flock between polls",
              reconciler_in)
        check("L4b once reconciled, the waiting caller is admitted in its timeout",
              result.get("outcome") == "acquired" and result.get("waited", 99) < 6.0,
              f"result={result}")
        check("L6 a settled turn no longer blocks", try_lease()[0] == "acquired")

        seed_unresolved(store_path, turn_id="t-still-running")
        t0 = time.monotonic()
        outcome = try_lease(blocking=True, timeout_s=0.4, poll_s=0.05)[0]
        check("L4c a blocking caller still refuses at its deadline while unresolved",
              outcome == "LeaseUnresolved" and time.monotonic() - t0 >= 0.35,
              f"outcome={outcome}")

    with isolated() as (tmp, store_path):
        store_path.parent.mkdir(parents=True)
        store_path.write_bytes(b"not a sqlite database" * 64)
        outcome, err = try_lease()
        check("L5a an unreadable store refuses (TurnStoreUnreadable), never proceeds",
              outcome == "TurnStoreUnreadable", f"outcome={outcome}")
        check("L5b it is NOT a LeaseBusy (the doors map it to their unprovable 503)",
              err is not None and not isinstance(err, turn_lease.LeaseBusy))
        check("L5c the flock is released after that refusal too",
              turn_lease.lease_busy(BEING) is False)

    with isolated() as (tmp, store_path):
        store_path.parent.mkdir(parents=True)
        with sqlite3.connect(store_path) as db:
            db.execute("CREATE TABLE turns (being TEXT NOT NULL, conversation_key TEXT "
                       "NOT NULL, turn_id TEXT NOT NULL, request_hash TEXT NOT NULL, "
                       "state TEXT NOT NULL, safe_status TEXT NOT NULL, message_ids TEXT, "
                       "final_text TEXT, created_at REAL NOT NULL, updated_at REAL NOT "
                       "NULL, PRIMARY KEY (being, conversation_key, turn_id))")
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (BEING, "implicit", "legacy", "h", "in_progress",
                        "turn_in_progress", None, None, time.time(), time.time()))
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                       ("other-fixture", "implicit", "legacy-done", "h", "completed",
                        "completed", "[]", "an old reply", time.time(), time.time()))
        # The old Hearth died mid-prefill, then this code was deployed while
        # Letta was still running that turn: an old in-progress row is unknown
        # dispatch, not proof of an idle being.
        outcome, err = try_lease()
        check("L8 an old Hearth's in-progress row (no receipt) refuses the lease",
              outcome == "LeaseUnresolved", f"outcome={outcome}")
        check("L8c an old Hearth's terminal row never refuses the lease",
              try_lease("other-fixture")[0] == "acquired")
        check("L8b and the lease never migrates it (read-only probe)",
              "turn_receipts" not in {r[0] for r in sqlite3.connect(store_path).execute(
                  "SELECT name FROM sqlite_master WHERE type='table'")})

    import orchestra_common as oc
    check("L7 orchestra_common re-exports LeaseUnresolved (oc.LeaseUnresolved)",
          getattr(oc, "LeaseUnresolved", None) is turn_lease.LeaseUnresolved)


# ── E: every lease entry point refuses with zero upstream writes ───────────────
class CountingCreate:
    """client.agents.messages.create stand-in: counts, never streams. The agent
    read answers a synthetic handle: a day turn reads the being's live model
    under its lease before it sends (I2), which is a read, never a POST."""

    def __init__(self):
        self.calls = 0
        outer = self

        class _Msgs:
            def create(self, **kw):
                outer.calls += 1
                raise AssertionError("an upstream generation POST was attempted")

        self.agents = types.SimpleNamespace(
            messages=_Msgs(),
            retrieve=lambda agent_id=None: types.SimpleNamespace(
                llm_config=types.SimpleNamespace(handle="synthetic/model",
                                                 model="synthetic/model")))


def settle(store: TurnStore, turn_id: str = "t-crashed") -> None:
    """What the reconciler does once Letta proves the run ended."""
    assert store.resolve(BEING, "implicit", turn_id, state="completed",
                         safe_status="completed", final_text="synthetic reply")


def entry_session() -> None:
    import orchestra_common as oc
    import run_session as rs

    def attempt(fake):
        with mock.patch.object(oc, "LEASE_WAIT_TIMEOUT_S", 0.3):
            try:
                rs.stream_turn(fake, AGENT_ID, "synthetic", "turn 1", being=BEING)
                return "returned"
            except oc.LeaseBusy as e:
                return type(e).__name__
            except AssertionError:
                return "posted"

    with isolated() as (tmp, store_path):
        store = seed_unresolved(store_path)
        fake = CountingCreate()
        outcome = attempt(fake)
        check("E1 a Session turn refuses (LeaseUnresolved) and sends nothing",
              outcome == "LeaseUnresolved" and fake.calls == 0,
              f"outcome={outcome} posts={fake.calls}")
        settle(store)
        control = CountingCreate()
        outcome = attempt(control)
        check("E1c control: once settled, the same Session turn reaches the POST",
              outcome == "posted" and control.calls == 1, f"outcome={outcome}")


def entry_day() -> None:
    import day_runtime as dr
    import orchestra_common as oc

    def attempt(fake, tmp):
        try:
            dr.do_turn(fake, BEING, AGENT_ID, "synthetic", "arrival",
                       model_handle="synthetic/model", date="2026-10-03",
                       beings_root=tmp / "beings", lease_blocking=False)
            return "returned"
        except oc.LeaseBusy as e:
            return type(e).__name__
        except AssertionError:
            return "posted"

    with isolated() as (tmp, store_path), \
            mock.patch.object(oc, "LEDGER_DIR", tmp / "ledger"):
        store = seed_unresolved(store_path)
        fake = CountingCreate()
        outcome = attempt(fake, tmp)
        check("E2 an autonomous-day turn refuses and sends nothing",
              outcome == "LeaseUnresolved" and fake.calls == 0,
              f"outcome={outcome} posts={fake.calls}")
        settle(store)
        control = CountingCreate()
        outcome = attempt(control, tmp)
        check("E2c control: once settled, the same day turn reaches the POST",
              outcome == "posted" and control.calls == 1, f"outcome={outcome}")
        check("E2d a possibly dispatched day control writes exactly one "
              "unknown-usage turn to its PRIVATE ledger",
              oc.ledger_total(BEING, "2026-10-03").get("turns") == 1)


@contextlib.contextmanager
def wbc_apply_rig(tmp: Path):
    """The real WBC model-apply route (manage_router) over the real turn lease, a
    stub Letta client and an allow-list. Yields (apply, mutations): apply()
    POSTs one model apply and returns the response."""
    import yaml
    import being_config
    import manage_router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    class _LLM:
        handle = model = "ollama/recovery-current"
        temperature, max_tokens, max_reasoning_tokens = 0.7, 4096, 1024

        def model_dump(self):
            return {"handle": self.handle, "model": self.model}

    class _Agents:
        def retrieve(self, agent_id=None):
            return types.SimpleNamespace(llm_config=_LLM(), embedding_config="emb")

        def update(self, **kw):
            raise AssertionError("a live mutation was attempted")

        def list(self):
            return []

    mutations: list = []
    beings_root = tmp / "wbc-beings"
    beings_root.mkdir(exist_ok=True)
    (beings_root / f"{BEING}.yaml").write_text(yaml.safe_dump(
        {"schema_version": 1, "status": "active", "agent_id": AGENT_ID,
         "name": BEING}), encoding="utf-8")
    lease = types.SimpleNamespace(lease_busy=turn_lease.lease_busy,
                                  turn_lease=turn_lease.turn_lease,
                                  LeaseBusy=turn_lease.LeaseBusy)
    allow = {"ollama/recovery-current", "ollama/recovery-target"}
    with mock.patch.object(being_config, "BEINGS_ROOT", beings_root), \
            mock.patch.object(manage_router, "_load_model_allowlist", lambda: allow), \
            mock.patch.object(manage_router, "_model_of",
                              lambda state: "ollama/recovery-current"), \
            mock.patch.object(manage_router.model_swap, "is_api_model",
                              lambda handle: False), \
            mock.patch.object(manage_router.model_swap, "corrected_max_output",
                              lambda handle: None), \
            mock.patch.object(manage_router.model_swap, "two_step_model_swap",
                              lambda *a, **k: mutations.append(a)):
        router = manage_router.create_manage_router(
            client=types.SimpleNamespace(agents=_Agents()), get_lock=None,
            lease=lease, beings_root=beings_root, probes_root=tmp / "wbc-probes",
            backups_root=tmp / "wbc-backups")
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        client = TestClient(app, raise_server_exceptions=False)
        body = {"confirm_name": BEING, "confirm_phrase": f"MODEL {BEING}",
                "model": "ollama/recovery-target"}

        def apply():
            return client.post(f"/api/manage/agents/{BEING}/model/apply", json=body)
        yield apply, mutations


@contextlib.contextmanager
def delete_cli_rig(tmp: Path):
    """The real being-delete CLI (being_lifecycle.cmd_delete) over the real turn
    lease, with every sink redirected into tmp. Yields (attempt, beings_dir):
    attempt() returns cmd_delete's rc or ("exit", code)."""
    import yaml
    import being_lifecycle as bl
    import probe_lifecycle as pl

    class _StubClient:
        def __init__(self, *a, **k):
            self.agents = types.SimpleNamespace(list=lambda name=None, limit=None: [])

    beings = tmp / "delete-beings"
    (beings / BEING).mkdir(parents=True)
    (beings / f"{BEING}.yaml").write_text(yaml.safe_dump(
        {"schema_version": 1, "status": "active", "agent_id": AGENT_ID,
         "name": BEING}), encoding="utf-8")
    orch = tmp / "orchestra"
    for sub in ("leases", "floor", "pauses"):
        (orch / sub).mkdir(parents=True, exist_ok=True)

    def attempt():
        try:
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                return bl.cmd_delete(Namespace(name=BEING, confirmed=True,
                                               dry_run=False, external_ack=False))
        except SystemExit as e:
            return ("exit", e.code)

    # pl.BEINGS_ROOT too: the delete path asks probe_lifecycle who else owns a
    # scaffold (scaffold_owner_names); unpatched, that lists the LIVE beings folder.
    with mock.patch.object(bl, "BEINGS_ROOT", beings), \
            mock.patch.object(pl, "BEINGS_ROOT", beings), \
            mock.patch.object(bl, "LOG_FILE", beings / "_lifecycle.log"), \
            mock.patch.object(bl, "Letta", _StubClient), \
            mock.patch.object(pl, "ORCHESTRA_ROOT", orch), \
            mock.patch.object(pl, "load_env", lambda: {
                "LETTA_BASE_URL": "http://x", "LETTA_SERVER_PASSWORD": "pw"}), \
            mock.patch.object(pl, "_get_probe_tools", lambda c, ident: []), \
            mock.patch.object(pl, "_deregister_tools", lambda *a, **k: None), \
            mock.patch.object(pl, "TURN_STORE_PATH", turn_lease.turn_store_path()):
        # ^ cmd_delete purges the home's turn-store rows (N6, 2026-10-09) through
        #   probe_lifecycle.TURN_STORE_PATH, which is bound at import: it points
        #   at the isolated store this rig's lease consults (isolated() set the
        #   environment), never at the store the process environment named.
        yield attempt, beings


def entry_model_apply() -> None:
    with isolated() as (tmp, store_path):
        store = seed_unresolved(store_path)
        with wbc_apply_rig(tmp) as (apply, mutations):
            resp = apply()
            refused_mutations = len(mutations)
            settle(store)
            apply()
        check("E3 the WBC model apply refuses 409 and mutates nothing",
              resp.status_code == 409 and refused_mutations == 0
              and resp.json().get("applied") is False,
              f"status={resp.status_code} mutations={refused_mutations}")
        check("E3b the refusal body carries no raw id", AGENT_ID not in resp.text
              and RUN_ID not in resp.text)
        check("E3c control: once settled, the same apply reaches the mutation",
              len(mutations) == 1, f"mutations={len(mutations)}")


def entry_being_delete() -> None:
    with isolated() as (tmp, store_path):
        store = seed_unresolved(store_path)
        with delete_cli_rig(tmp) as (attempt, beings):
            refused = attempt()
            untouched = (beings / BEING).exists() and (beings / f"{BEING}.yaml").exists()
            settle(store)
            control = attempt()
        check("E4 the being-delete CLI refuses (exit 2) before any destructive step",
              refused == ("exit", 2) and untouched, f"outcome={refused}")
        check("E4c control: once settled, the same delete runs to completion",
              control == 0 and not (beings / BEING).exists()
              and not (beings / f"{BEING}.yaml").exists(), f"outcome={control}")


def entry_hands_proxy() -> None:
    import letta_proxy
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    sends = []

    class FakeAsyncClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            return types.SimpleNamespace(status_code=200,
                                         json=lambda: {"agent_id": AGENT_ID})

        def build_request(self, method, url, content=None, headers=None):
            return types.SimpleNamespace(method=method, url=url)

        async def send(self, req, stream=False):
            if not turn_post(req):
                return await send_plain(self, req)
            sends.append(req.method)

            async def aiter_raw():
                yield b'data: {"message_type": "stop_reason"}\n\n'

            async def aclose():
                pass
            return types.SimpleNamespace(status_code=200, aiter_raw=aiter_raw,
                                         aclose=aclose)

        async def aclose(self):
            pass

    with isolated() as (tmp, store_path):
        store = seed_unresolved(store_path)
        lease = types.SimpleNamespace(
            resolve_being=lambda aid: BEING if aid == AGENT_ID else None,
            set_floor=lambda name: None, lease_busy=turn_lease.lease_busy,
            turn_lease=turn_lease.turn_lease, LeaseBusy=turn_lease.LeaseBusy)
        locks: dict = {}
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient):
            router = letta_proxy.create_letta_proxy_router(
                lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
                "http://up", "pw",
                agent_for_token=lambda t: {"tok-synthetic": AGENT_ID}.get(t),
                lease=lease)
            app = FastAPI()
            app.include_router(router)
            client = TestClient(app)

            def post():
                return client.post(
                    "/v1/conversations/conv-synthetic/messages",
                    content=json.dumps({"messages": [{"role": "user",
                                                      "content": "synthetic"}]}),
                    headers={"Authorization": "Bearer tok-synthetic",
                             "Content-Type": "application/json"})
            resp = post()
            refused_sends = len(sends)
            settle(store)
            control = post()
        check("E5 the Hands proxy refuses 409 and forwards nothing upstream",
              resp.status_code == 409 and refused_sends == 0,
              f"status={resp.status_code} sends={refused_sends}")
        check("E5c control: once settled, the same request is forwarded once",
              control.status_code == 200 and len(sends) == 1,
              f"status={control.status_code} sends={len(sends)}")


# ── P: every producer leaves a receipt that survives its own process's death ───
# Each child runs the REAL producer (a Session turn, an autonomous-day turn, a
# Hands request through the proxy) against a fake upstream that ACCEPTS the
# turn — its first event carries a run id — and then hangs. The parent kills
# the child with SIGKILL (no finally runs, exactly a crash), then checks that
# the being is refused everywhere until the run is reconciled.
_CHILD_PRELUDE = r'''
import asyncio, json, os, sys, time, types
from pathlib import Path
repo, leases, marker, being = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
sys.path.insert(0, str(repo / "scripts")); sys.path.insert(0, str(repo))
import turn_lease
turn_lease.LEASES_DIR = leases
RUN = "run-SYNTHETIC-CHILD-" + sys.argv[5]

class AcceptedThenHung:
    """An SDK stream whose run was accepted (a ping carries its id), then hangs."""
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def __iter__(self):
        yield types.SimpleNamespace(message_type="ping", id="p1", run_id=RUN)
        marker.write_text("accepted")
        while True:
            time.sleep(60)

# The agent read answers a synthetic handle: a day turn reads the being's live
# model under its lease before it sends (I2).
client = types.SimpleNamespace(agents=types.SimpleNamespace(
    messages=types.SimpleNamespace(create=lambda **kw: AcceptedThenHung()),
    retrieve=lambda agent_id=None: types.SimpleNamespace(
        llm_config=types.SimpleNamespace(handle="synthetic/model",
                                         model="synthetic/model"))))
'''
_CHILD = {
    "session": _CHILD_PRELUDE + r'''
import run_session
run_session.stream_turn(client, "agent-SYNTHETIC-CHILD", "a synthetic session turn",
                        "turn 1", being=being)
''',
    "day": _CHILD_PRELUDE + r'''
import day_runtime, orchestra_common
orchestra_common.append_ledger = lambda *a, **k: None   # never the live ledger
day_runtime.do_turn(client, being, "agent-SYNTHETIC-CHILD", "a synthetic day prompt",
                    "arrival", model_handle="synthetic/model", date="2026-10-03",
                    beings_root=leases.parent / "day-beings", lease_blocking=False)
''',
    "hands": _CHILD_PRELUDE + r'''
import httpx, letta_proxy, turn_store
from fastapi import FastAPI
store = turn_store.TurnStore(Path(os.environ["HEARTH_TURN_STORE"]))

class Upstream:
    status_code = 200
    async def aiter_raw(self):
        yield ('data: {"message_type":"reasoning_message","run_id":"%s"}\n\n' % RUN).encode()
        marker.write_text("accepted")
        await asyncio.sleep(3600)
    async def aclose(self): pass

class FakeAsyncClient:
    def __init__(self, *a, **k): pass
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def get(self, url, headers=None):
        return types.SimpleNamespace(status_code=200,
                                     json=lambda: {"agent_id": "agent-SYNTHETIC-CHILD"})
    def build_request(self, method, url, content=None, headers=None):
        return types.SimpleNamespace(method=method, url=url, content=content, headers=headers)
    async def send(self, req, stream=False):
        method = getattr(req, "method", "")
        url = str(getattr(req, "url", ""))
        if not (method == "POST" and url.rstrip("/").endswith("/messages")):
            body = json.dumps({"agent_id": "agent-SYNTHETIC-CHILD"}).encode()
            class _Wire:
                status_code = 200
                headers = {"content-type": "application/json"}
                async def aiter_raw(_s):
                    yield body
                async def aclose(_s):
                    return None
            return _Wire()
        return Upstream()
    async def aclose(self): pass

letta_proxy.httpx.AsyncClient = FakeAsyncClient
locks = {}
lease = types.SimpleNamespace(
    resolve_being=lambda aid: being, set_floor=lambda name: None,
    lease_busy=turn_lease.lease_busy, turn_lease=turn_lease.turn_lease,
    LeaseBusy=turn_lease.LeaseBusy,
    receipts=lambda name, **kw: turn_store.ProducerReceipt(store, name, **kw))
router = letta_proxy.create_letta_proxy_router(
    lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s, "http://up", "pw",
    agent_for_token=lambda t: {"tok-synthetic": "agent-SYNTHETIC-CHILD"}.get(t),
    lease=lease)
app = FastAPI()
app.include_router(router)

async def drive():
    body = json.dumps({"messages": [{"role": "user",
                                     "content": "a synthetic hands task"}]}).encode()
    sent = False
    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}
    async def send(message):
        pass
    path = "/v1/conversations/conv-SYNTHETIC-HANDS/messages"
    await app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
               "http_version": "1.1", "method": "POST", "scheme": "http",
               "path": path, "raw_path": path.encode(), "root_path": "",
               "query_string": b"",
               "headers": [(b"content-type", b"application/json"),
                           (b"authorization", b"Bearer tok-synthetic")],
               "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8096)},
              receive, send)

asyncio.run(drive())
''',
}


def section_p() -> None:
    import signal
    for kind in ("session", "day", "hands"):
        with isolated() as (tmp, store_path):
            TurnStore(store_path)
            marker = tmp / "accepted"
            child = subprocess.Popen(
                [sys.executable, "-c", _CHILD[kind], str(REPO), str(tmp / "leases"),
                 str(marker), BEING, kind],
                env={**os.environ, "HEARTH_TURN_STORE": str(store_path),
                     "PYTHONDONTWRITEBYTECODE": "1"},
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            deadline = time.time() + 60
            while not marker.exists() and child.poll() is None and time.time() < deadline:
                time.sleep(0.05)
            accepted = marker.exists()
            child.send_signal(signal.SIGKILL)            # a crash: no finally runs
            child.wait(15)
            err_tail = (child.stderr.read() or b"").decode("utf-8", "replace")[-300:]
            store = TurnStore(store_path)
            rows = [r for r in store.unresolved(BEING)
                    if r.conversation_key == f"producer:{kind}"]
            check(f"P1 {kind}: the turn was accepted, then its process was killed",
                  accepted, f"child stderr: {err_tail}")
            check(f"P2 {kind}: the dead process left an unresolved receipt with its "
                  "run id, and the kernel freed the lease",
                  len(rows) == 1 and rows[0].run_id == f"run-SYNTHETIC-CHILD-{kind}"
                  and turn_lease.lease_busy(BEING) is False,
                  f"rows={[(r.conversation_key, r.run_id) for r in rows]}")
            check(f"P3 {kind}: every lease taker is refused (LeaseUnresolved)",
                  try_lease()[0] == "LeaseUnresolved")
            with wbc_apply_rig(tmp) as (apply, mutations):
                resp = apply()
            check(f"P4 {kind}: a WBC model apply is refused and mutates nothing",
                  resp.status_code == 409 and not mutations,
                  f"status={resp.status_code}")
            with delete_cli_rig(tmp) as (attempt, beings):
                outcome = attempt()
            check(f"P5 {kind}: the being-delete CLI is refused before any step",
                  outcome == ("exit", 2) and (beings / BEING).exists(),
                  f"outcome={outcome}")
            letta = make_letta()
            letta.add_run(f"run-SYNTHETIC-CHILD-{kind}", "completed", created=time.time(),
                          texts=("A reply the turn store must never keep.",))
            rep = reconciler_for(store, letta).reconcile_being(BEING)
            stored = [store.status(BEING, r.conversation_key, r.turn_id) or {}
                      for r in rows]
            check(f"P6 {kind}: once its run ends, reconciliation frees the being and "
                  "stores no reply text for a producer turn",
                  rep.resolved == {"completed": 1} and try_lease()[0] == "acquired"
                  and stored and stored[0].get("state") == "completed"
                  and b"must never keep" not in store_path.read_bytes(),
                  f"report={rep} stored={stored}")


# ── D: the dispatcher reports the run id; the event dicts do not change ────────
class _SdkStream:
    def __init__(self, events):
        self._events = events

    def __enter__(self):
        return iter(self._events)

    def __exit__(self, *exc):
        return False


class _SdkClient:
    """agents.messages.create -> a canned stream. with_options() returns self, so
    a zero-retry generation client (OCT-01) drives the same fake."""

    def __init__(self, events):
        self.agents = types.SimpleNamespace(messages=types.SimpleNamespace(
            create=lambda **kw: _SdkStream(events)))

    def with_options(self, **kw):
        return self


def ev(message_type, **kw):
    return types.SimpleNamespace(message_type=message_type, **kw)


async def _drain(events, **kw):
    import letta_dispatcher as D
    out = []
    async for item in D.stream_message(_SdkClient(events), AGENT_ID, "synthetic", **kw):
        out.append(item)
    return out


def section_d() -> None:
    events = [
        ev("ping", id="p1", run_id=RUN_ID),          # 0.16.8: the FIRST run id is
        ev("assistant_message", id="m1", content="Hel", run_id=RUN_ID),  # on a ping
        ev("assistant_message", id="m1", content="lo.", run_id=RUN_ID),
        ev("stop_reason", stop_reason="end_turn"),    # carries no run id on 0.16.8
        ev("usage_statistics", prompt_tokens=1, completion_tokens=1, total_tokens=2,
           cached_input_tokens=None, cache_write_tokens=None, reasoning_tokens=None,
           context_tokens=3, step_count=1, id=None),
    ]
    seen: list = []
    at_first_yield: list = []

    async def run():
        import letta_dispatcher as D
        out = []
        async for item in D.stream_message(_SdkClient(events), AGENT_ID, "synthetic",
                                           on_run_id=seen.append):
            if not out:
                at_first_yield.append(list(seen))
            out.append(item)
        return out

    with_cb = asyncio.run(run())
    without_cb = asyncio.run(_drain(events))
    check("D1 the run id is reported once, from the first event carrying it (a ping)",
          seen == [RUN_ID] and at_first_yield == [[RUN_ID]], f"seen={seen}")
    check("D2 the yielded event dicts are identical with and without the hook",
          with_cb == without_cb)
    check("D3 no yielded dict carries the run id (it never reaches a client)",
          all("run_id" not in d and RUN_ID not in json.dumps(d) for d in with_cb))

    def boom(_rid):
        raise RuntimeError("receipt hook failed")
    check("D4 a failing hook never breaks the turn",
          asyncio.run(_drain(events, on_run_id=boom)) == without_cb)
    quiet: list = []
    asyncio.run(_drain([ev("assistant_message", id="m1", content="x"),
                        ev("stop_reason", stop_reason="end_turn")], on_run_id=quiet.append))
    check("D5 a stream with no run id never calls the hook", quiet == [])

    # OCT-02 post-landing, finding 1: the SDK YIELDS Letta's error_message (it
    # raises only for an `event: error` frame). The dispatcher still yields it
    # as a content-free "unknown" dict — and tells on_error_event it happened.
    sentinel = "ERROR-TEXT-SENTINEL-D6"
    failing = [
        ev("ping", id="p1", run_id=RUN_ID),
        ev("assistant_message", id="m1", content="an interim sentence",
           run_id=RUN_ID),
        ev("error_message", error_type="llm_error", message=sentinel,
           detail=sentinel, run_id=RUN_ID, id=None),
        ev("stop_reason", stop_reason="error"),
    ]
    calls: list = []
    try:
        hooked = asyncio.run(_drain(
            failing, on_error_event=lambda *a, **k: calls.append((a, k))))
    except TypeError as e:          # the hook does not exist yet
        hooked = f"TypeError: {type(e).__name__}"
    plain = asyncio.run(_drain(failing))
    check("D6 an error_message event calls on_error_event once, with nothing "
          "(the signal is content-free)", calls == [((), {})], f"calls={calls}")
    check("D7 the yielded dicts do not change: the error is still a content-free "
          "unknown event, and its text never crosses",
          hooked == plain
          and [d["event_type"] for d in plain]
          == ["assistant_message", "unknown", "stop_reason"]
          and plain[1]["content"] is None and sentinel not in json.dumps(plain))
    clean_calls: list = []
    try:
        asyncio.run(_drain(events, on_error_event=lambda: clean_calls.append(1)))
    except TypeError:
        clean_calls.append("no hook")
    check("D8 a stream with no error event never calls it", clean_calls == [],
          f"calls={clean_calls}")


# ── R: the reconciler settles turns from Letta run evidence only ──────────────
def make_letta():
    """The slice of the Letta SDK the reconciler reads — runs.retrieve,
    runs.list (agent_id / active / order / limit), runs.messages.list — over
    canned runs added with add_run(). Any generation POST is counted and
    refused: reconciliation never regenerates. state["down"] makes every read
    fail like a refused socket; an unknown run id raises a 404."""
    from datetime import datetime, timezone
    rows: dict = {}
    msgs: dict = {}
    state = {"down": False, "posts": 0}

    class NotFound(Exception):
        status_code = 404

    class Unreachable(Exception):
        pass

    def gate():
        if state["down"]:
            raise Unreachable("connection refused")

    class _RunMessages:
        def list(self, run_id, *, order="asc", limit=100, after=None, timeout=None):
            gate()
            state["message_reads"] = state.get("message_reads", 0) + 1
            items = list(msgs.get(run_id, []))
            if after is not None and not state.get("ignore_after"):
                ids = [m.id for m in items]
                items = items[ids.index(after) + 1:] if after in ids else []
            return types.SimpleNamespace(items=items[:limit])

    class _Runs:
        messages = _RunMessages()

        def retrieve(self, run_id, *, timeout=None):
            gate()
            if run_id not in rows:
                raise NotFound("no such run")
            return rows[run_id]

        def list(self, *, agent_id=None, active=None, order="desc", limit=50, timeout=None):
            gate()
            items = [r for r in rows.values() if r.agent_id == agent_id]
            if active:
                # The active query returns created/running rows — and any row
                # flagged `listed_active`, whose status may be missing or odd
                # (the SDK declares status Optional).
                items = [r for r in items
                         if getattr(r, "status", None) in ("created", "running")
                         or getattr(r, "listed_active", False)]
            items.sort(key=lambda r: (r.created_at.timestamp()
                                      if isinstance(r.created_at, datetime)
                                      else float("-inf")),
                       reverse=(order != "asc"))
            return types.SimpleNamespace(items=items[:limit])

    def create(**kw):
        state["posts"] += 1
        raise AssertionError("reconciliation attempted a generation POST")

    cancels: list = []

    def cancel(agent_id, run_ids=None, **kw):
        """Letta's typed cancel. state["cancel_mode"]: "cancel" (default — the
        run goes to `cancelled`, as probed on 0.16.8), "ignore" (the run keeps
        running), "vanish" (the run row disappears: a 404 afterwards) or
        "complete" (the run FINISHED with its answer before the cancel landed)."""
        gate()
        cancels.append(sorted(run_ids or []))
        mode = state.get("cancel_mode", "cancel")
        for rid in run_ids or []:
            if rid not in rows or mode == "ignore":
                continue
            if mode == "vanish":
                del rows[rid]
            elif mode == "complete":
                rows[rid].status = "completed"
            else:
                rows[rid].status = "cancelled"
        return {}

    def add_run(run_id, status, *, created, stop_reason="end_turn", texts=(),
                agent_id=AGENT_ID, conversation_id=None, user_text="synthetic question"):
        rows[run_id] = types.SimpleNamespace(
            id=run_id, agent_id=agent_id, status=status, stop_reason=stop_reason,
            conversation_id=conversation_id,
            created_at=datetime.fromtimestamp(created, tz=timezone.utc))
        items = [types.SimpleNamespace(id=f"{run_id}-u", message_type="user_message",
                                       content="[Hearth context] a synthetic note"),
                 types.SimpleNamespace(id=f"{run_id}-u2", message_type="user_message",
                                       content=user_text)]
        for i, text in enumerate(texts):
            items.append(types.SimpleNamespace(id=f"{run_id}-r{i}",
                                               message_type="reasoning_message",
                                               content="private synthetic reasoning"))
            items.append(types.SimpleNamespace(id=f"{run_id}-a{i}",
                                               message_type="assistant_message",
                                               content=text))
        msgs[run_id] = items

    def agents_list(*, name=None, **kw):
        """agents.list(name=...): the agents Letta has by that exact name
        (state["agent_names"]), the way the provisioner checks a name."""
        gate()
        return [types.SimpleNamespace(name=n) for n in state.get("agent_names", ())
                if name is None or n == name]

    letta = types.SimpleNamespace(
        runs=_Runs(), agents=types.SimpleNamespace(messages=types.SimpleNamespace(
            create=create, cancel=cancel), list=agents_list),
        add_run=add_run, rows=rows, msgs=msgs, state=state, NotFound=NotFound,
        cancels=cancels)
    return letta


def odd_status_bystander(letta, t, how):
    """A run the active query returns although its status is null (None),
    missing ("absent") or unrecognised (any other string) — in another
    conversation of the same agent."""
    letta.add_run("run-SYNTHETIC-odd-status", "running", created=t + 5,
                  conversation_id="conv-SYNTHETIC-other", user_text="other work")
    row = letta.rows["run-SYNTHETIC-odd-status"]
    row.listed_active = True
    if how == "absent":
        del row.status
    else:
        row.status = how


def reconciler_for(store, letta, **kw):
    import turn_reconcile
    return turn_reconcile.Reconciler(
        store=store, letta=letta,
        resolve_agent_id=lambda being: AGENT_ID if being == BEING else None, **kw)


def seed_aged(store_path, *, turn_id="t-crashed", run_id=RUN_ID, age_s=0.0, **kw):
    store = seed_unresolved(store_path, turn_id=turn_id, run_id=run_id, **kw)
    if age_s:
        with sqlite3.connect(store_path) as db:
            db.execute("UPDATE turns SET updated_at=updated_at-? WHERE turn_id=?",
                       (age_s, turn_id))
            db.execute("UPDATE turn_receipts SET dispatched_at=dispatched_at-? "
                       "WHERE turn_id=?", (age_s, turn_id))
    return store


def dispatched_at_any(store_path, turn_id="t-crashed") -> float:
    """The receipt's dispatch stamp, whether or not the turn is still unresolved."""
    with sqlite3.connect(store_path) as db:
        return float(db.execute("SELECT dispatched_at FROM turn_receipts WHERE turn_id=?",
                                (turn_id,)).fetchone()[0])


def dispatched_at(store, turn_id="t-crashed") -> float:
    return next(r.dispatched_at for r in store.unresolved(BEING) if r.turn_id == turn_id)


def section_r() -> None:
    import turn_reconcile

    # R1 — a slow run past the 900 s stale age: still running, still refused.
    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, age_s=2000)
        letta = make_letta()
        letta.add_run(RUN_ID, "running", created=dispatched_at(store) + 0.05)
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R1a a run still running past 900 s stays unresolved (age is not evidence)",
              rep.running == 1 and rep.pending and len(store.unresolved(BEING)) == 1,
              f"report={rep}")
        check("R1b the status still reads in progress — no stale flip",
              (store.status(BEING, "implicit", "t-crashed") or {}).get("state")
              == "in_progress")
        check("R1c and every lease taker is still refused",
              try_lease()[0] == "LeaseUnresolved")

        # R2 — the run completes: the ORIGINAL answer is recovered, nothing regenerated.
        letta.add_run(RUN_ID, "completed", created=dispatched_at(store) + 0.05,
                      texts=("First part.", "Second part."))
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        rec = store.status(BEING, "implicit", "t-crashed") or {}
        check("R2a a completed run resolves the turn with the run's assistant text",
              rep.resolved == {"completed": 1} and rec.get("state") == "completed"
              and rec.get("final_text") == "First part.\n\nSecond part.",
              f"report={rep} rec={rec.get('state')}")
        check("R2b no reasoning, user rows or Hearth notes enter the recovered text",
              "reasoning" not in (rec.get("final_text") or "")
              and "Hearth" not in (rec.get("final_text") or ""))
        check("R2c reconciliation made zero generation POSTs", letta.state["posts"] == 0)
        check("R2d once resolved the being is admitted again", try_lease()[0] == "acquired")
        lease_calls: list = []

        def watching_lease(*a, **k):
            lease_calls.append(a)
            return turn_lease.turn_lease(*a, **k)
        rep2 = reconciler_for(store, letta, lease=watching_lease).reconcile_being(BEING)
        check("R2e a second pass finds nothing to do (idempotent)",
              not rep2.pending and rep2.resolved == {} and rep2.remaining == 0)
        check("R2f with nothing unresolved a pass touches neither the lease nor Letta",
              lease_calls == [] and letta.state["posts"] == 0)

    # R3 — failed / cancelled / silent / spoke-then-failed. A run that FAILED or
    # was CANCELLED is a failed turn even if it said something first: an
    # interim "I will check that" is not the finished answer, and replaying it
    # as one would hide the failure.
    cases = [
        ("failed", "error", (), "failed", None),
        ("cancelled", "cancelled", (), "failed", None),
        ("completed", "end_turn", (), "completed", ""),
        ("completed", "max_steps", (), "completed", ""),
        ("completed", "llm_api_error", (), "failed", None),
        ("failed", "error", ("I will check that.",), "failed", None),
        ("cancelled", "cancelled", ("I will check that.",), "failed", None),
    ]
    for status, stop, texts, want_state, want_text in cases:
        with isolated() as (tmp, store_path):
            store = seed_aged(store_path)
            letta = make_letta()
            letta.add_run(RUN_ID, status, stop_reason=stop, created=dispatched_at(store),
                          texts=texts)
            reconciler_for(store, letta).reconcile_being(BEING)
            rec = store.status(BEING, "implicit", "t-crashed") or {}
            check(f"R3 run {status}/{stop}{' with text' if texts else ''} -> {want_state}",
                  rec.get("state") == want_state and rec.get("final_text") == want_text
                  and not store.unresolved(BEING), f"rec={rec}")

    # R4/R5 — the crash came before the first event: no run id recorded.
    # An empty runs listing is NOT proof the request was never accepted: Letta
    # may still be about to publish its run. The turn stays unresolved until
    # positive evidence arrives — here, a run that becomes visible only AFTER
    # the first recovery pass, and then ends.
    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, run_id=None)
        stamped_at = dispatched_at(store)
        letta = make_letta()
        first = reconciler_for(store, letta).reconcile_being(BEING)
        check("R4a an empty runs listing never clears a dispatched turn",
              first.resolved == {} and first.pending
              and len(store.unresolved(BEING)) == 1
              and try_lease()[0] == "LeaseUnresolved", f"report={first}")
        letta.add_run("run-SYNTHETIC-late", "completed",
                      created=stamped_at + 0.04, texts=("The late answer.",))
        second = reconciler_for(store, letta).reconcile_being(BEING)
        rec = store.status(BEING, "implicit", "t-crashed") or {}
        check("R4b the run published after the first pass is found and recovered",
              second.resolved == {"completed": 1} and rec.get("state") == "completed"
              and rec.get("final_text") == "The late answer."
              and try_lease()[0] == "acquired", f"report={second} rec={rec}")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, run_id=None)
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-found", "running", created=dispatched_at(store) + 0.03)
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R5a one run created after dispatch is adopted; still running -> unresolved",
              rep.running == 1 and "run-SYNTHETIC-found" in store.known_run_ids(BEING)
              and len(store.unresolved(BEING)) == 1, f"report={rep}")
        letta.add_run("run-SYNTHETIC-found", "completed", created=dispatched_at(store) + 0.03,
                      texts=("Found by time.",))
        reconciler_for(store, letta).reconcile_being(BEING)
        rec = store.status(BEING, "implicit", "t-crashed") or {}
        check("R5b the adopted run's completion recovers its text",
              rec.get("state") == "completed" and rec.get("final_text") == "Found by time.")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, run_id=None)
        prev = TurnStore(store_path)
        prev.claim(BEING, "implicit", "t-previous", "hash-prev")
        prev.mark_dispatched(BEING, "implicit", "t-previous", owner_pid=os.getpid())
        prev.record_run_id(BEING, "implicit", "t-previous", "run-SYNTHETIC-previous")
        prev.finish(BEING, "implicit", "t-previous", state="completed",
                    safe_status="completed", final_text="earlier")
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-previous", "completed",
                      created=dispatched_at(store) - 0.5, texts=("earlier",))
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R5c the previous turn's known run is never mistaken for this one "
              "(and its absence is no proof: the turn stays unresolved)",
              rep.resolved == {} and rep.unproven == 1
              and len(store.unresolved(BEING)) == 1, f"report={rep}")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, run_id=None)
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-a", "completed", created=dispatched_at(store) + 0.1,
                      texts=("one",))
        letta.add_run("run-SYNTHETIC-b", "completed", created=dispatched_at(store) + 0.2,
                      texts=("two",))
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        rec = store.status(BEING, "implicit", "t-crashed") or {}
        check("R5d two unrecorded runs since dispatch -> uncertain, never a guessed answer",
              rep.resolved == {"ambiguous": 1} and rec.get("state") == "uncertain"
              and rec.get("final_text") is None and not store.unresolved(BEING),
              f"report={rep}")

    # Codex round 3, finding 1: EVERY settlement of a turn whose run is unknown
    # waits while anything else is still running — the ambiguous one included —
    # and a full page of active runs may hide one.
    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, run_id=None)
        t = dispatched_at(store)
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-a", "completed", created=t + 0.1, texts=("one",))
        letta.add_run("run-SYNTHETIC-b", "completed", created=t + 0.2, texts=("two",))
        letta.add_run("run-SYNTHETIC-bystander-5d", "running", created=t + 1.0,
                      user_text="a different request still running")
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R5d2 two terminal identity matches beside a DIFFERENT run still "
              "active: the receipt stays unresolved (never settled as ambiguous "
              "while that run executes) and a second lease refuses",
              rep.resolved == {} and len(store.unresolved(BEING)) == 1
              and try_lease()[0] == "LeaseUnresolved", f"report={rep}")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, run_id=None)
        t = dispatched_at(store)
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-match-fp", "completed", created=t + 0.03,
                      texts=("The matching answer.",))
        for i in range(turn_reconcile.RUN_LIST_LIMIT):
            letta.add_run(f"run-SYNTHETIC-busy-{i:02d}", "running",
                          created=t - 100 - i, conversation_id="conv-SYNTHETIC-other",
                          user_text="other work")
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R5f a FULL page of active runs may hide one more: no settlement of an "
              "unknown run (the receipt stays unresolved)",
              rep.resolved == {} and len(store.unresolved(BEING)) == 1,
              f"report={rep}")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, run_id=None)
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-older-active", "running",
                      created=dispatched_at(store) - 30)
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R5e no candidate but something still active for the agent -> wait",
              rep.running == 1 and len(store.unresolved(BEING)) == 1, f"report={rep}")

    # R13 — identity, not time: a nearby run is never the answer by itself. It
    # must be in the turn's own conversation, created after the dispatch stamp,
    # and carry exactly the text that was sent.
    def identity_case(add_runs, *, target="implicit", text=DISPATCH_TEXT, passes=1):
        with isolated() as (tmp, store_path):
            store = seed_aged(store_path, run_id=None, conversation_target=target,
                              dispatch_text=text)
            stamped = dispatched_at(store)
            letta = make_letta()
            add_runs(letta, stamped)
            rep = None
            for _ in range(passes):
                rep = reconciler_for(store, letta).reconcile_being(BEING)
            rec = store.status(BEING, "implicit", "t-crashed") or {}
            return rep, rec, bool(store.unresolved(BEING)), try_lease()[0]

    rep, rec, still, lease = identity_case(
        lambda l, t: l.add_run("run-SYNTHETIC-other-thread", "completed", created=t + 0.2,
                               conversation_id=None, texts=("Another thread's reply.",)),
        target="conv-SYNTHETIC-profile-b")
    check("R13a a run in another conversation is never adopted (no wrong-thread replay)",
          rec.get("final_text") is None and still and lease == "LeaseUnresolved",
          f"report={rep} rec={rec}")
    rep, rec, still, lease = identity_case(
        lambda l, t: l.add_run("run-SYNTHETIC-prior", "completed", created=t - 0.5,
                               texts=("A reply from before the dispatch.",)))
    check("R13b an unrecorded run created BEFORE the dispatch stamp is excluded",
          rec.get("final_text") is None and still, f"report={rep} rec={rec}")
    rep, rec, still, lease = identity_case(
        lambda l, t: l.add_run("run-SYNTHETIC-other-request", "completed", created=t + 0.1,
                               user_text="a different question",
                               texts=("An answer to something else.",)))
    check("R13c a run after the stamp carrying different text is not this turn's",
          rec.get("final_text") is None and still, f"report={rep} rec={rec}")
    rep, rec, still, lease = identity_case(lambda l, t: None, passes=2)
    check("R13d crash between the stamp and the POST: no run ever, the turn stays "
          "unresolved pass after pass", still and lease == "LeaseUnresolved"
          and rep.unproven == 1, f"report={rep}")
    rep, rec, still, lease = identity_case(
        lambda l, t: l.add_run("run-SYNTHETIC-ours", "completed", created=t + 0.03,
                               conversation_id="conv-SYNTHETIC-profile-b",
                               texts=("The profile's own answer.",)),
        target="conv-SYNTHETIC-profile-b")
    check("R13e the run in the right conversation, after the stamp, with the sent "
          "text is adopted and recovered", rec.get("final_text") == "The profile's own answer."
          and not still and lease == "acquired", f"report={rep} rec={rec}")

    def match_and_bystander(l, t):
        l.add_run("run-SYNTHETIC-match", "completed", created=t + 0.03,
                  texts=("The matching answer.",))
        l.add_run("run-SYNTHETIC-bystander", "running", created=t + 1.0,
                  user_text="a different request still running")
    rep, rec, still, lease = identity_case(match_and_bystander)
    check("R13k one identity match beside ANOTHER run still active in the same "
          "conversation is not adopted: the turn waits and the being stays refused "
          "(Grok G2)", rec.get("final_text") is None and still
          and lease == "LeaseUnresolved" and rep.running == 1,
          f"report={rep} rec={rec}")

    def match_and_other_thread_active(l, t):
        l.add_run("run-SYNTHETIC-match-k2", "completed", created=t + 0.03,
                  texts=("The matching answer.",))
        l.add_run("run-SYNTHETIC-elsewhere-k2", "running", created=t + 1.0,
                  conversation_id="conv-SYNTHETIC-profile-x",
                  user_text="a profile thread's own request")
    # Codex round 3, finding 3: "exactly one match among the candidates read"
    # is not "exactly one matching run" — an incomplete search proves nothing.
    def eleven_candidates(l, t):
        for i in range(11):
            l.add_run(f"run-SYNTHETIC-cand-{i:02d}", "completed", created=t + 1 + i,
                      texts=(f"Answer {i}.",),
                      user_text=(DISPATCH_TEXT if i in (0, 10) else f"other text {i}"))
    rep, rec, still, lease = identity_case(eleven_candidates)
    check("R13l an 11th candidate past the identity budget may match too: the one "
          "match found within the budget is NOT adopted (no completed replay)",
          rec.get("final_text") is None and still and lease == "LeaseUnresolved",
          f"report={rep} rec={rec}")

    def match_beyond_first_page(l, t):
        l.add_run("run-SYNTHETIC-beyond-page", "completed", created=t + 0.5,
                  texts=("The older copy.",))
        for i in range(turn_reconcile.RUN_LIST_LIMIT):
            ours = i < 5
            l.add_run(f"run-SYNTHETIC-page-{i:02d}", "completed", created=t + 10 + i,
                      texts=(f"Page answer {i}.",),
                      conversation_id=None if ours else "conv-SYNTHETIC-other",
                      user_text=(DISPATCH_TEXT if i == 0 else f"page text {i}"))
    rep, rec, still, lease = identity_case(match_beyond_first_page)
    check("R13m a matching run beyond the first page of 50 (the listing never "
          "reached back to the stamp): the in-page match is NOT adopted",
          rec.get("final_text") is None and still and lease == "LeaseUnresolved",
          f"report={rep} rec={rec}")

    # Codex confirming pass, residual 1: a run whose response OMITS its
    # conversation_id is not the implicit conversation's explicit null — its
    # conversation is unknown, so the identity search is incomplete.
    def omitted_conversation(l, t):
        l.add_run("run-SYNTHETIC-profile-omitted", "completed", created=t + 0.03,
                  conversation_id="conv-SYNTHETIC-profile-z",
                  texts=("A profile thread's private reply.",))
        del l.rows["run-SYNTHETIC-profile-omitted"].conversation_id
    rep, rec, still, lease = identity_case(omitted_conversation)
    check("R13q a matching completed run whose response omits its conversation is "
          "not adopted for an implicit turn (no completed replay)",
          rec.get("final_text") is None and still and lease == "LeaseUnresolved",
          f"report={rep} rec={rec}")
    rep, rec, still, lease = identity_case(
        lambda l, t: l.add_run("run-SYNTHETIC-implicit-null", "completed",
                               created=t + 0.03, conversation_id=None,
                               texts=("The implicit answer.",)))
    check("R13r control: an explicit null conversation (the implicit one) is still "
          "adopted", rec.get("final_text") == "The implicit answer." and not still,
          f"report={rep} rec={rec}")
    from letta_client.types.agents.run import Run as SdkRun
    classify = getattr(turn_reconcile, "_run_conversation", None)
    base = {"id": "run-SYNTHETIC-FIELDS", "agent_id": AGENT_ID}
    answers = ((classify(SdkRun.model_validate(dict(base))) is turn_reconcile._UNKNOWN,
                classify(SdkRun.model_validate(dict(base, conversation_id=None))))
               if classify else "turn_reconcile._run_conversation is missing")
    check("R13s on the SDK's own Run model, an omitted conversation_id is UNKNOWN and "
          "an explicit null is the implicit conversation (field presence decides)",
          answers == (True, None), f"answers={answers}")

    # Codex round 4, finding 2: a relevant run whose creation time cannot be
    # read is not proven to predate the dispatch — the search is incomplete.
    got = {}
    for unreadable in (None, "not-a-time"):
        def timed_and_untimed(l, t, unreadable=unreadable):
            l.add_run("run-SYNTHETIC-timed", "completed", created=t + 0.03,
                      texts=("The timed copy.",))
            l.add_run("run-SYNTHETIC-untimed", "completed", created=t + 0.06,
                      texts=("The untimed copy.",))
            l.rows["run-SYNTHETIC-untimed"].created_at = unreadable
        rep, rec, still, lease = identity_case(timed_and_untimed)
        got[str(unreadable)] = (rep.resolved, rec.get("final_text"), still, lease)
    check("R13n two matching terminal runs, one whose creation time is missing or "
          "unreadable: no completed replay of either (the search is incomplete)",
          all(v == ({}, None, True, "LeaseUnresolved") for v in got.values()),
          f"got={got}")

    got = {}
    for how in (None, "absent", "paused"):
        def one_match_odd(l, t, how=how):
            l.add_run("run-SYNTHETIC-match-odd", "completed", created=t + 0.03,
                      texts=("The matching answer.",))
            odd_status_bystander(l, t, how)

        def two_matches_odd(l, t, how=how):
            l.add_run("run-SYNTHETIC-dup-odd-1", "completed", created=t + 0.03,
                      texts=("One copy.",))
            l.add_run("run-SYNTHETIC-dup-odd-2", "completed", created=t + 0.06,
                      texts=("Another copy.",))
            odd_status_bystander(l, t, how)
        for shape, setup in (("one match", one_match_odd),
                             ("two matches", two_matches_odd)):
            rep, rec, still, lease = identity_case(setup)
            got[(str(how), shape)] = (rep.resolved, still, lease)
    check("R13p one identity match (adoption), or two (ambiguity), while the active "
          "listing holds a row whose status is null / absent / unknown: nothing is "
          "settled, the being stays refused (Codex round 4, finding 1)",
          all(v == ({}, True, "LeaseUnresolved") for v in got.values()), f"got={got}")

    rep, rec, still, lease = identity_case(match_and_other_thread_active)
    check("R13k2 one identity match while a run in ANOTHER conversation of the same "
          "agent is still active is not adopted: one active request per agent, "
          "across conversations (Codex round 3, finding 2)",
          rec.get("final_text") is None and still and lease == "LeaseUnresolved",
          f"report={rep} rec={rec}")

    # A legacy row (no receipt) can only be identified through the old request
    # hash: the run's user text must reproduce it.
    def legacy_case(run_text):
        with isolated() as (tmp, store_path):
            store = TurnStore(store_path)
            claimed = time.time()
            with sqlite3.connect(store_path) as db:
                db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (BEING, "implicit", "t-legacy",
                            turn_reconcile.legacy_request_hashes("an old question")[1],
                            "in_progress", "turn_in_progress", None, None,
                            claimed, claimed))
            letta = make_letta()
            letta.add_run("run-SYNTHETIC-legacy", "completed", created=claimed + 0.5,
                          user_text=run_text, texts=("The old answer.",))
            reconciler_for(store, letta).reconcile_being(BEING)
            return (store.status(BEING, "implicit", "t-legacy") or {},
                    bool(store.unresolved(BEING)))
    rec, still = legacy_case("an old question")
    check("R13f a legacy row is recovered when its run's text reproduces the old hash",
          rec.get("state") == "completed" and rec.get("final_text") == "The old answer."
          and not still, f"rec={rec}")
    rec, still = legacy_case("something else entirely")
    check("R13g a legacy row whose nearby run does not match stays unresolved",
          rec.get("final_text") is None and still, f"rec={rec}")

    # A legacy PROFILE row has no record of which thread it went to: identical
    # text ("continue") is not conversation identity. Unknown stays unknown —
    # never auto-recovered, left for the Steward's deliberate --cancel-stuck.
    def legacy_profile_case(run_conversation):
        with isolated() as (tmp, store_path):
            store = TurnStore(store_path)
            claimed = time.time()
            with sqlite3.connect(store_path) as db:
                db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (BEING, "profile:p", "t-legacy-p",
                            turn_reconcile.legacy_request_hashes("continue")[1],
                            "uncertain", "turn_uncertain", None, None,
                            claimed, claimed))
            letta = make_letta()
            letta.add_run("run-SYNTHETIC-other-thread", "completed",
                          created=claimed + 0.5, user_text="continue",
                          conversation_id=run_conversation,
                          texts=("Another thread's private reply.",))
            reconciler_for(store, letta).reconcile_being(BEING)
            return (store.status(BEING, "profile:p", "t-legacy-p") or {},
                    bool(store.unresolved(BEING)), try_lease()[0])
    for label, where in (("R13i ... another profile's thread",
                          "conv-SYNTHETIC-profile-q"),
                         ("R13j ... the implicit conversation", None)):
        rec, still, lease = legacy_profile_case(where)
        check(label.replace("...", "a legacy profile row is never matched to a "
                            "same-text run in") + ": it stays unresolved and never "
              "takes that answer",
              rec.get("final_text") is None and rec.get("state") == "uncertain"
              and still and lease == "LeaseUnresolved", f"rec={rec}")

    # R15 — one run is never the result of two open turns (Codex round 2,
    # finding 4): when a candidate also matches another open turn, which one
    # it belongs to cannot be told, so neither adopts it.
    with isolated() as (tmp, store_path):
        store = TurnStore(store_path)
        claimed = time.time()
        with sqlite3.connect(store_path) as db:
            for tid in ("t-legacy-1", "t-legacy-2"):
                db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (BEING, "implicit", tid,
                            turn_reconcile.legacy_request_hashes("an old question")[1],
                            "uncertain", "turn_uncertain", None, None,
                            claimed, claimed))
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-one", "completed", created=claimed + 0.5,
                      user_text="an old question", texts=("The one answer.",))
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        done = [tid for tid in ("t-legacy-1", "t-legacy-2")
                if (store.status(BEING, "implicit", tid) or {}).get("state")
                == "completed"]
        check("R15a two open turns matching ONE run: neither adopts it (no answer "
              "certified by row order); both stay unresolved",
              done == [] and len(store.unresolved(BEING)) == 2,
              f"completed={done} report={rep}")

    with isolated() as (tmp, store_path):
        store = seed_unresolved(store_path, turn_id="t-a", run_id=None)
        seed_unresolved(store_path, turn_id="t-b", run_id=None)
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-shared", "completed",
                      created=dispatched_at_any(store_path, "t-b") + 0.5,
                      texts=("The shared answer.",))
        gate = threading.Barrier(2)

        def one_pass():
            gate.wait(timeout=5)
            reconciler_for(TurnStore(store_path), letta).reconcile_being(BEING)
        threads = [threading.Thread(target=one_pass) for _ in range(2)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=30)
        done = [tid for tid in ("t-a", "t-b")
                if (store.status(BEING, "implicit", tid) or {}).get("state")
                == "completed"]
        with sqlite3.connect(store_path) as db:
            holders = db.execute("SELECT COUNT(*) FROM turn_receipts WHERE run_id=?",
                                 ("run-SYNTHETIC-shared",)).fetchone()[0]
        check("R15b two simultaneous passes over two turns matching one run never "
              "both complete, and the run id is on at most one receipt",
              done == [] and holders <= 1, f"completed={done} holders={holders}")

    # R6/R7/R8 — Letta down; a run Letta no longer knows; a live owner.
    with isolated() as (tmp, store_path):
        store = seed_aged(store_path)
        letta = make_letta()
        letta.state["down"] = True
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R6 Letta unreachable -> stays unresolved and keeps refusing",
              rep.unreachable == 1 and rep.pending and len(store.unresolved(BEING)) == 1
              and try_lease()[0] == "LeaseUnresolved", f"report={rep}")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path)
        rep = reconciler_for(store, make_letta()).reconcile_being(BEING)
        rec = store.status(BEING, "implicit", "t-crashed") or {}
        check("R7 a recorded run Letta no longer has -> uncertain (freed, never a claim)",
              rep.resolved == {"run_missing": 1} and rec.get("state") == "uncertain"
              and not store.unresolved(BEING), f"report={rep}")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path)
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-OTHER-ACTIVE", "running",
                      created=dispatched_at(store) + 5, user_text="another request")
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R7b a recorded run id Letta answers 404 for, while another run in the "
              "same conversation is still active -> stays unresolved (a 404 alone "
              "never frees the being)",
              rep.resolved == {} and len(store.unresolved(BEING)) == 1
              and try_lease()[0] == "LeaseUnresolved", f"report={rep}")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path)
        letta = make_letta()
        letta.add_run("run-SYNTHETIC-OTHER-THREAD-ACTIVE", "running",
                      created=dispatched_at(store) + 5,
                      conversation_id="conv-SYNTHETIC-profile-x",
                      user_text="another thread's request")
        rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R7c a recorded run id Letta answers 404 for, while a run in ANOTHER "
              "conversation of the same agent is still active -> stays unresolved "
              "(the quiet check is agent-wide, Codex round 3, finding 2)",
              rep.resolved == {} and len(store.unresolved(BEING)) == 1
              and try_lease()[0] == "LeaseUnresolved", f"report={rep}")

    # Codex round 4, finding 1: a row the ACTIVE query returns is possibly
    # active unless it carries explicit terminal evidence — a null, absent or
    # unknown status never proves the agent quiet.
    got = {}
    for how in (None, "absent", "paused"):
        with isolated() as (tmp, store_path):
            store = seed_aged(store_path)
            letta = make_letta()
            odd_status_bystander(letta, dispatched_at(store), how)
            rep = reconciler_for(store, letta).reconcile_being(BEING)
            got[str(how)] = (rep.resolved, len(store.unresolved(BEING)),
                             try_lease()[0], letta.state["posts"])
    check("R7d a 404 on the recorded run while the active listing holds a row whose "
          "status is null / absent / unknown: stays unresolved, a second lease "
          "refuses, nothing is written upstream",
          all(v == ({}, 1, "LeaseUnresolved", 0) for v in got.values()), f"got={got}")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path)
        letta = make_letta()
        letta.add_run(RUN_ID, "completed", created=dispatched_at(store), texts=("x",))
        with turn_lease.turn_lease(BEING, "lounge", allow_unresolved=True):
            rep = reconciler_for(store, letta).reconcile_being(BEING)
        check("R8 while a live owner holds the lease the reconciler touches nothing",
              rep.lease_busy and len(store.unresolved(BEING)) == 1, f"report={rep}")

    # R9 — the being's manifest is unreadable: keep refusing, never guess.
    with isolated() as (tmp, store_path):
        store = seed_aged(store_path)
        rep = turn_reconcile.Reconciler(
            store=store, letta=make_letta(),
            resolve_agent_id=lambda being: None).reconcile_being(BEING)
        check("R9 no agent id for the being -> stays unresolved",
              rep.unreachable == 1 and len(store.unresolved(BEING)) == 1)

    # R11 — what the reconciler logs: names, outcomes and counts only.
    import logging
    captured: list = []

    class _Cap(logging.Handler):
        def emit(self, record):
            captured.append(record.getMessage())

    cap = _Cap()
    rlog = logging.getLogger("hearth.turn_reconcile")
    rlog.addHandler(cap)
    old_level = rlog.level
    rlog.setLevel(logging.DEBUG)
    try:
        for down in (False, True):
            with isolated() as (tmp, store_path):
                store = seed_aged(store_path)
                letta = make_letta()
                letta.add_run(RUN_ID, "completed", created=dispatched_at(store),
                              texts=("A private synthetic reply.",))
                letta.state["down"] = down
                reconciler_for(store, letta).reconcile_being(BEING)
    finally:
        rlog.removeHandler(cap)
        rlog.setLevel(old_level)
    joined = "\n".join(captured)
    check("R11 reconcile logs name the being and counts, never ids or reply text",
          captured and BEING in joined and RUN_ID not in joined and AGENT_ID not in joined
          and "private synthetic reply" not in joined, f"lines={len(captured)}")

    # R14 — "the remote run ended" is not "the answer was recovered". A live
    # owner that saw the run's stop reason but then lost the answer (a stream
    # error on the trailing usage event, a failed read-back) frees the being at
    # once — and the answer is still recovered for that same turn id.
    def ended_unrecovered(run_status="completed", texts=("The answer, recovered.",),
                          down=False):
        with isolated() as (tmp, store_path):
            store = seed_aged(store_path)
            store.finish(BEING, "implicit", "t-crashed", state="uncertain",
                         safe_status="turn_uncertain", run_ended=True)
            admitted = try_lease()[0]
            letta = make_letta()
            letta.add_run(RUN_ID, run_status, created=dispatched_at_any(store_path),
                          texts=texts)
            letta.state["down"] = down
            rep = reconciler_for(store, letta).reconcile_being(BEING)
            again = store.claim(BEING, "implicit", "t-crashed", "hash-t-crashed")
            return admitted, rep, again, store.status(BEING, "implicit", "t-crashed") or {}

    admitted, rep, again, rec = ended_unrecovered()
    check("R14a once the run's stop reason was seen the being is admitted at once",
          admitted == "acquired", f"lease={admitted}")
    check("R14b ...and the same turn id then returns the recovered answer",
          again.outcome == "completed" and again.final_text == "The answer, recovered."
          and rec.get("state") == "completed", f"claim={again} report={rep}")
    admitted, rep, again, rec = ended_unrecovered(run_status="failed")
    check("R14c an ended run that failed records the turn failed (nothing replayed)",
          rec.get("state") == "failed" and again.outcome == "existing", f"rec={rec}")
    admitted, rep, again, rec = ended_unrecovered(down=True)
    check("R14d Letta unreachable: the answer stays recoverable (the being stays free)",
          admitted == "acquired" and rec.get("state") == "uncertain" and rep.pending,
          f"report={rep} rec={rec}")

    # R12 — pagination: the recovered answer needs a VERIFIED end of the run's
    # messages. Budget exhaustion or a cursor failure leaves the result
    # unrecovered (uncertain) — never a certified prefix.
    def msg(i, kind="tool_return_message", text="synthetic tool output"):
        return types.SimpleNamespace(id=f"m-{i:05d}", message_type=kind, content=text)

    def paged_case(items, *, ignore_after=False, pages_max=None):
        with isolated() as (tmp, store_path):
            store = seed_aged(store_path)
            letta = make_letta()
            letta.add_run(RUN_ID, "completed", created=dispatched_at(store))
            letta.msgs[RUN_ID] = items
            letta.state["ignore_after"] = ignore_after
            ctx = (mock.patch.object(turn_reconcile, "MESSAGE_PAGES_MAX", pages_max)
                   if pages_max else contextlib.nullcontext())
            with ctx:
                reconciler_for(store, letta).reconcile_being(BEING)
            rec = store.status(BEING, "implicit", "t-crashed") or {}
            rec["recoverable"] = "t-crashed" in {r.turn_id for r in
                                                 store.recoverable(BEING)}
            return rec, letta.state.get("message_reads", 0), bool(store.unresolved(BEING))

    full = [msg(i) for i in range(99)] + [msg(99, "assistant_message", "the final answer")]
    rec, reads, still = paged_case(full)
    check("R12a an exactly-full last page is followed to a verified empty page",
          rec.get("state") == "completed" and rec.get("final_text") == "the final answer"
          and reads == 2 and not still, f"rec={rec} reads={reads}")
    long_run = ([msg(0, "assistant_message", "an early sentence")]
                + [msg(i) for i in range(1, 2000)]
                + [msg(2000, "assistant_message", "the final answer")])
    rec, reads, still = paged_case(long_run)
    check("R12b twenty full pages plus one: budget exhausted -> unrecovered, never "
          "the early prefix; the run's end is recorded (the being is free) but the "
          "answer stays RECOVERABLE (Codex round 3, finding 4)",
          rec.get("state") == "uncertain"
          and rec.get("final_text") is None and reads == turn_reconcile.MESSAGE_PAGES_MAX
          and not still and rec.get("recoverable"), f"rec={rec} reads={reads}")
    rec, reads, still = paged_case(long_run, pages_max=25)
    check("R12c with budget for it, the cursor walk reaches the verified end",
          rec.get("state") == "completed"
          and rec.get("final_text") == "an early sentence\n\nthe final answer",
          f"rec={rec} reads={reads}")
    rec, reads, still = paged_case(full, ignore_after=True)
    check("R12d a cursor the server ignores (the same page again) -> unrecovered "
          "and still recoverable",
          rec.get("state") == "uncertain" and rec.get("final_text") is None
          and rec.get("recoverable"), f"rec={rec} reads={reads}")
    no_cursor = [msg(i) for i in range(99)] + [types.SimpleNamespace(
        id=None, message_type="assistant_message", content="an answer")]
    rec, reads, still = paged_case(no_cursor)
    check("R12e a full page whose last row has no id (no cursor) -> unrecovered "
          "and still recoverable",
          rec.get("state") == "uncertain" and rec.get("final_text") is None
          and rec.get("recoverable"), f"rec={rec} reads={reads}")

    # Codex round 3, finding 4: two passes on the SAME store — the reading
    # problem clears, and the original answer comes back with zero generation.
    def two_passes(items, *, first_ignore_after):
        with isolated() as (tmp, store_path):
            store = seed_aged(store_path)
            letta = make_letta()
            letta.add_run(RUN_ID, "completed", created=dispatched_at(store))
            letta.msgs[RUN_ID] = items
            letta.state["ignore_after"] = first_ignore_after
            reconciler_for(store, letta).reconcile_being(BEING)
            after_first = (store.status(BEING, "implicit", "t-crashed") or {}).get("state")
            letta.state["ignore_after"] = False          # the problem has cleared
            reconciler_for(store, letta).reconcile_being(BEING)
            rec = store.status(BEING, "implicit", "t-crashed") or {}
            return after_first, rec, letta.state.get("posts", 0), try_lease()[0]
    first, rec, posts, lease = two_passes(full, first_ignore_after=True)
    check("R12f a broken cursor on the first pass, a healthy one on the next (same "
          "store): the original answer is recovered, zero generation",
          first == "uncertain" and rec.get("state") == "completed"
          and rec.get("final_text") == "the final answer" and posts == 0
          and lease == "acquired", f"first={first} rec={rec} posts={posts}")
    first, rec, posts, lease = two_passes(long_run, first_ignore_after=False)
    check("R12g a run too long for one pass's budget: a later recovery pass walks "
          "it to a verified end and recovers the whole answer",
          first == "uncertain" and rec.get("state") == "completed"
          and rec.get("final_text") == "an early sentence\n\nthe final answer"
          and posts == 0, f"first={first} rec={rec} posts={posts}")

    # R10 — the retry loop: backoff while pending, stop once settled, bounded.
    reports = [turn_reconcile.PassReport(BEING, running=1, oldest_dispatched_at=1000.0),
               turn_reconcile.PassReport(BEING, unreachable=1, oldest_dispatched_at=1000.0),
               turn_reconcile.PassReport(BEING, resolved={"completed": 1})]
    sleeps: list = []

    class Scripted:
        def reconcile_being(self, being):
            return reports.pop(0)

    async def fake_sleep(s):
        sleeps.append(s)

    final = asyncio.run(turn_reconcile.reconcile_until_settled(
        Scripted(), BEING, sleep=fake_sleep, clock=lambda: 1100.0))
    check("R10a the loop re-checks with growing delays and stops once settled",
          final.resolved == {"completed": 1} and len(sleeps) == 2
          and 0 < sleeps[0] < sleeps[1], f"sleeps={sleeps}")
    sleeps.clear()
    old = [turn_reconcile.PassReport(BEING, running=1, oldest_dispatched_at=0.0)] * 3
    asyncio.run(turn_reconcile.reconcile_until_settled(
        types.SimpleNamespace(reconcile_being=lambda b: old[0]), BEING,
        sleep=fake_sleep, clock=lambda: turn_reconcile.RECHECK_HORIZON_S + 10.0))
    check("R10b past Letta's read timeout + margin it stops polling (a refusal re-kicks)",
          sleeps == [])
    sleeps.clear()
    asyncio.run(turn_reconcile.reconcile_until_settled(
        types.SimpleNamespace(
            reconcile_being=lambda b: turn_reconcile.PassReport(BEING, lease_busy=True)),
        BEING, sleep=fake_sleep, clock=lambda: 0.0))
    check("R10c a held lease (a live owner) is retried briefly, then left to its owner",
          0 < len(sleeps) <= turn_reconcile.LEASE_BUSY_RETRIES, f"sleeps={sleeps}")


# ── S: the Steward's deliberate --cancel-stuck (never automatic) ───────────────
def section_s() -> None:
    import turn_reconcile

    def run(setup, *, confirm=BEING, agent=AGENT_ID, mode="cancel", hold=False,
            resolver=None, no_being=False, on_sleep=None):
        with isolated() as (tmp, store_path):
            store = seed_aged(store_path, run_id=None)
            letta = make_letta()
            letta.state["cancel_mode"] = mode
            stamped = dispatched_at(store)
            setup(letta, stamped)
            args = dict(store=store, letta=letta,
                        resolve_agent_id=resolver or (
                            lambda b: agent if b == BEING else None),
                        sleep=(lambda s: on_sleep(letta, stamped)) if on_sleep
                        else (lambda s: None), wait_s=0.5)
            if no_being:
                args["no_being"] = True
            try:
                if hold:
                    with turn_lease.turn_lease(BEING, "lounge", allow_unresolved=True):
                        code, lines = turn_reconcile.cancel_stuck(BEING, confirm, **args)
                else:
                    code, lines = turn_reconcile.cancel_stuck(BEING, confirm, **args)
            except TypeError as e:        # a cancel_stuck without no_being=
                code, lines = "TypeError", [str(e)]
            rec = store.status(BEING, "implicit", "t-crashed") or {}
            return (code, " ".join(lines), rec, bool(store.unresolved(BEING)),
                    letta.cancels, try_lease()[0])

    def running(l, t):
        l.add_run("run-SYNTHETIC-stuck", "running", created=t + 0.03)

    code, text, rec, still, cancels, lease = run(running, confirm="someone-else")
    check("S1 without the being's name typed twice nothing is changed",
          code == 2 and still and cancels == [] and "twice" in text, text)
    code, text, rec, still, cancels, lease = run(running, hold=True)
    check("S2 while a live turn holds the being it refuses, changing nothing",
          code == 2 and still and cancels == [], text)
    code, text, rec, still, cancels, lease = run(
        lambda l, t: l.add_run("run-SYNTHETIC-done", "completed", created=t + 0.03,
                               texts=("A finished answer.",)))
    check("S3 positive evidence settles first: no cancel when Letta already finished",
          code == 0 and cancels == [] and rec.get("state") == "completed"
          and rec.get("final_text") == "A finished answer." and lease == "acquired", text)
    code, text, rec, still, cancels, lease = run(running)
    check("S4 a stuck running run is cancelled, then the turn is recorded failed",
          code == 0 and cancels == [["run-SYNTHETIC-stuck"]]
          and rec.get("state") == "failed" and not still and lease == "acquired"
          and "Cancelled 1" in text, text)
    code, text, rec, still, cancels, lease = run(running, mode="vanish")
    check("S5 a run that vanishes after the cancel (404) counts as cancelled",
          code == 0 and rec.get("state") == "failed" and not still, text)
    code, text, rec, still, cancels, lease = run(lambda l, t: None)
    check("S6 no run to be found: settled failed on the Steward's word, nothing cancelled",
          code == 0 and cancels == [] and rec.get("state") == "failed"
          and "No Letta run could be found" in text, text)
    # S7 — a name with no configuration in the house (a deleted being, a deleted
    # probe): settled only on the Steward's explicit --no-being AND only when
    # Letta has no agent by that name (the provisioner names agents after their
    # beings), never on "no manifest" alone.
    code, text, rec, still, cancels, lease = run(lambda l, t: None, agent=None)
    check("S7 a name with no configuration is refused without --no-being: nothing "
          "changed, and the words say how to settle it deliberately",
          code == 2 and still and rec.get("state") == "in_progress"
          and "--no-being" in text and "Nothing was changed" in text, text)
    code, text, rec, still, cancels, lease = run(lambda l, t: None, agent=None,
                                                 no_being=True)
    check("S7b with --no-being, no configuration AND no Letta agent by that name: "
          "the stuck turns are settled failed, saying so",
          code == 0 and rec.get("state") == "failed" and not still
          and "no configuration" in text and "no agent" in text, text)
    code, text, rec, still, cancels, lease = run(
        lambda l, t: l.state.update(agent_names=[BEING]), agent=None, no_being=True)
    check("S7c with --no-being, but Letta still has an agent by that name: refused, "
          "nothing changed",
          code == 2 and still and rec.get("state") == "in_progress"
          and "Nothing was changed" in text, text)
    code, text, rec, still, cancels, lease = run(
        lambda l, t: l.state.update(down=True), agent=None, no_being=True)
    check("S7d with --no-being while Letta cannot be reached to check: refused, "
          "nothing changed",
          code == 1 and still and "Nothing was changed" in text, text)
    code, text, rec, still, cancels, lease = run(running, no_being=True)
    check("S7e --no-being for a being that still has a configuration is refused, "
          "nothing changed (and nothing cancelled)",
          code == 2 and still and cancels == [] and "Nothing was changed" in text, text)
    code, text, rec, still, cancels, lease = run(running, mode="ignore")
    check("S8 a run that will not stop leaves everything unsettled (and says so)",
          code == 1 and still and rec.get("state") == "in_progress"
          and "still reports 1 run" in text, text)
    check("S9 the tool's words carry no raw id", AGENT_ID not in text
          and "run-SYNTHETIC" not in text)

    # Grok G4: never settle on ONE empty snapshot, and never force "failed" over
    # a run that finished with its answer while the command waited.
    def late_run(l, t):
        if "run-SYNTHETIC-late" not in l.rows:
            l.add_run("run-SYNTHETIC-late", "running", created=t + 30.0,
                      user_text="published while the command looked")
    code, text, rec, still, cancels, lease = run(lambda l, t: None, on_sleep=late_run)
    check("S14 a run that appears on the second look (after the first active list "
          "was empty) stops the command: nothing settled, it says so",
          code == 1 and still and rec.get("state") == "in_progress"
          and "Nothing more was settled" in text, text)
    # Codex round 4, finding 3: once the agent is quiet, every remaining turn is
    # re-evaluated against current evidence before anything is forced failed.
    def cancel_stuck_case(setup, *, on_sleep=None, mode="cancel"):
        with isolated() as (tmp, store_path):
            store = seed_aged(store_path, run_id=None)
            letta = make_letta()
            letta.state["cancel_mode"] = mode
            stamped = dispatched_at(store)
            setup(letta, stamped)
            code, lines = turn_reconcile.cancel_stuck(
                BEING, BEING, store=store, letta=letta,
                resolve_agent_id=lambda b: AGENT_ID if b == BEING else None,
                sleep=(lambda s: on_sleep(letta, stamped)) if on_sleep
                else (lambda s: None), wait_s=0.5)
            rec = store.status(BEING, "implicit", "t-crashed") or {}
            return (code, " ".join(lines), rec, letta.state.get("posts", 0),
                    letta.cancels)

    def publish_completed(l, t):
        if "run-SYNTHETIC-published" not in l.rows:
            l.add_run("run-SYNTHETIC-published", "completed", created=t + 0.03,
                      texts=("The original answer, published late.",))
    code, text, rec, posts, cancels = cancel_stuck_case(lambda l, t: None,
                                                        on_sleep=publish_completed)
    check("S16 the turn's matching run, COMPLETED and published during the pause, is "
          "adopted: the original answer is recorded, nothing forced failed, zero "
          "generation", code == 0 and rec.get("state") == "completed"
          and rec.get("final_text") == "The original answer, published late."
          and posts == 0, f"code={code} rec={rec} text={text}")

    def completed_match_and_bystander(l, t):
        l.add_run("run-SYNTHETIC-match-done", "completed", created=t + 0.03,
                  texts=("The answer that was there all along.",))
        l.add_run("run-SYNTHETIC-bystander-x", "running", created=t + 1.0,
                  user_text="a different request")
    code, text, rec, posts, cancels = cancel_stuck_case(completed_match_and_bystander)
    check("S17 a completed match whose adoption a bystander blocked: once the "
          "command has cancelled that bystander, the answer is recovered, not "
          "forced failed", code == 0 and rec.get("state") == "completed"
          and rec.get("final_text") == "The answer that was there all along."
          and cancels == [["run-SYNTHETIC-bystander-x"]] and posts == 0,
          f"code={code} rec={rec} cancels={cancels} text={text}")

    def unreadable_status_stuck(l, t):
        l.add_run("run-SYNTHETIC-stuck", "running", created=t + 0.03)
        l.rows["run-SYNTHETIC-stuck"].status = None   # retrieved: status unreadable
    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, run_id="run-SYNTHETIC-stuck")
        letta = make_letta()
        unreadable_status_stuck(letta, dispatched_at(store))
        code, lines = turn_reconcile.cancel_stuck(
            BEING, BEING, store=store, letta=letta,
            resolve_agent_id=lambda b: AGENT_ID if b == BEING else None,
            sleep=lambda s: None, wait_s=0.5)
    check("S18 a stuck run whose status is unreadable is treated as possibly still "
          "running: the command cancels it before settling anything (Codex round 4, "
          "finding 1)", letta.cancels == [["run-SYNTHETIC-stuck"]],
          f"cancels={letta.cancels} code={code} lines={lines}")

    code, text, rec, still, cancels, lease = run(
        lambda l, t: l.add_run("run-SYNTHETIC-stuck", "running", created=t + 0.03,
                               texts=("An answer that arrived after all.",)),
        mode="complete")
    check("S15 a stuck run that FINISHED with its answer during the wait settles "
          "its turn from Letta's own record (completed with that answer), never "
          "forced to failed",
          code == 0 and rec.get("state") == "completed"
          and rec.get("final_text") == "An answer that arrived after all."
          and not still, f"rec={rec} text={text}")

    def unreadable_manifest(being):
        raise ValueError("synthetic: the manifest did not parse")

    code, text, rec, still, cancels, lease = run(running, resolver=unreadable_manifest)
    check("S12 a being whose configuration cannot be read is not a being with no "
          "agent: refused, nothing cancelled, the stuck turn stays unresolved",
          code == 1 and still and cancels == [] and rec.get("state") == "in_progress"
          and "Nothing was changed" in text and "No agent exists" not in text, text)

    import being_config

    def through_cli(agent_id_for, *extra, agent_names=()):
        """The real command line, with the being's manifest lookup replaced and
        `agent_names` the agents Letta has."""
        with isolated() as (tmp, store_path):
            seed_aged(store_path, run_id=None)
            letta = make_letta()
            letta.state["agent_names"] = list(agent_names)
            out = io.StringIO()
            with mock.patch.object(turn_reconcile, "_letta_client", lambda: letta), \
                    mock.patch.object(being_config, "agent_id_for", agent_id_for), \
                    contextlib.redirect_stdout(out):
                try:
                    code = turn_reconcile.main(["--cancel-stuck", BEING, "--confirm",
                                                BEING, *extra])
                except SystemExit as e:   # argparse: an option it does not know
                    code = f"exit {e.code}"
            left = len(TurnStore(store_path).unresolved(BEING))
            return code, out.getvalue(), left, letta.cancels

    def malformed(being):
        raise ValueError("synthetic: the manifest did not parse")

    def missing(being):
        raise FileNotFoundError("synthetic: no manifest for this name")

    def no_agent_id(being):
        raise KeyError("agent_id")

    code, said, left, cancels = through_cli(malformed)
    check("S13 the command reads a malformed manifest as unreadable, not as no agent: "
          "nothing is settled",
          code == 1 and left == 1 and cancels == [] and "No agent exists" not in said,
          f"code={code} left={left} said={said!r}")
    code, said, left, cancels = through_cli(missing)
    check("S13b a name with no manifest at all is NOT settled without --no-being "
          "(the command says how)",
          code == 2 and left == 1 and "--no-being" in said,
          f"code={code} left={left} said={said!r}")
    code, said, left, cancels = through_cli(missing, "--no-being")
    check("S13c with --no-being, no manifest and no Letta agent by that name, the "
          "command settles the stuck turns failed",
          code == 0 and left == 0 and "no configuration" in said,
          f"code={code} left={left} said={said!r}")
    code, said, left, cancels = through_cli(no_agent_id, "--no-being")
    check("S13d a manifest without an agent id is a configuration that cannot be "
          "used, not an absent being: refused even with --no-being",
          code in (1, 2) and left == 1, f"code={code} left={left} said={said!r}")

    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, age_s=7200)
        lines = turn_reconcile.status_lines(store)
        check("S10 --status lists the being, its count and age in plain words, no ids",
              any(BEING in line and "1 turn(s)" in line and "hour" in line
                  for line in lines)
              and not any(RUN_ID in line or AGENT_ID in line for line in lines),
              f"lines={lines}")
        # O2-02: the refusal's own words, once a turn has stayed unsettled.
        notice = getattr(turn_reconcile, "stuck_turn_notice", lambda *a, **k: None)
        old_known = notice(store, BEING) or ""
        check("S10n1 (O2-02) a turn unsettled for two hours is refused with its age, "
              "what the house's own record shows (a run was recorded) and the exact "
              "command — no ids",
              "2 hour(s) ago" in old_known
              and "The house recorded a Letta run for that turn" in old_known
              and f"--cancel-stuck {BEING} --confirm {BEING}" in old_known
              and "Nothing new was sent" in old_known
              and RUN_ID not in old_known and AGENT_ID not in old_known,
              f"notice={old_known!r}")
        # Review fix (Grok W2b #1): the notice never asks Letta, so it never
        # words what Letta shows; it does not promise the command frees the
        # being; and the whole command sits inside what a 197-character
        # surface shows (for a name of up to 10 characters).
        long_name = "abcdefghij"
        with isolated() as (_tmp2, store_path2):
            store2 = seed_aged(store_path2, age_s=3600, being=long_name)
            long_said = notice(store2, long_name) or ""
        long_end = (long_said.find(f"--confirm {long_name}")
                    + len(f"--confirm {long_name}"))
        check("S10n1b the notice claims nothing about what Letta shows, does not "
              "promise the command frees the being, says it may leave the turn "
              "running and the being paused, and names the whole command inside "
              "the first 190 characters",
              not any(w in old_known for w in (
                  "Letta still lists", "Letta shows", "Letta has not shown",
                  "waiting will not clear it", f"frees {BEING}"))
              and "stays paused" in old_known
              and "still running, nothing was settled" in old_known
              and "already checking" in old_known
              and len(long_name) == 10 and "60 minute(s) ago" in long_said
              and f"--cancel-stuck {long_name}" in long_said
              and len(f"--confirm {long_name}") < long_end <= 190,
              f"long_end={long_end} notice={old_known!r}")
        # GLUE2 item 8: a longer name pushes the command past what a
        # 197-character surface shows, so the command also stands alone.
        name24 = "a-being-with-a-long-name"
        with isolated() as (_tmp3, store_path3):
            store3 = seed_aged(store_path3, age_s=3600, being=name24)
            said24 = notice(store3, name24) or ""
        cmd_of = getattr(turn_reconcile, "stuck_turn_command", lambda b: "\0")
        cmd24 = cmd_of(name24)
        check("S10n1c the command is one named thing (stuck_turn_command): the "
              "notice carries exactly it, for a 24-character name too — where "
              "it no longer fits a 197-character surface, which is why the "
              "refusal carries it on its own",
              cmd24 == (".venv/bin/python3 scripts/turn_reconcile.py "
                        f"--cancel-stuck {name24} --confirm {name24}")
              and said24.count(cmd24) == 1
              and said24.find(cmd24) + len(cmd24) > 197
              and cmd_of(BEING) in old_known,
              f"cmd={cmd24!r} end={said24.find(cmd24) + len(cmd24)}")
        check("S10n2 a turn sent under five minutes ago keeps the ordinary "
              "'recovering' sentence (no notice), and a being with nothing "
              "waiting has none",
              notice(store, BEING, clock=lambda: time.time() - 7200 + 60) is None
              and notice(store, "nobody-waiting") is None)
    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, run_id=None, age_s=900)
        norun = getattr(turn_reconcile, "stuck_turn_notice",
                        lambda *a, **k: None)(store, BEING) or ""
        check("S10n3 a turn Letta never showed a run for (a send during Letta's "
              "start-up) says so, with the same remedy",
              "15 minute(s) ago" in norun
              and "The house never recorded a Letta run for that turn" in norun
              and "Letta shows" not in norun
              and f"--cancel-stuck {BEING} --confirm {BEING}" in norun,
              f"notice={norun!r}")
    with isolated() as (tmp, store_path):
        store = seed_aged(store_path, age_s=7200)
        lines = turn_reconcile.status_lines(store)
        try:
            gone = turn_reconcile.status_lines(store, has_configuration=lambda n: False)
        except TypeError as e:            # a status_lines without the hint
            gone = [f"TypeError: {e}"]
        check("S10b --status marks a name with no configuration (a deleted being or "
              "probe) and names the deliberate way to settle it",
              any(BEING in line and "no configuration" in line
                  and "--no-being" in line for line in gone)
              and not any("no configuration" in line for line in lines),
              f"lines={gone}")
        import probe_lifecycle
        beings_root, probes_dir = tmp / "beings", tmp / "probes"
        beings_root.mkdir()
        probes_dir.mkdir()
        (beings_root / "a-being.yaml").write_text(
            "schema_version: 1\nagent_id: agent-SYNTHETIC-A\n")
        (probes_dir / "a-probe.yaml").write_text("synthetic: probe manifest\n")
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root), \
                mock.patch.object(probe_lifecycle, "PROBES_DIR", probes_dir):
            present = getattr(turn_reconcile, "has_configuration", None)
            answers = ([present(n) for n in ("a-being", "a-probe", "long-gone")]
                       if present else "turn_reconcile.has_configuration is missing")
        check("S10c the hint's own check: a being's manifest or a live probe's counts "
              "as a configuration; only a name with neither is marked",
              answers == [True, True, False], f"answers={answers}")
        out = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "turn_reconcile.py"),
             "--cancel-stuck", BEING, "--confirm", "someone-else"],
            capture_output=True, text=True,
            env={**os.environ, "HEARTH_TURN_STORE": str(store_path)}, timeout=60)
        check("S11 the command refuses a mismatched name before touching Letta",
              out.returncode == 2 and "twice" in out.stdout
              and len(store.unresolved(BEING)) == 1, out.stdout + out.stderr[-200:])


# ── X: Cancel stuck never settles a durable hold (integration review, HIGH) ────
# A hold — an uncertain compaction, an unfinished Sleeptime setup, an
# interrupted Hands change — can be recorded after the command's opening
# checks: its first pass can settle the old turn and free the lease. Bounded:
# every hold is planted exactly once, by a fake the command calls once.
HOLD_FIELDS = {
    "compaction": lambda: {
        "id_hashes": [turn_store.mutation_field_hash(i) for i in ("m1", "m2", "m3")],
        "recent_hashes": [turn_store.mutation_field_hash(i) for i in ("m1", "m2", "m3")],
        "live_count": 3},
    "sleeptime": lambda: {"phase": "fence", "profile": "inbox_only",
                          "worker": "agent-SYNTHETIC-WORKER-0001",
                          "private_blocks": []},
    "recompile": lambda: {},
}
HOLD_WORDS = {"compaction": "compaction", "sleeptime": "Sleeptime",
              "recompile": "Hands change"}


def section_x() -> None:
    import turn_reconcile

    def holds(store):
        return [r.mutation_kind for r in store.unresolved(BEING) if r.mutation_kind]

    def case(kind, *, plant_at, first_pass_settles=False, answer_unread=False):
        with isolated() as (tmp, store_path):
            store = seed_aged(store_path, run_id=None if not answer_unread else RUN_ID)
            letta = make_letta()
            if answer_unread:
                # The old turn's run ended, but its answer cannot be read to a
                # verified end (one full page whose last row has no cursor —
                # one read, no paging): the first pass frees the being and
                # keeps the answer for later recovery. That is a change.
                letta.add_run(RUN_ID, "completed", created=dispatched_at(store))
                letta.msgs[RUN_ID] = [types.SimpleNamespace(
                    id=(f"m-{i:03d}" if i < 99 else None),
                    message_type="assistant_message", content="synthetic")
                    for i in range(100)]
            # The read the hold checks make: an unchanged buffer, no restart —
            # so no hold is ever PROVEN over.
            letta.agents.retrieve = lambda agent_id, **kw: types.SimpleNamespace(
                message_ids=["m1", "m2", "m3"], updated_at=None)
            if first_pass_settles:
                letta.add_run("run-SYNTHETIC-done", "completed",
                              created=dispatched_at(store) + 0.03,
                              texts=("The old turn's own answer.",))
            planted = []

            def plant():
                if not planted:                       # once, and only once
                    planted.append(store.begin_mutation(
                        BEING, kind=kind, fields=HOLD_FIELDS[kind]()))

            @contextlib.contextmanager
            def lease(being, holder, **kw):
                if holder == "cancel-stuck" and plant_at == "before the command's lease":
                    plant()
                with turn_lease.turn_lease(being, holder, **kw) as held:
                    yield held
                if holder == "reconcile" and plant_at == "after the first pass":
                    plant()

            def sleep(_s):
                if plant_at == "after the re-read":
                    plant()

            code, lines = turn_reconcile.cancel_stuck(
                BEING, BEING, store=store, letta=letta, lease=lease, sleep=sleep,
                resolve_agent_id=lambda b: AGENT_ID if b == BEING else None,
                wait_s=0.5)
            rec = store.status(BEING, "implicit", "t-crashed") or {}
            return (code, " ".join(lines), rec, holds(store), len(planted),
                    try_lease()[0], letta.state.get("posts", 0))

    for kind in ("compaction", "sleeptime", "recompile"):
        code, text, rec, left, planted, lease, posts = case(
            kind, plant_at="before the command's lease")
        check(f"X1 {kind}: a hold recorded between the first pass and the command's "
              "own lease is refused in plain words; the hold and the stuck turn "
              "are both untouched",
              planted == 1 and code == 2 and left == [kind]
              and rec.get("state") == "in_progress" and HOLD_WORDS[kind] in text
              and "Nothing was cancelled" in text and "free again" not in text
              and lease == "LeaseUnresolved" and posts == 0,
              f"code={code} left={left} rec={rec.get('state')} text={text}")

        code, text, rec, left, planted, lease, posts = case(
            kind, plant_at="after the first pass", first_pass_settles=True)
        check(f"X2 {kind}: the first pass settled the old turn, then the hold "
              "appeared — refused, the hold still open, and the answer says "
              "truthfully that the earlier turn was settled",
              planted == 1 and code == 2 and left == [kind]
              and rec.get("state") == "completed" and HOLD_WORDS[kind] in text
              and "settled" in text and "Nothing was changed" not in text
              and "free again" not in text and lease == "LeaseUnresolved",
              f"code={code} left={left} rec={rec.get('state')} text={text}")

        code, text, rec, left, planted, lease, posts = case(
            kind, plant_at="after the first pass", answer_unread=True)
        check(f"X2b {kind}: the first pass freed the old turn with its answer still "
              "to be recovered, then the hold appeared — refused, the hold open, "
              "and the answer never claims that nothing was changed (review round "
              "2, Sol LOW 3)",
              planted == 1 and code == 2 and left == [kind]
              and rec.get("state") == "uncertain" and HOLD_WORDS[kind] in text
              and "Nothing was changed" not in text
              and "Nothing was cancelled" in text and "free again" not in text,
              f"code={code} left={left} rec={rec.get('state')} text={text}")

        code, text, rec, left, planted, lease, posts = case(
            kind, plant_at="after the re-read")
        check(f"X3 {kind}: the last step fails stuck TURNS only — a hold present "
              "then is never settled, and the being is not called free",
              planted == 1 and code != 0 and left == [kind]
              and HOLD_WORDS[kind] in text and "free again" not in text
              and lease == "LeaseUnresolved",
              f"code={code} left={left} rec={rec.get('state')} text={text}")


# ── C: a cancelled Hands owner (graceful shutdown) keeps its receipt open ──────
# Codex round 2, finding 2: a service shutdown cancels the Hands owner task while
# its run is still going upstream (closing the connection does not stop Letta).
# The cancellation must be recorded before the finalizer classifies the receipt,
# so the being stays refused; a second cancellation landing during that cleanup
# must not turn it into "completed" either.
def section_c() -> None:
    import letta_proxy
    from fastapi import FastAPI

    accepted_frame = (b'data: {"message_type":"reasoning_message","run_id":"'
                      + RUN_ID.encode() + b'"}\n\n')

    async def scenario(store_path: Path, double_cancel: bool, *, status: int = 200,
                       chunks: tuple = (accepted_frame,)) -> dict:
        store = TurnStore(store_path)
        accepted = asyncio.Event()
        forever = asyncio.Event()          # never set: the run keeps going
        closes: list = []                  # every _Relay.close() call
        raw_lines: list = []               # every opt-in raw line (length only)
        wire: list = []                    # what the caged client was sent
        relay_close = letta_proxy._Relay.close

        def counted_close(relay):
            closes.append(1)
            return relay_close(relay)

        class Upstream:
            status_code = status

            async def aiter_raw(self):
                for chunk in chunks:
                    yield chunk
                accepted.set()
                await forever.wait()       # accepted, then no stop event

            async def aclose(self):
                pass

        class FakeAsyncClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None):
                return types.SimpleNamespace(status_code=200,
                                             json=lambda: {"agent_id": AGENT_ID})

            def build_request(self, method, url, content=None, headers=None):
                return types.SimpleNamespace(method=method, url=url)

            async def send(self, req, stream=False):
                if not turn_post(req):
                    return await send_plain(self, req)
                return Upstream()

            async def aclose(self):
                pass

        class SlowReceipt(turn_store.ProducerReceipt):
            def finish(self, *a, **k):
                time.sleep(0.3)            # the second cancellation lands meanwhile
                return super().finish(*a, **k)

        factory = SlowReceipt if double_cancel else turn_store.ProducerReceipt
        lease = types.SimpleNamespace(
            resolve_being=lambda aid: BEING if aid == AGENT_ID else None,
            set_floor=lambda name: None, lease_busy=turn_lease.lease_busy,
            turn_lease=turn_lease.turn_lease, LeaseBusy=turn_lease.LeaseBusy,
            receipts=lambda name, **kw: factory(store, name, **kw))
        locks: dict = {}
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient), \
                mock.patch.object(letta_proxy.logger, "disabled", True), \
                mock.patch.object(letta_proxy._Relay, "close", counted_close), \
                mock.patch.object(letta_proxy, "_upstream_raw",
                                  lambda ref, raw: raw_lines.append(len(raw or b""))):
            router = letta_proxy.create_letta_proxy_router(
                lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
                "http://up", "pw",
                agent_for_token=lambda t: {"tok-synthetic": AGENT_ID}.get(t),
                lease=lease)
            app = FastAPI()
            app.include_router(router)
            body = json.dumps({"messages": [{"role": "user",
                                             "content": "a synthetic hands task"}]}).encode()
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await forever.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message.get("type") == "http.response.body":
                    wire.append(message.get("body", b""))

            path = "/v1/conversations/conv-synthetic/messages"
            request = asyncio.create_task(app(
                {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": path, "raw_path": path.encode(), "root_path": "",
                 "query_string": b"",
                 "headers": [(b"content-type", b"application/json"),
                             (b"authorization", b"Bearer tok-synthetic")],
                 "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8096)},
                receive, send))
            await asyncio.wait_for(accepted.wait(), 5)
            owner = next(t for t in asyncio.all_tasks()
                         if getattr(t.get_coro(), "__qualname__", "")
                         .endswith("_own_stream"))
            owner.cancel()                 # graceful shutdown of the owner
            if double_cancel:
                await asyncio.sleep(0.1)   # the finalizer is writing the receipt now
                owner.cancel()
            await asyncio.wait({owner}, timeout=5)
            propagated = owner.done() and owner.cancelled()
            await asyncio.wait({request}, timeout=5)
            if not request.done():
                request.cancel()
        for _ in range(100):               # a slow receipt write may still be landing
            with sqlite3.connect(store_path) as db:
                states = [r[0] for r in db.execute(
                    "SELECT state FROM turns WHERE being=?", (BEING,))]
            if states and states != ["in_progress"]:
                break
            await asyncio.sleep(0.05)
        return {"states": states, "unresolved": len(store.unresolved(BEING)),
                "propagated": propagated, "closes": len(closes),
                "raw_lines": len(raw_lines), "wire": b"".join(wire)}

    for label, double in (("C1 a cancelled Hands owner (graceful shutdown, after "
                           "the run was accepted, before its stop) keeps the "
                           "receipt open: the being is refused", False),
                          ("C2 a second cancellation during the cleanup cannot turn "
                           "it into completed", True)):
        with isolated() as (tmp, store_path):
            got = asyncio.run(scenario(store_path, double))
            got["lease"] = try_lease()[0]
        check(label, got["states"] == ["uncertain"] and got["unresolved"] == 1
              and got["lease"] == "LeaseUnresolved" and got["propagated"],
              f"got={got}")

    # OCT-02 post-landing, finding 3: a cancellation re-raised from the drain
    # skipped the relay's finalizer — a frame cut off mid-way was dropped
    # silently instead of becoming its content-free error frame and bounded
    # diagnostic, and a cancelled error-answer drain skipped its captured-body
    # line. The relay is closed exactly once on every exit, before _END; the
    # cancellation still propagates and the receipt stays open.
    secret = b"PARTIAL-FRAME-SENTINEL-c3"
    cut = b'data: {"message_type":"assistant_message","content":"' + secret
    with isolated() as (tmp, store_path):
        got = asyncio.run(scenario(store_path, False,
                                   chunks=(accepted_frame, cut)))
        got["lease"] = try_lease()[0]
    check("C3 a Hands owner cancelled after a ping and part of the next frame closes "
          "its relay exactly once: the client gets the content-free truncated-frame "
          "error, never the partial bytes; the cancellation propagates and the "
          "receipt stays open",
          got["closes"] == 1 and got["raw_lines"] == 1
          and b"event: error" in got["wire"] and b"(ref: " in got["wire"]
          and secret not in got["wire"] and got["propagated"]
          and got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["lease"] == "LeaseUnresolved",
          f"got={ {k: v for k, v in got.items() if k != 'wire'} } "
          f"wire={got['wire'][-160:]!r}")
    with isolated() as (tmp, store_path):
        got = asyncio.run(scenario(store_path, False, status=500,
                                   chunks=(b'{"detail": "synthetic upstream ans',)))
        got["lease"] = try_lease()[0]
    check("C4 a Hands owner cancelled while draining an upstream ERROR answer still "
          "finalizes its relay once (the captured body's opt-in raw line); the "
          "cancellation propagates and the receipt stays open",
          got["closes"] == 1 and got["raw_lines"] == 1 and got["propagated"]
          and got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["lease"] == "LeaseUnresolved",
          f"got={ {k: v for k, v in got.items() if k != 'wire'} }")
    with isolated() as (tmp, store_path):
        got = asyncio.run(scenario(store_path, True,
                                   chunks=(accepted_frame, cut)))
    check("C5 a second cancellation during the cleanup still leaves exactly one "
          "relay close", got["closes"] == 1 and got["states"] == ["uncertain"],
          f"got={ {k: v for k, v in got.items() if k != 'wire'} }")


# ── W: the Hands proxy reads its own events, never a substring (Grok G1) ──────
# Codex confirming pass, finding 2: the stream OWNER is an independent task —
# for an upstream error answer it is still draining after the response has
# gone — so a test samples nothing until that task has FINISHED. A bare
# TestClient(app).post() tears its event loop down when the request returns
# (cancelling a draining owner), and a lease reading is never a completion
# signal (LeaseUnresolved can read a receipt still in progress).
_HANDS_SAMPLES = {"sampled": 0, "unfinished": []}


def owners_finished(client, timeout: float = 10.0) -> bool:
    """Inside the TestClient's OWN event loop (its portal, held open by the
    caller's `with`): wait until every Hands stream-owner task has finished."""
    async def wait() -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            owners = [t for t in asyncio.all_tasks()
                      if getattr(t.get_coro(), "__qualname__", "")
                      .endswith("_own_stream")]
            if not owners:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.wait(owners, timeout=deadline - loop.time())
    return client.portal.call(wait)


def hands_turn(status: int, chunks: list, then: BaseException | None = None, *,
               drain_delay: float = 0.0) -> dict:
    """One Hands request through the REAL proxy with REAL receipts and the real
    lease: the upstream answers `status`, streams `chunks`, waits `drain_delay`
    seconds, then raises `then` (or ends cleanly). Returns what the receipt and
    the lease say afterwards, and whether the upstream body was drained to its
    end."""
    import letta_proxy
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    sends: list = []
    drained: list = []

    class Upstream:
        status_code = status

        async def aiter_raw(self):
            for chunk in chunks:
                yield chunk
            if drain_delay:
                await asyncio.sleep(drain_delay)
            if then is not None:
                raise then
            drained.append(True)

        async def aclose(self):
            pass

    class FakeAsyncClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            return types.SimpleNamespace(status_code=200,
                                         json=lambda: {"agent_id": AGENT_ID})

        def build_request(self, method, url, content=None, headers=None):
            return types.SimpleNamespace(method=method, url=url)

        async def send(self, req, stream=False):
            if not turn_post(req):
                return await send_plain(self, req)
            sends.append(req.method)
            return Upstream()

        async def aclose(self):
            pass

    with isolated() as (tmp, store_path):
        store = TurnStore(store_path)
        lease = types.SimpleNamespace(
            resolve_being=lambda aid: BEING if aid == AGENT_ID else None,
            set_floor=lambda name: None, lease_busy=turn_lease.lease_busy,
            turn_lease=turn_lease.turn_lease, LeaseBusy=turn_lease.LeaseBusy,
            receipts=lambda name, **kw: turn_store.ProducerReceipt(store, name, **kw))
        locks: dict = {}
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", FakeAsyncClient), \
                mock.patch.object(letta_proxy.logger, "disabled", True):
            router = letta_proxy.create_letta_proxy_router(
                lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
                "http://up", "pw",
                agent_for_token=lambda t: {"tok-synthetic": AGENT_ID}.get(t),
                lease=lease)
            app = FastAPI()
            app.include_router(router)
            with TestClient(app) as client:    # its event loop outlives the owner
                client.post(
                    "/v1/conversations/conv-synthetic/messages",
                    content=json.dumps({"messages": [{"role": "user",
                                                      "content": "synthetic"}]}),
                    headers={"Authorization": "Bearer tok-synthetic",
                             "Content-Type": "application/json"})
                owner_done = owners_finished(client)
            _HANDS_SAMPLES["sampled"] += 1
            if not owner_done:
                _HANDS_SAMPLES["unfinished"].append(status)
            admitted = try_lease()[0]          # a reading, AFTER the owner ended
        with sqlite3.connect(store_path) as db:
            states = [r[0] for r in db.execute(
                "SELECT state FROM turns WHERE being=?", (BEING,))]
        return {"states": states, "unresolved": len(store.unresolved(BEING)),
                "lease": admitted, "posts": len(sends),
                "run_ids": set(store.known_run_ids(BEING)),
                "drained": bool(drained), "owner_done": owner_done}


def section_w() -> None:
    import httpx
    rid = RUN_ID.encode()
    # A tool return carrying, in a NESTED object, the very key/value pair the
    # old byte scan latched on — valid JSON, but not this stream's stop event.
    tool = (b'data: {"message_type":"tool_return_message","run_id":"' + rid + b'",'
            b'"tool_return":{"echo":{"message_type":"stop_reason"}}}\n\n')
    stop = b'data: {"message_type":"stop_reason","stop_reason":"end_turn"}\n\n'
    got = hands_turn(200, [tool], then=httpx.ReadTimeout("synthetic idle timeout"))
    check("W1 a tool event that merely contains the stop text, then an idle "
          "timeout: the receipt stays open, a fresh lease is refused, and no second "
          "POST went out", got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["lease"] == "LeaseUnresolved" and got["posts"] == 1, f"got={got}")
    got = hands_turn(200, [tool, stop], then=RuntimeError("synthetic break after stop"))
    check("W2 a stream error after the run's own stop event stays unresolved "
          "(an error is never recorded completed)",
          got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["lease"] == "LeaseUnresolved", f"got={got}")
    body = (b'upstream failure: {"run_id":"run-SYNTHETIC-QUOTED-0001",'
            b'"message_type":"stop_reason"}')
    got = hands_turn(500, [body])
    check("W3 a 5xx error body quoting a run id and the stop text is never read: "
          "no run id recorded, the receipt stays open",
          got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["run_ids"] == set(), f"got={got}")
    got = hands_turn(200, [tool, stop[:25], stop[25:]])
    check("W4 control: the run's own stop event, even split across chunks, "
          "completes the turn and the event's own run id is recorded",
          got["states"] == ["completed"] and got["unresolved"] == 0
          and got["lease"] == "acquired" and got["run_ids"] == {RUN_ID}, f"got={got}")
    # OCT-02 post-landing finding 2: the receipt's evidence comes from the SAME
    # splitter and classifier that sanitize what the client is relayed (D's
    # _ErrorFrameFilter), taken from each ORIGINAL complete frame before it is
    # rewritten — so it can never depend on how the transport divided the bytes,
    # nor disagree with the relay. (Rounds 4-6 pinned the watcher's own splitter
    # and its size bound; with one shared splitter there is one parse per frame,
    # D's, and these checks pin chunk-invariance and the remainder rule.)
    import letta_proxy
    big = (b'data: {"message_type":"stop_reason","stop_reason":"end_turn","pad":"'
           + b"x" * (2 * 1024 * 1024) + b'"}\n\n')
    normal_stop = b'data: {"message_type":"stop_reason","stop_reason":"end_turn"}\n\n'

    def in_pieces(data):
        return [data[i:i + 65536] for i in range(0, len(data), 65536)]

    def evidence(chunks):
        """(stop seen, run id, error seen) from the shared splitter."""
        w = letta_proxy._StreamWatch()
        f = letta_proxy._ErrorFrameFilter("synthetic", observer=w)
        for chunk in chunks:
            f.feed(chunk)
        f.close()
        return w.stop_seen, w.run_id, w.error_seen
    with mock.patch.object(letta_proxy.logger, "disabled", True):
        whole, pieces = evidence([big]), evidence(in_pieces(big))
        check("W6 a large stop frame gives the same evidence in one chunk or in "
              "64 KiB pieces (the shared splitter is chunk-invariant)",
              whole == pieces == (True, None, False),
              f"one chunk={whole} pieces={pieces}")
        whole, pieces = (evidence([big, normal_stop]),
                         evidence(in_pieces(big) + [normal_stop]))
        check("W7 after a large frame, a later normal stop is recognised, in both "
              "chunkings", whole == pieces and whole[0] is True,
              f"one chunk={whole} pieces={pieces}")
        tail = big[:-2]                  # the last frame, without its blank line
        whole, pieces = evidence([tail]), evidence(in_pieces(tail))
        check("W8 an unterminated final frame is NEVER stop evidence (an error, in "
              "both chunkings)", whole == pieces == (False, None, True),
              f"one chunk={whole} pieces={pieces}")
        big_lf = (b'data: {"message_type":"tool_return_message","run_id":'
                  b'"run-SYNTHETIC-LARGE-FRAME","pad":"' + b"x" * (2 * 1024 * 1024)
                  + b'"}\n\n')
        big_crlf = big_lf[:-2] + b"\r\n\r\n"
        big_cr = big_lf[:-2] + b"\r\r"
        normal_crlf = normal_stop[:-2] + b"\r\n\r\n"
        normal_cr = normal_stop[:-2] + b"\r\r"
        unsplit = {"lf": evidence([big_lf + normal_stop]),
                   "crlf": evidence([big_crlf + normal_crlf]),
                   "cr": evidence([big_cr + normal_cr])}
        lf_cut = evidence([big_lf[:-1], big_lf[-1:] + normal_stop])
        check("W9 a frame cut inside its final LF/LF delimiter gives the same "
              "evidence as unsplit (the next normal stop recognised)",
              lf_cut == unsplit["lf"] and lf_cut[0] is True,
              f"cut={lf_cut} unsplit={unsplit['lf']}")
        cuts = {f"crlf-{k}": evidence([big_crlf[:-k], big_crlf[-k:] + normal_crlf])
                for k in (1, 2, 3)}
        cuts.update({f"cr-{k}": evidence([big_cr[:-k], big_cr[-k:] + normal_cr])
                     for k in (1, 2)})
        check("W10 the same for every cut inside a CRLF/CRLF or CR/CR delimiter",
              all(v == unsplit[k.split("-")[0]] and v[0] is True
                  for k, v in cuts.items()), f"got={cuts} unsplit={unsplit}")

    ping = b'data: {"message_type":"ping","id":"ping-1","run_id":"' + rid + b'"}\n\n'
    got = hands_turn(200, [ping])
    check("W5 a 200 stream that ends cleanly after the run was accepted, before "
          "its stop event, keeps the receipt open: the being is refused (Codex "
          "round 2, finding 1)",
          got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["lease"] == "LeaseUnresolved" and got["run_ids"] == {RUN_ID},
          f"got={got}")

    # Codex's reproductions through the real proxy route, receipts and lease.
    ping_cr = b'data: {"message_type":"ping","run_id":"' + rid + b'"}\r\r'
    stop_cr = b'data: {"message_type":"stop_reason","stop_reason":"end_turn"}\r\r'
    got = hands_turn(200, [ping_cr, stop_cr])
    check("W11 lone-CR delimiters (valid SSE, relayed by the filter): the run id is "
          "recorded and the stop completes the turn, as the client saw it",
          got["states"] == ["completed"] and got["unresolved"] == 0
          and got["run_ids"] == {RUN_ID} and got["lease"] == "acquired",
          f"got={got}")
    unterminated = b'data: {"message_type":"stop_reason","stop_reason":"end_turn"}\n'
    got = hands_turn(200, [ping, unterminated])
    check("W12 an unterminated final stop frame (the filter withholds it as an "
          "error) is never stop evidence: the receipt stays open",
          got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["lease"] == "LeaseUnresolved", f"got={got}")
    error_labelled = (b'event: error\ndata: {"message_type":"stop_reason",'
                      b'"stop_reason":"end_turn"}\n\n')
    got = hands_turn(200, [ping, error_labelled])
    check("W13 an `event: error` frame whose JSON says stop_reason (the filter "
          "rebuilds it as an error) is never a genuine stop: the receipt stays open",
          got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["lease"] == "LeaseUnresolved", f"got={got}")
    # Codex: watching the REWRITTEN bytes could lose the original run identity.
    # An error frame is never stop evidence, but its run id in Letta's own form
    # (the one value of it the client is relayed) still identifies the run.
    letta_form = "run-00000000-0000-4000-8000-00000000000a"
    err = (b'data: {"message_type":"error_message","error_type":"llm_error",'
           b'"message":"synthetic upstream failure","run_id":"'
           + letta_form.encode() + b'"}\n\n')
    got = hands_turn(200, [err])
    check("W13b an error frame is never stop evidence, but the run id it carries in "
          "Letta's own form is kept for the reconciler",
          got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["run_ids"] == {letta_form}, f"got={got}")
    err_foreign = (b'data: {"message_type":"error_message",'
                   b'"run_id":"run-SYNTHETIC-NOT-LETTA-FORM"}\n\n')
    got = hands_turn(200, [err_foreign])
    check("W13c an error frame's run id in any other form is never copied",
          got["states"] == ["uncertain"] and got["run_ids"] == set(),
          f"got={got}")

    # OCT-02 post-landing, finding 1: a run's failure conveyed as stream EVENTS
    # — Letta's error_message frame, or a stop whose value Letta records as a
    # failed or cancelled run — never completes a Hands turn, whatever came
    # before it. The client is relayed the sanitized error; the receipt stays
    # open for the reconciler.
    interim = (b'data: {"message_type":"assistant_message","id":"m1","run_id":"'
               + rid + b'","content":"an interim sentence"}\n\n')
    error_frame = (b'data: {"message_type":"error_message","error_type":"llm_error",'
                   b'"message":"synthetic upstream failure","run_id":"' + rid
                   + b'"}\n\n')

    def stop_with(value):
        return (b'data: {"message_type":"stop_reason","stop_reason":"'
                + value.encode() + b'"}\n\n')
    got = hands_turn(200, [ping, interim, error_frame, stop_with("error")])
    check("W14 Codex's shape on the Hands wire - interim text, an error_message "
          "frame, a stop of `error`, a clean end - keeps the receipt open: the "
          "being is refused, the run id kept for the reconciler",
          got["states"] == ["uncertain"] and got["unresolved"] == 1
          and got["lease"] == "LeaseUnresolved" and got["run_ids"] == {RUN_ID},
          f"got={got}")
    failing = {v: hands_turn(200, [ping, interim, stop_with(v)])
               for v in ("cancelled", "error", "llm_api_error",
                         "max_tokens_exceeded")}
    bad = {v: (g["states"], g["unresolved"]) for v, g in failing.items()
           if not (g["states"] == ["uncertain"] and g["unresolved"] == 1)}
    check("W14b a stop whose value Letta records as a failed or cancelled run "
          "keeps the receipt open, with no error frame at all", not bad,
          f"bad={bad}")
    done = {v: hands_turn(200, [ping, stop_with(v)])
            for v in ("end_turn", "max_steps", "tool_rule", "requires_approval")}
    bad = {v: (g["states"], g["unresolved"]) for v, g in done.items()
           if not (g["states"] == ["completed"] and g["unresolved"] == 0)}
    check("W14c each stop Letta records as a completed run completes the turn "
          "(control)", not bad, f"bad={bad}")
    got = hands_turn(200, [ping, error_frame, stop_with("end_turn")])
    check("W14d an error frame blocks completion even when the stop that follows "
          "says end_turn", got["states"] == ["uncertain"] and got["unresolved"] == 1,
          f"got={got}")
    later_ok = {first: hands_turn(200, [ping, interim, stop_with(first),
                                        stop_with("end_turn")])
                for first in ("error", "a-future-stop-reason")}
    bad = {v: (g["states"], g["unresolved"]) for v, g in later_ok.items()
           if not (g["states"] == ["uncertain"] and g["unresolved"] == 1)}
    check("W14e a later end_turn stop never clears an earlier error or unknown stop",
          not bad, f"bad={bad}")
    check("W15 every Hands turn above was sampled only after its stream owner had "
          "finished (an explicit completion, never a lease reading)",
          _HANDS_SAMPLES["sampled"] >= 20 and not _HANDS_SAMPLES["unfinished"],
          f"samples={_HANDS_SAMPLES}")


# ── H: an HTTP answer before any stream event (OCT-02 review ruling H1) ────────
# A 4xx other than 408/429 is Letta declining the request itself: no run of ours
# exists, so the turn is failed and settled and the being stays admitted. A 5xx,
# 408 or 429 proves nothing about a run: the receipt stays open (reconciled,
# never resent). One classification (letta_dispatcher) on every door.
def section_h() -> None:
    import httpx
    import letta_client
    import letta_dispatcher
    import orchestra_common
    sys.path.insert(0, str(REPO / "probes" / "fixtures"))
    import letta_mock_upstream as lmu

    req = httpx.Request("POST", "http://letta.hermetic/v1/agents/a/messages")

    def status_error(code):
        return letta_client.APIStatusError(
            f"synthetic {code}", response=httpx.Response(code, request=req), body=None)

    refused = getattr(letta_dispatcher, "letta_refused", None)
    refused_status = getattr(letta_dispatcher, "letta_refused_status", None)
    refusing, not_refusing = (400, 401, 403, 404, 409, 422), (408, 429, 500, 502, 503)
    missed = ([c for c in refusing if not refused(status_error(c))] if refused
              else "letta_dispatcher.letta_refused is missing")
    check("H1 an SDK status error with a 4xx other than 408/429 is a refusal",
          missed == [], f"not classified as refusals: {missed}")
    wrong = ([c for c in not_refusing if refused(status_error(c))] if refused
             else "letta_dispatcher.letta_refused is missing")
    check("H2 408, 429 and 5xx are not refusals (they stay uncertain, reconciled)",
          wrong == [], f"wrongly classified as refusals: {wrong}")
    lookalike = type("Lookalike", (Exception,), {"status_code": 409})()
    check("H3 only the SDK's own status error counts: a connection error, a timeout "
          "or another exception carrying a status_code is never a refusal",
          refused is not None
          and not refused(letta_client.APIConnectionError(request=req))
          and not refused(letta_client.APITimeoutError(request=req))
          and not refused(lookalike))
    codes = (200, 400, 404, 408, 409, 422, 429, 500)
    answers = ([refused_status(c) for c in codes] if refused_status
               else "letta_dispatcher.letta_refused_status is missing")
    check("H4 the status rule the Hands proxy shares gives the same answers",
          answers == [False, True, True, False, True, True, False, False],
          f"{answers}")

    body = b'{"detail": "synthetic upstream answer"}'
    stop = b'data: {"message_type": "stop_reason", "stop_reason": "end_turn"}\n\n'
    want = {200: (["completed"], 0, "acquired"),
            400: (["failed"], 0, "acquired"), 409: (["failed"], 0, "acquired"),
            408: (["uncertain"], 1, "LeaseUnresolved"),
            429: (["uncertain"], 1, "LeaseUnresolved"),
            500: (["uncertain"], 1, "LeaseUnresolved")}
    # Codex confirming pass, finding 2: every owner is sampled only after it
    # FINISHED — the upstream answer drained to its end (slowly, so an owner
    # still draining when the request returns is caught), never a lease
    # reading taken as the signal.
    seen = {code: hands_turn(code, [stop] if code == 200 else [body],
                             drain_delay=0.2)
            for code in want}
    bad = {code: (g["states"], g["unresolved"], g["lease"], g["drained"],
                  g["owner_done"])
           for code, g in seen.items()
           if (g["states"], g["unresolved"], g["lease"], g["drained"],
               g["owner_done"]) != want[code] + (True, True)}
    check("H5 the Hands proxy: a 4xx refusal is failed and settled (the being "
          "admitted); a 5xx, 408 or 429 answer keeps the receipt open (never "
          "recorded completed because its error body drained); 200 to its stop "
          "reason completes - each sampled after its owner drained the answer to "
          "the end", not bad,
          f"(states, unresolved, lease, drained, owner done) wrong for {bad}")

    def sdk_producer_turn(kind: str, mode: str):
        """One Session or autonomous-day turn through a REAL letta_client over
        the scripted socket (OCT-01's fixture): the SDK raises its own error."""
        import day_runtime
        import run_session
        with isolated() as (tmp, store_path):
            TurnStore(store_path)
            # The upstream also answers the agent read: a day turn reads the
            # being's live model under its lease before it sends (I2).
            up = lmu.Upstream(mode, agent_model="synthetic/model")
            with mock.patch.object(orchestra_common, "append_ledger",
                                   lambda *a, **k: None):
                try:
                    if kind == "session":
                        run_session.stream_turn(up.client(), AGENT_ID,
                                                "a synthetic session turn", "turn 1",
                                                being=BEING)
                    else:
                        day_runtime.do_turn(up.client(), BEING, AGENT_ID,
                                            "a synthetic day prompt", "arrival",
                                            model_handle="synthetic/model",
                                            date="2026-10-03",
                                            beings_root=tmp / "day-beings",
                                            lease_blocking=False)
                except Exception:
                    pass
            with sqlite3.connect(store_path) as db:
                states = [r[0] for r in db.execute(
                    "SELECT state FROM turns WHERE being=?", (BEING,))]
            return (states, len(TurnStore(store_path).unresolved(BEING)),
                    len(up.generation_posts()), try_lease()[0])

    for kind, label in (("session", "H6 a Session turn"), ("day", "H7 a day turn")):
        got = {name: sdk_producer_turn(kind, mode) for name, mode in (
            ("409", lmu.HTTP_409), ("429", lmu.HTTP_429), ("500", lmu.SERVER_ERROR))}
        check(f"{label} through the real SDK: a 409 refusal is failed and settled; "
              "a 429 or a 500 stays uncertain with its receipt open; one POST each",
              got == {"409": (["failed"], 0, 1, "acquired"),
                      "429": (["uncertain"], 1, 1, "LeaseUnresolved"),
                      "500": (["uncertain"], 1, 1, "LeaseUnresolved")},
              f"(states, unresolved, posts, next lease)={got}")
    for kind, label in (("session", "H8 a Session turn"), ("day", "H9 a day turn")):
        got = {name: sdk_producer_turn(kind, mode) for name, mode in (
            ("ping only", lmu.CLEAN_EOF_AFTER_PING),
            ("partial answer", lmu.CLEAN_EOF_PARTIAL))}
        check(f"{label} whose 200 stream ends cleanly before the run's stop event "
              "stays uncertain with its receipt open, and a second operation is "
              "refused (Codex round 2, finding 1)",
              all(g == (["uncertain"], 1, 1, "LeaseUnresolved") for g in got.values()),
              f"(states, unresolved, posts, next lease)={got}")
    for kind, label in (("session", "H10 a Session turn"), ("day", "H11 a day turn")):
        got = {name: sdk_producer_turn(kind, mode) for name, mode in (
            ("error event", lmu.ERROR_EVENT_AFTER_TEXT),
            ("cancelled stop", lmu.CANCELLED_STOP_AFTER_TEXT))}
        check(f"{label} whose stream conveys the run's failure as EVENTS (interim "
              "text, an error_message the SDK yields rather than raises, a stop of "
              "`error`; or a `cancelled` stop) stays uncertain with its receipt "
              "open, never completed (post-landing finding 1)",
              all(g == (["uncertain"], 1, 1, "LeaseUnresolved") for g in got.values()),
              f"(states, unresolved, posts, next lease)={got}")


def main() -> int:
    print("OCT-02 crash recovery units")
    print("L: the turn lease refuses a being with an unresolved remote turn")
    section_l()
    print("E: every lease entry point refuses with zero upstream writes")
    entry_session()
    entry_day()
    entry_model_apply()
    entry_being_delete()
    entry_hands_proxy()
    print("P: every producer's receipt survives its own process being killed")
    section_p()
    print("D: the dispatcher reports the run id without changing its events")
    section_d()
    print("R: the reconciler settles turns from Letta run evidence only")
    section_r()
    print("S: the Steward's deliberate --cancel-stuck")
    section_s()
    print("X: Cancel stuck never settles a durable hold")
    section_x()
    print("C: a cancelled Hands owner (graceful shutdown) keeps its receipt open")
    section_c()
    print("W: the Hands proxy reads its own events, never a byte substring")
    section_w()
    print("H: an HTTP answer before any stream event (H1): refusal vs open receipt")
    section_h()
    print()
    if _failures:
        print(f"{len(_failures)} FAILED: {_failures}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
