#!/usr/bin/env python3
"""Probe — one owner for a guarded mutation: the lock and the turn lease live
exactly as long as the job (integration review I1, closure audit rank 1;
2026-10-09).

Hermetic (no live Letta, no network, no vault writes): the REAL routes —
server.py's Lounge model switch and profile-model switch, manage_router's
model / runtime / context-window apply and being removal — over a stateful
Letta stand-in, with server.py's REAL per-agent asyncio lock and the REAL
flock turn lease pointed at a temp folder (lease-held means a kernel flock is
held). Requests are driven as tasks on one event loop and CANCELLED while
their worker is blocked inside a Letta write.

The defect: each route took the lock and the lease in the REQUEST coroutine
and awaited its worker thread inside them. Cancelling the request (a shutdown,
a deadline) unwound both at once while the thread went on writing — so a
second caller could be admitted, settle its own model, and then have the
first caller's tail land on top of it (the review's reproduction: GPT-4o left
at a llama.cpp body's 249,000 window and 8,192 output cap, the manifest
naming the other model, no marker). Now the lease is taken, held and released
by ONE owned job on its own thread (scripts/owned_job.py), and the lock is
handed to that job and released when it ends.

  A  owned_job.run itself: the lock hand-over, release at job end (not at
     cancel), an undelivered answer logged by type + reference (never text),
     a refusal re-raised, a thread that cannot start
  B  the Lounge model switch: cancel mid-swap -> lock AND lease stay held, a
     second request and a second lease are refused, the job finishes and
     settles; the review's two-caller scenario replayed to its correct end
  C  the WBC model apply: the same, with the Lounge as the second caller
  D  the WBC runtime apply and context-window apply (the shared guard)
  E  POST /api/profiles/model: cancel mid re-pin -> the manifest commit still
     happens (no silent divergence), lock and lease held until then
  F  being removal: the lock stays held until the removal subprocess returns
  G  no request left waiting: every guarded WBC route answers normally, and a
     coroutine handed to the guard is refused loudly

Every scenario unblocks its worker in a `finally` and waits for the job to
end before its event loop closes — none of them needs a timeout to finish.

Run:  .venv/bin/python probes/probe_settlement_ownership_units.py
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import types
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE / "fixtures"))

from hermetic_env import synthetic_env_files  # noqa: E402

# Importing server runs its .env.letta loader: serve it from the synthetic,
# exact-path fixture, so this probe neither needs nor reads the real file.
with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402 — lazy Letta client; never called (stubbed per case)
# Kimi M2: the model switch routes ask the Conductor's one-local-model rule,
# which reads the live program and house; this file is not about it.
server._model_switch_refusal = lambda being, model: None

import being_config  # noqa: E402
import manage_router  # noqa: E402
import model_swap  # noqa: E402
import orchestra_common as oc  # noqa: E402 — what server calls `oc`
import turn_lease  # noqa: E402 — the REAL flock module
import yaml  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

try:
    import owned_job  # noqa: E402 — scripts/, the shared owner
except ImportError:                      # the code before this change
    owned_job = None

QWEN = "openai-proxy/qwen3.5-27b"
GPT4O = "openai/gpt-4o-2024-11-20"
OLD = "ollama/own-old"
REGISTRY = {QWEN: 262_144, GPT4O: 128_000, OLD: 32_768}
SECRET = "SECRET-BODY-TEXT-DO-NOT-LOG"

MODEL_409 = {"error": "agent_busy",
             "message": "agent is busy — try again after the current turn "
                        "completes."}

_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, bool(ok), detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {case}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


async def until(cond, tries: int = 1500, step: float = 0.01) -> bool:
    """Wait for `cond()` on the running loop (the job's release is scheduled
    onto this loop). A bound, not a mechanism: a healthy run ends at once."""
    for _ in range(tries):
        if cond():
            return True
        await asyncio.sleep(step)
    return bool(cond())


def drive(coro):
    """Keep loop timers advancing in sandboxes whose cross-thread wakeup is
    suppressed. No completion timeout: scenario finally blocks join workers."""
    async def heartbeat():
        while True:
            await asyncio.sleep(0.01)
    loop = asyncio.new_event_loop()
    ticker = loop.create_task(heartbeat())
    try:
        return loop.run_until_complete(coro)
    finally:
        # Keep timers alive through executor cleanup too: joining its threads
        # also reports completion with call_soon_threadsafe.
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        ticker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            loop.run_until_complete(ticker)
        loop.close()


def second_lease_refused(being: str) -> bool:
    """Would another surface (a Session, an Orchestra day, another process)
    be refused the being's turn lease right now?"""
    try:
        with turn_lease.turn_lease(being, "another-surface", blocking=False):
            return False
    except turn_lease.LeaseBusy:
        return True


