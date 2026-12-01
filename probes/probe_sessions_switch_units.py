#!/usr/bin/env python3
"""Probe — the Well-Being Center switch for autonomous Sessions (pre-move-in
close-out, Stream N6, 2026-10-09).

The gap: Sessions and Orchestra days need the manifest flag
`capabilities.autonomous_sessions`, a Threshold arrival and a fresh provision
both write the manifest without it, and nothing a Steward could click turned it
on — the only way in was a hand edit of the being's settings file.

Hermetic: a temp beings root, a Letta stand-in that RAISES on any touch, fake
lock + lease on the router under test (the conc001 shapes). No live Letta, no
network, no vault write. Raw ids in this file are synthetic sentinels.

  S  GET  /agents/{name}/autonomous-sessions/state — the read-back
  Q  the default stays off: the REAL arrival writer's manifest reads OFF, and
     the provisioner never names the flag — the switch is its only writer
  A  POST /agents/{name}/autonomous-sessions/apply — name confirmation, lifecycle
     gate, the write under the per-being lock AND the turn lease, read-back;
     no tool attached, no Letta call, every other manifest key preserved
  C  cancellation retains both guards until the real writer finishes — a
     landing-order pin, RED on this branch until N2's owned-job guard lands
  T  the tool reconcile still does not own the flag (`not_enforced` stays true)
  R  turning the switch OFF reaches no running Session or day: it writes one
     manifest key and nothing else, and the real Session turn loop runs on
  G  the real gates follow the switch — the Sessions start route, the Session
     runner, the Orchestra's arming check and its day runner — and each
     refusal says, in plain words, where the switch is
  U  the Well-Being Center card: where it sits, the words the Steward reads,
     the legibility floor, and — when a `node` binary is on PATH — the real
     page script clicked through against a DOM stand-in (node is a dev-only
     convenience, the probe_orchestra_console_units pattern: a missing node
     skips the behavioural cases, a script node cannot run FAILS them); then
     the Sessions page's refused Start and the Orchestra console's ended label

Run (always with a private turn store, warnings folder and temp folder):
    HEARTH_TURN_STORE=<scratch>/turns.sqlite3 HEARTH_WARNINGS_DIR=<scratch>/warnings \\
    TMPDIR=<scratch>/tmp .venv/bin/python3 probes/probe_sessions_switch_units.py
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import being_config  # noqa: E402
import manage_router  # noqa: E402

import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

BEING = "switch-test-01"
AGENT_ID = "agent-SYNTHETIC-N6-SWITCH-0001"
FLAG = "autonomous_sessions"
HOLDER = "autonomous-sessions-apply"
STATE_PATH = f"/api/manage/agents/{BEING}/autonomous-sessions/state"
APPLY_PATH = f"/api/manage/agents/{BEING}/autonomous-sessions/apply"
BUSY_DETAIL = (f"cannot apply while {BEING} is active (mid-turn, in a session, "
               "held by Orchestra, or mid Hands turn) — try again in a moment")

_results: list[tuple[str, bool, str]] = []
_BODIES: list[str] = []


def check(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, bool(ok), detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {case}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


# ── stand-ins ────────────────────────────────────────────────────────────────
class NoLetta:
    """The Letta client the router is built with. ANY attribute read is a Letta
    touch: it is recorded, then raised — so a route that claims to touch no
    Letta state fails loudly the moment it does."""

    def __init__(self) -> None:
        object.__setattr__(self, "touched", [])

    def __getattr__(self, name: str):
        self.touched.append(name)
        raise AssertionError(f"Letta was touched: client.{name}")


class FakeLock:
    """The asyncio.Lock surface a guarded route uses. Both ways of taking it
    are here — `async with` (the request coroutine holds it) and acquire() /
    release() (it is handed to one owned job, the integration-review I1 shape)
    — so this probe pins the route's behaviour whichever the shared guard uses."""

    def __init__(self, locked: bool = False) -> None:
        self._locked = locked
        self.acquire_count = 0

    def locked(self) -> bool:
        return self._locked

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
    def __init__(self, busy: bool = False) -> None:
        self._busy = busy
        self.holders: list[tuple] = []
        self.LeaseBusy = FakeLeaseBusy

    def lease_busy(self, name: str) -> bool:
        return self._busy

    @contextmanager
    def turn_lease(self, name, holder, *, blocking=False, **kw):
        self.holders.append((name, holder, blocking))
        yield


def arrival_manifest(**over) -> dict:
    """The manifest a Threshold arrival is written with
    (transporter_router: capabilities web_search False / lattice True, sleeptime
    off, Hands gated off, an implicit Primary Conversation) plus a per-model
    window — so "every other key is preserved" is checked on the real shape."""
    doc = {"schema_version": 1, "purpose_profile": "prepared_home",
           "agent_id": AGENT_ID, "status": "active",
           "capabilities": {"web_search": False, "lattice": True},
           "sleeptime": {"profile": "off"},
           "hands": {"enabled": False},
           "primary_conversation": {"mode": "implicit"},
           "context_window": {"synthetic/model-a": 110000}}
    doc.update(over)
    return doc


def write_manifest(beings_root: Path, doc: dict, name: str = BEING) -> Path:
    beings_root.mkdir(parents=True, exist_ok=True)
    path = beings_root / f"{name}.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def read_manifest(beings_root: Path, name: str = BEING) -> dict:
    return yaml.safe_load((beings_root / f"{name}.yaml").read_text(encoding="utf-8"))


