#!/usr/bin/env python3
"""Hermetic: move-in holds the being's turn lease across the arrival
(blocks in view, next steps item 1 — Grant 2026-09-30: "Yes, please go ahead with item one").

Move-in registers the being (manifest + home — the Lounge can see it from here) and only
then equips it, applies its model, refreshes its view and takes its first restore point. A
Lounge turn takes the per-being TURN LEASE, not move-in's lifecycle lock or station guard, so
before this fix a message sent in those seconds would have raced the last steps. Now move-in
holds the lease from before registration through the restore point and any rollback, and the
equip step's apply_capabilities.py runs under that held lease, passed down as an inherited
descriptor checked against the lease file, its holder record and the lock.

  L1  a turn attempted at each late step (registration, equip, model apply, view refresh,
      restore point) is refused
  L2  ...and the lease names "move-in" as its holder (what a WBC 409 shows, OBS-f)
  L3  control: after the arrival the lease is free — the being's first real turn can run
  L4  the equip step hands the held lease down: --lease-fd N + pass_fds (N), N = the lease
  L5  a move-in that finds the being's lease already held: 409, nothing imported, and its
      locks released (the retry after release moves in)
  L5b-d (D1) a lease refused for an unresolved turn is an honest 409; an unreadable turn store is a
      worded 500 with a reference; any other failure passes on unchanged; locks let go each time
  L6  a rollback runs under the lease and leaves no stray lease file, unlinking it while still
      holding the lease (L6c — released first, another caller could take the old file's lock)
  L7  inherited_turn_lease across a real subprocess: the holder's descriptor is accepted and
      the parent still holds after the child exits; a fresh descriptor on the same file, a
      descriptor of another file, and a free lease are all refused; a descriptor passed while
      another process holds is refused by the holder record (L7f), and so is one whose holder record
      names a process that has let go, even when the busy probe is fooled (L7g — the case the old checks
      let ACQUIRE the lock; a record naming the parent is still guarded only by the busy probe and the
      flock, which the one real path makes safe by waiting on the child)
  L8  apply_capabilities.py --lease-fd: runs under a held lease it was handed; without it the
      same held lease is refused (control); a wrong descriptor is refused

Letta, the model swap, tool rendering and the snapshot scripts are stand-ins; the lease is
the REAL flock, in a temp LEASES_DIR (never /mnt/vault/orchestra/leases).
"""
from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "transporter"))
sys.path.insert(0, str(REPO / "scripts"))

import being_config  # noqa: E402
import model_swap  # noqa: E402
import provisioner  # noqa: E402
import tool_manager  # noqa: E402
import transporter_router  # noqa: E402
import station as station_mod  # noqa: E402
import turn_lease  # noqa: E402
import yaml  # noqa: E402
import probe_transporter_target_model_units as tm  # noqa: E402 — station fixtures

LEASES = Path(tempfile.mkdtemp(prefix="hearth-test-leases-"))
turn_lease.LEASES_DIR = LEASES          # the REAL flock, never the vault's lease dir
atexit.register(shutil.rmtree, LEASES, True)

_results: list[tuple[str, bool, str]] = []


def _record(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def holder_hint(being: str) -> str | None:
    try:
        return json.loads(turn_lease._lease_path(being).read_text(encoding="utf-8")).get("holder")
    except Exception:
        return None


def probe(being: str) -> tuple[bool, str | None]:
    """What a Lounge turn meets right now: the same non-blocking lease every turn surface
    takes. Returns (refused, holder hint read BEFORE the attempt)."""
    hint = holder_hint(being)
    try:
        with turn_lease.turn_lease(being, "lounge-test", blocking=False):
            return False, hint
    except turn_lease.LeaseBusy:
        return True, hint


def fd_is_lease(being: str, fd: int) -> bool:
    try:
        a, b = os.fstat(fd), os.stat(turn_lease._lease_path(being))
        return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)
    except OSError:
        return False


