#!/usr/bin/env python3
"""Probe — move-in legibility units (PLAN_04 / A-4 donor freshness).

Hermetic: exercises transporter/backend_af.py's count_donor_turns +
freshness_warning on synthetic donor JSON in a tmp dir. No Letta, no station
tree, no network — pure JSON parsing and string logic (the live rehearse-path
demonstrations are a separate, explicitly-authorized box session per the plan).

Run:
    python probes/probe_movein_legibility_units.py

Cases:
  D01 fresh 0-turn donor (system head only) -> (1, 0); no warning in drop mode
  D02 donor with 2 prior non-system turns   -> (1, 2); drop-mode warning
      carries the count; after-mode stays quiet (turns kept deliberately)
  D03 malformed donors (not JSON / no agents / two agents / messages not a
      list) -> ValueError, never a crash-through
  D04 counts only — the helper's return carries no message content
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
TRANSPORTER = REPO / "transporter"
sys.path.insert(0, str(TRANSPORTER))

import backend_af  # noqa: E402  (sys.path adjusted above)

_results: list[tuple[str, bool, str]] = []

SECRET_TURN = "the being's private words — must never surface"


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


def _write_af(tmp: Path, name: str, doc) -> Path:
    p = tmp / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def run() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        fresh = _write_af(tmp, "fresh.af", {"agents": [{
            "messages": [{"role": "system", "content": "head"}]}]})
        turned = _write_af(tmp, "turned.af", {"agents": [{
            "messages": [
                {"role": "system", "content": "head"},
                {"role": "user", "content": SECRET_TURN},
                {"role": "assistant", "content": SECRET_TURN},
            ]}]})

        # ── D01 — fresh donor: (1, 0); drop mode quiet ───────────────────────
        counts = backend_af.count_donor_turns(fresh)
        w = backend_af.freshness_warning("drop", counts[1])
        _record("D01 fresh 0-turn donor -> (1, 0), no drop warning",
                counts == (1, 0) and w is None,
                f"counts={counts} warning={w!r}")

        # ── D02 — turned donor: warning carries the count; 'after' quiet ─────
        counts = backend_af.count_donor_turns(turned)
        w_drop = backend_af.freshness_warning("drop", counts[1])
        w_after = backend_af.freshness_warning("after", counts[1])
        _record("D02 2-turn donor -> (1, 2); drop warns with count; after quiet",
                counts == (1, 2)
                and isinstance(w_drop, str) and "2" in w_drop
                and "dropped" in w_drop
                and w_after is None,
                f"counts={counts} drop={w_drop!r} after={w_after!r}")

        # ── D03 — malformed donors -> ValueError ─────────────────────────────
        not_json = tmp / "broken.af"
        not_json.write_text("{ nope", encoding="utf-8")
        no_agents = _write_af(tmp, "noagents.af", {"agents": []})
        two_agents = _write_af(tmp, "two.af", {"agents": [{}, {}]})
        bad_msgs = _write_af(tmp, "badmsgs.af",
                             {"agents": [{"messages": "not-a-list"}]})
        missing = tmp / "missing.af"
        outcomes = []
        for p in (not_json, no_agents, two_agents, bad_msgs, missing):
            try:
                backend_af.count_donor_turns(p)
                outcomes.append("no-raise")
            except ValueError:
                outcomes.append("ValueError")
            except Exception as e:  # any other escape is a fail
                outcomes.append(type(e).__name__)
        _record("D03 malformed donors -> ValueError (all five shapes)",
                outcomes == ["ValueError"] * 5, f"outcomes={outcomes}")

        # ── D04 — counts only: no content in the readout or warning ──────────
        counts = backend_af.count_donor_turns(turned)
        w_drop = backend_af.freshness_warning("drop", counts[1]) or ""
        _record("D04 readout carries counts only, never message content",
                SECRET_TURN not in repr(counts) and SECRET_TURN not in w_drop,
                "clean")


def main() -> int:
    print("Probe — move-in legibility units (donor freshness, A-4)")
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
