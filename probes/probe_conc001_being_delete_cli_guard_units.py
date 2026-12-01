#!/usr/bin/env python3
"""Probe — CONC-A defect fixes in the being_lifecycle delete CLI guard.

Hermetic backend unit test (no live Letta, no real /mnt/vault writes — every
path is redirected into a TemporaryDirectory; the Letta client is a stub and the
short live_agent_id=None cascade never makes a Letta call). Covers the two
defects Codex's review found in the CONC-A being-delete guard, plus the
acquire-before-body invariant:

  DEFECT 1 — the held .lease must NOT be unlinked mid-cascade.
    flock is inode-based; unlinking <name>.lease while its flock is held frees
    the inode so a concurrent turn could O_CREAT a new inode at the same path and
    acquire its own flock — reading the being as idle mid-delete.
    1a. _remove_orchestra_artifacts(skip_lease_file=True) RETAINS <name>.lease and
        still removes the other artifacts (floor/pause).
    1b. skip_lease_file=False (the probe-teardown default) DOES remove it — the
        guard is opt-in and probe teardown is unchanged.
    1c. cmd_delete drives the (e2) sweep with the skip flag WHILE it holds the
        flock, then (OBS-l) sweeps the now-inert .lease AFTER the `with` releases
        — so a full successful delete leaves NO orphan lease behind.

  DEFECT 2 — the flock is released on EVERY exit, not just the clean return.
    2a. an exception injected mid-cascade (after the `with` is entered) still
        leaves the lease released (the `with` __exit__ runs on the exception path).
    2b. a clean delete releases it too (regression guard).

  ACQUIRE — a LeaseBusy at acquire refuses BEFORE the guarded region.
    3. with the being's lease already held, cmd_delete refuses (pl.die -> exit 2)
       and never enters the cascade: the scaffold + manifest are untouched.

No agent_id / secret is printed by the delete path; a leak scan asserts it.
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
from argparse import Namespace
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO))

import being_lifecycle as bl   # noqa: E402
import probe_lifecycle as pl   # noqa: E402
import turn_lease              # noqa: E402

import yaml  # noqa: E402

NAME = "anya"
AGENT_ID = "agent-SECRET-DO-NOT-LEAK-789"

_results: list[tuple[str, bool, str]] = []
_LEAK_NEEDLES: list[str] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


# ── stub Letta client: the live_agent_id=None cascade makes no Letta call ────
class _Agents:
    listed: list = []                  # what a list-by-name returns
    deleted: list = []

    def list(self, name=None, limit=None):
        return list(self.listed)       # none -> no live agent, shortest cascade

    def delete(self, agent_id=None):
        self.deleted.append(agent_id)


class _StubClient:
    def __init__(self, *a, **k):
        self.agents = _Agents()


def _orchestra_tree(root: Path, name: str) -> None:
    """A minimal Orchestra control plane with this being's lease + floor + pause."""
    for sub in ("leases", "floor", "pauses"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    (root / "leases" / f"{name}.lease").write_text("{}", encoding="utf-8")
    (root / "floor" / f"{name}.json").write_text("{}", encoding="utf-8")
    (root / "pauses" / f"{name}.json").write_text("{}", encoding="utf-8")


# ── DEFECT 1 (1a/1b): the probe_lifecycle sweep honours skip_lease_file ──────
def test_sweep_skip_flag() -> None:
    for skip, label in ((True, "1a skip=True"), (False, "1b skip=False")):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _orchestra_tree(root, NAME)
            lease = root / "leases" / f"{NAME}.lease"
            floor = root / "floor" / f"{NAME}.json"
            buf = io.StringIO()
            with mock.patch.object(pl, "ORCHESTRA_ROOT", root), \
                 contextlib.redirect_stdout(buf):
                pl._remove_orchestra_artifacts(
                    NAME, dry_run=False, name_re=bl.BEING_NAME_RE,
                    skip_lease_file=skip)
            if skip:
                _record(f"{label}: <name>.lease RETAINED, floor removed",
                        lease.exists() and not floor.exists()
                        and "retained" in buf.getvalue().lower(),
                        f"lease={lease.exists()} floor={floor.exists()}")
            else:
                _record(f"{label}: <name>.lease removed (probe-teardown default)",
                        not lease.exists() and not floor.exists(),
                        f"lease={lease.exists()} floor={floor.exists()}")


# ── shared cmd_delete harness (everything redirected into a tempdir) ─────────
@contextlib.contextmanager
def _delete_env(*, deregister_raises=False):
    """Yield (beings_root, orch_root, namespace). Patches every sink so cmd_delete
    runs hermetically with live_agent_id=None (the no-Letta-call cascade)."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings = tmp / "beings"
        beings.mkdir(parents=True, exist_ok=True)
        (beings / f"{NAME}.yaml").write_text(
            yaml.safe_dump({"schema_version": 1, "status": "active",
                            "agent_id": AGENT_ID, "name": NAME}),
            encoding="utf-8")
        (beings / NAME).mkdir(parents=True, exist_ok=True)   # scaffold
        orch = tmp / "orchestra"
        _orchestra_tree(orch, NAME)
        leases = tmp / "leases"
        leases.mkdir(parents=True, exist_ok=True)

        def _dereg(client, tools, dry_run=False):
            if deregister_raises:
                raise RuntimeError("injected mid-cascade failure")

        patches = [
            mock.patch.object(bl, "BEINGS_ROOT", beings),
            # the delete path also asks probe_lifecycle who else owns a scaffold
            # (scaffold_owner_names); unpatched, that lists the LIVE beings folder
            mock.patch.object(pl, "BEINGS_ROOT", beings),
            mock.patch.object(bl, "LOG_FILE", beings / "_lifecycle.log"),
            mock.patch.object(bl, "Letta", _StubClient),
            mock.patch.object(turn_lease, "LEASES_DIR", leases),
            # cmd_delete now purges the home's turn-store rows (N6, 2026-10-09):
            # point that at the tempdir too, so this harness never opens the
            # store the environment names.
            mock.patch.object(pl, "TURN_STORE_PATH",
                              tmp / "turn-store" / "turns.sqlite3"),
            mock.patch.object(pl, "ORCHESTRA_ROOT", orch),
            mock.patch.object(pl, "load_env",
                              lambda: {"LETTA_BASE_URL": "http://x",
                                       "LETTA_SERVER_PASSWORD": "pw"}),
            mock.patch.object(pl, "_get_probe_tools", lambda c, ident: []),
            mock.patch.object(pl, "_deregister_tools", _dereg),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            ns = Namespace(name=NAME, confirmed=True, dry_run=False,
                           external_ack=False)
            yield beings, orch, leases, ns


def _run_cmd_delete(ns) -> tuple[int | None, BaseException | None, str]:
    """Drive cmd_delete; capture stdout (leak-scanned) + any raised exception."""
    buf = io.StringIO()
    rc: int | None = None
    exc: BaseException | None = None
    try:
        with contextlib.redirect_stdout(buf), \
             contextlib.redirect_stderr(io.StringIO()):
            rc = bl.cmd_delete(ns)
    except BaseException as e:          # SystemExit (pl.die) or injected error
        exc = e
    _LEAK_NEEDLES.append(buf.getvalue())
    return rc, exc, buf.getvalue()


# ── DEFECT 2 + ACQUIRE + 1c via the real cmd_delete ─────────────────────────
def test_cmd_delete() -> None:
    # 2b + 1c: clean delete releases the flock AND (OBS-l) sweeps the being's
    # own .lease AFTER the `with turn_lease` block releases — it was retained
    # only DURING the cascade (skip_lease_file, held as the guard).
    with _delete_env() as (beings, orch, leases, ns):
        rc, exc, out = _run_cmd_delete(ns)
        lease_after = (orch / "leases" / f"{NAME}.lease").exists()
        held_after = turn_lease.lease_busy(NAME)
        _record("2b clean delete -> rc 0, flock released",
                rc == 0 and exc is None and held_after is False,
                f"rc={rc} exc={type(exc).__name__ if exc else None} held={held_after}")
        _record("1c OBS-l: a clean delete SWEEPS the being's .lease post-teardown",
                lease_after is False,
                f"lease_exists={lease_after}")
        _record("clean delete removed scaffold + manifest",
                not (beings / NAME).exists()
                and not (beings / f"{NAME}.yaml").exists(),
                f"scaffold={ (beings/NAME).exists() } manifest={ (beings/f'{NAME}.yaml').exists() }")

    # 2a: an exception injected mid-cascade still releases the flock.
    with _delete_env(deregister_raises=True) as (beings, orch, leases, ns):
        rc, exc, out = _run_cmd_delete(ns)
        held_after = turn_lease.lease_busy(NAME)
        _record("2a exception mid-cascade -> flock STILL released (with __exit__)",
                isinstance(exc, RuntimeError) and held_after is False,
                f"exc={type(exc).__name__ if exc else None} held={held_after}")
        # injected before the scaffold rmtree (step c < step d) -> aborted, no rm.
        _record("2a aborted mid-cascade: scaffold + manifest untouched",
                (beings / NAME).exists() and (beings / f"{NAME}.yaml").exists(),
                f"scaffold={ (beings/NAME).exists() } manifest={ (beings/f'{NAME}.yaml').exists() }")

    # 3: lease already held -> refuse at acquire, BEFORE the guarded region.
    with _delete_env() as (beings, orch, leases, ns):
        with turn_lease.turn_lease(NAME, "lounge", blocking=False):
            rc, exc, out = _run_cmd_delete(ns)
        refused = isinstance(exc, SystemExit) and exc.code == 2
        _record("3 held lease -> refuse at acquire (exit 2), body never ran",
                refused and (beings / NAME).exists()
                and (beings / f"{NAME}.yaml").exists(),
                f"exit={getattr(exc,'code',None)} "
                f"scaffold_untouched={ (beings/NAME).exists() }")


# ── the lease handed down by a caller that already holds it ─────────────────
def test_longer_name_is_another_being() -> None:
    """Kimi L15: the removal asks Letta for agents by name and used to take
    whatever came back as this being's agent. A list that also returns a
    being with a longer name must not make that agent this removal's."""
    import types
    other = types.SimpleNamespace(id="agent-of-another-being", name=NAME + "-two")
    with _delete_env() as (beings, orch, leases, ns):
        with mock.patch.object(_Agents, "listed", [other]), \
                mock.patch.object(_Agents, "deleted", []) as deleted:
            rc, exc, out = _run_cmd_delete(ns)
            _record("7 (Kimi L15) list-by-name returns only a being with a LONGER "
                    "name: it is not this being's agent — nothing of it is "
                    "deleted, and this removal finishes its own cascade (rc 0)",
                    rc == 0 and exc is None and deleted == []
                    and not (beings / NAME).exists()
                    and not (beings / f"{NAME}.yaml").exists(),
                    f"rc={rc} exc={exc!r} deleted={deleted}")


def test_handed_down_lease() -> None:
    """Review fix 2026-10-11 (Grok W2c #1): Remove being holds the turn lease
    from the final restore point through the removal and hands it to this CLI
    (--lease-fd). The REAL turn_lease module, in a tempdir."""
    # 4: under the caller's hold the removal runs (it is NOT refused as
    #    mid-turn), the caller's lease stays held throughout and after, and the
    #    lease file is left for the caller to sweep.
    with _delete_env() as (beings, orch, leases, ns):
        with turn_lease.turn_lease(NAME, "being-delete", blocking=False) as held:
            ns.lease_fd = held.fd
            rc, exc, out = _run_cmd_delete(ns)
            still_held = turn_lease.lease_busy(NAME)
            file_kept = (leases / f"{NAME}.lease").exists()
        _record("4 a lease handed down by its holder: the removal runs (rc 0), "
                "home and manifest gone",
                rc == 0 and exc is None and not (beings / NAME).exists()
                and not (beings / f"{NAME}.yaml").exists(),
                f"rc={rc} exc={exc!r}")
        _record("4 ...the caller's hold is not released by the CLI, and its "
                "lease file is left to the caller",
                still_held is True and file_kept is True
                and "lease file: swept" not in out,
                f"held={still_held} file={file_kept}")
        _record("4 ...and once the caller lets go the lease is free",
                turn_lease.lease_busy(NAME) is False)

    # 5: a descriptor that is not this being's held lease is refused before
    #    anything is removed (never a skip of the guard).
    with _delete_env() as (beings, orch, leases, ns):
        stray = open(beings / "_stray", "w")
        try:
            ns.lease_fd = stray.fileno()
            rc, exc, out = _run_cmd_delete(ns)
        finally:
            stray.close()
        _record("5 --lease-fd naming some other file -> refused (exit 2), "
                "nothing removed",
                isinstance(exc, SystemExit) and exc.code == 2
                and (beings / NAME).exists() and (beings / f"{NAME}.yaml").exists(),
                f"exit={getattr(exc, 'code', None)} rc={rc}")

    # 6: the lease file itself, but nobody holds it -> refused: there is
    #    nothing to inherit, and the CLI must not quietly take it instead.
    with _delete_env() as (beings, orch, leases, ns):
        with turn_lease.turn_lease(NAME, "being-delete", blocking=False):
            pass                                   # held once, then let go
        free = open(leases / f"{NAME}.lease", "r+")
        try:
            ns.lease_fd = free.fileno()
            rc, exc, out = _run_cmd_delete(ns)
        finally:
            free.close()
        _record("6 --lease-fd on a lease nobody holds -> refused (exit 2), "
                "nothing removed",
                isinstance(exc, SystemExit) and exc.code == 2
                and (beings / NAME).exists() and (beings / f"{NAME}.yaml").exists(),
                f"exit={getattr(exc, 'code', None)} rc={rc}")


def run() -> None:
    print("── probe_lifecycle sweep (defect 1) ──")
    test_sweep_skip_flag()
    print("── being_lifecycle.cmd_delete (defects 1c/2 + acquire) ──")
    test_cmd_delete()
    print("── being_lifecycle.cmd_delete under a handed-down lease ──")
    test_handed_down_lease()
    test_longer_name_is_another_being()
    leaked = [b for b in _LEAK_NEEDLES if AGENT_ID in b]
    _record("leak scan (no agent_id in delete stdout)",
            not leaked, f"leaks={len(leaked)}")


def main() -> int:
    print("Probe — CONC-A being-delete CLI guard (defect fixes)")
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