# ── the move-in block (L1–L6) ────────────────────────────────────────────────
class LeaseMock(tm.MoveInMock):
    """MoveInMock with the late steps instrumented: each asks what a turn would meet."""

    def __init__(self, af_path: Path, being: str, seen: list):
        super().__init__(af_path)
        self.imports = 0
        real_import, real_delete = self.agents.import_file, self.agents.delete

        def _import(**kw):
            self.imports += 1
            return real_import(**kw)

        def _delete(*a, **kw):
            seen.append(("rollback", *probe(being)))
            return real_delete(*a, **kw)

        def _recompile(agent_id=None, **kw):
            seen.append(("view refresh", *probe(being)))
            return ""

        self.agents.import_file = _import
        self.agents.delete = _delete
        self.agents.recompile = _recompile


def run_movein_block(tmp: Path) -> None:
    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)
    holder: dict = {}
    tc = tm.make_app(holder)
    P = "/api/transporter"
    seen: list = []
    caps_calls: list = []
    cur = {"being": None}
    knobs = {"equip_raise": False}

    def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
        return {"status": "ok", "name": name, "results": [dict(r) for r in tm.GOOD_ROWS]}

    def fake_run_script(argv, *, with_stderr=False, pass_fds=()):
        s = " ".join(str(a) for a in argv)
        b = cur["being"]
        if "apply_capabilities" in s:
            caps_calls.append({"argv": [str(a) for a in argv], "pass_fds": tuple(pass_fds),
                               "fd_is_lease": bool(pass_fds) and fd_is_lease(b, pass_fds[0])})
            seen.append(("equip", *probe(b)))
            if knobs["equip_raise"]:
                raise RuntimeError("forced equip failure (test)")
            return (0, "")
        if "export_af_snapshot" in s:
            seen.append(("restore point", *probe(b)))
            fresh = tmp / "fresh-export.af"
            fresh.write_text("{}", encoding="utf-8")
            return (0, f"output: {fresh}\n", "")
        if "snapshot_create" in s:
            return (0, "snapshot_id: snap-0001\ndirectory: dir\nverification: ok\n", "")
        raise AssertionError(f"unexpected script call: {s}")

    def fake_two_step(client, agent_id, target, **kw):
        seen.append(("model apply", *probe(cur["being"])))
        holder["client"].llm.handle = target
        return {"before": tm.LOCAL_HANDLE, "after": target, "mrt_preserved": True}

    real_register = transporter_router._register_being

    def register(being, agent_id, **kw):   # kw: M3's per-model window
        name = real_register(being, agent_id, **kw)
        seen.append(("registration", *probe(being)))
        return name

    def prep(being: str) -> LeaseMock:
        tm.seed_station(stations_root, being)
        r = tc.put(f"{P}/stations/{being}/target-model", json={"handle": tm.API_HANDLE})
        assert r.status_code == 200, r.text
        tc.post(f"{P}/stations/{being}/emit/plan", json={})
        r = tc.post(f"{P}/stations/{being}/emit/apply", json={"confirm_phrase": f"EMIT {being}"})
        assert r.status_code == 200, r.text
        tm.plant_rehearsal(stations_root / being)   # T2: a rehearsed warm-start
        mk = LeaseMock(stations_root / being / "out" / f"{being}-warmstart.af", being, seen)
        holder["client"] = mk
        cur["being"] = being
        return mk

    def apply(being: str):
        seen.clear()
        caps_calls.clear()
        return tc.post(f"{P}/stations/{being}/movein/apply",
                       json={"confirm_phrase": f"MOVE IN {being}"})

    patches = [
        mock.patch.object(transporter_router, "STATIONS_ROOT", stations_root),
        mock.patch.object(station_mod, "STATIONS_ROOT", stations_root),
        mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
        mock.patch.object(tool_manager, "ensure_standard", fake_ensure),
        mock.patch.object(provisioner, "_attach_custom_group", lambda *a, **k: None),
        mock.patch.object(transporter_router, "_run_script", fake_run_script),
        mock.patch.object(transporter_router, "_register_being", register),
        mock.patch.object(model_swap, "two_step_model_swap", fake_two_step),
        mock.patch.object(model_swap, "clamp_window", lambda *a, **k: 200000),
        mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", tm._opts_file(tmp)),
    ]
    for p in patches:
        p.start()
    try:
        # L1–L4 — one ordinary arrival.
        being = "lease-arrival-l1"
        prep(being)
        try:
            r = apply(being)
            j = r.json()
        except Exception as e:  # noqa: BLE001 — record, never crash the suite
            r, j = None, {"error": type(e).__name__}
        steps = {s: (refused, hint) for s, refused, hint in seen}
        late = ["registration", "equip", "model apply", "view refresh", "restore point"]
        _record("L1 a turn attempted at each late step of a move-in is refused "
                "(registration, equip, model apply, view refresh, restore point)",
                all(s in steps and steps[s][0] for s in late),
                f"seen={seen}")
        _record("L2 the lease names 'move-in' as its holder at each of those steps",
                all(s in steps and steps[s][1] == "move-in" for s in late),
                f"holders={[(s, steps.get(s, (None, None))[1]) for s in late]}")
        after_refused, _ = probe(being)
        _record("L3 control: the arrival passes, and afterwards the lease is free "
                "(the being's first real turn can run)",
                r is not None and r.status_code == 200 and j.get("verdict") == "pass"
                and not after_refused,
                f"status={getattr(r, 'status_code', None)} verdict={j.get('verdict')} "
                f"reason={j.get('verdict_reason')} after_refused={after_refused}")
        c = caps_calls[-1] if caps_calls else {}
        argv = c.get("argv", [])
        fd_arg = argv[argv.index("--lease-fd") + 1] if "--lease-fd" in argv else None
        _record("L4 the equip step hands the held lease down (--lease-fd N, pass_fds (N,), "
                "N is the being's lease)",
                fd_arg is not None and c.get("pass_fds") == (int(fd_arg),)
                and c.get("fd_is_lease") is True,
                f"call={c}")

        # L5 — the being's lease is already held when move-in starts.
        being = "lease-arrival-l5"
        mk = prep(being)
        cm = turn_lease.turn_lease(being, "session", blocking=False)
        cm.__enter__()
        try:
            try:
                r = apply(being)
                code, detail = r.status_code, (r.json() or {}).get("detail", "")
            except Exception as e:  # noqa: BLE001
                code, detail = None, type(e).__name__
        finally:
            cm.__exit__(None, None, None)
        imports_while_held = mk.imports
        try:
            r2 = apply(being)
            j2 = r2.json()
        except Exception as e:  # noqa: BLE001
            r2, j2 = None, {"error": type(e).__name__}
        _record("L5 a move-in that finds the being's lease held: 409 'busy', nothing imported, "
                "and its locks released (the retry after release moves in)",
                code == 409 and "busy" in str(detail) and imports_while_held == 0
                and r2 is not None and r2.status_code == 200 and j2.get("verdict") == "pass",
                f"first={code} {str(detail)[:80]!r} imports={imports_while_held} "
                f"retry={getattr(r2, 'status_code', None)} verdict={j2.get('verdict')}")

        # L5b–L5d (D1) — the lease is refused for a reason other than "held":
        # an unresolved turn (LeaseUnresolved, a LeaseBusy SUBCLASS), an
        # unreadable turn store, and the lease import itself failing.
        import turn_store

        def run_refusal(being, patch_ctx):
            mk = prep(being)
            with patch_ctx:
                try:
                    r = apply(being)
                    code, detail = r.status_code, str((r.json() or {}).get("detail", ""))
                except Exception as e:  # noqa: BLE001 — a bare 500 re-raises here
                    code, detail = None, f"{type(e).__name__}: {e}"
            imports = mk.imports
            held, _ = probe(being)
            try:
                r2 = apply(being)
                retry = (r2.status_code, r2.json().get("verdict"))
            except Exception as e:  # noqa: BLE001
                retry = (None, type(e).__name__)
            return code, detail, imports, held, retry
        code, detail, imports, held, retry = run_refusal(
            "lease-arrival-l5b",
            mock.patch.object(turn_lease, "unresolved_turns", lambda b: 2))
        _record("L5b an unresolved turn under the name (LeaseUnresolved): an honest 409 that says "
                "the house is checking an interrupted operation and nothing was changed",
                code == 409 and "checking an interrupted operation" in detail
                and "Nothing was changed" in detail and "lease-arrival-l5b" in detail
                and "--cancel-stuck lease-arrival-l5b --confirm lease-arrival-l5b" in detail
                and imports == 0,
                f"code={code} detail={detail[:120]!r} imports={imports}")
        _record("L5b' ...and every lock was let go (the lease is free; the retry moves in)",
                not held and retry == (200, "pass"), f"held={held} retry={retry}")

        def _unreadable(b):
            raise turn_store.TurnStoreUnreadable("sqlite: file is not a database /private/path")

        code, detail, imports, held, retry = run_refusal(
            "lease-arrival-l5c", mock.patch.object(turn_lease, "unresolved_turns", _unreadable))
        _record("L5c an unreadable turn store: a plain 500 with its own words and a reference — "
                "not an empty one — and the store's own error text stays off the wire",
                code == 500 and "turn record could not be read" in detail
                and "Nothing was changed" in detail and "[ref " in detail
                and "sqlite" not in detail and "/private" not in detail and imports == 0,
                f"code={code} detail={detail[:160]!r} imports={imports}")
        _record("L5c' ...and every lock was let go (the retry moves in)",
                not held and retry == (200, "pass"), f"held={held} retry={retry}")

        # L5d — the import is what failed: the by-name mapping must not itself break,
        # the original error leaves unchanged, and the locks are released.
        class _Boom(RuntimeError):
            pass

        def _no_lease(*a, **kw):
            raise _Boom("lease module unavailable (test)")

        code, detail, imports, held, retry = run_refusal(
            "lease-arrival-l5d", mock.patch.object(turn_lease, "turn_lease", _no_lease))
        _record("L5d a failure that is neither (the lease step itself broke): passed on as it was, "
                "nothing imported, locks let go (the retry moves in)",
                code is None and "_Boom" in detail and imports == 0
                and not held and retry == (200, "pass"),
                f"code={code} detail={detail[:100]!r} imports={imports} held={held} retry={retry}")

        # L6 — a failure after registration rolls back under the lease.
        being = "lease-arrival-l6"
        mk = prep(being)
        knobs["equip_raise"] = True
        try:
            try:
                apply(being)
            except RuntimeError:
                pass              # TestClient re-raises the route's error; the rollback ran
        finally:
            knobs["equip_raise"] = False
        rb = [x for x in seen if x[0] == "rollback"]
        _record("L6 a rollback runs under the lease and removes the arrival (the stray-file "
                "check is L6b: probe() itself creates the file)",
                bool(rb) and all(x[1] for x in rb) and mk.deleted
                and not (beings_root / f"{being}.yaml").exists(),
                f"rollback_probes={rb} deleted={mk.deleted}")
    finally:
        for p in reversed(patches):
            p.stop()


