#!/usr/bin/env python3
"""Probe — the per-being LIFECYCLE lock (R2-001) units.

Hermetic + DETERMINISTIC: contention is created by HOLDING the lifecycle lock's
sibling dotfile from an independent fd (not via being_config), so a strict acquire
genuinely contends and times out — never by relying on timing. All state lands in
a TMP dir (being_config/provisioner/probe_lifecycle BEINGS_ROOT are redirected);
no /mnt/vault, no live Letta. The timeout is shortened for the test.

R2-001: one cross-process per-being lock that EVERY creator and destroyer of a
being's home/manifest holds from its uniqueness check through completion/rollback,
so a move-in and a provisioner (or a teardown) can never interleave and destroy
each other's work.

Cases:
  L1 lifecycle lock file (.<name>.lock) is DISTINCT from the manifest lock
     (.<name>.yaml.lock), and nesting the manifest lock inside the lifecycle lock
     does NOT raise re-entry (file_lock's guard is per-path)
  L2 a HELD lifecycle lock makes provisioner.provision_being REFUSE (raises
     LockUnavailable) and create NOTHING — no home dir, no manifest
  L3 a held lock makes probe_lifecycle cmd_delete / cmd_quarantine die busy
     (before touching the substrate)
  L4 donor-probe teardown can't self-deadlock: a being lock and its
     hearth-probe-donor-<being> lock are DIFFERENT files -> both held at once
  L5 REHEARSAL happy path: the lock is take -> release -> take again with no
     contention (a sequential move-in then teardown never spuriously refuses)
  L6 the timeout is the creation-span 120s, NOT the 10s RMW default (a slow
     move-in must not make a concurrent creator refuse spuriously)
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import file_lock          # noqa: E402
import being_config       # noqa: E402
import provisioner        # noqa: E402
import probe_lifecycle    # noqa: E402

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


@contextlib.contextmanager
def _hold_lifecycle_lock(name: str, root: Path):
    """Hold a being's lifecycle-lock dotfile from an INDEPENDENT fd (deterministic
    contention that being_config's per-thread re-entry guard cannot see)."""
    lp = file_lock.lock_path_for(root / name)   # <root>/.<name>.lock
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_RDWR | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


class _StubClient:
    """Never reached in L2/L3 — the lock is refused before the body runs."""


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="hearth-lifecycle-lock-"))
    beings = root / "beings"
    beings.mkdir(parents=True, exist_ok=True)
    saved = {
        "bc": being_config.BEINGS_ROOT, "pv": provisioner.BEINGS_ROOT,
        "pl": probe_lifecycle.BEINGS_ROOT, "to": being_config.LIFECYCLE_LOCK_TIMEOUT_S,
    }
    being_config.BEINGS_ROOT = beings
    provisioner.BEINGS_ROOT = beings
    probe_lifecycle.BEINGS_ROOT = beings
    being_config.LIFECYCLE_LOCK_TIMEOUT_S = 0.3   # fast, deterministic timeout
    try:
        # ── L1 — distinct lock files + no false re-entry ─────────────────────
        life_lp = file_lock.lock_path_for(beings / "alice")
        man_lp = file_lock.lock_path_for(beings / "alice.yaml")
        check("L1 lifecycle vs manifest lock files are DISTINCT",
              life_lp.name == ".alice.lock" and man_lp.name == ".alice.yaml.lock"
              and life_lp != man_lp, f"{life_lp.name} vs {man_lp.name}")
        reentry_ok = True
        try:
            with being_config.lifecycle_lock("alice", beings):
                with file_lock.locked_file(beings / "alice.yaml", strict=True):
                    pass
        except file_lock.LockUnavailable:
            reentry_ok = False
        check("L1 manifest lock nested inside the lifecycle lock does NOT re-enter",
              reentry_ok)

        # ── L2 — a held lifecycle lock makes provision REFUSE + create nothing ─
        with _hold_lifecycle_lock("wanda", beings):
            raised = False
            try:
                provisioner.provision_being(_StubClient(), {"name": "wanda"})
            except being_config.LockUnavailable:
                raised = True
            check("L2 provision_being REFUSES (LockUnavailable) under a held lock",
                  raised)
            check("L2 provision created NOTHING (no home, no manifest)",
                  not (beings / "wanda").exists()
                  and not (beings / "wanda.yaml").exists(),
                  f"home={(beings/'wanda').exists()} man={(beings/'wanda.yaml').exists()}")

        # ── L3 — a held lock makes probe destroyers die busy ─────────────────
        for cmd, label in ((probe_lifecycle.cmd_delete, "cmd_delete"),
                           (probe_lifecycle.cmd_quarantine, "cmd_quarantine")):
            with _hold_lifecycle_lock("hearth-probe-x", beings):
                import argparse
                args = argparse.Namespace(name="hearth-probe-x", force=False,
                                          dry_run=False, reason="r")
                rv = None
                try:
                    cmd(args)
                except SystemExit as e:
                    rv = e.code
                check(f"L3 probe_lifecycle.{label} dies busy under a held lock",
                      rv == 2, f"rv={rv!r}")

        # ── L4 — donor-probe teardown can't self-deadlock (different names) ───
        both_held = True
        try:
            with being_config.lifecycle_lock("lucien", beings):
                with being_config.lifecycle_lock("hearth-probe-donor-lucien", beings):
                    pass
        except file_lock.LockUnavailable:
            both_held = False
        check("L4 a being lock + its donor-probe lock are different files (no "
              "self-deadlock)", both_held)

        # ── L5 — rehearsal happy path: take -> release -> take again ─────────
        seq_ok = True
        try:
            with being_config.lifecycle_lock("rehearse", beings):
                pass                                   # move-in takes + releases
            with being_config.lifecycle_lock("rehearse", beings):
                pass                                   # teardown takes it again
        except file_lock.LockUnavailable:
            seq_ok = False
        check("L5 sequential move-in -> teardown never spuriously refuses", seq_ok)

        # ── L6 — timeout is the creation-span 120s, not the 10s RMW default ──
        check("L6 lifecycle timeout is the creation-span 120s (not 10s RMW)",
              saved["to"] == 120.0 and saved["to"] != file_lock.RMW_LOCK_TIMEOUT_S,
              f"lifecycle={saved['to']} rmw={file_lock.RMW_LOCK_TIMEOUT_S}")

    finally:
        being_config.BEINGS_ROOT = saved["bc"]
        provisioner.BEINGS_ROOT = saved["pv"]
        probe_lifecycle.BEINGS_ROOT = saved["pl"]
        being_config.LIFECYCLE_LOCK_TIMEOUT_S = saved["to"]
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} lifecycle-lock check(s) failed")
        return 1
    print("PASS — all lifecycle-lock checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