class _Logs(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []
        self.levels: list[str] = []      # parallel to lines

    def emit(self, record):
        try:
            self.lines.append(record.getMessage())
            self.levels.append(record.levelname)
        except Exception:  # noqa: BLE001
            pass

    def level_of(self, needle: str) -> list[str]:
        return [lv for ln, lv in zip(self.lines, self.levels) if needle in ln]


@contextlib.contextmanager
def hearth_logs():
    cap = _Logs()
    log = logging.getLogger("hearth")
    old = log.level
    log.addHandler(cap)
    log.setLevel(logging.DEBUG)
    try:
        yield cap
    finally:
        log.removeHandler(cap)
        log.setLevel(old)


# ── a stateful Letta stand-in ───────────────────────────────────────────────
class _Cfg:
    enable_reasoner = True

    def __init__(self, handle, cw, mt, temp, mrt):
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


class _Emb:
    def model_dump(self, mode=None):
        return {"model": "emb-stub"}


class StubLetta:
    """One agent with Letta 0.16.8's shapes: a naked update(model=) moves the
    handle, zeroes the reasoning budget and re-derives the window (the
    registry maximum), max_tokens 16384 and temperature 1.0; a full-dict
    update honours the dict. `block_on(kind)` makes the NEXT write of that
    kind ("model" / "config" / "repin" / "export") stop — after a naked swap
    has landed, before any other write is applied — until `resume` is set."""

    def __init__(self, handle=OLD, cw=32_768):
        self.cfg = _Cfg(handle, cw, 4096, 0.7, 1024)
        self.writes: list[tuple] = []
        self.repins: list = []
        self.paused = threading.Event()
        self.resume = threading.Event()
        self._block_kind = None
        outer = self

        def _retrieve(agent_id=None):
            return types.SimpleNamespace(llm_config=outer.cfg,
                                         embedding_config=_Emb())

        def _update(agent_id=None, model=None, llm_config=None, **kw):
            if model is not None:
                outer.writes.append(("model", model))
                outer.cfg = _Cfg(model, REGISTRY.get(model, 32_768), 16_384,
                                 1.0, 0)
                outer._maybe_block("model")
            elif isinstance(llm_config, dict):
                outer._maybe_block("config")
                d = llm_config
                outer.writes.append(("config", d.get("handle"),
                                     d.get("context_window"),
                                     d.get("max_tokens"), d.get("temperature")))
                outer.cfg = _Cfg(d.get("handle"), d.get("context_window"),
                                 d.get("max_tokens"), d.get("temperature"),
                                 d.get("max_reasoning_tokens"))

        def _export_file(agent_id=None):
            outer._maybe_block("export")
            return b'{"agents": []}'

        def _conv_update(conversation_id=None, model=None):
            outer._maybe_block("repin")
            outer.repins.append(model)

        self.agents = types.SimpleNamespace(
            retrieve=_retrieve, update=_update, export_file=_export_file)
        self.conversations = types.SimpleNamespace(update=_conv_update)
        self.models = types.SimpleNamespace(list=lambda: [
            types.SimpleNamespace(handle=h, model=h, max_context_window=m,
                                  context_window=m, max_tokens=16_384)
            for h, m in REGISTRY.items()])

    def block_on(self, kind: str) -> None:
        self._block_kind = kind
        self.paused.clear()
        self.resume.clear()

    def _maybe_block(self, kind: str) -> None:
        if self._block_kind == kind:
            self._block_kind = None            # once
            self.paused.set()
            self.resume.wait(60)               # a safety bound, never the exit

    def state(self) -> tuple:
        c = self.cfg
        return (c.handle, c.context_window, c.max_tokens, c.temperature,
                c.max_reasoning_tokens)


# ── the world one scenario runs in ──────────────────────────────────────────
@contextlib.contextmanager
def world(being: str, agent: str, *, context_window=None, handle=OLD,
          cw=32_768):
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        beings_root.mkdir()
        doc = {"schema_version": 1, "status": "active", "agent_id": agent,
               "name": being, "primary_conversation": {"mode": "implicit"}}
        if context_window is not None:
            doc["context_window"] = context_window
        man = beings_root / f"{being}.yaml"
        man.write_text(yaml.safe_dump(doc), encoding="utf-8")
        (tmp / "mo.json").write_text(json.dumps({
            "api_models": [{"value": GPT4O}],
            "local_models": [{"value": QWEN}, {"value": OLD}]}),
            encoding="utf-8")
        (tmp / "prof.json").write_text(json.dumps({"aliases": {
            "qwen3.5-27b": {"temperature": 0.7}}}), encoding="utf-8")
        (tmp / "ov.json").write_text(json.dumps({"models": {
            "qwen3.5-27b": {"max_output_tokens": 8192}}}), encoding="utf-8")
        letta = StubLetta(handle=handle, cw=cw)
        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", beings_root),
                    (turn_lease, "LEASES_DIR", tmp / "leases"),
                    (model_swap, "_MODEL_OPTIONS_PATH", tmp / "mo.json"),
                    (model_swap, "_LLAMACPP_PROFILES_PATH", tmp / "prof.json"),
                    (model_swap, "_SPEC_OVERLAY_PATH", tmp / "ov.json"),
                    (server, "client", letta),
                    (server, "_archived_agent_ids", lambda: set()),
                    (server, "_model_allowlist", lambda: set(REGISTRY)),
                    (server, "_snapshot_gate", lambda *a, **k: (None, None)),
                    (manage_router, "_snapshot_gate",
                     lambda *a, **k: ("snap-1", None)),
                    (manage_router, "_load_model_allowlist",
                     lambda: set(REGISTRY)),
                    (server.render_orientation, "refresh_generated",
                     lambda *a, **k: False)):
                st.enter_context(mock.patch.object(target, name, value))
            st.enter_context(mock.patch.dict(os.environ, {
                "HEARTH_TURN_STORE": str(tmp / "state" / "turns.sqlite3")}))
            # The bundle server.py injects: the same lock getter the Lounge
            # uses, the same turn-lease functions.
            lease = types.SimpleNamespace(
                lease_busy=oc.lease_busy, turn_lease=oc.turn_lease,
                LeaseBusy=oc.LeaseBusy)
            router = manage_router.create_manage_router(
                client=letta, get_lock=server._get_lock, lease=lease,
                beings_root=beings_root, probes_root=tmp / "probes",
                backups_root=tmp / "backups")

            def endpoint(path: str, method: str = "POST"):
                for r in router.routes:
                    if getattr(r, "path", None) == path \
                            and method in (getattr(r, "methods", None) or ()):
                        return r.endpoint
                raise LookupError(path)

            def runtime() -> dict:
                return (yaml.safe_load(man.read_text(encoding="utf-8")) or {}) \
                    .get("runtime") or {}

            yield types.SimpleNamespace(
                tmp=tmp, being=being, agent=agent, letta=letta, man=man,
                lock=server._get_lock(agent), endpoint=endpoint,
                runtime=runtime, backups=tmp / "backups", lease=lease)


def _status(resp) -> int | None:
    return getattr(resp, "status_code", None)


def _body(resp):
    if isinstance(resp, JSONResponse):
        return json.loads(bytes(resp.body))
    return resp


async def cancel_while_blocked(w, make_request) -> dict:
    """Start `make_request()` as a task, wait until its worker is blocked
    inside the stub, cancel the task, and report what is held right after."""
    out: dict = {}
    task = asyncio.ensure_future(make_request())
    out["blocked"] = await until(w.letta.paused.is_set)
    task.cancel()
    try:
        await task
        out["cancelled"] = False
    except asyncio.CancelledError:
        out["cancelled"] = True
    await asyncio.sleep(0.05)   # an early release has every chance to show
    out["lock_held"] = w.lock.locked()
    out["lease_held"] = turn_lease.lease_busy(w.being)
    out["second_lease_refused"] = second_lease_refused(w.being)
    return out


async def let_finish(w, out: dict) -> None:
    w.letta.resume.set()
    out["released"] = await until(
        lambda: not w.lock.locked() and not turn_lease.lease_busy(w.being))


def _lounge(w, model):
    return server.agent_model_update(
        server.ModelUpdateRequest(being=w.being, model=model))


def _wbc_model(w, model):
    return w.endpoint("/agents/{name}/model/apply")(
        w.being, manage_router.ModelApplyRequest(
            confirm_name=w.being, confirm_phrase=f"MODEL {w.being}",
            model=model))