def run_lease_file_block(tmp: Path) -> None:
    """L6b — the stray-lease check on its own, since probe() itself creates the file."""
    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)
    holder: dict = {}
    tc = tm.make_app(holder)
    P = "/api/transporter"
    being = "lease-arrival-l6b"

    def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
        return {"status": "ok", "name": name, "results": [dict(r) for r in tm.GOOD_ROWS]}

    def fake_run_script(argv, *, with_stderr=False, pass_fds=()):
        if "apply_capabilities" in " ".join(str(a) for a in argv):
            raise RuntimeError("forced equip failure (test)")
        raise AssertionError("unexpected script call")

    # L6c: at the moment the rollback unlinks its lease file, is the lease still held?
    lease_path = turn_lease._lease_path(being)
    unlink_seen: list = []
    real_unlink = Path.unlink

    def spy_unlink(self, *a, **kw):
        if self == lease_path:
            unlink_seen.append(turn_lease.lease_busy(being))
        return real_unlink(self, *a, **kw)

    patches = [
        mock.patch.object(transporter_router, "STATIONS_ROOT", stations_root),
        mock.patch.object(station_mod, "STATIONS_ROOT", stations_root),
        mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
        mock.patch.object(tool_manager, "ensure_standard", fake_ensure),
        mock.patch.object(provisioner, "_attach_custom_group", lambda *a, **k: None),
        mock.patch.object(transporter_router, "_run_script", fake_run_script),
        mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", tm._opts_file(tmp)),
        mock.patch.object(Path, "unlink", spy_unlink),
    ]
    for p in patches:
        p.start()
    try:
        tm.seed_station(stations_root, being)
        tc.post(f"{P}/stations/{being}/emit/plan", json={})
        r = tc.post(f"{P}/stations/{being}/emit/apply", json={"confirm_phrase": f"EMIT {being}"})
        assert r.status_code == 200, r.text
        tm.plant_rehearsal(stations_root / being)   # T2: a rehearsed warm-start
        holder["client"] = tm.MoveInMock(stations_root / being / "out" / f"{being}-warmstart.af")
        existed_before = turn_lease._lease_path(being).exists()
        try:
            tc.post(f"{P}/stations/{being}/movein/apply", json={"confirm_phrase": f"MOVE IN {being}"})
        except RuntimeError:
            pass
        _record("L6b a rolled-back arrival leaves no stray lease file (it had none before)",
                not existed_before and not turn_lease._lease_path(being).exists()
                and not turn_lease.lease_busy(being),
                f"existed_before={existed_before} "
                f"exists_after={turn_lease._lease_path(being).exists()}")
        _record("L6c ...and unlinks it while STILL HOLDING the lease (no window for another "
                "caller to take the old file's lock)",
                unlink_seen == [True], f"lease held at unlink: {unlink_seen}")
    finally:
        for p in reversed(patches):
            p.stop()


