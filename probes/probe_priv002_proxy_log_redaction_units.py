#!/usr/bin/env python3
"""Probe — PRIV-002 Letta-proxy log redaction (hermetic unit checks).

Locks the contract of the PRIV-002 fix: letta_proxy.py NEVER logs a raw Letta
agent_id or conversation_id (AGENTS.md §2.1). Where an agent_id is in hand the
proxy logs the being NAME (via the injected lease.resolve_being reverse map);
where there's no name (a conversation_id, or an unresolvable agent) it logs a
redacted token. URL paths are scrubbed of id-like segments before logging.

Hermetic: imports letta_proxy (self-contained — no server.py/being_config), and
exercises the redaction WITHOUT a live Letta:
  - the pure module helpers _safe_path / _redact directly;
  - the BLOCK-405 catch-all (no upstream call) via a FastAPI TestClient, to prove
    request.url.path id segments are scrubbed;
  - the PATCH system-prompt refusal (returns 403 BEFORE any upstream forward) via
    TestClient with a fake resolve_being, to prove the agent_id label resolves to
    the being NAME when known and to a redacted token when unknown.

A capturing log handler records every emitted message; assertions confirm no raw
sentinel id/cid appears (the being name is allowed).

Run:
    python probes/probe_priv002_proxy_log_redaction_units.py

Mirrors the standalone idiom of probes/probe_model_favorites_units.py — a
_record() PASS/FAIL accumulator and sys.exit(0/1).

Cases:
  P01 _redact never returns the raw value ("<redacted>"/"<empty>")
  P02 _safe_path scrubs agent-/block-/conversation- and bare-UUID segments
  P03 BLOCK 405 (GET /v1/blocks/<id>)        -> log scrubs the block id
  P04 BLOCK 405 (DELETE /v1/conversations/<cid>) -> log scrubs the conversation id
  P05 PATCH {"system":..} known agent         -> log shows being NAME, not agent_id
  P06 PATCH {"system":..} unknown agent        -> log shows <redacted>, not agent_id
  P07 leak scan — no raw sentinel id/cid in ANY captured log line
"""

from __future__ import annotations

import asyncio
import logging
import sys
import types
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))

import letta_proxy  # noqa: E402 — self-contained; no live Letta
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


# Sentinels that must NEVER appear in a log line (all match _ID_LIKE).
SENTINEL_AGENT = "agent-11111111-2222-3333-4444-555555555555"     # resolve_being -> "wren"
UNKNOWN_AGENT = "agent-99999999-8888-7777-6666-555555555555"      # resolve_being -> None
SENTINEL_CID = "conversation-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
SENTINEL_BLOCK = "block-12121212-3434-5656-7878-909090909090"
BEING_NAME = "wren"
# SEC-001 made the proxy scoped-by-default; the PATCH-system log paths (P05/P06)
# reach the handler via the Steward override (Bearer == upstream_password). This
# exercises LOG redaction, not scoping — the redaction assertions are unchanged.
STEWARD_PW = "priv002-steward-pw"
_STEWARD_HDR = {"Authorization": f"Bearer {STEWARD_PW}"}

_results: list[tuple[str, bool, str]] = []
_all_log_lines: list[str] = []   # every captured line, for the P07 cross-cutting scan


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