# ── A: the owner itself ─────────────────────────────────────────────────────
def section_a() -> None:
    print("[A] owned_job.run — the lock is the job's, from hand-over to its end")
    if owned_job is None:
        _record("A0 scripts/owned_job.py exists (the shared owner)", False,
                "ImportError: no module named owned_job")
        return

    async def scenario() -> dict:
        out: dict = {}
        gate, started = threading.Event(), threading.Event()

        def job(tag):
            started.set()
            gate.wait(60)
            return {"tag": tag}

        # A1 — a waited job: held while it runs, released by the time the
        # caller has its answer.
        lock = asyncio.Lock()
        await lock.acquire()
        t = asyncio.ensure_future(owned_job.run("unit-a1", job, "a1", lock=lock))
        await until(started.is_set)
        out["a1_held_mid_job"] = lock.locked()
        gate.set()
        out["a1_result"] = await t
        out["a1_released_at_answer"] = not lock.locked()

        # A2 — the waiter is cancelled: the lock stays the job's until it ends.
        gate.clear()
        started.clear()

        def answer():
            started.set()
            gate.wait(60)
            return JSONResponse(status_code=500, content={"detail": SECRET})

        lock2 = asyncio.Lock()
        await lock2.acquire()
        t = asyncio.ensure_future(owned_job.run(
            "unit-a2", answer, lock=lock2, being="unit-being"))
        await until(started.is_set)
        t.cancel()
        try:
            await t
            out["a2_cancelled"] = False
        except asyncio.CancelledError:
            out["a2_cancelled"] = True
        await asyncio.sleep(0.05)
        out["a2_held_after_cancel"] = lock2.locked()
        gate.set()
        out["a2_released_at_end"] = await until(lambda: not lock2.locked())

        # A3 — a refusal raised by the job reaches the waiter; lock released.
        def refuse():
            raise HTTPException(status_code=409, detail="being is busy; try again")

        lock3 = asyncio.Lock()
        await lock3.acquire()
        try:
            await owned_job.run("unit-a3", refuse, lock=lock3)
            out["a3"] = "no exception"
        except HTTPException as e:
            out["a3"] = (e.status_code, e.detail)
        out["a3_released"] = not lock3.locked()

        # A4 — a failure nobody is waiting for: logged by TYPE, never text.
        gate.clear()
        started.clear()

        def boom():
            started.set()
            gate.wait(60)
            raise RuntimeError(SECRET)

        lock4 = asyncio.Lock()
        await lock4.acquire()
        t = asyncio.ensure_future(owned_job.run("unit-a4", boom, lock=lock4))
        await until(started.is_set)
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t
        gate.set()
        out["a4_released"] = await until(lambda: not lock4.locked())

        # A5 — the thread cannot start: nothing will ever hand the lock back,
        # so the caller's acquire is undone and the failure propagates.
        lock5 = asyncio.Lock()
        await lock5.acquire()

        def _no_thread(self):
            raise RuntimeError("can't start new thread")

        with mock.patch.object(owned_job.threading.Thread, "start", _no_thread):
            try:
                await owned_job.run("unit-a5", lambda: 1, lock=lock5)
                out["a5"] = "no exception"
            except RuntimeError:
                out["a5"] = "raised"
        out["a5_released"] = not lock5.locked()

        # A6 — no lock handed over: the plain owned job (profile entry, export).
        out["a6"] = await owned_job.run("unit-a6", lambda a, b: a + b, 2, 3)
        return out

    with hearth_logs() as cap:
        out = drive(scenario())
    lines = cap.lines
    _record("A1 a waited job holds the handed-over lock while it runs and has "
            "released it by the time the caller reads the answer",
            out["a1_held_mid_job"] is True and out["a1_result"] == {"tag": "a1"}
            and out["a1_released_at_answer"] is True, f"out={out}")
    _record("A2 cancelling the waiter does NOT release the lock: it stays "
            "held until the job ends, then it is released",
            out["a2_cancelled"] is True and out["a2_held_after_cancel"] is True
            and out["a2_released_at_end"] is True, f"out={out}")
    a2 = [ln for ln in lines if "stage=unit-a2" in ln]
    _record("A2 … and the answer nobody read is logged once by type, status "
            "and reference — never its text",
            len(a2) == 1 and "answer-undelivered" in a2[0]
            and "answer=JSONResponse" in a2[0] and "status=500" in a2[0]
            and "being=unit-being" in a2[0]
            and re.search(r"\[ref=[0-9a-f]{8}\]", a2[0]) is not None
            and not any(SECRET in ln for ln in lines), f"lines={a2}")
    _record("A3 a refusal raised inside the job is re-raised to the waiter "
            "unchanged, the lock released",
            out["a3"] == (409, "being is busy; try again")
            and out["a3_released"] is True, f"out={out}")
    a4 = [ln for ln in lines if "stage=unit-a4" in ln]
    _record("A4 a failure nobody is waiting for is logged by exception TYPE "
            "under a reference (never its message), the lock released",
            out["a4_released"] is True and len(a4) == 1
            and "type=RuntimeError" in a4[0] and "answer-undelivered" in a4[0]
            and not any(SECRET in ln for ln in lines), f"lines={a4}")
    _record("A5 a thread that cannot start (threading.Thread.start raising) "
            "gives the lock back and raises",
            out["a5"] == "raised" and out["a5_released"] is True, f"out={out}")
    levels_a2 = cap.level_of("stage=unit-a2")
    levels_a4 = cap.level_of("stage=unit-a4")
    _record("A6 with no lock handed over it is the plain owned job",
            out["a6"] == 5, f"out={out}")

    # A7 — the event loop itself is gone before the job ends (the Hearth
    # shutting down — the likeliest reason a request is cancelled at all).
    # The job still runs to its end on its own thread, and its outcome is
    # still recorded once, by type and reference.
    gate, started, ended = (threading.Event(), threading.Event(),
                            threading.Event())

    def late_job():
        started.set()
        gate.wait(60)
        try:
            return JSONResponse(status_code=200, content={"detail": SECRET})
        finally:
            ended.set()

    async def start_then_leave() -> None:
        t = asyncio.ensure_future(owned_job.run(
            "unit-a7", late_job, being="unit-being"))
        await until(started.is_set)
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t

    loop = asyncio.new_event_loop()
    with hearth_logs() as cap7:
        try:
            loop.run_until_complete(start_then_leave())
        finally:
            loop.close()
        ran_on_after_close = not ended.is_set()
        gate.set()
        for th in threading.enumerate():
            if th.name == "hearth-unit-a7":
                th.join(30)
    a7 = [ln for ln in cap7.lines if "stage=unit-a7" in ln]
    _record("A7 the loop closes before the job ends: the job still finishes "
            "on its own thread and its outcome is logged once (type, status, "
            "reference), never its text",
            ran_on_after_close and ended.is_set() and len(a7) == 1
            and "answer-undelivered" in a7[0] and "status=200" in a7[0]
            and not any(SECRET in ln for ln in cap7.lines),
            f"ended={ended.is_set()} lines={a7}")

    # A8 — fix round 1 (N2-6): the loop has STOPPED but is not closed when the
    # job ends. Queuing the release/delivery callback then succeeds, and a
    # close without another iteration throws the callback away — it used to be
    # the only thing left that would record the cancelled request's outcome.
    # The exact ordering: start; cancel the waiter; stop running the loop; let
    # the worker end and join it; close the loop.
    gate8, started8 = threading.Event(), threading.Event()

    def job8():
        started8.set()
        gate8.wait(60)
        return JSONResponse(status_code=200, content={"detail": SECRET})

    async def start_then_cancel(name, job, started, lock=None) -> None:
        if lock is not None:
            await lock.acquire()
        t = asyncio.ensure_future(owned_job.run(
            name, job, lock=lock, being="unit-being"))
        await until(started.is_set)
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t

    def _join(thread_name: str) -> None:
        for th in threading.enumerate():
            if th.name == thread_name:
                th.join(30)

    loop8 = asyncio.new_event_loop()
    lock8 = asyncio.Lock()
    lines_before_close: list[str] = []
    with hearth_logs() as cap8:
        try:
            loop8.run_until_complete(start_then_cancel("unit-a8", job8, started8, lock=lock8))
            gate8.set()                    # the loop is stopped, not closed
            _join("hearth-unit-a8")        # the worker ends; its callback is queued
            lines_before_close = [ln for ln in cap8.lines
                                  if "stage=unit-a8" in ln]
        finally:
            loop8.close()                  # ... and discarded here
    a8 = [ln for ln in cap8.lines if "stage=unit-a8" in ln]
    _record("A8 the job ends between loop STOP and loop CLOSE (its callback is "
            "queued, then thrown away): the outcome nobody read is still "
            "logged exactly once, by type, status and reference",
            len(a8) == 1 and len(lines_before_close) == 1
            and "answer-undelivered" in a8[0] and "status=200" in a8[0]
            and "answer=JSONResponse" in a8[0]
            and not lock8.locked()
            and re.search(r"\[ref=[0-9a-f]{8}\]", a8[0]) is not None
            and not any(SECRET in ln for ln in cap8.lines), f"lines={a8}")

    # A9 — fix round 1 (G-M3): the loop is CLOSED before the job ends and the
    # job owns a lock. Nothing on that loop will ever run the release, so the
    # job lets the lock go itself once it has ended.
    gate9, started9 = threading.Event(), threading.Event()

    def job9():
        started9.set()
        gate9.wait(60)
        return JSONResponse(status_code=200, content={"detail": SECRET})

    lock9 = asyncio.Lock()
    loop9 = asyncio.new_event_loop()
    with hearth_logs() as cap9:
        try:
            loop9.run_until_complete(
                start_then_cancel("unit-a9", job9, started9, lock=lock9))
        finally:
            loop9.close()
        held_while_job_runs = lock9.locked()
        gate9.set()
        _join("hearth-unit-a9")
    a9 = [ln for ln in cap9.lines if "stage=unit-a9" in ln]
    _record("A9 the loop is closed before a lock-owning job ends: the lock is "
            "held until the job ends, then let go by the job itself (nothing "
            "is left on that loop to do it), and the outcome is logged once",
            held_while_job_runs is True and lock9.locked() is False
            and len(a9) == 1, f"held={held_while_job_runs} "
            f"locked_after={lock9.locked()} lines={a9}")

    # A10 — fix round 1 (G-L1): an answer that was a SUCCESS is not filed under
    # failures. The undelivered 200s above are plain info lines; the undelivered
    # 500 (A2) and the undelivered exception (A4) stay error lines.
    _record("A10 an undelivered SUCCESS is an info line with its reference; an "
            "undelivered failure answer and an undelivered exception stay "
            "error lines",
            cap7.level_of("stage=unit-a7") == ["INFO"]
            and cap8.level_of("stage=unit-a8") == ["INFO"]
            and levels_a2 == ["ERROR"] and levels_a4 == ["ERROR"],
            f"a7={cap7.level_of('stage=unit-a7')} "
            f"a8={cap8.level_of('stage=unit-a8')} a2={levels_a2} a4={levels_a4}")


