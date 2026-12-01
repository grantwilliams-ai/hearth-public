#!/usr/bin/env python3
"""Probe — FIXW5 (deep-scan Wave 5): guarded-mutation parity units.

Hermetic backend units (no live Letta, no network, no vault writes) pinning the
Wave-5 findings — the guarded-mutation residuals. One section per finding;
sections land checkpoint by checkpoint:

  A. BUG-05 — POST /api/agent/model (the Lounge dropdown's quick swap) at FULL
     parity with the WBC guarded path (HEARTH_STATE §18): in-process lock +
     cross-process turn lease (holder "lounge-mutation") on the SAME lock
     object and lease file the converse owner holds (§13 [FIXW1]); allow-list;
     API-target window clamp with the manifest override; runtime.model
     manifest record; the WBC snapshot-gate call; and the route's
     pre-existing 409 body BYTE-PRESERVED across all three busy paths
     (lock held / lease busy / lease lost at acquire).

  B. BUG-16 — capability_apply persists the requested capability flags UNDER
     the guard (inside _mutate, lock+lease held), not in lock-free _prep — so
     a busy 409 leaves the manifest BYTE-unchanged, matching the refusal's
     applied:false claim. Persist-then-classify order preserved; the
     persist-failure refusal fires from under the guard with the same body.

  C. BUG-17 — block_apply / block_metadata_apply revalidate the Hearth-owned
     gates on a FRESH read UNDER the guard (the _prep reads were lock-free —
     a TOCTOU window): a block flipped read_only, a value grown past the
     limit, a value changed since the plan read, or a detached label each
     refuse 409 "block changed underneath this edit (…) — re-plan and retry"
     with the update NEVER issued. Drift is simulated by a stub whose
     blocks.list returns snapshot v1 on the first call (_prep) and v2 after
     (the under-guard re-read). RIDER PIN: no block VALUE text ever appears
     in any response (the digest-compare approach — needle scan below).

  D. BUG-27 — the apply_capabilities.py CLI takes the being's REAL turn lease
     (holder "apply-capabilities", non-blocking) around a LIVE reconcile: a
     pre-held flock (second fd, same process — per-OFD semantics) refuses
     with rc 2 + a legible stderr line and ZERO Letta calls; --dry-run is
     lease-indifferent (read-only); a free lease reconciles with the lease
     entered and released. main() is driven in-process with letta_client.Letta
     patched to a recorder — no network, no real .env read.

  E. P2-O2 — the WBC model apply and the Lounge switch run ONE shared post-swap
     step (model_swap.apply_post_swap_settings): the delegation is pinned, and
     the Letta calls after the swap, the bodies, the warning lines and the
     manifest record are pinned byte-identically for API / llama.cpp / Ollama
     targets, a failing settings write and a failing record.

  S. The autonomous-Sessions switch (pre-move-in close-out N6, 2026-10-09) —
     POST /api/manage/agents/{name}/autonomous-sessions/apply persists
     capabilities.autonomous_sessions UNDER the guard on the REAL app: a held
     turn lease (a Session or day turn) or a held per-agent lock (a Lounge turn)
     is the WBC busy 409 with the manifest BYTE-unchanged; a free write runs
     with both guards held under the holder "autonomous-sessions-apply".

Harness: imports server.py (the test_converse_spine pattern — module import
is side-effect-safe; the Letta client object is constructed but never called)
and drives the real routes over TestClient. The per-agent lock is server's
real _get_lock object; the turn lease is the REAL flock module pointed at a
temp LEASES_DIR (so lease-held really means a kernel flock is held). Letta is
a benign stub on server.client; the swap/clamp seams are the shared
model_swap helpers, patched per-case with recorders.

Family sibling: probes/probe_conc001_* (the frozen §18 contract). This file is
NEW so that family stays byte-unmodified (the Wave-5 ground rule).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import tempfile
import threading
import types
import uuid
from contextlib import contextmanager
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
# exact-path fixture, so this probe neither needs nor reads the real file (and
# a call that escaped its stub could only reach a dead local port).
with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402 — lazy Letta client; never called (stubbed per case)
# Kimi M2: the model switch routes ask the Conductor's one-local-model rule,
# which reads the live program and house. Every case below that is not about
# it runs with the gate answering "no reason"; case_model_switch_day_gate
# puts the real one back over a private house.
_REAL_SWITCH_GATE = server._model_switch_refusal
server._model_switch_refusal = lambda being, model: None
import being_config  # noqa: E402
import conductor  # noqa: E402 — the gate's own rule (case_model_switch_day_gate)
import manage_router  # noqa: E402 — sections B/C drive the WBC routes directly
import model_swap  # noqa: E402
import orchestra_common as oc_mod  # noqa: E402 — what server calls `oc`
import turn_lease as turn_lease_mod  # noqa: E402 — the REAL flock module

import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

BEING = "wave5"
AGENT_ID = "agent-SECRET-DO-NOT-LEAK-FIXW5"
MODEL_LOCAL = "ollama/m-local"
MODEL_API = "api/m-target"
ALLOW = {MODEL_LOCAL, MODEL_API}
MANIFEST_WINDOW = 62000   # the operator context_window override in the manifest

# The route's PRE-EXISTING 409 body — byte-pinned. One body must serve all
# three refusal paths (lock held / lease busy / lease lost at acquire).
MODEL_409 = ('{"error":"agent_busy","message":"agent is busy — try again '
             'after the current turn completes."}')
# /api/converse's pre-existing fast-409 fields (plus the durable turn ID).
CONVERSE_409 = ('{"error":"agent_busy","message":"This being is currently '
                'processing another request; only one active request per '
                'being is allowed."}')

_results: list[tuple[str, bool, str]] = []
_LEAK_NEEDLES: list[str] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {case}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


# ── benign Letta stub (server.client) ────────────────────────────────────────
class StubLLM:
    def __init__(self, cw=32000, mt=4096):
        self.handle = "m0"
        self.model = "m0"
        self.context_window = cw
        self.max_tokens = mt
        self.max_reasoning_tokens = 1024

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "context_window": self.context_window,
                "max_tokens": self.max_tokens,
                "max_reasoning_tokens": self.max_reasoning_tokens}


class StubClient:
    """Benign stand-in for server.client: records updates, keeps stateful
    llm_config so a clamp write reads back. Never networks."""
    def __init__(self):
        self.updates: list[dict] = []
        self.llm = StubLLM()
        outer = self

        class _Agents:
            def retrieve(self, agent_id=None):
                return types.SimpleNamespace(llm_config=outer.llm)

            def update(self, agent_id=None, model=None, llm_config=None):
                outer.updates.append({"model": model, "llm_config": llm_config})
                if isinstance(llm_config, dict) and "context_window" in llm_config:
                    outer.llm.context_window = llm_config["context_window"]
                if model is not None:
                    outer.llm.handle = outer.llm.model = model
                return None

        self.agents = _Agents()


def _write_being(beings_root: Path, capabilities: dict | None = None) -> None:
    beings_root.mkdir(parents=True, exist_ok=True)
    data = {"schema_version": 1, "status": "active",
            "agent_id": AGENT_ID, "name": BEING,
            "context_window": MANIFEST_WINDOW,
            "primary_conversation": {"mode": "implicit"}}
    if capabilities is not None:
        data["capabilities"] = capabilities
    (beings_root / f"{BEING}.yaml").write_text(
        yaml.safe_dump(data), encoding="utf-8")


@contextmanager
def base_fixture(allow=frozenset(ALLOW)):
    """Temp beings root + temp REAL lease dir + benign Letta stub + patched
    allow-list and snapshot gate (recorder). Yields a namespace of handles."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        leases_root = tmp / "leases"
        _write_being(beings_root)
        stub = StubClient()
        turn_store = server.TurnStore(tmp / "turns.sqlite3")
        snap_calls: list[tuple] = []

        def _snap_gate(name, kind, supplied, probes_root):
            snap_calls.append((name, kind, supplied, probes_root))
            return (None, None)

        with contextlib.ExitStack() as stack:
            for p in (
                mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
                mock.patch.object(turn_lease_mod, "LEASES_DIR", leases_root),
                mock.patch.object(server, "client", stub),
                mock.patch.object(server, "_turn_store", lambda: turn_store),
                mock.patch.object(server, "_archived_agent_ids", lambda: set()),
                mock.patch.object(server, "_model_allowlist", lambda: set(allow)),
                # create=True: the attribute does not exist on the PRE-FIXW5
                # module — the red run must reach the assertions, not crash.
                mock.patch.object(server, "_snapshot_gate", _snap_gate,
                                  create=True),
            ):
                stack.enter_context(p)
            yield types.SimpleNamespace(
                tmp=tmp, beings_root=beings_root, leases_root=leases_root,
                stub=stub, snap_calls=snap_calls)


def _post_model(model: str):
    resp = TestClient(server.app).post(
        "/api/agent/model", json={"being": BEING, "model": model})
    _LEAK_NEEDLES.append(resp.text)
    return resp


def _swap_recorder(calls: list, takes: bool = True, mrt: bool = True):
    """The swap seam as a recorder. Like a real swap it MOVES the stub's live
    handle; takes=False is the swap Letta acknowledged without the model
    changing (the shared step must then refuse to settle — integration
    review I1); mrt=False is a swap whose reasoning budget did not read back
    (mrt_preserved False — I7)."""
    def _fake(client, agent_id, target, **kw):
        calls.append((agent_id, target))
        if takes:
            client.llm.handle = client.llm.model = target
        return {"before": "m0", "after": target, "mrt_preserved": mrt}
    return _fake


def _hold_lock():
    """Hold server's real per-agent asyncio lock from outside a running loop
    (free-acquire never awaits; locked() is loop-independent)."""
    lock = server._get_lock(AGENT_ID)
    asyncio.run(lock.acquire())
    return lock


# ── A1–A3 + rider: the byte-preserved 409 across all three busy paths ───────
def case_busy_bodies():
    print("A1/A2/A3 — one byte-preserved 409 across lock/lease/race paths")
    bodies: dict[str, str] = {}

    with base_fixture() as fx, \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder(calls := [])):
        # A1: in-process lock held (swap-mid-turn, same-process surfaces).
        lock = _hold_lock()
        try:
            r = _post_model(MODEL_LOCAL)
            bodies["lock"] = r.text
            _record("A1 lock-held -> 409", r.status_code == 409)
            _record("A1 body byte-exact", r.text == MODEL_409, r.text)
        finally:
            lock.release()

        # A2: REAL turn lease held (swap-mid-turn, cross-process surfaces —
        # a Session / Orchestra-day turn). Pre-fix code had no lease check.
        cm = turn_lease_mod.turn_lease(BEING, "session", blocking=False)
        cm.__enter__()
        try:
            r = _post_model(MODEL_LOCAL)
            bodies["lease"] = r.text
            _record("A2 lease-held -> 409 (swap-mid-turn exclusion)",
                    r.status_code == 409, f"got {r.status_code}")
        finally:
            cm.__exit__(None, None, None)

        # A3: lease lost at acquire (the pre-check→acquire race loser): the
        # pre-check is silenced, the REAL flock is held -> enter raises.
        cm = turn_lease_mod.turn_lease(BEING, "session", blocking=False)
        cm.__enter__()
        try:
            with mock.patch.object(oc_mod, "lease_busy", lambda name: False):
                r = _post_model(MODEL_LOCAL)
            bodies["race"] = r.text
            _record("A3 lease-lost-at-acquire -> 409",
                    r.status_code == 409, f"got {r.status_code}")
        finally:
            cm.__exit__(None, None, None)

        _record("A-rider all three refusal bodies byte-identical",
                len(set(bodies.values())) == 1
                and bodies.get("lock") == MODEL_409,
                repr(bodies))
        _record("A1-3 no mutation reached the swap seam", calls == [],
                repr(calls))


# ── A5: an unsettled record is not "busy" ────────────────────────────────────
def case_unresolved_words():
    print("A5 — a switch refused by an unsettled record says so, not 'busy'")

    def _unresolved(name, holder, *, blocking=True, **kw):
        raise turn_lease_mod.LeaseUnresolved(name, 1)

    with base_fixture() as fx, \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder(calls := [])), \
            mock.patch.object(oc_mod, "lease_busy", lambda name: False), \
            mock.patch.object(oc_mod, "turn_lease", _unresolved):
        r = _post_model(MODEL_LOCAL)
        body = r.json() if r.status_code == 409 else {}
        _record("A5 lease free but a turn unresolved -> 409 turn_unresolved "
                "with the recovering sentence; nothing swapped, lock free",
                r.status_code == 409 and r.text != MODEL_409
                and body.get("error") == "turn_unresolved"
                and body.get("message") == (
                    "being is recovering its previous answer after an "
                    "interruption; nothing was changed")
                and calls == [] and fx.stub.updates == []
                and server._get_lock(AGENT_ID).locked() is False,
                r.text[:200])