# ── L7 — inherited_turn_lease across a real subprocess ─────────────────────────
CHILD = textwrap.dedent("""
    import sys
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    import turn_lease
    turn_lease.LEASES_DIR = Path(sys.argv[2])
    if len(sys.argv) > 5 and sys.argv[5] == "pretend-busy":
        turn_lease.lease_busy = lambda being: True   # the busy check saw a holder that has since let go
    try:
        with turn_lease.inherited_turn_lease(sys.argv[3], int(sys.argv[4])):
            print("INHERITED")
    except turn_lease.LeaseBusy as e:
        print("REFUSED", e)
        sys.exit(3)
""")


def child(being: str, fd: int, *extra: str) -> tuple[int, str]:
    p = subprocess.run([sys.executable, "-c", CHILD, str(REPO / "scripts"), str(LEASES), being,
                        str(fd), *extra], pass_fds=(fd,), capture_output=True, text=True, timeout=60)
    return p.returncode, (p.stdout + p.stderr).strip()


HOLDER = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    import turn_lease
    turn_lease.LEASES_DIR = Path(sys.argv[2])
    with turn_lease.turn_lease(sys.argv[3], "other-holder", blocking=False):
        print("HELD", flush=True)
        if sys.argv[4] == "hold":
            sys.stdin.read()          # hold until the test closes our stdin