# ── B: the Lounge model switch ──────────────────────────────────────────────
def section_b() -> None:
    print("[B] the Lounge model switch — cancelled mid-swap")

    async def cancel_scenario(w) -> dict:
        w.letta.block_on("model")           # stop right AFTER the naked swap
        out = await cancel_while_blocked(w, lambda: _lounge(w, QWEN))
        try:
            r2 = await _lounge(w, GPT4O)    # another request, the worker alive
            out["second_request"] = (_status(r2), _body(r2))
            out["writes_while_blocked"] = list(w.letta.writes)
        finally:
            await let_finish(w, out)
        out["final"] = w.letta.state()
        out["runtime"] = w.runtime()
        return out

    with world("own-lounge", "agent-own-lounge") as w, hearth_logs() as cap:
        try:
            out = drive(cancel_scenario(w))
        finally:
            w.letta.resume.set()
    _record("B1 a Lounge switch cancelled mid-swap keeps the per-agent lock "
            "AND the turn lease: a second lease is refused",
            out["blocked"] and out["cancelled"] and out["lock_held"] is True
            and out["lease_held"] is True
            and out["second_lease_refused"] is True, f"out={out}")
    _record("B2 … and a second Lounge request meets the route's own busy 409 "
            "and writes nothing (only the first caller's naked swap exists)",
            out["second_request"] == (409, MODEL_409)
            and out["writes_while_blocked"] == [("model", QWEN)],
            f"second={out['second_request']} "
            f"writes={out['writes_while_blocked']}")
    _record("B3 the cancelled switch's job runs to its END: the being is "
            "fully settled on the model (249,000 / 8,192 / 0.7 / budget "
            "1,024), recorded, no marker — and only then are lock and lease "
            "released",
            out["released"] is True
            and out["final"] == (QWEN, 249_000, 8192, 0.7, 1024)
            and out["runtime"] == {"model": QWEN},
            f"released={out['released']} final={out['final']} "
            f"runtime={out['runtime']}")
    undelivered = [ln for ln in cap.lines
                   if "stage=model-update" in ln and "answer-undelivered" in ln]
    _record("B4 the answer the cancelled client never read is logged once, by "
            "type and reference",
            len(undelivered) == 1 and "being=own-lounge" in undelivered[0]
            and re.search(r"\[ref=[0-9a-f]{8}\]", undelivered[0]) is not None,
            f"lines={undelivered}")

    # B5/B6 — the review's two-caller scenario, replayed to its correct end:
    # A (Lounge -> the llama.cpp body) is paused right after its naked swap
    # and its request cancelled; B (WBC -> GPT-4o, a saved 110,000 window)
    # arrives while A's worker is still alive.
    async def replay(w) -> dict:
        w.letta.block_on("model")
        out = await cancel_while_blocked(w, lambda: _lounge(w, QWEN))
        try:
            rb = await _wbc_model(w, GPT4O)
            out["b_while_a_alive"] = (_status(rb), _body(rb).get("applied"))
            out["writes_after_b"] = list(w.letta.writes)
        finally:
            await let_finish(w, out)
        out["after_a"] = (w.letta.state(), w.runtime())
        try:
            rb2 = await _wbc_model(w, GPT4O)      # B, now that A has ended
            out["b_retry"] = (_status(rb2), _body(rb2).get("applied"))
        except HTTPException as e:                # e.g. a no-op refusal
            out["b_retry"] = (e.status_code, e.detail)
        out["after_b"] = (w.letta.state(), w.runtime())
        out["manifest_window"] = (yaml.safe_load(
            w.man.read_text(encoding="utf-8")) or {}).get("context_window")
        return out

    with world("own-replay", "agent-own-replay",
               context_window={GPT4O: 110_000}) as w:
        try:
            out = drive(replay(w))
        finally:
            w.letta.resume.set()
    _record("B5 the review's replay: while A's cancelled worker is alive, B "
            "is refused (409, applied false) and not one write of B's lands",
            out["lock_held"] is True and out["lease_held"] is True
            and out["b_while_a_alive"] == (409, False)
            and out["writes_after_b"] == [("model", QWEN)],
            f"lock={out['lock_held']} lease={out['lease_held']} "
            f"b={out['b_while_a_alive']} writes={out['writes_after_b']}")
    _record("B6 … A then finishes ITS settlement untouched (the llama.cpp "
            "body: 249,000 / 8,192 / 0.7, manifest names it, no marker) …",
            out["after_a"] == ((QWEN, 249_000, 8192, 0.7, 1024),
                               {"model": QWEN}), f"after_a={out['after_a']}")
    _record("B7 … and B, retried, ends on its own correct state: GPT-4o at "
            "its saved 110,000 window with its 16,384 cap, the manifest "
            "naming GPT-4o, no marker, the saved window still on record — "
            "never 249,000 / 8,192 / the other model",
            out["b_retry"] == (200, True)
            and out["after_b"] == ((GPT4O, 110_000, 16_384, 1.0, 1024),
                                   {"model": GPT4O})
            and out["manifest_window"] == {GPT4O: 110_000},
            f"b_retry={out['b_retry']} after_b={out['after_b']} "
            f"window={out['manifest_window']}")


# ── C: the WBC model apply ──────────────────────────────────────────────────
def section_c() -> None:
    print("[C] the WBC model apply — cancelled mid-swap")

    async def scenario(w) -> dict:
        w.letta.block_on("model")
        out = await cancel_while_blocked(w, lambda: _wbc_model(w, QWEN))
        try:
            r2 = await _lounge(w, GPT4O)     # the Lounge, the worker alive
            out["lounge_meanwhile"] = (_status(r2), _body(r2))
            out["writes_while_blocked"] = list(w.letta.writes)
        finally:
            await let_finish(w, out)
        out["final"] = w.letta.state()
        out["runtime"] = w.runtime()
        return out

    with world("own-wbc", "agent-own-wbc") as w, hearth_logs() as cap:
        try:
            out = drive(scenario(w))
        finally:
            w.letta.resume.set()
    _record("C1 a WBC model apply cancelled mid-swap keeps the SAME lock the "
            "Lounge uses and the turn lease; the Lounge is refused (its busy "
            "409) and nothing else is written",
            out["blocked"] and out["cancelled"] and out["lock_held"] is True
            and out["lease_held"] is True
            and out["second_lease_refused"] is True
            and out["lounge_meanwhile"] == (409, MODEL_409)
            and out["writes_while_blocked"] == [("model", QWEN)], f"out={out}")
    _record("C2 its job runs to the end — settled, recorded, no marker — and "
            "then releases both",
            out["released"] is True
            and out["final"] == (QWEN, 249_000, 8192, 0.7, 1024)
            and out["runtime"] == {"model": QWEN},
            f"released={out['released']} final={out['final']} "
            f"runtime={out['runtime']}")
    undelivered = [ln for ln in cap.lines
                   if "stage=wbc-mutation" in ln and "answer-undelivered" in ln]
    _record("C3 the unread answer is logged once with its status (200) and a "
            "reference, never its body",
            len(undelivered) == 1 and "status=200" in undelivered[0]
            and "answer=JSONResponse" in undelivered[0]
            and "Model changed" not in "\n".join(cap.lines),
            f"lines={undelivered}")


