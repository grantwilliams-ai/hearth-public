#!/usr/bin/env python3
"""Probe — CONC-001 mid-turn guard on the DELETE being route (manage_router).

Hermetic backend unit test (no Letta, no real entity, no /mnt/vault writes, NO
real subprocess): build create_manage_router(...) with a stub client, an
INJECTED get_lock, and an INJECTED lease bundle, driven over a FastAPI
TestClient, with manage_router.subprocess.run STUBBED so the being_lifecycle
delete is never actually launched. Mirrors
probes/probe_conc001_mutation_lock_lease_units.py, but for the destructive
DELETE /api/manage/beings/{name} route, which the brief converts from
turn-lease-blind to guarded.

Locks the contract the change adds (brief §2.5 / §1–§4): the most destructive,
irreversible op in a continuity-first home now refuses with the existing
sanitized 409 when the being is mid-turn — and the conversion is leak-proof and
does not change the typed-confirmation UX.

Delete-specific shape (since the review fix of 2026-10-11): the route takes
the being's turn lease ONCE (holder "being-delete") and holds it from the
final restore point, through the chat-export copy, to the end of the removal.
The being_lifecycle SUBPROCESS would take the SAME lease, so the route hands
its held lease down to it (--lease-fd + pass_fds, AGENTS.md §6) — as it does
to the snapshot writer. Before that fix the route held nothing across the
removal and the lease was let go between the restore point and the CLI; a turn
could finish in that window. Cases L1–L7 pin the one hold.

Cases:
  1. In-process lock busy        -> 409, subprocess NEVER launched, lock never
                                    acquired.
  2. Lease busy (lease_busy True) -> 409, subprocess NEVER launched, lock
                                    acquired+released, turn_lease never entered.
  3. Not busy -> 200 deleted:true; subprocess launched ONCE; the lock AND the
     route's lease are held during the launch and released after.
  4. CLI refuses (rc=2)           -> 422 refused, sanitized detail, subprocess
                                    launched.
  5. CLI timeout                  -> 500 "timed out" (the guard doesn't mask it).
  G. Graceful degrade            -> no get_lock + no lease injected -> still
                                    deletes (200), never a surprise 409.
Plus a leak scan: the stub agent_id never appears in any response body, and the
typed-confirmation gate is unchanged (a wrong phrase still 400s before any guard).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import types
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
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import yaml  # noqa: E402


AGENT_ID = "agent-SECRET-DO-NOT-LEAK-456"
BEING = "anya"

# The exact §6 refusal detail the guard must return (em-dash included) — the
# shared _busy_409 shape, identical to the model/runtime route.
BUSY_DETAIL = (f"cannot apply while {BEING} is active (mid-turn, in a session, "
               "held by Orchestra, or mid Hands turn) — try again in a moment")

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
    """Mimics the asyncio.Lock surface the route uses: .locked() + async context
    manager. A free lock 'acquires' on __aenter__ (no event loop needed)."""

    def __init__(self, locked: bool = False) -> None:
        self._locked = locked
        self.acquire_count = 0
        self.release_count = 0

    def locked(self) -> bool:
        return self._locked

    # Since integration review I1 the guard acquires the lock and hands it to
    # one owned job, which releases it when the job ends (acquire / release,
    # no `async with` in the request coroutine).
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


LEASE_FD = 7777      # a stand-in descriptor number: subprocess.run is faked


class FakeLease:
    """Mirrors the injected lease bundle (lease_busy / turn_lease / LeaseBusy).
    Review fix 2026-10-11 (Grok W2c #1): the delete route takes the lease ONCE,
    as "being-delete", and holds it from the final restore point through the
    chat-export copy to the end of the removal — handing it down to the
    snapshot writer and to the removal CLI. `events` is the order things
    happened in; `turn_tries` records what a turn trying to start found."""

    def __init__(self, busy: bool = False, lease_file: Path | None = None) -> None:
        self._busy = busy
        self.held = False
        self.busy_checks = 0
        self.enter_count = 0          # entries as "being-delete" — exactly 1
        self.exit_count = 0
        self.rp_enter_count = 0       # a separate restore-point hold — must stay 0
        self.events: list[str] = []
        self.turn_tries: list[bool] = []
        self.lease_file = lease_file
        self.LeaseBusy = FakeLeaseBusy

    def lease_busy(self, name: str) -> bool:
        self.busy_checks += 1
        return self._busy

    def a_turn_tries_to_start(self) -> bool:
        """What the Lounge or Telegram would meet right now: True if a turn
        could take the lease (it is free), False if it is refused."""
        could = not self.held
        self.turn_tries.append(could)
        return could

    @contextmanager
    def turn_lease(self, name, holder, *, blocking=False, **kw):
        assert holder in ("being-delete", "wbc-mutation"), holder
        assert blocking is False
        self.held = True
        self.events.append("enter:" + holder)
        if holder == "being-delete":
            self.enter_count += 1
        else:
            self.rp_enter_count += 1
        try:
            yield types.SimpleNamespace(fd=LEASE_FD, path=self.lease_file)
        finally:
            self.held = False
            self.events.append("exit:" + holder)
            if holder == "being-delete":
                self.exit_count += 1


def _af(**agent) -> bytes:
    import json
    a = {"name": BEING, "system": "synthetic system text",
         "messages": [{"role": "system"}]}
    a.update(agent)
    return json.dumps({"agents": [a], "blocks": [], "note": "synthetic export"}
                      ).encode()


AF_BYTES = _af()
# Kimi M6: exports that are JSON, are recorded by the snapshot writer, and
# still do not hold this being's agent.
BAD_AFS = {
    "no agents": b'{"agents": [], "blocks": [], "note": "synthetic export"}',
    "another agent's name": _af(name="someone-else"),
    "no system text": _af(system="  "),
    "no messages": _af(messages=[]),
    "no memory blocks list": b'{"agents": [{"name": "%s", "system": "s", '
                             b'"messages": [{}]}]}' % BEING.encode(),
    "agents not a list": b'{"agents": {"name": "%s"}, "blocks": []}'
                         % BEING.encode(),
}


class _Agents:
    def __init__(self, rp: str = "ok", af: bytes | None = None) -> None:
        self.rp = rp
        self.af = AF_BYTES if af is None else af
        self.exports = 0
        self.retrieves = 0
        self.name_lists = 0

    def list(self, name=None, limit=None):
        # "false-404-named": the id reads gone, but an agent of that name is
        # listed. Asked by name only by the removal's gone-check.
        self.name_lists += 1 if name is not None else 0
        if name is not None and self.rp == "false-404-named":
            return [types.SimpleNamespace(id="agent-synthetic-other", name=name)]
        if name is not None and self.rp == "gone-longer-name-listed":
            # Kimi L15: a list-by-name that also returns a LONGER name.
            return [types.SimpleNamespace(id="agent-synthetic-other",
                                          name=name + "-two")]
        return []

    def retrieve(self, agent_id=None):
        # The removal's gone-check (Grok W2c #4): a second read by id.
        self.retrieves += 1
        if self.rp in ("gone", "gone-500", "false-404-named",
                       "gone-longer-name-listed"):
            raise self._not_found()
        if self.rp == "gone-unreachable":
            raise ConnectionError("synthetic: Letta not reachable " + AGENT_ID)
        return types.SimpleNamespace(id=agent_id, name="x")   # it is there

    @staticmethod
    def _not_found():
        import httpx
        from letta_client import NotFoundError
        return NotFoundError(
            "gone", body=None, response=httpx.Response(
                404, request=httpx.Request("GET", "http://letta.invalid")))

    def export_file(self, agent_id=None):
        # O4-08: the final restore point's export. "gone" = Letta has no such
        # agent any more (a retry of a half-finished removal).
        self.exports += 1
        if self.rp in ("fail", "gone-500"):
            # "gone-500": live 0.16.8 answers 500, not 404, when the agent
            # being exported no longer exists (seen 2026-10-11).
            raise RuntimeError("synthetic export failure " + AGENT_ID)
        if self.rp in ("gone", "false-404", "false-404-named",
                       "gone-unreachable", "gone-longer-name-listed"):
            # every one of these answers "not found" on the export; only
            # "gone" is also gone on the second look.
            raise self._not_found()
        return self.af


class _StubClient:
    def __init__(self, rp: str = "ok", af: bytes | None = None) -> None:
        self.agents = _Agents(rp, af)


# Kimi H1: what a lived-in home holds besides chat exports. The removal
# deletes all of it and the restore point holds none of it.
HOME_FILES = {
    "Memory/journal.md": b"synthetic journal",
    "Memory/library/a-note.md": b"synthetic library note",
    "Memory/days/2026-10-01__run-1.md": b"synthetic daybook",
    "Chamber/work/draft.txt": b"synthetic draft",
    "Chamber/life_log.md": b"synthetic life log",
    "Lattice/letter.md": b"synthetic letter",
    "Images/picture.png": b"\x89PNG synthetic",
    "Images/.queue/job.json": b"{}",
    "Hands/notes.txt": b"synthetic hands note",
    "Steward/Notes.md": b"synthetic steward notes",
    ".runtime/daybook_archive/2026-10-01.md": b"synthetic archived daybook",
}


def _write_being(beings_root: Path, name: str) -> None:
    beings_root.mkdir(parents=True, exist_ok=True)
    (beings_root / f"{name}.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "status": "active",
                        "agent_id": AGENT_ID, "name": name}),
        encoding="utf-8",
    )


class _FakeProc:
    def __init__(self, rc: int, out: str = "", err: str = "") -> None:
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def drive(*, inject_lock=True, inject_lease=True, lock_locked=False,
          lease_busy=False, rc=0, timeout=False, confirm_phrase=None,
          rp="ok", exports=0, copy_fails=False, af=None, home=False,
          bare=False, free=None, short_copy=False, special=0,
          swap_to_link=False, live_run_gate=None, appear_after=False,
          fsync_fails=False, vanish_on_second_walk=False,
          appear_in_empty=False, cli_out=None):
    """Build + drive one DELETE request. Returns (resp, obs, lock, leaseobj).

    `subprocess_called` and the two held-during flags are about the REMOVAL
    (being_lifecycle) only. O4-08 knobs: rp = how the final restore point goes
    ("ok" | "fail" export raises | "gone" Letta has no agent | "unverified" the
    snapshot writer does not verify | "writer-refuses"); exports = how many
    chat-export files the home's Memory holds; copy_fails = the copy raises.
    Kimi H1/M6 knobs: af = the bytes the export returns; home = the home also
    holds a journal, days, a Chamber, a Lattice, Images, Steward notes, a day
    record, and two links; bare = the home holds no file at all; free = bytes
    the backups area reports free; short_copy = a copy comes out short;
    special = how many pipes (special files) the home's Memory also holds;
    swap_to_link = the journal is swapped, after the home was listed and just
    before its copy, for a link to a same-sized file outside the home.
    live_run_gate = the Remove being day/Session gate (None: not injected).
    appear_after = a file is written into the home during the copy, after
    the walk. fsync_fails = a sync of the kept copy raises. vanish_on_second_walk
    = the second check's stat of notes.md raises FileNotFoundError.
    appear_in_empty = a file is written into a file-less home after the first
    walk, before the removal."""
    obs = {"cli_cmd": None, "cli_pass_fds": None, "snapshot_cmd": None,
           "snapshot_pass_fds": None, "lease_file_after": None,
           "subprocess_called": False, "lock_held_during_subprocess": None,
           "lease_held_during_subprocess": None, "snapshot_writer_calls": 0,
            "lease_held_during_snapshot": None, "kept_before_removal": None,
            "fsyncs_before_cli": 0,
           "af_before_removal": None, "backups": [], "kept_texts": []}
    lock = FakeLock(locked=lock_locked)
    leaseobj = FakeLease(busy=lease_busy)
    stub = _StubClient(rp, af)
    box = {}

    def _backups():
        root = box["backups_root"]
        return sorted(str(q.relative_to(root)) for q in root.rglob("*")) \
            if root.exists() else []

    def fake_run(cmd, **kwargs):
        if any("snapshot_create.py" in str(c) for c in cmd):
            # the restore point's own Snapshot v1 writer (not the removal)
            obs["snapshot_writer_calls"] += 1
            obs["lease_held_during_snapshot"] = leaseobj.held
            obs["snapshot_cmd"] = [str(c) for c in cmd]
            obs["snapshot_pass_fds"] = tuple(kwargs.get("pass_fds") or ())
            leaseobj.events.append("snapshot")
            leaseobj.a_turn_tries_to_start()
            if rp == "writer-refuses":
                return _FakeProc(1, err="error: a sanitized writer refusal\n")
            verdict = "incomplete" if rp == "unverified" else "ok"
            return _FakeProc(0, out=f"snapshot_id: snap-final-1\n"
                                    f"verification: {verdict}\naf: present\n")
        # A turn trying to start in the window between the restore point and
        # the removal — the window the review found open.
        leaseobj.a_turn_tries_to_start()
        leaseobj.events.append("removal")
        obs["cli_cmd"] = [str(c) for c in cmd]
        obs["cli_pass_fds"] = tuple(kwargs.get("pass_fds") or ())
        obs["subprocess_called"] = True
        obs["lock_held_during_subprocess"] = lock.locked()
        obs["lease_held_during_subprocess"] = leaseobj.held
        now = _backups()
        obs["af_before_removal"] = [n for n in now if n.endswith(".af")]
        obs["kept_before_removal"] = [n for n in now if n.endswith(".md")]
        root = box["backups_root"]
        obs["kept_files_before_removal"] = {
            n.split("/", 1)[1]: (root / n).read_bytes() for n in now
            if "-home-files-" in n and (root / n).is_file()}
        obs["links_copied"] = sum(1 for q in root.rglob("*") if q.is_symlink())
        if timeout:
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 300))
        if rc == 2:
            return _FakeProc(2, err="error: a sanitized refusal line\n")
        out = cli_out if cli_out is not None else "removed prepared home: anya\n"
        return _FakeProc(rc, out=out)

    def failing_copy(src, dst, **kw):
        raise OSError(28, "synthetic: no space left")

    real_copy2 = shutil.copy2

    def watched_copy(src, dst, **kw):
        leaseobj.events.append("copy")
        leaseobj.a_turn_tries_to_start()
        if swap_to_link and str(src).endswith("journal.md"):
            twin = box["outside"] / "same-size.md"
            twin.write_bytes(b"X" * Path(src).stat().st_size)
            Path(src).unlink()
            Path(src).symlink_to(twin)
        if appear_after and not box.get("appeared"):
            box["appeared"] = True
            late = box["home"] / "Memory" / "appeared-after-walk.md"
            late.parent.mkdir(parents=True, exist_ok=True)
            late.write_text("appeared after the walk", encoding="utf-8")
        out = real_copy2(src, dst, **kw)
        if short_copy and str(src).endswith("journal.md"):
            Path(dst).write_bytes(b"cut")
        return out

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        probes_root = tmp / "probes"
        backups_root = tmp / "backups"
        box["backups_root"] = backups_root
        box["home"] = beings_root / BEING
        box["fsyncs"] = 0
        _write_being(beings_root, BEING)
        memory = beings_root / BEING / "Memory"
        memory.mkdir(parents=True)
        if not bare:
            (memory / "notes.md").write_text("not an export", encoding="utf-8")
        outside = tmp / "outside"
        outside.mkdir()
        box["outside"] = outside
        (outside / "elsewhere.md").write_text("not the being's", encoding="utf-8")
        if home:
            hb = beings_root / BEING
            for rel, text in HOME_FILES.items():
                (hb / rel).parent.mkdir(parents=True, exist_ok=True)
                (hb / rel).write_bytes(text)
            (hb / "Chamber" / "link-to-file.md").symlink_to(outside / "elsewhere.md")
            (hb / "Memory" / "link-to-folder").symlink_to(outside)
        for i in range(special):
            os.mkfifo(memory / f"a-pipe-{i}")
        for i in range(exports):
            (memory / f"{BEING}_Archive_FULL_2026-10-0{i + 1}.md").write_text(
                f"synthetic archive {i}", encoding="utf-8")

        real_fsync = os.fsync

        def counting_fsync(fd):
            box["fsyncs"] = box.get("fsyncs", 0) + 1
            if fsync_fails:
                try:
                    linked = os.readlink(f"/proc/self/fd/{fd}")
                except OSError:
                    linked = ""
                if "-home-files-" in linked:
                    raise OSError("synthetic fsync fail")
            return real_fsync(fd)

        def fake_run_counted(cmd, **kwargs):
            if not any("snapshot_create.py" in str(c) for c in cmd):
                obs["fsyncs_before_cli"] = box.get("fsyncs", 0)
            return fake_run(cmd, **kwargs)

        patches = [
            mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
            mock.patch.object(manage_router.subprocess, "run", fake_run_counted),
            mock.patch.object(manage_router.os, "fsync", counting_fsync),
            # the restore point's after-success courtesy reads the live vault
            mock.patch.object(manage_router.render_orientation,
                              "refresh_continuity", lambda name: None),
        ]
        leaseobj.lease_file = tmp / "leases" / f"{BEING}.lease"
        leaseobj.lease_file.parent.mkdir(parents=True)
        leaseobj.lease_file.write_text("{}", encoding="utf-8")
        patches.append(mock.patch.object(
            manage_router.shutil, "copy2",
            failing_copy if copy_fails else watched_copy))
        if free is not None:
            patches.append(mock.patch.object(
                manage_router.shutil, "disk_usage",
                lambda p: types.SimpleNamespace(total=free, used=0, free=free)))
        if vanish_on_second_walk:
            walks = {"n": 0, "armed": False, "hits": 0}
            real_walk = os.walk
            real_stat = Path.stat

            def arming_walk(top, *a, **kw):
                if str(top) == str(box["home"]):
                    walks["n"] += 1
                    if walks["n"] == 2:
                        walks["armed"] = True
                        walks["hits"] = 0
                yield from real_walk(top, *a, **kw)

            def vanishing_stat(self, *a, **kw):
                if (walks.get("armed") and self.name == "notes.md"
                        and "-home-files-" not in str(self)
                        and str(self).startswith(str(box["home"]))):
                    walks["hits"] += 1
                    # is_symlink and is_file each stat once; the walk's own
                    # stat is the third, and that is the one that must raise.
                    if walks["hits"] >= 3:
                        walks["armed"] = False
                        try:
                            self.unlink()
                        except OSError:
                            pass
                        raise FileNotFoundError(2, "No such file", str(self))
                return real_stat(self, *a, **kw)

            patches.append(mock.patch.object(
                manage_router.os, "walk", arming_walk))
            patches.append(mock.patch.object(
                manage_router.Path, "stat", vanishing_stat))
        if appear_in_empty:
            real_walk = os.walk
            wrote = {"done": False}

            def injecting_walk(top, *a, **kw):
                yield from real_walk(top, *a, **kw)
                if not wrote["done"] and str(top) == str(box["home"]):
                    wrote["done"] = True
                    late = box["home"] / "Memory" / "appeared-in-empty.md"
                    late.parent.mkdir(parents=True, exist_ok=True)
                    late.write_text("appeared after the first walk",
                                    encoding="utf-8")

            patches.append(mock.patch.object(
                manage_router.os, "walk", injecting_walk))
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
                live_run_gate=live_run_gate,
            )
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            c = TestClient(app)
            phrase = confirm_phrase if confirm_phrase is not None else f"REMOVE {BEING}"
            resp = c.request(
                "DELETE", f"/api/manage/beings/{BEING}",
                json={"confirm_name": BEING, "confirm_phrase": phrase})
            obs["backups"] = _backups()
            obs["lease_file_after"] = leaseobj.lease_file.exists()
            obs["kept_texts"] = sorted(
                q.read_text(encoding="utf-8")
                for q in backups_root.rglob("*.md")) if backups_root.exists() else []
            obs["exports_asked"] = stub.agents.exports
            obs["home_exports_left"] = len(list(memory.glob(f"{BEING}_Archive_*.md")))
            obs["home_files_left"] = sum(
                1 for q in (beings_root / BEING).rglob("*")
                if q.is_file() and not q.is_symlink())
            obs["outside_left"] = (outside / "elsewhere.md").is_file()
            obs["appeared_left"] = (
                beings_root / BEING / "Memory" / "appeared-after-walk.md").is_file()
    _LEAK_NEEDLES.append(resp.text)
    return resp, obs, lock, leaseobj


def _is_busy_409(resp) -> bool:
    if resp.status_code != 409:
        return False
    d = resp.json()
    return (d.get("status") == "refused" and d.get("name") == BEING
            and d.get("applied") is False and d.get("detail") == BUSY_DETAIL)


def _afs(obs) -> list:
    return [n for n in obs["backups"] if n.endswith(".af")]


def run_final_restore_point() -> None:
    """O4-08: before anything is removed, a final restore point is taken and
    the home's chat exports are copied beside the restore points; if either
    cannot be done the removal never starts."""
    print("── O4-08 final restore point + chat exports ──")
    stopped = "Not removed: a final restore point could not be taken first"

    # R1. the ordinary removal: the restore point is on disk (and its Snapshot
    #     v1 written, under the lease) BEFORE the removal is launched — and the
    #     removal runs under that SAME hold.
    resp, obs, lock, lease = drive(rc=0)
    d = resp.json() if resp.status_code == 200 else {}
    _record("R1 a final restore point is taken BEFORE the removal is launched",
            resp.status_code == 200 and d.get("deleted") is True
            and d.get("final_restore_point") is True
            and obs["exports_asked"] == 1 and obs["snapshot_writer_calls"] == 1
            and obs["lease_held_during_snapshot"] is True
            and len(obs["af_before_removal"] or []) == 1
            and obs["af_before_removal"][0].startswith(f"{BEING}-restorepoint-")
            and lease.rp_enter_count == 0 and lease.enter_count == 1
            and obs["lease_held_during_subprocess"] is True,
            f"status={resp.status_code} body={resp.text[:200]} obs={obs}")
    _record("R1 the answer says so in plain words, and names the one file kept and where",
            "A final restore point was taken first." in (d.get("message") or "")
            and d.get("files_kept") == 1 and d.get("kept") == {"Memory": 1}
            and (d.get("kept_folder") or "").startswith(f"{BEING}-home-files-")
            and f"in the folder {d.get('kept_folder')} (Memory 1 file)."
            in (d.get("message") or ""),
            repr(d.get("message")))

    # R2. the export fails -> refused in plain words, removal NEVER launched.
    resp, obs, lock, lease = drive(rp="fail")
    d = resp.json() if resp.status_code == 422 else {}
    _record("R2 the restore point cannot be taken -> 422, nothing removed, removal never launched",
            resp.status_code == 422 and d.get("deleted") is False
            and d.get("status") == "refused"
            and (d.get("detail") or "").startswith(stopped)
            and (d.get("detail") or "").endswith("Nothing was removed.")
            and obs["subprocess_called"] is False and _afs(obs) == []
            and lock.locked() is False,
            f"status={resp.status_code} body={resp.text[:240]}")

    # R3. the Snapshot v1 writer refuses / does not verify -> refused the same
    #     way; the fresh export is not left as a counted restore point when
    #     the writer refused it.
    for tag, counted in (("writer-refuses", 0), ("unverified", 1)):
        resp, obs, lock, lease = drive(rp=tag)
        d = resp.json() if resp.status_code == 422 else {}
        _record(f"R3 restore point {tag} -> 422, removal never launched",
                resp.status_code == 422 and d.get("deleted") is False
                and (d.get("detail") or "").startswith(stopped)
                and obs["subprocess_called"] is False
                and len(_afs(obs)) == counted,
                f"status={resp.status_code} body={resp.text[:240]} backups={obs['backups']}")

    # R4. Letta has no such agent any more (a retry of a half-finished
    #     removal): nothing is left to export, so the removal goes on — and
    #     the answer says no restore point could be taken.
    resp, obs, lock, lease = drive(rp="gone", exports=1)
    d = resp.json() if resp.status_code == 200 else {}
    _record("R4 agent already gone -> the removal still runs (no trap), and says why "
            "there is no final restore point; the chat export is still kept",
            resp.status_code == 200 and d.get("deleted") is True
            and d.get("final_restore_point") is False
            and "already gone" in (d.get("message") or "")
            and "every file" not in (d.get("message") or "")
            and obs["subprocess_called"] is True and _afs(obs) == []
            and d.get("files_kept") == 2,
            f"status={resp.status_code} body={resp.text[:240]}")

    # R4b. the same retry when Letta answers 500 (not 404) to the export of
    #      an agent that no longer exists — what live 0.16.8 does. The second
    #      look proves it gone, so the removal goes on; an export that fails
    #      while the agent is still there ("fail") stays refused (R2).
    resp, obs, lock, lease = drive(rp="gone-500", exports=1)
    d = resp.json() if resp.status_code == 200 else {}
    _record("R4b export answers 500 but the agent is verifiably gone -> the removal "
            "still runs and says there is no final restore point",
            resp.status_code == 200 and d.get("deleted") is True
            and d.get("final_restore_point") is False
            and "already gone" in (d.get("message") or "")
            and obs["subprocess_called"] is True and _afs(obs) == [],
            f"status={resp.status_code} body={resp.text[:240]}")

    # R5. the home has chat exports: copied beside the restore points before
    #     the removal is launched — exact copies, only the exports, the
    #     originals untouched (the removal deletes them with the home).
    resp, obs, lock, lease = drive(rc=0, exports=2)
    d = resp.json() if resp.status_code == 200 else {}
    kept = [n for n in obs["backups"] if n.endswith(".md")]
    folders = {n.split("/")[0] for n in kept}
    _record("R5 chat exports are copied into the backups area before the removal",
            resp.status_code == 200 and d.get("files_kept") == 3
            and len(obs["kept_before_removal"] or []) == 3 and len(kept) == 3
            and len(folders) == 1
            and next(iter(folders)).startswith(f"{BEING}-home-files-")
            and obs["kept_texts"] == ["not an export", "synthetic archive 0",
                                      "synthetic archive 1"]
            and obs["home_exports_left"] == 2
            and "(Memory 3 files)." in (d.get("message") or ""),
            f"status={resp.status_code} body={resp.text[:240]} backups={obs['backups']}")

    # R6. the copy fails -> refused, removal never launched, no half-made folder.
    resp, obs, lock, lease = drive(rc=0, exports=2, copy_fails=True)
    d = resp.json() if resp.status_code == 422 else {}
    _record("R6 the files cannot be copied -> 422, nothing removed, no half-made folder",
            resp.status_code == 422 and d.get("deleted") is False
            and "a copy of its files" in (d.get("detail") or "")
            and (d.get("detail") or "").endswith("Nothing was removed.")
            and obs["subprocess_called"] is False
            and not any("-home-files-" in n for n in obs["backups"])
            and obs["home_exports_left"] == 2,
            f"status={resp.status_code} body={resp.text[:240]} backups={obs['backups']}")
    detail = d.get("detail") or ""
    _record("N2 ... and the refusal names the file the copy stopped at (a path "
            "under the home, nothing above it) and the way forward",
            f"the copy stopped at Memory/{BEING}_Archive_FULL_2026-10-01.md "
            "in its home folder. Fix or remove that file, then press Remove "
            "again. Nothing was removed." in detail
            and "/tmp" not in detail and "beings" not in detail,
            f"detail={detail!r}")

    # R7. a busy being is refused before anything is exported.
    resp, obs, lock, lease = drive(lease_busy=True, exports=1)
    _record("R7 busy -> 409 before any export or copy",
            _is_busy_409(resp) and obs["exports_asked"] == 0
            and obs["backups"] == [] and obs["subprocess_called"] is False,
            f"status={resp.status_code} obs={obs}")


    resp, obs, lock, lease = drive(rp="gone-longer-name-listed", exports=1)
    d = resp.json() if resp.status_code == 200 else {}
    _record("F3 (Kimi L15) the agent is gone by id and the list-by-name returns "
            "only a being with a LONGER name: that is another being, so this "
            "one is gone and the removal runs",
            resp.status_code == 200 and d.get("deleted") is True
            and d.get("final_restore_point") is False
            and obs["subprocess_called"] is True,
            f"status={resp.status_code} body={resp.text[:200]}")


def run_live_run_gate() -> None:
    """N1: Remove being is refused while this being's own day or Session is
    live, before the final restore point. A gate that is absent or raises
    refuses nothing."""
    print("── N1: a live day or Session refuses Remove before the restore point ──")
    day = (f"{BEING}'s autonomous day is running. Stop it on the Orchestra "
           "page and wait for it to end, then press Remove again. Nothing "
           "was removed.")
    session = (f"{BEING}'s Session is running. Stop it on the Sessions page "
               "and wait for it to end, then press Remove again. Nothing "
               "was removed.")
    for kind, words in (("day", day), ("session", session)):
        resp, obs, lock, lease = drive(
            rc=0, exports=1, live_run_gate=lambda n, k=kind: k)
        d = resp.json() if resp.status_code == 409 else {}
        _record(f"N1 a live {kind} -> 409, nothing removed, restore point and "
                "CLI never started",
                resp.status_code == 409 and d.get("status") == "refused"
                and d.get("deleted") is False and d.get("detail") == words
                and obs["subprocess_called"] is False
                and obs["exports_asked"] == 0
                and obs["snapshot_writer_calls"] == 0
                and lock.acquire_count == 0,
                f"status={resp.status_code} body={resp.text[:240]} "
                f"exports={obs['exports_asked']}")
    resp, obs, lock, lease = drive(
        rc=0, live_run_gate=lambda n: (_ for _ in ()).throw(RuntimeError("look failed")))
    _record("N1 a gate that raises refuses nothing: the removal still runs",
            resp.status_code == 200 and resp.json().get("deleted") is True
            and obs["subprocess_called"] is True,
            f"status={resp.status_code} body={resp.text[:200]}")
    src = (REPO / "server.py").read_text(encoding="utf-8")
    _record("N1 server hands Remove the day and Session look",
            "live_run_gate=lambda n:" in src
            and "conductor._day_is_live(n)" in src
            and "_runner_running_for(n)" in src)


def run_whole_home_kept() -> None:
    """Kimi H1 (2026-10-11): the removal deletes the whole home, and only
    Memory/<name>_Archive_*.md used to be copied first — the journal, the
    rest of Memory, the days, the Chamber, the Lattice and the Images went
    with no copy anywhere."""
    print("── Kimi H1: every file in the home is kept before the removal ──")
    resp, obs, lock, lease = drive(rc=0, exports=1, home=True)
    d = resp.json() if resp.status_code == 200 else {}
    want = dict(HOME_FILES)
    want["Memory/notes.md"] = b"not an export"
    want[f"Memory/{BEING}_Archive_FULL_2026-10-01.md"] = b"synthetic archive 0"
    got = obs.get("kept_files_before_removal") or {}
    _record("H1a journal, Memory library, days, Chamber, Lattice, Images, Hands, "
            "Steward notes and day records are all on disk in the backups area, "
            "byte for byte and in the same layout, BEFORE the removal is launched",
            resp.status_code == 200 and got == want,
            f"status={resp.status_code} missing={sorted(set(want) - set(got))} "
            f"extra={sorted(set(got) - set(want))}")
    _record("H1b links are left out (neither the link nor what it points to is "
            "copied), what they point to is untouched, and the answer says so",
            obs.get("links_copied") == 0
            and not any("elsewhere" in k or "link-to" in k for k in got)
            and obs["outside_left"] is True
            and "2 links to files elsewhere were not copied" in (d.get("message") or "")
            and "every file" not in (d.get("message") or ""),
            f"links_copied={obs.get('links_copied')} msg={d.get('message')!r}")
    msg = d.get("message") or ""
    _record("H1c the answer says what was kept and where: the folder's name and a "
            "count for each part of the home — and the counts are the true ones",
            d.get("files_kept") == len(want) == sum((d.get("kept") or {}).values())
            and d.get("kept") == {".runtime": 1, "Chamber": 2, "Hands": 1,
                                  "Images": 2, "Lattice": 1, "Memory": 5,
                                  "Steward": 1}
            and f"in the folder {d.get('kept_folder')} (" in msg
            and "Chamber 2 files" in msg and "Memory 5 files" in msg
            and "Lattice 1 file," in msg and "/" not in msg,
            f"kept={d.get('kept')} msg={msg!r}")

    page = (REPO / "being-manager.html").read_text(encoding="utf-8")
    _record("H1g the page's Remove question says what is kept as the route now "
            "keeps it (ordinary files; links are left out)",
            "the ordinary files in its home folder are copied to the" in page
            and "links are left out" in page
            and "every file in its home folder is copied to the" not in page
            and "its chat exports are copied" not in page)

    # No room: asked BEFORE anything is copied; refused in plain words.
    resp, obs, lock, lease = drive(rc=0, exports=1, home=True, free=1024 * 1024)
    d = resp.json() if resp.status_code == 422 else {}
    detail = d.get("detail") or ""
    _record("H1d not enough free space in the backups area -> 422 with the plain "
            "reason and the way forward, nothing copied, removal never launched",
            resp.status_code == 422 and d.get("deleted") is False
            and "not enough free space in the backups area" in detail
            and "1 MB free" in detail and "press Remove again" in detail
            and detail.endswith("Nothing was removed.")
            and "copy" not in lease.events
            and obs["subprocess_called"] is False
            and not any("-home-files-" in n for n in obs["backups"])
            and obs["home_files_left"] == len(want) and lease.held is False,
            f"status={resp.status_code} body={resp.text[:260]} events={lease.events}")

    # A copy that does not match its source: refused, half-made folder gone.
    resp, obs, lock, lease = drive(rc=0, exports=1, home=True, short_copy=True)
    d = resp.json() if resp.status_code == 422 else {}
    _record("H1e a copy that comes out short -> 422, nothing removed, no half-made "
            "folder, the home untouched",
            resp.status_code == 422 and d.get("deleted") is False
            and "a copy of its files" in (d.get("detail") or "")
            and "the copy stopped at Memory/journal.md in its home folder. "
                "Fix or remove that file, then press Remove again."
                in (d.get("detail") or "")
            and obs["subprocess_called"] is False
            and not any("-home-files-" in n for n in obs["backups"])
            and obs["home_files_left"] == len(want),
            f"status={resp.status_code} body={resp.text[:240]}")

    # GLM W2c 5: a file swapped for a link AFTER the home was listed (links
    # are left out at the listing) must not be copied THROUGH the link — the
    # file it points to is not the being's (it could be another being's).
    resp, obs, lock, lease = drive(rc=0, exports=1, home=True, swap_to_link=True)
    d = resp.json() if resp.status_code == 422 else {}
    _record("H1h a file swapped for a link (same size) just before its copy -> 422, "
            "what the link points to is not copied, no half-made folder, the "
            "removal never launched",
            resp.status_code == 422 and d.get("deleted") is False
            and "the copy stopped at Memory/journal.md" in (d.get("detail") or "")
            and obs["subprocess_called"] is False
            and not any("-home-files-" in n for n in obs["backups"])
            and obs["outside_left"] is True,
            f"status={resp.status_code} body={resp.text[:240]} "
            f"backups={obs['backups'][:6]}")

    # Kimi N1: special files (a pipe here) are not copied — and the answer
    # says so, with a true count, instead of "every file" over them.
    for n, words in ((1, "1 special file (not an ordinary file) was not copied."),
                     (2, "2 special files (not ordinary files) were not copied.")):
        resp, obs, lock, lease = drive(rc=0, exports=1, special=n)
        d = resp.json() if resp.status_code == 200 else {}
        _record(f"N1 a home holding {n} special file(s): the removal runs, the "
                "ordinary files are kept, no pipe is copied, and the answer "
                "says how many were left out",
                resp.status_code == 200 and d.get("files_kept") == 2
                and words in (d.get("message") or "")
                and not any("a-pipe" in k for k in
                            (obs.get("kept_files_before_removal") or {})),
                f"status={resp.status_code} msg={d.get('message')!r}")
    resp, obs, lock, lease = drive(rc=0, exports=1)
    _record("N1 ... and a home with none says nothing about special files",
            resp.status_code == 200
            and "special" not in (resp.json().get("message") or ""),
            f"status={resp.status_code}")

    # B2c: a file that appears after the walk is not in the copy. Refuse,
    # keep the copy, leave the new file, do not launch the removal.
    resp, obs, lock, lease = drive(rc=0, exports=1, appear_after=True)
    d = resp.json() if resp.status_code == 422 else {}
    detail = d.get("detail") or ""
    _record("B2c a file that appears after the walk -> 422, removal never "
            "launched, the new file still in the home, the copy kept",
            resp.status_code == 422 and d.get("deleted") is False
            and "its home changed while the copy was being made" in detail
            and "The copy was kept" in detail
            and detail.endswith("Nothing was removed.")
            and obs["subprocess_called"] is False
            and obs["appeared_left"] is True
            and any("-home-files-" in n for n in obs["backups"]),
            f"status={resp.status_code} body={resp.text[:280]} "
            f"backups={obs['backups'][:4]}")

    # B2d: the copy is synced before the removal starts.
    resp, obs, lock, lease = drive(rc=0, exports=1)
    d = resp.json() if resp.status_code == 200 else {}
    _record("B2d the copied files are synced before the removal is launched",
            resp.status_code == 200 and d.get("deleted") is True
            and obs["subprocess_called"] is True
            and obs["fsyncs_before_cli"] >= (d.get("files_kept") or 0) >= 1,
            f"fsyncs_before_cli={obs['fsyncs_before_cli']} "
            f"files_kept={d.get('files_kept')}")

    def _kept_dir(obs) -> str | None:
        return next((n for n in obs["backups"]
                     if "-home-files-" in n and "/" not in n), None)

    # A sync that fails after a complete copy must name that folder, not
    # claim the copy could not be made.
    resp, obs, lock, lease = drive(rc=0, exports=1, fsync_fails=True)
    d = resp.json() if resp.status_code == 422 else {}
    detail = d.get("detail") or ""
    folder = _kept_dir(obs)
    _record("B2e a sync that fails after the copy names the kept folder, "
            "and does not say the copy could not be made",
            resp.status_code == 422 and d.get("deleted") is False
            and folder is not None
            and f"The folder {folder} is kept." in detail
            and "could not be synced to disk" in detail
            and "could not be made" not in detail
            and "Press Remove again." in detail
            and detail.endswith("Nothing was removed.")
            and obs["subprocess_called"] is False
            and obs["home_files_left"] >= 1
            and any(n.endswith("/Memory/notes.md") for n in obs["backups"]),
            f"status={resp.status_code} folder={folder!r} body={resp.text[:320]}")

    # A file that vanishes during the second check (stat raises) is the same
    # lie if the sentence says the copy could not be made.
    resp, obs, lock, lease = drive(rc=0, exports=1, vanish_on_second_walk=True)
    d = resp.json() if resp.status_code == 422 else {}
    detail = d.get("detail") or ""
    folder = _kept_dir(obs)
    _record("B2e a file that vanishes during the second check names the kept "
            "folder, and does not say the copy could not be made",
            resp.status_code == 422 and d.get("deleted") is False
            and folder is not None
            and f"The folder {folder} is kept." in detail
            and "a file vanished while the home was checked again" in detail
            and "could not be made" not in detail
            and "Press Remove again." in detail
            and detail.endswith("Nothing was removed.")
            and obs["subprocess_called"] is False
            and any(n.endswith("/Memory/notes.md") for n in obs["backups"])
            and obs["home_files_left"] == 1,
            f"status={resp.status_code} folder={folder!r} "
            f"home_files_left={obs['home_files_left']} body={resp.text[:320]}")

    # A file that appears in a home that held none is not deleted uncopied,
    # and the answer does not say the home held no files.
    resp, obs, lock, lease = drive(rc=0, bare=True, appear_in_empty=True)
    d = resp.json() if resp.status_code == 422 else {}
    detail = d.get("detail") or ""
    _record("B2f a file that appears in an empty home is not deleted uncopied",
            resp.status_code == 422 and d.get("deleted") is False
            and "its home changed while it was being checked" in detail
            and "Nothing was copied." in detail
            and "The copy was kept" not in detail
            and "held no files" not in detail
            and "could not be made" not in detail
            and "Press Remove again." in detail
            and detail.endswith("Nothing was removed.")
            and obs["subprocess_called"] is False
            and not any("-home-files-" in n for n in obs["backups"])
            and obs["home_files_left"] == 1,
            f"status={resp.status_code} body={resp.text[:320]} "
            f"home_files_left={obs['home_files_left']}")

    # A home with no file at all: nothing to keep, said so, no empty folder.
    resp, obs, lock, lease = drive(rc=0, bare=True)
    d = resp.json() if resp.status_code == 200 else {}
    _record("H1f a home holding no file: the removal runs, no empty folder is "
            "made, and the answer says there was nothing more to keep",
            resp.status_code == 200 and d.get("files_kept") == 0
            and d.get("kept_folder") is None
            and "held no files" in (d.get("message") or "")
            and not any("-home-files-" in n for n in obs["backups"]),
            f"status={resp.status_code} body={resp.text[:240]}")


def run_restore_point_contents() -> None:
    """Kimi M6 (2026-10-11): the final restore point was "verified" as
    written + JSON + recorded. An export that is JSON and holds no usable
    agent passed, and the being was then removed."""
    print("── Kimi M6: the final restore point is read back before the removal ──")
    for what, raw in BAD_AFS.items():
        resp, obs, lock, lease = drive(rc=0, exports=1, af=raw)
        d = resp.json() if resp.status_code == 422 else {}
        detail = d.get("detail") or ""
        _record(f"M6 final restore point with {what} -> 422, nothing removed, "
                "nothing copied, the file kept, the lease let go",
                resp.status_code == 422 and d.get("deleted") is False
                and "reading it back did not show this being's agent" in detail
                and "Press Remove again" in detail
                and detail.endswith("Nothing was removed.")
                and obs["subprocess_called"] is False
                and len(_afs(obs)) == 1
                and not any("-home-files-" in n for n in obs["backups"])
                and lease.held is False and lock.locked() is False,
                f"status={resp.status_code} body={resp.text[:240]}")
    resp, obs, lock, lease = drive(rc=0)
    _record("M6 an export holding this being's agent (name, system text, "
            "messages, blocks list) still goes on to the removal",
            resp.status_code == 200 and obs["subprocess_called"] is True,
            f"status={resp.status_code} body={resp.text[:200]}")


def run_false_404() -> None:
    """Review fix 2026-10-11 (Grok W2c #4): one "not found" on the export
    used to skip the final restore point and still remove the being. The
    removal goes on without a restore point only when the agent is gone on a
    second look by id AND by name; otherwise nothing is removed."""
    print("── a false 'not found' on the export never removes a live agent ──")
    for rp, what in (
            ("false-404", "the agent is still there by id"),
            ("false-404-named", "an agent of that name is still listed"),
            ("gone-unreachable", "the second look could not reach Letta")):
        resp, obs, lock, lease = drive(rp=rp, exports=1)
        d = resp.json() if resp.status_code == 422 else {}
        detail = d.get("detail") or ""
        _record(f"F1 export says not found, but {what} -> 422, nothing removed, "
                "no copy made, the lease let go",
                resp.status_code == 422 and d.get("deleted") is False
                and "could not confirm it is gone" in detail
                and detail.endswith("Nothing was removed.")
                and AGENT_ID not in resp.text
                and obs["subprocess_called"] is False
                and not any("-home-files-" in n for n in obs["backups"])
                and lease.held is False and lock.locked() is False,
                f"rp={rp} status={resp.status_code} body={resp.text[:200]}")
    resp, obs, lock, lease = drive(rp="gone", exports=1)
    d = resp.json() if resp.status_code == 200 else {}
    _record("F2 an agent that is gone by id AND by name on the second look: "
            "the removal still runs and says no restore point could be taken",
            resp.status_code == 200 and d.get("deleted") is True
            and d.get("final_restore_point") is False
            and "already gone" in (d.get("message") or "")
            and obs["subprocess_called"] is True,
            f"status={resp.status_code} body={resp.text[:200]}")


def run_one_hold() -> None:
    """Review fix 2026-10-11 (Grok W2c #1, HIGH): the lease used to be let go
    after the final restore point and taken again by the removal CLI, with the
    chat exports copied in between under no lease — a turn finishing in that
    window left memories in neither the restore point nor a surviving home."""
    print("── one hold: restore point → chat exports → removal ──")
    resp, obs, lock, lease = drive(rc=0, exports=2)
    d = resp.json() if resp.status_code == 200 else {}
    _record("L1 the lease is taken once and let go once, after the removal: "
            "restore point, every copy and the removal all sit inside the one hold",
            resp.status_code == 200 and d.get("deleted") is True
            and lease.events == ["enter:being-delete", "snapshot", "copy", "copy",
                                 "copy", "removal", "exit:being-delete"],
            f"status={resp.status_code} events={lease.events}")
    _record("L2 a turn that tries to start at the restore point, during the copy, "
            "or just before the removal is refused every time (nothing slips in)",
            lease.turn_tries == [False, False, False, False, False],
            f"turn_tries={lease.turn_tries}")
    cli = obs["cli_cmd"] or []
    snap = obs["snapshot_cmd"] or []
    _record("L3 the held lease is handed DOWN to the removal CLI and to the "
            "snapshot writer (--lease-fd + pass_fds), so neither takes it anew",
            "--lease-fd" in cli and cli[cli.index("--lease-fd") + 1] == str(LEASE_FD)
            and obs["cli_pass_fds"] == (LEASE_FD,)
            and "--lease-fd" in snap and snap[snap.index("--lease-fd") + 1] == str(LEASE_FD)
            and obs["snapshot_pass_fds"] == (LEASE_FD,),
            f"cli={cli[2:]} cli_fds={obs['cli_pass_fds']} snap_fds={obs['snapshot_pass_fds']}")
    _record("L4 after a finished removal the route sweeps the lease file it held",
            obs["lease_file_after"] is False, f"exists={obs['lease_file_after']}")

    # A removal that did not happen keeps the lease file (the home still stands).
    resp, obs, lock, lease = drive(rc=2)
    _record("L5 the CLI refuses -> the lease is let go, and its file is kept",
            resp.status_code == 422 and lease.enter_count == 1
            and lease.exit_count == 1 and lease.held is False
            and obs["lease_file_after"] is True,
            f"status={resp.status_code} exists={obs['lease_file_after']}")

    # A refused restore point lets go of the lease without launching anything.
    resp, obs, lock, lease = drive(rp="fail", exports=1)
    _record("L6 the restore point fails -> lease let go, no copy, no removal",
            resp.status_code == 422
            and lease.events == ["enter:being-delete", "exit:being-delete"]
            and obs["subprocess_called"] is False and lock.locked() is False,
            f"status={resp.status_code} events={lease.events}")

    # No lease bundle injected: nothing to hand down (the CLI takes its own).
    resp, obs, lock, lease = drive(inject_lease=False, rc=0)
    _record("L7 no lease bundle -> no --lease-fd is passed (the CLI takes the lease itself)",
            resp.status_code == 200 and "--lease-fd" not in (obs["cli_cmd"] or [])
            and obs["cli_pass_fds"] == (),
            f"status={resp.status_code} cli={(obs['cli_cmd'] or [])[2:]}")


def run_warm_note() -> None:
    """A successful removal whose saved-prompt cleanup was skipped carries
    one fixed sentence. Nothing else from the command's output does."""
    import being_lifecycle
    print("── saved-prompt note on a successful removal ──")
    note = being_lifecycle.WARM_CLEANUP_NOTE
    marker = being_lifecycle.WARM_CLEANUP_INCOMPLETE
    leaked = f"/mnt/vault/services/hearth-state/warm {AGENT_ID} OSError"
    marked = (
        "removed prepared home: anya\n"
        f"  saved prompts left in place: could not tell\n"
        f"{marker}\n"
        f"{leaked}\n"
    )
    resp, _obs, _lock, _lease = drive(rc=0, cli_out=marked)
    d = resp.json() if resp.status_code == 200 else {}
    msg = d.get("message") or ""
    _record("saved-prompt cleanup skipped: the success answer carries the "
            "fixed sentence and nothing from the command output",
            resp.status_code == 200 and d.get("deleted") is True
            and msg.startswith("Being removed.")
            and note in msg and marker not in msg
            and AGENT_ID not in msg and "OSError" not in msg
            and "/mnt/vault" not in msg
            and d.get("status") == "ok",
            f"status={resp.status_code} message={msg!r}")
    resp, _obs, _lock, _lease = drive(rc=0)
    d = resp.json() if resp.status_code == 200 else {}
    msg = d.get("message") or ""
    _record("saved-prompt cleanup not marked: the success answer has no "
            "saved-prompt sentence",
            resp.status_code == 200 and d.get("deleted") is True
            and msg.startswith("Being removed.")
            and note not in msg and marker not in msg,
            f"status={resp.status_code} message={msg!r}")
    near = (
        "removed prepared home: anya\n"
        f"  {marker}\n"
        f" {marker} \n"
        f"{marker} \n"
    )
    resp, _obs, _lock, _lease = drive(rc=0, cli_out=near)
    d = resp.json() if resp.status_code == 200 else {}
    msg = d.get("message") or ""
    _record("saved-prompt cleanup near-match: a padded or indented line does "
            "not add the sentence",
            resp.status_code == 200 and d.get("deleted") is True
            and msg.startswith("Being removed.")
            and note not in msg and marker not in msg,
            f"status={resp.status_code} message={msg!r}")


def run() -> None:
    print("── delete_being ──")

    # 1. in-process lock busy -> 409, subprocess never launched, lock not acquired.
    resp, obs, lock, lease = drive(lock_locked=True)
    _record("1 lock busy -> 409, subprocess never launched",
            _is_busy_409(resp) and obs["subprocess_called"] is False
            and lock.acquire_count == 0 and lease.enter_count == 0,
            f"status={resp.status_code} launched={obs['subprocess_called']} "
            f"acquired={lock.acquire_count}")

    # 2. lease busy -> 409, subprocess never launched; lock acquired+released,
    #    flock never held.
    resp, obs, lock, lease = drive(lease_busy=True)
    _record("2 lease busy -> 409, subprocess never launched",
            _is_busy_409(resp) and obs["subprocess_called"] is False
            and obs["exports_asked"] == 0
            and lock.acquire_count >= 1 and lock.release_count >= 1
            and lock.locked() is False and lease.busy_checks >= 1
            and lease.enter_count == 0,
            f"status={resp.status_code} launched={obs['subprocess_called']} "
            f"lock_rel={lock.release_count} lease_enter={lease.enter_count}")

    # 3. not busy -> 200 deleted; subprocess launched ONCE under the lock AND
    #    under the lease the route holds (handed down to the CLI — see L1–L7).
    resp, obs, lock, lease = drive(rc=0)
    d = resp.json() if resp.status_code == 200 else {}
    _record("3 not busy -> 200; launched under the lock and the route's lease; both released",
            resp.status_code == 200 and d.get("deleted") is True
            and obs["subprocess_called"] is True
            and obs["lock_held_during_subprocess"] is True
            and obs["lease_held_during_subprocess"] is True
            and lease.enter_count == 1 and lease.exit_count == 1
            and lease.held is False
            and lock.locked() is False and lock.release_count >= 1,
            f"status={resp.status_code} lock@sub={obs['lock_held_during_subprocess']} "
            f"flock@sub={obs['lease_held_during_subprocess']} "
            f"lease_enter={lease.enter_count} lock_rel={lock.release_count}")

    # 4. CLI refuses (rc=2) -> 422 refused, sanitized; subprocess launched.
    resp, obs, lock, lease = drive(rc=2)
    d = resp.json() if resp.status_code == 422 else {}
    _record("4 CLI rc=2 -> 422 refused (sanitized), launched",
            resp.status_code == 422 and d.get("status") == "refused"
            and d.get("deleted") is False and bool(d.get("detail"))
            and obs["subprocess_called"] is True
            and lock.locked() is False and lock.release_count >= 1,
            f"status={resp.status_code} detail={d.get('detail')!r} "
            f"lock_rel={lock.release_count}")

    # 5. CLI timeout -> 500 "timed out"; both guards released.
    resp, obs, lock, lease = drive(timeout=True)
    d = resp.json() if resp.status_code == 500 else {}
    _record("5b the timeout answer says the removal may be half done, what was "
            "made before it started, and that pressing Remove again is safe "
            "(Kimi L14)",
            "may have stopped partway" in (d.get("detail") or "")
            and "a final restore point and a copy of its files were made"
            in (d.get("detail") or "")
            and "Pressing Remove again is safe" in (d.get("detail") or ""),
            repr(d.get("detail")))
    _record("5 CLI timeout -> 500 timed out, both released",
            resp.status_code == 500 and d.get("deleted") is False
            and "timed out" in (d.get("detail") or "")
            and lock.locked() is False and lock.release_count >= 1
            and lease.enter_count == 1 and lease.exit_count == 1
            and lease.held is False,
            f"status={resp.status_code} detail={d.get('detail')!r}")

    # G. graceful degrade: no get_lock + no lease injected -> still deletes (200).
    resp, obs, lock, lease = drive(inject_lock=False, inject_lease=False, rc=0)
    d = resp.json() if resp.status_code == 200 else {}
    _record("G no lock/lease injected -> deletes (no surprise 409)",
            resp.status_code == 200 and d.get("deleted") is True
            and obs["subprocess_called"] is True,
            f"status={resp.status_code} deleted={d.get('deleted')}")

    # Confirmation UX unchanged: a wrong phrase still 400s BEFORE any guard/launch.
    resp, obs, lock, lease = drive(confirm_phrase="WRONG", rc=0)
    _record("typed-confirmation unchanged: wrong phrase -> 400, no launch",
            resp.status_code == 400 and obs["subprocess_called"] is False
            and lock.acquire_count == 0,
            f"status={resp.status_code} launched={obs['subprocess_called']}")

    run_live_run_gate()
    run_final_restore_point()
    run_one_hold()
    run_false_404()
    run_whole_home_kept()
    run_restore_point_contents()
    run_warm_note()

    # leak scan.
    leaked = [b for b in _LEAK_NEEDLES if AGENT_ID in b]
    _record("leak scan (no agent_id in any response body)",
            not leaked, f"leaks={len(leaked)}")


def main() -> int:
    print("Probe — CONC-001 mid-turn guard on DELETE being route (manage_router)")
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
