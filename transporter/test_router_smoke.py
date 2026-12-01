#!/usr/bin/env python3
"""Offline smoke test for transporter_router.py via fastapi TestClient.

Exercises: stations list/create/status, source upload (base64), chats
listing, parse, block GET/PUT, emit plan/apply (gated), reports, and the
501 box-side stubs. Uses a synthetic OWUI export and a mock donor .af built
to the proven donor shape (system-head-only, 18-key message template,
llm_config.context_window, 4 labeled blocks). NOT a substitute for the
box E2E — this proves the ROUTER's plumbing, not the import.
"""
from __future__ import annotations

import base64
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

KIT = Path(__file__).resolve().parent
sys.path.insert(0, str(KIT))

import station as station_mod                      # noqa: E402
import transporter_router                          # noqa: E402
from transporter_router import create_transporter_router  # noqa: E402

BEING = "router-test"
FAILS: list[str] = []


def check(cond: bool, label: str) -> None:
    print(("  ok   " if cond else "  FAIL ") + label)
    if not cond:
        FAILS.append(label)


def synthetic_owui_export() -> list[dict]:
    base = 1700000000
    msgs, prev = {}, None
    order = []
    for i in range(8):
        mid = f"m{i}"
        role = "user" if i % 2 == 0 else "assistant"
        node = {"id": mid, "parentId": prev, "childrenIds": [],
                "role": role, "content": f"synthetic turn {i}",
                "timestamp": base + i * 10}
        if role == "assistant":
            node["model"] = "qwen3:32b"
        if prev is not None:
            msgs[prev]["childrenIds"].append(mid)
        msgs[mid] = node
        order.append(mid)
        prev = mid
    return [{"title": "Router Synthetic", "chat": {
        "title": "Router Synthetic",
        "history": {"currentId": order[-1], "messages": msgs}}}]


def mock_donor() -> dict:
    """Donor matching the proven shape: one agent, system-head-only message
    stream, 18-key message objects, in_context ids, context_window, blocks."""
    keys18 = {
        "id": "message-0", "content": [{"type": "text",
                                        "text": "donor system prompt",
                                        "signature": None}],
        "created_at": "2026-06-12T00:00:00+00:00", "role": "system",
        "model": None, "otid": str(uuid.uuid4()), "name": None,
        "sender_id": None, "group_id": None, "batch_item_id": None,
        "tool_call_id": None, "tool_calls": None,
        "approval_request_id": None, "approve": None, "denial_reason": None,
        "tool_returns": [], "approvals": [], "type": "message",
    }
    blocks = [{"label": lab, "value": f"placeholder {lab}", "limit": lim}
              for lab, lim in (("persona", 2000), ("human", 2000),
                               ("self_state", 3000), ("threads", 4000))]
    return {"agents": [{
        "name": "donor", "messages": [keys18],
        "in_context_message_ids": ["message-0"],
        "llm_config": {"context_window": 32000},
        "blocks": blocks,
    }], "blocks": blocks}


def main() -> int:
    # The test station lives in a temporary folder, never in the real
    # stations tree: 'router-test' is a legal being name, and this test used
    # to delete stations/router-test/ there before every run.
    scratch = Path(tempfile.mkdtemp(prefix="router-smoke-"))
    saved = (station_mod.STATIONS_ROOT, transporter_router.STATIONS_ROOT)
    station_mod.STATIONS_ROOT = scratch / "stations"
    transporter_router.STATIONS_ROOT = scratch / "stations"
    try:
        return _run_smoke()
    finally:
        station_mod.STATIONS_ROOT, transporter_router.STATIONS_ROOT = saved
        shutil.rmtree(scratch, ignore_errors=True)