# ── D: the WBC runtime apply and the shared guard (context window) ──────────
def section_d() -> None:
    print("[D] the WBC runtime apply and context-window apply — cancelled "
          "mid-write")

    async def scenario(w, make) -> dict:
        w.letta.block_on("config")           # stop INSIDE the settings write
        out = await cancel_while_blocked(w, make)
        try:
            out["writes_while_blocked"] = list(w.letta.writes)
        finally:
            await let_finish(w, out)
        out["final"] = w.letta.state()
        return out

    with world("own-runtime", "agent-own-runtime") as w:
        make = lambda: w.endpoint("/agents/{name}/runtime/apply")(  # noqa: E731
            w.being, manage_router.RuntimeApplyRequest(
                confirm_name=w.being, confirm_phrase=f"RUNTIME {w.being}",
                temperature=0.9))
        try:
            out = drive(scenario(w, make))
        finally:
            w.letta.resume.set()
    _record("D1 a runtime apply cancelled mid-write keeps lock and lease "
            "until its write and read-back have finished (temperature 0.9 "
            "lands)",
            out["blocked"] and out["cancelled"] and out["lock_held"] is True
            and out["lease_held"] is True
            and out["second_lease_refused"] is True
            and out["writes_while_blocked"] == []
            and out["released"] is True and out["final"][3] == 0.9,
            f"out={out}")

    with world("own-context", "agent-own-context", handle=GPT4O,
               cw=96_000) as w:
        make = lambda: w.endpoint(  # noqa: E731
            "/agents/{name}/context-window/apply")(
            w.being, manage_router.ContextWindowApplyRequest(
                confirm_name=w.being, confirm_phrase=f"CONTEXT {w.being}",
                context_window=110_000))
        try:
            out = drive(scenario(w, make))
        finally:
            w.letta.resume.set()
        remembered = (yaml.safe_load(w.man.read_text(encoding="utf-8"))
                      or {}).get("context_window")
    _record("D2 a context-window apply (the shared guard every other gated "
            "WBC mutation uses) cancelled mid-write keeps lock and lease "
            "until the write, its read-back and the manifest record have "
            "finished (110,000 live and remembered)",
            out["blocked"] and out["cancelled"] and out["lock_held"] is True
            and out["lease_held"] is True
            and out["second_lease_refused"] is True
            and out["released"] is True and out["final"][1] == 110_000
            and remembered == {GPT4O: 110_000},
            f"out={out} remembered={remembered}")


# ── E: POST /api/profiles/model ─────────────────────────────────────────────
def section_e() -> None:
    print("[E] the profile model switch — cancelled mid re-pin")
    manifest_writes: list = []

    async def scenario(w) -> dict:
        w.letta.block_on("repin")
        out = await cancel_while_blocked(
            w, lambda: server.switch_profile_model(server.ProfileModelRequest(
                being=w.being, label="Study", model=GPT4O)))
        out["manifest_writes_while_blocked"] = list(manifest_writes)
        await let_finish(w, out)
        return out

    with world("own-profile", "agent-own-profile") as w:
        with mock.patch.object(
                server.being_config, "conversation_profiles",
                lambda b: [{"label": "Study", "model": OLD}]), \
                mock.patch.object(server.being_config, "conversation_id_for",
                                  lambda b, label: "conv-SYNTHETIC-own"), \
                mock.patch.object(server.being_config, "update_profile_fields",
                                  lambda b, label, **kw:
                                  manifest_writes.append(kw)):
            try:
                out = drive(scenario(w))
            finally:
                w.letta.resume.set()
        repins = list(w.letta.repins)
    _record("E1 a profile model switch cancelled while it re-pins the live "
            "thread keeps the per-agent lock and the turn lease until its "
            "job ends",
            out["blocked"] and out["cancelled"] and out["lock_held"] is True
            and out["lease_held"] is True
            and out["second_lease_refused"] is True
            and out["released"] is True, f"out={out}")
    _record("E2 … and the job still commits the manifest after the re-pin — "
            "the live thread and the settings file cannot silently diverge",
            out["manifest_writes_while_blocked"] == []
            and repins == [GPT4O] and manifest_writes == [{"model": GPT4O}],
            f"repins={repins} manifest_writes={manifest_writes}")


# ── F: being removal ────────────────────────────────────────────────────────
def section_f() -> None:
    print("[F] being removal — cancelled while the removal subprocess runs")
    gate, started = threading.Event(), threading.Event()

    def fake_run(cmd, **kw):
        started.set()
        gate.wait(60)
        return types.SimpleNamespace(returncode=0, stdout="removed", stderr="")

    async def scenario(w) -> dict:
        out: dict = {}
        task = asyncio.ensure_future(w.endpoint("/beings/{name}", "DELETE")(
            w.being, manage_router.BeingDeleteRequest(
                confirm_name=w.being, confirm_phrase=f"REMOVE {w.being}")))
        out["blocked"] = await until(started.is_set)
        task.cancel()
        try:
            await task
            out["cancelled"] = False
        except asyncio.CancelledError:
            out["cancelled"] = True
        await asyncio.sleep(0.05)
        out["lock_held"] = w.lock.locked()
        try:
            r2 = await _lounge(w, GPT4O)
            out["lounge_meanwhile"] = _status(r2)
        finally:
            gate.set()
            out["released"] = await until(lambda: not w.lock.locked())
        return out

    with world("own-removal", "agent-own-removal") as w, \
            mock.patch.object(manage_router.subprocess, "run", fake_run):
        try:
            out = drive(scenario(w))
        finally:
            gate.set()
    _record("F1 a being removal cancelled while its subprocess runs keeps the "
            "per-agent lock until the subprocess returns (the Lounge is "
            "refused meanwhile); then it is released",
            out["blocked"] and out["cancelled"] and out["lock_held"] is True
            and out["lounge_meanwhile"] == 409 and out["released"] is True,
            f"out={out}")


# ── G: nothing else changed for a request that waits ────────────────────────
def section_g() -> None:
    print("[G] a request that waits is answered as before; the guard refuses "
          "a coroutine")

    async def plain(w) -> dict:
        out: dict = {}
        r = await _wbc_model(w, QWEN)
        out["wbc_model"] = (_status(r), _body(r).get("applied"),
                            w.lock.locked(), turn_lease.lease_busy(w.being))
        r = await _lounge(w, GPT4O)
        out["lounge"] = (_status(r), _body(r).get("ok"),
                         w.lock.locked(), turn_lease.lease_busy(w.being))
        # the lease held by another surface: the route's 409, lock released
        with turn_lease.turn_lease(w.being, "session"):
            r = await _wbc_model(w, QWEN)
            out["wbc_lease_busy"] = (_status(r), w.lock.locked())
            r = await _lounge(w, QWEN)
            out["lounge_lease_busy"] = (_status(r), _body(r), w.lock.locked())
        return out

    with world("own-plain", "agent-own-plain",
               context_window={GPT4O: 110_000}) as w:
        out = drive(plain(w))
    _record("G1 uncancelled, the WBC apply and the Lounge switch answer 200 "
            "and leave lock and lease free",
            out["wbc_model"] == (200, True, False, False)
            and out["lounge"] == (None, True, False, False), f"out={out}")
    _record("G2 the lease held by another surface is still each route's own "
            "409, with the lock given back",
            out["wbc_lease_busy"] == (409, False)
            and out["lounge_lease_busy"] == (409, MODEL_409, False),
            f"out={out}")

    # G3 — the guard's contract changed: `run` is a plain callable that runs
    # on the job's thread. An async callable (the old shape) must fail loudly,
    # never return an un-awaited coroutine as the route's answer.
    src = (REPO / "scripts" / "manage_router.py").read_text(encoding="utf-8")
    start = src.index("    async def _guarded_mutation(")
    guard = src[start:src.index("    def _steward_notes_path(", start)]
    body = guard[guard.index('"""', guard.index('"""') + 3) + 3:]
    _record("G3 _guarded_mutation runs its work through the shared owned job "
            "and no longer holds the lock or the lease in the request "
            "coroutine",
            "owned_job.run(" in body and "async with lock" not in body
            and "await run()" not in body
            and "asyncio.iscoroutine" in body, body[-900:])
    still_async = len(re.findall(
        r"async def _run\(\) -> JSONResponse:\n\s+return await "
        r"asyncio\.to_thread\(_mutate", src))
    _record("G4 no guarded WBC route still wraps its mutation in an async "
            "request-owned _run",
            still_async == 0, f"remaining={still_async}")
    _record("ENV the server import went through the synthetic env fixture "
            "(the real file never read)",
            _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked,
            f"served={_ENV_FIXTURE.served} blocked={_ENV_FIXTURE.blocked}")