# ── A6: a turn store that cannot be read is not "busy" and not bare ──────────
def case_turn_store_unreadable():
    print("A6 — a lease refused because the turn store cannot be read answers "
          "the house's sentence and a reference, on every lease-taking route")
    secret = "A6-SQLITE-SENTINEL /mnt/secret/turns.sqlite"

    def _unreadable(name, holder, *, blocking=True, **kw):
        raise server.turn_store_mod.TurnStoreUnreadable(
            f"turn store could not be read ({secret})")

    words = "the house could not read its turn records, so nothing was started or changed (ref: "

    def _clean(text):
        return (text.startswith(words) and text.endswith(")")
                and "SENTINEL" not in text and "TurnStoreUnreadable" not in text
                and "could not be read" not in text)

    with base_fixture() as fx, \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder(calls := [])), \
            mock.patch.object(oc_mod, "lease_busy", lambda name: False), \
            mock.patch.object(oc_mod, "turn_lease", _unreadable):
        try:
            r = _post_model(MODEL_LOCAL)
            status, text = r.status_code, r.text
            detail = (r.json() or {}).get("detail") if status == 500 else ""
        except Exception as exc:   # an uncaught raise reaches the test client
            status, text, detail = -1, type(exc).__name__, ""
        _record("A6.1 the Lounge model switch -> 500 with the sentence and a "
                "reference; nothing swapped, lock free, no busy line",
                status == 500 and isinstance(detail, str) and _clean(detail)
                and "SENTINEL" not in text and "agent_busy" not in text
                and calls == [] and fx.stub.updates == []
                and server._get_lock(AGENT_ID).locked() is False,
                f"{status} {text[:200]}")

        jobs = (
            ("A6.2 entering a conversation",
             lambda: server._profile_enter_job(BEING, "Study", AGENT_ID)),
            ("A6.3 a conversation's model change",
             lambda: server._profile_model_job(BEING, "Study", MODEL_LOCAL)),
            ("A6.4 an export",
             lambda: server._export_job(BEING, ["never-run"])),
        )
        for label, job in jobs:
            got = None
            try:
                job()
            except server.HTTPException as exc:
                got = (exc.status_code, exc.detail)
            except Exception as exc:
                got = (-1, type(exc).__name__)
            _record(label + " -> the same 500, not an uncaught error",
                    got is not None and got[0] == 500
                    and isinstance(got[1], str) and _clean(got[1]),
                    repr(got)[:200])
        _record("A6.5 a refused export leaves no export marked as running",
                BEING not in server._exports_in_flight,
                repr(server._exports_in_flight))


# ── A4: holder tag + guard order ─────────────────────────────────────────────
def case_holder_tag():
    print("A4 — cross-process lease holder tag + non-blocking acquire")
    seen: list[tuple] = []

    @contextmanager
    def _rec_lease(name, holder, *, blocking=True, **kw):
        seen.append((name, holder, blocking))
        yield

    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder([])), \
            mock.patch.object(model_swap, "is_api_model", lambda h: False), \
            mock.patch.object(oc_mod, "lease_busy", lambda name: False), \
            mock.patch.object(oc_mod, "turn_lease", _rec_lease):
        r = _post_model(MODEL_LOCAL)
        _record("A4 swap 200 with lease entered", r.status_code == 200)
        _record("A4 holder == lounge-mutation, blocking=False, name-keyed",
                seen == [(BEING, "lounge-mutation", False)], repr(seen))


# ── A4b: O4-05 — the Lounge dropdown asks first ─────────────────────────────
def case_lounge_ask_first():
    print("A4b — O4-05: ask_first answers the window warning before any change")
    asked: list[tuple] = []
    answer = {"text": "WARNING-SENTENCE"}

    def _warn(client, agent_id, being, handle, manifest,
              measured_tokens=None, per_message_est=None):
        asked.append((agent_id, being, handle, measured_tokens, per_message_est))
        return answer["text"]

    def _post(**extra):
        resp = TestClient(server.app).post(
            "/api/agent/model",
            json={"being": BEING, "model": MODEL_LOCAL, **extra})
        _LEAK_NEEDLES.append(resp.text)
        return resp

    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder(calls := [])), \
            mock.patch.object(model_swap, "is_api_model", lambda h: False), \
            mock.patch.object(model_swap, "switch_window_warning", _warn), \
            mock.patch.dict(server._LAST_CONTEXT_TOKENS, {AGENT_ID: 54321}):
        r = _post(ask_first=True)
        _record("A4b.1 warning + ask_first -> 200 needs_confirm with the "
                "sentence, ok false",
                r.status_code == 200 and r.json() == {
                    "ok": False, "needs_confirm": True, "being": BEING,
                    "window_warning": "WARNING-SENTENCE"}, r.text)
        _record("A4b.2 nothing changed: no swap, no write, no snapshot gate",
                calls == [] and fx.stub.updates == [] and fx.snap_calls == [],
                repr((calls, fx.stub.updates, fx.snap_calls)))
        _record("A4b.3 the helper got the last turn's measured size and the "
                "per-message estimate",
                asked == [(AGENT_ID, BEING, MODEL_LOCAL, 54321,
                           server.context_weather.TOKENS_PER_MESSAGE_EST)],
                repr(asked))
        lock = server._get_lock(AGENT_ID)
        _record("A4b.4 the lock is free afterwards", not lock.locked())

        # The Steward said yes: the page sends again WITHOUT ask_first.
        asked.clear()
        r = _post()
        _record("A4b.5 no ask_first -> the switch goes on and never asks "
                "(every other caller unchanged)",
                r.status_code == 200 and r.json().get("ok") is True
                and asked == [] and calls == [(AGENT_ID, MODEL_LOCAL)],
                f"{r.status_code} {r.text} asked={asked} calls={calls}")

    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder(calls := [])), \
            mock.patch.object(model_swap, "is_api_model", lambda h: False), \
            mock.patch.object(model_swap, "switch_window_warning", _warn):
        answer["text"] = None
        asked.clear()
        r = _post(ask_first=True)
        _record("A4b.6 ask_first and it fits (no warning) -> the switch goes on",
                r.status_code == 200 and r.json().get("ok") is True
                and "needs_confirm" not in r.json() and len(asked) == 1
                and calls == [(AGENT_ID, MODEL_LOCAL)], f"{r.status_code} {r.text}")
        answer["text"] = "WARNING-SENTENCE"
        asked.clear()
        r = _post(ask_first=True, repair=True)
        _record("A4b.7 a repair never asks",
                asked == [] and "needs_confirm" not in r.text, r.text)
    # The Well-Being Center's plan gets the same measured number (one wire).
    import inspect
    import re as _re
    src = (REPO / "server.py").read_text(encoding="utf-8")
    call = _re.search(r"create_manage_router\((.*?)prefix=\"/api/manage\"", src, _re.S)
    _record("A4b.8 server hands the manage router the measured context size "
            "(a parameter the router really has)",
            bool(call) and "context_tokens=_LAST_CONTEXT_TOKENS.get" in call.group(1)
            and "context_tokens" in inspect.signature(
                manage_router.create_manage_router).parameters)


# ── A5: turn-mid-swap — both halves, on the SAME lock object + lease file ───
def case_turn_mid_swap():
    print("A5 — turn-mid-swap exclusion (lock half + lease half) + shared swap seam")
    started = threading.Event()
    release = threading.Event()
    swap_args: list[tuple] = []

    def gated_swap(client, agent_id, target, **kw):
        swap_args.append((agent_id, target))
        started.set()
        release.wait(timeout=30)
        client.llm.handle = client.llm.model = target   # the swap lands
        return {"before": "m0", "after": target, "mrt_preserved": True}

    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap", gated_swap), \
            mock.patch.object(model_swap, "is_api_model", lambda h: False):
        results: dict = {}

        def _do_post():
            results["swap"] = TestClient(server.app).post(
                "/api/agent/model", json={"being": BEING, "model": MODEL_LOCAL})

        t = threading.Thread(target=_do_post)
        t.start()
        try:
            ok_started = started.wait(timeout=10)
            _record("A5.0 route delegates to the SHARED model_swap seam "
                    "(private copy retired)", ok_started,
                    "two_step_model_swap never called — old private copy?")
            if ok_started:
                _record("A5.0b shared seam got (agent_id, target)",
                        swap_args == [(AGENT_ID, MODEL_LOCAL)], repr(swap_args))
                lock = server._get_lock(AGENT_ID)
                _record("A5.1 in-process lock held mid-swap (same object as "
                        "converse)", lock.locked())
                r = TestClient(server.app).post(
                    "/api/converse", json={"being": BEING, "message": "hi"})
                _LEAK_NEEDLES.append(r.text)
                body = r.json()
                try:
                    durable_turn_id = bool(uuid.UUID(body.get("turn_id", "")))
                except (ValueError, AttributeError):
                    durable_turn_id = False
                expected = json.loads(CONVERSE_409)
                _record("A5.2 converse mid-swap -> its own 409 + durable turn ID",
                        r.status_code == 409 and durable_turn_id
                        and {k: body.get(k) for k in expected} == expected,
                        f"{r.status_code}: {r.text[:120]}")
                got_busy = False
                try:
                    with turn_lease_mod.turn_lease(BEING, "cross-check",
                                                   blocking=False):
                        pass
                except turn_lease_mod.LeaseBusy:
                    got_busy = True
                _record("A5.3 REAL turn lease flocked mid-swap (cross-process "
                        "turn excluded)", got_busy)
        finally:
            release.set()
            t.join(timeout=15)
        r = results.get("swap")
        _record("A5.4 swap completed 200 after release",
                r is not None and r.status_code == 200,
                "" if r is None else f"got {r.status_code}")
        if r is not None:
            _LEAK_NEEDLES.append(r.text)


# ── A7: allow-list ───────────────────────────────────────────────────────────
def case_allowlist():
    print("A7 — allow-list validation (sibling status codes)")
    with base_fixture() as fx, \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder(calls := [])):
        r = _post_model("not/in-list")
        _record("A7.1 unknown handle -> 400", r.status_code == 400,
                f"got {r.status_code}")
        _record("A7.1b detail", r.json().get("detail")
                == "model is not in the allow-list", r.text)
    with base_fixture(allow=frozenset()) as fx, \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder(calls2 := [])):
        r = _post_model(MODEL_LOCAL)
        _record("A7.2 empty allow-list -> 503 (cannot validate)",
                r.status_code == 503, f"got {r.status_code}")
        _record("A7.2b detail", r.json().get("detail")
                == "model allow-list unavailable", r.text)
    _record("A7.3 no mutation on either refusal", calls == [] and calls2 == [])


@contextlib.contextmanager
def _a_roster():
    """A synthetic curated list naming MODEL_API (api) and MODEL_LOCAL
    (local). Stream J1 fix round 8: the shared post-swap step reads a body's
    kind from the list itself (once, telling "unreadable" from "local"), so
    patching is_api_model alone no longer classifies a synthetic handle
    there. Since the integration review's I4 every Lounge case that expects a
    200 needs it: without the list the window is undecided (ModelNotListed),
    which the route used to hide behind ok:true and now answers as the
    unfinished 500 — A4/A5/A9/A10/A12 passed only because it was hidden."""
    with tempfile.TemporaryDirectory() as td:
        mo = Path(td) / "mo.json"
        mo.write_text(json.dumps({
            "api_models": [{"value": MODEL_API}],
            "local_models": [{"value": MODEL_LOCAL}]}), encoding="utf-8")
        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", mo):
            yield


# ── A8: window clamp (API target; local reduce-only clamp [FIXW6]; override) ─
def case_window_clamp():
    print("A8 — API-target window clamp, manifest override, local clamp (FIXW6)")
    clamp_calls: list[tuple] = []

    def _fake_clamp(client, handle, override=None, current_max_tokens=None):
        clamp_calls.append((handle, override, current_max_tokens))
        return 64000

    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder([])), \
            mock.patch.object(model_swap, "is_api_model",
                              lambda h: h == MODEL_API), \
            mock.patch.object(model_swap, "clamp_window", _fake_clamp):
        r = _post_model(MODEL_API)
        _record("A8.1 API swap 200", r.status_code == 200, r.text[:120])
        _record("A8.2 clamp called with the MANIFEST override + live max_tokens",
                clamp_calls == [(MODEL_API, MANIFEST_WINDOW, 4096)],
                repr(clamp_calls))
        cw_updates = [u for u in fx.stub.updates
                      if isinstance(u.get("llm_config"), dict)
                      and u["llm_config"].get("context_window") == 64000]
        _record("A8.3 clamped window written to the agent",
                len(cw_updates) == 1, repr(fx.stub.updates))
        _record("A8.4 context_window_after read back",
                r.json().get("context_window_after") == 64000, r.text)

        clamp_calls.clear()
        fx.stub.updates.clear()
        r = _post_model(MODEL_LOCAL)
        _record("A8.5 local swap 200", r.status_code == 200)
        # FIXW6 (BUG-09 Lounge parity, ruled): a swap onto a LOCAL model now
        # clamps context_window DOWN via model_swap.local_target_window
        # (reduce-only toward the §6 32K default or a lower manifest override) —
        # NOT the generous clamp_window, which stays API-only. Here the agent
        # sits at 64000 (the prior API write) and the manifest override is
        # MANIFEST_WINDOW (62000), so the local swap reduces it to 62000.
        # (Pre-FIXW6 this asserted "local skip: no window write" — the ruled
        # Lounge-parity clamp changed the behavior these two checks pin.)
        local_cw_updates = [
            u for u in fx.stub.updates
            if isinstance(u.get("llm_config"), dict)
            and u["llm_config"].get("context_window") == MANIFEST_WINDOW]
        _record("A8.6 local: generous clamp_window NOT called; window clamped "
                "DOWN (reduce-only) to the override",
                clamp_calls == [] and len(local_cw_updates) == 1,
                f"{clamp_calls!r} {fx.stub.updates!r}")
        _record("A8.7 local context_window_after is the reduced target",
                r.json().get("context_window_after") == MANIFEST_WINDOW, r.text)


