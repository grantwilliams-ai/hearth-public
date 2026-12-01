#!/usr/bin/env python3
"""Probe — UI-001 large-input-policy contract on scripts/manage_router.

Hermetic backend integration test (no Letta, no real entity, no /mnt/vault
writes): build create_manage_router(...) with a stub client + injected temp
beings_root/probes_root/backups_root and drive it over a FastAPI TestClient.
Mirrors probes/probe_model_favorites_units.py / probe_last_snapshot_match_units.py.

This locks the contract the Well-Being-Center large-input-policy editor depends
on — and would have caught the original route_to_file mismatch (the UI is
data-driven from /plan's selectable_modes; the apply path must accept
route_to_file and reject only warn).

PLAN — GET /agents/<name>/large-input-policy/plan:
  P01 200 read
  P02 selectable_modes INCLUDES allow, block, route_to_file
  P03 warn present in planned_modes and NOT selectable
  P04 route_to_file is NOT listed as a non-selectable planned mode
      (it may appear in planned_modes only as selectable, never blocking the UI)
  P05 threshold_bounds present (min/max)
  P06 eligible_for_live_apply True (stub: live_state ok + active prepared_home)

APPLY — POST /agents/<name>/large-input-policy/apply (gates reachable: the stub
client's retrieve() yields live_state "ok"; manifest status "active" -> lifecycle
"active", purpose_profile "prepared_home"):
  A01 mode=route_to_file + threshold accepted (200, applied, threshold recorded)
  A02 the recorded policy reads back on /plan (effective per-being route_to_file
      at that threshold)
  A03 mode=warn -> 400 (planned, not selectable)
  A04 leak scan — no agent_id in any response body
"""

from __future__ import annotations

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

import being_config       # noqa: E402  (sys.path adjusted above)
import manage_router      # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import yaml  # noqa: E402


AGENT_ID = "agent-SECRET-DO-NOT-LEAK-123"
BEING = "anya"
THRESHOLD = 50_000

_results: list[tuple[str, bool, str]] = []
_LEAK_NEEDLES: list[str] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


class _Agents:
    def retrieve(self, agent_id=None):       # non-None -> live_state "ok"
        return object()

    def list(self):                          # _letta_reachable (unused here)
        return []


class _StubClient:
    def __init__(self) -> None:
        self.agents = _Agents()


def _write_being(beings_root: Path, name: str) -> None:
    """A prepared-home manifest: status 'active' -> lifecycle 'active', so the
    apply lifecycle gate is reachable."""
    beings_root.mkdir(parents=True, exist_ok=True)
    (beings_root / f"{name}.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "status": "active",
                        "agent_id": AGENT_ID, "name": name}),
        encoding="utf-8",
    )


def _client(tmp: Path) -> TestClient:
    beings_root = tmp / "beings"
    probes_root = tmp / "probes"
    backups_root = tmp / "backups"
    _write_being(beings_root, BEING)
    router = manage_router.create_manage_router(
        client=_StubClient(),
        beings_root=beings_root,
        probes_root=probes_root,
        backups_root=backups_root,
    )
    app = FastAPI()
    app.include_router(router, prefix="/api/manage")
    return TestClient(app)


def _plan(c: TestClient, name: str):
    return c.get(f"/api/manage/agents/{name}/large-input-policy/plan")


def _apply(c: TestClient, name: str, mode: str, threshold=None):
    body = {"confirm_name": name, "confirm_phrase": f"INPUT POLICY {name}",
            "mode": mode}
    if threshold is not None:
        body["threshold"] = threshold
    return c.post(f"/api/manage/agents/{name}/large-input-policy/apply", json=body)


def run() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root):
            c = _client(tmp)

            # ── PLAN contract ─────────────────────────────────────────────
            r = _plan(c, BEING)
            _LEAK_NEEDLES.append(r.text)
            d = r.json() if r.status_code == 200 else {}
            _record("P01 /plan 200", r.status_code == 200, f"status={r.status_code}")

            sel = d.get("selectable_modes") or []
            _record("P02 selectable_modes ⊇ {allow,block,route_to_file}",
                    all(m in sel for m in ("allow", "block", "route_to_file")),
                    f"selectable_modes={sel}")

            planned = d.get("planned_modes") or []
            warn = next((p for p in planned if p.get("mode") == "warn"), None)
            _record("P03 warn planned and NOT selectable",
                    warn is not None and warn.get("selectable") is False,
                    f"planned_modes={planned}")

            rtf_nonselectable = any(
                p.get("mode") == "route_to_file" and p.get("selectable") is False
                for p in planned)
            _record("P04 route_to_file NOT a non-selectable planned mode",
                    not rtf_nonselectable, f"planned_modes={planned}")

            tb = d.get("threshold_bounds") or {}
            _record("P05 threshold_bounds present (min/max)",
                    "min" in tb and "max" in tb, f"threshold_bounds={tb}")

            _record("P06 eligible_for_live_apply True",
                    d.get("eligible_for_live_apply") is True,
                    f"blocking={d.get('blocking_reasons')}")

            # ── APPLY: route_to_file accepted + recorded ──────────────────
            r = _apply(c, BEING, "route_to_file", THRESHOLD)
            _LEAK_NEEDLES.append(r.text)
            d = r.json() if r.status_code == 200 else {}
            _record("A01 apply route_to_file accepted + records threshold",
                    r.status_code == 200 and d.get("applied") is True
                    and (d.get("requested") or {}).get("mode") == "route_to_file"
                    and (d.get("requested") or {}).get("threshold") == THRESHOLD
                    and (d.get("after") or {}).get("mode") == "route_to_file"
                    and (d.get("after") or {}).get("threshold") == THRESHOLD,
                    f"status={r.status_code} body={d}")

            # A02 — recorded policy reads back on /plan (per-being, not inherited).
            d2 = _plan(c, BEING).json()
            eff = d2.get("effective") or {}
            _record("A02 recorded policy reads back on /plan",
                    d2.get("per_being_set") is True
                    and eff.get("mode") == "route_to_file"
                    and eff.get("mode_source") == "per-being"
                    and eff.get("threshold") == THRESHOLD,
                    f"per_being_set={d2.get('per_being_set')} effective={eff}")

            # ── APPLY: warn rejected (planned, not selectable) ────────────
            r = _apply(c, BEING, "warn", THRESHOLD)
            _LEAK_NEEDLES.append(r.text)
            _record("A03 apply warn -> 400",
                    r.status_code == 400, f"status={r.status_code}")

            # A04 — leak scan: no agent_id anywhere in the collected bodies.
            leaked = [b for b in _LEAK_NEEDLES if AGENT_ID in b]
            _record("A04 leak scan (no agent_id in responses)",
                    not leaked, f"leaks={len(leaked)}")


def main() -> int:
    print("Probe — UI-001 large-input-policy contract (manage_router)")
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