def section_h() -> None:
    print("[H] the edges: cancelled before anything is taken; a lease that "
          "cannot be proven; a mutation that raises")

    # H1 — a request cancelled before it ran a single step takes nothing.
    async def before_start(w) -> dict:
        task = asyncio.ensure_future(_wbc_model(w, QWEN))
        task.cancel()                       # before its first step
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        return {"lock": w.lock.locked(),
                "lease": turn_lease.lease_busy(w.being),
                "writes": list(w.letta.writes), "runtime": w.runtime()}

    with world("own-early", "agent-own-early") as w:
        out = drive(before_start(w))
    _record("H1 a request cancelled before its first step takes no lock, no "
            "lease, and writes nothing",
            out == {"lock": False, "lease": False, "writes": [], "runtime": {}},
            f"out={out}")

    # H2 — cancelled during the lock-free preparation (before the guard):
    # nothing is held and the mutation never starts.
    gate, in_prep = threading.Event(), threading.Event()

    def slow_gate(*a, **k):
        in_prep.set()
        gate.wait(60)
        return ("snap-1", None)

    async def during_prep(w) -> dict:
        task = asyncio.ensure_future(_wbc_model(w, QWEN))
        ok = await until(in_prep.is_set)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        held = (w.lock.locked(), turn_lease.lease_busy(w.being))
        gate.set()
        await asyncio.sleep(0.1)            # the prep thread ends; no job follows
        return {"in_prep": ok, "held": held, "after": (
            w.lock.locked(), turn_lease.lease_busy(w.being)),
            "writes": list(w.letta.writes), "runtime": w.runtime()}

    with world("own-prep", "agent-own-prep") as w, \
            mock.patch.object(manage_router, "_snapshot_gate", slow_gate):
        try:
            out = drive(during_prep(w))
        finally:
            gate.set()
    _record("H2 cancelled during the lock-free preparation: nothing held "
            "then or after, the mutation never starts (no marker, no write)",
            out["in_prep"] and out["held"] == (False, False)
            and out["after"] == (False, False) and out["writes"] == []
            and out["runtime"] == {}, f"out={out}")

    # H3 — the lease cannot be PROVEN (its own check faults): the failure
    # reaches the caller, nothing was written, and the lock is given back.
    def broken_lease(*a, **k):
        raise OSError("synthetic lease-folder fault")

    async def lease_fault(w) -> dict:
        out: dict = {}
        with mock.patch.object(oc, "turn_lease", broken_lease), \
                mock.patch.object(w.lease, "turn_lease", broken_lease):
            try:
                await _wbc_model(w, QWEN)
                out["wbc"] = "no exception"
            except OSError:
                out["wbc"] = "OSError"
            out["wbc_lock"] = w.lock.locked()
            try:
                r = await _lounge(w, QWEN)
                out["lounge"] = _status(r)
            except OSError:
                out["lounge"] = "OSError"
            out["lounge_lock"] = w.lock.locked()
        out["writes"] = list(w.letta.writes)
        return out

    with world("own-fault", "agent-own-fault") as w:
        out = drive(lease_fault(w))
    _record("H3 a turn lease that cannot be proven fails the request with "
            "nothing written, and the per-agent lock is given back (both "
            "doors)",
            out["wbc"] == "OSError" and out["wbc_lock"] is False
            and out["lounge"] == "OSError" and out["lounge_lock"] is False
            and out["writes"] == [], f"out={out}")

    # H4 — the mutation itself raises after the lease is held: the sanitized
    # failure is answered, and both guards are released.
    def boom(*a, **k):
        raise RuntimeError(SECRET)

    async def mutation_raises(w) -> dict:
        out: dict = {}
        with mock.patch.object(model_swap, "two_step_model_swap", boom):
            r = await _wbc_model(w, QWEN)
            out["wbc"] = (_status(r), SECRET in bytes(r.body).decode())
            out["wbc_free"] = (w.lock.locked(), turn_lease.lease_busy(w.being))
            r = await _lounge(w, QWEN)
            out["lounge"] = (_status(r), SECRET in bytes(r.body).decode())
            out["lounge_free"] = (w.lock.locked(),
                                  turn_lease.lease_busy(w.being))
        out["pending"] = (w.runtime().get("model_pending") or {}).get("handle")
        return out

    with world("own-raise", "agent-own-raise") as w, hearth_logs() as cap:
        out = drive(mutation_raises(w))
    _record("H4 a swap that raises under the lease: both doors answer their "
            "sanitized 500 (no exception text on the wire or in the log), "
            "lock and lease are released, and the marker written first stays "
            "owed",
            out["wbc"] == (500, False) and out["wbc_free"] == (False, False)
            and out["lounge"] == (500, False)
            and out["lounge_free"] == (False, False)
            and out["pending"] == QWEN
            and not any(SECRET in ln for ln in cap.lines), f"out={out}")


