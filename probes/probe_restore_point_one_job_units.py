#!/usr/bin/env python3
"""Restore point is one owned job: export, unique write, snapshot (finding 6).

Hermetic. The snapshot subprocess must still be inside the same lock and lease,
and two requests in the same second must not share a file name. The move-in
caller does not pass a lease descriptor; that path must keep working.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import being_config  # noqa: E402
import manage_router  # noqa: E402
import snapshot_create  # noqa: E402
import turn_lease  # noqa: E402
import yaml  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

BEING = "restore-span"
AGENT = "agent-synthetic-restore"
SYNTHETIC = b'{"synthetic_agentfile": true, "marker": "SPAN-NOT-REAL"}'

_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


class _Completed:
    def __init__(self, returncode, stdout, stderr):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _write_being(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{BEING}.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "status": "active",
        "agent_id": AGENT, "name": BEING}), encoding="utf-8")


def _post(client, backups, beings, probes, snapshots, lock, obs):
    def fake_run(argv, **kw):
        obs.append({
            "argv": [str(a) for a in argv],
            "pass_fds": tuple(kw.get("pass_fds") or ()),
            "lock": lock.locked(),
            "lease": turn_lease.lease_busy(BEING),
        })
        return _Completed(0, "snapshot_id: span-1\nverification: ok\naf: present\n", "")

    class _Agents:
        def export_file(self, agent_id=None):
            return SYNTHETIC

    with mock.patch.object(being_config, "BEINGS_ROOT", beings), \
            mock.patch.object(manage_router.subprocess, "run", fake_run), \
            mock.patch.object(snapshot_create, "LETTA_BACKUPS_ROOT", backups), \
            mock.patch.object(snapshot_create, "PROBES_ROOT", probes), \
            mock.patch.object(snapshot_create, "SNAPSHOTS_ENTITIES_ROOT", snapshots), \
            mock.patch.object(snapshot_create, "BEINGS_ROOT", beings):
        router = manage_router.create_manage_router(
            client=type("C", (), {"agents": _Agents()})(),
            get_lock=lambda aid: lock, lease=turn_lease,
            beings_root=beings, probes_root=probes, backups_root=backups)
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        return TestClient(app).post(f"/api/manage/agents/{BEING}/restore-point/apply")


def test_snapshot_stays_inside_the_lease() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings, probes = tmp / "beings", tmp / "probes"
        backups, snaps = tmp / "backups", tmp / "snapshots"
        _write_being(beings)
        lock = asyncio.Lock()
        obs = []
        leases = tmp / "leases"
        with mock.patch.object(turn_lease, "LEASES_DIR", leases):
            resp = _post(None, backups, beings, probes, snaps, lock, obs)
        body = resp.json() if resp.status_code == 201 else {}
        seen = obs[0] if obs else {}
        argv = seen.get("argv") or []
        fd = None
        if "--lease-fd" in argv:
            fd = int(argv[argv.index("--lease-fd") + 1])
        ok = (resp.status_code == 201 and body.get("status") == "ok"
              and seen.get("lock") is True and seen.get("lease") is True
              and fd is not None and fd in seen.get("pass_fds", ())
              and lock.locked() is False
              and turn_lease.lease_busy(BEING) is False)
        _record("snapshot subprocess runs under the same lock and handed lease",
                ok, f"status={resp.status_code} obs={ {k: seen.get(k) for k in ('lock', 'lease', 'pass_fds')} }")


def test_same_second_names_do_not_collide() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings, probes = tmp / "beings", tmp / "probes"
        backups, snaps = tmp / "backups", tmp / "snapshots"
        _write_being(beings)
        lock = asyncio.Lock()
        class _Clock:
            @staticmethod
            def now(tz=None):
                return datetime(2026, 10, 10, 12, 0, 0, tzinfo=timezone.utc)

        with mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"), \
                mock.patch.object(manage_router, "datetime", _Clock):
            _post(None, backups, beings, probes, snaps, lock, [])
            _post(None, backups, beings, probes, snaps, lock, [])
        names = sorted(p.name for p in backups.glob(f"{BEING}-restorepoint-*.af"))
        _record("two restore points in the same second keep different names",
                len(names) == 2 and len(set(names)) == 2, f"names={names}")


def _world(tmp: Path, name: str):
    beings = tmp / "beings"
    backups = tmp / "backups"
    probes = tmp / "probes"
    snaps = tmp / "snapshots"
    beings.mkdir()
    backups.mkdir()
    (beings / f"{name}.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "status": "active", "name": name}), encoding="utf-8")
    (beings / name / "Memory").mkdir(parents=True)
    (beings / name / "Memory" / "note.md").write_text("synthetic\n", encoding="utf-8")
    af = backups / f"{name}-restorepoint-src.af"
    af.write_bytes(SYNTHETIC)
    return beings, backups, probes, snaps, af


def _run_snapshot(argv, world):
    beings, backups, probes, snaps, _af = world
    out, err = [], []
    import io
    buf_out, buf_err = io.StringIO(), io.StringIO()
    with mock.patch.object(snapshot_create, "BEINGS_ROOT", beings), \
            mock.patch.object(snapshot_create, "PROBES_ROOT", probes), \
            mock.patch.object(snapshot_create, "LETTA_BACKUPS_ROOT", backups), \
            mock.patch.object(snapshot_create, "SNAPSHOTS_ENTITIES_ROOT", snaps), \
            mock.patch.object(snapshot_create, "_AF_ALLOW_ROOTS",
                              (probes.resolve(), backups.resolve())), \
            mock.patch.object(snapshot_create, "_capture_doctor",
                              lambda *a, **k: {"captured": True, "findings": [],
                                               "severity_counts": {}}), \
            mock.patch.object(sys, "argv", ["snapshot_create.py"] + argv), \
            contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        try:
            rc = snapshot_create.main()
        except SystemExit as e:
            rc = e.code
    return rc, buf_out.getvalue(), buf_err.getvalue(), snaps


def test_both_callers() -> None:
    name = "movein-span"
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        world = _world(tmp, name)
        beings, backups, probes, snaps, af = world
        rc, out, err, _snaps = _run_snapshot(
            ["--name", name, "--purpose", "prepared_home", "--reason", "manual",
             "--af-path", str(af)], world)
        written = list(snaps.glob(f"{name}/*/manifest.yaml"))
        _record("move-in caller (no lease descriptor) still writes the snapshot",
                rc == 0 and "verification:  ok" in out and len(written) == 1,
                f"rc={rc} err={err.strip()[:180]!r}")

        events = []
        real = turn_lease.inherited_turn_lease

        @contextlib.contextmanager
        def _recording(being, fd):
            with real(being, fd):
                events.append(("inherited", turn_lease.lease_busy(being)))
                yield

        copied = []
        real_copy = snapshot_create._copy_and_hash

        def _copy(src, dst):
            if dst.name == "manifest.yaml":
                copied.append(turn_lease.lease_busy(name))
            return real_copy(src, dst)

        with mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"), \
                mock.patch.object(turn_lease, "inherited_turn_lease", _recording), \
                mock.patch.object(snapshot_create, "_copy_and_hash", _copy):
            with turn_lease.turn_lease(name, "wbc-mutation", blocking=False) as held:
                rc2, out2, err2, snaps2 = _run_snapshot(
                    ["--name", name, "--purpose", "prepared_home", "--reason", "manual",
                     "--af-path", str(af), "--lease-fd", str(held.fd)], world)
                still = turn_lease.lease_busy(name)
        _record("Well-Being Center caller hands the lease; manifest copy is inside it",
                rc2 == 0 and events == [("inherited", True)] and copied == [True] and still,
                f"rc={rc2} events={events} copied={copied} err={err2.strip()[:180]!r}")


def main() -> int:
    print("Probe — restore point is one owned job")
    test_snapshot_stays_inside_the_lease()
    test_same_second_names_do_not_collide()
    test_both_callers()
    failed = [c for c, ok, _d in _results if not ok]
    print(f"{len(_results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
