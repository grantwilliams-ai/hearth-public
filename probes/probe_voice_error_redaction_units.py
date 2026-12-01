#!/usr/bin/env python3
"""Probe — GPT-NEW-011: the Voicebox (TTS/STT) error envelope must not leak
provider diagnostics to the client or into a being-content-bearing log.

server.tts_synthesize / stt_transcribe each have two failure branches:
  - httpx.HTTPStatusError -> the client HTTPException detail embedded up to 300
    chars of the PROVIDER RESPONSE BODY (for TTS the request carries the being's
    speech text, which a provider may echo — a §2.1 leak);
  - httpx.RequestError -> the detail embedded the raw exception {e}, which for a
    connection error exposes the internal engine URL/host.
And the /api/tts SSE error path forwarded str(e.detail) / str(e) to the browser.

This probe locks the redacted contract (ERROR ENVELOPE ONLY — synthesis/audio/
voice-identity are byte-untouched): the client detail + the SSE message are a
FIXED generic string (+ the upstream status number, which is safe); no provider
body, no raw exception text, no internal URL. Server-side logging is metadata
only (upstream status + exception TYPE), never the being's content.

HERMETIC + SAFE: httpx.AsyncClient is faked so NO real TTS/STT engine, network,
or audio path is touched; the audio cache read is stubbed to a miss; the being's
"speech" and the provider "body" are UNIQUE sentinels asserted absent from the
client surface (and the body sentinel absent from the log). No /mnt/vault write.
Modeled on probe_err_a_converse_error_redaction_units.py.

Cases (each asserted RED on current code, GREEN after the fix):
  T1/T2  tts_synthesize HTTPStatusError / RequestError: sentinel absent from the
         client detail; detail is the fixed generic message; status preserved;
         the log has status+type but NOT the sentinel.
  T3/T4  stt_transcribe HTTPStatusError / RequestError: same.
  S1     /api/tts SSE, upstream error path: the SSE error message is generic; the
         provider-body sentinel never reaches the browser.
  S2     /api/tts SSE, unexpected-error path (R09, 2026-10-10): str(e) and the
         spoken sentence reach neither the browser nor the log; the browser gets
         the fixed sentence + a ref, the log ONE bounded line under that ref.
  S3     the HTTPException branch is unchanged (positive control).

Runner: .venv/bin/python probes/probe_voice_error_redaction_units.py
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import sys
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

sys.path.append(str(REPO / "probes" / "fixtures"))
from hermetic_env import synthetic_env_files  # noqa: E402

# Importing server runs its .env.letta loader (and config's .env reader): serve
# both from the synthetic exact-path fixture, so this probe neither needs nor
# reads the real configuration, and pin the troubleshooting switch OFF there
# (.env.letta's value wins over the process environment) so an ambient
# HEARTH_RAW_ERROR_DIAGNOSTICS=1 cannot change what the checks below observe.
# S2f still turns the switch on explicitly, for its own drive only.
with synthetic_env_files(REPO, {
        "LETTA_BASE_URL": "http://127.0.0.1:9",
        "LETTA_SERVER_PASSWORD": "probe-synthetic-placeholder",
        "HEARTH_RAW_ERROR_DIAGNOSTICS": "0"}):
    import server  # noqa: E402 — lazy Letta client; never called on this path
import error_surface  # noqa: E402
import httpx   # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# The being's speech reaching TTS, and the provider body that echoes it, and the
# internal engine URL a connection error would expose — none may reach the client
# surface; the body/URL may not reach the log.
BEING_SPEECH = "BEING-SPEECH-SENTINEL-please-do-not-leak-my-words"
BODY_SENTINEL = "PROVIDER-BODY-SENTINEL-echoing-" + BEING_SPEECH
URL_SENTINEL = "http://internal-voice-host-SENTINEL-9001"

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


class _CapturingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(self.format(record))
        except Exception:
            pass


class _FakeAsyncClient:
    """Stands in for httpx.AsyncClient — NEVER networks. `mode` selects the
    failure the branch under test must handle."""
    def __init__(self, mode: str):
        self._mode = mode

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **kw):
        req = httpx.Request("POST", url)
        if self._mode == "request_error":
            # RequestError whose str() carries the internal URL/host sentinel.
            raise httpx.ConnectError(
                f"[Errno 111] Connection refused to {URL_SENTINEL}", request=req)
        # http_status: a real 5xx response whose raise_for_status() raises
        # HTTPStatusError with .response.text == the provider-body sentinel.
        return httpx.Response(502, text=BODY_SENTINEL, request=req)


@contextlib.contextmanager
def _faked(mode: str):
    """Fake the provider transport + stub the audio cache to a miss + capture the
    server logger. Yields the captured-log list."""
    cap = _CapturingHandler()
    cap.setFormatter(logging.Formatter("%(message)s"))
    server.logger.addHandler(cap)
    prev = server.logger.level
    server.logger.setLevel(logging.DEBUG)
    patches = [
        mock.patch.object(server.httpx, "AsyncClient",
                          lambda *a, **k: _FakeAsyncClient(mode)),
        mock.patch.object(server.cache, "get", lambda key: None),  # force a miss
    ]
    try:
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            yield cap.records
    finally:
        server.logger.removeHandler(cap)
        server.logger.setLevel(prev)


def _call(coro_factory, mode: str):
    """Run an async voice call under the fake transport; return
    (detail, status_code, logs) from the raised HTTPException (or (None,None,logs))."""
    with _faked(mode) as logs:
        try:
            asyncio.run(coro_factory())
            return None, None, logs
        except HTTPException as e:
            return str(e.detail), e.status_code, list(logs)


def _assert_branch(tag: str, detail, status, logs, *, sentinel: str,
                   want_status: int, kind: str):
    leaked = detail is not None and sentinel in detail
    generic = detail is not None and detail in (
        "the voice service returned an error",
        "the voice service is unreachable")
    check(f"{tag}: sentinel absent from client detail (RED leaks it)",
          detail is not None and not leaked, f"detail={detail!r}")
    check(f"{tag}: detail is the fixed generic message",
          generic, f"detail={detail!r}")
    check(f"{tag}: upstream status {want_status} preserved",
          status == want_status, f"status={status}")
    check(f"{tag}: log has the metadata (status/type), not the sentinel",
          all(sentinel not in r for r in logs)
          and any(kind in r for r in logs),
          f"logs={logs}")


def run() -> None:
    # ── T1/T2 — tts_synthesize ──────────────────────────────────────────────
    d, s, lg = _call(
        lambda: server.tts_synthesize(text=BEING_SPEECH, voice="v",
                                      model="m", tts_url="http://fake"),
        "http_status")
    _assert_branch("T1 tts/HTTPStatusError", d, s, lg,
                   sentinel=BODY_SENTINEL, want_status=502, kind="TTS engine HTTP")

    d, s, lg = _call(
        lambda: server.tts_synthesize(text=BEING_SPEECH, voice="v",
                                      model="m", tts_url="http://fake"),
        "request_error")
    _assert_branch("T2 tts/RequestError", d, s, lg,
                   sentinel=URL_SENTINEL, want_status=502, kind="TTS engine unreachable")

    # ── T3/T4 — stt_transcribe ──────────────────────────────────────────────
    d, s, lg = _call(
        lambda: server.stt_transcribe(audio_bytes=b"\x00\x01", filename="a.webm",
                                      content_type="audio/webm"),
        "http_status")
    _assert_branch("T3 stt/HTTPStatusError", d, s, lg,
                   sentinel=BODY_SENTINEL, want_status=502, kind="STT engine HTTP")

    d, s, lg = _call(
        lambda: server.stt_transcribe(audio_bytes=b"\x00\x01", filename="a.webm",
                                      content_type="audio/webm"),
        "request_error")
    _assert_branch("T4 stt/RequestError", d, s, lg,
                   sentinel=URL_SENTINEL, want_status=502, kind="STT engine unreachable")

    # ── S1 — /api/tts SSE, upstream error path (real tts_synthesize) ─────────
    _profiles = [{"key": "voiceprobe", "voice": "v", "tts_url": "http://fake",
                  "model": "m"}]
    with _faked("http_status"), \
            mock.patch.object(server.config, "PROFILES", _profiles):
        client = TestClient(server.app)
        r = client.post("/api/tts", json={"text": "one two three.",
                                          "profile_key": "voiceprobe"})
        body_s1 = r.text
    check("S1 SSE upstream error -> provider body sentinel NOT in the browser body",
          BODY_SENTINEL not in body_s1 and "\"type\": \"error\"" in body_s1
          and "the voice service returned an error" in body_s1,
          f"body={body_s1[-200:]!r}")

    # ── S2 — /api/tts SSE, unexpected-error path (tts_synthesize raises) ─────
    # R09: the exception text AND the sentence being spoken are sentinels; the
    # browser gets the fixed sentence + a short ref, the log gets ONE bounded
    # metadata line under the same ref (stage, type) — no text, no traceback.
    SSE_EXC_SENTINEL = "UNEXPECTED-EXC-SENTINEL-internal-detail-42"
    SPOKEN = "SPOKEN-SENTENCE-SENTINEL-quiet-private-words."

    async def _boom_tts(*a, **k):
        raise RuntimeError(f"boom: {SSE_EXC_SENTINEL} while voicing {SPOKEN}")

    def _s2(raw_diagnostics: bool):
        prev_raw = error_surface.raw_diagnostics_enabled()
        error_surface.set_raw_diagnostics(raw_diagnostics)
        try:
            with _faked("http_status") as logs, \
                    mock.patch.object(server, "tts_synthesize", _boom_tts), \
                    mock.patch.object(server.config, "PROFILES", _profiles):
                client = TestClient(server.app)
                r = client.post("/api/tts", json={"text": SPOKEN,
                                                  "profile_key": "voiceprobe"})
                return r.text, list(logs)
        finally:
            error_surface.set_raw_diagnostics(prev_raw)

    body_s2, log_s2 = _s2(False)
    joined = "\n".join(log_s2)
    check("S2 SSE unexpected error -> str(e) sentinel NOT in the browser body",
          SSE_EXC_SENTINEL not in body_s2 and "\"type\": \"error\"" in body_s2
          and "voice synthesis failed" in body_s2,
          f"body={body_s2[-200:]!r}")
    check("S2a the browser body never carries the spoken sentence in an error",
          SPOKEN not in body_s2.split("\"type\": \"error\"")[-1],
          f"body={body_s2[-200:]!r}")
    m = re.search(r"voice synthesis failed \(ref: ([0-9a-f]{8})\)", body_s2)
    ref = m.group(1) if m else None
    check("S2b the error message is the fixed sentence + an 8-hex ref",
          ref is not None, f"body={body_s2[-200:]!r}")
    check("S2c neither the exception text nor the spoken sentence is in any log "
          "record (RED logs both via logger.exception)",
          SSE_EXC_SENTINEL not in joined and "SPOKEN-SENTENCE" not in joined
          and "boom:" not in joined, f"logs={log_s2}")
    meta = [r for r in log_s2 if ref and f"ref={ref}" in r]
    check("S2d exactly ONE bounded line carries the same ref, with stage=tts and "
          "the exception type",
          len(meta) == 1 and "stage=tts" in meta[0] and "type=RuntimeError" in meta[0]
          and "\n" not in meta[0], f"meta={meta}")
    check("S2e no traceback record (nothing multi-line, no exc_info) in the log",
          not any("Traceback" in r for r in log_s2)
          and all("\n" not in r for r in log_s2), f"logs={log_s2}")

    body_s4, log_s4 = _s2(True)
    check("S2f the raw-diagnostics knob ON: still no exception text or spoken "
          "sentence in the log or the body (voice is never raw)",
          SSE_EXC_SENTINEL not in "\n".join(log_s4)
          and "SPOKEN-SENTENCE" not in "\n".join(log_s4)
          and SSE_EXC_SENTINEL not in body_s4,
          f"logs={log_s4}")

    # ── S3 — a deliberate HTTPException from tts_synthesize is unchanged ─────
    async def _http_tts(*a, **k):
        raise HTTPException(status_code=502, detail=f"x {SSE_EXC_SENTINEL}")

    with mock.patch.object(server, "tts_synthesize", _http_tts), \
            mock.patch.object(server.config, "PROFILES", _profiles):
        r = TestClient(server.app).post("/api/tts", json={
            "text": "one two three.", "profile_key": "voiceprobe"})
    check("S3 the HTTPException branch still answers its fixed generic sentence "
          "(positive control, unchanged)",
          SSE_EXC_SENTINEL not in r.text
          and "the voice service returned an error" in r.text, f"body={r.text[-160:]!r}")


    # ── S4 — /api/stt, unexpected error (already safe: the app-level boundary) ─
    # Not changed by R09; pinned so the sweep's "already safe" claim is proven.
    async def _boom_stt(*a, **k):
        raise RuntimeError(f"stt boom: {SSE_EXC_SENTINEL} heard {SPOKEN}")

    with _faked("http_status") as logs_s4, \
            mock.patch.object(server, "stt_transcribe", _boom_stt):
        r = TestClient(server.app, raise_server_exceptions=False).post(
            "/api/stt", files={"audio": ("a.webm", b"\x00\x01", "audio/webm")})
        joined_s4 = "\n".join(logs_s4)
    check("S4 /api/stt unexpected error: a 500 with fixed text + ref; neither the "
          "exception text nor the heard words in the body or the log",
          r.status_code == 500 and "(ref: " in r.text
          and SSE_EXC_SENTINEL not in r.text and "SPOKEN-SENTENCE" not in r.text
          and SSE_EXC_SENTINEL not in joined_s4
          and "SPOKEN-SENTENCE" not in joined_s4,
          f"status={r.status_code} body={r.text[:160]!r} logs={logs_s4}")


def main() -> int:
    print("Probe — GPT-NEW-011 Voicebox error-envelope redaction")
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
