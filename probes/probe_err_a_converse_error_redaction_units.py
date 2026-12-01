#!/usr/bin/env python3
"""Probe — ERR-A: the converse SSE error path must not leak raw exception text.

Locks the contract of the ERR-A fix: when the /api/converse streaming turn fails,
the SSE `error` event sent to the browser carries ONLY a stable safe message + a
short reference token — never str(e)/repr(e) (which can carry Letta agent/run IDs,
provider response bodies, or internal detail). The server log carries the SAME
token for operator correlation — since OCT-04 with the stage, the exception type
and a bounded stack only, never the exception text; the raw detail is logged
only when HEARTH_RAW_ERROR_DIAGNOSTICS is deliberately switched on. The SSE
envelope keeps the same fields, while the canonical turn_result remains the
only terminal frame.

Hermetic: imports server.py and drives the real converse endpoint over a FastAPI
TestClient with the prelude helpers stubbed and `stream_message` patched to raise
an exception whose text embeds a fake-agent-id SENTINEL. No live Letta, no
provider call, no network, no /mnt/vault writes (server's module-level Letta
client is never called — temporal grounding is skipped and stream_message is
replaced). Mirrors the redaction-probe idiom of probe_priv001/priv002.

Cases:
  E01 _public_error(e) / error_surface.public_error(e, "converse"): stable
      message + 8-hex ref; never echoes the exception
  E02 drive converse -> the SSE error event content is the safe message + a ref
  E03 the raw exception text / SENTINEL never appears anywhere in the SSE body
  E04 the error envelope shape is unchanged and nonterminal (O2-05 adds only a
      category slug and its fixed sentence, both from the server's own table)
  E05a the SAME ref is in the server log, the SENTINEL is NOT (OCT-04 default)
  E05b with HEARTH_RAW_ERROR_DIAGNOSTICS on, the SENTINEL IS logged under the
       same ref — and still never reaches the SSE body
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE / "fixtures"))

from hermetic_env import synthetic_env_files  # noqa: E402

# Importing server runs its .env.letta loader: serve it from a synthetic,
# exact-path fixture so this probe neither needs nor reads the real
# configuration (checked in E00).
with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402 — lazy Letta client; never called on this path
import error_surface  # noqa: E402 — scripts/, the moved helper + the opt-in flag

# server builds its converse-path standing-note reader on the Steward's LIVE
# notes file; the turns driven here would read it. This probe is about error
# text, so it runs without notes (a hermetic file reads nothing in the house).
server._CONVERSE_NOTES = None

from fastapi.testclient import TestClient  # noqa: E402

# A fake Letta-identifier-shaped sentinel the raw exception carries; it must NEVER
# reach the browser.
SENTINEL = "agent-LEAK-SENTINEL-9f9f9f9f9f run-DEADBEEFCAFE"
FAKE_AGENT_ID = "agent-also-secret-0001"
REF_RE = re.compile(r"\(ref: ([0-9a-f]{8})\)")

_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {case}" + (f" — {detail}" if detail else ""))


class _FakeLock:
    """Mimics the per-agent asyncio.Lock surface converse uses: locked() +
    awaitable acquire() + release()."""
    def __init__(self) -> None:
        self._locked = False

    def locked(self) -> bool:
        return self._locked

    async def acquire(self) -> bool:
        self._locked = True
        return True

    def release(self) -> None:
        self._locked = False


def _boom_stream(*args, **kwargs):
    """Patched stream_message: an async generator that raises a sentinel-bearing
    exception the moment it is iterated (the in-stream failure ERR-A guards)."""
    async def _gen():
        raise RuntimeError(f"Letta dispatch failed: {SENTINEL}")
        yield {}  # pragma: no cover — marks this an async generator
    return _gen()


class _CapturingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(self.format(record))
        except Exception:
            pass


def _drive_converse(raw: bool = False) -> tuple[str, list[str]]:
    """Drive /api/converse with an injected in-stream failure. Returns
    (sse_body, captured_log_lines). raw=True switches the opt-in
    HEARTH_RAW_ERROR_DIAGNOSTICS line on for this drive only."""
    cap = _CapturingHandler()
    cap.setFormatter(logging.Formatter("%(message)s"))
    server.logger.addHandler(cap)
    prev_level = server.logger.level
    server.logger.setLevel(logging.DEBUG)
    prev_raw = error_surface.raw_diagnostics_enabled()
    error_surface.set_raw_diagnostics(raw)
    try:
        with tempfile.TemporaryDirectory() as td:
            turn_store = server.TurnStore(Path(td) / "turns.sqlite3")
            patches = [
                mock.patch.object(server, "_resolve_agent_id",
                                  lambda being: FAKE_AGENT_ID),
                mock.patch.object(server, "_resolve_primary", lambda being: {
                    "mode": "implicit", "conversation_key": "implicit",
                    "profile_key": None, "label": "Primary Conversation",
                    "conversation_id": None,
                }),
                mock.patch.object(server, "_turn_store", lambda: turn_store),
                mock.patch.object(server, "_archived_agent_ids", lambda: set()),
                mock.patch.object(server, "_get_lock", lambda aid: _FakeLock()),
                mock.patch.object(server, "_input_policy_for_agent",
                                  lambda aid: {"threshold": None, "mode": "allow"}),
                mock.patch.object(server, "stream_message", _boom_stream),
                mock.patch.object(server.oc, "set_floor", lambda *a, **k: None),
                mock.patch.object(server.oc, "lease_busy", lambda *a, **k: False),
                mock.patch.object(server.oc, "turn_lease",
                                  lambda *a, **k: contextlib.nullcontext()),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                client = TestClient(server.app)
                resp = client.post("/api/converse", json={
                    "being": "anya", "message": "hello",
                    "skip_temporal_gap_note": True})
                body = resp.text
    finally:
        server.logger.removeHandler(cap)
        server.logger.setLevel(prev_level)
        error_surface.set_raw_diagnostics(prev_raw)
    return body, cap.records


def _error_event(body: str) -> dict | None:
    for chunk in body.split("\n\n"):
        line = chunk.strip()
        if not line.startswith("data: "):
            continue
        try:
            obj = json.loads(line[len("data: "):])
        except json.JSONDecodeError:
            continue
        if obj.get("event_type") == "error":
            return obj
    return None


def run() -> None:
    # E01 — the helper itself: the moved error_surface.public_error and the
    # server-side alias every existing caller uses give the same answer.
    msg, ref = server._public_error(RuntimeError(SENTINEL))
    msg2, ref2 = error_surface.public_error(RuntimeError(SENTINEL), "converse")
    _record("E01 _public_error / public_error(e, 'converse'): stable msg + "
            "8-hex ref, no exception echo",
            msg == msg2 == "internal error during turn"
            and bool(re.fullmatch(r"[0-9a-f]{8}", ref))
            and bool(re.fullmatch(r"[0-9a-f]{8}", ref2))
            and SENTINEL not in msg and "RuntimeError" not in msg,
            f"msg={msg!r} ref={ref!r}")

    body, logs = _drive_converse()
    evt = _error_event(body)

    # E02 — the SSE error event carries the safe message + a ref token.
    content = (evt or {}).get("content", "")
    m = REF_RE.search(content)
    _record("E02 converse SSE error -> safe message + ref token",
            evt is not None and content.startswith("internal error during turn")
            and m is not None,
            f"content={content!r}")

    # E03 — no raw exception text / sentinel anywhere in the SSE body.
    _record("E03 raw exception text / SENTINEL absent from SSE body",
            SENTINEL not in body and "RuntimeError" not in body
            and "Letta dispatch failed" not in body,
            f"sentinel_in_body={SENTINEL in body}")

    # E04 — the error frame retains its shape but cannot terminate the turn;
    # the following canonical turn_result owns completion.
    # O2-05 added exactly two fields, both fixed strings from the server's own
    # table (never exception text): a category slug and its plain sentence.
    _record("E04 error envelope shape unchanged (plus the O2-05 category and "
            "its fixed sentence) and nonterminal",
            evt is not None and set(evt.keys()) == {
                "event_type", "content", "delta", "message_id", "is_complete",
                "category", "explanation"}
            and evt["event_type"] == "error" and evt["delta"] is None
            and evt["message_id"] is None and evt["is_complete"] is False
            and evt["category"] in server.TURN_FAILURE_CATEGORIES
            and evt["explanation"]
            == server.TURN_FAILURE_CATEGORIES[evt["category"]],
            f"keys={sorted(evt.keys()) if evt else None}")

    # E05a — OCT-04: the server log carries the SAME ref (operator correlation)
    # but NOT the exception text — a provider body can quote private content.
    ref_tok = m.group(1) if m else None
    sentinel_logged = any(SENTINEL in r for r in logs)
    ref_logged = any(ref_tok and ref_tok in r for r in logs)
    _record("E05a the same ref is in the server log; the SENTINEL is not",
            ref_tok is not None and ref_logged and not sentinel_logged,
            f"ref={ref_tok} sentinel_logged={sentinel_logged} ref_logged={ref_logged}")

    # E05b — the deliberate troubleshooting switch: with
    # HEARTH_RAW_ERROR_DIAGNOSTICS on, the raw detail IS logged under the same
    # ref — and the SSE body is exactly as clean as before.
    body_r, logs_r = _drive_converse(raw=True)
    m_r = REF_RE.search((_error_event(body_r) or {}).get("content", ""))
    ref_r = m_r.group(1) if m_r else None
    _record("E05b flag on: the SENTINEL is logged under the same ref, never "
            "in the SSE body",
            ref_r is not None and SENTINEL not in body_r
            and any(ref_r in r and SENTINEL in r for r in logs_r),
            f"ref={ref_r} sentinel_in_body={SENTINEL in body_r}")


def main() -> int:
    print("Probe — ERR-A converse SSE error redaction")
    _record("E00 server was imported through the synthetic config fixture — "
            ".env.letta served synthetically, no real .env* file opened",
            _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked
            and server.LETTA_BASE_URL == "http://127.0.0.1:9",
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
