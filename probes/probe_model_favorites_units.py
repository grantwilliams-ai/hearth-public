#!/usr/bin/env python3
"""Probe — per-being model-favorites routes (GET/POST /agents/{name}/model-favorites).

Exercises the favorites pair on scripts/manage_router via a FastAPI TestClient
over create_manage_router(beings_root=tmp, probes_root=tmp, client=<stub>). No
Letta, no real entity, no /mnt/vault writes — fixtures are resolved as PROBES
(a tmp probes_root/<name>.yaml carrying an agent_id), which is the branch of
_resolve() that honors the overridable probes_root. being_config.BEINGS_ROOT is
also patched to the tmp tree so the being-branch of _resolve() can't reach the
real /mnt/vault/beings and the run stays hermetic.

Run:
    python probes/probe_model_favorites_units.py

Authored fresh (no committed threshold-prompts test suite exists to clone);
mirrors probes/probe_snapshot_gate.py's standalone idiom — a _record() PASS/FAIL
accumulator and sys.exit(0/1).

Cases:
  M01 missing-read -> {favorites: [], exists: False}
  M02 POST->GET round-trip
  M03 per-name isolation (no cross-being contamination)
  M04 corrupt JSON       -> fail-safe empty
  M05 non-dict JSON      -> fail-safe empty
  M06 non-list favorites -> fail-safe empty
  M07 over-count  -> 422, no handle echoed, prior file bytes unchanged
  M08 over-handle-length -> 422, no handle echoed
  M09 at-cap count boundary (exactly 64) accepted
  M10 at-cap handle-length boundary (exactly 256 chars) accepted
  M11 bad name -> 400 (GET + POST)
  M12 unknown name -> 404 (GET)
  M13 unknown name -> 404 (POST)
  M14 non-string list items dropped
  M15 dedup preserves first-seen order
  M16 POST response count == deduped length
  M17 missing `favorites` field -> empty save (count 0), GET exists True
  M18 leak scan — no path / agent_id / handle substring in 422 or 500 bodies
"""

from __future__ import annotations

import json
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
PROBE = "hearth-probe-favtest-a"
PROBE_B = "hearth-probe-favtest-b"

_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


def _fixture_probe(probes_root: Path, name: str) -> None:
    """Write a tmp probe manifest so _resolve()'s probe branch finds an
    agent_id under the overridable probes_root."""
    probes_root.mkdir(parents=True, exist_ok=True)
    (probes_root / f"{name}.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "status": "probe",
                        "agent_id": AGENT_ID, "name": name}),
        encoding="utf-8",
    )


def _fav_path(beings_root: Path, name: str) -> Path:
    return beings_root / name / "Steward" / "model_favorites.json"


def _client(tmp: Path) -> TestClient:
    beings_root = tmp / "beings"
    probes_root = tmp / "probes"
    beings_root.mkdir(parents=True, exist_ok=True)
    _fixture_probe(probes_root, PROBE)
    _fixture_probe(probes_root, PROBE_B)
    router = manage_router.create_manage_router(
        client=object(),                 # never called by the favorites routes
        beings_root=beings_root,
        probes_root=probes_root,
    )
    app = FastAPI()
    app.include_router(router, prefix="/api/manage")
    return TestClient(app)


def _get(c: TestClient, name: str):
    return c.get(f"/api/manage/agents/{name}/model-favorites")


def _post(c: TestClient, name: str, favorites):
    return c.post(f"/api/manage/agents/{name}/model-favorites",
                  json={"favorites": favorites})


# Body strings that must NEVER appear in an error response.
_LEAK_NEEDLES: list[str] = []


