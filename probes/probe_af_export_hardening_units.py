#!/usr/bin/env python3
"""Probe — PRES-001 hardening of scripts/export_af_snapshot.py.

Hermetic unit test (no Letta, no real entity, no real .af, no /mnt/vault
writes): exercises the three importable helpers PRES-001 adds to
export_af_snapshot.py — safe_name (token grammar), assert_within (resolved-root
containment), and atomic_write_bytes (temp + fsync + os.replace, with cleanup)
— using synthetic bytes and tempfile roots only. Mirrors
probes/probe_last_snapshot_match_units.py's idiom (sys.path.insert for
scripts/+repo; a _record() PASS/FAIL accumulator; main() returns 0/1; a leak
scan). Importing export_af_snapshot is side-effect-free (its main() is
__main__-guarded), so no live connection is opened.

Covers:
  VALIDATOR  — safe_name accepts the currently-valid tokens (backward compat),
               rejects /, \\, '..', leading dot/dash, empty, overlong, null.
  CONTAINMENT — assert_within accepts an in-root path, rejects a '..'-escape and
               a symlinked-dir escape.
  ATOMIC WRITE — happy path writes the exact synthetic bytes and leaves NO .tmp
               residue; an interrupted write (os.replace raises) leaves NO final
               file AND cleans up the temp; a write-phase failure (fsync raises)
               removes the temp.
  LEAK SCAN  — no synthetic .af bytes and no agent-id-shaped string in any output.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO))

import export_af_snapshot as eas   # noqa: E402  (sys.path adjusted above)

# Synthetic payload (NOT a real AgentFile) + an agent-id-shaped needle. Neither
# must ever appear in this probe's printed output.
SYNTHETIC_AF = b"SYNTHETIC-AF-BYTES-not-a-real-agentfile-\x00\x01\x02\xff"
AGENT_ID_SHAPE = "agent-SECRET-DO-NOT-LEAK-123"

_results: list[tuple[str, bool, str]] = []
_OUTPUT: list[str] = []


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


# ── VALIDATOR: export_af_snapshot.safe_name ────────────────────────────────

def _accepts(value: str, kind: str = "--label") -> bool:
    try:
        return eas.safe_name(value, kind) == value
    except SystemExit:
        return False


def _rejects(value: str, kind: str = "--being") -> bool:
    """True iff safe_name die()s on `value` (die() -> SystemExit)."""
    try:
        eas.safe_name(value, kind)
        return False
    except SystemExit:
        return True


def _validator_cases() -> None:
    # Backward compatibility: currently-valid values still pass.
    for good in ("snapshot", "pre-matrix", "lucian", "hearth-probe-01",
                 "ann_20260601", "a", "X9.y_z-1"):
        _record(f"V accept {good!r}", _accepts(good), "expected accept")

    # Unsafe values newly rejected.
    bad = {
        "empty": "",
        "slash": "a/b",
        "backslash": "a\\b",
        "dotdot-bare": "..",
        "dotdot-embedded": "a..b",
        "leading-dot": ".hidden",
        "leading-dash": "-flag",
        "null-byte": "a\x00b",
        "space": "a b",
        "overlong-65": "a" * 65,
        "traversal": "../../etc/passwd",
    }
    for name, value in bad.items():
        _record(f"V reject {name}", _rejects(value),
                f"len={len(value)}")


# ── CONTAINMENT: export_af_snapshot.assert_within ──────────────────────────

def _within_ok(path: Path, root: Path) -> bool:
    """True iff assert_within accepts (does NOT die)."""
    try:
        eas.assert_within(path, root, "kind")
        return True
    except SystemExit:
        return False


def _containment_cases() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "root"
        root.mkdir()

        # In-root path accepted.
        _record("C accept in-root path",
                _within_ok(root / "being.yaml", root), "expected accept")

        # '..'-escaping path rejected.
        _record("C reject '..' escape",
                not _within_ok(root / ".." / "evil.yaml", root),
                "expected die")

        # Symlinked dir escaping the root rejected.
        outside = Path(td) / "outside"
        outside.mkdir()
        link = root / "link"
        os.symlink(outside, link)            # link -> outside (escapes root)
        _record("C reject symlinked-dir escape",
                not _within_ok(link / "x.af", root), "expected die")

        # PRES-001 follow-up — belt-and-suspenders (assert BEFORE the filesystem
        # is touched, even if safe_name were bypassed). `root` stands in for
        # PROBES_ROOT here.
        probes_root = root

        # A traversal `being` is rejected by the pre-mkdir containment AND no
        # directory is created on disk (assert_within only resolves; the script
        # asserts before mkdir, so mkdir is never reached on a traversal name).
        evil_out_dir = probes_root / "../escape"          # PROBES_ROOT / being
        escaped_dir = probes_root.parent / "escape"       # where mkdir would land
        _record("C traversal being rejected pre-mkdir, no dir created",
                (not _within_ok(evil_out_dir, probes_root))
                and not escaped_dir.exists(),
                f"escaped_dir_exists={escaped_dir.exists()}")

        # A separator/traversal `label` makes the FINAL-path containment reject
        # before any write, and no file is created. Mirrors the script's
        # out_path = out_dir / f"{being}_{label}_{ts}.af" with out_dir one level
        # under PROBES_ROOT; enough '..' to climb out even past the 'anya_' prefix.
        evil_out_dir2 = probes_root / "anya"
        evil_label = "../../../../../../evil"
        evil_out_path = evil_out_dir2 / f"anya_{evil_label}_20260101_000000.af"
        _record("C traversal label rejected pre-write, no file created",
                (not _within_ok(evil_out_path, probes_root))
                and not evil_out_path.exists(),
                f"out_path_exists={evil_out_path.exists()}")


# ── ATOMIC WRITE: export_af_snapshot.atomic_write_bytes ────────────────────

def _tmp_residue(d: Path) -> list[str]:
    return [p.name for p in d.iterdir() if p.name.endswith(".af.tmp")]


def _atomic_cases() -> None:
    with tempfile.TemporaryDirectory() as td:
        out_dir = Path(td)

        # Happy path: exact bytes land in the final file; no .tmp residue.
        out_path = out_dir / "being_snapshot_20260101_000000.af"
        eas.atomic_write_bytes(out_path, SYNTHETIC_AF)
        _record("A happy path writes exact bytes",
                out_path.is_file() and out_path.read_bytes() == SYNTHETIC_AF,
                f"exists={out_path.is_file()}")
        _record("A happy path leaves no .tmp residue",
                _tmp_residue(out_dir) == [], f"residue={_tmp_residue(out_dir)}")

        # Interrupted write: os.replace raises -> no final file, temp cleaned up.
        out_path2 = out_dir / "being_snapshot_20260101_000001.af"
        raised = False
        try:
            with mock.patch("os.replace", side_effect=OSError("simulated interrupt")):
                eas.atomic_write_bytes(out_path2, SYNTHETIC_AF)
        except OSError:
            raised = True
        _record("A interrupted write (os.replace) re-raises", raised,
                "expected OSError")
        _record("A interrupted write leaves NO final file",
                not out_path2.is_file(), f"exists={out_path2.is_file()}")
        _record("A interrupted write cleans up temp",
                _tmp_residue(out_dir) == [], f"residue={_tmp_residue(out_dir)}")

        # Write-phase failure: fsync raises -> no final file, temp cleaned up.
        out_path3 = out_dir / "being_snapshot_20260101_000002.af"
        raised3 = False
        try:
            with mock.patch("os.fsync", side_effect=OSError("simulated fsync fail")):
                eas.atomic_write_bytes(out_path3, SYNTHETIC_AF)
        except OSError:
            raised3 = True
        _record("A write-phase failure (fsync) re-raises + cleans temp",
                raised3 and not out_path3.is_file()
                and _tmp_residue(out_dir) == [],
                f"raised={raised3} final={out_path3.is_file()} "
                f"residue={_tmp_residue(out_dir)}")


# ── LEAK SCAN: no .af content / agent-id in this probe's own output ─────────

def _leak_scan() -> None:
    blob = "\n".join(_OUTPUT)
    leaked_af = "SYNTHETIC-AF-BYTES" in blob
    leaked_id = AGENT_ID_SHAPE in blob
    _record("L no .af content / agent-id in output",
            not leaked_af and not leaked_id,
            f"af={leaked_af} id={leaked_id}")


def run() -> None:
    _print("VALIDATOR — export_af_snapshot.safe_name:")
    _validator_cases()
    _print("CONTAINMENT — export_af_snapshot.assert_within:")
    _containment_cases()
    _print("ATOMIC WRITE — export_af_snapshot.atomic_write_bytes:")
    _atomic_cases()
    _print("LEAK SCAN:")
    _leak_scan()


def main() -> int:
    print("Probe — PRES-001 AF export hardening (export_af_snapshot)")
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