@contextmanager
def wbc(doc: dict | None = None, *, lock_locked: bool = False,
        lease_busy: bool = False, inject_guards: bool = True,
        register=None):
    """The Well-Being Center router over a temp beings root. Yields a namespace:
    http (TestClient), beings_root, manifest (Path), letta (NoLetta), lock, lease.

    register: instead of this file's own manifest, a callable(beings_root) run
    with BEINGS_ROOT already redirected — the REAL arrival writer writes it."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        if register is None:
            manifest = write_manifest(beings_root, doc or arrival_manifest())
        else:
            beings_root.mkdir(parents=True)
            manifest = beings_root / f"{BEING}.yaml"
        letta = NoLetta()
        lock = FakeLock(locked=lock_locked)
        lease = FakeLease(busy=lease_busy)
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root):
            if register is not None:
                register(beings_root)
            router = manage_router.create_manage_router(
                client=letta,
                get_lock=((lambda aid: lock) if inject_guards else None),
                lease=(lease if inject_guards else None),
                beings_root=beings_root,
                probes_root=tmp / "probes",
                backups_root=tmp / "backups",
            )
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            yield types.SimpleNamespace(
                http=TestClient(app), tmp=tmp, beings_root=beings_root,
                manifest=manifest, letta=letta, lock=lock, lease=lease)


def get_state(fx, path: str = STATE_PATH):
    r = fx.http.get(path)
    _BODIES.append(r.text)
    return r


def post_apply(fx, enabled, *, name: str = BEING,
               path: str = APPLY_PATH):
    r = fx.http.post(path, json={"confirm_name": name, "enabled": enabled})
    _BODIES.append(r.text)
    return r


# ── S: the read-back ─────────────────────────────────────────────────────────
def section_state() -> None:
    print("[SECTION S] GET autonomous-sessions/state — the read-back")
    with wbc() as fx:
        r = get_state(fx)
        d = r.json() if r.status_code == 200 else {}
        check("S01 a home as it arrives reads OFF (200, enabled false)",
              r.status_code == 200 and d.get("enabled") is False
              and d.get("name") == BEING, f"{r.status_code}: {r.text[:160]}")
        check("S02 an active prepared home is eligible, with no blocking reason",
              d.get("eligible_for_live_apply") is True
              and d.get("blocking_reasons") == []
              and d.get("purpose_profile") == "prepared_home"
              and d.get("lifecycle_state") == "active", r.text[:200])
        check("S03 the read made no Letta call", fx.letta.touched == [],
              repr(fx.letta.touched))

    doc = arrival_manifest()
    doc["capabilities"][FLAG] = True
    with wbc(doc) as fx:
        d = get_state(fx).json()
        check("S04 the flag set in the manifest reads ON", d.get("enabled") is True,
              repr(d))

    with wbc(arrival_manifest(status="archived")) as fx:
        d = get_state(fx).json()
        check("S05 an archived home is not eligible, and the reason is named",
              d.get("eligible_for_live_apply") is False
              and any("archived" in x for x in d.get("blocking_reasons") or []),
              repr(d))

    # The Orchestra also accepts an older flag (`capabilities.autonomy`): with
    # it on and the switch off, a day could still start — the read-back says so
    # rather than show a plain OFF.
    doc = arrival_manifest()
    doc["capabilities"]["autonomy"] = True
    with wbc(doc) as fx:
        d = get_state(fx).json()
        check("S06 the older `autonomy` flag is reported beside an OFF switch",
              d.get("enabled") is False and d.get("legacy_autonomy_flag") is True,
              repr(d))
    with wbc() as fx:
        d = get_state(fx).json()
        check("S06b …and reads false when the manifest does not carry it",
              d.get("legacy_autonomy_flag") is False, repr(d))

    with wbc() as fx:
        r = get_state(fx, "/api/manage/agents/no-such-home/autonomous-sessions/state")
        check("S07 an unknown name is 404", r.status_code == 404, f"{r.status_code}")
        r = get_state(fx, "/api/manage/agents/bad.name/autonomous-sessions/state")
        check("S08 a path-shaped name is 400", r.status_code == 400,
              f"{r.status_code}")


# ── Q: the default stays off — quiet first ───────────────────────────────────
def section_default_off() -> None:
    """Nothing here changes the default: a home is OFF as it arrives and as it
    is provisioned, and the switch is the flag's only writer. Pinned through the
    REAL arrival writer (transporter_router._register_being), not a copy."""
    print("[SECTION Q] the default stays off — quiet first")
    sys.path.insert(0, str(REPO / "transporter"))
    import transporter_router   # noqa: E402 — the Threshold's arrival writer

    def _arrive(beings_root: Path) -> None:
        (beings_root / BEING).mkdir()      # move-in creates the home dir first
        transporter_router._register_being(BEING, AGENT_ID)

    with wbc(register=_arrive) as fx:
        arrived = read_manifest(fx.beings_root)
        check("Q01 a Threshold arrival's manifest carries no "
              "autonomous_sessions flag (and no older `autonomy` flag)",
              FLAG not in (arrived.get("capabilities") or {})
              and "autonomy" not in (arrived.get("capabilities") or {}),
              repr(arrived.get("capabilities")))
        expected = arrival_manifest()
        expected.pop("context_window")      # only written when a station saved one
        check("Q02 this file's arrival fixture IS the shape the real writer "
              "writes (so 'every other key preserved' is tested on the truth)",
              arrived == expected, repr(arrived))
        d = get_state(fx).json()
        check("Q03 the arrived home reads OFF, and is eligible to be switched",
              d.get("enabled") is False and d.get("eligible_for_live_apply") is True,
              repr(d))
        r = post_apply(fx, True)
        after = read_manifest(fx.beings_root)
        want = dict(arrived)
        want["capabilities"] = dict(arrived["capabilities"], **{FLAG: True})
        check("Q04 the switch turns the arrived home ON; nothing else the "
              "arrival wrote is changed",
              r.status_code == 200 and r.json().get("enabled") is True
              and after == want, f"{r.status_code}: {after!r}")

    provisioner_src = (REPO / "scripts" / "provisioner.py").read_text(encoding="utf-8")
    check("Q05 a fresh provision writes no such flag either: the provisioner "
          "never names it",
          FLAG not in provisioner_src, "provisioner.py now names the flag")


# ── A: the switch ────────────────────────────────────────────────────────────
def section_apply() -> None:
    print("[SECTION A] POST autonomous-sessions/apply — the switch")

    # A01: the server checks the name, without a typed phrase contract.
    with wbc() as fx:
        before = fx.manifest.read_bytes()
        r = post_apply(fx, True, name="someone-else")
        check("A01b a wrong confirm_name is 400", r.status_code == 400,
              f"{r.status_code}")
        check("A01c nothing was written on a failed confirm",
              fx.manifest.read_bytes() == before and fx.lease.holders == [])
        r = post_apply(fx, True)
        check("A01 a name-only confirmation applies without a typed phrase",
              r.status_code == 200 and r.json().get("enabled") is True,
              f"{r.status_code}: {r.text}")

    # A02: ON.
    with wbc() as fx:
        before_doc = read_manifest(fx.beings_root)
        r = post_apply(fx, True)
        d = r.json() if r.status_code == 200 else {}
        check("A02 turning ON answers 200, applied, enabled true, changed true",
              r.status_code == 200 and d.get("status") == "ok"
              and d.get("applied") is True and d.get("enabled") is True
              and d.get("enabled_before") is False and d.get("changed") is True,
              f"{r.status_code}: {r.text[:240]}")
        check("A02b the answer says it in plain words",
              d.get("message") == f"Autonomous sessions are ON for {BEING}.",
              repr(d.get("message")))
        after_doc = read_manifest(fx.beings_root)
        check("A02c the manifest carries capabilities.autonomous_sessions: true",
              after_doc.get("capabilities", {}).get(FLAG) is True,
              repr(after_doc.get("capabilities")))
        expected = dict(before_doc)
        expected["capabilities"] = dict(before_doc["capabilities"], **{FLAG: True})
        check("A02d every other manifest key and value is preserved",
              after_doc == expected, repr(after_doc))
        check("A02e the read-back route now reads ON",
              get_state(fx).json().get("enabled") is True)
        check("A02f the write ran under the per-being lock AND the turn lease "
              "(holder tag, non-blocking)",
              fx.lock.acquire_count == 1
              and fx.lease.holders == [(BEING, HOLDER, False)],
              f"lock={fx.lock.acquire_count} lease={fx.lease.holders}")
        check("A02g no Letta call: no tool attached, no agent state touched",
              fx.letta.touched == [], repr(fx.letta.touched))

    # A03: OFF.
    doc = arrival_manifest()
    doc["capabilities"][FLAG] = True
    with wbc(doc) as fx:
        r = post_apply(fx, False)
        d = r.json() if r.status_code == 200 else {}
        check("A03 turning OFF answers 200, applied, enabled false, changed true",
              r.status_code == 200 and d.get("applied") is True
              and d.get("enabled") is False and d.get("enabled_before") is True
              and d.get("changed") is True
              and d.get("message") == f"Autonomous sessions are OFF for {BEING}.",
              f"{r.status_code}: {r.text[:240]}")
        check("A03b the manifest carries the flag as false; the read-back reads OFF",
              read_manifest(fx.beings_root)["capabilities"].get(FLAG) is False
              and get_state(fx).json().get("enabled") is False)
        check("A03c OFF made no Letta call either", fx.letta.touched == [],
              repr(fx.letta.touched))

    # A04: asking for the state it is already in changes nothing on disk.
    with wbc() as fx:
        post_apply(fx, True)
        once = fx.manifest.read_bytes()
        r = post_apply(fx, True)
        d = r.json() if r.status_code == 200 else {}
        check("A04 ON when already ON: 200, applied, changed false, file untouched",
              r.status_code == 200 and d.get("applied") is True
              and d.get("enabled") is True and d.get("changed") is False
              and fx.manifest.read_bytes() == once
              and d.get("message")
              == f"Autonomous sessions were already ON for {BEING}.",
              f"{r.status_code}: {r.text[:240]}")
    with wbc() as fx:
        before = fx.manifest.read_bytes()
        r = post_apply(fx, False)
        d = r.json() if r.status_code == 200 else {}
        check("A04b OFF on a home that never had the flag: no key is added",
              r.status_code == 200 and d.get("changed") is False
              and fx.manifest.read_bytes() == before, f"{r.status_code}: {r.text[:200]}")

    # A05: the lifecycle gate (same rule as the capability apply).
    with wbc(arrival_manifest(status="archived")) as fx:
        before = fx.manifest.read_bytes()
        r = post_apply(fx, True)
        d = r.json() if r.status_code == 422 else {}
        check("A05 an archived home is refused 422, applied false, nothing written",
              r.status_code == 422 and d.get("status") == "refused"
              and d.get("applied") is False and "archived" in (d.get("detail") or "")
              and fx.manifest.read_bytes() == before and fx.lease.holders == [],
              f"{r.status_code}: {r.text[:200]}")

    # A06/A07: the mid-turn guard — a busy being is refused and the manifest is
    # byte-for-byte what it was (the persist lives UNDER the guard).
    with wbc(lock_locked=True) as fx:
        before = fx.manifest.read_bytes()
        r = post_apply(fx, True)
        check("A06 mid-turn in this process (lock held): 409, the WBC busy body",
              r.status_code == 409 and r.json().get("detail") == BUSY_DETAIL
              and r.json().get("applied") is False, f"{r.status_code}: {r.text[:200]}")
        check("A06b …and the manifest is byte-unchanged; the lease never consulted",
              fx.manifest.read_bytes() == before and fx.lease.holders == [])
    doc = arrival_manifest()
    doc["capabilities"][FLAG] = True
    with wbc(doc, lease_busy=True) as fx:
        before = fx.manifest.read_bytes()
        r = post_apply(fx, False)
        check("A07 a Session or day turn in flight (lease held): turning OFF is "
              "409 busy and changes nothing",
              r.status_code == 409 and r.json().get("detail") == BUSY_DETAIL
              and fx.manifest.read_bytes() == before
              and read_manifest(fx.beings_root)["capabilities"].get(FLAG) is True,
              f"{r.status_code}: {r.text[:200]}")

    # A08: a manifest that cannot be written is an honest refusal from UNDER the
    # guard — never a 500, never "applied".
    with wbc() as fx:
        fx.beings_root.chmod(0o555)
        try:
            r = post_apply(fx, True)
            d = r.json() if r.status_code == 422 else {}
            check("A08 an unwritable settings file: 422 refused, applied false, "
                  "plain words",
                  r.status_code == 422 and d.get("applied") is False
                  and d.get("detail")
                  == "could not save the Autonomous sessions setting",
                  f"{r.status_code}: {r.text[:200]}")
            check("A08b the refusal came from under the guard (lease entered)",
                  fx.lease.holders == [(BEING, HOLDER, False)], repr(fx.lease.holders))
        finally:
            fx.beings_root.chmod(0o755)
        check("A08c the read-back still reads OFF",
              get_state(fx).json().get("enabled") is False)

    # Fail AFTER the real atomic replacement, at the setter's own verification
    # read. The change has committed; a refusal must not claim otherwise.
    with wbc() as fx:
        real_load = being_config._load_from
        replaced = False
        real_write = being_config.atomic_write_yaml

        def write_then_mark(path, data):
            nonlocal replaced
            real_write(path, data)
            replaced = True

        def fail_verification(path):
            if replaced:
                raise OSError("synthetic verification failure")
            return real_load(path)

        with mock.patch.object(being_config, "atomic_write_yaml", write_then_mark), \
                mock.patch.object(being_config, "_load_from", fail_verification):
            r = post_apply(fx, True)
        d = r.json()
        check("A08d post-replacement read failure is unconfirmed, never applied:false",
              r.status_code == 500 and d.get("applied", "absent") is None
              and d.get("status") == "unconfirmed"
              and d.get("detail") == "the Autonomous sessions setting could not "
              "be confirmed — read the switch again before retrying",
              f"{r.status_code}: {r.text}")
        check("A08e the replacement really landed and the next state read sees ON",
              replaced and get_state(fx).json().get("enabled") is True)

    # A09: names.
    with wbc() as fx:
        r = post_apply(fx, True, name="no-such-home",
                       path="/api/manage/agents/no-such-home/autonomous-sessions/apply")
        check("A09 an unknown name is 404", r.status_code == 404, f"{r.status_code}")
        r = post_apply(fx, True, name="bad.name",
                       path="/api/manage/agents/bad.name/autonomous-sessions/apply")
        check("A09b a path-shaped name is 400", r.status_code == 400,
              f"{r.status_code}")

    # A10: no lock and no lease injected (the lease-less unit construction)
    # still applies — no surprise 409.
    with wbc(inject_guards=False) as fx:
        r = post_apply(fx, True)
        check("A10 without an injected lock/lease the switch still applies (200)",
              r.status_code == 200 and r.json().get("enabled") is True,
              f"{r.status_code}: {r.text[:160]}")

    # A11: the older `autonomy` flag is reported, never rewritten.
    doc = arrival_manifest()
    doc["capabilities"].update({FLAG: True, "autonomy": True})
    with wbc(doc) as fx:
        r = post_apply(fx, False)
        d = r.json() if r.status_code == 200 else {}
        check("A11 OFF with the older `autonomy` flag on: the answer reports it "
              "and leaves that key as it was",
              r.status_code == 200 and d.get("enabled") is False
              and d.get("legacy_autonomy_flag") is True
              and read_manifest(fx.beings_root)["capabilities"].get("autonomy") is True,
              f"{r.status_code}: {r.text[:240]}")


# ── C: cancellation — N2 landing-order pin ──────────────────────────────────
def section_cancellation() -> None:
    """LANDING-ORDER PIN: deliberately RED until N2's owned-job guard lands.

    Pause the REAL atomic manifest writer, cancel the endpoint waiter, and
    attempt a second operation through both the real asyncio lock and flock.
    No replacement guard is installed by this test.
    """
    import turn_lease

    print("[SECTION C] N2 landing-order pin — cancelled switch owns its write")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        root = tmp / "beings"
        write_manifest(root, arrival_manifest())
        entered = threading.Event()
        release = threading.Event()
        written = threading.Event()
        real_write = being_config.atomic_write_yaml

        def paused_write(path, doc):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release the paused writer")
            real_write(path, doc)
            written.set()

        async def exercise():
            lock = asyncio.Lock()
            router = manage_router.create_manage_router(
                client=NoLetta(), get_lock=lambda aid: lock, lease=turn_lease,
                beings_root=root, probes_root=tmp / "probes",
                backups_root=tmp / "backups")
            endpoint = next(r.endpoint for r in router.routes
                            if r.name == "autonomous_sessions_apply")
            req = manage_router.AutonomousSessionsApplyRequest
            waiter = asyncio.create_task(endpoint(
                BEING, req(confirm_name=BEING, enabled=True)))
            try:
                for _ in range(200):
                    if entered.is_set():
                        break
                    await asyncio.sleep(0.01)
                check("C00 the real manifest writer reached the pause",
                      entered.is_set())
                if not entered.is_set():
                    return
                waiter.cancel()
                # Allow the cancellation to reach the guard without waiting
                # for the paused worker itself to finish.
                await asyncio.sleep(0.1)
                lock_held = lock.locked()
                lease_held = False
                try:
                    with turn_lease.turn_lease(BEING, "second-operation",
                                               blocking=False):
                        pass
                except turn_lease.LeaseBusy:
                    lease_held = True
                second = await endpoint(BEING, req(confirm_name=BEING, enabled=False))
                check("C01 N2 landing-order pin: cancellation keeps lock+lease "
                      "until the writer finishes; second operation is refused",
                      lock_held and lease_held and second.status_code == 409
                      and not written.is_set(),
                      f"lock_held={lock_held} lease_held={lease_held} "
                      f"second_status={second.status_code} written={written.is_set()}")
            finally:
                release.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await waiter
                for _ in range(200):
                    if written.is_set() and not lock.locked() \
                            and not turn_lease.lease_busy(BEING):
                        break
                    await asyncio.sleep(0.01)
            check("C02 the cancelled write settles ON before both guards release",
                  written.is_set() and not lock.locked()
                  and not turn_lease.lease_busy(BEING)
                  and being_config.capability(BEING, FLAG))
            final = await endpoint(BEING, req(confirm_name=BEING, enabled=False))
            check("C03 a later operation can apply once the writer settles",
                  final.status_code == 200
                  and not being_config.capability(BEING, FLAG))

        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
                mock.patch.object(being_config, "atomic_write_yaml", paused_write), \
                mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"):
            asyncio.run(exercise())


# ── T: the tool reconcile does not own the flag ──────────────────────────────
class _Tool:
    def __init__(self, tid: str, name: str) -> None:
        self.id = tid
        self.name = name


class CapStub:
    """What /capabilities/plan and /capabilities/apply read from Letta: nothing
    attached, a registry carrying the two web tools. attach/detach are recorded."""

    def __init__(self) -> None:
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

        class _Registry:
            def list(self):
                return [_Tool("t-web", "web_search"),
                        _Tool("t-fetch", "read_webpage")]

            def upsert(self, source_code=None, **kwargs):
                # the web capability registers its page reader before attaching it
                return _Tool("t-fetch", "read_webpage")

        self.agents = _Agents()
        self.tools = _Registry()


@contextmanager
def wbc_with_tools(doc: dict | None = None):
    """The same router over a Letta stand-in the capability routes can read."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        manifest = write_manifest(beings_root, doc or arrival_manifest())
        stub = CapStub()
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root), \
                mock.patch.object(manage_router, "_snapshot_gate",
                                  lambda name, kind, supplied, p_root: (None, None)):
            router = manage_router.create_manage_router(
                client=stub, get_lock=(lambda aid: FakeLock()), lease=FakeLease(),
                beings_root=beings_root, probes_root=tmp / "probes",
                backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            yield types.SimpleNamespace(
                http=TestClient(app), beings_root=beings_root, manifest=manifest,
                stub=stub)


def section_tool_reconcile() -> None:
    print("[SECTION T] the tool reconcile does not own the flag")
    plan_path = f"/api/manage/agents/{BEING}/capabilities/plan"
    cap_apply = f"/api/manage/agents/{BEING}/capabilities/apply"

    with wbc_with_tools() as fx:
        off = fx.http.get(plan_path).json()
        _BODIES.append(repr(off))
        check("T01 the capability plan still lists the flag under not_enforced "
              "(it attaches no tool) and never under enforced or desired",
              FLAG in (off.get("not_enforced") or [])
              and FLAG not in (off.get("enforced") or [])
              and FLAG not in (off.get("desired") or {}), repr(off)[:300])

        before = fx.manifest.read_bytes()
        r = fx.http.post(cap_apply, json={
            "confirm_name": BEING, "confirm_phrase": f"APPLY {BEING}",
            "desired": {FLAG: True}})
        _BODIES.append(r.text)
        check("T02 the capability apply refuses the flag as a desired key — the "
              "switch stays its one writer",
              r.status_code == 422
              and r.json().get("detail") == f"unknown capability flag(s): {FLAG}"
              and fx.manifest.read_bytes() == before and fx.stub.mutations == [],
              f"{r.status_code}: {r.text[:200]}")

    doc = arrival_manifest()
    doc["capabilities"][FLAG] = True
    with wbc_with_tools(doc) as fx:
        on = fx.http.get(plan_path).json()
        check("T03 the tool plan is the same with the switch ON as OFF — no "
              "tool hangs on it",
              on.get("plan") == off.get("plan")
              and on.get("summary") == off.get("summary")
              and on.get("desired") == off.get("desired"), repr(on)[:300])


# ── R: OFF reaches no running Session or day ─────────────────────────────────
def _tree(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


def section_running_untouched() -> None:
    print("[SECTION R] OFF reaches no running Session or day")
    import run_session as rs

    doc = arrival_manifest()
    doc["capabilities"][FLAG] = True

    # R01/R02: a home with a Session in flight — the switch's OFF writes the one
    # manifest key and nothing else: no stop request, no other file, no process.
    with wbc(doc) as fx:
        memory = fx.beings_root / BEING / "Memory"
        memory.mkdir(parents=True)
        control = memory / "session_control.json"
        control.write_text(json.dumps({
            "session_id": "sess-synthetic-n6", "session_pid": 4242,
            "stop_requested": False, "current_turn": 2, "turn_budget": 6,
            "current_phase": "turn"}), encoding="utf-8")
        before = _tree(fx.beings_root)

        def _no_process(*a, **k):
            raise AssertionError("the switch reached for a process")

        with mock.patch.object(manage_router.subprocess, "run", _no_process), \
                mock.patch.object(manage_router.subprocess, "Popen", _no_process), \
                mock.patch.object(manage_router.os, "kill", _no_process):
            r = post_apply(fx, False)
        after = _tree(fx.beings_root)
        changed = sorted(k for k in set(before) | set(after)
                         if before.get(k) != after.get(k)
                         and not Path(k).name.startswith("."))
        check("R01 OFF with a Session in flight: 200, and the ONLY file that "
              "changed is the home's manifest",
              r.status_code == 200 and changed == [f"{BEING}.yaml"],
              f"{r.status_code} changed={changed}")
        check("R02 the Session's control file is byte-unchanged (no stop request "
              "written), no process signalled or spawned, no Letta call",
              control.read_bytes() == before[f"{BEING}/Memory/session_control.json"]
              and json.loads(control.read_text())["stop_requested"] is False
              and fx.letta.touched == [], repr(fx.letta.touched))

    # R03/R04/R05: the REAL Session turn loop. The Steward turns the switch OFF
    # between the opening turn and the next: the Session runs on to its own end
    # (the flag is read only when one starts), and the NEXT start is refused.
    with wbc(doc) as fx:
        (fx.beings_root / BEING / "Memory").mkdir(parents=True)
        labels: list[str] = []
        off: dict = {}

        def _stream(client, agent_id, content, label, being=None):
            labels.append(label)
            if len(labels) == 2:              # between turn 1 and turn 2
                off["r"] = post_apply(fx, False)
            return ("synthetic reply", None)

        ctx = {"agent_id": AGENT_ID, "session_id": "sess-synthetic-n6",
               "started_at": "2026-10-09T09:00:00+00:00",
               "last_updated": "2026-10-09T08:00:00+00:00"}
        schedule = [{"model": "synthetic/model-a", "turns": 3}]
        with mock.patch.object(rs, "BEINGS_ROOT", fx.beings_root), \
                mock.patch.object(rs, "stream_turn", _stream), \
                mock.patch.object(rs.time, "sleep", lambda s: None), \
                contextlib.redirect_stdout(io.StringIO()):
            rs.run_session(None, ctx, BEING, schedule, "opening prompt", False)
            final = json.loads((fx.beings_root / BEING / "Memory"
                                / "session_control.json").read_text())
            flag_after = read_manifest(fx.beings_root)["capabilities"].get(FLAG)
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    rs.capability_gate(BEING, dry_run=False)
                next_start = "started"
            except SystemExit:
                next_start = "refused"
        check("R03 the switch went OFF between turns (200, the manifest reads "
              "false)…", off.get("r") is not None and off["r"].status_code == 200
              and flag_after is False,
              f"r={getattr(off.get('r'), 'status_code', None)} flag={flag_after}")
        check("R04 …and the running Session ran on to its turn budget and its "
              "handoff, not stopped",
              final.get("ended_by") == "turn_budget" and final.get("turns_used") == 3
              and len(labels) == 4 and "handoff" in labels[-1],
              f"ended_by={final.get('ended_by')} turns={final.get('turns_used')} "
              f"labels={labels}")
        check("R05 the NEXT Session start is refused by the runner's gate",
              next_start == "refused", next_start)


# ── U: the Well-Being Center card ────────────────────────────────────────────
WBC_PAGE = REPO / "being-manager.html"

# A DOM stand-in good enough to run a page's own script under node: elements
# keep their children, class, text, value and click handler, so a harness can
# read what a card says and press its buttons. The page's init fetches never
# settle here, so nothing renders until the harness calls the page's functions.
_DOM = r"""
function _mkEl(tag) {
  var e = {
    tagName: String(tag || '').toUpperCase(), nodeType: 1,
    className: '', id: '', children: [], parentNode: null, _text: '',
    style: { cssText: '' }, dataset: {}, attributes: {},
    value: '', placeholder: '', type: '', disabled: false, hidden: false,
    checked: false, isConnected: true, onclick: null,
    appendChild: function (c) {
      if (c && typeof c === 'object') { c.parentNode = e; e.children.push(c); }
      return c;
    },
    removeChild: function (c) {
      var i = e.children.indexOf(c); if (i >= 0) e.children.splice(i, 1); return c;
    },
    remove: function () { if (e.parentNode) e.parentNode.removeChild(e); },
    contains: function (n) {
      if (n === e) return true;
      return e.children.some(function (c) { return c.contains && c.contains(n); });
    },
    setAttribute: function (k, v) { e.attributes[k] = String(v); },
    getAttribute: function (k) { return k in e.attributes ? e.attributes[k] : null; },
    removeAttribute: function (k) { delete e.attributes[k]; },
    addEventListener: function () {}, removeEventListener: function () {},
    focus: function () {}, blur: function () {}, scrollIntoView: function () {},
    click: function () {
      if (e.onclick) return e.onclick({ stopPropagation: function () {},
                                        preventDefault: function () {} });
    },
    querySelectorAll: function (sel) { return _query(e, sel); },
    querySelector: function (sel) { var r = _query(e, sel); return r.length ? r[0] : null; },
    closest: function () { return null; },
  };
  e.classList = {
    contains: function (c) { return e.className.split(/\s+/).indexOf(c) !== -1; },
    add: function (c) { if (!e.classList.contains(c)) e.className = (e.className + ' ' + c).trim(); },
    remove: function (c) {
      e.className = e.className.split(/\s+/).filter(function (x) { return x && x !== c; }).join(' ');
    },
    toggle: function (c, on) {
      var has = e.classList.contains(c); var want = (on === undefined) ? !has : !!on;
      if (want && !has) e.classList.add(c); if (!want && has) e.classList.remove(c);
      return want;
    },
  };
  Object.defineProperty(e, 'textContent', {
    get: function () {
      return e._text + e.children.map(function (c) { return c.textContent; }).join('');
    },
    set: function (v) { e.children = []; e._text = (v == null) ? '' : String(v); },
  });
  Object.defineProperty(e, 'innerHTML', {
    get: function () { return ''; },
    set: function (v) { e.children = []; e._text = ''; },
  });
  Object.defineProperty(e, 'firstChild', { get: function () { return e.children[0] || null; } });
  return e;
}
function _matches(n, sel) {
  if (!n || n.nodeType !== 1) return false;
  if (sel[0] === '.') return n.classList.contains(sel.slice(1));
  if (sel[0] === '#') return n.id === sel.slice(1);
  return n.tagName === sel.toUpperCase();
}
function _query(root, sel) {
  var out = [];
  (function walk(n) {
    n.children.forEach(function (c) {
      if (c.nodeType === 1) { if (_matches(c, sel)) out.push(c); walk(c); }
    });
  })(root);
  return out;
}
var _bySel = {};
globalThis.document = {
  createElement: _mkEl,
  createTextNode: function (t) {
    return { nodeType: 3, textContent: String(t), children: [],
             contains: function () { return false; } };
  },
  querySelector: function (sel) { if (!_bySel[sel]) _bySel[sel] = _mkEl('div'); return _bySel[sel]; },
  querySelectorAll: function () { return []; },
  getElementById: function (id) { return document.querySelector('#' + id); },
  addEventListener: function () {},
  activeElement: null,
  body: _mkEl('body'),
};
globalThis.window = globalThis;
globalThis.fetch = function () { return new Promise(function () {}); };
globalThis.setTimeout = function () { return 0; };
globalThis.setInterval = function () { return 0; };
globalThis.clearTimeout = function () {};
globalThis.clearInterval = function () {};
"""

# Drives renderSessionsSwitchCard() — the page's own function — through every
# state the Steward can meet. The state GET, the POST and the toast are the
# page's own seams (api / fetch / toast), scripted here; renderDetail re-renders
# just this card.
_WBC_HARNESS = r"""
;(async function () {
  var out = {};
  var NAME = 'switch-test-01';
  var BUSY = 'cannot apply while ' + NAME + ' is active (mid-turn, in a session, '
           + 'held by Orchestra, or mid Hands turn) — try again in a moment';
  var _toasts = [], _fetches = [], _apiPaths = [], _next = null, _card = null;
  var _state = { name: NAME, kind: 'being', purpose_profile: 'prepared_home',
                 lifecycle_state: 'active', enabled: false, legacy_autonomy_flag: false,
                 eligible_for_live_apply: true, blocking_reasons: [] };
  toast = function (msg, kind) { _toasts.push([msg, kind || '']); };
  api = async function (path) { _apiPaths.push(path); return JSON.parse(JSON.stringify(_state)); };
  fetch = async function (url, opts) {
    _fetches.push({ url: url, method: opts && opts.method,
                    body: (opts && opts.body) ? JSON.parse(opts.body) : null });
    var n = _next;
    return { ok: n.status >= 200 && n.status < 300, status: n.status,
             json: async function () { return n.body; } };
  };
  // The card re-rendered the way the page does it: rebuilt under #detail, then
  // the page's OWN reseedConfirmDrafts() (the UI-12 step renderDetail ends with).
  renderDetail = function () {
    var host = $('#detail');
    host.innerHTML = '';
    _card = renderSessionsSwitchCard();
    host.appendChild(_card);
    reseedConfirmDrafts();
  };
  selected = { type: 'being', name: NAME, status: 'active', model: null };
  activeTab = 'tools';
  detailData = {};
  function txt() { return _card.textContent; }
  function of(sel) { var n = _card.querySelector(sel); return n ? n.textContent : null; }
  function labels() { return _card.querySelectorAll('button').map(function (b) { return b.textContent; }); }
  function btn(label) {
    var b = _card.querySelectorAll('button').filter(function (x) { return x.textContent === label; });
    if (!b.length) throw new Error('no button labelled ' + label + ' in: ' + txt());
    return b[0];
  }
  async function settle() { for (var i = 0; i < 25; i++) await Promise.resolve(); }

  renderDetail();                                   // 1. nothing loaded yet
  out.loading = txt();
  await settle();
  out.state_paths = _apiPaths.slice();
  out.off = { title: of('.hands-title'), status: of('.hands-status'),
              lede: of('.hands-lede'), buttons: labels() };

  var _dialogs = [], _accept = false;
  window.confirm = function (message) { _dialogs.push(message); return _accept; };
  await btn('Turn on').click();                    // 2. cancel the native dialog
  await settle();
  out.confirm_on = { message: _dialogs[0], buttons: labels(),
                     has_input: !!_card.querySelector('input'),
                     style: btn('Turn on').style.cssText || '' };
  out.cancelled_on = { posts: _fetches.length, toasts: _toasts.length };
  renderDetail();                                  // a lazy re-render adds no ceremony
  out.rerender = { buttons: labels(), posts: _fetches.length,
                   has_input: !!_card.querySelector('input') };

  _accept = true;                                  // 3. accept ON
  _next = { status: 200, body: { status: 'ok', name: NAME, applied: true, enabled: true,
            enabled_before: false, changed: true, legacy_autonomy_flag: false,
            message: 'Autonomous sessions are ON for ' + NAME + '.' } };
  _state.enabled = true;
  var reads = _apiPaths.length;
  await btn('Turn on').click();
  await settle();
  out.applied = { request: _fetches[_fetches.length - 1], toasts: _toasts.slice(),
                  reread: _apiPaths.length - reads, status: of('.hands-status'),
                  status_style: _card.querySelector('.hands-status').style.cssText,
                  buttons: labels(), has_input: !!_card.querySelector('input') };

  _accept = false;                                 // 4. cancel OFF
  var posts = _fetches.length;
  await btn('Turn off').click();
  await settle();
  out.confirm_off = { message: _dialogs[_dialogs.length - 1] };
  out.cancelled = { buttons: labels(), has_input: !!_card.querySelector('input'),
                    posts: _fetches.length - posts };

  _accept = true;                                  // 5. accepted but busy
  _next = { status: 409, body: { status: 'refused', name: NAME, applied: false, detail: BUSY } };
  var posts = _fetches.length, toasts = _toasts.length;
  await btn('Turn off').click();
  await settle();
  out.refused = { shows_reason: txt().indexOf(BUSY) !== -1, buttons: labels(),
                  request: _fetches[_fetches.length - 1], posts: _fetches.length - posts,
                  status: of('.hands-status'), new_toasts: _toasts.length - toasts };

  sessionsSwitchError = null;                       // 7. not available
  _state.enabled = false; _state.eligible_for_live_apply = false;
  _state.blocking_reasons = ["lifecycle_state 'archived' is not 'active'"];
  detailData = {}; renderDetail(); await settle();
  out.blocked = { text: txt(), buttons: labels() };

  _state.eligible_for_live_apply = true;            // 8. the older Orchestra flag
  _state.blocking_reasons = []; _state.legacy_autonomy_flag = true;
  detailData = {}; renderDetail(); await settle();
  out.legacy = { text: txt(), status: of('.hands-status') };

  _state.enabled = true; _accept = false;
  detailData = {}; renderDetail(); await settle();
  await btn('Turn off').click();
  out.legacy_confirm = _dialogs[_dialogs.length - 1];

  api = async function () { var e = new Error('503'); e.status = 503; throw e; };
  detailData = {}; renderDetail(); await settle();  // 9. the read failed
  out.unavailable = { text: txt(), buttons: labels() };

  // Defer Refresh's pre-write read and the save's fresh read independently.
  out.deferred = {};
  for (var scenario of ['old-on', 'old-error', 'old-before-fresh']) {
    var pending = [], save;
    _state.enabled = true; _state.legacy_autonomy_flag = false;
    detailData = { sessionsSwitch: Object.assign({}, _state) };
    sessionsSwitchError = null;
    api = function (path) {
      if (!path.endsWith('/autonomous-sessions/state')) return Promise.resolve({});
      return new Promise(function (resolve, reject) { pending.push({resolve, reject}); });
    };
    fetch = function () { return new Promise(function (resolve) { save = resolve; }); };
    _accept = true;
    renderDetail();
    var saving = btn('Turn off').click();
    await selectItem('being', NAME, 'active', null, {preserveState:true});
    var old = pending.shift();
    if (!old || !save) throw new Error('Refresh/save requests were not deferred');
    save({ ok: true, json: async function () {
      return {status:'ok', applied:true, message:'Autonomous sessions are OFF for ' + NAME + '.'};
    }});
    await saving; await settle();
    var fresh = pending.shift();
    if (!fresh) throw new Error('Save did not request a fresh read-back');
    function oldReply() {
      if (scenario === 'old-error') {
        var e = new Error('503'); e.status = 503; old.reject(e);
      } else old.resolve(Object.assign({}, _state, {enabled:true}));
    }
    if (scenario === 'old-before-fresh') {
      oldReply(); await settle();
      out.deferred.loading = {text:txt(), loading:detailData.sessionsSwitchLoading,
                              extra_reads:pending.length};
    }
    fresh.resolve(Object.assign({}, _state, {enabled:false})); await settle();
    if (scenario !== 'old-before-fresh') { oldReply(); await settle(); }
    out.deferred[scenario] = {status:of('.hands-status'), buttons:labels(),
                              error:!!detailData.sessionsSwitch._error,
                              loading:detailData.sessionsSwitchLoading};
    if (scenario === 'old-on') {
      _accept = false;
      await _card.querySelector('button').click();
      out.deferred.next_dialog = _dialogs[_dialogs.length - 1];
      out.deferred.toast = _toasts[_toasts.length - 1];
    }
  }

  // Selection invalidates the previous view even while detail requests wait.
  var obsolete, releaseDetails = [];
  detailData = {};
  api = function (path) {
    if (path.endsWith('/autonomous-sessions/state'))
      return new Promise(function (resolve) { obsolete = resolve; });
    return new Promise(function (resolve) { releaseDetails.push(resolve); });
  };
  renderDetail();
  var oldView = detailData;
  var selecting = selectItem('being', NAME, 'active', null, {preserveState:true});
  obsolete(Object.assign({}, _state, {enabled:true})); await settle();
  out.replaced_view = {untouched:oldView.sessionsSwitch === undefined,
                       text:$('#detail').textContent};
  releaseDetails.forEach(function (resolve) { resolve({}); });
  await selecting;
  obsolete(Object.assign({}, _state, {enabled:false})); await settle();

  console.log(JSON.stringify(out));
})().catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
"""


def _script_block(html: str) -> str:
    """A page's single embedded <script> body."""
    out, keep = [], False
    for line in html.splitlines():
        if line.strip() == "<script>":
            keep = True
            continue
        if line.strip() == "</script>":
            keep = False
            continue
        if keep:
            out.append(line)
    return "\n".join(out)


def _run_node(source: str) -> tuple[str, dict | None, str]:
    """(status, result, detail). "no-node": no `node` on PATH — the ONLY skip.
    "failed": node exited nonzero or printed no JSON line — a FAILED case."""
    node = shutil.which("node")
    if not node:
        return "no-node", None, ""
    root = Path(tempfile.mkdtemp(prefix="hearth-sessions-switch-"))
    try:
        script = root / "page.js"
        script.write_text(source, encoding="utf-8")
        proc = subprocess.run([node, str(script)], capture_output=True, text=True,
                              timeout=120)
        if proc.returncode != 0:
            return ("failed", None,
                    f"node exited {proc.returncode}: {proc.stderr.strip()[:600]}")
        try:
            return "ok", json.loads(proc.stdout.strip().splitlines()[-1]), ""
        except (IndexError, ValueError):
            return "failed", None, "node printed no JSON result line"
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _css_px(html: str, selector: str) -> list[int]:
    """Every font-size (px) declared in a rule for exactly this selector."""
    return [int(m) for m in re.findall(
        r"(?m)^\s*" + re.escape(selector) + r"\s*\{[^}]*?font-size:\s*(\d+)px", html)]


def section_wbc_card() -> None:
    print("[SECTION U] the Well-Being Center card")
    html = WBC_PAGE.read_text(encoding="utf-8")
    name = BEING

    # ── static: where it sits, and the legibility floor (AGENTS §2.14) ───────
    check("U01 the card sits in the Tools area, directly under the Hands card",
          re.search(r"areaCard\(renderHandsCard\(\)\)\);\s*"
                    r"(?://[^\n]*\n\s*)*"
                    r"wrap\.appendChild\(areaCard\(renderSessionsSwitchCard\(\)\)\);",
                    html) is not None, "renderToolsArea does not place it there")
    start = html.find("// ─── Autonomous sessions (")
    block = html[start:html.find("\n  // ─── ", start + 10)] if start != -1 else ""
    check("U02 the card's code exists as one block", bool(block), "no block found")
    sizes = [int(m) for m in re.findall(r"font-size:\s*(\d+)px", block)]
    check("U03 no inline text below 16px and no faint ink in the card",
          bool(block) and all(n >= 16 for n in sizes) and "ink-faint" not in block,
          f"inline sizes={sizes}")
    floors = {".hands-title": 16, ".hands-status": 16, ".hands-lede": 16,
              ".live-note": 16, ".empty": 16, ".confirm-input": 16,
              "button.svc-btn": 15}
    got = {sel: _css_px(html, sel) for sel in floors}
    check("U04 every class the card uses meets the floor (text 16px, mono 15px)",
          all(got[sel] and min(got[sel]) >= px for sel, px in floors.items()),
          repr(got))
    check("U05 the reversible switch uses native confirmation and ordinary styling",
          bool(block) and "window.confirm(" in block
          and "confirm-input" not in block and "DANGER_BTN" not in block,
          "native-confirm shape missing")

    # ── behavioural: the page's own function, clicked through under node ─────
    status, d, detail = _run_node(_DOM + _script_block(html) + _WBC_HARNESS)
    if status == "no-node":
        print("  SKIP  U10-U21 behavioural cases — no `node` on PATH (dev-only)")
        return
    check("U10 the page script runs under node and the card renders in every "
          "state", status == "ok" and isinstance(d, dict), detail)
    if not isinstance(d, dict):
        return
    check("U11 before the state arrives the card says it is checking",
          f"Checking Autonomous sessions for {name}…" in d["loading"]
          and d["state_paths"]
          == [f"/api/manage/agents/{name}/autonomous-sessions/state"],
          json.dumps({"loading": d["loading"], "paths": d["state_paths"]}))
    check("U12 OFF: the plain label, the state, one sentence, one button",
          d["off"] == {"title": "Autonomous sessions", "status": "OFF",
                       "lede": f"Lets you start Sessions and Orchestra days for {name}.",
                       "buttons": ["Turn on"]}, json.dumps(d["off"]))
    check("U13 Turn on asks once in a native dialog with an ordinary button",
          d["confirm_on"] == {
              "message": (f"Turn Autonomous sessions ON for {name}? You will be "
                          f"able to start Sessions and Orchestra days for {name}."),
              "buttons": ["Turn on"], "has_input": False, "style": ""},
          json.dumps(d["confirm_on"]))
    check("U13b a tab re-render keeps the unchanged button and sends nothing",
          d["rerender"] == {"buttons": ["Turn on"], "posts": 0, "has_input": False},
          json.dumps(d["rerender"]))
    check("U14 cancelling ON sends nothing and claims no success",
          d["cancelled_on"] == {"posts": 0, "toasts": 0},
          json.dumps(d["cancelled_on"]))
    check("U15 accepting sends ONE name-confirmed request with the desired position",
          d["applied"]["request"] == {
              "url": f"/api/manage/agents/{name}/autonomous-sessions/apply",
              "method": "POST", "body": {"confirm_name": name, "enabled": True}},
          json.dumps(d["applied"]["request"]))
    check("U16 then the answer is shown and the state is READ BACK from the "
          "server: ON, and the button now turns it off",
          d["applied"]["toasts"]
          == [[f"Autonomous sessions are ON for {name}.", "ok"]]
          and d["applied"]["reread"] >= 1 and d["applied"]["status"] == "ON"
          and d["applied"]["buttons"] == ["Turn off"]
          and d["applied"]["has_input"] is False, json.dumps(d["applied"]))
    check("U17 OFF explains running work; cancelling sends nothing",
          d["confirm_off"] == {
              "message": (f"Turn Autonomous sessions OFF for {name}? A Session or "
                          "day that is already running is not stopped; the next "
                          "one will not start.")}
          and d["cancelled"] == {"buttons": ["Turn off"], "has_input": False, "posts": 0},
          json.dumps([d["confirm_off"], d["cancelled"]]))
    check("U18 a refusal shows the server's own sentence, claims no success, and "
          "the switch reads as it was",
          d["refused"]["shows_reason"] is True and d["refused"]["posts"] == 1
          and d["refused"]["request"]["body"]["enabled"] is False
          and d["refused"]["status"] == "ON"
          and d["refused"]["buttons"] == ["Turn off"]
          and d["refused"]["new_toasts"] == 0, json.dumps(d["refused"]))
    check("U19 an archived home: the reason, and no button to press",
          "Not available: lifecycle_state 'archived' is not 'active'"
          in d["blocked"]["text"] and d["blocked"]["buttons"] == [],
          json.dumps(d["blocked"]))
    check("U20 the older Orchestra flag is said plainly beside an OFF switch",
          d["legacy"]["status"] == "OFF"
          and (f"Orchestra days can still run for {name} with this switch OFF "
               "because its older autonomy setting is ON.") in d["legacy"]["text"],
          json.dumps(d["legacy"]))
    check("U20b OFF confirmation never promises to stop days allowed by the alias",
          d["legacy_confirm"] == f"Turn Autonomous sessions OFF for {name}? "
          "A Session or day that is already running is not stopped. New Sessions "
          "will not start; Orchestra days can still run because the older "
          "autonomy setting is ON.", repr(d["legacy_confirm"]))
    check("U21 a state that cannot be read says so, with no button",
          "Autonomous sessions status unavailable (503)." in d["unavailable"]["text"]
          and d["unavailable"]["buttons"] == [], json.dumps(d["unavailable"]))
    # The state word is the thing to read. The page's shared ON green measures
    # about 4.4:1 on a card — fainter than the faint ink the inspector forbids —
    # so this card's ON is full-brightness ink; the word carries the meaning.
    check("U22 ON is shown in full-brightness ink, not the faint green",
          d["applied"]["status_style"] == "color:var(--ink);",
          repr(d["applied"]["status_style"]))

    for key, case in [("old-on", "U23 an older Refresh ON response cannot overwrite the OFF read-back"),
                      ("old-error", "U24 an older Refresh error cannot overwrite the OFF read-back")]:
        got = d["deferred"][key]
        check(case, got == {"status": "OFF", "buttons": ["Turn on"],
                            "error": False, "loading": False}, json.dumps(got))
    check("U26 a stale response cannot end loading or restart reads",
          d["deferred"]["loading"]["loading"] is True
          and d["deferred"]["loading"]["extra_reads"] == 0
          and "Checking Autonomous sessions" in d["deferred"]["loading"]["text"]
          and d["deferred"]["old-before-fresh"] == {
              "status": "OFF", "buttons": ["Turn on"], "error": False, "loading": False},
          json.dumps(d["deferred"]["loading"]))
    check("U27 the next click offers ON and the success toast still says OFF",
          "sessions ON" in d["deferred"]["next_dialog"]
          and d["deferred"]["toast"] == [f"Autonomous sessions are OFF for {name}.", "ok"],
          json.dumps(d["deferred"]))
    check("U28 selection invalidates reads before the replacement view loads",
          d["replaced_view"]["untouched"] is True
          and d["replaced_view"]["text"] == f"Loading {name}…",
          json.dumps(d["replaced_view"]))


# ── G: the real gates follow the switch, and say where it is ─────────────────
def sessions_off_sentence(name: str) -> str:
    """What the Sessions page shows when Start is refused for the flag."""
    return (f"Autonomous sessions are off for {name}. Turn them on in the "
            f"Well-Being Center: open {name}, then Tools, then Autonomous sessions.")


def runner_off_sentence(name: str) -> str:
    """What the Session runner writes (its run log, or a terminal) at its gate."""
    return (f"Autonomous sessions are off for {name}. Turn them on in the "
            f"Well-Being Center (open {name}, then Tools, then Autonomous "
            "sessions), then start the Session again.")


def orchestra_off_blocker(name: str) -> str:
    """What the Orchestra console shows when a day cannot arm for the flag."""
    return (f"{name}: autonomous sessions are off — turn them on in the "
            f"Well-Being Center (open {name}, then Tools, then Autonomous sessions)")


ORCHESTRA_ENDED_LABEL = "autonomous sessions are off (Well-Being Center, Tools)"


def section_gates() -> None:
    print("[SECTION G] the real gates follow the switch, and say where it is")
    import server                      # lazy Letta client; never called here
    import run_session as rs
    import orchestra_router as orr
    import orchestra_common as oc
    import day_runtime as dr

    def _no_spawn(*a, **k):
        raise AssertionError("a Session runner was spawned")

    def _session_start(schedule):
        r = TestClient(server.app).post("/api/session/start", json={
            "being": BEING, "schedule": schedule,
            "opening_prompt": "synthetic opening"})
        _BODIES.append(r.text)
        return r

    def _runner_gate():
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rs.capability_gate(BEING, dry_run=False)
            return "passed", err.getvalue()
        except SystemExit as e:
            return f"exit {e.code}", err.getvalue()

    def _arm_blockers():
        with mock.patch.object(orr, "_conductor_alive", lambda: True), \
                mock.patch.object(oc, "halt_active", lambda: False), \
                mock.patch.object(oc, "model_allowlist", lambda: set()), \
                mock.patch.object(oc, "PRICES_PATH",
                                  Path("/nonexistent/__no_prices__.json")):
            return orr._preflight({"days": {BEING: {
                "enabled": True, "model": "synthetic/model-a"}}})["blockers"]

    def _day_start():
        with mock.patch.object(dr, "_install_signal_handlers", lambda: None):
            return dr.run_day(None, BEING, {}, "2026-10-09", dry_run=False)

    one_turn = [{"model": "synthetic/model-a", "turns": 1}]

    # OFF — the home as it arrives. Every gate refuses, in plain words.
    with wbc() as fx, mock.patch.object(server.subprocess, "Popen", _no_spawn):
        r = _session_start(one_turn)
        check("G01 Sessions page Start with the switch OFF: 403, and the reason "
              "says where the switch is",
              r.status_code == 403
              and r.json().get("detail") == sessions_off_sentence(BEING),
              f"{r.status_code}: {r.text[:260]}")
        outcome, err = _runner_gate()
        check("G02 the Session runner's own gate refuses in the same plain words "
              "(no 'YAML')",
              outcome == "exit 1"
              and err.strip() == "ERROR: " + runner_off_sentence(BEING),
              f"{outcome}: {err.strip()[:260]}")
        blockers = _arm_blockers()
        check("G03 the Orchestra cannot arm a day for it, and the blocker says "
              "where the switch is",
              blockers == [orchestra_off_blocker(BEING)], repr(blockers))
        day = _day_start()
        check("G04 an Orchestra day does not start (ended_by no_capability, "
              "before any turn)",
              day.get("ended_by") == "no_capability" and fx.letta.touched == [],
              repr(day))

        # ON — through the switch itself; the same gates now let a start through.
        r = post_apply(fx, True)
        check("G05 the switch turned ON through its own route",
              r.status_code == 200 and r.json().get("enabled") is True,
              f"{r.status_code}: {r.text[:160]}")
        r = _session_start([])           # an empty schedule stops right AFTER the gate
        check("G06 Sessions page Start now passes the gate (it reaches the next "
              "check; nothing is spawned)",
              r.status_code == 400
              and r.json().get("detail") == "schedule must be a non-empty list",
              f"{r.status_code}: {r.text[:200]}")
        outcome, err = _runner_gate()
        check("G07 the Session runner's gate passes", outcome == "passed",
              f"{outcome}: {err.strip()[:200]}")
        check("G08 the Orchestra's arming check has no blocker for it",
              _arm_blockers() == [], repr(_arm_blockers()))

        # …and OFF again: the NEXT start is refused once more.
        post_apply(fx, False)
        r = _session_start(one_turn)
        check("G09 turned OFF again: the next Start is refused again (403)",
              r.status_code == 403
              and r.json().get("detail") == sessions_off_sentence(BEING),
              f"{r.status_code}: {r.text[:200]}")

    # The older `autonomy` flag alone: the Orchestra accepts it, Sessions do not
    # — the fact behind the read-back's `legacy_autonomy_flag` (S06).
    doc = arrival_manifest()
    doc["capabilities"]["autonomy"] = True
    with wbc(doc):
        outcome, _err = _runner_gate()
        check("G10 the older `autonomy` flag alone: an Orchestra day may arm, a "
              "Session may not",
              _arm_blockers() == [] and outcome == "exit 1",
              f"blockers={_arm_blockers()} runner={outcome}")


# ── U (cont.): the Sessions page and the Orchestra console ───────────────────
SESSIONS_PAGE = REPO / "hearth-sessions.html"
ORCHESTRA_PAGE = REPO / "orchestra-console.html"

# startSession() — the Sessions page's own function — against a scripted
# answer. SENTENCE is filled in below with the server's refusal words.
_SESSIONS_HARNESS = r"""
;(async function () {
  var NAME = 'switch-test-01';
  var SENTENCE = __SENTENCE__;
  var out = {};
  getSchedule = function () { return [{ model: 'synthetic/model-a', turns: 2 }]; };
  invalidSegmentCount = function () { return 0; };
  currentBeing = NAME;
  $('#opening-prompt').value = 'synthetic opening';
  $('#audio-toggle').checked = false;
  var calls = [];
  function answer(status, body) {
    fetch = async function (url, opts) {
      calls.push({ url: url, being: JSON.parse(opts.body).being });
      return { ok: false, status: status, statusText: 'x',
               json: async function () { return body; },
               text: async function () { return JSON.stringify(body); } };
    };
  }
  answer(403, { detail: SENTENCE });
  await startSession();
  out.refused = { shown: $('#action-error').textContent, hidden: $('#action-error').hidden,
                  start_disabled: $('#btn-start').disabled, calls: calls.slice() };
  answer(500, { detail: 'synthetic failure' });
  await startSession();
  out.other = { shown: $('#action-error').textContent };
  answer(409, { error: 'busy', detail: 'Something else is writing this being\'s settings right now — please try again in a moment.' });
  await startSession();
  out.busy = { shown: $('#action-error').textContent };
  console.log(JSON.stringify(out));
})().catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
"""

_ORCHESTRA_HARNESS = r"""
console.log(JSON.stringify({ no_capability: endedLabel('no_capability'),
                             archived: endedLabel('archived') }));
"""


def section_other_pages() -> None:
    print("[SECTION U, cont.] the Sessions page and the Orchestra console")
    sentence = sessions_off_sentence(BEING)

    sessions_html = SESSIONS_PAGE.read_text(encoding="utf-8")
    status, d, detail = _run_node(
        _DOM + _script_block(sessions_html)
        + _SESSIONS_HARNESS.replace("__SENTENCE__", json.dumps(sentence)))
    if status == "no-node":
        print("  SKIP  U30-U32 — no `node` on PATH (dev-only)")
    else:
        check("U30 the Sessions page script runs under node", status == "ok"
              and isinstance(d, dict), detail)
        if isinstance(d, dict):
            check("U31 a refused Start shows the Hearth's sentence as it is — no "
                  "status code, no JSON braces — and Start is usable again",
                  d["refused"]["shown"] == sentence
                  and d["refused"]["hidden"] is False
                  and d["refused"]["start_disabled"] is False
                  and d["refused"]["calls"]
                  == [{"url": "/api/session/start", "being": BEING}],
                  json.dumps(d["refused"]))
            check("U32 every other failure keeps the page's existing wording",
                  d["other"]["shown"].startswith("start failed: 500 "),
                  json.dumps(d["other"]))
            check("U32b a Session 409 with no message shows that answer's "
                  "detail, not 'session already running'",
                  "session already running" not in d["busy"]["shown"]
                  and "please try again in a moment" in d["busy"]["shown"],
                  json.dumps(d.get("busy")))

    console_html = ORCHESTRA_PAGE.read_text(encoding="utf-8")
    check("U33 the Orchestra console no longer says 'autonomy capability'",
          "autonomy capability" not in console_html
          and ORCHESTRA_ENDED_LABEL in console_html, "old wording still present")
    status, d, detail = _run_node(
        _DOM + _script_block(console_html) + _ORCHESTRA_HARNESS)
    if status == "no-node":
        print("  SKIP  U34 — no `node` on PATH (dev-only)")
    else:
        check("U34 a day that ended for the switch says so, and where it is",
              status == "ok" and isinstance(d, dict)
              and d.get("no_capability") == ORCHESTRA_ENDED_LABEL
              and d.get("archived") == "the being is archived",
              detail or json.dumps(d))


def main() -> int:
    print("probe_sessions_switch_units — the autonomous-Sessions switch (N6)")
    section_state()
    section_default_off()
    section_apply()
    section_cancellation()
    section_tool_reconcile()
    section_running_untouched()
    section_gates()
    section_wbc_card()
    section_other_pages()

    leaked = [b for b in _BODIES if AGENT_ID in b]
    check("LEAK the agent id is absent from every response body", not leaked,
          f"{len(leaked)} leaky bodies")

    failed = [c for c, ok, _ in _results if not ok]
    print(f"\nSummary: {len(_results) - len(failed)}/{len(_results)} PASS"
          + (f" — FAILURES: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
