#!/usr/bin/env python3
"""Probe — PRIV-001 Lounge ID/value redaction (hermetic unit checks).

Locks the contract of the PRIV-001 fix: the ordinary Lounge RESPONSE surfaces
(GET /api/agents, GET /api/beings) must carry NO raw Letta agent_id and NO block
VALUE prose — name + block METADATA only (AGENTS.md §2.1). The per-being care
panel (GET /api/memory) deliberately KEEPS block values and is NOT exercised
here. The REQUEST models are re-keyed from agent_id to being NAME (with converse
keeping an optional agent_id for the trusted Telegram bridge).

Hermetic: imports server.py and calls its pure response-shaping helpers
(_agent_to_summary, _block_metadata, _being_row) on FAKE agent/block objects.
No live Letta, no Hearth process, no /mnt/vault writes, no network. (server's
module-level Letta client is constructed lazily and never called here.)

Run:
    python probes/probe_priv001_lounge_id_redaction_units.py

Mirrors the standalone idiom of probes/probe_model_favorites_units.py — a
_record() PASS/FAIL accumulator and sys.exit(0/1).

Cases:
  P01 _agent_to_summary drops the raw agent_id; keeps name + model handles
  P02 _block_metadata drops the value; keeps label/limit/chars_used/read_only
  P03 _being_row is name + archived only (no agent_id/id); archived flag correct
  P04 assembled /api/agents row (summary + metadata blocks) leaks no id/value
  P05 assembled /api/beings list leaks no agent_id
  P06 ConverseRequest: being-only OK, agent_id-only OK (bridge), both OK
  P07 MemoryUpdateRequest / ModelUpdateRequest are being-keyed (no agent_id field)
  P08 leak scan — no secret agent_id and no block-value prose in any shaped output
  P09-P11 (P2-S8) the history rows (/api/history, and the profile threads'
      shaping behind /api/profiles/history and /enter) carry NO raw Letta
      message id: the `id` field stays, holding a stable opaque 16-hex key —
      the same key on every read, distinct per message, and the same on both
      surfaces (the converse stream's message_id is pinned to the same key in
      scripts/test_converse_spine.py case MK)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE / "fixtures"))

from hermetic_env import synthetic_env_files  # noqa: E402

# Importing server runs its .env.letta loader: serve it from the synthetic,
# exact-path fixture, so this probe neither needs nor reads the real file.
with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402 — lazy Letta client; helpers are pure


# Sentinels that must NEVER appear in a shaped Lounge response.
SECRET_AGENT_ID = "agent-SECRET-DO-NOT-LEAK-0001"
SECRET_BLOCK_ID = "block-SECRET-DO-NOT-LEAK-0002"
SECRET_VALUE = "PRIVATE persona prose — must not leak via the bulk listing."

_results: list[tuple[str, bool, str]] = []
_shaped_blobs: list[str] = []   # collected for the P08 cross-cutting leak scan


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


class _FakeAgent:
    """Stands in for a letta_client agent object: carries a raw id (which must
    be dropped) plus the model_dump() the summary helper reads."""

    def __init__(self, agent_id: str, name: str) -> None:
        self.id = agent_id
        self.name = name

    def model_dump(self, mode: str | None = None) -> dict:
        return {
            "llm_config": {"handle": "ollama/mistral-small:24b"},
            "embedding_config": {"embedding_model": "ollama/mxbai-embed-large"},
        }


def _fake_block(label: str, value: str, *, read_only: bool = False) -> dict:
    """Shape a block exactly as server._blocks_for would (value INCLUDED) so the
    metadata projection is tested against the real upstream shape."""
    return {
        "label": label,
        "value": value,
        "limit": 2000,
        "chars_used": len(value),
        "read_only": read_only,
    }


def run() -> None:
    # P01 — _agent_to_summary drops the raw agent_id
    agent = _FakeAgent(SECRET_AGENT_ID, "aria")
    summary = server._agent_to_summary(agent)
    blob = json.dumps(summary)
    _shaped_blobs.append(blob)
    _record(
        "P01 _agent_to_summary drops agent_id, keeps name+models",
        "id" not in summary
        and "agent_id" not in summary
        and SECRET_AGENT_ID not in blob
        and summary.get("name") == "aria"
        and summary.get("chat_model") == "ollama/mistral-small:24b"
        and summary.get("embedding_model") == "ollama/mxbai-embed-large",
        f"summary={summary}",
    )

    # P02 — _block_metadata drops the value
    full = _fake_block("persona", SECRET_VALUE)
    meta = server._block_metadata(full)
    blob = json.dumps(meta)
    _shaped_blobs.append(blob)
    _record(
        "P02 _block_metadata drops value, keeps metadata",
        "value" not in meta
        and SECRET_VALUE not in blob
        and meta.get("label") == "persona"
        and meta.get("limit") == 2000
        and meta.get("chars_used") == len(SECRET_VALUE)
        and meta.get("read_only") is False,
        f"meta={meta}",
    )

    # P03 — _being_row is name + archived only
    row_active = server._being_row("aria", "active")
    row_arch = server._being_row("zed", "archived")
    blob = json.dumps([row_active, row_arch])
    _shaped_blobs.append(blob)
    _record(
        "P03 _being_row is name+archived only",
        set(row_active.keys()) == {"name", "archived"}
        and "agent_id" not in row_active
        and "id" not in row_active
        and row_active == {"name": "aria", "archived": False}
        and row_arch == {"name": "zed", "archived": True},
        f"active={row_active} archived={row_arch}",
    )

    # P04 — assembled /api/agents row: summary + metadata-only blocks
    blocks = [
        _fake_block("persona", SECRET_VALUE),
        _fake_block("human", "Name: Steward."),
        _fake_block("self_state", "compass text", read_only=True),
    ]
    agents_row = server._agent_to_summary(agent)
    agents_row["blocks"] = [server._block_metadata(b) for b in blocks]
    blob = json.dumps(agents_row)
    _shaped_blobs.append(blob)
    no_values = all("value" not in b for b in agents_row["blocks"])
    _record(
        "P04 /api/agents row: no id, no block values",
        SECRET_AGENT_ID not in blob
        and SECRET_VALUE not in blob
        and "id" not in agents_row
        and no_values
        and len(agents_row["blocks"]) == 3,
        f"blocks={agents_row['blocks']}",
    )

    # P05 — assembled /api/beings list
    beings = [
        server._being_row("aria", "active"),
        server._being_row("zed", "archived"),
        server._being_row("hearth-probe-01", "probe"),
    ]
    blob = json.dumps(beings)
    _shaped_blobs.append(blob)
    _record(
        "P05 /api/beings list: no agent_id anywhere",
        SECRET_AGENT_ID not in blob
        and all("agent_id" not in r and "id" not in r for r in beings)
        and beings[2] == {"name": "hearth-probe-01", "archived": False},
        f"rows={beings}",
    )

    # P06 — ConverseRequest accepts name-only, bridge agent_id-only, or both
    r_name = server.ConverseRequest(being="aria", message="hi")
    r_bridge = server.ConverseRequest(agent_id=SECRET_AGENT_ID, message="hi")
    r_both = server.ConverseRequest(being="aria", agent_id=SECRET_AGENT_ID, message="hi")
    _record(
        "P06 ConverseRequest: being-only / bridge id-only / both",
        r_name.being == "aria" and r_name.agent_id is None
        and r_bridge.being is None and r_bridge.agent_id == SECRET_AGENT_ID
        and r_both.being == "aria" and r_both.agent_id == SECRET_AGENT_ID,
        f"name={r_name.being!r} bridge={r_bridge.agent_id is not None}",
    )

    # P07 — memory/model request models are being-keyed (no agent_id field)
    mem = server.MemoryUpdateRequest(being="aria", label="persona", value="x")
    mod = server.ModelUpdateRequest(being="aria", model="ollama/x")
    mem_fields = set(server.MemoryUpdateRequest.model_fields.keys())
    mod_fields = set(server.ModelUpdateRequest.model_fields.keys())
    _record(
        "P07 Memory/Model request models are being-keyed",
        "agent_id" not in mem_fields and "being" in mem_fields
        and "agent_id" not in mod_fields and "being" in mod_fields
        and mem.being == "aria" and mod.being == "aria",
        f"mem_fields={sorted(mem_fields)} mod_fields={sorted(mod_fields)}",
    )

    # P08 — cross-cutting leak scan over everything shaped above
    forbidden = [SECRET_AGENT_ID, SECRET_BLOCK_ID, SECRET_VALUE]
    leaks = [(needle, b) for b in _shaped_blobs for needle in forbidden if needle in b]
    _record(
        "P08 leak scan: no agent_id/block_id/value in any shaped output",
        not leaks,
        f"leaks={[(n, b[:40]) for n, b in leaks[:2]]}",
    )

    run_message_keys()


# ── P2-S8: history rows carry an opaque message key, never the Letta id ──────
SECRET_MSG_A = "message-SECRET-S8-aaaa-1111-2222-333333333333"
SECRET_MSG_B = "message-SECRET-S8-bbbb-4444-5555-666666666666"


def _msg(mid: str, kind: str, text: str, second: int):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    return SimpleNamespace(id=mid, message_type=kind, content=text,
                           date=datetime(2026, 10, 8, 12, 0, second,
                                         tzinfo=timezone.utc))


def run_message_keys() -> None:
    import re
    rows = [_msg(SECRET_MSG_A, "user_message", "hello", 1),
            _msg(SECRET_MSG_B, "assistant_message", "hi there", 2)]
    # The profile threads' shaping (/api/profiles/history and /enter).
    shaped = server._shape_thread_messages(list(rows), None, 200)
    shaped_blob = json.dumps(shaped, default=str)
    ids = [r.get("id") for r in shaped]
    _record(
        "P09 profile-thread rows (/api/profiles/history, /enter): no raw Letta "
        "message id; each row keeps an `id` that is an opaque 16-hex key",
        SECRET_MSG_A not in shaped_blob and SECRET_MSG_B not in shaped_blob
        and len(ids) == 2 and all(isinstance(i, str)
                                  and re.fullmatch(r"[0-9a-f]{16}", i) for i in ids),
        f"ids={ids}",
    )
    # The same id gives the same key every time (a reload finds the same row),
    # and two ids never share one.
    again = [r.get("id") for r in server._shape_thread_messages(list(rows), None, 200)]
    _record(
        "P10 the key is STABLE (same id -> same key on every read) and distinct",
        again == ids and len(set(ids)) == 2,
        f"first={ids} again={again}",
    )
    # /api/history, through the route itself.
    from unittest import mock
    from fastapi.testclient import TestClient
    with mock.patch.object(server, "_resolve_agent_id", lambda b: SECRET_AGENT_ID), \
            mock.patch.object(server, "_resolve_primary", lambda b: {
                "mode": "implicit", "conversation_key": "implicit",
                "profile_key": None, "label": "Primary Conversation",
                "conversation_id": None}), \
            mock.patch.object(server.conversation_history, "list_visible_messages",
                              lambda *a, **k: list(rows)), \
            mock.patch.object(server, "_shared_images_load", lambda b: []):
        r = TestClient(server.app).get("/api/history", params={"being": "aria"})
    hist = r.json() if r.status_code == 200 else []
    _record(
        "P11 GET /api/history: no raw Letta message id anywhere; its keys are the "
        "profile shaping's keys for the same messages",
        r.status_code == 200 and SECRET_MSG_A not in r.text
        and SECRET_MSG_B not in r.text and SECRET_AGENT_ID not in r.text
        and [row.get("id") for row in hist] == ids,
        f"status={r.status_code} ids={[row.get('id') for row in hist]}",
    )


def main() -> int:
    print("Probe — PRIV-001 Lounge ID/value redaction (hermetic units)")
    _record("P00 server was imported against the synthetic .env.letta (the real "
            "file never read)", _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked,
            f"served={_ENV_FIXTURE.served} blocked={_ENV_FIXTURE.blocked}")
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