def section_i() -> None:
    """Fix-round regressions using the actual request jobs and real leases."""
    async def enter_cancel(w):
        def resolve(*a):
            w.letta._maybe_block("enter")
            return "synthetic-conversation"
        with mock.patch.object(being_config, "conversation_id_for", resolve), \
                mock.patch.object(server.conversation_history, "list_visible_messages", lambda *a, **k: []):
            w.letta.block_on("enter")
            out = await cancel_while_blocked(w, lambda: server.enter_profile(
                server.ProfileEnterRequest(being=w.being, label="Study")))
            await let_finish(w, out)
        return out
    with world("own-enter", "synthetic-enter") as w:
        try:
            out = drive(enter_cancel(w))
        finally:
            w.letta.resume.set()
    _record("I1 profile enter cancellation retains BOTH guards to job end",
            out["lock_held"] and out["lease_held"] and out["released"], f"out={out}")

    async def profile_race(w):
        paused, resume = threading.Event(), threading.Event()
        current = {"model": OLD}
        first = {"yes": True}
        def profiles(b):
            result = [{"label": "Study", "model": current["model"]}]
            if first["yes"]:
                first["yes"] = False
                paused.set()
                resume.wait(30)
            return result
        def commit(b, label, **kw):
            if kw["model"] == GPT4O:
                raise OSError(SECRET)
            current.update(kw)
        with mock.patch.object(being_config, "conversation_profiles", profiles), \
                mock.patch.object(being_config, "conversation_id_for", lambda *a: "synthetic-thread"), \
                mock.patch.object(being_config, "update_profile_fields", commit):
            b = asyncio.create_task(server.switch_profile_model(server.ProfileModelRequest(
                being=w.being, label="Study", model=GPT4O)))
            try:
                await until(paused.is_set)
                await server.switch_profile_model(server.ProfileModelRequest(
                    being=w.being, label="Study", model=QWEN))
            finally:
                resume.set()
            detail = ""
            try:
                await b
            except HTTPException as exc:
                detail = exc.detail
        return current["model"], w.letta.repins[-1], detail
    with world("own-profile-race", "synthetic-profile-race") as w:
        out = drive(profile_race(w))
    _record("I2 paused profile prep / intervening swap / failed commit rolls back to FRESH model",
            out[0] == QWEN and out[1] == QWEN and "restored" in out[2], f"out={out}")

    async def stale_repair(w):
        await _lounge(w, GPT4O)
        w.letta.writes.clear()
        with mock.patch.object(server.render_orientation, "refresh_generated", return_value=False) as refresh:
            response = await server.agent_model_update(server.ModelUpdateRequest(
                being=w.being, model=QWEN, repair=True))
        return _body(response), list(w.letta.writes), w.letta.cfg.handle, refresh.call_count
    with world("own-repair", "synthetic-repair") as w:
        body, writes, handle, refreshes = drive(stale_repair(w))
    _record("I3 stale repair after another completed swap writes NOTHING and returns current state",
            writes == [] and refreshes == 0 and handle == GPT4O and body.get("repair_superseded") is True
            and body.get("model") == GPT4O and body.get("settlement_owed") is False,
            f"body={body} writes={writes} handle={handle} orientation_refreshes={refreshes}")

    async def unknown_repair(w):
        w.letta.cfg.handle = None
        w.letta.cfg.model = None
        response = await server.agent_model_update(server.ModelUpdateRequest(
            being=w.being, model=QWEN, repair=True))
        return _body(response), list(w.letta.writes)
    with world("own-repair-unknown", "synthetic-repair-unknown") as w:
        body, writes = drive(unknown_repair(w))
    _record("I6 a repair whose live handle is unreadable offers Refresh, with ZERO writes",
            body.get("model_state_unknown") is True and body.get("model") is None
            and writes == [], f"body={body} writes={writes}")

    for failed_call in range(3, 13):
        # retrieve #1, naked update #2, retrieve #3, reasoning update #4,
        # retrieve #5, settings retrieve #6, window update/read #7/#8,
        # temperature read/update/read #9/#10/#11, FINAL read #12.
        async def partial(w, recovery_fails=False):
            count = {"n": 0, "failed": False}
            old_read, old_write = w.letta.agents.retrieve, w.letta.agents.update
            def call(fn, **kw):
                count["n"] += 1
                if count["n"] == failed_call or (count["failed"] and recovery_fails):
                    count["failed"] = True
                    raise ConnectionError(SECRET)
                return fn(**kw)
            with mock.patch.object(w.letta.agents, "retrieve", lambda **kw: call(old_read, **kw)), \
                    mock.patch.object(w.letta.agents, "update", lambda **kw: call(old_write, **kw)):
                response = await _lounge(w, QWEN)
            return _body(response), w.letta.cfg.handle
        with world(f"own-partial-{failed_call}", f"synthetic-partial-{failed_call}") as w:
            body, handle = drive(partial(w))
        _record(f"I4 failure at Letta call {failed_call} reports actual landed model and owed state",
                body.get("model_after") == QWEN and handle == QWEN
                and body.get("settlement_owed") is True and SECRET not in str(body), f"body={body}")
        if failed_call in (4, 12):
            with world("own-unknown", "synthetic-unknown") as w:
                body, handle = drive(partial(w, True))
            _record(f"I5 call {failed_call} + failed recovery read reports UNKNOWN, never a verified requested model",
                    body.get("model_state_unknown") is True and body.get("model_after") is None
                    and body.get("settlement_owed") is True and "refresh" in body.get("detail", "").lower(),
                    f"body={body}")

    async def missing_record(w):
        original_load = being_config.load
        def load(*a, **kw):
            if threading.current_thread().name == "hearth-model-update":
                raise OSError("synthetic manifest read failure")
            return original_load(*a, **kw)
        def swap_then_raise(client, agent_id, target, **kw):
            client.agents.update(agent_id=agent_id, model=target)
            raise ConnectionError(SECRET)
        with mock.patch.object(being_config, "load", load), \
                mock.patch.object(model_swap, "two_step_model_swap", swap_then_raise):
            return _body(await _lounge(w, QWEN))
    with world("own-recovery-record", "synthetic-recovery-record") as w:
        body = drive(missing_record(w))
    _record("I7 unreadable owed record does not discard the known recovery model",
            body.get("model_after") == QWEN and body.get("model_state_unknown") is False
            and body.get("settlement_owed") is True, f"body={body}")


def section_j() -> None:
    # N2C-1: interruption must preserve the non-default goal across doors.
    for failed_call in (3, 4):
        for repair_door in ("Lounge", "WBC", "Session"):
            async def scenario(w):
                w.letta.cfg.max_reasoning_tokens = 4096
                count = {"n": 0}
                read, write = w.letta.agents.retrieve, w.letta.agents.update
                def call(fn, **kw):
                    count["n"] += 1
                    if count["n"] == failed_call:
                        raise ConnectionError(SECRET)
                    return fn(**kw)
                with mock.patch.object(w.letta.agents, "retrieve", lambda **kw: call(read, **kw)), \
                        mock.patch.object(w.letta.agents, "update", lambda **kw: call(write, **kw)):
                    first = _body(await _lounge(w, QWEN))
                pending = dict(w.runtime().get("model_pending", {}))
                if repair_door == "Lounge":
                    await server.agent_model_update(server.ModelUpdateRequest(
                        being=w.being, model=QWEN, repair=True))
                elif repair_door == "WBC":
                    await _wbc_model(w, QWEN)
                else:
                    import run_session
                    run_session.two_step_model_swap(w.letta, w.agent, QWEN, False, being=w.being)
                return first, pending, w.letta.cfg.max_reasoning_tokens, w.runtime()
            with world("budget-retry-check", "synthetic-budget-retry") as w:
                first, pending, budget, runtime = drive(scenario(w))
            _record(f"J1 call {failed_call} interruption then {repair_door} repair preserves 4096",
                    first.get("settlement_owed") is True
                    and pending.get("expected_mrt") == 4096 and budget == 4096
                    and "model_pending" not in runtime,
                    f"pending={pending} budget={budget} runtime={runtime}")

    for failed_call in (3, 4):
        async def session_origin(w):
            import run_session
            w.letta.cfg.max_reasoning_tokens = 4096
            count = {"n": 0}
            read, write = w.letta.agents.retrieve, w.letta.agents.update
            def call(fn, **kw):
                count["n"] += 1
                if count["n"] == failed_call:
                    raise ConnectionError(SECRET)
                return fn(**kw)
            with mock.patch.object(w.letta.agents, "retrieve", lambda **kw: call(read, **kw)), \
                    mock.patch.object(w.letta.agents, "update", lambda **kw: call(write, **kw)):
                with contextlib.suppress(ConnectionError):
                    run_session.two_step_model_swap(w.letta, w.agent, QWEN, False, being=w.being)
            pending = dict(w.runtime().get("model_pending", {}))
            await _wbc_model(w, QWEN)
            return pending, w.letta.cfg.max_reasoning_tokens, w.runtime()
        with world("session-budget-check", "synthetic-session-budget") as w:
            pending, budget, runtime = drive(session_origin(w))
        _record(f"J3 Session call {failed_call} interruption then WBC repair preserves 4096",
                pending.get("expected_mrt") == 4096 and budget == 4096
                and "model_pending" not in runtime,
                f"pending={pending} budget={budget} runtime={runtime}")

    for door in ("Lounge", "Session"):
        async def cannot_save(w):
            import run_session
            original = model_swap.mark_settlement_pending
            def fail_goal(*args, **kw):
                if kw.get("expected_mrt") is not None:
                    raise OSError("synthetic goal write failure")
                return original(*args, **kw)
            with mock.patch.object(model_swap, "mark_settlement_pending", fail_goal):
                if door == "Lounge":
                    await _lounge(w, QWEN)
                else:
                    with contextlib.suppress(OSError):
                        run_session.two_step_model_swap(w.letta, w.agent, QWEN, False, being=w.being)
            return list(w.letta.writes)
        with world("goal-write-check", "synthetic-goal-write") as w:
            writes = drive(cannot_save(w))
        _record(f"J4 {door} refuses BEFORE any model write when durable goal cannot be saved",
                writes == [], f"writes={writes}")

    async def shutdown_wait():
        gate, started = threading.Event(), threading.Event()
        lock = asyncio.Lock()
        await lock.acquire()
        def job():
            started.set()
            gate.wait(30)
            return 1
        request = asyncio.create_task(owned_job.run("unit-j5", job, lock=lock))
        shutdown_task = None
        try:
            await until(started.is_set)
            request.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await request
            async def drain():
                if hasattr(owned_job, "shutdown"):
                    await owned_job.shutdown()
            shutdown_task = asyncio.create_task(drain())
            await asyncio.sleep(0.02)
            held = lock.locked() and not shutdown_task.done()
        finally:
            gate.set()
            await until(lambda: not lock.locked())
            if shutdown_task is not None:
                await shutdown_task
        return held, lock.locked()
    held, locked = drive(shutdown_wait())
    _record("J5 application shutdown waits for active workers, then acknowledges their lock release",
            held and not locked, f"held_while_running={held} locked_after={locked}")

    with world("session-repair-check", "synthetic-session-repair", handle=QWEN) as w:
        import run_session
        w.letta.cfg.max_reasoning_tokens = 0
        result = run_session.two_step_model_swap(w.letta, w.agent, QWEN, False, being=w.being)
        runtime = w.runtime()
        _record("J6 Session repair starting without a marker finishes its newly recorded settlement",
                result is True and "model_pending" not in runtime,
                f"result={result} runtime={runtime}")

    # N2C-3: select the running -> stopped -> queued -> close ordering.
    started, gate, sampled, resume = (threading.Event() for _ in range(4))
    class CountLock(asyncio.Lock):
        releases = 0
        def release(self):
            self.releases += 1
            super().release()
    lock = CountLock()
    loop = asyncio.new_event_loop()
    def job():
        started.set()
        gate.wait(30)
        return JSONResponse(status_code=200, content={"detail": SECRET})
    async def launch():
        await lock.acquire()
        t = asyncio.create_task(owned_job.run("unit-j2", job, lock=lock))
        await until(started.is_set)
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t
        gate.set()
        await until(sampled.is_set)
    real_running = loop.is_running
    def running():
        value = real_running()
        if threading.current_thread().name == "hearth-unit-j2":
            sampled.set()
            resume.wait(30)
        return value
    with hearth_logs() as cap, mock.patch.object(loop, "is_running", running):
        try:
            loop.run_until_complete(launch())
            held_before_end = lock.locked() and lock.releases == 0
            resume.set()
            for th in threading.enumerate():
                if th.name == "hearth-unit-j2":
                    th.join(30)
            if hasattr(owned_job, "drain_completed"):
                owned_job.drain_completed(loop)
                owned_job.drain_completed(loop)
        finally:
            resume.set()
            gate.set()
            loop.close()
    lines = [ln for ln in cap.lines if "stage=unit-j2" in ln]
    _record("J2 shutdown drains accepted-but-discarded delivery exactly once after worker ends",
            held_before_end and not lock.locked() and lock.releases == 1
            and len(lines) == 1 and SECRET not in str(lines),
            f"held_before_end={held_before_end} locked={lock.locked()} releases={lock.releases} lines={lines}")