# ── A8b: a PER-MODEL override (M2/M3, 2026-10-08) ────────────────────────────
def case_window_per_model():
    """The manifest's context_window may be a per-model map; the Lounge
    switch resolves the entry for the model it lands on (a window chosen for
    one model never caps another). The legacy int stays A8's case."""
    print("A8b — the Lounge switch resolves a PER-MODEL override (M2/M3)")
    clamp_calls: list[tuple] = []

    def _fake_clamp(client, handle, override=None, current_max_tokens=None):
        clamp_calls.append((handle, override, current_max_tokens))
        return 64000

    def _set_override(fx, value) -> None:
        p = fx.beings_root / f"{BEING}.yaml"
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        data["context_window"] = value
        p.write_text(yaml.safe_dump(data), encoding="utf-8")

    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder([])), \
            mock.patch.object(model_swap, "is_api_model",
                              lambda h: h == MODEL_API), \
            mock.patch.object(model_swap, "clamp_window", _fake_clamp):
        _set_override(fx, {MODEL_API: 110000, MODEL_LOCAL: 24000})
        r = _post_model(MODEL_API)
        _record("A8b.1 API swap: clamp gets the API model's own 110,000",
                r.status_code == 200
                and clamp_calls == [(MODEL_API, 110000, 4096)],
                repr(clamp_calls))
        fx.stub.updates.clear()
        r = _post_model(MODEL_LOCAL)
        local = [u for u in fx.stub.updates
                 if isinstance(u.get("llm_config"), dict)
                 and u["llm_config"].get("context_window") == 24000]
        _record("A8b.2 local swap: reduced to the local model's own 24,000",
                r.status_code == 200 and len(local) == 1
                and r.json().get("context_window_after") == 24000,
                f"{fx.stub.updates!r} {r.text}")
        _set_override(fx, {MODEL_LOCAL: 24000})
        clamp_calls.clear()
        r = _post_model(MODEL_API)
        _record("A8b.3 an API model with no entry of its own: clamp gets None "
                "(its derived window)",
                r.status_code == 200
                and clamp_calls == [(MODEL_API, None, 4096)],
                repr(clamp_calls))


# ── A9: manifest runtime.model record ────────────────────────────────────────
def case_manifest_record():
    print("A9 — runtime.model recorded additively; write failure honest")
    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder([])), \
            mock.patch.object(model_swap, "is_api_model", lambda h: False):
        r = _post_model(MODEL_LOCAL)
        data = yaml.safe_load(
            (fx.beings_root / f"{BEING}.yaml").read_text(encoding="utf-8"))
        _record("A9.1 runtime.model recorded",
                data.get("runtime", {}).get("model") == MODEL_LOCAL,
                repr(data.get("runtime")))
        _record("A9.2 other manifest keys preserved (additive write)",
                data.get("agent_id") == AGENT_ID
                and data.get("context_window") == MANIFEST_WINDOW
                and data.get("status") == "active", repr(data))
        _record("A9.3 manifest_recorded true in the body",
                r.json().get("manifest_recorded") is True, r.text)

        # Failure leg: manifest dir read-only. Since Grok's manual review of
        # J3 (finding 2) the settlement-owed marker is written BEFORE the swap,
        # and a settings file that cannot be written refuses the switch with
        # nothing changed — the sanitized 500, no swap. (A record that fails
        # AFTER a landed swap still answers 200 with manifest_recorded false:
        # section E, E6.)
        swaps: list = []
        fx.beings_root.chmod(0o555)
        try:
            with mock.patch.object(model_swap, "two_step_model_swap",
                                   _swap_recorder(swaps)):
                r = _post_model(MODEL_LOCAL)
            body = r.json() if r.status_code == 500 else {}
            _record("A9.4 unwritable settings file: the switch is refused "
                    "BEFORE the swap (500, no swap call)",
                    r.status_code == 500 and swaps == [],
                    f"status={r.status_code} swaps={swaps}")
            _record("A9.5 the refusal is the sanitized error body (applied "
                    "false, no exception text)",
                    body.get("applied") is False
                    and "Permission" not in r.text and "Errno" not in r.text,
                    r.text)
        finally:
            fx.beings_root.chmod(0o755)


# ── A10: the WBC snapshot-gate call ──────────────────────────────────────────
def case_snapshot_gate():
    print("A10 — the WBC snapshot-gate call (inert under the default flag)")
    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder([])), \
            mock.patch.object(model_swap, "is_api_model", lambda h: False):
        r = _post_model(MODEL_LOCAL)
        _record("A10.1 swap 200", r.status_code == 200)
        _record("A10.2 _snapshot_gate called once, WBC-shape args "
                "(name, kind, no supplied id, probes root)",
                fx.snap_calls == [(BEING, "prepared_home", None,
                                   server.PROBES_ROOT)],
                repr(fx.snap_calls))


# ── A12: success wire contract ───────────────────────────────────────────────
def case_success_contract():
    print("A12 — success body: pre-FIXW5 keys byte-same + additive read-backs")
    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder([])), \
            mock.patch.object(model_swap, "is_api_model", lambda h: False):
        r = _post_model(MODEL_LOCAL)
        _record("A12.1 status 200", r.status_code == 200)
        _record("A12.2 body == ok/being/model + manifest_recorded/"
                "context_window_after",
                r.json() == {"ok": True, "being": BEING, "model": MODEL_LOCAL,
                             "manifest_recorded": True,
                             "context_window_after": None}, r.text)


# ═════════════════════════════════════════════════════════════════════════════
# Section B/C shared harness — the WBC router factory, family-clone fixtures
# (probe_conc001_inprocess_routes_lock_lease_units.py shapes; that family is
# frozen, so the clones live here).
# ═════════════════════════════════════════════════════════════════════════════
WBC_BUSY_DETAIL = (f"cannot apply while {BEING} is active (mid-turn, in a "
                   "session, held by Orchestra, or mid Hands turn) — try "
                   "again in a moment")


class FakeLock:
    def __init__(self, locked: bool = False) -> None:
        self._locked = locked
        self.acquire_count = 0

    def locked(self) -> bool:
        return self._locked

    # Since integration review I1 the guard acquires the lock and hands it to
    # one owned job, which releases it when the job ends.
    async def acquire(self):
        self._locked = True
        self.acquire_count += 1
        return True

    def release(self) -> None:
        self._locked = False

    async def __aenter__(self):
        self._locked = True
        self.acquire_count += 1
        return self

    async def __aexit__(self, *exc):
        self._locked = False
        return False


class FakeLeaseBusy(Exception):
    pass


class FakeLease:
    def __init__(self, busy: bool = False, expected_holder: str = "") -> None:
        self._busy = busy
        self._holder = expected_holder
        self.busy_checks = 0
        self.enter_count = 0
        self.LeaseBusy = FakeLeaseBusy

    def lease_busy(self, name: str) -> bool:
        self.busy_checks += 1
        return self._busy

    @contextmanager
    def turn_lease(self, name, holder, *, blocking=False, **kw):
        assert holder == self._holder, f"holder {holder!r} != {self._holder!r}"
        assert blocking is False
        self.enter_count += 1
        yield


class _CapTool:
    def __init__(self, tid, name):
        self.id = tid
        self.name = name


class CapStubClient:
    """capability_apply: nothing attached; registry carries the web tools;
    attach/detach record the live mutation (family _CapClient clone)."""
    def __init__(self):
        self.mutations: list[tuple] = []
        outer = self

        class _AgTools:
            def list(self, agent_id=None, limit=None):
                return []

            def attach(self, tool_id, agent_id=None):
                outer.mutations.append(("attach", tool_id))

            def detach(self, tool_id, agent_id=None):
                outer.mutations.append(("detach", tool_id))

        class _Agents:
            tools = _AgTools()

        class _Reg:
            def list(self):
                return [_CapTool("t-web", "web_search"),
                        _CapTool("t-fetch", "read_webpage")]

            def upsert(self, source_code=None, **kwargs):
                # the web capability registers its page reader before attaching it
                return _CapTool("t-fetch", "read_webpage")

        self.agents = _Agents()
        self.tools = _Reg()


@contextmanager
def wbc_fixture(client, *, lock_locked=False, lease_busy=False,
                expected_holder="", model_switch_gate=None):
    """Temp beings root + the WBC router over the given stub client, with the
    injected FakeLock/FakeLease and the snapshot gate stubbed (family shape)."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        _write_being(beings_root)
        lock = FakeLock(locked=lock_locked)
        lease = FakeLease(busy=lease_busy, expected_holder=expected_holder)
        with contextlib.ExitStack() as stack:
            for p in (
                mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
                mock.patch.object(manage_router, "_snapshot_gate",
                                  lambda name, kind, supplied, p_root:
                                  ("snap-1", None)),
            ):
                stack.enter_context(p)
            router = manage_router.create_manage_router(
                client=client,
                get_lock=(lambda aid: lock),
                lease=lease,
                beings_root=beings_root,
                probes_root=tmp / "probes",
                backups_root=tmp / "backups",
                **({"model_switch_gate": model_switch_gate}
                   if model_switch_gate is not None else {}),
            )
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            yield types.SimpleNamespace(
                app=app, beings_root=beings_root, lock=lock, lease=lease,
                client=client)


def _cap_post(fx, desired):
    body = {"confirm_name": BEING, "confirm_phrase": f"APPLY {BEING}"}
    if desired is not None:
        body["desired"] = desired
    resp = TestClient(fx.app).post(
        f"/api/manage/agents/{BEING}/capabilities/apply", json=body)
    _LEAK_NEEDLES.append(resp.text)
    return resp


def _manifest_bytes(fx) -> bytes:
    return (fx.beings_root / f"{BEING}.yaml").read_bytes()


# ── B: BUG-16 — the capability persist lives UNDER the guard ────────────────
def case_capability_persist_under_guard():
    print("[SECTION B] BUG-16 — capability persist under the guard")

    # B1: lease busy -> 409, manifest BYTE-unchanged, nothing mutated.
    with wbc_fixture(CapStubClient(), lease_busy=True,
                     expected_holder="capability-apply") as fx:
        before = _manifest_bytes(fx)
        r = _cap_post(fx, {"web_search": True})
        _record("B1 lease-busy -> 409 (sanitized busy body)",
                r.status_code == 409
                and r.json().get("detail") == WBC_BUSY_DETAIL,
                f"{r.status_code}: {r.text[:120]}")
        _record("B1 manifest BYTE-unchanged after the busy 409",
                _manifest_bytes(fx) == before,
                "persist escaped the guard (pre-FIXW5 behavior)")
        _record("B1 no live mutation", fx.client.mutations == [])

    # B2: lock busy -> 409, manifest unchanged, lease never consulted.
    with wbc_fixture(CapStubClient(), lock_locked=True,
                     expected_holder="capability-apply") as fx:
        before = _manifest_bytes(fx)
        r = _cap_post(fx, {"web_search": True})
        _record("B2 lock-busy -> 409 + manifest unchanged",
                r.status_code == 409 and _manifest_bytes(fx) == before,
                f"{r.status_code}")
        _record("B2 lease never consulted behind a held lock",
                fx.lease.busy_checks == 0 and fx.lease.enter_count == 0)

    # B3: free -> 200; the persist REALLY happens (under the guard) and the
    # attach loop runs off the freshly persisted flags.
    with wbc_fixture(CapStubClient(),
                     expected_holder="capability-apply") as fx:
        r = _cap_post(fx, {"web_search": True})
        data = yaml.safe_load(
            (fx.beings_root / f"{BEING}.yaml").read_text(encoding="utf-8"))
        _record("B3 free apply 200", r.status_code == 200, r.text[:120])
        _record("B3 desired flag persisted (real manifest write)",
                data.get("capabilities", {}).get("web_search") is True,
                repr(data.get("capabilities")))
        _record("B3 attach ran off the persisted flags",
                fx.client.mutations == [("attach", "t-web"),
                                        ("attach", "t-fetch")],
                repr(fx.client.mutations))
        _record("B3 guard held: lock acquired + lease entered once",
                fx.lock.acquire_count == 1 and fx.lease.enter_count == 1)
        _record("B3 summary reads back the reconcile",
                r.json().get("summary", {}).get("attached") == 2, r.text)

    # B4: persist FAILURE fires from UNDER the guard (not from _prep): the
    # beings dir is read-only, so set_capability's atomic write fails.
    with wbc_fixture(CapStubClient(),
                     expected_holder="capability-apply") as fx:
        fx.beings_root.chmod(0o555)
        try:
            r = _cap_post(fx, {"web_search": True})
            _record("B4 persist failure -> 422, same refusal detail",
                    r.status_code == 422
                    and r.json().get("detail")
                    == "could not persist capability flag to the manifest",
                    f"{r.status_code}: {r.text[:120]}")
            _record("B4 refusal fired UNDER the guard (lease entered)",
                    fx.lease.enter_count == 1,
                    "persist still failing in _prep (pre-FIXW5 shape)")
            _record("B4 no live mutation after the failed persist",
                    fx.client.mutations == [])
        finally:
            fx.beings_root.chmod(0o755)


# ── C: BUG-17 — fresh revalidation under the guard (the TOCTOU window) ──────
V1_VALUE = "VALSECRET-ORIGINAL-7f3a-" + "o" * 16          # 40 chars
V2_VALUE = "VALSECRET-BEING-AUTHORED-9c1d-" + "b" * 120   # 150 chars
REQ_VALUE = "VALSECRET-REQUESTED-5e2b"                    # 24 chars
_VALUE_NEEDLES = (V1_VALUE, V2_VALUE, REQ_VALUE)
_SECTION_C_BODIES: list[str] = []


def _blk(value=V1_VALUE, limit=2000, read_only=False):
    return {"label": "notes", "value": value, "limit": limit,
            "read_only": read_only, "description": "d"}


class DriftBlockClient:
    """block_apply / block_metadata_apply: blocks.list returns snapshot v1 on
    the FIRST call (_prep's lock-free read) and v2 on every later call (the
    under-guard fresh re-read + the read-back) — the TOCTOU window made flesh.
    v2=None simulates the label detached. update records the mutation and
    applies kwargs onto v2 so a control case's read-back verifies."""
    def __init__(self, v1: dict | None, v2: dict | None):
        self.mutations: list[tuple] = []
        self.list_calls = 0
        self._v1 = v1
        self._v2 = v2
        outer = self

        class _AgBlocks:
            def list(self, agent_id=None):
                outer.list_calls += 1
                snap = outer._v1 if outer.list_calls == 1 else outer._v2
                return [] if snap is None else [types.SimpleNamespace(**snap)]

            def update(self, agent_id=None, block_label=None, **kw):
                outer.mutations.append(("update", block_label, dict(kw)))
                if outer._v2 is not None:
                    outer._v2.update(
                        {k: v for k, v in kw.items() if v is not None})

        class _Agents:
            blocks = _AgBlocks()

        self.agents = _Agents()