def run() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root):
            c = _client(tmp)

            # M01 — missing read -> empty
            r = _get(c, PROBE)
            d = r.json()
            _record("M01 missing-read -> empty",
                    r.status_code == 200 and d.get("favorites") == []
                    and d.get("exists") is False,
                    f"status={r.status_code} body={d}")

            # M02 — round-trip
            r = _post(c, PROBE, ["openai/gpt-x", "ollama/mistral"])
            d2 = _get(c, PROBE).json()
            _record("M02 POST->GET round-trip",
                    r.status_code == 200
                    and d2.get("favorites") == ["openai/gpt-x", "ollama/mistral"]
                    and d2.get("exists") is True,
                    f"post={r.status_code} get={d2}")

            # M03 — per-name isolation
            db = _get(c, PROBE_B).json()
            _record("M03 per-name isolation",
                    db.get("favorites") == [] and db.get("exists") is False,
                    f"B body={db}")

            # M04 — corrupt JSON -> empty
            p = _fav_path(beings_root, PROBE)
            p.write_text("{not json at all", encoding="utf-8")
            d = _get(c, PROBE).json()
            _record("M04 corrupt JSON -> empty",
                    d.get("favorites") == [] and d.get("exists") is False, str(d))

            # M05 — non-dict JSON -> empty
            p.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
            d = _get(c, PROBE).json()
            _record("M05 non-dict JSON -> empty",
                    d.get("favorites") == [] and d.get("exists") is False, str(d))

            # M06 — non-list favorites -> empty
            p.write_text(json.dumps({"favorites": "nope"}), encoding="utf-8")
            d = _get(c, PROBE).json()
            _record("M06 non-list favorites -> empty",
                    d.get("favorites") == [] and d.get("exists") is False, str(d))

            # M07 — over-count -> 422, no echo, prior file bytes unchanged
            _post(c, PROBE, ["keep-1", "keep-2"])          # known-good file
            before = _fav_path(beings_root, PROBE).read_bytes()
            big = [f"m{i}" for i in range(65)]             # 65 > 64
            r = _post(c, PROBE, big)
            body = r.text
            after = _fav_path(beings_root, PROBE).read_bytes()
            no_echo = not any(h in body for h in big)
            _record("M07 over-count -> 422, no-echo, file unchanged",
                    r.status_code == 422 and "64" in body and no_echo
                    and before == after,
                    f"status={r.status_code} unchanged={before == after}")
            _LEAK_NEEDLES.append(body)

            # M08 — over-handle-length -> 422, no echo
            long_handle = "x" * 257                        # 257 > 256
            r = _post(c, PROBE, [long_handle])
            body = r.text
            _record("M08 over-handle-length -> 422, no-echo",
                    r.status_code == 422 and "256" in body
                    and long_handle not in body,
                    f"status={r.status_code}")
            _LEAK_NEEDLES.append(body)

            # M09 — at-cap count boundary (exactly 64) accepted
            cap_list = [f"c{i}" for i in range(64)]
            r = _post(c, PROBE, cap_list)
            d = _get(c, PROBE).json()
            _record("M09 at-cap count (64) accepted",
                    r.status_code == 200 and r.json().get("count") == 64
                    and d.get("favorites") == cap_list,
                    f"status={r.status_code} count={r.json().get('count')}")

            # M10 — at-cap handle-length boundary (exactly 256) accepted
            h256 = "y" * 256
            r = _post(c, PROBE, [h256])
            d = _get(c, PROBE).json()
            _record("M10 at-cap handle len (256) accepted",
                    r.status_code == 200 and d.get("favorites") == [h256],
                    f"status={r.status_code}")

            # M11 — bad name -> 400 (GET + POST). A dot is path-safe but fails
            # _safe_name/_NAME_OK, so it reaches the handler and 400s.
            rg = _get(c, "bad.name")
            rp = _post(c, "bad.name", [])
            _record("M11 bad name -> 400 (GET+POST)",
                    rg.status_code == 400 and rp.status_code == 400,
                    f"get={rg.status_code} post={rp.status_code}")

            # M12 — unknown name -> 404 (GET)
            r = _get(c, "hearth-probe-nope-zzz")
            _record("M12 unknown name -> 404 (GET)", r.status_code == 404,
                    f"status={r.status_code}")

            # M13 — unknown name -> 404 (POST)
            r = _post(c, "hearth-probe-nope-zzz", [])
            _record("M13 unknown name -> 404 (POST)", r.status_code == 404,
                    f"status={r.status_code}")

            # M14 — non-string list items dropped
            _post(c, PROBE_B, ["a", 1, "b", None, True, "c"])
            d = _get(c, PROBE_B).json()
            _record("M14 non-string items dropped",
                    d.get("favorites") == ["a", "b", "c"], str(d.get("favorites")))

            # M15 — dedup preserves first-seen order
            _post(c, PROBE_B, ["b", "a", "b", "c", "a"])
            d = _get(c, PROBE_B).json()
            _record("M15 dedup preserves order",
                    d.get("favorites") == ["b", "a", "c"], str(d.get("favorites")))

            # M16 — POST response count == deduped length
            r = _post(c, PROBE_B, ["x", "x", "y", "z", "z"])
            _record("M16 POST count == deduped length",
                    r.json().get("count") == 3, f"count={r.json().get('count')}")

            # M17 — missing `favorites` field -> empty save, GET exists True
            r = c.post(f"/api/manage/agents/{PROBE_B}/model-favorites", json={})
            d = _get(c, PROBE_B).json()
            _record("M17 missing field -> empty save",
                    r.status_code == 200 and r.json().get("count") == 0
                    and d.get("favorites") == [] and d.get("exists") is True,
                    f"status={r.status_code} get={d}")

            # M18a — force a 500 (write path broken: a regular FILE where the
            # being dir must be) and confirm a generic, leak-free body.
            broken = "hearth-probe-favtest-c"
            _fixture_probe(tmp / "probes", broken)
            (beings_root / broken).parent.mkdir(parents=True, exist_ok=True)
            (beings_root / broken).write_text("x", encoding="utf-8")  # blocks mkdir
            r = _post(c, broken, ["whatever-SENTINEL"])
            body500 = r.text
            _record("M18a write failure -> 500 generic, no-echo",
                    r.status_code == 500 and "whatever-SENTINEL" not in body500,
                    f"status={r.status_code}")
            _LEAK_NEEDLES.append(body500)

            # M18 — leak scan across the collected error bodies: no filesystem
            # path, no agent_id, no over-cap handle should appear anywhere.
            forbidden = [str(beings_root), str(tmp), AGENT_ID,
                         "model_favorites.json", "x" * 257]
            leaked = [(n, f) for f in forbidden for n in _LEAK_NEEDLES if f in n]
            _record("M18 leak scan (no path/agent_id/handle in errors)",
                    not leaked, f"leaks={leaked[:2]}")


def main() -> int:
    print("Probe — model-favorites routes (GET/POST /agents/{name}/model-favorites)")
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