class _Capture(logging.Handler):
    """Records each emitted record's fully-%-formatted message."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        self.lines.append(msg)
        _all_log_lines.append(msg)


def _fake_resolve_being(agent_id):
    """Injected reverse map: known sentinel -> being name; everything else None."""
    return BEING_NAME if agent_id == SENTINEL_AGENT else None


def _build_client() -> tuple[TestClient, _Capture]:
    cap = _Capture()
    proxy_logger = logging.getLogger("hearth.letta_proxy")
    proxy_logger.setLevel(logging.DEBUG)
    proxy_logger.addHandler(cap)

    lease = types.SimpleNamespace(
        resolve_being=_fake_resolve_being,
        set_floor=lambda name: None,
        lease_busy=lambda name: False,
        turn_lease=lambda name, holder, blocking=False: None,
        LeaseBusy=RuntimeError,
    )
    router = letta_proxy.create_letta_proxy_router(
        get_lock=lambda aid: asyncio.Lock(),     # never reached by these paths
        strip_reminders=lambda s: s,
        upstream_base_url="http://127.0.0.1:9",  # never contacted by these paths
        upstream_password=STEWARD_PW,            # also the Steward-override credential
        allowed_agent_ids=None,
        lease=lease,
    )
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), cap


def run() -> None:
    # P01 — _redact never echoes the raw value
    r1 = letta_proxy._redact(SENTINEL_AGENT)
    r2 = letta_proxy._redact("")
    r3 = letta_proxy._redact(None)
    _record(
        "P01 _redact never returns the raw value",
        r1 == "<redacted>" and SENTINEL_AGENT not in r1
        and r2 == "<empty>" and r3 == "<empty>",
        f"redact(id)={r1!r} redact('')={r2!r} redact(None)={r3!r}",
    )

    # P02 — _safe_path scrubs id-like segments
    p_agent = letta_proxy._safe_path(f"/v1/agents/{SENTINEL_AGENT}/recompile")
    p_block = letta_proxy._safe_path(f"/v1/blocks/{SENTINEL_BLOCK}")
    p_uuid = letta_proxy._safe_path("/v1/x/12345678-1234-1234-1234-123456789abc")
    p_plain = letta_proxy._safe_path("/v1/health")
    _record(
        "P02 _safe_path scrubs id/uuid segments",
        SENTINEL_AGENT not in p_agent and "<id>" in p_agent
        and SENTINEL_BLOCK not in p_block and "<id>" in p_block
        and "12345678-1234-1234-1234-123456789abc" not in p_uuid and "<id>" in p_uuid
        and p_plain == "/v1/health",     # nothing to scrub
        f"agent={p_agent} block={p_block} uuid={p_uuid} plain={p_plain}",
    )

    client, cap = _build_client()

    # P03 — BLOCK 405 on a blocks path scrubs the block id
    cap.lines.clear()
    resp = client.get(f"/v1/blocks/{SENTINEL_BLOCK}")
    joined = "\n".join(cap.lines)
    _record(
        "P03 BLOCK 405 scrubs block id in log",
        resp.status_code == 405
        and SENTINEL_BLOCK not in joined and "<id>" in joined,
        f"status={resp.status_code} log={joined!r}",
    )

    # P04 — BLOCK 405 on a conversations path scrubs the conversation id
    cap.lines.clear()
    resp = client.delete(f"/v1/conversations/{SENTINEL_CID}")
    joined = "\n".join(cap.lines)
    _record(
        "P04 BLOCK 405 scrubs conversation id in log",
        resp.status_code == 405
        and SENTINEL_CID not in joined and "<id>" in joined,
        f"status={resp.status_code} log={joined!r}",
    )

    # P05 — PATCH system-refuse: KNOWN agent logs the being NAME, never the id
    cap.lines.clear()
    resp = client.patch(f"/v1/agents/{SENTINEL_AGENT}", json={"system": "pwn"},
                        headers=_STEWARD_HDR)
    joined = "\n".join(cap.lines)
    _record(
        "P05 PATCH system-refuse logs being NAME (known agent)",
        resp.status_code == 403
        and f"being={BEING_NAME}" in joined
        and SENTINEL_AGENT not in joined,
        f"status={resp.status_code} log={joined!r}",
    )

    # P06 — PATCH system-refuse: UNKNOWN agent logs <redacted>, never the id
    cap.lines.clear()
    resp = client.patch(f"/v1/agents/{UNKNOWN_AGENT}", json={"system": "pwn"},
                        headers=_STEWARD_HDR)
    joined = "\n".join(cap.lines)
    _record(
        "P06 PATCH system-refuse redacts unknown agent",
        resp.status_code == 403
        and "<redacted>" in joined
        and UNKNOWN_AGENT not in joined,
        f"status={resp.status_code} log={joined!r}",
    )

    # P07 — cross-cutting leak scan across EVERYTHING captured this run
    forbidden = [SENTINEL_AGENT, UNKNOWN_AGENT, SENTINEL_CID, SENTINEL_BLOCK]
    leaks = [(needle, ln) for ln in _all_log_lines for needle in forbidden if needle in ln]
    _record(
        "P07 leak scan: no raw id/cid in any captured log line",
        not leaks,
        f"leaks={[(n, ln[:50]) for n, ln in leaks[:2]]}",
    )


def main() -> int:
    print("Probe — PRIV-002 Letta-proxy log redaction (hermetic units)")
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
