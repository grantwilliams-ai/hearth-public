#!/usr/bin/env python3
"""Hermetic units for scripts/ops_router.py GET /backups/status (HR-004).

The audit finding: the Hall's "All clear" could omit preservation-critical
failure signals — the endpoint reported only {local, restic}, and nothing in
the repo surfaced letta-pg-dump (the Layer-B DB dump, the only carrier of
archival passages + profile threads) at all. These units pin the ADDITIVE
`letta_db` block and the fail-open contract around it.

Hermetic: a FastAPI TestClient over create_ops_router() with `_systemctl_show`
monkeypatched to canned unit dicts and every module Path constant pointed into
a tempdir — no live systemctl, no live /mnt/backup, no live dump dir, no
network (cloned idiom: probe_mailbox_router_units.py / test_post_restart_smoke.py).

Run:
    python scripts/test_ops_router_status.py

Cases:
  R1 contract     letta_db block present (RED pre-fix: key absent entirely)
  G1 healthy      timer active + fresh dumps -> configured/exit-ok/newest/count right
  G2 failed run   ExecMainStatus=1 -> last_exit_ok false
  G3 no dumps     empty/missing dump dir -> nulls + dump_count 0, still shaped
  G4 systemctl    reader returns {} (failure) -> "unknown"/nulls, never a raise/500
  G5 redaction    response carries no dump filenames and no paths beyond the
                  module constants (§2.1: times/sizes/counts only)
  P1 pre-existing local + restic blocks keep their exact shape (byte-unchanged keys)
  S1 symlink age  a `*.latest` SYMLINK reports the LINK's own mtime — when the
                  backup published it — not the rsync-preserved mtime of the
                  dated snapshot dir it points at (INSTRUMENTS-01; RED pre-fix:
                  Path.stat() followed the link and reported a 45-day-old
                  "overdue" for a house backed up last night)
  S2 plain path   a REGULAR directory marker still reports its own mtime
  N1-N5 completed only  a `.partial` file or a zero-byte file never wins
                  "newest" and is never counted; a dir of only such files
                  reads as "no dump yet" (OCT 03; RED pre-fix: the newest
                  `letta-*.dump` by mtime won whatever its name or size)
  L1-L6 lock pid  the manual-run lockfile's pid is checked before it is used:
                  an integer past the pid range, a JSON boolean, 0 and a
                  negative number are a stale lock (P3-pid; RED pre-fix: an
                  OverflowError out of GET /backups/local/run-status — a 500 —
                  and `true` read as pid 1, a lock that looked held for good)
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO))

import ops_router  # noqa: E402  (sys.path adjusted above)
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


# Canned `systemctl show` dicts (the reader's documented output shape).
ACTIVE_TIMER = {
    "ActiveState": "active",
    "LastTriggerUSec": "Wed 2026-07-15 01:30:00 EDT",
    "NextElapseUSecRealtime": "Thu 2026-07-16 01:30:00 EDT",
}
CLEAN_SERVICE = {"ActiveState": "inactive", "ExecMainStatus": "0",
                 "ExecMainExitTimestamp": "Wed 2026-07-15 01:31:00 EDT"}
FAILED_SERVICE = {"ActiveState": "failed", "ExecMainStatus": "1",
                  "ExecMainExitTimestamp": "Wed 2026-07-15 01:31:00 EDT"}

# The recorded pre-HR-004 contract for the two pre-existing blocks — pinned so
# the additive letta_db block provably changes NEITHER.
LOCAL_KEYS = {"configured", "service_state", "last_run", "next_run",
              "last_exit_ok", "last_successful_daily", "last_successful_full",
              "destination"}
RESTIC_KEYS = {"configured", "service_state", "last_scheduled_run", "next_run",
               "last_exit_ok", "destination", "snapshot_listing_available",
               "note"}
LETTA_DB_KEYS = {"configured", "service_state", "last_run", "next_run",
                 "last_exit_ok", "newest_dump_at", "newest_dump_bytes",
                 "dump_count"}


def _get_status(units: dict[str, dict], tmp: Path, dump_dir: Path):
    """Point every module constant into the tempdir, fake the systemctl reader,
    and GET /backups/status through a real TestClient. Returns (status, body)."""
    ops_router._systemctl_show = lambda unit: dict(units.get(unit, {}))
    ops_router.LETTA_DUMP_DIR = dump_dir
    ops_router.LOCAL_DAILY_LATEST = tmp / "daily" / "beings.latest"
    ops_router.LOCAL_WEEKLY_LATEST = tmp / "weekly" / "full.latest"
    ops_router.RESTIC_ENV_FILE = tmp / "restic" / "r2-env"
    app = FastAPI()
    app.include_router(ops_router.create_ops_router())  # prefix irrelevant here
    r = TestClient(app).get("/backups/status")
    return r.status_code, (r.json() if r.status_code == 200 else None)


def _d3_concurrent_run_cases() -> None:
    """D3: two near-simultaneous POSTs to /backups/local/run launch ONE backup,
    and a run's reaper never clears a lock that names another run. Fake spawn;
    no process is started and nothing outside the tempdir is written."""
    import asyncio
    import json
    import os
    from unittest import mock

    print("\nD3 — manual local backup: one starter at a time")

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.done = asyncio.Event()

        async def wait(self) -> int:
            await self.done.wait()
            return 0

    async def _scenario(tmp: Path) -> dict:
        lock = tmp / "run.lock"
        spawned: list[_FakeProc] = []
        tasks: list = []
        # Two pids that exist for the whole test, so a lock naming either
        # reads as a run in flight.
        pids = [os.getpid(), os.getppid()]

        async def _fake_spawn(*argv, **kw):
            await asyncio.sleep(0.05)        # the window the second request used
            proc = _FakeProc(pids[len(spawned) % 2])
            spawned.append(proc)
            return proc

        def _keep_task(coro):
            t = asyncio.ensure_future(coro)
            tasks.append(t)
            return t

        router = ops_router.create_ops_router()
        run = next(r.endpoint for r in router.routes
                   if getattr(r, "path", "") == "/backups/local/run")
        out: dict = {}
        with mock.patch.object(ops_router, "LOCAL_RUN_LOCKFILE", lock), \
             mock.patch.object(ops_router, "_systemctl_show", lambda unit: {}), \
             mock.patch.object(asyncio, "create_subprocess_exec", _fake_spawn), \
             mock.patch.object(asyncio, "create_task", _keep_task):
            a, b = await asyncio.wait_for(asyncio.gather(
                run(ops_router.LocalRunRequest(mode="daily")),
                run(ops_router.LocalRunRequest(mode="daily"))), timeout=10)
            out["codes"] = sorted([a.status_code, b.status_code])
            out["spawned"] = len(spawned)
            out["lock_is_the_run"] = (
                lock.exists()
                and json.loads(lock.read_text()).get("pid") == pids[0])

            # The reaper: a lock that names ANOTHER pid is left alone …
            lock.write_text(json.dumps({"pid": pids[1], "started_at": "x",
                                        "mode": "daily"}), encoding="utf-8")
            for proc in spawned:
                proc.done.set()
            await asyncio.wait_for(asyncio.gather(*tasks[:1]), timeout=10)
            out["foreign_lock_kept"] = (
                lock.exists()
                and json.loads(lock.read_text()).get("pid") == pids[1])
            out["result_recorded"] = bool(
                (ops_router._local_run_state.get("last_result") or {}).get("exit_ok"))
            # … and its own lock is cleared.
            own = _FakeProc(pids[0])
            lock.write_text(json.dumps({"pid": pids[0], "started_at": "x",
                                        "mode": "daily"}), encoding="utf-8")
            own.done.set()
            await asyncio.wait_for(
                ops_router._await_local_run(own, "x", "daily"), timeout=10)
            out["own_lock_cleared"] = not lock.exists()
            for t in tasks:
                t.cancel()
        return out

    saved_result = ops_router._local_run_state.get("last_result")
    try:
        with tempfile.TemporaryDirectory(prefix="hearth-ops-d3-") as td:
            got = asyncio.run(_scenario(Path(td)))
    finally:
        ops_router._local_run_state["last_result"] = saved_result
    check("D3a two requests at once: one backup is launched",
          got["spawned"] == 1, f"launched={got['spawned']}")
    check("D3b one is answered 'started' (202), the other 'already running' (409)",
          got["codes"] == [202, 409], f"codes={got['codes']}")
    check("D3c the lock names the one run that was launched",
          got["lock_is_the_run"], "")
    check("D3d a finished run leaves a lock that names another run in place",
          got["foreign_lock_kept"] and got["result_recorded"], f"{got}")
    check("D3e a finished run clears its own lock", got["own_lock_cleared"], "")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="hearth-ops-status-") as td:
        tmp = Path(td)

        # A dump-dir fixture: two dumps (metadata-only reads), newest is 2048 B.
        dumps = tmp / "db"
        dumps.mkdir()
        older = dumps / "letta-20260710T013000.dump"
        newest = dumps / "letta-20260715T013000.dump"
        older.write_bytes(b"x" * 512)
        newest.write_bytes(b"y" * 2048)
        import os
        os.utime(older, (1_700_000_000, 1_700_000_000))
        os.utime(newest, (1_700_500_000, 1_700_500_000))

        all_units = {
            ops_router.VAULT_BACKUP_TIMER: ACTIVE_TIMER,
            ops_router.VAULT_BACKUP_SERVICE: CLEAN_SERVICE,
            ops_router.RESTIC_BACKUP_TIMER: ACTIVE_TIMER,
            ops_router.RESTIC_BACKUP_SERVICE: CLEAN_SERVICE,
            "letta-pg-dump.timer": ACTIVE_TIMER,
            "letta-pg-dump.service": CLEAN_SERVICE,
        }

        # ── R1 contract: the letta_db block exists at all (RED pre-fix) ──────
        status, body = _get_status(all_units, tmp, dumps)
        check("R1 endpoint answers 200", status == 200)
        body = body or {}
        check("R1 letta_db block present (HR-004 contract)", "letta_db" in body,
              f"keys: {sorted(body.keys())}")
        ld = body.get("letta_db") or {}
        check("R1 letta_db carries the full contract key set",
              set(ld.keys()) == LETTA_DB_KEYS, f"got: {sorted(ld.keys())}")

        # ── G1 healthy: timer active + fresh dumps ────────────────────────────
        check("G1 configured true (timer active)", ld.get("configured") is True)
        check("G1 last_exit_ok true (ExecMainStatus=0)", ld.get("last_exit_ok") is True)
        check("G1 last_run parsed to ISO", isinstance(ld.get("last_run"), str)
              and ld.get("last_run", "").startswith("2026-07-15"))
        check("G1 next_run parsed to ISO", isinstance(ld.get("next_run"), str)
              and ld.get("next_run", "").startswith("2026-07-16"))
        check("G1 newest_dump_at set (newest file's mtime)",
              isinstance(ld.get("newest_dump_at"), str))
        check("G1 newest_dump_bytes = the newest dump's size",
              ld.get("newest_dump_bytes") == 2048, f"got: {ld.get('newest_dump_bytes')}")
        check("G1 dump_count counts every completed letta-*.dump", ld.get("dump_count") == 2)

        # ── G2 failed run: ExecMainStatus=1 -> last_exit_ok false ────────────
        failed_units = dict(all_units)
        failed_units["letta-pg-dump.service"] = FAILED_SERVICE
        status, body = _get_status(failed_units, tmp, dumps)
        ld2 = (body or {}).get("letta_db") or {}
        check("G2 failed service -> last_exit_ok false", ld2.get("last_exit_ok") is False)
        check("G2 dumps still counted alongside the failure", ld2.get("dump_count") == 2)

        # ── G3 empty/missing dump dir -> nulls/0, still shaped ───────────────
        status, body = _get_status(all_units, tmp, tmp / "does-not-exist")
        ld3 = (body or {}).get("letta_db") or {}
        check("G3 missing dump dir -> still 200", status == 200)
        check("G3 missing dump dir -> newest_dump_at null", ld3.get("newest_dump_at") is None)
        check("G3 missing dump dir -> newest_dump_bytes null",
              ld3.get("newest_dump_bytes") is None)
        check("G3 missing dump dir -> dump_count 0", ld3.get("dump_count") == 0)
        check("G3 block still fully shaped", set(ld3.keys()) == LETTA_DB_KEYS)
        empty = tmp / "empty-db"
        empty.mkdir()
        status, body = _get_status(all_units, tmp, empty)
        ld3b = (body or {}).get("letta_db") or {}
        check("G3 empty dump dir -> nulls + 0, still shaped",
              ld3b.get("newest_dump_at") is None and ld3b.get("dump_count") == 0
              and set(ld3b.keys()) == LETTA_DB_KEYS)

        # ── G4 systemctl failure ({} from the reader) -> unknowns, no raise ──
        status, body = _get_status({}, tmp, dumps)
        check("G4 total systemctl failure -> still 200 (never a 500)", status == 200)
        ld4 = (body or {}).get("letta_db") or {}
        check("G4 service_state 'unknown'", ld4.get("service_state") == "unknown")
        check("G4 last_exit_ok null", ld4.get("last_exit_ok") is None)
        check("G4 last_run/next_run null",
              ld4.get("last_run") is None and ld4.get("next_run") is None)
        check("G4 configured false (no active timer visible)",
              ld4.get("configured") is False)

        # ── G5 redaction: no filenames/paths beyond module constants ─────────
        status, body = _get_status(all_units, tmp, dumps)
        raw = json.dumps(body or {})
        check("G5 no dump filename crosses the wire",
              "letta-20260715T013000.dump" not in raw and ".dump" not in raw)
        check("G5 no tempdir path crosses the wire", str(tmp) not in raw)
        allowed_paths = {ops_router.LOCAL_BACKUP_DESTINATION}
        stray = [tok for tok in raw.split('"')
                 if tok.startswith("/") and tok not in allowed_paths]
        check("G5 no path beyond the module-constant destinations", not stray,
              f"stray: {stray}")

        # ── P1 pre-existing blocks byte-unchanged in shape ────────────────────
        local = (body or {}).get("local") or {}
        restic = (body or {}).get("restic") or {}
        check("P1 local block keys unchanged", set(local.keys()) == LOCAL_KEYS,
              f"got: {sorted(local.keys())}")
        check("P1 restic block keys unchanged", set(restic.keys()) == RESTIC_KEYS,
              f"got: {sorted(restic.keys())}")
        check("P1 local destination is the module constant",
              local.get("destination") == ops_router.LOCAL_BACKUP_DESTINATION)
        check("P1 restic destination + note are the module constants",
              restic.get("destination") == ops_router.RESTIC_DESTINATION
              and restic.get("note") == ops_router.RESTIC_NOTE)
        check("P1 response is exactly {local, restic, letta_db}",
              set((body or {}).keys()) == {"local", "restic", "letta_db"},
              f"got: {sorted((body or {}).keys())}")

        # ── S1/S2 marker age: the link's own mtime, not the target's ─────────
        # backup-vault.sh rewrites beings.latest with `ln -snf` ONLY on a
        # successful run, so the SYMLINK's mtime is the run time. The dated
        # snapshot dir it points at carries the rsync-preserved mtime of the
        # SOURCE beings tree, which can be months old on a house backed up
        # last night (INSTRUMENTS-01).
        def _iso(epoch: float) -> str:
            return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone().isoformat()

        TARGET_EPOCH = 1_600_000_000   # the stale source-tree mtime
        LINK_EPOCH = 1_760_000_000     # when the backup actually published
        snap = tmp / "daily" / "beings.2026-01-01"
        snap.mkdir(parents=True)
        os.utime(snap, (TARGET_EPOCH, TARGET_EPOCH))
        (tmp / "daily" / "beings.latest").symlink_to(snap)
        os.utime(tmp / "daily" / "beings.latest", (LINK_EPOCH, LINK_EPOCH),
                 follow_symlinks=False)
        # The weekly marker as a PLAIN directory — the non-symlink path must
        # keep reporting its own mtime.
        weekly = tmp / "weekly" / "full.latest"
        weekly.mkdir(parents=True)
        os.utime(weekly, (TARGET_EPOCH, TARGET_EPOCH))

        status, body = _get_status(all_units, tmp, dumps)
        loc = (body or {}).get("local") or {}
        check("S1 symlink marker reports the LINK's mtime (publish time)",
              loc.get("last_successful_daily") == _iso(LINK_EPOCH),
              f"got: {loc.get('last_successful_daily')} — want {_iso(LINK_EPOCH)}")
        check("S1 symlink marker does NOT report the stale target's mtime",
              loc.get("last_successful_daily") != _iso(TARGET_EPOCH))
        check("S2 regular-directory marker still reports its own mtime",
              loc.get("last_successful_full") == _iso(TARGET_EPOCH),
              f"got: {loc.get('last_successful_full')}")

        # ── N1–N5 only a COMPLETED dump is freshness evidence (OCT 03) ───────
        # The dump job now writes into a hidden `.letta-<stamp>.partial.<rnd>`
        # temp and renames it to `letta-<stamp>.dump` only after its integrity
        # check; the job before 2026-10-03 wrote the final name directly, so a
        # run killed mid-write left a zero-byte (or partial) final-named file.
        # Neither may become "newest" or be counted: on the night a dump fails
        # the strip must show the age of the last GOOD dump, not the failure's.
        GOOD_OLD_EPOCH, GOOD_NEW_EPOCH = 1_752_456_600, 1_752_543_000
        BAD_EPOCH = 1_752_629_400              # every bad shape is NEWER

        def _hygiene_dir(name: str, bad: dict[str, bytes], with_good: bool = True) -> Path:
            d = tmp / name
            d.mkdir()
            if with_good:
                for fname, data, epoch in (
                        ("letta-20260714T013000Z.dump", b"o" * 700, GOOD_OLD_EPOCH),
                        ("letta-20260715T013000Z.dump", b"n" * 900, GOOD_NEW_EPOCH)):
                    (d / fname).write_bytes(data)
                    os.utime(d / fname, (epoch, epoch))
            for fname, data in bad.items():
                (d / fname).write_bytes(data)
                os.utime(d / fname, (BAD_EPOCH, BAD_EPOCH))
            return d

        shapes = [
            ("N1", "a .partial file that matches the dump pattern",
             {"letta-20260716T013000Z.partial.dump": b"p" * 5000}),
            ("N2", "a zero-byte final-named file (the old job killed mid-write)",
             {"letta-20260717T013000Z.dump": b""}),
            ("N3", "the dump job's own hidden in-progress temp",
             {".letta-20260718T013000Z.partial.Ab12Cd": b"t" * 6000}),
        ]
        for tag, label, bad in shapes:
            d = _hygiene_dir(f"db-{tag}", bad)
            status, body = _get_status(all_units, tmp, d)
            ldn = (body or {}).get("letta_db") or {}
            check(f"{tag} {label} never wins 'newest'",
                  ldn.get("newest_dump_bytes") == 900
                  and ldn.get("newest_dump_at") == _iso(GOOD_NEW_EPOCH),
                  f"got bytes={ldn.get('newest_dump_bytes')} at={ldn.get('newest_dump_at')}")
            check(f"{tag} {label} is not counted as a dump",
                  ldn.get("dump_count") == 2, f"got: {ldn.get('dump_count')}")

        d = _hygiene_dir("db-N4", {
            "letta-20260716T013000Z.partial.dump": b"p" * 5000,
            "letta-20260717T013000Z.dump": b"",
            ".letta-20260718T013000Z.partial.Ab12Cd": b"t" * 6000,
        }, with_good=False)
        status, body = _get_status(all_units, tmp, d)
        ldn = (body or {}).get("letta_db") or {}
        check("N4 a dir holding only partial/zero-byte files reads as 'no dump yet'",
              status == 200 and ldn.get("newest_dump_at") is None
              and ldn.get("newest_dump_bytes") is None and ldn.get("dump_count") == 0,
              f"got at={ldn.get('newest_dump_at')} bytes={ldn.get('newest_dump_bytes')} "
              f"count={ldn.get('dump_count')}")
        raw = json.dumps(body or {})
        check("N5 no partial or dump filename crosses the wire",
              ".partial" not in raw and ".dump" not in raw)

        # ── L1–L6 the manual-run lockfile's pid is checked, not trusted ──────
        # (P3-pid, the closure audit of 2026-10-09). The lock is a small JSON
        # file on the backup drive; _local_run_active read its pid and handed
        # any integer to os.kill(pid, 0). An integer past the platform's pid
        # range makes os.kill raise OverflowError — not an OSError — before any
        # syscall, so the run-status route answered 500 and a manual backup
        # could not be started; a JSON true is an int in Python and read as
        # pid 1, which always exists, so the lock looked held for good; 0 and
        # a negative number address a process GROUP or every process, and the
        # null signal succeeds there too. The Conductor's own liveness check
        # got this rule on 2026-10-08 (conductor._pid_alive); this is the same
        # rule for this router's own lock.
        #
        # Hermetic: the lock and the backup log are tempdir paths, and the
        # router's os.kill is a spy answering as the kernel would — nothing is
        # signalled, not even with the null signal.
        LIVE_PID, DEAD_PID = 424242, 535353
        kills: list = []

        def _spy_kill(pid, sig):
            kills.append((pid, sig))
            if not -2 ** 31 <= pid < 2 ** 31:
                raise OverflowError("signed integer is greater than maximum")
            if pid == LIVE_PID or pid in (0, -1):
                return None            # 0 / -1: a group / every process — "exists"
            if pid == 1:
                raise PermissionError(1, "Operation not permitted")
            raise ProcessLookupError(3, "No such process")

        class _OsProxy:
            """ops_router's `os`, with kill replaced; the rest is the real one."""

            def __getattr__(self, name):
                return _spy_kill if name == "kill" else getattr(os, name)

        lock = tmp / "local-backup.lock"
        saved = {k: getattr(ops_router, k) for k in (
            "os", "LOCAL_RUN_LOCKFILE", "BACKUP_LOG")}
        ops_router.os = _OsProxy()
        ops_router.LOCAL_RUN_LOCKFILE = lock
        ops_router.BACKUP_LOG = tmp / "no-backup.log"       # absent: summary []
        try:
            def _active(pid_json: str):
                """(_local_run_active(), pids that reached os.kill) for a lock
                whose pid is the JSON text `pid_json`; an exception's TYPE
                name stands in for the answer."""
                lock.write_text('{"pid": %s, "started_at": "2026-10-09T00:00:00+00:00",'
                                ' "mode": "daily"}' % pid_json, encoding="utf-8")
                kills.clear()
                try:
                    got = ops_router._local_run_active()
                except Exception as e:  # noqa: BLE001 — the regression raised here
                    got = f"raised {type(e).__name__}"
                return got, [p for p, _ in kills]

            got, reached = _active("1" + "0" * 30)
            check("L1 a lock pid past the platform's range is a stale lock — not "
                  "running, and nothing is raised (os.kill refuses to convert "
                  "it, before any syscall)",
                  got is False, f"got={got} offered_to_kill={len(reached)}")

            malformed = {}
            for label, pid_json in (("true", "true"), ("false", "false"),
                                    ("0", "0"), ("-1", "-1"), ("-424242", "-424242"),
                                    ("12.5", "12.5"), ('"424242"', '"424242"'),
                                    ("null", "null"), ("[424242]", "[424242]")):
                malformed[label] = _active(pid_json)
            wrong = {k: v for k, v in malformed.items() if v != (False, [])}
            check("L2 a JSON true/false, 0, a negative number, a float, a string, "
                  "null or a list as the lock pid is a stale lock, and none "
                  "reaches os.kill (true is not pid 1; 0 and -1 are not a "
                  "process)",
                  not wrong, f"wrong={wrong}")

            got, reached = _active(str(LIVE_PID))
            check("L3 a lock naming a live process still reads running (signal 0 "
                  "only)",
                  got is True and kills == [(LIVE_PID, 0)], f"got={got} kills={kills}")
            got, reached = _active(str(DEAD_PID))
            check("L4 a lock naming a process that has ended reads not running",
                  got is False and kills == [(DEAD_PID, 0)], f"got={got} kills={kills}")
            got, reached = _active("1")
            check("L5 a process owned by another user still reads running "
                  "(the lock is believed; a real pid 1 is not a boolean)",
                  got is True and kills == [(1, 0)], f"got={got} kills={kills}")

            # The Steward's surface: the manual-run status never 500s on a bad lock.
            app = FastAPI()
            app.include_router(ops_router.create_ops_router())
            lock.write_text('{"pid": 1%s}' % ("0" * 30), encoding="utf-8")
            kills.clear()
            r = TestClient(app, raise_server_exceptions=False).get(
                "/backups/local/run-status")
            try:
                rbody = r.json()
            except ValueError:
                rbody = {}
            check("L6 GET /backups/local/run-status with an oversized lock pid "
                  "answers 200, running false (it was a 500)",
                  r.status_code == 200 and rbody.get("running") is False
                  and rbody.get("log_summary") == [],
                  f"status={r.status_code} body={rbody}")
        finally:
            for k, v in saved.items():
                setattr(ops_router, k, v)

    _d3_concurrent_run_cases()

    print()
    if _fails:
        print(f"FAIL — {_fails} check(s) failed")
        return 1
    print("PASS — all ops_router /backups/status units green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