def _sha(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_LOADED_V1 = object()   # default: the page loaded V1 (what _prep's read returns)


def _block_post(fx, value=REQ_VALUE, loaded_sha=_LOADED_V1):
    body = {"confirm_name": BEING, "confirm_phrase": f"BLOCK {BEING}",
            "label": "notes", "value": value}
    if loaded_sha is _LOADED_V1:
        loaded_sha = _sha(V1_VALUE)
    if loaded_sha is not None:
        body["loaded_sha"] = loaded_sha      # O4-06: the digest of the loaded text
    resp = TestClient(fx.app).post(
        f"/api/manage/agents/{BEING}/blocks/notes/apply", json=body)
    _LEAK_NEEDLES.append(resp.text)
    _SECTION_C_BODIES.append(resp.text)
    return resp


def _meta_post(fx, limit):
    resp = TestClient(fx.app).post(
        f"/api/manage/agents/{BEING}/blocks/notes/metadata/apply",
        json={"confirm_name": BEING, "confirm_phrase": f"BLOCK META {BEING}",
              "label": "notes", "limit": limit})
    _LEAK_NEEDLES.append(resp.text)
    _SECTION_C_BODIES.append(resp.text)
    return resp


def _updates_of(fx) -> list:
    return [m for m in fx.client.mutations if m[0] == "update"]


def case_block_drift_refusals():
    print("[SECTION C] BUG-17 — fresh revalidation under the guard")
    drift_prefix = "block changed underneath this edit ("
    CHANGED = ("This block changed since you opened it. Nothing was saved. "
               "Load the current text, then make your edit again.")

    # C1: read_only flipped true in the window -> refuse; update NEVER issued.
    with wbc_fixture(DriftBlockClient(_blk(), _blk(read_only=True)),
                     expected_holder="block-apply") as fx:
        r = _block_post(fx)
        _record("C1 read_only flip -> 409 drift refusal",
                r.status_code == 409 and r.json().get("detail")
                == drift_prefix + "read_only was enabled) — re-plan and retry",
                f"{r.status_code}: {r.text[:140]}")
        _record("C1 update never issued", _updates_of(fx) == [],
                repr(fx.client.mutations))

    # C2: limit shrunk below the requested value in the window -> refuse.
    with wbc_fixture(DriftBlockClient(_blk(), _blk(limit=10)),
                     expected_holder="block-apply") as fx:
        r = _block_post(fx)   # len(REQ_VALUE) == 24 > fresh limit 10
        _record("C2 fresh-limit exceeded -> 409 drift refusal (counts only)",
                r.status_code == 409 and r.json().get("detail")
                == drift_prefix + "value would exceed the fresh limit "
                "(24 > 10 chars)) — re-plan and retry",
                f"{r.status_code}: {r.text[:140]}")
        _record("C2 update never issued", _updates_of(fx) == [])

    # C3: value changed in the window (a being-authored write) -> refuse —
    # the digest compare; the Steward's edit no longer clobbers it.
    with wbc_fixture(DriftBlockClient(_blk(), _blk(value=V2_VALUE)),
                     expected_holder="block-apply") as fx:
        r = _block_post(fx)
        _record("C3 value drift -> 409 refusal in plain words (digest compare)",
                r.status_code == 409 and r.json().get("detail") == CHANGED
                and r.json().get("changed_since_load") is True
                and r.json().get("applied") is False,
                f"{r.status_code}: {r.text[:140]}")
        _record("C3 update never issued (fresh value not clobbered)",
                _updates_of(fx) == [])

    # C3b (O4-06): the being rewrote the block BEFORE this request — the page
    # still holds the older text it loaded. Both of this request's own reads
    # agree with each other (the old check passed here); the loaded digest
    # does not. Refused before a snapshot is spent; nothing written.
    OLDER = "VALSECRET-PAGE-LOADED-OLDER-1a2b"
    with wbc_fixture(DriftBlockClient(_blk(value=V2_VALUE), _blk(value=V2_VALUE)),
                     expected_holder="block-apply") as fx:
        r = _block_post(fx, loaded_sha=_sha(OLDER))
        _record("C3b a block changed since the page loaded it -> 409, plain words, "
                "no value text",
                r.status_code == 409 and r.json().get("detail") == CHANGED
                and r.json().get("changed_since_load") is True
                and OLDER not in r.text and V2_VALUE not in r.text,
                f"{r.status_code}: {r.text[:140]}")
        _record("C3b nothing written, and the refusal came before the under-guard read",
                _updates_of(fx) == [] and fx.client.list_calls == 1,
                f"{fx.client.mutations!r} list_calls={fx.client.list_calls}")

    # C3c (O4-06): no digest (a page loaded before this change), or not a
    # digest -> refused with "reload", nothing written.
    for tag, sha in (("absent", None), ("malformed", "abc123"), ("blank", "   ")):
        with wbc_fixture(DriftBlockClient(_blk(), _blk()),
                         expected_holder="block-apply") as fx:
            r = _block_post(fx, loaded_sha=sha)
            _record(f"C3c loaded_sha {tag} -> 409 reload refusal, nothing written",
                    r.status_code == 409 and r.json().get("reload_required") is True
                    and r.json().get("applied") is False
                    and "Reload this page" in (r.json().get("detail") or "")
                    and _updates_of(fx) == [],
                    f"{r.status_code}: {r.text[:140]}")

    # C3d (O4-06): the stored text already IS the text being saved (an apply
    # whose answer was lost, pressed again from the same editor) -> success,
    # and no second write. The Lounge panel's rule.
    with wbc_fixture(DriftBlockClient(_blk(value=REQ_VALUE), _blk(value=REQ_VALUE)),
                     expected_holder="block-apply") as fx:
        r = _block_post(fx)                       # loaded V1, stored == requested
        _record("C3d already saved -> 200 ok, already_saved, no second write",
                r.status_code == 200 and r.json().get("applied") is True
                and r.json().get("already_saved") is True
                and _updates_of(fx) == [],
                f"{r.status_code}: {r.text[:140]} {fx.client.mutations!r}")

    # C3e (O4-06): the value read hands the page the digest it must send back
    # — the digest of exactly the text it returns — and withholds both together.
    with wbc_fixture(DriftBlockClient(_blk(), _blk()),
                     expected_holder="block-apply") as fx:
        v = TestClient(fx.app).get(
            f"/api/manage/agents/{BEING}/blocks/notes/value").json()
        _record("C3e GET …/value carries value_sha == sha256(value)",
                v.get("value") == V1_VALUE and v.get("value_sha") == _sha(V1_VALUE),
                f"{v.get('value_sha')!r}")

    # C4: label detached in the window -> refuse.
    with wbc_fixture(DriftBlockClient(_blk(), None),
                     expected_holder="block-apply") as fx:
        r = _block_post(fx)
        _record("C4 label gone -> 409 drift refusal",
                r.status_code == 409 and r.json().get("detail")
                == drift_prefix + "label no longer attached) — re-plan and retry",
                f"{r.status_code}: {r.text[:140]}")
        _record("C4 update never issued", _updates_of(fx) == [])

    # C5: control — no drift -> the edit applies exactly once.
    with wbc_fixture(DriftBlockClient(_blk(), _blk()),
                     expected_holder="block-apply") as fx:
        r = _block_post(fx)
        _record("C5 no-drift control applies 200",
                r.status_code == 200 and r.json().get("applied") is True,
                f"{r.status_code}: {r.text[:140]}")
        _record("C5 exactly one update; fresh limit reported",
                len(_updates_of(fx)) == 1 and r.json().get("limit") == 2000,
                r.text[:140])

    # C6: metadata — value grew past the requested limit in the window ->
    # refuse (the Hearth-owned floor re-asserted on the FRESH length).
    with wbc_fixture(DriftBlockClient(_blk(), _blk(value=V2_VALUE)),
                     expected_holder="block-metadata") as fx:
        r = _meta_post(fx, limit=100)   # v1 len 40 passes _prep; fresh len 150
        _record("C6 metadata fresh-floor -> 409 drift refusal (counts only)",
                r.status_code == 409 and r.json().get("detail")
                == drift_prefix + "value grew past the requested limit "
                "(150 > 100 chars)) — re-plan and retry",
                f"{r.status_code}: {r.text[:140]}")
        _record("C6 update never issued (no limit below the live length)",
                _updates_of(fx) == [])

    # C7: metadata control — no drift -> limit change applies + read-back
    # verifies against the FRESH length.
    with wbc_fixture(DriftBlockClient(_blk(), _blk()),
                     expected_holder="block-metadata") as fx:
        r = _meta_post(fx, limit=100)
        body = r.json()
        _record("C7 metadata no-drift control applies 200",
                r.status_code == 200 and body.get("applied") is True
                and body.get("after", {}).get("limit") == 100,
                f"{r.status_code}: {r.text[:140]}")
        _record("C7 read-back verified against the fresh length",
                body.get("value_length") == len(V1_VALUE)
                and body.get("value_length_preserved") is True
                and body.get("metadata_verified") is True, r.text[:200])

    # C-rider: NO block VALUE text in ANY section-C response — refusals carry
    # flag names + character counts only (the digest-compare approach).
    leaky = [b for b in _SECTION_C_BODIES
             if any(n in b for n in _VALUE_NEEDLES)]
    _record("C-rider no block VALUE text in any refusal/response body",
            not leaky, f"{len(leaky)} leaky bodies")


# ── D: BUG-27 — the capabilities CLI takes the turn lease ───────────────────
import io  # noqa: E402
import apply_capabilities  # noqa: E402 — the CLI under test (import is pure)
import letta_client  # noqa: E402 — patched to a recorder inside the fixture


class FakeCliLetta:
    """Recorder standing in for letta_client.Letta inside the CLI: empty
    attached set, a registry carrying the two web tools, attach/detach and
    list-call counting. Never networks."""
    instances: list = []

    def __init__(self, base_url=None, api_key=None):
        FakeCliLetta.instances.append(self)
        self.attaches: list[tuple] = []
        self.list_calls = 0
        outer = self

        class _AgTools:
            def list(self, agent_id=None, limit=None):
                outer.list_calls += 1
                return []

            def attach(self, tool_id, agent_id=None):
                outer.attaches.append(("attach", tool_id))

            def detach(self, tool_id, agent_id=None):
                outer.attaches.append(("detach", tool_id))

        class _Agents:
            tools = _AgTools()

        class _Reg:
            def list(self):
                outer.list_calls += 1
                return [_CapTool("t-web", "web_search"),
                        _CapTool("t-fetch", "read_webpage")]

            def upsert(self, source_code=None, **kwargs):
                # the web capability registers its page reader before attaching it
                return _CapTool("t-fetch", "read_webpage")

        self.agents = _Agents()
        self.tools = _Reg()


def _run_cli(argv: list[str]):
    """Drive apply_capabilities.main() in-process. Returns (rc, out, err,
    client) — client is the FakeCliLetta the run constructed (None if it never
    got that far)."""
    FakeCliLetta.instances.clear()
    out, err = io.StringIO(), io.StringIO()
    rc = 0
    with mock.patch.object(sys, "argv", ["apply_capabilities.py"] + argv), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = apply_capabilities.main()
        except SystemExit as e:
            rc = e.code
    client = FakeCliLetta.instances[0] if FakeCliLetta.instances else None
    return rc, out.getvalue(), err.getvalue(), client


@contextmanager
def cli_fixture():
    """Temp beings root (web_search WANTED so a live run attaches) + temp REAL
    lease dir + hermetic env/Letta patches."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        _write_being(beings_root, capabilities={"web_search": True})
        with contextlib.ExitStack() as stack:
            for p in (
                mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
                mock.patch.object(turn_lease_mod, "LEASES_DIR", tmp / "leases"),
                mock.patch.object(apply_capabilities, "load_env",
                                  lambda: {"LETTA_BASE_URL": "http://hermetic",
                                           "LETTA_SERVER_PASSWORD": "pw"}),
                mock.patch.object(letta_client, "Letta", FakeCliLetta),
            ):
                stack.enter_context(p)
            yield types.SimpleNamespace(tmp=tmp, beings_root=beings_root)


def case_cli_turn_lease():
    print("[SECTION D] BUG-27 — apply_capabilities takes the turn lease")

    # D1: lease pre-held (REAL flock on a second fd) -> LIVE run refuses:
    # rc 2, a legible stderr line, and ZERO Letta calls (no reads, no writes).
    with cli_fixture() as fx:
        cm = turn_lease_mod.turn_lease(BEING, "session", blocking=False)
        cm.__enter__()
        try:
            rc, out, err, client = _run_cli(["--being", BEING])
        finally:
            cm.__exit__(None, None, None)
        _record("D1 lease-held LIVE run -> rc 2", rc == 2, f"rc={rc!r}")
        _record("D1 legible refusal on stderr",
                "mid-turn (turn lease held)" in err
                and "reconcile refused" in err
                and "try again when the turn completes" in err, err.strip())
        _record("D1 zero Letta calls (no reads, no attaches)",
                client is None or (client.list_calls == 0
                                   and client.attaches == []),
                "" if client is None else
                f"list_calls={client.list_calls} attaches={client.attaches!r}")

    # D2: --dry-run is lease-INDIFFERENT: same held lease, read-only run
    # completes rc 0 with no mutations (inspection stays usable mid-turn).
    with cli_fixture() as fx:
        cm = turn_lease_mod.turn_lease(BEING, "session", blocking=False)
        cm.__enter__()
        try:
            rc, out, err, client = _run_cli(["--being", BEING, "--dry-run"])
        finally:
            cm.__exit__(None, None, None)
        _record("D2 dry-run under a held lease -> rc 0",
                rc == 0 and "Done (dry-run — no changes made)." in out,
                f"rc={rc!r} err={err.strip()[:120]}")
        _record("D2 dry-run made no mutations",
                client is not None and client.attaches == [])

    # D3: free lease -> the reconcile runs UNDER the lease (recorder wraps the
    # real flock) and the lease is released after (a fresh acquire succeeds).
    lease_records: list[tuple] = []
    real_lease = turn_lease_mod.turn_lease

    @contextmanager
    def rec_lease(name, holder, *, blocking=True, **kw):
        lease_records.append((name, holder, blocking))
        with real_lease(name, holder, blocking=blocking, **kw):
            yield

    with cli_fixture() as fx, \
            mock.patch.object(turn_lease_mod, "turn_lease", rec_lease):
        rc, out, err, client = _run_cli(["--being", BEING])
        _record("D3 free-lease LIVE run -> rc 0 + Done",
                rc == 0 and "Done." in out, f"rc={rc!r} err={err.strip()[:120]}")
        _record("D3 reconcile attached the wanted tools",
                client is not None
                and client.attaches == [("attach", "t-web"),
                                        ("attach", "t-fetch")],
                "" if client is None else repr(client.attaches))
        _record("D3 the REAL lease was entered with the FIXW5 holder",
                lease_records == [(BEING, "apply-capabilities", False)],
                repr(lease_records))
        released = False
        try:
            with real_lease(BEING, "post-check", blocking=False):
                released = True
        except turn_lease_mod.LeaseBusy:
            released = False
        _record("D3 lease released after the run", released)


# ═════════════════════════════════════════════════════════════════════════════
# Section S — the autonomous-Sessions switch on the REAL app (pre-move-in
# close-out N6, 2026-10-09). POST /api/manage/agents/{name}/autonomous-sessions/
# apply persists capabilities.autonomous_sessions. It is mounted in server.app
# with the SAME per-agent lock object the converse owner holds and the SAME
# lease file a Session / Orchestra-day turn flocks — so here a held lock is
# server's real lock and a held lease is a real kernel flock in a temp
# LEASES_DIR. The persist lives UNDER the guard (the BUG-16 rule, section B): a
# busy 409 leaves the manifest BYTE-unchanged, and a free write happens with
# both guards held under the route's own holder tag.
# ═════════════════════════════════════════════════════════════════════════════
SWITCH_HOLDER = "autonomous-sessions-apply"


def _switch_post(enabled: bool):
    resp = TestClient(server.app).post(
        f"/api/manage/agents/{BEING}/autonomous-sessions/apply",
        json={"confirm_name": BEING,
              "enabled": enabled})
    _LEAK_NEEDLES.append(resp.text)
    return resp


def _switch_flag(fx):
    doc = yaml.safe_load(
        (fx.beings_root / f"{BEING}.yaml").read_text(encoding="utf-8"))
    return (doc.get("capabilities") or {}).get("autonomous_sessions")


def case_sessions_switch_guarded():
    print("[SECTION S] the autonomous-Sessions switch — guarded on the real app")

    with base_fixture() as fx:
        manifest = fx.beings_root / f"{BEING}.yaml"
        before = manifest.read_bytes()

        # S1: a Session / day turn in flight (REAL lease held) -> 409, no write.
        cm = turn_lease_mod.turn_lease(BEING, "session", blocking=False)
        cm.__enter__()
        try:
            r = _switch_post(True)
        finally:
            cm.__exit__(None, None, None)
        _record("S1 lease held by a Session turn -> 409, the WBC busy body",
                r.status_code == 409
                and r.json().get("detail") == WBC_BUSY_DETAIL
                and r.json().get("applied") is False,
                f"{r.status_code}: {r.text[:140]}")
        _record("S1 manifest BYTE-unchanged after the busy 409",
                manifest.read_bytes() == before, "the persist escaped the guard")

        # S2: a Lounge turn in flight (server's real per-agent lock held).
        lock = _hold_lock()
        try:
            r = _switch_post(True)
        finally:
            lock.release()
        _record("S2 in-process lock held -> 409 + manifest BYTE-unchanged",
                r.status_code == 409
                and r.json().get("detail") == WBC_BUSY_DETAIL
                and manifest.read_bytes() == before,
                f"{r.status_code}: {r.text[:140]}")

        # S3: free -> the write itself runs with BOTH guards held. The real
        # writer is gated so the hold can be observed from outside.
        started = threading.Event()
        release = threading.Event()
        real_set = being_config.set_capability

        def gated_set(name, cap, value):
            started.set()
            release.wait(timeout=30)
            return real_set(name, cap, value)

        results: dict = {}
        seen: dict = {}
        with mock.patch.object(being_config, "set_capability", gated_set):
            t = threading.Thread(
                target=lambda: results.__setitem__("r", _switch_post(True)))
            t.start()
            try:
                ok_started = started.wait(timeout=10)
                if ok_started:
                    seen["lock"] = server._get_lock(AGENT_ID).locked()
                    try:
                        with turn_lease_mod.turn_lease(BEING, "cross-check",
                                                       blocking=False):
                            seen["lease"] = False
                    except turn_lease_mod.LeaseBusy:
                        seen["lease"] = True
                    try:
                        seen["holder"] = json.loads(
                            (fx.leases_root / f"{BEING}.lease").read_text(
                                encoding="utf-8")).get("holder")
                    except (OSError, ValueError):
                        seen["holder"] = None
            finally:
                release.set()
                t.join(timeout=15)
        r = results.get("r")
        _record("S3 the write reached the manifest writer (route mounted on the "
                "real app)", ok_started,
                "set_capability never called — route missing or not persisting")
        _record("S3 mid-write: the SAME per-agent lock the converse owner holds "
                "is held", seen.get("lock") is True, repr(seen))
        _record("S3 mid-write: the REAL turn lease is flocked (a Session or day "
                "turn cannot start under it)", seen.get("lease") is True,
                repr(seen))
        _record(f"S3 the lease holder record is {SWITCH_HOLDER!r}",
                seen.get("holder") == SWITCH_HOLDER, repr(seen))
        _record("S3 after release: 200, applied, the flag persisted true",
                r is not None and r.status_code == 200
                and r.json().get("applied") is True
                and r.json().get("enabled") is True
                and _switch_flag(fx) is True,
                "" if r is None else f"{r.status_code}: {r.text[:160]}")
        released = False
        try:
            with turn_lease_mod.turn_lease(BEING, "post-check", blocking=False):
                released = True
        except turn_lease_mod.LeaseBusy:
            released = False
        _record("S3 both guards released after the write",
                released and server._get_lock(AGENT_ID).locked() is False)

        # S4: the way back — OFF round-trips through the same guarded route.
        r = _switch_post(False)
        _record("S4 OFF on the real app: 200, the flag persisted false",
                r.status_code == 200 and r.json().get("enabled") is False
                and _switch_flag(fx) is False, f"{r.status_code}: {r.text[:160]}")
        doc = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        _record("S4 the other manifest keys are as they were (additive write)",
                doc.get("agent_id") == AGENT_ID
                and doc.get("context_window") == MANIFEST_WINDOW
                and doc.get("status") == "active"
                and doc.get("primary_conversation") == {"mode": "implicit"},
                repr(doc))


# ═════════════════════════════════════════════════════════════════════════════
# Section E — P2-O2: the WBC model apply and the Lounge switch share ONE
# post-swap step (model_swap.apply_post_swap_settings). E1 pins the delegation
# (RED before the extraction: both routes carried private inline copies).
# E2–E6 pin the observable behaviour BYTE-IDENTICALLY across the extraction —
# every Letta call after the swap (in order, with the window / max_tokens /
# temperature each write carries), the success body, the warning log lines and
# the manifest record — for an API target, a llama.cpp target (served − 12,288
# then the card temperature), an Ollama target (reduce-only), a failing settings
# write and a failing manifest record. Synthetic roster files; the swap seam is
# a recorder; no live Letta.
# ═════════════════════════════════════════════════════════════════════════════
E_API = "e2api/j3-api-model"
E_LLAMA = "openai-proxy/j3-llama-body"
E_OLLAMA = "ollama/j3-local"
E_HANDLES = frozenset({E_API, E_LLAMA, E_OLLAMA})
E_REGISTRY = {E_API: 240000, E_LLAMA: 131072, E_OLLAMA: 131072}


class _ELLM:
    def __init__(self, cw, mt, temp):
        self.handle = self.model = "m0"
        self.context_window = cw
        self.max_tokens = mt
        self.temperature = temp
        self.max_reasoning_tokens = 1024

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "context_window": self.context_window,
                "max_tokens": self.max_tokens, "temperature": self.temperature,
                "max_reasoning_tokens": self.max_reasoning_tokens}


class PostSwapStub:
    """Records EVERY Letta call in order. An llm_config update carries
    (context_window, max_tokens, temperature) into the record; fail_update makes
    every llm_config write raise AFTER it is recorded (the attempt is the
    observation)."""

    def __init__(self, cw=32768, mt=8192, temp=1.0, fail_update=False):
        self.calls: list[tuple] = []
        self.llm = _ELLM(cw, mt, temp)
        self.fail_update = fail_update
        outer = self

        class _Agents:
            def retrieve(self, agent_id=None):
                outer.calls.append(("retrieve",))
                return types.SimpleNamespace(llm_config=outer.llm)

            def update(self, agent_id=None, model=None, llm_config=None):
                if isinstance(llm_config, dict):
                    outer.calls.append(("update", (
                        llm_config.get("context_window"),
                        llm_config.get("max_tokens"),
                        llm_config.get("temperature"))))
                    if outer.fail_update:
                        raise RuntimeError("simulated settings write failure")
                    for k in ("context_window", "max_tokens", "temperature"):
                        setattr(outer.llm, k, llm_config.get(k))
                else:
                    outer.calls.append(("update-model", model))

        class _Models:
            def list(self):
                outer.calls.append(("models.list",))
                return [types.SimpleNamespace(handle=h, max_context_window=m)
                        for h, m in E_REGISTRY.items()]

        self.agents = _Agents()
        self.models = _Models()


def _e_swap(client, agent_id, target, **kw):
    """The swap seam: records the swap and moves the stub's handle."""
    client.calls.append(("swap", target))
    client.llm.handle = client.llm.model = target
    return {"before": "m0", "after": target, "mrt_preserved": True}


class _ELogs(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record):
        msg = record.getMessage()
        if msg.startswith(("model apply", "model update")):
            self.lines.append(msg)


@contextmanager
def _e_roster():
    """Synthetic model_options / card profiles / spec overlay for model_swap."""
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        (d / "mo.json").write_text(json.dumps({
            "api_models": [{"value": E_API}],
            "local_models": [{"value": E_LLAMA}, {"value": E_OLLAMA}]}))
        (d / "prof.json").write_text(json.dumps({"aliases": {
            "j3-llama-body": {"temperature": 0.6}}}))
        (d / "ov.json").write_text(json.dumps({"models": {
            "j3-llama-body": {"max_output_tokens": 8192}}}))
        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", d / "mo.json"), \
                mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                                  d / "prof.json"), \
                mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", d / "ov.json"), \
                mock.patch.object(model_swap, "two_step_model_swap", _e_swap):
            yield


