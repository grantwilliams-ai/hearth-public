#!/usr/bin/env python3
"""Probe — turn-registry units (PLAN_03 Stage A).

Hermetic: exercises scripts/turn_registry.py in-process. No Letta, no server,
no filesystem — the module is stdlib-only metadata (names + holders + seconds).

Run:
    python probes/probe_turn_registry_units.py

Cases:
  T01 begin/snapshot: holder + non-negative running_seconds that grows
  T02 end removes; end on unknown/blank tolerated; begin blank is a no-op
  T03 snapshot is a detached copy and JSON-serializable (health-route shape)
  T04 thread-safety smoke: concurrent begin/end never corrupts or raises
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import turn_registry  # noqa: E402  (sys.path adjusted above)

_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


def run() -> None:
    # ── T01 — begin/snapshot with a growing clock ────────────────────────────
    turn_registry.begin("alpha", "converse")
    s1 = turn_registry.snapshot()
    time.sleep(0.15)
    s2 = turn_registry.snapshot()
    row1 = s1.get("alpha", {})
    row2 = s2.get("alpha", {})
    _record("T01 begin/snapshot: holder + growing running_seconds",
            row1.get("holder") == "converse"
            and isinstance(row1.get("running_seconds"), float)
            and row1["running_seconds"] >= 0.0
            and row2.get("running_seconds", 0) >= row1["running_seconds"],
            f"first={row1} later={row2}")

    # ── T02 — end removes; blank/unknown tolerated ───────────────────────────
    turn_registry.end("alpha")
    gone = "alpha" not in turn_registry.snapshot()
    try:
        turn_registry.end("alpha")            # already gone — idempotent
        turn_registry.end("")                 # blank — no-op
        turn_registry.begin("", "converse")   # blank — no-op
        tolerated = True
    except Exception:
        tolerated = False
    _record("T02 end removes; blank/unknown tolerated",
            gone and tolerated and turn_registry.snapshot() == {},
            f"gone={gone} tolerated={tolerated}")

    # ── T03 — snapshot is a detached, JSON-serializable copy ─────────────────
    turn_registry.begin("beta", "converse")
    snap = turn_registry.snapshot()
    snap["beta"]["holder"] = "tampered"
    snap["gamma"] = {"holder": "injected", "running_seconds": 0.0}
    fresh = turn_registry.snapshot()
    try:
        json.dumps(fresh)
        serializable = True
    except (TypeError, ValueError):
        serializable = False
    _record("T03 snapshot detached + JSON-serializable",
            fresh.get("beta", {}).get("holder") == "converse"
            and "gamma" not in fresh and serializable,
            f"fresh={fresh}")
    turn_registry.end("beta")

    # ── T04 — thread-safety smoke ────────────────────────────────────────────
    errors: list = []

    def churn(name: str) -> None:
        try:
            for _ in range(300):
                turn_registry.begin(name, "converse")
                turn_registry.snapshot()
                turn_registry.end(name)
        except Exception as e:
            errors.append(type(e).__name__)

    threads = [threading.Thread(target=churn, args=(f"b{i}",))
               for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    _record("T04 concurrent begin/snapshot/end: no errors, clean end state",
            not errors and turn_registry.snapshot() == {},
            f"errors={errors} leftover={list(turn_registry.snapshot())}")


def main() -> int:
    print("Probe — turn-registry units (PLAN_03 Stage A)")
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
