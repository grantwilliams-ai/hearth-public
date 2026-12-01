#!/usr/bin/env python3
"""Probe — the voice error probe is hermetic about deployment configuration.

Sol's review of Stream V (2026-10-10, LOW): probe_voice_error_redaction_units.py
imported `server` bare, so it inherited the ambient troubleshooting switch
(HEARTH_RAW_ERROR_DIAGNOSTICS). With that switch on, the app boundary
legitimately logs its raw line and the probe's S4 check failed for a reason that
has nothing to do with the voice paths.

This file runs the voice probe in a CHILD process with the switch deliberately
ON in the child's environment, and asserts the child still passes. Bounded: one
child, 120 s timeout, no network, no speech. It reads no .env file itself.

Runner: .venv/bin/python probes/probe_voice_probe_hermetic_units.py
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
TARGET = REPO / "probes" / "probe_voice_error_redaction_units.py"

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        _failures.append(name)


def main() -> int:
    print("Probe — voice error probe ignores an ambient diagnostics switch")
    env = dict(os.environ)
    env["HEARTH_RAW_ERROR_DIAGNOSTICS"] = "1"
    try:
        r = subprocess.run([sys.executable, str(TARGET)], env=env, cwd=str(REPO),
                           capture_output=True, text=True, timeout=120)
        rc, out = r.returncode, (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        rc, out = -1, "timed out"
    lines = [l for l in out.splitlines() if "FAIL" in l or "PASSED" in l]
    tail = lines[-1] if lines else ""
    check("V1 the voice probe passes with HEARTH_RAW_ERROR_DIAGNOSTICS=1 in its "
          "environment (the probe pins the switch off itself)",
          rc == 0, f"rc={rc} last line={tail!r}")
    print()
    if _failures:
        print(f"{len(_failures)} FAILED")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