def _e_no_override(beings_root: Path) -> None:
    """The being's manifest WITHOUT a context_window override, so each window
    rule shows its own number."""
    (beings_root / f"{BEING}.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "status": "active", "agent_id": AGENT_ID,
        "name": BEING, "primary_conversation": {"mode": "implicit"}}),
        encoding="utf-8")


def _e_drive(route: str, model: str, *, cw=32768, mt=8192, fail_update=False,
             fail_manifest=False):
    """One request through the real route. Returns (status, body, the calls
    from the swap on, the route's warning lines, runtime.model on disk)."""
    stub = PostSwapStub(cw=cw, mt=mt, fail_update=fail_update)
    cap = _ELogs()
    hearth_log = logging.getLogger("hearth")
    hearth_log.addHandler(cap)
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(_e_roster())
            if fail_manifest:
                # The RECORD after the swap fails (the settlement marker before
                # the swap still writes — a marker that cannot be written
                # refuses the swap instead: F4 and the conc001 probe).
                def _boom(*a, **k):
                    raise OSError("simulated manifest write failure")
                stack.enter_context(
                    mock.patch.object(model_swap, "record_runtime_model", _boom))
            if route == "wbc":
                fx = stack.enter_context(
                    wbc_fixture(stub, expected_holder="wbc-mutation"))
                stack.enter_context(mock.patch.object(
                    manage_router, "_load_model_allowlist",
                    lambda: set(E_HANDLES)))
                _e_no_override(fx.beings_root)
                r = TestClient(fx.app).post(
                    f"/api/manage/agents/{BEING}/model/apply",
                    json={"confirm_name": BEING,
                          "confirm_phrase": f"MODEL {BEING}", "model": model})
            else:
                fx = stack.enter_context(base_fixture(allow=E_HANDLES))
                stack.enter_context(mock.patch.object(server, "client", stub))
                _e_no_override(fx.beings_root)
                r = TestClient(server.app).post(
                    "/api/agent/model", json={"being": BEING, "model": model})
            doc = yaml.safe_load(
                (fx.beings_root / f"{BEING}.yaml").read_text(encoding="utf-8"))
    finally:
        hearth_log.removeHandler(cap)
    _LEAK_NEEDLES.append(r.text)
    calls = stub.calls
    at = next((i for i, c in enumerate(calls) if c[0] == "swap"), len(calls))
    return (r.status_code, r.json(), calls[at:], cap.lines,
            (doc.get("runtime") or {}).get("model"))