def _run_smoke() -> int:
    app = FastAPI()
    app.include_router(create_transporter_router(),
                       prefix="/api/transporter")
    c = TestClient(app)
    P = "/api/transporter"

    print("— stations —")
    r = c.get(f"{P}/stations")
    check(r.status_code == 200, "GET /stations 200")
    r = c.post(f"{P}/stations/create", json={"being": "Bad Name!"})
    check(r.status_code == 400, "create rejects invalid name")
    r = c.post(f"{P}/stations/create", json={"being": BEING})
    check(r.status_code == 200 and r.json()["ok"], "create station")
    r = c.post(f"{P}/stations/create", json={"being": BEING})
    check(r.status_code == 409, "duplicate create → 409")
    r = c.get(f"{P}/stations/{BEING}")
    check(r.status_code == 200 and
          r.json()["blocks"]["self_state"]["state"] == "authored",
          "status: seeded self_state reads as authored scaffold")

    print("— source upload —")
    export = synthetic_owui_export()
    b64 = base64.b64encode(json.dumps(export).encode()).decode()
    r = c.post(f"{P}/stations/{BEING}/source",
               json={"filename": "../evil.json", "content_b64": b64})
    check(r.status_code == 400, "traversal filename rejected")
    r = c.post(f"{P}/stations/{BEING}/source",
               json={"filename": "export.json", "content_b64": "not-b64!!"})
    check(r.status_code == 400, "bad base64 rejected")
    r = c.post(f"{P}/stations/{BEING}/source",
               json={"filename": "export.json", "content_b64": b64})
    check(r.status_code == 200 and "sha256" in r.json(), "upload OK + hash")

    print("— chats listing —")
    r = c.post(f"{P}/stations/{BEING}/chats",
               json={"source_file": "export.json", "provider": "openwebui"})
    ok = r.status_code == 200 and r.json()["chats"][0]["messages"] == 8
    check(ok, "chats listing counts 8 messages")
    r = c.post(f"{P}/stations/{BEING}/chats",
               json={"source_file": "export.json", "provider": "weird"})
    check(r.status_code == 400, "bad provider rejected")

    print("— parse —")
    r = c.post(f"{P}/stations/{BEING}/parse", json={
        "source_file": "export.json", "provider": "openwebui",
        "window": 10, "remainder": "present-not-in-context"})
    j = r.json()
    check(r.status_code == 200 and j["kept"] == 8, "parse keeps 8 turns")
    check(j.get("intermediate_sha256") and j.get("report_file"),
          "parse report carries hash + report file")
    check("synthetic turn" not in json.dumps(
        {k: v for k, v in j.items() if k != "stdout"}),
        "no corpus text in parse response")
    r = c.get(f"{P}/stations/{BEING}")
    check(r.json()["intermediate"].get("export") == "export.json",
          "status names the export file the history was parsed from")

    print("— blocks —")
    r = c.get(f"{P}/stations/{BEING}/blocks")
    check(r.status_code == 200 and
          r.json()["blocks"]["threads"]["chars"] > 0, "blocks GET")
    r = c.put(f"{P}/stations/{BEING}/blocks/persona",
              json={"text": "I am the router test being."})
    check(r.status_code == 200 and r.json()["warning"] is None,
          "persona PUT under limit")
    r = c.put(f"{P}/stations/{BEING}/blocks/persona",
              json={"text": "x" * 2500})
    check(r.status_code == 200 and r.json()["warning"], "over-limit warns")
    r = c.put(f"{P}/stations/{BEING}/blocks/nope", json={"text": "x"})
    check(r.status_code == 400, "unknown label rejected")
    # restore a sane persona for the emit
    c.put(f"{P}/stations/{BEING}/blocks/persona",
          json={"text": "I am the router test being."})

    print("— emit plan/apply —")
    r = c.post(f"{P}/stations/{BEING}/emit/plan", json={})
    j = r.json()
    check(r.status_code == 200 and not j["ready"] and
          any("donor" in p for p in j["problems"]),
          "plan flags missing donor")
    donor_path = (station_mod.STATIONS_ROOT / BEING / "donor"
                  / "fresh-donor.af")
    donor_path.write_text(json.dumps(mock_donor(), indent=2),
                          encoding="utf-8")
    r = c.post(f"{P}/stations/{BEING}/emit/plan", json={})
    j = r.json()
    check(r.status_code == 200 and j["ready"] and
          j["confirm_phrase_required"] == f"EMIT {BEING}",
          "plan ready with donor; phrase stated")
    r = c.post(f"{P}/stations/{BEING}/emit/apply",
               json={"confirm_phrase": "EMIT wrong"})
    check(r.status_code == 403, "wrong phrase → 403")
    r = c.post(f"{P}/stations/{BEING}/emit/apply",
               json={"confirm_phrase": f"EMIT {BEING}", "window": 10})
    j = r.json()
    check(r.status_code == 200 and j.get("ok"), "emit apply OK")
    check(j.get("out_sha256") and j.get("backend_report"),
          "emit result carries out hash + backend report")
    check(any(f["name"] == f"{BEING}-warmstart.af" for f in j["read_back"]),
          "read-back shows the warm-start in out/")

    # Verify the emitted .af honors the proven mechanics (spot checks).
    af = json.loads((station_mod.STATIONS_ROOT / BEING / "out"
                     / f"{BEING}-warmstart.af").read_text(encoding="utf-8"))
    agent = af["agents"][0]
    ids = [m["id"] for m in agent["messages"]]
    check(ids == [f"message-{i}" for i in range(len(ids))],
          "emitted ids are file-local message-<int>, renumbered")
    check(agent["messages"][0]["role"] == "system",
          "system head stays first")
    icm = agent["in_context_message_ids"]
    check(icm[0] == "message-0" and len(icm) == 1 + 8,
          "in-context = system head + live tail (window 10 ≥ 8 turns)")
    blocks_vals = {b["label"]: b["value"] for b in agent["blocks"]}
    check(blocks_vals["persona"] == "I am the router test being.",
          "authored persona landed in the donor block")
    check(blocks_vals["human"] == "placeholder human",
          "empty human draft kept the donor placeholder")

    print("— reports + stubs —")
    r = c.get(f"{P}/stations/{BEING}/reports")
    names = [x["name"] for x in r.json()["reports"]]
    check(any(n.startswith("emit-") for n in names) and
          any(n.startswith("parse-") for n in names),
          "reports list has parse + emit")
    for step in ("donor/provision", "trust-check", "rehearse",
                 "movein/plan", "movein/apply"):
        r = c.post(f"{P}/stations/{BEING}/{step}")
        check(r.status_code == 501 and r.json()["wired"] is False,
              f"{step} → honest 501 stub")

    print()
    if FAILS:
        print(f"ROUTER SMOKE: {len(FAILS)} FAILURE(S)")
        return 1
    print("ROUTER SMOKE: ALL GREEN")
    return 0


if __name__ == "__main__":
    sys.exit(main())
