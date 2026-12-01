#!/usr/bin/env python3
"""Probe — the warnings ledger never escapes its redirect (INSTRUMENTS-07).

Hermetic: runs probes/probe_comfy_watcher_liveness_units.py as a CHILD PROCESS with
warnings_ledger's module default pointed at a tmp directory (via a PYTHONPATH shim),
so the real /mnt/vault/orchestra/warnings tree is never read and never written by
this probe — in RED or in GREEN.

The defect: the comfy-watcher probe set $HEARTH_WARNINGS_DIR for its C05 case and
then POPPED it, discarding scripts/run_offline_tests.py's suite-wide redirect. Every
failure path after C05 (C07 fails a write mid-group) therefore called
warnings_ledger.note() with no redirect in the environment, writing a fake
`comfy_request_failed` counter into the LIVE ledger — the one live warning the Hall
showed (×52) was this leakage, not a ComfyUI outage.

The invariant pinned here: whatever the caller's environment, running that probe
writes ledger counters ONLY into the redirect it was given (or into its own tmp
dir), never into warnings_ledger's default directory.

  W01 under a suite-style redirect: the default dir stays empty
  W02 the child still exercised the ledger (its C05 case went green) — W01 is not
      passing by silence
  W03 standalone (no $HEARTH_WARNINGS_DIR at all): the default dir stays empty
  W04 the offline-suite wrapper does redirect the ledger for every test it runs
  W05 the shim actually fired in both children — an unimported shim (a competing
      sitecustomize.py, a PYTHONPATH change) would leave W01/W03 watching an empty
      directory that nothing could ever have written to, and green by vacancy

Run:
    python probes/probe_warnings_dir_isolation_units.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TARGET = HERE / "probe_comfy_watcher_liveness_units.py"

_SHIM = """\
# Test-only shim: repoint warnings_ledger's DEFAULT directory at a tmp dir so a
# child process that loses its $HEARTH_WARNINGS_DIR redirect writes somewhere
# observable instead of the live vault tree.
import os
import pathlib
import sys

sys.path.insert(0, os.environ["HEARTH_TEST_REPO"])
import warnings_ledger

warnings_ledger._DEFAULT_DIR = pathlib.Path(os.environ["HEARTH_TEST_DEFAULT_DIR"])

# Sound the shim so the parent can tell "nothing leaked" from "nothing ran": an
# unimported shim would leave the watched directory empty for the wrong reason.
print("HEARTH_TEST_SHIM_DEFAULT_DIR=" + str(warnings_ledger._DEFAULT_DIR))
"""

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def _run_target(root: Path, tag: str,
                redirect: Path | None) -> tuple[int, list[str], str, Path]:
    """Run the comfy-watcher probe with the ledger default aimed at tmp.

    Returns (returncode, files left in the fake DEFAULT dir, the child's stdout,
    that fake DEFAULT dir).
    """
    shim_dir = root / f"{tag}-shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    (shim_dir / "sitecustomize.py").write_text(_SHIM, encoding="utf-8")

    default_dir = root / f"{tag}-default"
    default_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(shim_dir), str(REPO)])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HEARTH_TEST_REPO"] = str(REPO)
    env["HEARTH_TEST_DEFAULT_DIR"] = str(default_dir)
    if redirect is None:
        env.pop("HEARTH_WARNINGS_DIR", None)
    else:
        redirect.mkdir(parents=True, exist_ok=True)
        env["HEARTH_WARNINGS_DIR"] = str(redirect)

    proc = subprocess.run(
        [sys.executable, str(TARGET)],
        cwd=str(REPO), env=env, capture_output=True, text=True, timeout=300,
    )
    leaked = sorted(p.name for p in default_dir.glob("*.json"))
    return proc.returncode, leaked, proc.stdout, default_dir


def _shim_fired(out: str, default_dir: Path) -> bool:
    """Did the sitecustomize shim import and repoint the ledger in that child?"""
    return f"HEARTH_TEST_SHIM_DEFAULT_DIR={default_dir}" in out


def main() -> int:
    print("Probe — warnings-ledger directory isolation (INSTRUMENTS-07)")
    root = Path(tempfile.mkdtemp(prefix="hearth-warnings-isolation-"))
    try:
        # ── W01/W02 — a suite-style redirect, exactly as run_offline_tests sets it
        redirect = root / "suite-redirect"
        rc, leaked, out, dflt = _run_target(root, "suite", redirect)
        check("W01 no counter escapes to the ledger's DEFAULT dir under a redirect",
              leaked == [], f"leaked={leaked} (child rc={rc})")
        check("W02 the child DID exercise the ledger (its C05 case went green)",
              rc == 0 and "PASS  C05 failed image job notes comfy_request_failed" in out,
              f"child rc={rc}")

        # ── W03 — standalone: the probe must supply its own tmp redirect
        rc2, leaked2, out2, dflt2 = _run_target(root, "standalone", None)
        check("W03 no counter escapes to the DEFAULT dir with no redirect set",
              leaked2 == [], f"leaked={leaked2} (child rc={rc2})")

        # ── W05 — and the watched directory was really the ledger's default. Without
        # this, a shim that never imported (a competing sitecustomize.py earlier on
        # the path, a PYTHONPATH the child rewrites) would send a real leak to the
        # LIVE tree while W01/W03 sat green over an empty tmp dir nothing addressed.
        check("W05 the shim repointed the ledger's DEFAULT dir in both children",
              _shim_fired(out, dflt) and _shim_fired(out2, dflt2),
              f"suite={_shim_fired(out, dflt)} standalone={_shim_fired(out2, dflt2)}")

        # ── W04 — the wrapper's own redirect still covers every test it runs
        wrapper = (REPO / "scripts" / "run_offline_tests.py").read_text(encoding="utf-8")
        check("W04 run_offline_tests redirects HEARTH_WARNINGS_DIR into its tmp root",
              'env["HEARTH_WARNINGS_DIR"] = str(warnings_dir)' in wrapper
              and "warnings_dir = tmp_root" in wrapper)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} warnings-isolation check(s) failed")
        return 1
    print("PASS — the warnings ledger stayed inside its redirect")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