def _e_wbc_body(model, cw_after, recorded=True):
    body = {"status": "ok", "name": BEING, "applied": True, "mode": "live",
            "snapshot_id": "snap-1", "model_before": "m0", "model_after": model,
            "max_reasoning_tokens_preserved": True,
            "parallel_tool_calls_preserved": True,
            "manifest_recorded": recorded, "context_window_after": cw_after,
            "message": "Model changed."}
    if not recorded:
        body["warning"] = ("model changed but the manifest could not record "
                           "runtime.model")
    return body


def _e_lounge_body(model, cw_after, recorded=True):
    return {"ok": True, "being": BEING, "model": model,
            "manifest_recorded": recorded, "context_window_after": cw_after}


def _e_wbc_unsettled_body(model, reason):
    """Stream J1 fix round 4 (Codex confirm 3, finding 2): the WBC apply's
    answer when the window did not settle — the route's "failed partway"
    500, applied false, the part named, the settlement owed."""
    return {"status": "error", "name": BEING, "applied": False,
            "settlement_owed": True, "reason": reason,
            "snapshot_id": "snap-1", "model_before": "m0",
            "model_after": model, "manifest_recorded": True,
            "context_window_after": None,
            "detail": ("the model is set, but its window did not settle "
                       f"({reason}) — apply the same model again to finish "
                       "it, or set the window with CONTEXT")}


def _e_lounge_unsettled_body(model, reason, part="window", recorded=True,
                             cw_after=None, before="m0"):
    """Integration review I4: the Lounge switch's answer when a part did not
    settle — the WBC apply's unfinished outcome in this route's own body
    (`being`, plus the part by name and the model the being is on now)."""
    what = {"window": "window", "temperature": "card temperature"}[part]
    return {"status": "error", "being": BEING, "applied": False,
            "settlement_owed": True, "reason": reason, "part": part,
            "model": model, "model_before": before, "model_after": model,
            "manifest_recorded": recorded, "context_window_after": cw_after,
            "detail": (f"the model is set, but its {what} did not settle "
                       f"({reason}) — choose Finish settling in the Lounge, "
                       "or apply the same model in the Well-Being Center")}


def case_post_swap_shared():
    print("[SECTION E] P2-O2 — ONE post-swap step for the WBC apply and the "
          "Lounge switch")

    # E1: delegation. A recorder calls through to the real helper (when it
    # exists), so the routes' outputs are unchanged by the observation.
    for route, label in (("wbc", "WBC /model/apply"),
                         ("lounge", "Lounge /api/agent/model")):
        seen: list[tuple] = []
        real = getattr(model_swap, "apply_post_swap_settings", None)

        def _rec(client, agent_id, handle, manifest=None, **kw):
            seen.append((agent_id, handle, kw.get("being")))
            return real(client, agent_id, handle, manifest, **kw)

        with mock.patch.object(model_swap, "apply_post_swap_settings", _rec,
                               create=True):
            st, _b, _t, _l, _m = _e_drive(route, E_API)
        _record(f"E1 {label} runs the SHARED post-swap step "
                "(model_swap.apply_post_swap_settings) once, for this being",
                st == 200 and seen == [(AGENT_ID, E_API, BEING)],
                f"status={st} seen={seen!r}")

    for route, body_of, verb in (("wbc", _e_wbc_body, "apply"),
                                 ("lounge", _e_lounge_body, "update")):
        tag = "WBC" if route == "wbc" else "Lounge"
        # E2: API -> the generous clamp min(200000, 0.75 x 240000).
        st, body, tail, logs, rec = _e_drive(route, E_API)
        _record(f"E2 {tag} API target: calls after the swap are byte-identical",
                tail == [("swap", E_API), ("retrieve",), ("models.list",),
                         ("update", (180000, 8192, 1.0)), ("retrieve",), ("retrieve",)],
                repr(tail))
        _record(f"E2 {tag} API target: body + record + no warning",
                st == 200 and body == body_of(E_API, 180000) and logs == []
                and rec == E_API, f"{st} {body!r} {logs!r} rec={rec}")
        # E3: llama.cpp -> served - 12,288, then the card temperature, READ
        # BACK (fix round 1, Codex finding 3: the one added call — the bodies
        # and log lines stay byte-identical).
        st, body, tail, logs, rec = _e_drive(route, E_LLAMA)
        _record(f"E3 {tag} llama.cpp target: window 118000 then the card "
                "temperature 0.6, verified by one read-back",
                tail == [("swap", E_LLAMA), ("retrieve",), ("models.list",),
                         ("update", (118000, 8192, 1.0)), ("retrieve",),
                         ("retrieve",), ("update", (118000, 8192, 0.6)),
                         ("retrieve",), ("retrieve",)],
                repr(tail))
        _record(f"E3 {tag} llama.cpp target: body + record",
                st == 200 and body == body_of(E_LLAMA, 118000) and logs == []
                and rec == E_LLAMA, f"{st} {body!r} {logs!r} rec={rec}")
        # E4: ollama -> reduce-only toward 32,768.
        st, body, tail, logs, rec = _e_drive(route, E_OLLAMA, cw=128000)
        _record(f"E4 {tag} Ollama target: reduce-only 128000 -> 32768 — calls "
                "byte-identical",
                tail == [("swap", E_OLLAMA), ("retrieve",),
                         ("update", (32768, 8192, 1.0)), ("retrieve",),
                         ("retrieve",), ("retrieve",)], repr(tail))
        _record(f"E4 {tag} Ollama target: body + record",
                st == 200 and body == body_of(E_OLLAMA, 32768) and logs == []
                and rec == E_OLLAMA, f"{st} {body!r} {logs!r} rec={rec}")
        # E5: a failing settings write -> the same warning line, and BOTH
        # routes answer the unfinished settlement as a "failed partway" 500
        # naming the part: the WBC apply since Stream J1 fix round 4 (Codex
        # confirm 3 finding 2 — the Threshold sends the Steward to this apply
        # to finish a settlement), the Lounge switch since the integration
        # review's I4 (it used to answer ok:true and hide it).
        def e5_ok(st, body, model):
            if route == "wbc":
                return (st == 500 and body == _e_wbc_unsettled_body(
                    model, "window-failed (RuntimeError)"))
            return (st == 500 and body == _e_lounge_unsettled_body(
                model, "window-failed (RuntimeError)"))

        st, body, tail, logs, rec = _e_drive(route, E_API, fail_update=True)
        _record(f"E5 {tag} API window write fails: the route's own warning "
                "line, window not reported, 500 naming window-failed",
                e5_ok(st, body, E_API) and rec == E_API
                and logs == [f"model {verb} window restore failed (RuntimeError)"],
                f"{st} {body!r} {logs!r}")
        st, body, tail, logs, rec = _e_drive(route, E_LLAMA, fail_update=True)
        _record(f"E5 {tag} llama.cpp window write fails: the local-window warning "
                "line; the card temperature is still attempted, 500 naming "
                "window-failed",
                e5_ok(st, body, E_LLAMA)
                and logs == [f"model {verb} local-window clamp failed "
                             "(RuntimeError)"]
                and tail[-2:] == [("update", (32768, 8192, 0.6)), ("retrieve",)],
                f"{st} {body!r} {logs!r} tail={tail!r}")
        # E6: a failing manifest record -> manifest_recorded false + the line.
        st, body, tail, logs, rec = _e_drive(route, E_OLLAMA, cw=128000,
                                             fail_manifest=True)
        _record(f"E6 {tag} manifest record fails: honest body + the route's "
                "own warning line",
                st == 200 and body == body_of(E_OLLAMA, 32768, recorded=False)
                and logs == [f"model {verb} manifest write failed (OSError)"],
                f"{st} {body!r} {logs!r}")


def _f_pending(beings_root: Path):
    doc = yaml.safe_load((beings_root / f"{BEING}.yaml").read_text(encoding="utf-8"))
    return ((doc.get("runtime") or {}).get("model_pending") or {}).get("handle")


def case_lounge_fresh_read():
    """[SECTION F] Grok's manual review of J3, finding 1: the Lounge switch
    read the manifest lock-free BEFORE its lease and settled from that dict. A
    CONTEXT apply landing in the gap (it takes the same lease, writes, releases)
    saves a per-model window the switch then overwrote with the derived one,
    clearing the marker. Now the switch re-reads the manifest under the lease.
    The save is injected at lease entry (after the lock-free read)."""
    print("[SECTION F] the Lounge switch settles from a manifest read UNDER "
          "its lease")
    real_lease = oc_mod.turn_lease
    real_load = being_config.load

    @contextmanager
    def _saved_in_the_gap(being, holder, **kw):
        # Another channel's CONTEXT apply, between the lock-free read and the
        # switch's lease: the window remembered for E_API becomes 62000.
        path = fx_root["beings_root"] / f"{BEING}.yaml"
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        doc["context_window"] = {E_API: 62000}
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        with real_lease(being, holder, **kw) as handle:
            yield handle

    def _fails_under_lease(name, *a, **k):
        if oc_mod.lease_busy(BEING):
            raise OSError("synthetic transient manifest read failure")
        return real_load(name, *a, **k)

    fx_root: dict = {}
    for tag, load_patch in (("i", None), ("ii", _fails_under_lease)):
        stub = PostSwapStub(cw=240000, mt=8192)
        cap = _ELogs()
        hearth_log = logging.getLogger("hearth")
        hearth_log.addHandler(cap)
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(_e_roster())
                fx = stack.enter_context(base_fixture(allow=E_HANDLES))
                fx_root["beings_root"] = fx.beings_root
                stack.enter_context(mock.patch.object(server, "client", stub))
                _e_no_override(fx.beings_root)
                stack.enter_context(mock.patch.object(
                    oc_mod, "turn_lease", _saved_in_the_gap))
                if load_patch is not None:
                    stack.enter_context(mock.patch.object(
                        being_config, "load", load_patch))
                r = TestClient(server.app).post(
                    "/api/agent/model", json={"being": BEING, "model": E_API})
                pending = _f_pending(fx.beings_root)
        finally:
            hearth_log.removeHandler(cap)
        _LEAK_NEEDLES.append(r.text)
        window = stub.llm.context_window
        if tag == "i":
            _record("F1 a window saved for the model between the Lounge's "
                    "lock-free read and its lease is the one applied (62000, "
                    "not the derived 180000), and the settlement completes",
                    r.status_code == 200 and window == 62000 and pending is None,
                    f"status={r.status_code} window={window} pending={pending} "
                    f"logs={cap.lines}")
        else:
            _record("F2 the same gap with the in-lease read FAILING: no window "
                    "written (240000 stays), ManifestUnavailable named, the "
                    "settlement marker kept — the stale pre-lease read never "
                    "stands in — and the answer says so (I4: the unfinished "
                    "500, never ok:true)",
                    r.status_code == 500 and window == 240000
                    and pending == E_API
                    and r.json() == _e_lounge_unsettled_body(
                        E_API, "window-failed (ManifestUnavailable)")
                    and cap.lines == ["model update window restore failed "
                                      "(ManifestUnavailable)"],
                    f"status={r.status_code} window={window} pending={pending} "
                    f"logs={cap.lines} body={r.text[:300]}")


class _FKilled(Exception):
    """The worker dies between the swap and the settling step."""


def case_lounge_marker_first():
    """[SECTION F, cont.] Grok's manual review of J3, finding 2: the Lounge
    (like the WBC) wrote no settlement-owed marker before its swap, so a kill
    between the swap and the settling step left nothing for a later day or
    Session to finish. Now the marker goes in first (the day/Session rule), and
    a marker that cannot be written refuses the switch before any swap."""

    def _killed(*a, **k):
        raise _FKilled("synthetic kill between the swap and the step")

    def _no_mark(*a, **k):
        raise OSError("synthetic manifest write failure")

    for tag, patch_target, patch_with in (
            ("F3", "apply_post_swap_settings", _killed),
            ("F4", "mark_settlement_pending", _no_mark)):
        stub = PostSwapStub(cw=131072, mt=8192)
        with contextlib.ExitStack() as stack:
            stack.enter_context(_e_roster())
            fx = stack.enter_context(base_fixture(allow=E_HANDLES))
            stack.enter_context(mock.patch.object(server, "client", stub))
            _e_no_override(fx.beings_root)
            stack.enter_context(mock.patch.object(
                model_swap, patch_target, patch_with, create=True))
            r = TestClient(server.app).post(
                "/api/agent/model", json={"being": BEING, "model": E_LLAMA})
            pending = _f_pending(fx.beings_root)
        _LEAK_NEEDLES.append(r.text)
        swapped = any(c[0] == "swap" for c in stub.calls)
        if tag == "F3":
            _record("F3 a Lounge switch killed after its swap, before the "
                    "settling step, leaves the settlement OWED (the marker went "
                    "in before the swap)",
                    swapped and r.status_code == 500 and pending == E_LLAMA,
                    f"status={r.status_code} swapped={swapped} pending={pending}")
        else:
            _record("F4 a settlement marker that cannot be written refuses the "
                    "Lounge switch BEFORE the swap (500, no swap call, no "
                    "marker)",
                    r.status_code == 500 and not swapped and pending is None,
                    f"status={r.status_code} swapped={swapped} pending={pending}")