""")


def run_foreign_holder_block() -> None:
    """L7f/L7g — the holder-record check (review 2026-09-30)."""
    being = "lease-inherit-l7f"
    path = None
    try:
        # L7f: another process holds; this process passes a fresh descriptor down.
        x = subprocess.Popen([sys.executable, "-c", HOLDER, str(REPO / "scripts"), str(LEASES), being, "hold"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        assert x.stdout.readline().strip() == "HELD"
        path = turn_lease._lease_path(being)
        fresh = os.open(str(path), os.O_RDWR)
        try:
            rc_f, out_f = child(being, fresh)
        finally:
            os.close(fresh)
        x.stdin.close()
        x.wait(timeout=30)
        # L7g: the foreign holder has let go (its record stays); a child that saw "busy" just before must not
        # take the lock through a descriptor that was never the holder.
        fresh = os.open(str(path), os.O_RDWR)
        try:
            rc_g, out_g = child(being, fresh, "pretend-busy")
            stuck, _ = probe(being)            # while this process still has the descriptor open
        finally:
            os.close(fresh)
    except Exception as e:  # noqa: BLE001
        _record("L7f/L7g the holder-record check", False, f"{type(e).__name__}: {e}")
        return
    _record("L7f a descriptor passed down while ANOTHER process holds the lease is refused by the "
            "holder record, before any flock",
            rc_f == 3 and "not held by this process or its parent" in out_f, f"rc={rc_f} out={out_f!r}")
    _record("L7g a foreign holder record that let go is refused even when the busy probe is fooled — no "
            "lock taken (the old code printed INHERITED and left the lease stuck)",
            rc_g == 3 and not stuck, f"rc={rc_g} out={out_g!r} lease_stuck={stuck}")


def run_inherit_block() -> None:
    being = "lease-inherit-l7"
    try:
        with turn_lease.turn_lease(being, "move-in", blocking=False) as h:
            rc_a, out_a = child(being, h.fd)
            still_held, hint = probe(being)
            fresh = os.open(str(turn_lease._lease_path(being)), os.O_RDWR)
            try:
                rc_c, out_c = child(being, fresh)
            finally:
                os.close(fresh)
            other = os.open(str(LEASES / "lease-inherit-other.lease"), os.O_RDWR | os.O_CREAT, 0o664)
            try:
                rc_d, out_d = child(being, other)
            finally:
                os.close(other)
        free_fd = os.open(str(turn_lease._lease_path(being)), os.O_RDWR)
        try:
            rc_e, out_e = child(being, free_fd)
        finally:
            os.close(free_fd)
        free_after, _ = probe(being)
    except Exception as e:  # noqa: BLE001 — record, never crash the suite
        _record("L7 inherited_turn_lease across a real subprocess", False, f"{type(e).__name__}: {e}")
        return
    _record("L7a the holder's descriptor, inherited by a child, is accepted",
            rc_a == 0 and out_a == "INHERITED", f"rc={rc_a} out={out_a!r}")
    _record("L7b the parent still holds the lease after the child exits",
            still_held and hint == "move-in", f"refused={still_held} hint={hint}")
    _record("L7c a fresh descriptor on the same lease file (not the holder) is refused",
            rc_c == 3 and "not through descriptor" in out_c, f"rc={rc_c} out={out_c!r}")
    _record("L7d a descriptor of another file is refused",
            rc_d == 3 and "is not" in out_d and "turn lease" in out_d, f"rc={rc_d} out={out_d!r}")
    _record("L7e a free lease is refused (nothing to inherit) and stays free",
            rc_e == 3 and "not held" in out_e and not free_after, f"rc={rc_e} out={out_e!r}")


# ── L8 — apply_capabilities.py --lease-fd, in-process ───────────────────────────
import apply_capabilities  # noqa: E402 — the CLI under test (import is pure)
import letta_client  # noqa: E402 — patched to a recorder below


class _CapTool:
    def __init__(self, tid, name):
        self.id = tid
        self.name = name


class FakeCliLetta:
    instances: list = []

    def __init__(self, base_url=None, api_key=None):
        FakeCliLetta.instances.append(self)
        self.attaches: list = []
        outer = self

        class _AgTools:
            def list(self, agent_id=None, limit=None):
                return []

            def attach(self, tool_id, agent_id=None):
                outer.attaches.append(tool_id)

            def detach(self, tool_id, agent_id=None):
                outer.attaches.append(("detach", tool_id))

        class _Reg:
            def list(self):
                return [_CapTool("t-web", "web_search"), _CapTool("t-fetch", "read_webpage")]

            def upsert(self, source_code=None, **kwargs):
                # the web capability registers its page reader before attaching it
                return _CapTool("t-fetch", "read_webpage")

        self.agents = SimpleNamespace(tools=_AgTools())
        self.tools = _Reg()


def run_cli(argv: list[str]):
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


def run_cli_block(tmp: Path) -> None:
    being = "lease-cli-l8"
    beings_root = tmp / "beings-cli"
    beings_root.mkdir(parents=True, exist_ok=True)
    (beings_root / f"{being}.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "status": "active", "agent_id": "agent-l8", "name": being,
        "context_window": 32768, "primary_conversation": {"mode": "implicit"},
        "capabilities": {"web_search": True}}), encoding="utf-8")
    with mock.patch.object(being_config, "BEINGS_ROOT", beings_root), \
            mock.patch.object(apply_capabilities, "load_env",
                              lambda: {"LETTA_BASE_URL": "http://hermetic",
                                       "LETTA_SERVER_PASSWORD": "pw"}), \
            mock.patch.object(letta_client, "Letta", FakeCliLetta):
        try:
            with turn_lease.turn_lease(being, "move-in", blocking=False) as h:
                rc_a, out_a, err_a, cl_a = run_cli(["--being", being, "--lease-fd", str(h.fd)])
                held_after_a, _ = probe(being)
                rc_b, out_b, err_b, _ = run_cli(["--being", being])
                other = os.open(str(LEASES / "lease-cli-other.lease"), os.O_RDWR | os.O_CREAT, 0o664)
                try:
                    rc_c, out_c, err_c, cl_c = run_cli(["--being", being, "--lease-fd", str(other)])
                finally:
                    os.close(other)
        except Exception as e:  # noqa: BLE001
            _record("L8 apply_capabilities --lease-fd", False, f"{type(e).__name__}: {e}")
            return
    _record("L8a --lease-fd with the held lease: the reconcile runs under it (rc 0, attached)",
            rc_a == 0 and "Done." in out_a and cl_a is not None and "t-web" in cl_a.attaches,
            f"rc={rc_a} err={err_a.strip()[:160]!r}")
    _record("L8b ...and leaves the caller holding it", held_after_a)
    _record("L8c control: without --lease-fd the same held lease is refused as mid-turn",
            rc_b == 2 and "mid-turn (turn lease held)" in err_b, f"rc={rc_b} err={err_b.strip()[:120]!r}")
    _record("L8d a descriptor of another file is refused, with no Letta mutation",
            rc_c == 2 and "could not be confirmed" in err_c
            and (cl_c is None or cl_c.attaches == []), f"rc={rc_c} err={err_c.strip()[:160]!r}")


def main() -> int:
    print("[L1–L6] move-in holds the being's turn lease")
    with tempfile.TemporaryDirectory() as td:
        run_movein_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_lease_file_block(Path(td))
    print("[L7] inherited_turn_lease across a real subprocess")
    run_inherit_block()
    run_foreign_holder_block()
    print("[L8] apply_capabilities.py --lease-fd")
    with tempfile.TemporaryDirectory() as td:
        run_cli_block(Path(td))
    failed = [n for n, ok, _ in _results if not ok]
    print()
    if failed:
        print(f"{len(failed)} OF {len(_results)} CHECKS FAILED")
        return 1
    print(f"ALL {len(_results)} CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