def section_k() -> None:
    """N2N-1: consume actual GETs before and after a cancelled job finishes."""
    import httpx
    import probe_lounge_model_settle_units as page_probe

    async def scenario(w):
        read, write = w.letta.agents.retrieve, w.letta.agents.update
        guards = []
        def retrieve(**kw):
            guards.append((w.lock.locked(), turn_lease.lease_busy(w.being)))
            state = read(**kw)
            state.model_dump = lambda mode=None: {"llm_config": state.llm_config.model_dump()}
            return state
        def update(**kw):
            if kw.get("model") is not None:
                w.letta._maybe_block("before-model")
            return write(**kw)
        # Deliberately stale list snapshot: reconciliation must re-read under
        # both guards even if agents.list began before the job completed.
        snapshot = types.SimpleNamespace(id=w.agent, name=w.being,
            model_dump=lambda mode=None: {"llm_config": {"handle": OLD}})
        with mock.patch.object(server, "_list_all_agents", lambda: [snapshot]), \
                mock.patch.object(server, "_blocks_for", lambda *a: []), \
                mock.patch.object(w.letta.agents, "retrieve", retrieve), \
                mock.patch.object(w.letta.agents, "update", update):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
                                         base_url="http://test") as browser:
                async def refresh():
                    response = await browser.get("/api/agents", params={"reconcile_model": w.being})
                    assert response.status_code == 200
                    return response.json()
                w.letta.block_on("before-model")
                task = asyncio.create_task(_lounge(w, QWEN))
                try:
                    assert await until(w.letta.paused.is_set)
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    held = w.lock.locked() and turn_lease.lease_busy(w.being)
                    before_writes = list(w.letta.writes)
                    during = await refresh()
                    read_only = w.letta.writes == before_writes
                finally:
                    w.letta.resume.set()
                    await until(lambda: not w.lock.locked())
                    await asyncio.gather(task, return_exceptions=True)
                guards.clear()
                before_writes = list(w.letta.writes)
                after = await refresh()
                guarded = guards == [(True, True)]
                read_only = read_only and w.letta.writes == before_writes
                # A cross-process owner can hold just the lease.
                with turn_lease.turn_lease(w.being, "synthetic-other-door"):
                    lease_only = await refresh()
                return held, during, after, lease_only, guarded, read_only

    with world("settle-check", "synthetic-refresh-check") as w:
        held, during, after, lease_only, guarded, read_only = drive(scenario(w))
    page = page_probe.PAGE.read_text(encoding="utf-8")
    parts = [page_probe._block(page, marker) for marker in page_probe._PAGE_PARTS]
    harness = page_probe._HARNESS.split("var OWED =", 1)[0] + r"""
(async function () {
  reset(); script = [{status: 200, reject: true}];
  await choose('openai-proxy/qwen3.5-27b');
  script = [{status: 200, body: DURING}];
  await press(noteButton());
  const during = {model: agents[0].chat_model, select: elModel.value,
                  note: noteText(), button: noteButton() && noteButton().textContent,
                  cue: lastCue()};
  script = [{status: 200, body: AFTER}];
  if (noteButton()) await press(noteButton());
  console.log(JSON.stringify({during, after: {model: agents[0].chat_model,
    select: elModel.value, note: noteText(), cue: lastCue()}, calls}));
})();
"""
    harness = harness.replace("DURING", json.dumps(during)).replace("AFTER", json.dumps(after))
    result = page_probe._run_node(parts, harness)
    _record("K1 lost answer Refresh stays unknown while the first model write is running",
            held and read_only and result is not None and result.get("during", {}).get("model") is None
            and result["during"]["select"] == "" and result["during"]["button"] == "Refresh"
            and "unknown" in result["during"]["note"].lower()
            and "model now" not in (result["during"]["cue"] or ""), f"rows={during} page={result}")
    _record("K2 after completion Refresh reads the final model under both guards without writes",
            guarded and read_only and after[0].get("chat_model") == QWEN
            and after[0].get("model_settle_owed") is False
            and result is not None and result.get("after") == {
                "model": QWEN, "select": QWEN, "note": None, "cue": f"model now {QWEN}"}
            and all(c["url"] == "/api/agents?reconcile_model=settle-check" for c in result["calls"][1:]),
            f"guarded={guarded} rows={after} page={result}")
    _record("K3 a lease-only owner also keeps read-only Refresh unresolved",
            lease_only[0].get("model_state_unknown") is True
            and lease_only[0].get("chat_model") is None, f"rows={lease_only}")


def main() -> int:
    print("probe_settlement_ownership_units — one owner for lock, lease and "
          "mutation (I1)")
    section_a()
    section_b()
    section_c()
    section_d()
    section_e()
    section_f()
    section_g()
    section_h()
    section_i()
    section_j()
    section_k()
    failed = [c for c, ok, _ in _results if not ok]
    print(f"\nSummary: {len(_results) - len(failed)}/{len(_results)} PASS"
          + (f" — {len(failed)} FAILED" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