def case_lounge_unfinished_truth():
    """[SECTION G] Integration review I4: the Lounge switch discarded the
    shared step's settlement_complete and its temperature error and always
    answered ok:true, so the page announced "model now …" and then suppressed
    the very retry that would finish the settlement. The route now answers an
    unfinished window or card temperature the way the WBC apply does (the
    "failed partway" 500 naming the part, settlement_owed true), and the SAME
    request — the repair action for the current handle — finishes it."""
    print("[SECTION G] I4 — the Lounge switch says when a settlement is "
          "unfinished, and the same request finishes it")

    def _temp_does_not_stick(client, agent_id):
        return {"status": "failed", "error": "NotApplied"}

    stub = PostSwapStub(cw=32768, mt=8192)
    cap = _ELogs()
    hearth_log = logging.getLogger("hearth")
    hearth_log.addHandler(cap)
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(_e_roster())
            fx = stack.enter_context(base_fixture(allow=E_HANDLES))
            stack.enter_context(mock.patch.object(server, "client", stub))
            _e_no_override(fx.beings_root)
            with mock.patch.object(model_swap, "settle_llamacpp_profile",
                                   _temp_does_not_stick):
                r1 = TestClient(server.app).post(
                    "/api/agent/model", json={"being": BEING, "model": E_LLAMA})
            pending1 = _f_pending(fx.beings_root)
            window1 = stub.llm.context_window
            # The repair: the identical request, the cause gone.
            r2 = TestClient(server.app).post(
                "/api/agent/model", json={"being": BEING, "model": E_LLAMA})
            pending2 = _f_pending(fx.beings_root)
    finally:
        hearth_log.removeHandler(cap)
    _LEAK_NEEDLES.extend([r1.text, r2.text])
    _record("G1 only the card temperature fails (the window settled at "
            "118000): the Lounge answers the unfinished 500 naming "
            "temperature-failed, settlement_owed true — never ok:true",
            r1.status_code == 500
            and r1.json() == _e_lounge_unsettled_body(
                E_LLAMA, "temperature-failed (NotApplied)", part="temperature",
                cw_after=118000)
            and window1 == 118000 and pending1 == E_LLAMA,
            f"status={r1.status_code} body={r1.text[:300]} window={window1} "
            f"pending={pending1}")
    _record("G2 the SAME request again reaches the server and finishes the "
            "settlement: 200, the card temperature set (0.6), the marker "
            "cleared",
            r2.status_code == 200
            and r2.json() == _e_lounge_body(E_LLAMA, None)
            and stub.llm.temperature == 0.6 and pending2 is None,
            f"status={r2.status_code} body={r2.text[:200]} "
            f"temp={stub.llm.temperature} pending={pending2}")

    # G3 — integration review I1 (second half), the Lounge's twin of the WBC
    # case: the swap is acknowledged but the being is still on its previous
    # model. The shared step refuses to settle it; the route says the change
    # did not take (part "swap" — the page reverts its select).
    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder([], takes=False)):
        r3 = _post_model(MODEL_LOCAL)
        doc3 = yaml.safe_load(
            (fx.beings_root / f"{BEING}.yaml").read_text(encoding="utf-8"))
        writes3 = list(fx.stub.updates)
        handle3 = fx.stub.llm.handle
    rt3 = doc3.get("runtime") or {}
    _record("G3 a swap that did not take: 500 swap-failed (HandleMismatch), "
            "part 'swap', applied false — never ok:true",
            r3.status_code == 500
            and r3.json() == {
                "status": "error", "being": BEING, "applied": False,
                "settlement_owed": True,
                "reason": "swap-failed (HandleMismatch)", "part": "swap",
                "model": "m0", "model_before": "m0",
                "model_after": "m0", "manifest_recorded": False,
                "context_window_after": None,
                "message": (f"asked for {MODEL_LOCAL}; read back m0 "
                            "— choose the model again to retry"),
                "detail": ("the model change did not take — the being is not "
                           "on the requested model (swap-failed "
                           "(HandleMismatch)) — choose the model again")},
            f"status={r3.status_code} body={r3.text[:400]}")
    _record("G3 … nothing written for the model the being is not on, the "
            "settings file does not name it, its marker stays owed",
            writes3 == [] and handle3 == "m0"
            and rt3.get("model") != MODEL_LOCAL
            and (rt3.get("model_pending") or {}).get("handle") == MODEL_LOCAL,
            f"writes={writes3} handle={handle3} runtime={rt3}")

    # G4 — integration review I7: the swap's reasoning budget did not read
    # back (mrt_preserved False). The Lounge never looked at the swap's
    # result; the shared step cleared the marker. Now: reasoning-failed, the
    # model kept and recorded, the settlement owed.
    with base_fixture() as fx, _a_roster(), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder([], mrt=False)):
        r4 = _post_model(MODEL_LOCAL)
        doc4 = yaml.safe_load(
            (fx.beings_root / f"{BEING}.yaml").read_text(encoding="utf-8"))
        handle4 = fx.stub.llm.handle
    rt4 = doc4.get("runtime") or {}
    _record("G4 a reasoning budget that did not read back: 500 "
            "reasoning-failed (NotApplied), part 'reasoning', the model the "
            "being is on now — never ok:true",
            r4.status_code == 500
            and r4.json() == {
                "status": "error", "being": BEING, "applied": False,
                "settlement_owed": True,
                "reason": "reasoning-failed (NotApplied)", "part": "reasoning",
                "model": MODEL_LOCAL, "model_before": "m0",
                "model_after": MODEL_LOCAL, "manifest_recorded": True,
                "context_window_after": None,
                "detail": ("the model is set, but its reasoning budget did "
                           "not settle (reasoning-failed (NotApplied)) — "
                           "choose Finish settling in the Lounge, or apply "
                           "the same model in the Well-Being Center")},
            f"status={r4.status_code} body={r4.text[:400]}")
    _record("G4 … the arrival on the model is kept and recorded; its marker "
            "stays owed",
            handle4 == MODEL_LOCAL and rt4.get("model") == MODEL_LOCAL
            and (rt4.get("model_pending") or {}).get("handle") == MODEL_LOCAL,
            f"handle={handle4} runtime={rt4}")

    # G5/G6 — after a reload (or a restart, or a request that was cancelled)
    # the page has only GET /api/agents to go on. Each row now says whether a
    # settlement is still owed for the model the being is ON, so the Lounge
    # can show its note and repair action from the first paint. A boolean
    # only; fail-soft false; the listing itself never fails over it.
    def _listed(name, handle):
        return types.SimpleNamespace(
            id=AGENT_ID, name=name,
            model_dump=lambda mode=None: {"llm_config": {"handle": handle},
                                          "embedding_config": {}})

    def _rows(fx, pending, *, garbage=False):
        path = fx.beings_root / f"{BEING}.yaml"
        if garbage:
            path.write_text("schema_version: [unclosed\n", encoding="utf-8")
        else:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            doc.pop("runtime", None)
            if pending:
                doc["runtime"] = {"model": MODEL_LOCAL, "model_pending": {
                    "handle": pending, "since": "2026-10-09T00:00:00Z"}}
            path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        with mock.patch.object(server, "_list_all_agents",
                               lambda: [_listed(BEING, MODEL_LOCAL),
                                        _listed("no-settings-file", MODEL_LOCAL)]), \
                mock.patch.object(server, "_blocks_for", lambda aid: []):
            r = TestClient(server.app).get("/api/agents")
        _LEAK_NEEDLES.append(r.text)
        return r.status_code, [(row.get("name"), row.get("model_settle_owed"))
                               for row in (r.json() if r.status_code == 200
                                           else [])]

    with base_fixture() as fx:
        owed = _rows(fx, MODEL_LOCAL)
        other = _rows(fx, MODEL_API)
        none = _rows(fx, None)
        broken = _rows(fx, None, garbage=True)
    _record("G5 GET /api/agents says a settlement is owed for the model the "
            "being is ON (true), and only then: a marker for another model, "
            "no marker, or no settings file -> false",
            owed == (200, [(BEING, True), ("no-settings-file", False)])
            and other == (200, [(BEING, False), ("no-settings-file", False)])
            and none == (200, [(BEING, False), ("no-settings-file", False)]),
            f"owed={owed} other={other} none={none}")
    _record("G6 an unreadable settings file never fails the listing: 200, "
            "false",
            broken == (200, [(BEING, False), ("no-settings-file", False)]),
            f"broken={broken}")


