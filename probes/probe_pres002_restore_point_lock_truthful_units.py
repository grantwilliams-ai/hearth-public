#!/usr/bin/env python3
"""Probe — PRES-002 restore-point lock/lease + truthful failure (manage_router).

Hermetic backend unit test (no Letta, no real entity, no real .af, no
/mnt/vault writes): build create_manage_router(...) with a stub client, an
INJECTED get_lock, and an INJECTED lease bundle, then drive
POST /agents/{name}/restore-point/apply over a FastAPI TestClient with the
snapshot subprocess and (where needed) os.replace patched out. Synthetic JSON
bytes stand in for the AgentFile export; the writer is never actually launched.
Mirrors probes/probe_conc001_mutation_lock_lease_units.py (FakeLock/FakeLease +
injected guards) and probes/probe_af_export_hardening_units.py (synthetic bytes,
_record accumulator, leak scan).

Locks the contract PRES-002 adds:

  HALF A — lock/lease parity (mirrors CONC-001):
    1.  In-process lock busy   -> 409, export NEVER called, NO .af written.
    2.  Lease busy             -> 409, export NEVER called, lock acquired+released.
    2b. LeaseBusy at acquire   -> 409 (turn_lease raises), export NEVER called.
    3.  Success                -> 201; export observes lock+lease HELD; the
                                  ~300s snapshot subprocess observes lock+lease
                                  RELEASED (held only across export + write).
    G.  Graceful degrade       -> no get_lock + no lease injected still applies.

  HALF B — truthful failure (each of the 4 writer-failure exits):
    4a. writer timeout (504)   |
    4b. writer launch fail(500)|  fresh .af renamed to '<name>-...af.incomplete',
    4c. writer rc != 0  (422)  |  response carries restore_point="incomplete" +
    4d. unparseable out (500)  |  quarantined=true, and the plain '.af' is gone.
    5.  quarantine rename fails -> orphan DELETED (no counted artifact, no
                                   .incomplete marker), quarantined=false.

  COUNTER — GET /preservation + _newest_artifact never report a quarantined
            '.af.incomplete' as the latest restore point.

Plus a leak scan: no agent-id-shaped string, no synthetic .af bytes, and no
filesystem path in any response body or printed line.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO))

import being_config       # noqa: E402  (sys.path adjusted above)
import manage_router      # noqa: E402
import snapshot_create    # noqa: E402 — its roots are redirected in drive()
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import yaml  # noqa: E402


AGENT_ID = "agent-SECRET-DO-NOT-LEAK-123"
BEING = "anya"
# Synthetic payload (valid JSON so Step-3 sanity passes and the run reaches the
# snapshot step). NOT a real AgentFile; the distinctive marker must never appear
# in any response body or printed line.
SYNTHETIC_AF = b'{"synthetic_agentfile": true, "marker": "PRES002-NOT-REAL"}'

# The exact CONC-001 §6 refusal detail the guard must return (em-dash included).
BUSY_DETAIL = (f"cannot apply while {BEING} is active (mid-turn, in a session, "
               "held by Orchestra, or mid Hands turn) — try again in a moment")

_results: list[tuple[str, bool, str]] = []
_OUTPUT: list[str] = []
_LEAK_NEEDLES: list[str] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)
    _OUTPUT.append(line)


def _print(line: str) -> None:
    print(line)
    _OUTPUT.append(line)


# ── fakes for the two real guards (mirror the CONC-001 probe) ───────────────
class FakeLock:
    """asyncio.Lock surface the route uses: .locked() + async context manager."""

    def __init__(self, locked: bool = False) -> None:
        self._locked = locked
        self.acquire_count = 0
        self.release_count = 0

    def locked(self) -> bool:
        return self._locked

    async def acquire(self):
        self._locked = True
        self.acquire_count += 1

    def release(self):
        self._locked = False
        self.release_count += 1

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, *exc):
        self.release()
        return False


class FakeLeaseBusy(Exception):
    pass


class FakeLease:
    """Mirrors the injected lease bundle (lease_busy / turn_lease / LeaseBusy)."""

    def __init__(self, busy: bool = False, raise_on_acquire: bool = False) -> None:
        self._busy = busy
        self._raise = raise_on_acquire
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
        assert holder == "wbc-mutation", holder
        assert blocking is False
        if self._raise:                      # lease grabbed between pre-check + acquire
            raise self.LeaseBusy("race: lease busy at acquire")
        self.held = True
        self.enter_count += 1
        try:
            yield
        finally:
            self.held = False
            self.exit_count += 1


# ── stub Letta client + fake snapshot subprocess ────────────────────────────
class _Agents:
    def __init__(self, on_export=None) -> None:
        self.on_export = on_export

    def export_file(self, agent_id=None):
        if self.on_export is not None:
            self.on_export()
        return SYNTHETIC_AF


class _StubClient:
    def __init__(self, on_export=None) -> None:
        self.agents = _Agents(on_export=on_export)


class _Completed:
    """Stand-in for subprocess.CompletedProcess (only the fields the route reads)."""

    def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _write_being(beings_root: Path, name: str) -> None:
    """A prepared-home manifest: status 'active' -> lifecycle 'active', so the
    archived gate passes and purpose derives 'prepared_home'."""
    beings_root.mkdir(parents=True, exist_ok=True)
    (beings_root / f"{name}.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "status": "active",
                        "agent_id": AGENT_ID, "name": name}),
        encoding="utf-8",
    )


def drive(*, inject_lock=True, inject_lease=True,
          lock_locked=False, lease_busy=False, lease_raise=False,
          writer_mode="ok", quarantine_rename_fail=False):
    """Build + drive one restore-point/apply request.
    Returns (resp, obs, lock, leaseobj, files) where files = {plain, incomplete}
    are the basenames present in backups_root AFTER the request (captured inside
    the temp-dir lifetime)."""
    obs = {"export_called": False,
           "lock_held_during_export": None, "lease_held_during_export": None,
           "snapshot_called": False,
           "lock_held_during_snapshot": None, "lease_held_during_snapshot": None}
    lock = FakeLock(locked=lock_locked)
    leaseobj = FakeLease(busy=lease_busy, raise_on_acquire=lease_raise)

    def on_export():
        obs["export_called"] = True
        obs["lock_held_during_export"] = lock.locked()
        obs["lease_held_during_export"] = leaseobj.held

    stub = _StubClient(on_export=on_export)

    def fake_run(*a, **kw):
        obs["snapshot_called"] = True
        obs["lock_held_during_snapshot"] = lock.locked()
        obs["lease_held_during_snapshot"] = leaseobj.held
        if writer_mode == "timeout":
            raise subprocess.TimeoutExpired(cmd=["snapshot_create"], timeout=300)
        if writer_mode == "launch_fail":
            raise RuntimeError("simulated writer launch failure")
        if writer_mode == "rc_nonzero":
            return _Completed(2, "", "validation: writer refused the supplied path")
        if writer_mode == "unparseable":
            return _Completed(0, "noise without the expected fields\n", "")
        return _Completed(
            0, "snapshot_id: pres-snap-1\nverification: ok\naf: present\n", "")

    real_replace = os.replace

    def fake_replace(src, dst):
        # Fail ONLY the quarantine rename (dst '*.af.incomplete'); the Step-2
        # atomic write (dst '*.af') still goes through the real os.replace.
        if str(dst).endswith(".incomplete"):
            raise OSError("simulated quarantine rename failure")
        return real_replace(src, dst)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        probes_root = tmp / "probes"
        backups_root = tmp / "backups"
        _write_being(beings_root, BEING)

        patches = [
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router.subprocess, "run", fake_run),
            # After a successful restore point the route refreshes the being's
            # preservation facts (render_orientation.refresh_continuity), which
            # reads snapshot_create's module roots, not the router's arguments —
            # unpatched, the LIVE backups, probes and snapshots folders.
            mock.patch.object(snapshot_create, "LETTA_BACKUPS_ROOT", backups_root),
            mock.patch.object(snapshot_create, "PROBES_ROOT", probes_root),
            mock.patch.object(snapshot_create, "SNAPSHOTS_ENTITIES_ROOT",
                              tmp / "snapshots"),
        ]
        if quarantine_rename_fail:
            patches.append(mock.patch.object(manage_router.os, "replace",
                                             fake_replace))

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
            resp = c.post(f"/api/manage/agents/{BEING}/restore-point/apply")
            plain = sorted(p.name for p in
                           backups_root.glob(f"{BEING}-restorepoint-*.af"))
            incs = sorted(p.name for p in
                          backups_root.glob(f"{BEING}-restorepoint-*.af.incomplete"))
    _LEAK_NEEDLES.append(resp.text)
    return resp, obs, lock, leaseobj, {"plain": plain, "incomplete": incs}


def _is_busy_409(resp) -> bool:
    if resp.status_code != 409:
        return False
    d = resp.json()
    return (d.get("status") == "refused" and d.get("name") == BEING
            and d.get("applied") is False and d.get("detail") == BUSY_DETAIL)


# ── HALF A — lock/lease parity ──────────────────────────────────────────────
def _half_a() -> None:
    _print("HALF A — restore-point lock/lease parity:")

    # 1. in-process lock busy -> 409; export never called; NO .af written.
    resp, obs, lock, lease, files = drive(lock_locked=True)
    _record("A1 lock busy -> 409, no export, no .af written",
            _is_busy_409(resp) and obs["export_called"] is False
            and lock.acquire_count == 0
            and files["plain"] == [] and files["incomplete"] == [],
            f"status={resp.status_code} export={obs['export_called']} "
            f"acquired={lock.acquire_count} files={files}")

    # 2. lease busy -> 409; lock acquired+released; turn_lease never entered; no export.
    resp, obs, lock, lease, files = drive(lease_busy=True)
    _record("A2 lease busy -> 409, lock released, no export",
            _is_busy_409(resp) and obs["export_called"] is False
            and lock.acquire_count >= 1 and lock.release_count >= 1
            and lock.locked() is False and lease.enter_count == 0
            and files["plain"] == [],
            f"status={resp.status_code} export={obs['export_called']} "
            f"lock_rel={lock.release_count} lease_enter={lease.enter_count}")

    # 2b. lease flips busy AT acquire (TOCTOU) -> turn_lease raises -> 409; no export.
    resp, obs, lock, lease, files = drive(lease_raise=True)
    _record("A2b lease TOCTOU (turn_lease raises) -> 409, no export",
            _is_busy_409(resp) and obs["export_called"] is False
            and lease.busy_checks >= 1 and lease.enter_count == 0
            and lock.locked() is False and files["plain"] == [],
            f"status={resp.status_code} export={obs['export_called']}")

    # 3. success: export AND snapshot under the same lock+lease; both released after.
    resp, obs, lock, lease, files = drive(writer_mode="ok")
    d = resp.json() if resp.status_code == 201 else {}
    _record("A3 success: export and snapshot hold the same lock+lease",
            resp.status_code == 201 and d.get("status") == "ok"
            and d.get("restore_point_verification") == "ok"
            and obs["lock_held_during_export"] is True
            and obs["lease_held_during_export"] is True
            and obs["snapshot_called"] is True
            and obs["lock_held_during_snapshot"] is True
            and obs["lease_held_during_snapshot"] is True
            and lock.locked() is False and lock.release_count >= 1
            and lease.held is False and lease.exit_count >= 1
            and len(files["plain"]) == 1 and files["incomplete"] == [],
            f"status={resp.status_code} lock@exp={obs['lock_held_during_export']} "
            f"lock@snap={obs['lock_held_during_snapshot']} "
            f"lease@snap={obs['lease_held_during_snapshot']} files={files}")

    # G. graceful degrade: no get_lock + no lease injected -> still applies (201).
    resp, obs, lock, lease, files = drive(inject_lock=False, inject_lease=False,
                                          writer_mode="ok")
    d = resp.json() if resp.status_code == 201 else {}
    _record("AG no lock/lease injected -> applies (no surprise 409)",
            resp.status_code == 201 and d.get("status") == "ok"
            and obs["export_called"] is True and len(files["plain"]) == 1,
            f"status={resp.status_code} export={obs['export_called']} files={files}")


# ── HALF B — truthful failure ───────────────────────────────────────────────
_WRITER_FAILURES = [
    ("B4a writer timeout",     "timeout",      504, "error"),
    ("B4b writer launch fail", "launch_fail",  500, "error"),
    ("B4c writer rc != 0",     "rc_nonzero",   422, "refused"),
    ("B4d unparseable output", "unparseable",  500, "error"),
]


def _half_b() -> None:
    _print("HALF B — truthful failure (quarantine the orphan .af):")

    for label, mode, code, status in _WRITER_FAILURES:
        resp, obs, lock, lease, files = drive(writer_mode=mode)
        d = resp.json() if resp.status_code == code else {}
        ok = (resp.status_code == code and d.get("status") == status
              and d.get("restore_point") == "incomplete"
              and d.get("quarantined") is True
              and files["plain"] == []                 # plain .af no longer counted
              and len(files["incomplete"]) == 1        # quarantine marker present
              # both guards released even on the failure path
              and lock.locked() is False and lease.held is False)
        _record(f"{label} -> {code} + .af quarantined as incomplete",
                ok,
                f"status={resp.status_code} rp={d.get('restore_point')} "
                f"quar={d.get('quarantined')} files={files}")

    # 5. quarantine rename itself fails -> orphan DELETED (no counted artifact,
    #    no .incomplete marker); quarantined=false; still restore_point=incomplete.
    resp, obs, lock, lease, files = drive(writer_mode="timeout",
                                          quarantine_rename_fail=True)
    d = resp.json() if resp.status_code == 504 else {}
    _record("B5 quarantine rename fails -> orphan deleted, none counted",
            resp.status_code == 504 and d.get("restore_point") == "incomplete"
            and d.get("quarantined") is False
            and files["plain"] == [] and files["incomplete"] == [],
            f"status={resp.status_code} rp={d.get('restore_point')} "
            f"quar={d.get('quarantined')} files={files}")


# ── COUNTER — a quarantined .af.incomplete is never the latest restore point ─
def _counter() -> None:
    _print("COUNTER — preservation never reports an .af.incomplete as latest:")

    # _newest_artifact directly: a NEWER '.af.incomplete' must not beat an older
    # real '.af'; an .incomplete-only dir reports nothing.
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        af = d / f"{BEING}-restorepoint-20260101T000000Z.af"
        inc = d / f"{BEING}-restorepoint-20260102T000000Z.af.incomplete"
        af.write_bytes(b"{}")
        inc.write_bytes(b"{}")
        os.utime(af, (1_000_000_000, 1_000_000_000))     # older
        os.utime(inc, (2_000_000_000, 2_000_000_000))     # newer
        res = manage_router._newest_artifact(d, f"{BEING}-restorepoint-*.af")
        _record("C1 _newest_artifact ignores newer .incomplete, returns .af",
                res is not None and res.get("basename") == af.name
                and res.get("count") == 1,
                f"basename={res.get('basename') if res else None} "
                f"count={res.get('count') if res else None}")
        af.unlink()
        res2 = manage_router._newest_artifact(d, f"{BEING}-restorepoint-*.af")
        _record("C2 _newest_artifact -> None when only .incomplete present",
                res2 is None, f"res={res2}")

    # GET /preservation end-to-end: same shape through the live route.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        backups_root = tmp / "backups"
        backups_root.mkdir(parents=True, exist_ok=True)
        _write_being(beings_root, BEING)
        af = backups_root / f"{BEING}-restorepoint-20260101T000000Z.af"
        inc = backups_root / f"{BEING}-restorepoint-20260102T000000Z.af.incomplete"
        af.write_bytes(b"{}")
        inc.write_bytes(b"{}")
        os.utime(af, (1_000_000_000, 1_000_000_000))
        os.utime(inc, (2_000_000_000, 2_000_000_000))
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root):
            router = manage_router.create_manage_router(
                client=_StubClient(), get_lock=None, lease=None,
                beings_root=beings_root, probes_root=tmp / "probes",
                backups_root=backups_root)
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            resp = TestClient(app).get(
                f"/api/manage/agents/{BEING}/preservation")
        d = resp.json() if resp.status_code == 200 else {}
        rp = d.get("restore_point") or {}
        _record("C3 GET /preservation: .incomplete not reported as latest",
                resp.status_code == 200
                and rp.get("basename") == af.name
                and not str(rp.get("basename", "")).endswith(".incomplete"),
                f"status={resp.status_code} basename={rp.get('basename')}")
    _LEAK_NEEDLES.append(resp.text)


# ── LEAK SCAN ───────────────────────────────────────────────────────────────
def _leak_scan() -> None:
    _print("LEAK SCAN:")
    bodies = "\n".join(_LEAK_NEEDLES)
    out = "\n".join(_OUTPUT)
    blob = bodies + "\n" + out
    leaked_id = AGENT_ID in blob
    leaked_af = "PRES002-NOT-REAL" in blob or "synthetic_agentfile" in blob
    leaked_path = any(s in bodies for s in ("/tmp", "/mnt", ".af.tmp"))
    _record("L no agent-id / .af bytes / path in any response or output",
            not leaked_id and not leaked_af and not leaked_path,
            f"id={leaked_id} af={leaked_af} path={leaked_path}")


def _page_heading() -> None:
    """P4: an incomplete restore point is not headed as created, and the
    note names the checks the route really runs (JSON, file present,
    snapshot record) — not ZIP magic."""
    page = (Path(__file__).resolve().parents[1] / "being-manager.html"
            ).read_text(encoding="utf-8")
    start = page.find("function showRestorePointSuccess(")
    chunk = page[start:start + 1600]
    _record("P4 an incomplete restore point is not headed Restore point created",
            "Restore point written — a check did not confirm" in chunk
            and "verified\n      ? 'Restore point created'" in chunk
            and "ZIP magic" not in chunk
            and "that it is JSON" in chunk
            and "snapshot record was written" in chunk,
            "heading/note missing")


def _preserve_limit_sentence() -> None:
    """P3: the button the Steward presses says what a restore point and a
    chat export leave out. The orientation no longer calls the export the
    complete conversation."""
    limit = ("A restore point does not include other conversation threads or "
             "archival memory (the nightly database backup holds those), and "
             "a chat export is the main conversation only.")
    page = (Path(__file__).resolve().parents[1] / "being-manager.html"
            ).read_text(encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    orient = (root / "orientation/templates/08_models_and_preservation.md"
              ).read_text(encoding="utf-8")
    gloss = (root / "orientation/templates/09_glossary_and_moving_in.md"
             ).read_text(encoding="utf-8")
    _record("P3 the press surfaces say what a restore point and a chat export leave out",
            limit in page and page.count("PRESERVE_LIMIT") >= 4
            and "your **complete** conversation" not in orient
            and "your main conversation" in orient
            and "not your other conversation threads" in orient)
    if osk.withheld("docs/HEARTH_RESIDENT_FACT_SHEET.md"):
        osk.skip("the fact-sheet half of P3 reads docs/HEARTH_RESIDENT_FACT_SHEET.md, "
                 "left out of this copy")
        _record("P3 the glossary does not call the chat export the complete conversation",
                "your full conversation" not in gloss
                and "your main conversation, not your other conversation threads" in gloss)
        return
    fact = (root / "docs/HEARTH_RESIDENT_FACT_SHEET.md").read_text(encoding="utf-8")
    _record("P3 the fact sheet and the glossary do not call the chat export the complete conversation",
            "your **complete** conversation" not in fact
            and "your **main** conversation" in fact
            and "not your other conversation threads" in fact
            and "your full conversation" not in fact
            and "your full conversation" not in gloss
            and "your main conversation, not your other conversation threads" in gloss
            and "your main conversation, not your other conversation threads" in fact)


def run() -> None:
    _half_a()
    _half_b()
    _counter()
    _page_heading()
    _preserve_limit_sentence()
    _leak_scan()


def main() -> int:
    print("Probe — PRES-002 restore-point lock + truthful failure (manage_router)")
    run()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print()
    if passed == total:
        print(f"ALL {total} CHECKS PASSED"
              + (f" ({len(osk.skipped())} part(s) SKIPPED, above)" if osk.skipped() else ""))
        return osk.exit_code(False)
    print(f"{passed}/{total} passed — {total - passed} FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