# ── Kimi M2: no model switch under a running day ────────────────────────────
def case_model_switch_day_gate():
    """Kimi M2 (2026-10-11): the Well-Being Center's model apply and the
    Lounge's model switch were gated on the lock and the turn lease only. A
    day holds the lease per turn, so between its turns a switch went through
    — of the being whose day it is, or of another being onto a different
    local model. Both routes now ask the Conductor's rule first and answer
    409 with its plain reason, before anything is made or changed."""
    print("M2 — a model switch is refused while a day holds the model")
    words = (f"{BEING}'s autonomous day is running, so its model cannot be "
             "changed now. Stop the day from the Orchestra first, or wait "
             "for it to finish.")
    asked: list[tuple] = []

    def _gate(being, model):
        asked.append((being, model))
        return words

    # Lounge: 409 with the reason; nothing snapshotted, nothing swapped.
    with base_fixture() as fx, \
            mock.patch.object(server, "_model_switch_refusal", _gate), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder(calls := [])):
        r = _post_model(MODEL_API)
        body = r.json() if r.status_code == 409 else {}
        _record("M2 Lounge switch under a held model -> 409 with the plain "
                "reason, asked for this being and this model",
                r.status_code == 409 and body.get("error") == "model_switch_held"
                and body.get("message") == words.rstrip(".")
                and asked == [(BEING, MODEL_API)], r.text[:200])
        _record("M2 Lounge: nothing was snapshotted, swapped or left locked",
                calls == [] and fx.snap_calls == [] and fx.stub.updates == []
                and server._get_lock(AGENT_ID).locked() is False,
                f"calls={calls} snaps={fx.snap_calls}")
        asked.clear()
        r = TestClient(server.app).post("/api/agent/model", json={
            "being": BEING, "model": MODEL_API, "repair": True})
        _LEAK_NEEDLES.append(r.text)
        _record("M2 Lounge: a repair (finishing a switch already made) is "
                "not asked", asked == [] and r.status_code != 409,
                f"asked={asked} status={r.status_code}")

    # Well-Being Center: 409 before the snapshot gate and the mutation; a
    # same-handle repair is not asked; with no gate injected, unchanged.
    def _wbc(model, gate, snaps):
        stub = PostSwapStub()
        with contextlib.ExitStack() as stack:
            stack.enter_context(_e_roster())
            fx = stack.enter_context(wbc_fixture(
                stub, expected_holder="wbc-mutation", model_switch_gate=gate))
            stack.enter_context(mock.patch.object(
                manage_router, "_load_model_allowlist", lambda: set(E_HANDLES)))
            stack.enter_context(mock.patch.object(
                manage_router, "_snapshot_gate",
                lambda name, kind, supplied, p_root:
                (snaps.append(name), ("snap-1", None))[1]))
            _e_no_override(fx.beings_root)
            r = TestClient(fx.app).post(
                f"/api/manage/agents/{BEING}/model/apply",
                json={"confirm_name": BEING,
                      "confirm_phrase": f"MODEL {BEING}", "model": model})
        _LEAK_NEEDLES.append(r.text)
        return r, stub

    asked.clear()
    snaps: list = []
    r, stub = _wbc(E_LLAMA, _gate, snaps)
    body = r.json() if r.status_code == 409 else {}
    _record("M2 WBC model apply under a held model -> 409 refused with the "
            "plain reason; no snapshot made, no swap, no settings write",
            r.status_code == 409 and body == {
                "status": "refused", "name": BEING, "applied": False,
                "detail": words}
            and asked == [(BEING, E_LLAMA)] and snaps == []
            and not any(c[0] in ("swap", "update", "update-model")
                        for c in stub.calls),
            f"status={r.status_code} body={r.text[:200]} calls={stub.calls}")
    r, stub = _wbc(E_LLAMA, None, snaps := [])
    _record("M2 WBC: no gate injected -> the apply runs as before",
            r.status_code == 200 and ("swap", E_LLAMA) in stub.calls,
            f"status={r.status_code}")
    asked.clear()
    with contextlib.ExitStack() as stack:
        stack.enter_context(_e_roster())
        fx = stack.enter_context(wbc_fixture(
            PostSwapStub(), expected_holder="wbc-mutation",
            model_switch_gate=_gate))
        stack.enter_context(mock.patch.object(
            manage_router, "_load_model_allowlist", lambda: set(E_HANDLES)))
        plan = TestClient(fx.app).get(
            f"/api/manage/agents/{BEING}/model/plan",
            params={"model": E_LLAMA})
    _LEAK_NEEDLES.append(plan.text)
    body = plan.json() if plan.status_code == 200 else {}
    _record("M2 WBC model plan carries the same refusal the apply would give",
            plan.status_code == 200
            and body.get("eligible_for_live_apply") is False
            and words in (body.get("blocking_reasons") or [])
            and asked == [(BEING, E_LLAMA)],
            f"status={plan.status_code} body={plan.text[:300]} asked={asked}")

    # The rule itself, over a private house, through the server's own seam.
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        house = Path(td)
        for target, name, value in (
                (conductor.oc, "BEINGS_ROOT", house / "beings"),
                (being_config, "BEINGS_ROOT", house / "beings"),
                (conductor.oc, "PROGRAM_PATH", house / "program.json"),
                (conductor.oc, "LEASES_DIR", house / "leases"),
                (turn_lease_mod, "LEASES_DIR", house / "leases"),
                (conductor.oc, "_PROC_ROOT", house / "proc")):
            st.enter_context(mock.patch.object(target, name, value))
        other = "wave5-other"

        def _pid_4242_is(*argv):
            # Kimi N3: a day claim is live by its process's command line.
            (house / "proc" / "4242").mkdir(parents=True, exist_ok=True)
            (house / "proc" / "4242" / "cmdline").write_bytes(
                b"".join(a.encode() + b"\0" for a in argv))

        def _home(b, model=None, day_pid=None):
            (house / "beings" / b / "Memory").mkdir(parents=True, exist_ok=True)
            (house / "beings" / f"{b}.yaml").write_text(yaml.safe_dump({
                "schema_version": 1, "status": "active", "name": b,
                **({"runtime": {"model": model}} if model else {})}),
                encoding="utf-8")
            (house / "beings" / b / "Memory" / "session_control.json"
             ).write_text(json.dumps(
                 {"day_run_pid": day_pid} if day_pid else {}), encoding="utf-8")

        _home(BEING)
        _home(other, model=E_LLAMA)
        (house / "program.json").write_text(json.dumps({
            "schema_version": 2, "days": {other: {"model": E_LLAMA}}}),
            encoding="utf-8")
        quiet = (_REAL_SWITCH_GATE(BEING, E_OLLAMA),
                 _REAL_SWITCH_GATE(BEING, E_API))
        _record("M2 rule: no day anywhere -> no reason, local or API target",
                quiet == (None, None), repr(quiet))
        _home(other, model=E_LLAMA, day_pid=4242)
        _pid_4242_is("python3", "/x/scripts/day_runtime.py", "--being", other)
        got = _REAL_SWITCH_GATE(BEING, E_OLLAMA)
        _record("M2 rule (b): ANOTHER being's day is live on a different "
                "local model -> a switch onto a local model is refused, "
                "naming who and which model and the way forward",
                isinstance(got, str) and other in got and E_LLAMA in got
                and "only one local model runs at a time" in got
                and "Stop" in got and "Orchestra" in got, repr(got))
        same_or_api = (_REAL_SWITCH_GATE(BEING, E_LLAMA),
                       _REAL_SWITCH_GATE(BEING, E_API))
        _record("M2 rule (b): onto the SAME local model, or onto an API "
                "model, is not refused", same_or_api == (None, None),
                repr(same_or_api))
        _home(other, model=E_LLAMA)
        _home(BEING, day_pid=4242)
        _pid_4242_is("python3", "/x/scripts/day_runtime.py", "--being", BEING)
        own = (_REAL_SWITCH_GATE(BEING, E_API), _REAL_SWITCH_GATE(BEING, E_LLAMA))
        _record("M2 rule (a): the being's OWN day is live -> any switch is "
                "refused, API target included, with the way forward",
                all(isinstance(w, str) and w.startswith(f"{BEING}'s autonomous "
                    "day is running") and "Stop the day from the Orchestra"
                    in w for w in own), repr(own))
        _pid_4242_is("python3", "/x/server.py")
        reused = (_REAL_SWITCH_GATE(BEING, E_API),
                  _REAL_SWITCH_GATE(BEING, E_LLAMA))
        _record("N3 the claim's number now belongs to another program (the "
                "day ended hard, the number was reused) -> no day is running, "
                "so no switch is refused", reused == (None, None), repr(reused))

        # The same rule for a running SESSION of another being (stream L,
        # 2026-10-11): a Session holds the lease only per turn, so between
        # two of its turns the Conductor's rule saw nothing.
        def _session(b, pid, model):
            (house / "beings" / b / "Memory" / "session_control.json"
             ).write_text(json.dumps({
                 "session_pid": pid, "model": "synthetic/first-segment",
                 "current_model": model}), encoding="utf-8")

        argv = {4343: [b"python3", b"/x/scripts/run_session.py",
                       b"--being", other.encode()]}
        _home(BEING)
        _home(other, model=E_API)
        _session(other, 4343, E_LLAMA)
        with mock.patch.object(server, "_read_proc_cmdline",
                               lambda pid: argv.get(pid)), \
                mock.patch.object(conductor.oc, "read_proc_cmdline",
                                  lambda pid: argv.get(pid)):
            got = _REAL_SWITCH_GATE(BEING, E_OLLAMA)
            _record("L rule: ANOTHER being's Session is running on a "
                    "different local model -> a switch onto a local model is "
                    "refused, naming who, which model and the way forward",
                    isinstance(got, str) and got.startswith(f"{other}'s Session")
                    and E_LLAMA in got
                    and "only one local model runs at a time" in got
                    and "Stop that Session" in got and len(got) <= 200,
                    repr(got))
            same_or_api = (_REAL_SWITCH_GATE(BEING, E_LLAMA),
                           _REAL_SWITCH_GATE(BEING, E_API))
            _record("L rule: onto the SAME local model as that Session, or "
                    "onto an API model, is not refused",
                    same_or_api == (None, None), repr(same_or_api))
            _session(other, 4343, E_API)
            _record("L rule: a Session on an API model holds nothing",
                    _REAL_SWITCH_GATE(BEING, E_OLLAMA) is None)
            _session(other, 4343, E_LLAMA)
            argv[4343] = [b"python3", b"/x/server.py"]
            _record("L rule: the recorded number now belongs to another "
                    "program (the Session ended) -> nothing is refused",
                    _REAL_SWITCH_GATE(BEING, E_OLLAMA) is None)
            argv[4343] = [b"python3", b"/x/scripts/run_session.py",
                          b"--being", BEING.encode()]
            _home(other, model=E_API)
            _session(BEING, 4343, E_LLAMA)
            own = (_REAL_SWITCH_GATE(BEING, E_OLLAMA),
                   _REAL_SWITCH_GATE(BEING, E_API))
            _record("B6b the being's OWN Session is running -> a model change "
                    "is refused, API target included, and it says where to stop",
                    all(isinstance(w, str) and w.startswith(
                        f"{BEING}'s Session is running")
                        and "Stop the Session on the Sessions page" in w
                        for w in own),
                    repr(own))
            argv[4343] = [b"python3", b"/x/scripts/run_session.py",
                          b"--being", other.encode()]
            _home(BEING)
            _session(other, 4343, E_LLAMA)

            def _unreadable(*_a, **_k):
                raise OSError("synthetic: the record cannot be read")
            with mock.patch.object(conductor.oc, "session_runner_live",
                                   _unreadable), \
                    mock.patch.object(server, "_read_session_control",
                                      _unreadable):
                _record("L rule: a record that cannot be read refuses nothing "
                        "(a courtesy gate fails open)",
                        _REAL_SWITCH_GATE(BEING, E_OLLAMA) is None)


def _threshold_gate():
    """The local_model_gate the Hearth passed when it built the Threshold."""
    def _from(fn):
        if fn is None:
            return None
        if getattr(fn, "__name__", "") == "_refuse_if_card_busy":
            for inner in fn.__closure__ or ():
                try:
                    val = inner.cell_contents
                except ValueError:
                    continue
                name = getattr(val, "__name__", "")
                if callable(val) and name not in ("HTTPException",):
                    return val
        for cell in getattr(fn, "__closure__", None) or ():
            try:
                inner = cell.cell_contents
            except ValueError:
                continue
            found = _from(inner) if callable(inner) else None
            if found is not None:
                return found
        return None

    for route in server.app.routes:
        path = getattr(route, "path", "") or ""
        if "donor/provision" not in path and "trust-check" not in path:
            continue
        found = _from(getattr(route, "endpoint", None))
        if found is not None:
            return found
    return None


def case_session_holds_the_card():
    """B6a / B6b / C1: the Threshold uses the same gate as every other
    switch door, a being's own Session blocks a model change, and Session
    start looks at every segment."""
    print("C1 — a Session holds the local model like a day")
    sentence = ("elm's Session is running on another local model "
                "(openai-proxy/x); only one local model runs at a time. "
                "Stop that Session on the Sessions page.")

    def _own_only(data, name, read_cmdline=None):
        return name == BEING

    calls: list = []
    with base_fixture() as fx, \
            mock.patch.object(server, "_model_switch_refusal",
                              _REAL_SWITCH_GATE), \
            mock.patch.object(oc_mod, "session_runner_live", _own_only), \
            mock.patch.object(model_swap, "two_step_model_swap",
                              _swap_recorder(calls)):
        r = _post_model(MODEL_API)
        body = r.json() if r.status_code == 409 else {}
        _record("B6b Lounge switch while this being's own Session is live "
                "-> 409, nothing swapped",
                r.status_code == 409
                and body.get("error") == "model_switch_held"
                and "Session is running" in (body.get("message") or "")
                and "Sessions page" in (body.get("message") or "")
                and calls == [] and fx.stub.updates == [],
                r.text[:240])

    with tempfile.TemporaryDirectory() as td:
        house = Path(td)
        (house / "beings").mkdir()
        (house / "program.json").write_text('{"days":{}}', encoding="utf-8")
        with mock.patch.object(conductor.oc, "BEINGS_ROOT", house / "beings"), \
                mock.patch.object(being_config, "BEINGS_ROOT", house / "beings"), \
                mock.patch.object(conductor.oc, "PROGRAM_PATH",
                                  house / "program.json"), \
                mock.patch.object(conductor.oc, "LEASES_DIR", house / "leases"), \
                mock.patch.object(server, "_model_switch_refusal",
                                  _REAL_SWITCH_GATE), \
                mock.patch.object(server, "_session_model_refusal",
                                  lambda being, model: sentence), \
                mock.patch.object(conductor, "model_switch_refusal",
                                  lambda *a, **k: None):
            gate = _threshold_gate()
            got = gate("wave5", "ollama/x") if callable(gate) else None
        _record("B6a the Threshold's gate returns the Session sentence "
                "(it is the same door as every other switch)",
                got == sentence, repr(got))

    spawned: list = []

    def _locked(name, spawn, fields):
        spawned.append(name)
        return types.SimpleNamespace(pid=1)

    def _second(being, model):
        return sentence if str(model).endswith("/later") else None

    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / "Memory"
        home.mkdir()
        with mock.patch.object(server.being_config, "resolve_within",
                               lambda b, *parts: home.joinpath(*parts)), \
                mock.patch.object(server.being_config, "load",
                                  lambda b: {"status": "active"}), \
                mock.patch.object(server.being_config, "capability",
                                  lambda b, cap, default=False: True), \
                mock.patch.object(server, "_runner_running_for",
                                  lambda b: False), \
                mock.patch.object(server, "_locked_session_start", _locked), \
                mock.patch.object(server.oc, "lease_busy", lambda b: False), \
                mock.patch.object(server, "_turn_unresolved_now",
                                  lambda b: False), \
                mock.patch.object(server, "_session_model_down_words",
                                  lambda h: None), \
                mock.patch.object(conductor, "model_switch_refusal", _second):
            r = TestClient(server.app).post("/api/session/start", json={
                "being": "wave5", "opening_prompt": "hi",
                "schedule": [{"model": "api/first", "turns": 1},
                             {"model": "openai-proxy/later", "turns": 1}]})
        body = r.json() if r.headers.get("content-type", "").startswith(
            "application/json") else {}
        _LEAK_NEEDLES.append(r.text)
        _record("C1 Session start refuses a later segment on another local "
                "body and spawns nothing",
                r.status_code == 409 and body.get("error") == "local_model_held"
                and body.get("message") == sentence and spawned == [],
                f"status={r.status_code} spawned={spawned} body={r.text[:220]}")


def main() -> int:
    print("probe_guarded_mutation_parity_units — FIXW5 hermetic units")
    print(f"[SECTION A] BUG-05 — /api/agent/model guarded parity")
    case_busy_bodies()
    case_unresolved_words()
    case_turn_store_unreadable()
    case_holder_tag()
    case_lounge_ask_first()
    case_turn_mid_swap()
    case_allowlist()
    case_window_clamp()
    case_window_per_model()
    case_manifest_record()
    case_snapshot_gate()
    case_success_contract()
    case_capability_persist_under_guard()
    case_block_drift_refusals()
    case_cli_turn_lease()
    case_sessions_switch_guarded()
    case_post_swap_shared()
    case_lounge_fresh_read()
    case_lounge_marker_first()
    case_lounge_unfinished_truth()
    case_model_switch_day_gate()
    case_session_holds_the_card()

    # Leak scan: the stub agent_id must never appear in any response body.
    leaked = [t for t in _LEAK_NEEDLES if AGENT_ID in t]
    _record("LEAK agent_id absent from every response body", not leaked,
            f"{len(leaked)} leaky bodies")
    _record("ENV the server import went through the synthetic env fixture "
            "(the real file never read)",
            _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked,
            f"served={_ENV_FIXTURE.served} blocked={_ENV_FIXTURE.blocked}")

    failed = [c for c, ok, _ in _results if not ok]
    print(f"\nSummary: {len(_results) - len(failed)}/{len(_results)} PASS"
          + (f" — FAILURES: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
