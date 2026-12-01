#!/usr/bin/env python3
"""Probe — ERR-B (OCT-04): error responses and diagnostic logs cannot leak
private detail.

The contract (HEARTH_STATE §4; OCTOBER_READINESS_REPORT "OCT 04"): exception
text from the Letta SDK, a model provider, the OS or a subprocess can quote a
memory-block passage or a transcript line, or carry a credential, a raw agent
or run id, or a path inside a being's home. So an ordinary error response
carries a STABLE message plus a short reference token, and the routine log
carries ONE bounded line under that same token (stage, exception type, the
being's NAME, file:line function frames) — never the exception text.
HEARTH_RAW_ERROR_DIAGNOSTICS=1 (off by default) adds a second, deliberate log
line with the raw detail; the wire never carries it. The Hearth's OWN
validation messages still pass (positive controls below).

Hermetic: fake Letta clients and patched helpers. Every failure below is
synthetic and carries the same six sentinels at once (a memory-block passage,
a transcript line, an sk- credential, an agent id, a run id, a path under a
being's home). No live Letta, no provider, no network, no writes outside a
temp dir.

Each driven site asserts: no sentinel in the HTTP/SSE body; no sentinel in any
captured log record with the flag off; a ref in the body AND the same ref in
the log; and (where marked) with the flag on, the detail reaches the log under
that ref and still never the body.

  A  scripts/error_surface.py — the helpers themselves
  B  Lounge block save          POST /api/memory  (save-on-click kept)
  C  Lounge model update        POST /api/agent/model
  D  provisioning               POST /api/manage/probes, /api/manage/beings
  E  a str(e) management route  POST /api/manage/agents/{name}/profiles/rename/apply
  F  the converse stream        POST /api/converse (the SSE error frame)
  G  routes that returned OS / subprocess text: POST /api/session/stop,
     GET /api/session-logs/{being}, POST /api/export/{being}, the Hands launch core
  H  routine log lines with no ref on the wire, which must stay clean too: the
     Letta proxy (upstream connect / mid-stream failure), the Lounge's
     GET /api/agents and GET /api/history, the Hands watcher's two catch-alls

Run: .venv/bin/python probes/probe_err_b_management_error_redaction_units.py
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import io
import traceback
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

import httpx
import yaml

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
from wire_answer import send_plain, turn_post  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE / "fixtures"))

from hermetic_env import synthetic_env_files  # noqa: E402

# Importing server runs its .env.letta loader (and config's .env reader): serve
# both from a synthetic, exact-path fixture so this probe neither needs nor
# reads the real configuration (checked in Z0).
with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402 — lazy Letta client; never called on these paths
# server builds its converse-path standing-note reader on the Steward's LIVE
# notes file; the turns driven here would read it. This probe is about error
# text, so it runs without notes (a hermetic file reads nothing in the house).
server._CONVERSE_NOTES = None
import being_config  # noqa: E402
import conversation_history  # noqa: E402
import letta_proxy  # noqa: E402
import manage_router  # noqa: E402
import provisioner  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

try:  # the module under test (absent on the pre-OCT-04 tree: section A fails)
    import error_surface  # noqa: E402
except ImportError:  # pragma: no cover — the red run
    error_surface = None

# ── the six synthetic sentinels ──────────────────────────────────────────────
AGENT = "agent-5e1f0000-aaaa-4bbb-8ccc-00000000e0b1"
RUN = "run-5e1f0000-dddd-4eee-8fff-00000000e0b2"
CRED = "sk-errbSENTINEL0123456789abcdef"
BLOCK = "SENTINEL-BLOCK-PASSAGE prefers tea to coffee and quiet mornings"
TRANSCRIPT = "SENTINEL-TRANSCRIPT-LINE user: did the parcel arrive today?"
HOME_PATH = "/mnt/vault/beings/errb-home/Chamber/SENTINEL-private-note.md"
NEEDLES = (AGENT, RUN, "5e1f0000", CRED, "errbSENTINEL", BLOCK, "SENTINEL-BLOCK",
           TRANSCRIPT, "SENTINEL-TRANSCRIPT", HOME_PATH, "SENTINEL-private-note")

BEING = "errb-home"
MODEL = "errb/model-a"
WIRE_REF = re.compile(r"\(ref: ([0-9a-f]{8})\)")

_results: list[tuple[str, bool, str]] = []


def check(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {case}"
          + (f" — {detail}" if detail and not ok else ""))


class APIStatusError(Exception):
    """Shaped like an SDK status error: its text quotes what was sent and what
    came back (the real letta_client classes need live response objects)."""


class ValidationError(ValueError):
    """Shaped like pydantic's ValidationError: a ValueError SUBCLASS whose text
    quotes the input it rejected — not the Hearth's own validation sentence."""


def _sentinel_text() -> str:
    return (f"Error code: 500 - {{'detail': 'upstream failed for {AGENT} during "
            f"{RUN}', 'request': {{'block_value': '{BLOCK}', 'messages': "
            f"['{TRANSCRIPT}'], 'headers': {{'Authorization': 'Bearer {CRED}'}}}}, "
            f"'file': '{HOME_PATH}'}}")


def _raise_sentinel(*_a, **_k):
    """Raise the sentinel SDK-shaped error with a chained OS-level cause, the
    way a wrapped transport failure arrives."""
    try:
        raise OSError(13, "Permission denied", HOME_PATH)
    except OSError as inner:
        raise APIStatusError(_sentinel_text()) from inner


def _os_sentinel() -> OSError:
    return OSError(5, _sentinel_text(), HOME_PATH)


def _leaks(text: str) -> list[str]:
    return [n for n in NEEDLES if n in (text or "")]


def _wire_ref(text: str) -> str | None:
    m = WIRE_REF.search(text or "")
    return m.group(1) if m else None


class _Capture(logging.Handler):
    """Every record any logger emits, FORMATTED — so a logger.exception's
    appended traceback (which quotes the exception) is captured too."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception as exc:   # a record that will not format is a finding too
            self.lines.append(f"<unformattable record: {type(exc).__name__}>")


@contextlib.contextmanager
def _captured(raw: bool = False):
    cap = _Capture()
    root = logging.getLogger()
    prev_level = root.level
    prev_raw = error_surface.raw_diagnostics_enabled() if error_surface else False
    root.addHandler(cap)
    root.setLevel(logging.DEBUG)
    if error_surface is not None:
        error_surface.set_raw_diagnostics(raw)
    try:
        yield cap
    finally:
        root.removeHandler(cap)
        root.setLevel(prev_level)
        if error_surface is not None:
            error_surface.set_raw_diagnostics(prev_raw)


def _site(tag: str, body: str, lines: list[str]) -> str | None:
    """The three default-mode assertions every driven site makes."""
    leaked_body = _leaks(body)
    leaked_log = _leaks("\n".join(lines))
    ref = _wire_ref(body)
    check(f"{tag}1 no sentinel in the response body", not leaked_body,
          f"leaked={leaked_body} body={body[:160]!r}")
    check(f"{tag}2 no sentinel in any log record (flag off)", not leaked_log,
          f"leaked={leaked_log}")
    check(f"{tag}3 a ref in the response and the SAME ref in the log",
          ref is not None and any(ref in ln for ln in lines),
          f"ref={ref} log_lines={len(lines)}")
    return ref


def _site_raw(tag: str, body: str, lines: list[str]) -> None:
    """Flag on: the raw detail is in the log under the body's ref; the body is
    exactly as clean as with the flag off."""
    ref = _wire_ref(body)
    check(f"{tag}4 flag on: the detail reaches the LOG under the same ref, "
          "never the body",
          not _leaks(body) and ref is not None
          and any(ref in ln and CRED in ln for ln in lines),
          f"ref={ref} body_leaks={_leaks(body)} "
          f"log_has_detail={any(CRED in ln for ln in lines)}")


# ── A — the module ───────────────────────────────────────────────────────────
def run_a() -> None:
    print("A. scripts/error_surface.py")
    es = error_surface
    if es is None:
        check("A00 scripts/error_surface.py exists and imports", False,
              "module missing")
        return
    log = logging.getLogger("hearth.errb-probe")

    msg, ref = es.public_error(APIStatusError(_sentinel_text()), "converse")
    check("A01 public_error: the converse text is ERR-A's, unchanged, plus an "
          "8-hex ref",
          msg == "internal error during turn"
          and re.fullmatch(r"[0-9a-f]{8}", ref or "") is not None,
          f"msg={msg!r} ref={ref!r}")
    msg2, _ = es.public_error(APIStatusError(_sentinel_text()), "no-such-stage")
    check("A02 an unknown stage gets the generic text; no stage text quotes "
          "anything", msg2 == "internal error"
          and not any(_leaks(m) for m in es.STAGE_MESSAGES.values()),
          f"msg={msg2!r}")

    try:
        _raise_sentinel()
    except APIStatusError as e:
        exc = e
    with _captured() as cap:
        es.log_error(log, "0badc0de", exc, stage="memory_save", being=BEING)
    line = "\n".join(cap.lines)
    check("A03 log_error writes exactly ONE line with the flag off",
          len(cap.lines) == 1, f"lines={len(cap.lines)}")
    check("A04 that line names the ref, stage, being, exception type, cause "
          "type and file:line frames",
          # OSError(13, ...) is instantiated as its PermissionError subclass
          all(s in line for s in ("[ref=0badc0de]", "stage=memory_save",
                                  f"being={BEING}", "APIStatusError",
                                  "cause=PermissionError"))
          and re.search(r"probe_err_b_management_error_redaction_units\.py:"
                        r"\d+ _raise_sentinel", line) is not None,
          f"line={line[:240]!r}")
    check("A05 ... and none of the sentinels (the exception text is never "
          "logged)", not _leaks(line), f"leaked={_leaks(line)}")

    with _captured() as cap:
        es.log_error(log, "0badc0de", exc, stage="memory_save", being=AGENT)
    line = "\n".join(cap.lines)
    check("A06 an id-shaped being argument is redacted, never logged",
          AGENT not in line and "<redacted>" in line, f"line={line[:200]!r}")

    with _captured(raw=True) as cap:
        es.log_error(log, "0badc0de", exc, stage="memory_save", being=BEING)
    check("A07 flag on: a SECOND line carries the raw detail (and its cause) "
          "under the same ref; the first line stays clean",
          len(cap.lines) == 2 and not _leaks(cap.lines[0])
          and "[ref=0badc0de]" in cap.lines[1] and CRED in cap.lines[1]
          and "Permission denied" in cap.lines[1],
          f"lines={len(cap.lines)}")

    def _deep(n: int) -> None:
        if n == 0:
            raise APIStatusError("deep")
        _deep(n - 1)

    try:
        _deep(60)
    except APIStatusError as e:
        deep = e
    summary = es.stack_summary(deep)
    check("A08 the stack summary is bounded (a 60-deep raise keeps at most "
          f"{getattr(es, 'MAX_FRAMES', '?')} frames)",
          summary.count(".py:") <= es.MAX_FRAMES and "…" in summary,
          f"frames={summary.count('.py:')} summary={summary[:160]!r}")

    # Only an explicit Hearth-authored class passes: a PLAIN ValueError is not
    # proof of safe text (the manifest loader wraps parser text in one).
    safe_cls = getattr(es, "SafeValidationError", None)
    safe = (safe_cls("a conversation profile with that label already exists")
            if safe_cls else None)
    check("A09 validation_text: only an explicit SafeValidationError passes; a "
          "plain ValueError, a ValueError subclass or any other type never does",
          safe_cls is not None and es.validation_text(safe) == str(safe)
          and es.validation_text(ValueError(_sentinel_text())) is None
          and es.validation_text(ValidationError(_sentinel_text())) is None
          and es.validation_text(
              UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"))
          is None
          and es.validation_text(APIStatusError(_sentinel_text())) is None,
          f"SafeValidationError={'present' if safe_cls else 'missing'} "
          f"plain_passes={es.validation_text(ValueError('x')) is not None}")
    check("A10 classified(): '<ExceptionType> (ref: <ref>)'",
          es.classified(exc, "0badc0de") == "APIStatusError (ref: 0badc0de)",
          f"got={es.classified(exc, '0badc0de')!r}")

    on = [es.set_raw_diagnostics(v) for v in ("1", "true", "YES", " on ")]
    off = [es.set_raw_diagnostics(v) for v in ("", "0", "no", "off", None, "2")]
    es.set_raw_diagnostics(False)
    check("A11 the opt-in flag turns on only for 1/true/yes/on (off by default)",
          on == [True] * 4 and off == [False] * 6, f"on={on} off={off}")

    class _BadRepr(Exception):
        def __repr__(self) -> str:
            raise RuntimeError("repr failed")

        def __str__(self) -> str:
            raise RuntimeError("str failed")

    raised = None
    with _captured(raw=True) as cap:
        try:
            es.log_error(log, "0badc0de", _BadRepr(), stage="memory_save")
        except Exception as e:   # noqa: BLE001
            raised = e
    check("A12 log_error never raises — not even when the exception's repr and "
          "str raise, flag on",
          raised is None and any("0badc0de" in ln for ln in cap.lines),
          f"raised={type(raised).__name__ if raised else None}")

    # The switch's two sources: .env.letta (server.py's own loader) wins when
    # it sets the knob; otherwise the process environment decides, so a CLI
    # run can turn it on for one run.
    knob = getattr(es, "RAW_DIAGNOSTICS_KNOB", "HEARTH_RAW_ERROR_DIAGNOSTICS")
    configure = getattr(es, "configure_raw_diagnostics", None)
    cases = [   # (.env.letta value, process environment, expected)
        (None, {}, False),             # neither -> off
        (None, {knob: "1"}, True),     # environment only -> on (a CLI run)
        ("", {knob: "1"}, True),       # .env.letta key with no value = not set
        ("0", {knob: "1"}, False),     # both set -> .env.letta wins
        ("1", {knob: "0"}, True),      # both set -> .env.letta wins
    ]
    got = ([configure(v, environ=env) for v, env, _ in cases]
           if configure is not None else "configure_raw_diagnostics missing")
    es.set_raw_diagnostics(False)
    child = subprocess.run(
        [sys.executable, "-c", "import error_surface, sys; "
         "sys.stdout.write(str(error_surface.raw_diagnostics_enabled()))"],
        env={"PATH": os.environ.get("PATH", ""),
             "PYTHONPATH": str(REPO / "scripts"),
             "PYTHONDONTWRITEBYTECODE": "1", knob: "1"},
        capture_output=True, text=True, timeout=60)
    check("A13 the switch falls back to the process environment when .env.letta "
          "does not set it (a CLI process picks it up at import); .env.letta "
          "wins when both are set",
          got == [c[2] for c in cases] and child.stdout.strip() == "True",
          f"got={got} cli_import={child.stdout.strip()!r}")


# ── B — Lounge block save ────────────────────────────────────────────────────
def _drive_memory_save(*, fail_at: str | None, raw: bool = False):
    """fail_at: "update" (the save itself), "list" (the block READ that comes
    first) or None (a good save). The store reflects a write so the route's
    read-back sees what was stored. The lease is a no-op so this probe never
    touches the live lease directory."""
    calls: list[dict] = []
    store = {"value": ""}

    def _update(**kw):
        calls.append(kw)
        if fail_at == "update":
            _raise_sentinel()
        store["value"] = kw.get("value", "")

    def _blocks(aid):
        if fail_at == "list":
            _raise_sentinel()
        return [{"label": "persona", "value": store["value"], "limit": 2000,
                 "chars_used": len(store["value"]), "read_only": False}]

    @contextlib.contextmanager
    def _quiet_lease(*_a, **_k):
        yield

    fake = types.SimpleNamespace(agents=types.SimpleNamespace(
        blocks=types.SimpleNamespace(update=_update)))
    loaded_sha = hashlib.sha256(store["value"].encode("utf-8")).hexdigest()
    with _captured(raw=raw) as cap, contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(server, "client", fake))
        st.enter_context(mock.patch.object(server, "_resolve_agent_id",
                                           lambda b: AGENT))
        st.enter_context(mock.patch.object(server, "_blocks_for", _blocks))
        st.enter_context(mock.patch.object(
            server.oc, "lease_busy", lambda *_a, **_k: False))
        st.enter_context(mock.patch.object(server.oc, "turn_lease", _quiet_lease))
        r = TestClient(server.app, raise_server_exceptions=False).post(
            "/api/memory", json={"being": BEING, "label": "persona",
                                 "value": BLOCK, "loaded_sha": loaded_sha})
    return r, cap.lines, calls


def run_b() -> None:
    print("B. Lounge block save — POST /api/memory")
    r, lines, _ = _drive_memory_save(fail_at="update")
    check("B0 a failed save is still a 500", r.status_code == 500,
          f"status={r.status_code}")
    _site("B", r.text, lines)
    r, lines, _ = _drive_memory_save(fail_at="update", raw=True)
    _site_raw("B", r.text, lines)
    # Codex (HIGH): the block READ that precedes the save sat outside the
    # boundary — an SDK status error there escaped the route.
    r, lines, calls = _drive_memory_save(fail_at="list")
    check("B6 a failed block READ (before any save) answers the memory-save "
          "500 with its stable text, and nothing is written",
          r.status_code == 500
          and "internal error while saving the memory block" in r.text
          and not calls,
          f"status={r.status_code} body={r.text[:120]!r} calls={len(calls)}")
    _site("Bl", r.text, lines)
    r, _lines, calls = _drive_memory_save(fail_at=None)
    check("B5 a save whose digest matches writes the value once "
          "and answers ok",
          r.status_code == 200 and r.json().get("ok") is True
          and r.json().get("chars_used") == len(BLOCK)
          and len(calls) == 1 and calls[0].get("value") == BLOCK,
          f"status={r.status_code} body={r.text[:120]!r}")


# ── C — Lounge model update ──────────────────────────────────────────────────
def _drive_model_update(*, raw: bool = False):
    with _captured(raw=raw) as cap, contextlib.ExitStack() as st:
        # N2-3 adds a best-effort recovery read under the owned lease. Keep
        # that call hermetic too, and exercise its unknown-state failure.
        st.enter_context(mock.patch.object(server, "client", types.SimpleNamespace(
            agents=types.SimpleNamespace(retrieve=_raise_sentinel))))
        st.enter_context(mock.patch.object(server, "_resolve_agent_id",
                                           lambda b: AGENT))
        st.enter_context(mock.patch.object(server, "_archived_agent_ids",
                                           lambda: set()))
        st.enter_context(mock.patch.object(server, "_model_allowlist",
                                           lambda: {MODEL}))
        st.enter_context(mock.patch.object(being_config, "load",
                                           lambda b: {"status": "active"}))
        st.enter_context(mock.patch.object(server, "_snapshot_gate",
                                           lambda *a, **k: (None, None)))
        st.enter_context(mock.patch.object(server, "_get_lock",
                                           lambda aid: asyncio.Lock()))
        st.enter_context(mock.patch.object(server.oc, "lease_busy",
                                           lambda *a, **k: False))
        st.enter_context(mock.patch.object(
            server.oc, "turn_lease", lambda *a, **k: contextlib.nullcontext()))
        st.enter_context(mock.patch.object(server.model_swap,
                                           "two_step_model_swap",
                                           _raise_sentinel))
        # The settlement-owed marker the switch writes before its swap (J3
        # fix round 4) is not what this section tests: recorded as a no-op, so
        # the swap's own error reaches the boundary and nothing touches the
        # real beings root.
        st.enter_context(mock.patch.object(server.model_swap,
                                           "mark_settlement_pending",
                                           lambda *a, **k: None))
        r = TestClient(server.app, raise_server_exceptions=False).post(
            "/api/agent/model", json={"being": BEING, "model": MODEL})
    return r, cap.lines


def run_c() -> None:
    print("C. Lounge model update — POST /api/agent/model")
    r, lines = _drive_model_update()
    body = r.json() if r.headers.get("content-type", "").startswith(
        "application/json") else {}
    check("C0 a failed swap + recovery read is sanitized, with explicit unknown state",
          r.status_code == 500 and set(body) == {"status", "being", "applied",
                  "detail", "model_after", "model_state_unknown", "part", "settlement_owed"}
          and body.get("applied") is False and body.get("model_after") is None
          and body.get("model_state_unknown") is True and body.get("settlement_owed") is True,
          f"status={r.status_code} keys={sorted(body)}")
    _site("C", r.text, lines)
    r, lines = _drive_model_update(raw=True)
    _site_raw("C", r.text, lines)


# ── D — provisioning ─────────────────────────────────────────────────────────
class _ProvClient:
    """Letta-shaped: name lookups come back empty. With fail_at="agent create"
    agents.create raises the sentinel error (the realistic failure: a model
    handle nobody serves); with fail_at="memory blocks" the agent is created
    and the FIRST block create raises instead (a later step)."""

    def __init__(self, fail_at: str = "agent create") -> None:
        self.deleted: list = []
        create = (_raise_sentinel if fail_at == "agent create"
                  else (lambda **k: types.SimpleNamespace(id=AGENT)))
        self.agents = types.SimpleNamespace(
            list=lambda **k: [], create=create,
            delete=lambda **k: self.deleted.append(k.get("agent_id")))
        self.blocks = types.SimpleNamespace(create=_raise_sentinel,
                                            delete=lambda *a, **k: None)
        self.tools = types.SimpleNamespace(list=lambda **k: [])


def _drive_provision(path: str, body: dict, *, raw: bool = False,
                     fail_at: str = "agent create"):
    with tempfile.TemporaryDirectory() as td, _captured(raw=raw) as cap, \
            contextlib.ExitStack() as st:
        tmp = Path(td)
        beings, probes = tmp / "beings", tmp / "probes"
        beings.mkdir()
        probes.mkdir()
        st.enter_context(mock.patch.object(provisioner, "BEINGS_ROOT", beings))
        st.enter_context(mock.patch.object(provisioner, "PROBES_DIR", probes))
        st.enter_context(mock.patch.object(being_config, "BEINGS_ROOT", beings))
        router = manage_router.create_manage_router(
            client=_ProvClient(fail_at), beings_root=beings, probes_root=probes,
            backups_root=tmp / "backups")
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        r = TestClient(app, raise_server_exceptions=False).post(path, json=body)
    return r, cap.lines


def run_d() -> None:
    print("D. provisioning — POST /api/manage/probes and /api/manage/beings")
    probe_body = {"name": "hearth-probe-errb-01", "category": "smoke",
                  "purpose": "error surface check", "model": MODEL}
    being_body = {"name": "errb-home-01", "model": MODEL}
    # The label names WHICH step and WHICH model handle, in the Hearth's own
    # words: the handle is the request's (it appears nowhere in the sentinel
    # exception), the exception itself only by its type.
    def _labelled(step: str) -> str:
        return (rf"{step} failed \(model {re.escape(MODEL)}\): "
                r"APIStatusError \(ref: [0-9a-f]{8}\)")

    for tag, path, body in (("Dp", "/api/manage/probes", probe_body),
                            ("Db", "/api/manage/beings", being_body)):
        r, lines = _drive_provision(path, body)
        err = (r.json() or {}).get("error") if r.status_code in (400, 500) else None
        check(f"{tag}0 a failed provision is still a 500 whose error names the "
              "step and the model handle: 'agent create failed (model <handle>): "
              "<ExceptionType> (ref: <ref>)'",
              r.status_code == 500 and isinstance(err, str)
              and re.fullmatch(_labelled("agent create"), err) is not None,
              f"status={r.status_code} error={str(err)[:120]!r}")
        _site(tag, r.text, lines)
    r, lines = _drive_provision("/api/manage/probes", probe_body,
                                fail_at="memory blocks")
    err = (r.json() or {}).get("error") if r.status_code in (400, 500) else None
    check("Dm0 a LATER step's failure names that step: 'memory blocks failed "
          "(model <handle>): …'",
          r.status_code == 500 and isinstance(err, str)
          and re.fullmatch(_labelled("memory blocks"), err) is not None,
          f"status={r.status_code} error={str(err)[:120]!r}")
    _site("Dm", r.text, lines)
    r, lines = _drive_provision("/api/manage/probes", probe_body, raw=True)
    _site_raw("Dp", r.text, lines)
    r, _ = _drive_provision("/api/manage/probes",
                            dict(probe_body, name="errb-not-a-probe-name"))
    check("D5 a Hearth 'validation:' refusal keeps its words (400)",
          r.status_code == 400 and (r.json() or {}).get("error")
          == "validation: name must match hearth-probe-[a-z0-9-]+",
          f"status={r.status_code} body={r.text[:160]!r}")


# ── E — a management route that passes str(e) ───────────────────────────────
def _drive_rename(exc_factory, *, raw: bool = False):
    with tempfile.TemporaryDirectory() as td, _captured(raw=raw) as cap, \
            contextlib.ExitStack() as st:
        tmp = Path(td)
        beings = tmp / "beings"
        beings.mkdir()
        (beings / f"{BEING}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "agent_id": AGENT,
            "conversation_profiles": [{"key": "k1", "label": "old",
                                       "conversation_id": None,
                                       "model": MODEL}]}), encoding="utf-8")
        st.enter_context(mock.patch.object(being_config, "BEINGS_ROOT", beings))

        def _rename(name, old, new):
            raise exc_factory()

        st.enter_context(mock.patch.object(being_config, "rename_profile",
                                           _rename))
        router = manage_router.create_manage_router(
            client=object(), beings_root=beings, probes_root=tmp / "probes",
            backups_root=tmp / "backups")
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        r = TestClient(app, raise_server_exceptions=False).post(
            f"/api/manage/agents/{BEING}/profiles/rename/apply",
            json={"label": "old", "new_label": "new"})
    return r, cap.lines


def run_e() -> None:
    print("E. a str(e) management route — profile rename")
    foreign = lambda: ValidationError(_sentinel_text())  # noqa: E731
    r, lines = _drive_rename(foreign)
    check("E0 a foreign ValueError is still a 400", r.status_code == 400,
          f"status={r.status_code}")
    _site("E", r.text, lines)
    r, lines = _drive_rename(foreign, raw=True)
    _site_raw("E", r.text, lines)

    # A PLAIN ValueError is not proof of safe text (Codex HIGH): one wrapping
    # foreign content is opaque too.
    r, lines = _drive_rename(lambda: ValueError(_sentinel_text()))
    check("E5 a plain ValueError wrapping foreign content is opaque: no "
          "sentinel in body or log, a ref in both",
          r.status_code == 400 and not _leaks(r.text)
          and not _leaks("\n".join(lines)) and _wire_ref(r.text) is not None
          and any(_wire_ref(r.text) in ln for ln in lines),
          f"status={r.status_code} body={r.text[:160]!r}")

    safe_cls = getattr(error_surface, "SafeValidationError", None)
    sentence = "a conversation profile with that label already exists"
    if safe_cls is not None:
        r, _ = _drive_rename(lambda: safe_cls(sentence))
    check("E6 the Hearth's own validation sentence — raised as the explicit "
          "SafeValidationError — still reaches the Steward word for word",
          safe_cls is not None and r.status_code == 400
          and (r.json() or {}).get("detail") == sentence,
          "SafeValidationError missing" if safe_cls is None
          else f"status={r.status_code} body={r.text[:160]!r}")

    # The real validation sites raise that class, with content-free text: no
    # label (here a sentinel) and no being name in the sentence.
    label = "SENTINEL-LABEL-errb"
    with tempfile.TemporaryDirectory() as td, \
            mock.patch.object(being_config, "BEINGS_ROOT", Path(td)):
        (Path(td) / f"{BEING}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "agent_id": AGENT,
            "conversation_profiles": [
                {"key": "k1", "label": label, "conversation_id": None,
                 "model": MODEL},
                {"key": "k2", "label": "beta", "conversation_id": None,
                 "model": MODEL}],
            "retired_conversations": [
                {"key": "k3", "label": label, "conversation_id": None,
                 "model": MODEL, "retired_at": "2026-10-03T00:00:00Z"}],
        }), encoding="utf-8")
        raised = []
        for call in (
            lambda: being_config.upsert_profile(BEING, label, model=MODEL),
            lambda: being_config.upsert_profile(BEING, "  ", model=MODEL),
            lambda: being_config.rename_profile(BEING, "beta", label),
            lambda: being_config.rename_profile(BEING, "beta", " "),
            lambda: being_config.restore_profile(BEING, label),
            lambda: being_config.update_profile_fields(BEING, "beta", model=""),
        ):
            try:
                call()
                raised.append(None)
            except Exception as e:   # noqa: BLE001 — the type IS the assertion
                raised.append(e)
    check("E7 being_config's validation sites raise SafeValidationError with "
          "content-free text (no label, no being name)",
          safe_cls is not None and len(raised) == 6
          and all(isinstance(e, safe_cls) for e in raised)
          and not any(label in str(e) or BEING in str(e) for e in raised),
          f"raised={[type(e).__name__ if e else None for e in raised]} "
          f"texts={[str(e) for e in raised if e][:2]}")


# ── M — manifest read failures (the loader's own text never crosses) ────────
# A manifest the parser rejects, an undefined YAML alias (the parser QUOTES the
# alias), a rejected schema_version scalar and a rejected schema_version
# mapping (both used to be interpolated with repr) — driven through the REAL
# being_config.load behind POST /api/session/start and POST /api/export.
_MANIFESTS = {
    "an unknown tag": "schema_version: 1\nagent_id: !SENTINEL-TAG-errb x\n",
    "an undefined alias": "schema_version: 1\nnote: *SENTINEL-ALIAS-errb\n",
    "a rejected schema scalar": "schema_version: SENTINEL-SCHEMA-errb\n",
    "a rejected schema mapping": (
        "schema_version:\n  note: SENTINEL-BLOCK-PASSAGE prefers tea\n"),
}
_M_NEEDLES = ("SENTINEL-TAG", "SENTINEL-ALIAS", "SENTINEL-SCHEMA",
              "SENTINEL-BLOCK")


def _m_leaks(text: str) -> list[str]:
    return [n for n in _M_NEEDLES if n in (text or "")]


def _drive_manifest(text: str, *, route: str, raw: bool = False):
    with tempfile.TemporaryDirectory() as td, _captured(raw=raw) as cap, \
            contextlib.ExitStack() as st:
        beings = Path(td) / "beings"
        (beings / BEING / "Memory").mkdir(parents=True)
        (beings / f"{BEING}.yaml").write_text(text, encoding="utf-8")
        st.enter_context(mock.patch.object(being_config, "BEINGS_ROOT", beings))
        tc = TestClient(server.app, raise_server_exceptions=False)
        if route == "session":
            r = tc.post("/api/session/start", json={
                "being": BEING, "opening_prompt": "hello",
                "schedule": [{"model": MODEL, "turns": 1}]})
        else:
            r = tc.post(f"/api/export/{BEING}", json={"mode": "full"})
    return r, cap.lines


def run_m() -> None:
    print("M. manifest read failures — session start and export")
    for i, (what, text) in enumerate(_MANIFESTS.items(), start=1):
        r, lines = _drive_manifest(text, route="session")
        ref = _wire_ref(r.text)
        check(f"M{i} session start on {what}: a 400 with stable text + ref; "
              "nothing from the file in the body or the log",
              r.status_code == 400 and not _m_leaks(r.text)
              and not _m_leaks("\n".join(lines)) and ref is not None
              and any(ref in ln for ln in lines),
              f"status={r.status_code} body={r.text[:160]!r} "
              f"log_leaks={_m_leaks(chr(10).join(lines))}")
    r, lines = _drive_manifest(_MANIFESTS["an undefined alias"], route="export")
    ref = _wire_ref(r.text)
    check("M5 export on an undefined alias: the same — 400, stable text + ref, "
          "nothing from the file",
          r.status_code == 400 and not _m_leaks(r.text)
          and not _m_leaks("\n".join(lines)) and ref is not None
          and any(ref in ln for ln in lines),
          f"status={r.status_code} body={r.text[:160]!r}")
    r, lines = _drive_manifest(_MANIFESTS["an undefined alias"], route="session",
                               raw=True)
    ref = _wire_ref(r.text)
    check("M6 flag on: the parser's detail reaches the LOG under the same ref, "
          "never the body",
          not _m_leaks(r.text) and ref is not None
          and any(ref in ln and "SENTINEL-ALIAS" in ln for ln in lines),
          f"ref={ref} body_leaks={_m_leaks(r.text)}")
    texts = []
    for text in _MANIFESTS.values():
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(being_config, "BEINGS_ROOT", Path(td)):
            (Path(td) / f"{BEING}.yaml").write_text(text, encoding="utf-8")
            try:
                being_config.load(BEING)
                texts.append("<loaded>")
            except Exception as e:   # noqa: BLE001
                texts.append(str(e))
    check("M7 being_config's own load errors never interpolate a file value "
          "(parser text and the rejected schema_version stay out)",
          len(texts) == 4 and "<loaded>" not in texts
          and not any(_m_leaks(t) for t in texts),
          f"leaks={[_m_leaks(t) for t in texts]}")


# ── F — the converse stream ──────────────────────────────────────────────────
def _boom_stream(*_a, **_k):
    async def _gen():
        _raise_sentinel()
        yield {}  # pragma: no cover — marks this an async generator
    return _gen()


def _drive_converse(*, raw: bool = False):
    with tempfile.TemporaryDirectory() as td, _captured(raw=raw) as cap, \
            contextlib.ExitStack() as st:
        turn_store = server.TurnStore(Path(td) / "turns.sqlite3")
        for p in (
            mock.patch.object(server, "_resolve_agent_id", lambda being: AGENT),
            mock.patch.object(server, "_resolve_primary", lambda being: {
                "mode": "implicit", "conversation_key": "implicit",
                "profile_key": None, "label": "Primary Conversation",
                "conversation_id": None}),
            mock.patch.object(server, "_turn_store", lambda: turn_store),
            mock.patch.object(server, "_archived_agent_ids", lambda: set()),
            mock.patch.object(server, "_get_lock", lambda aid: asyncio.Lock()),
            mock.patch.object(server, "_input_policy_for_agent",
                              lambda aid: {"threshold": None, "mode": "allow"}),
            mock.patch.object(server, "stream_message", _boom_stream),
            mock.patch.object(server.oc, "set_floor", lambda *a, **k: None),
            mock.patch.object(server.oc, "lease_busy", lambda *a, **k: False),
            mock.patch.object(server.oc, "turn_lease",
                              lambda *a, **k: contextlib.nullcontext()),
        ):
            st.enter_context(p)
        r = TestClient(server.app, raise_server_exceptions=False).post(
            "/api/converse", json={"being": BEING, "message": "hello",
                                   "skip_temporal_gap_note": True})
    return r, cap.lines


def _sse_error(body: str) -> dict | None:
    for chunk in body.split("\n\n"):
        line = chunk.strip()
        if line.startswith("data: "):
            try:
                obj = json.loads(line[len("data: "):])
            except json.JSONDecodeError:
                continue
            if obj.get("event_type") == "error":
                return obj
    return None


def run_f() -> None:
    print("F. the converse stream — POST /api/converse")
    r, lines = _drive_converse()
    evt = _sse_error(r.text) or {}
    check("F0 the SSE error frame keeps ERR-A's safe text",
          str(evt.get("content", "")).startswith("internal error during turn"),
          f"content={evt.get('content')!r}")
    _site("F", r.text, lines)
    r, lines = _drive_converse(raw=True)
    _site_raw("F", r.text, lines)


# ── G — routes that used to return OS / subprocess text ─────────────────────
def _beings_tmp(td: str) -> Path:
    beings = Path(td) / "beings"
    (beings / BEING / "Memory").mkdir(parents=True)
    return beings


def _drive_session_stop():
    def _rmw(being, fields):
        raise _os_sentinel()

    with tempfile.TemporaryDirectory() as td, _captured() as cap, \
            contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(being_config, "BEINGS_ROOT",
                                           _beings_tmp(td)))
        st.enter_context(mock.patch.object(server, "_stop_session_control_rmw",
                                           _rmw))
        r = TestClient(server.app, raise_server_exceptions=False).post(
            "/api/session/stop", json={"being": BEING})
    return r, cap.lines


class _ExplodingDir:
    def is_dir(self) -> bool:
        return True

    def iterdir(self):
        raise _os_sentinel()


def _drive_session_logs():
    with _captured() as cap, contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(being_config, "resolve_within",
                                           lambda being, *parts: _ExplodingDir()))
        r = TestClient(server.app, raise_server_exceptions=False).get(
            f"/api/session-logs/{BEING}")
    return r, cap.lines


def _drive_export(*, raw: bool = False):
    stderr = f"error: messages.list failed: APIStatusError: {_sentinel_text()}\n"
    with tempfile.TemporaryDirectory() as td, _captured(raw=raw) as cap, \
            contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(being_config, "BEINGS_ROOT",
                                           _beings_tmp(td)))
        st.enter_context(mock.patch.object(
            being_config, "load",
            lambda b: {"status": "active", "agent_id": AGENT}))
        st.enter_context(mock.patch.object(
            server, "_run_export", lambda argv, cwd, timeout: (1, "", stderr)))
        # P2-S7: the export now runs under the being's turn lease; keep this
        # harness off the real lease directory.
        st.enter_context(mock.patch.object(
            server.oc, "turn_lease", lambda *a, **k: contextlib.nullcontext()))
        r = TestClient(server.app, raise_server_exceptions=False).post(
            f"/api/export/{BEING}", json={"mode": "full"})
    return r, cap.lines


def _drive_hands_run_dir():
    with tempfile.TemporaryDirectory() as td, _captured() as cap, \
            contextlib.ExitStack() as st:
        blocker = Path(td) / "SENTINEL-private-note.md"   # a FILE: mkdir under it fails
        blocker.write_text("x", encoding="utf-8")
        for name, fn in (
            ("_hands_resolve_manifest",
             lambda b: ({"agent_id": AGENT, "status": "active"}, False)),
            ("_hands_eligibility", lambda cfg, is_probe: (True, "active")),
            ("hands_enabled", lambda cfg: (True, "default")),
            ("hands_preflight", lambda b: {}),
            ("hands_preflight_ok", lambda pf: True),
            ("read_hands_control", lambda b: None),
            ("hands_active_from_control", lambda c: False),
            ("_get_lock", lambda aid: asyncio.Lock()),
            ("hands_runs_dir", lambda b: blocker),
        ):
            st.enter_context(mock.patch.object(server, name, fn))
        res = asyncio.run(server._launch_hands(BEING))
    return res, cap.lines


def run_g() -> None:
    print("G. routes that returned OS / subprocess text")
    r, lines = _drive_session_stop()
    check("Gs0 session stop: still a 500", r.status_code == 500,
          f"status={r.status_code}")
    _site("Gs", r.text, lines)

    r, lines = _drive_session_logs()
    check("Gl0 session-log list: still a 500", r.status_code == 500,
          f"status={r.status_code}")
    _site("Gl", r.text, lines)

    r, lines = _drive_export()
    check("Ge0 export failure: still a 500 that says the export failed",
          r.status_code == 500 and "export failed" in r.text,
          f"status={r.status_code} body={r.text[:120]!r}")
    _site("Ge", r.text, lines)
    r, lines = _drive_export(raw=True)
    _site_raw("Ge", r.text, lines)

    res, lines = _drive_hands_run_dir()
    check("Gh0 Hands launch: the run-folder failure is still run_dir_failed/500",
          res.get("error") == "run_dir_failed" and res.get("status") == 500,
          f"res={ {k: v for k, v in res.items() if k != 'detail'} }")
    _site("Gh", json.dumps(res), lines)


# ── H — routine log lines (no ref on the wire; the log must stay clean) ──────
class _ProxyStream:
    status_code = 200

    async def aiter_raw(self):
        yield b"data: {}\n\n"
        _raise_sentinel()                       # the upstream dies mid-stream

    async def aclose(self):
        pass


class _ProxyClient:
    """letta_proxy's httpx.AsyncClient: resolves any conversation to AGENT;
    `send` either fails to connect or returns a stream that dies mid-drain."""
    mode = "connect"

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        return types.SimpleNamespace(status_code=200,
                                     json=lambda: {"agent_id": AGENT})

    def build_request(self, method, url, content=None, headers=None):
        return types.SimpleNamespace(
            method=method, url=url, content=content, headers=headers)

    async def send(self, req, stream=False):
        if not turn_post(req):
            return await send_plain(self, req)
        if _ProxyClient.mode == "connect":
            _raise_sentinel()
        return _ProxyStream()

    async def aclose(self):
        pass


class _ProxyLease:
    class LeaseBusy(Exception):
        pass

    def resolve_being(self, agent_id):
        return BEING if agent_id == AGENT else None

    def set_floor(self, name, holder=None):
        pass

    def lease_busy(self, name):
        return False

    def turn_lease(self, name, holder, *, blocking=True):
        return contextlib.nullcontext()


def _drive_proxy(mode: str):
    _ProxyClient.mode = mode
    locks: dict = {}
    with _captured() as cap, mock.patch.object(letta_proxy.httpx, "AsyncClient",
                                               _ProxyClient):
        router = letta_proxy.create_letta_proxy_router(
            lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
            "http://127.0.0.1:9", "upstream-placeholder",
            agent_for_token=lambda t: {"tok-errb": AGENT}.get(t),
            lease=_ProxyLease())
        app = FastAPI()
        app.include_router(router)
        r = TestClient(app, raise_server_exceptions=False).post(
            "/v1/conversations/conv-errb/messages",
            content=json.dumps({"messages": [{"role": "user", "content": "hi"}]}),
            headers={"content-type": "application/json",
                     "authorization": "Bearer tok-errb"})
    return r, cap.lines


def _drive_agents_list():
    with _captured() as cap, contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(
            server, "_list_all_agents",
            lambda: [types.SimpleNamespace(id=AGENT, name=BEING)]))
        st.enter_context(mock.patch.object(server, "_archived_agent_ids",
                                           lambda: set()))
        st.enter_context(mock.patch.object(server, "_agent_to_summary",
                                           lambda a: {"name": BEING}))
        st.enter_context(mock.patch.object(server, "_blocks_for", _raise_sentinel))
        r = TestClient(server.app, raise_server_exceptions=False).get("/api/agents")
    return r, cap.lines


def _drive_history():
    with _captured() as cap, contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(server, "_resolve_agent_id",
                                           lambda b: AGENT))
        st.enter_context(mock.patch.object(server, "_resolve_primary", lambda b: {
            "mode": "implicit", "conversation_key": "implicit",
            "profile_key": None, "label": "Primary Conversation",
            "conversation_id": None}))
        st.enter_context(mock.patch.object(conversation_history,
                                           "list_visible_messages",
                                           _raise_sentinel))
        # O2-09: the first page tries a bounded newest-end read first; a
        # failing Letta fails that one too (and its log line must stay clean).
        st.enter_context(mock.patch.object(conversation_history,
                                           "recent_visible_tail",
                                           _raise_sentinel))
        r = TestClient(server.app, raise_server_exceptions=False).get(
            "/api/history", params={"being": BEING})
    return r, cap.lines


class _ExplodingRoot:
    """A beings root whose listing fails — the watcher's outer catch-all."""

    def is_dir(self) -> bool:
        return True

    def resolve(self):
        return self

    def iterdir(self):
        raise _os_sentinel()


def _drive_watcher(per_being: bool):
    async def _watch_raises(being, queue_dir):
        _raise_sentinel()

    async def _tick(root, cap):
        # Run the real watcher loop until its catch-all has logged (an ERROR
        # record), bounded at 5 s so a loaded host cannot flake the check.
        task = asyncio.create_task(server.hands_request_watcher(root))
        loop = asyncio.get_running_loop()
        end = loop.time() + 5.0
        while loop.time() < end and not any(" ERROR " in ln for ln in cap.lines):
            await asyncio.sleep(0.02)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with tempfile.TemporaryDirectory() as td, _captured() as cap, \
            contextlib.ExitStack() as st:
        root = Path(td) / "beings"
        (root / BEING / "Hands" / ".queue").mkdir(parents=True)
        st.enter_context(mock.patch.object(server, "HANDS_WATCHER_TICK", 0.02))
        st.enter_context(mock.patch.object(server, "_hands_watch_being",
                                           _watch_raises))
        for name in ("_hands_watcher_started", "_hands_watcher_last_tick"):
            st.enter_context(mock.patch.object(server, name,
                                               getattr(server, name)))
        asyncio.run(_tick(root if per_being else _ExplodingRoot(), cap))
    return cap.lines


def run_h() -> None:
    print("H. routine log lines")
    r, lines = _drive_proxy("connect")
    check("Hc0 proxy upstream connect failure: still the proxy's 502",
          r.status_code == 502, f"status={r.status_code}")
    check("Hc1 ... and no sentinel in any log record",
          not _leaks("\n".join(lines)) and not _leaks(r.text),
          f"leaked={_leaks(chr(10).join(lines))}")
    r, lines = _drive_proxy("stream")
    check("Hs1 proxy upstream dies mid-stream: no sentinel in any log record",
          r.status_code == 200 and not _leaks("\n".join(lines)),
          f"status={r.status_code} leaked={_leaks(chr(10).join(lines))}")
    r, lines = _drive_agents_list()
    check("Ha1 GET /api/agents with a failing block read: still 200, no "
          "sentinel in any log record",
          r.status_code == 200 and not _leaks("\n".join(lines)),
          f"status={r.status_code} leaked={_leaks(chr(10).join(lines))}")
    r, lines = _drive_history()
    check("Hh1 GET /api/history with a failing read: still the 404, no "
          "sentinel in any log record",
          r.status_code == 404 and not _leaks("\n".join(lines))
          and not _leaks(r.text),
          f"status={r.status_code} leaked={_leaks(chr(10).join(lines))}")
    lines = _drive_watcher(per_being=True)
    check("Hw1 Hands watcher per-being failure: logged (the watcher lives on), "
          "no sentinel", any(BEING in ln for ln in lines)
          and not _leaks("\n".join(lines)),
          f"lines={len(lines)} leaked={_leaks(chr(10).join(lines))}")
    lines = _drive_watcher(per_being=False)
    check("Hw2 Hands watcher tick failure: logged, no sentinel",
          any("hands_watcher" in ln or "hands watcher" in ln for ln in lines)
          and not _leaks("\n".join(lines)),
          f"lines={len(lines)} leaked={_leaks(chr(10).join(lines))}")


# ── U — the app-level boundary for anything a route did not catch ───────────
def _uvicorn_like(app, scope: dict) -> list:
    """Drive a raw ASGI app exactly the way uvicorn's h11 protocol does
    (uvicorn/protocols/http/h11_impl.py:415-420 at 0.46.0): an exception that
    escapes the app is logged to 'uvicorn.error' as "Exception in ASGI
    application" WITH its traceback — whose last line is the exception's own
    text. Returns the ASGI messages the app sent."""
    sent: list = []
    uv_log = logging.getLogger("uvicorn.error")
    delivered = False

    async def receive():
        # The request once; then wait like a client that stays connected (a
        # receive that never suspends would spin Starlette's disconnect
        # listener and starve the loop).
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def _run():
        try:
            await app(scope, receive, send)
        except BaseException as exc:   # noqa: BLE001 — uvicorn's own clause
            uv_log.error("Exception in ASGI application\n", exc_info=exc)

    asyncio.run(_run())
    return sent


def _http_scope(path: str, method: str = "GET") -> dict:
    return {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": method, "scheme": "http",
            "path": path, "raw_path": path.encode(), "root_path": "",
            "query_string": b"", "headers": [], "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 8094)}


def run_u() -> None:
    print("U. the app-level boundary — uncaught exceptions")
    boundary = getattr(error_surface, "UncaughtErrorBoundary", None)

    # U1 — a route with no handler of its own: the failure must not escape the
    # app (TestClient re-raises anything that does), and the answer is the
    # stable 500 + ref.
    escaped = None
    r = None
    with _captured() as cap, mock.patch.object(server, "_list_all_agents",
                                               _raise_sentinel):
        try:
            r = TestClient(server.app, raise_server_exceptions=True).get(
                "/api/agents")
        except Exception as e:   # noqa: BLE001
            escaped = e
    lines = cap.lines
    body = r.text if r is not None else ""
    ref = _wire_ref(body)
    check("U1 an uncaught route failure no longer escapes the app: a 500 with "
          "stable text + ref, nothing private in body or log",
          escaped is None and r is not None and r.status_code == 500
          and body.startswith('{"detail":"internal error (ref: ')
          and not _leaks(body) and not _leaks("\n".join(lines))
          and ref is not None and any(ref in ln for ln in lines),
          f"escaped={type(escaped).__name__ if escaped else None} "
          f"status={getattr(r, 'status_code', None)} body={body[:100]!r}")

    # U2 — the same failure through uvicorn's own exception clause: no
    # "Exception in ASGI application" record, so no traceback to carry the text.
    with _captured() as cap, mock.patch.object(server, "_list_all_agents",
                                               _raise_sentinel):
        sent = _uvicorn_like(server.app, _http_scope("/api/agents"))
    starts = [m for m in sent if m.get("type") == "http.response.start"]
    check("U2 uvicorn's 'Exception in ASGI application' traceback can no longer "
          "carry a sentinel: it is never written, and the app answered 500",
          not any("Exception in ASGI application" in ln for ln in cap.lines)
          and not _leaks("\n".join(cap.lines))
          and len(starts) == 1 and starts[0].get("status") == 500,
          f"uvicorn_records={sum('Exception in ASGI' in ln for ln in cap.lines)} "
          f"leaks={_leaks(chr(10).join(cap.lines))[:2]}")

    # U3 — a stream that fails AFTER its response started: nothing more can be
    # sent, so the boundary logs the bounded line and lets the stream end; the
    # stream's own frames before the failure are untouched, nothing escapes.
    if boundary is not None:
        from fastapi.responses import StreamingResponse
        mini = FastAPI()

        @mini.get("/stream")
        async def _stream():
            async def _gen():
                yield b"data: first\n\n"
                _raise_sentinel()
            return StreamingResponse(_gen(), media_type="text/event-stream")

        mini.add_middleware(boundary, logger=logging.getLogger("hearth.errb"))
        with _captured() as cap:
            sent = _uvicorn_like(mini, _http_scope("/stream"))
        starts = [m for m in sent if m.get("type") == "http.response.start"]
        bodies = [m.get("body", b"") for m in sent
                  if m.get("type") == "http.response.body"]
    else:
        starts, bodies, cap = [], [], types.SimpleNamespace(lines=[])
    check("U3 a stream failing mid-way: its first frame went out under a 200, "
          "no second response, nothing escaped, no sentinel logged",
          boundary is not None and len(starts) == 1
          and starts[0].get("status") == 200
          and any(b"data: first" in b for b in bodies)
          and not any("Exception in ASGI application" in ln for ln in cap.lines)
          and not _leaks("\n".join(cap.lines))
          and any("stage=uncaught" in ln for ln in cap.lines),
          "UncaughtErrorBoundary missing" if boundary is None
          else f"starts={[s.get('status') for s in starts]}")

    # U4 — both apps the Hearth serves carry the boundary.
    def _has(app_) -> bool:
        return boundary is not None and any(
            getattr(m, "cls", None) is boundary for m in app_.user_middleware)
    check("U4 the boundary is installed on the main app and on the Letta proxy "
          "app", _has(server.app) and _has(server.proxy_app))

    # U5 — deliberate HTTPExceptions still answer first, unchanged.
    def _missing(being):
        raise server.HTTPException(status_code=404,
                                   detail=f"being not found: {being}")
    with mock.patch.object(server, "_resolve_agent_id", _missing):
        r = TestClient(server.app).post("/api/memory", json={
            "being": BEING, "label": "persona", "value": "x"})
    check("U5 a deliberate HTTPException still answers as itself (404, its own "
          "text), not as the boundary's 500",
          r.status_code == 404
          and (r.json() or {}).get("detail") == f"being not found: {BEING}",
          f"status={r.status_code} body={r.text[:100]!r}")


# ── V — request validation (FastAPI's 422) ──────────────────────────────────
# Codex round 2's exact reproductions, driven through httpx.ASGITransport (no
# server, no TestClient): FastAPI's default 422 handler returns exc.errors()
# verbatim, Pydantic's `input` included — for a missing field that is the
# WHOLE body.
V_MEMORY_BODY = {"being": "review-home",
                 "value": "SYNTHETIC-PRIVATE-MEMORY sk-synthetic-review-only"}
V_CONVERSE_BODY = {"being": "review-home",
                   "message": ["SYNTHETIC-PRIVATE-TRANSCRIPT"]}
V_NEEDLES = ("SYNTHETIC-PRIVATE-MEMORY", "sk-synthetic-review-only",
             "SYNTHETIC-PRIVATE-TRANSCRIPT")


def _v_leaks(text: str) -> list[str]:
    return [n for n in V_NEEDLES if n in (text or "")]


def _asgi_post(app, path: str, payload: dict, *, raw: bool = False):
    async def _go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://errb.test") as c:
            return await c.post(path, json=payload)
    with _captured(raw=raw) as cap:
        r = asyncio.run(_go())
    return r, cap.lines


def run_v() -> None:
    print("V. request validation — FastAPI's 422")
    for tag, path, payload, field in (
        ("V1", "/api/memory", V_MEMORY_BODY, "body.label"),
        ("V2", "/api/converse", V_CONVERSE_BODY, "body.message"),
    ):
        r, lines = _asgi_post(server.app, path, payload)
        ref = _wire_ref(r.text)
        check(f"{tag} a malformed {path} body is still a 422 that names only "
              f"the field location ({field}) under a ref — none of the body",
              r.status_code == 422 and not _v_leaks(r.text) and ref is not None
              and field in r.text and "input" not in r.text,
              f"status={r.status_code} body={r.text[:160]!r}")
        check(f"{tag}b the log carries that ref and none of the body (flag off)",
              ref is not None and any(ref in ln for ln in lines)
              and not _v_leaks("\n".join(lines)),
              f"leaks={_v_leaks(chr(10).join(lines))}")
    r, lines = _asgi_post(server.app, "/api/memory", V_MEMORY_BODY, raw=True)
    ref = _wire_ref(r.text)
    check("V3 flag on: the rejected input reaches the LOG under the same ref, "
          "and the 422 is exactly as clean",
          r.status_code == 422 and not _v_leaks(r.text) and ref is not None
          and any(ref in ln and "SYNTHETIC-PRIVATE-MEMORY" in ln for ln in lines),
          f"ref={ref} body_leaks={_v_leaks(r.text)}")

    from fastapi.exceptions import RequestValidationError
    main_h = server.app.exception_handlers.get(RequestValidationError)
    proxy_h = server.proxy_app.exception_handlers.get(RequestValidationError)
    check("V4 the same privacy handler is registered on the main app and on "
          "the Letta proxy app",
          main_h is not None and main_h is proxy_h
          and getattr(main_h, "__module__", "") == "server")

    fields = getattr(error_surface, "validation_fields", None)
    got = fields([
        {"loc": ("body", "label")},
        {"loc": ("body", "extra", "SENTINEL deep key")},
        {"loc": ("query", "has space SENTINEL")},
        {"loc": ("body", 3)},
        {"loc": "not-a-tuple"},
    ]) if fields else None
    check("V5 validation_fields names at most two plain-identifier levels — "
          "never a value, a deep (user-chosen) key or a non-identifier",
          got == ["body.label", "body.extra", "query", "body"],
          f"got={got}")


# ── W — worker entry boundaries (Codex round 3) ─────────────────────────────
# /api/session/start launches run_session.py with stdout+stderr merged into
# Memory/session_run_<id>.log, and the Conductor launches day_runtime.py with
# both merged into its run log: an exception escaping a worker reaches
# Python's traceback printer, whose last line is the exception's own text, and
# that output is PERSISTED. These drive the REAL worker startups with a real
# installed SDK status error, capturing stdout+stderr exactly as merged.
W_SECRET = "sk-synthetic-review-only"
W_PASSAGE = "SYNTHETIC-PRIVATE-PASSAGE"
W_SID = "11111111-2222-4333-8444-555555555555"


def _w_sdk_error(status: int = 500):
    import letta_client
    req = httpx.Request("GET", "http://letta.invalid/v1/agents/x")
    body = {"detail": f"{W_PASSAGE} {W_SECRET}"}
    return letta_client.APIStatusError(f"Error code: {status} - {body}",
                                       response=httpx.Response(status, request=req,
                                                               json=body),
                                       body=body)


class _RecLease:
    """Stands in for orchestra_common.turn_lease; records enter/exit."""

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0

    def __call__(self, *a, **k):
        return self

    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, *exc):
        self.exited += 1
        return False


def _w_capture(entry, fallback):
    """Run a worker the way it runs under the launcher: stdout and stderr
    merged into ONE buffer (the persisted run log). If the worker has no entry
    boundary (the pre-fix tree), an escaping exception is printed exactly as
    Python's top-level handler would print it to stderr."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            rc = entry() if entry is not None else (fallback() or 0)
        except SystemExit as e:
            rc = e.code
        except BaseException:   # noqa: BLE001 — the interpreter's own path
            rc = "escaped"
            traceback.print_exc()
    return rc, buf.getvalue()


def _w_switch(raw: bool):
    knob = "HEARTH_RAW_ERROR_DIAGNOSTICS"
    if raw:
        os.environ[knob] = "1"
    else:
        os.environ.pop(knob, None)


def _drive_session_worker(fail_at: str, *, raw: bool = False):
    import run_session as rs
    calls = {"messages": 0}

    def _retrieve(**_k):
        if fail_at == "swap":
            raise _w_sdk_error()
        return types.SimpleNamespace(llm_config=types.SimpleNamespace(
            handle=MODEL, model=MODEL, max_reasoning_tokens=1024,
            enable_reasoner=False, max_tokens=4096))

    def _block_retrieve(*_a, **_k):
        raise _w_sdk_error()

    def _messages_create(**_k):
        calls["messages"] += 1
        raise AssertionError("a turn must not be submitted")

    fake = types.SimpleNamespace(
        agents=types.SimpleNamespace(
            retrieve=_retrieve,
            update=lambda **k: None,
            blocks=types.SimpleNamespace(retrieve=_block_retrieve),
            messages=types.SimpleNamespace(create=_messages_create)))
    lease = _RecLease()
    argv = ["--being", BEING, "--prompt", "hello", "--session-id", W_SID,
            "--schedule", json.dumps([{"model": MODEL, "turns": 1}])]
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        beings = Path(td) / "beings"
        mem = beings / BEING / "Memory"
        mem.mkdir(parents=True)
        (beings / f"{BEING}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "agent_id": AGENT,
            "capabilities": {"autonomous_sessions": True}}), encoding="utf-8")
        scp = mem / "session_control.json"
        scp.write_text(json.dumps({"session_id": W_SID, "being": BEING,
                                   "stop_requested": False}), encoding="utf-8")
        st.enter_context(mock.patch.object(being_config, "BEINGS_ROOT", beings))
        st.enter_context(mock.patch.object(rs, "BEINGS_ROOT", beings))
        st.enter_context(mock.patch.object(rs, "ENV_FILE",
                                           Path(td) / "no-such-env-file"))
        st.enter_context(mock.patch.object(rs, "make_client", lambda: fake))
        st.enter_context(mock.patch.object(rs.oc, "turn_lease", lease))
        prev = os.environ.get("HEARTH_RAW_ERROR_DIAGNOSTICS")
        _w_switch(raw)
        try:
            rc, out = _w_capture(
                (lambda: rs.entry(argv)) if hasattr(rs, "entry") else None,
                lambda: rs.main(argv))
        finally:
            if prev is None:
                os.environ.pop("HEARTH_RAW_ERROR_DIAGNOSTICS", None)
            else:
                os.environ["HEARTH_RAW_ERROR_DIAGNOSTICS"] = prev
            error_surface.configure_raw_diagnostics()
        state = json.loads(scp.read_text(encoding="utf-8"))
    return rc, out, state, lease, calls


def _drive_day_worker(*, raw: bool = False):
    import day_runtime as dr

    def _retrieve(**_k):
        raise _w_sdk_error()

    fake = types.SimpleNamespace(agents=types.SimpleNamespace(retrieve=_retrieve))
    lease = _RecLease()
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        beings = Path(td) / "beings"
        (beings / BEING / "Memory").mkdir(parents=True)
        (beings / f"{BEING}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "agent_id": AGENT,
            "capabilities": {"autonomy": True}}), encoding="utf-8")
        st.enter_context(mock.patch.object(being_config, "BEINGS_ROOT", beings))
        if hasattr(dr, "ENV_FILE"):
            st.enter_context(mock.patch.object(dr, "ENV_FILE",
                                               Path(td) / "no-such-env-file"))
        st.enter_context(mock.patch.object(dr, "_make_client", lambda: fake))
        st.enter_context(mock.patch.object(dr, "_install_signal_handlers",
                                           lambda: None))
        st.enter_context(mock.patch.object(dr.oc, "turn_lease", lease))
        # The day's runlog is built from oc.ORCHESTRA_ROOT at call time; since
        # O1 the day-start ending writes a line there, so keep it in the tempdir
        # (never the live /mnt/vault/orchestra tree).
        st.enter_context(mock.patch.object(dr.oc, "ORCHESTRA_ROOT",
                                           Path(td) / "orchestra"))
        # O3-04: a live day's main() reads the program's timezone once.
        st.enter_context(mock.patch.object(dr.oc, "PROGRAM_PATH",
                                           Path(td) / "orchestra" / "program.json"))
        st.enter_context(mock.patch.object(sys, "argv", [
            "day_runtime.py", "--being", BEING, "--date", "2026-10-03",
            "--day-json", json.dumps({"model": "errb/model-b"}),
            "--beings-root", str(beings)]))
        prev = os.environ.get("HEARTH_RAW_ERROR_DIAGNOSTICS")
        _w_switch(raw)
        try:
            rc, out = _w_capture(dr.entry if hasattr(dr, "entry") else None,
                                 dr.main)
        finally:
            if prev is None:
                os.environ.pop("HEARTH_RAW_ERROR_DIAGNOSTICS", None)
            else:
                os.environ["HEARTH_RAW_ERROR_DIAGNOSTICS"] = prev
            error_surface.configure_raw_diagnostics()
    return rc, out, lease


def run_w() -> None:
    print("W. worker entry boundaries — what the launcher persists")
    w_needles = (W_PASSAGE, W_SECRET)

    rc, out, state, lease, calls = _drive_session_worker("swap")
    check("W1 Session preflight, SDK failure in the initial model swap: exit "
          "non-zero, no traceback, nothing private in the persisted run log",
          rc == 1 and "Traceback" not in out
          and not any(n in out for n in w_needles)
          and re.search(r"\[ref=[0-9a-f]{8}\]", out) is not None,
          f"rc={rc!r} traceback={'Traceback' in out} "
          f"leaks={[n for n in w_needles if n in out]}")
    check("W2 ...and the model_swap_failed marker is kept, the lease released, "
          "no turn submitted",
          bool(state.get("model_swap_failed")) and lease.entered == 1
          and lease.exited == 1 and calls["messages"] == 0,
          f"marker={state.get('model_swap_failed')} lease={lease.entered}/"
          f"{lease.exited} turns={calls['messages']}")

    rc, out, state, lease, calls = _drive_session_worker("anchor")
    check("W3 Session preflight, SDK failure reading the temporal anchor: the "
          "same — exit non-zero, no traceback, nothing private, a ref; lease "
          "released, no turn",
          rc == 1 and "Traceback" not in out
          and not any(n in out for n in w_needles)
          and re.search(r"\[ref=[0-9a-f]{8}\]", out) is not None
          and lease.exited == lease.entered == 1 and calls["messages"] == 0,
          f"rc={rc!r} leaks={[n for n in w_needles if n in out]}")

    rc, out, _state, _lease, _calls = _drive_session_worker("swap", raw=True)
    m = re.search(r"\[ref=([0-9a-f]{8})\] stage=", out)
    check("W4 switch on (the worker's own environment): the SDK detail reaches "
          "the run log only on the raw line, under the same ref",
          rc == 1 and m is not None
          and any(m.group(1) in ln and W_SECRET in ln
                  and "error detail [ref=" in ln for ln in out.splitlines())
          and not any(W_SECRET in ln and "error detail [ref=" not in ln
                      for ln in out.splitlines()),
          f"rc={rc!r} ref={m.group(1) if m else None}")

    rc, out, lease = _drive_day_worker()
    check("W5 Orchestra day runtime, SDK failure at the day-start model read: "
          "exit non-zero, no traceback, nothing private in its run log, a ref, "
          "lease released",
          rc == 1 and "Traceback" not in out
          and not any(n in out for n in w_needles)
          and re.search(r"\[ref=[0-9a-f]{8}\]", out) is not None
          and lease.exited == lease.entered == 1,
          f"rc={rc!r} traceback={'Traceback' in out} "
          f"leaks={[n for n in w_needles if n in out]}")


# ── X — diagnostics name the route TEMPLATE, never the concrete path ────────
# Codex round 3: the request-validation and uncaught-boundary lines logged
# request.url.path, which carries a filename on a dynamic route. These use the
# session-log route: a malformed query (validation) and an uncaught failure.
X_FILE = "session_log_PRIVATE-NOTE-sk-synthetic0review.md"
X_NEEDLES = ("PRIVATE-NOTE", "sk-synthetic0review")
X_TEMPLATE = "/api/session-logs/{being}/{filename}"


def _asgi_get(path: str):
    async def _go():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://errb.test") as c:
            return await c.get(path)
    # The TEST CLIENT's own httpx request log (it echoes the URL at INFO) is
    # client-side, not a Hearth surface — the Hearth sets httpx to WARNING at
    # start-up the same way — so quiet it while the request runs.
    hx = logging.getLogger("httpx")
    saved = hx.level
    hx.setLevel(logging.WARNING)
    try:
        return asyncio.run(_go())
    finally:
        hx.setLevel(saved)


def run_x() -> None:
    print("X. diagnostics name the route template, never the concrete path")
    with _captured() as cap:
        r = _asgi_get(f"/api/session-logs/{BEING}/{X_FILE}?tail_bytes=bad")
    log = "\n".join(cap.lines)
    ref = _wire_ref(r.text)
    check("X1 a malformed query on a dynamic-path route: a clean 422 + ref; the "
          "log names the route TEMPLATE, never the filename",
          r.status_code == 422 and ref is not None
          and not any(n in r.text for n in X_NEEDLES)
          and any(ref in ln and X_TEMPLATE in ln for ln in cap.lines)
          and not any(n in log for n in X_NEEDLES),
          f"status={r.status_code} log_leaks={[n for n in X_NEEDLES if n in log]}")

    def _explode(being, *parts):
        raise RuntimeError("an unexpected fault")

    with _captured() as cap, mock.patch.object(being_config, "resolve_within",
                                               _explode):
        r = _asgi_get(f"/api/session-logs/{BEING}/{X_FILE}")
    log = "\n".join(cap.lines)
    ref = _wire_ref(r.text)
    check("X2 an uncaught failure on a dynamic-path route: the boundary's 500 + "
          "ref; its log line names the route TEMPLATE, never the filename",
          r.status_code == 500 and ref is not None
          and any(ref in ln and X_TEMPLATE in ln for ln in cap.lines)
          and not any(n in log for n in X_NEEDLES),
          f"status={r.status_code} log_leaks={[n for n in X_NEEDLES if n in log]}")


# ── S — the self-sweep (Codex round 3, item 4) ──────────────────────────────
# Sweep the running Hearth for every place a foreign exception's text, or
# request data, can reach an automatic surface — a log line, a response, the
# output of a child the Hearth captures — and fix what the rule covers.
# (a)-(c) drive representative sites; (d) keeps the whole sweep standing as an
# AST guard over the running code.


# S (a) — a line that mentions a failure in passing names its TYPE (+ errno).
def run_sa() -> None:
    print("S (a). routine lines name a failure by type, never by its text")
    brief = getattr(error_surface, "brief", None) or (lambda e: str(e))
    briefs = [brief(_os_sentinel()),
              brief(PermissionError(13, "Permission denied", HOME_PATH)),
              brief(APIStatusError(_sentinel_text())),
              brief(OSError("no errno")), brief(OSError(99999, "x"))]
    check("S1 brief(): the type, plus the errno for an OSError — never the "
          "message or the path it carried",
          briefs == ["OSError [EIO]", "PermissionError [EACCES]",
                     "APIStatusError", "OSError", "OSError [errno 99999]"]
          and not _leaks(" ".join(briefs)), f"briefs={briefs}")

    # S2-S4 — the ComfyUI watcher (in the Hearth process, same journal).
    hc = server.hearth_comfy
    with tempfile.TemporaryDirectory() as td, _captured() as cap:
        root = Path(td) / "beings"
        qd = root / BEING / "Images" / hc.QUEUE_DIR_NAME
        req = qd / "SENTINEL-private-note.request.json"
        req.mkdir(parents=True)                 # a directory: open() raises
        asyncio.run(hc._process_request(root, BEING, qd, req))
    log = "\n".join(cap.lines)
    # Codex round 4 flipped this check: the queue file's NAME is not the
    # house's to log (it can be any *.request.json), so the line names it by
    # digest with a ref — and never by the name, nor by the path the error
    # carried.
    check("S2 ComfyUI watcher, an unreadable request whose name carries a "
          "sentinel: the line says 'IsADirectoryError [EISDIR]' and names the "
          "file by digest + ref, never by its name or path",
          "<queue file #" in log and "IsADirectoryError [EISDIR]" in log
          and re.search(r"\[ref=[0-9a-f]{8}\]", log) is not None
          and not _leaks(log),
          f"leaked={_leaks(log)} log={log[-200:]!r}")

    with tempfile.TemporaryDirectory() as td, _captured() as cap, \
            mock.patch.object(hc, "_cleanup_stale", _raise_sentinel):
        root = Path(td) / "beings"
        (root / BEING / "Images" / hc.QUEUE_DIR_NAME).mkdir(parents=True)
        asyncio.run(hc._scan_once(root))
    log = "\n".join(cap.lines)
    check("S3 ComfyUI watcher, one being's queue fails mid-tick: one bounded "
          "line (ref, being, type), never the exception's text",
          re.search(r"error \[ref=[0-9a-f]{8}\] stage=comfyui_watcher being="
                    + re.escape(BEING), log) is not None and not _leaks(log),
          f"leaked={_leaks(log)}")

    async def _scan_boom(_root):
        _raise_sentinel()

    async def _watch(root, cap):
        task = asyncio.create_task(hc.comfyui_watcher(root))
        loop = asyncio.get_running_loop()
        end = loop.time() + 5.0
        while loop.time() < end and not any(" ERROR " in ln for ln in cap.lines):
            await asyncio.sleep(0.02)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    with tempfile.TemporaryDirectory() as td, _captured() as cap, \
            contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(hc, "WATCHER_TICK", 0.02))
        st.enter_context(mock.patch.object(hc, "_scan_once", _scan_boom))
        st.enter_context(mock.patch.object(hc, "_prewarm_workflows",
                                           lambda: None))
        for name in ("_watcher_started", "_watcher_last_tick"):
            st.enter_context(mock.patch.object(hc, name, getattr(hc, name)))
        asyncio.run(_watch(Path(td), cap))
    log = "\n".join(cap.lines)
    check("S4 ComfyUI watcher, a whole tick fails: one bounded line under a "
          "ref, never the exception's text",
          re.search(r"error \[ref=[0-9a-f]{8}\] stage=comfyui_watcher", log)
          is not None and not _leaks(log), f"leaked={_leaks(log)}")

    # S5 — the Conductor (a daemon: its stdout is the journal).
    import conductor
    cmd = (Path(tempfile.gettempdir()) / "errb-s5.cmd.json",
           {"action": "pause", "being": BEING})
    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(conductor.oc, "drain_commands",
                                           lambda: [cmd]))
        st.enter_context(mock.patch.object(conductor.oc, "set_pause",
                                           _raise_sentinel))
        st.enter_context(mock.patch.object(conductor.oc, "mark_processed",
                                           lambda _p: None))
        _rc, out = _w_capture(lambda: conductor._handle_commands({"beings": {}}),
                              None)
    check("S5 Conductor, a command that fails: one bounded line (ref, stage, "
          "being, action, type), never the exception's text",
          re.search(r"error \[ref=[0-9a-f]{8}\] stage=conductor_command being="
                    + re.escape(BEING), out) is not None
          and "action=pause" in out and not _leaks(out),
          f"leaked={_leaks(out)} out={out[-160:]!r}")


# S (b) — request data in a log line: the route template, the endpoint's shape.
def run_sb() -> None:
    print("S (b). request data in log lines")

    # S6 — the app-wide lock-refusal handler logs the route TEMPLATE.
    def _locked(*_a, **_k):
        raise server.file_lock.LockUnavailable(
            "could not acquire the lock for manifest.yaml within 5s — another "
            "writer holds it; refusing the write")

    with _captured() as cap, mock.patch.object(being_config, "resolve_within",
                                               _locked):
        r = _asgi_get(f"/api/session-logs/{BEING}/{X_FILE}")
    log = "\n".join(cap.lines)
    check("S6 a lock refusal on a dynamic-path route: still the 409 'busy'; the "
          "log names the route TEMPLATE, never the filename",
          r.status_code == 409 and "busy" in r.text
          and any(f"lock unavailable on GET {X_TEMPLATE}" in ln
                  for ln in cap.lines)
          and not any(n in log for n in X_NEEDLES),
          f"status={r.status_code} log_leaks={[n for n in X_NEEDLES if n in log]}")

    # S7 — the Hands door's BLOCK line (a catch-all route: no template). The
    # test client's own httpx request log echoes the URL client-side (not a
    # Hearth surface; see _asgi_get), so it is quieted while the request runs.
    locks: dict = {}
    hx = logging.getLogger("httpx")
    saved = hx.level
    hx.setLevel(logging.WARNING)
    try:
        with _captured() as cap:
            router = letta_proxy.create_letta_proxy_router(
                lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
                "http://127.0.0.1:9", "upstream-placeholder",
                agent_for_token=lambda _t: None, lease=_ProxyLease())
            app = FastAPI()
            app.include_router(router)
            r = TestClient(app, raise_server_exceptions=False).get(
                f"/v1/folders/{AGENT}/files/{X_FILE}")
    finally:
        hx.setLevel(saved)
    log = "\n".join(cap.lines)
    check("S7 the Hands door's BLOCK line keeps the endpoint's shape — never "
          "the id, a file name or a token from the path",
          r.status_code == 405 and "/v1/folders/<id>/files/<seg>" in log
          and AGENT not in log and not any(n in log for n in X_NEEDLES),
          f"status={r.status_code} log={log[-160:]!r}")


# S (c) — the children whose output the Hearth captures: the probe-delete and
# being-delete routes, the snapshot and chat-export routes hand a child's
# stderr back; a Hands run's stderr.log sits in the being's folder; and the
# provisioner calls probe_lifecycle's helpers in-process (the journal).
class _TTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def _s_switch(raw: bool) -> str | None:
    prev = os.environ.get("HEARTH_RAW_ERROR_DIAGNOSTICS")
    _w_switch(raw)
    error_surface.configure_raw_diagnostics()
    return prev


def _s_restore(prev: str | None) -> None:
    if prev is None:
        os.environ.pop("HEARTH_RAW_ERROR_DIAGNOSTICS", None)
    else:
        os.environ["HEARTH_RAW_ERROR_DIAGNOSTICS"] = prev
    error_surface.configure_raw_diagnostics()


def _drive_child_entry(mod, patch_name: str, argv: list[str], *, raw: bool):
    """A captured child's real entry point with one of its own steps failing
    with the sentinel SDK error; stdout+stderr merged as its parent reads
    them."""
    with contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(mod, patch_name, _raise_sentinel))
        st.enter_context(mock.patch.object(sys, "argv", argv))
        prev = _s_switch(raw)
        try:
            return _w_capture(getattr(mod, "entry", None), mod.main)
        finally:
            _s_restore(prev)


def run_sc() -> None:
    print("S (c). the children whose output the Hearth captures")
    import probe_lifecycle as pl
    tool = types.SimpleNamespace(id="tool-errb-s8", name="errb_tool_s8")
    fake = types.SimpleNamespace(tools=types.SimpleNamespace(
        delete=lambda **_k: _raise_sentinel()))
    with tempfile.TemporaryDirectory() as td, contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(pl, "PROBES_DIR", Path(td)))
        st.enter_context(mock.patch.object(pl, "LOG_FILE",
                                           Path(td) / "_lifecycle.log"))
        st.enter_context(mock.patch.object(pl, "_attached_tool_ids",
                                           lambda _c: set()))
        _rc, out = _w_capture(lambda: pl._deregister_tools(fake, [tool],
                                                           dry_run=False), None)
        lifelog = (Path(td) / "_lifecycle.log").read_text(encoding="utf-8")
    check("S8 probe_lifecycle, a tool delete that fails: the FAIL line and the "
          "lifecycle log name the type, never the exception's text",
          "FAIL errb_tool_s8 — APIStatusError" in out
          and "error: APIStatusError" in lifelog
          and not _leaks(out) and not _leaks(lifelog),
          f"out_leaks={_leaks(out)} log_leaks={_leaks(lifelog)}")

    with tempfile.TemporaryDirectory() as td, \
            mock.patch.object(pl, "PROBES_DIR", Path(td)):
        (Path(td) / "hearth-probe-errbs9.yaml").write_text(
            "name: hearth-probe-errbs9\npurpose: *SENTINEL-private-note\n",
            encoding="utf-8")
        rc, out = _w_capture(lambda: pl.load_manifest("hearth-probe-errbs9"),
                             None)
    check("S9 probe_lifecycle, a malformed manifest: the refusal names the file "
          "and the parser's TYPE, never the parser's quote of the document",
          rc == 2 and "ComposerError" in out and not _leaks(out),
          f"rc={rc!r} leaks={_leaks(out)}")

    # S10 — an exception escaping a child's main ends in ONE bounded line, and
    # no raw line even with the switch on: a route reads this stderr, or it
    # sits in the being's folder.
    import export_chat_history as ech
    import hands_cage as hcage
    import snapshot_create as sc
    for tag, mod, patch_name, argv in (
            ("S10a snapshot_create", sc, "_purpose_guard",
             ["snapshot_create.py", "--name", BEING, "--purpose",
              "prepared_home"]),
            ("S10b export_chat_history", ech, "sanitize_being_identifier",
             ["export_chat_history.py", "--being", BEING, "--all"]),
            ("S10c hands_cage", hcage, "resolve_rooms",
             ["hands_cage.py", "--being", BEING, "--", "true"])):
        # H4 acquires a separate resource group before resolving rooms. This
        # boundary check injects its failure after that step, with no live
        # systemd/cgroup access and no production enforcement bypass.
        with contextlib.ExitStack() as fixture:
            if mod is hcage:
                fixture.enter_context(mock.patch.object(
                    hcage.CageResources, "acquire", return_value=mock.Mock()))
            results = [_drive_child_entry(mod, patch_name, argv, raw=raw)
                       for raw in (False, True)]
        check(f"{tag}: an exception escaping main ends in one bounded line "
              "(exit 1, a ref, the being, no traceback, nothing private) — the "
              "same with the switch on (no raw line where a route reads it)",
              all(rc == 1 and "Traceback" not in out and not _leaks(out)
                  and re.search(r"\[ref=[0-9a-f]{8}\] stage=\S+ being="
                                + re.escape(BEING), out) is not None
                  for rc, out in results),
              "; ".join(f"rc={rc!r} leaks={_leaks(out)}" for rc, out in results))

    raised = False
    with contextlib.redirect_stderr(_TTY()):
        try:
            error_surface.worker_entry(_raise_sentinel, context={"stage": "s10d"})
        except APIStatusError:
            raised = True
    check("S10d a person at a terminal (stderr is a TTY — never so under the "
          "Hearth) keeps Python's own traceback: the boundary re-raises",
          raised, f"raised={raised}")


# S (d) — the sweep as a standing guard: every textual use of a caught
# exception (and every request path or query) that reaches a log / print /
# die / response call in the running code must be gone or listed below with
# its reason.
# The guard's scope: the Hearth process (server.py and what it imports) and
# every child whose output it persists or hands back; operator-only CLIs and
# developer tooling are listed with their reasons instead.
_S_ROOT_FILES = ("server.py", "letta_proxy.py", "telegram_bridge.py",
                 "openai_facade.py", "hearth_comfy.py", "letta_dispatcher.py",
                 "config.py", "warnings_ledger.py")
_S_EXCLUDED_FILES = {
    "scripts/run_offline_tests.py": "the offline suite runner (developer tooling)",
    "scripts/sync_packets.py": "the share-packet sync (developer tooling)",
    "scripts/restore_proof_restore.py":
        "the restore-proof CLI: an operator's terminal, never launched by the Hearth",
}
_S_CLI_FUNCS = {
    ("scripts/check_af_import.py", "main"):
        "the .af import checker's CLI: an operator's terminal (the Threshold "
        "imports only its helpers)",
    ("scripts/check_af_import.py", "<module>"): "the same CLI's __main__ block",
    ("scripts/render_orientation.py", "main"):
        "the orientation renderer's CLI: an operator's terminal (the Hearth "
        "calls refresh_generated / refresh_continuity)",
}
_S_TOOL_RESULT_REASON = (
    "a tool body's return: the answer to the being that called the tool, in "
    "its own conversation (it runs in Letta's sandbox), not a Hearth log or "
    "response")
# (file, function, source fragment, reason) — the remaining textual uses.
_S_ALLOWED = (
    ("hearth_comfy.py", "_process_request",
     '"comfyui: request %s rejected: %s", request_id, e',
     "Hearth-authored: _validate_request raises only its own sentences (a "
     "field name, a length), never a request value — comfy probe D25"),
    ("scripts/apply_capabilities.py", "main", "die(str(e))",
     "being_config's own sentences (a manifest path it built, 'invalid being "
     "name'); the Threshold reads only this CLI's exit code"),
    ("scripts/apply_capabilities.py", "main", 'f"({e}) — reconcile refused")',
     "turn_lease's LeaseBusy: a being name, an fd number, a type name"),
    ("scripts/check_af_import.py", "streaming_smoke_turn",
     'return (False, f"stream error: {type(e).__name__}: {e}")',
     "contained: the Threshold's rehearse puts only 'stream error: <Type>' on "
     "the wire and logs the rest only under the switch (review round 2)"),
    ("scripts/manage_router.py", "_mutate",
     'return _refuse(f"{action_label} refused: {e}")',
     "SleeptimeValidationError, after the route refused unknown / inactive "
     "profiles and out-of-range frequencies: a known profile name or the "
     "fixed range"),
    ("scripts/manage_router.py", "_mutate", "words = str(e)",
     "SleeptimeLocalWorkerUnconfirmed (the needs_ack branch only): the "
     "engine's own fixed sentence plus the profile's worker model handle "
     "from the catalog — what the page shows in its confirm (O3-06)"),
    ("scripts/provisioner.py", "_attach_custom_group",
     'raise ProvisionError(f"render failed for {group}: {exc}")',
     "contained: a template renderer's own SystemExit; _failure_text() reports "
     "only the step, the model handle and the type"),
    ("scripts/provisioner.py", "provision_probe",
     'raise ProvisionError(f"scaffold failed: {exc}")',
     "contained: probe_lifecycle's die() (its own sentences, type-only for any "
     "exception); _failure_text() reports only the step, model and type"),
    ("scripts/provisioner.py", "provision_probe", "result.error = str(exc)",
     "the validation step's ProvisionError: 'validation: ...' sentences and a "
     "type name — nothing else is raised there"),
    ("scripts/provisioner.py", "provision_being", "result.error = str(exc)",
     "the same, for a prepared home"),
    ("scripts/run_session.py", "main", "die(str(e))",
     "being_config's own sentences (the manifest path it built, 'malformed "
     "YAML in <path>', 'invalid being name')"),
    ("scripts/tool_manager.py", "_ensure_bundle_dirs",
     'raise ToolManagerError(f"could not bootstrap community space: {exc}")',
     "contained: the tools route logs the type and answers with the tool "
     "names that landed"),
    ("scripts/tool_manager.py", "_attach_one",
     'raise ToolManagerError(f"render failed for {func.__name__}: {exc}")',
     "contained: as above"),
    ("scripts/tool_manager.py", "refresh_bundle",
     'raise ToolManagerError(f"render failed for {func.__name__}: {exc}")',
     "contained: as above"),
    ("telegram_bridge.py", "converse_with_hearth",
     '"the same turn in %ds", rec.error, delay)',
     "a turn-state code from the bridge's own fixed set (_RECOVERY_ERRORS: "
     "turn_unresolved / turn_in_progress / turn_uncertain); nothing else "
     "becomes _Recovering.error (arrives with OCT-02)"),
    ("transporter/transporter_router.py", "movein_apply",
     'exc.detail = (f"{exc.detail} (rollback incomplete: "',
     "the Hearth's own HTTPException detail, extended with its rollback note"),
)
_S_SINKS = {"debug", "info", "warning", "warn", "error", "critical",
            "exception", "log", "print", "die", "_die", "fail", "_refuse",
            "HTTPException", "JSONResponse", "PlainTextResponse", "Response",
            "_tg_fail", "log_action", "note", "write",
            "_log_queue_issue"}     # hearth_comfy's queue-file line (round 4)
_S_TEXT_FUNCS = {"str", "repr", "ascii", "format"}
_S_META_ATTRS = {"errno", "status_code", "code", "returncode", "lineno",
                 "colno", "pos", "category", "__name__", "__qualname__",
                 "__class__", "winerror", "status"}
_S_TB_FUNCS = {"format_exc", "print_exc", "format_exception",
               "print_exception", "format_tb", "print_tb"}


def _s_callee(f) -> str:
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return ""


def _s_files() -> list[Path]:
    out = [REPO / f for f in _S_ROOT_FILES if (REPO / f).is_file()]
    for p in sorted((REPO / "scripts").glob("*.py")):
        if p.name.startswith("test_") or (p.name.startswith("probe_")
                                         and p.name != "probe_lifecycle.py"):
            continue
        out.append(p)
    out += [p for p in sorted((REPO / "transporter").glob("*.py"))
            if not p.name.startswith("test_")]
    return out


def _s_scan(path: Path, rel: str) -> list[dict]:
    """The sweep, as code: textual uses of an except-bound exception (inside an
    f-string, str()/repr()/format(), a % format, or passed straight to a log /
    print / die / response call — its metadata attributes and type(e) are not
    text; the deliberate raw= channel is not either; nor is a str(e) that only
    feeds a comparison, such as `"no such table" in str(e)`), a task's
    .exception() reaching text, request paths / queries reaching such a call,
    logger.exception / exc_info=, and traceback printers."""
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    lines = text.splitlines()
    parent: dict = {}
    for p in ast.walk(tree):
        for c in ast.iter_child_nodes(p):
            parent[c] = p

    def func_of(node) -> str:
        cur = parent.get(node)
        while cur is not None:
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return cur.name
            cur = parent.get(cur)
        return "<module>"

    def in_return(node) -> bool:
        cur = parent.get(node)
        while cur is not None and not isinstance(
                cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            if isinstance(cur, ast.Return):
                return True
            cur = parent.get(cur)
        return False

    def hit(kind, node, detail):
        ln = getattr(node, "lineno", 0)
        return {"file": rel, "line": ln, "kind": kind, "detail": detail,
                "func": func_of(node), "in_return": in_return(node),
                "src": lines[ln - 1].strip() if 0 < ln <= len(lines) else ""}

    def feeds_compare(node) -> bool:
        """str(e) (or str(e).lower()) used only as an operand of a comparison
        — control flow, never a surface."""
        cur, p = node, parent.get(node)
        while (isinstance(p, ast.Attribute) and p.value is cur) or (
                isinstance(p, ast.Call) and p.func is cur):
            cur, p = p, parent.get(p)
        return isinstance(p, ast.Compare)

    def sink_of(node):
        cur, p = node, parent.get(node)
        while p is not None:
            if isinstance(p, (ast.FormattedValue, ast.JoinedStr, ast.Attribute,
                              ast.Tuple, ast.List, ast.keyword)) or (
                    isinstance(p, ast.BinOp)
                    and isinstance(p.op, (ast.Mod, ast.Add))):
                cur, p = p, parent.get(p)
                continue
            if isinstance(p, ast.Call) and cur is not p.func:
                name = _s_callee(p.func)
                return name if name in _S_SINKS else None
            return None
        return None

    out: list[dict] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _s_callee(node.func)
            if (isinstance(node.func, ast.Attribute) and name == "exception"
                    and _s_callee(node.func.value) in ("logger", "log", "logging",
                                                       "_logger", "LOG", "_log")):
                out.append(hit("LOGX", node, "logger.exception"))
            elif (isinstance(node.func, ast.Attribute) and name == "exception"
                    and not node.args and not node.keywords):
                par = parent.get(node)
                if sink_of(node) or isinstance(par, ast.FormattedValue) or (
                        isinstance(par, ast.Call)
                        and _s_callee(par.func) in _S_TEXT_FUNCS):
                    out.append(hit("TASKX", node, ".exception() as text"))
            for kw in node.keywords:
                if kw.arg == "exc_info" and not (
                        isinstance(kw.value, ast.Constant) and not kw.value.value):
                    out.append(hit("LOGX", node, "exc_info"))
            if (isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "traceback"
                    and name in _S_TB_FUNCS):
                out.append(hit("TB", node, name))
        req = None
        if (isinstance(node, ast.Attribute)
                and node.attr in ("url", "query_params", "client")
                and isinstance(node.value, ast.Name)
                and node.value.id in ("request", "req")):
            req = f"{node.value.id}.{node.attr}"
        elif (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
              and node.value.id == "scope" and isinstance(node.slice, ast.Constant)
              and node.slice.value in ("path", "query_string", "raw_path")):
            req = f"scope[{node.slice.value!r}]"
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr == "get" and isinstance(node.func.value, ast.Name)
              and node.func.value.id == "scope" and node.args
              and isinstance(node.args[0], ast.Constant)
              and node.args[0].value in ("path", "query_string", "raw_path")):
            req = f"scope.get({node.args[0].value!r})"
        if req and sink_of(node):
            out.append(hit("REQ", node, f"{req} -> {sink_of(node)}()"))
    for h in ast.walk(tree):
        if not isinstance(h, ast.ExceptHandler) or not h.name:
            continue
        for stmt in h.body:
            for n in ast.walk(stmt):
                if not (isinstance(n, ast.Name) and n.id == h.name
                        and isinstance(n.ctx, ast.Load)):
                    continue
                top, attrs, p = n, [], parent.get(n)
                while isinstance(p, ast.Attribute) and p.value is top:
                    attrs.append(p.attr)
                    top, p = p, parent.get(p)
                if (attrs and attrs[-1] in _S_META_ATTRS) or (
                        isinstance(p, ast.Call) and top is p.func):
                    continue
                how = None
                if isinstance(p, ast.FormattedValue):
                    how = "f-string"
                elif isinstance(p, ast.Call):
                    name = _s_callee(p.func)
                    if name in _S_TEXT_FUNCS and not feeds_compare(p):
                        how = f"{name}()"
                    elif name in _S_SINKS:
                        how = f"argument of {name}()"
                elif isinstance(p, ast.keyword) and p.arg != "raw":
                    gp = parent.get(p)
                    if isinstance(gp, ast.Call) and _s_callee(gp.func) in _S_SINKS:
                        how = f"{p.arg}= of {_s_callee(gp.func)}()"
                elif isinstance(p, ast.BinOp) and isinstance(p.op, ast.Mod):
                    how = "% format"
                elif isinstance(p, ast.Dict):
                    how = "dict value"
                if how:
                    out.append(hit("TEXT", n, how))
    return out


# Codex round 4: two flow rules on top of the text rules above.
#   FNAME  a name FOUND on disk — the target of a .glob / .rglob / .iterdir /
#          os.listdir / os.scandir / os.walk loop or assignment, and anything
#          carrying its text (.name/.stem/.suffix/.parts, str()/fspath()/
#          basename(), string methods, path methods such as with_name(),
#          slices, f-strings, '+' '%' '/'), across assignments, into closures
#          and one call deep into a same-module function's parameter — reaching
#          a log / print / die / response call, unless a labeling call sits in
#          between (a call that is not a sink ends the flow; _log_queue_issue
#          labels its name argument itself). A being's name (the variable
#          `being`) is a public identifier (PRIV-002) and is not tracked.
#   BODY   a foreign HTTP answer's body — .content / .text / .json() / .read()
#          / .aiter_* / .iter_* of a response from an HTTP call (or a parameter
#          annotated httpx.Response), and values carrying it (numeric casts end
#          the flow; the raw= channel is not a sink) — reaching a response
#          constructor or a log call, or returned from a route.
_S_FLOW_SINKS = _S_SINKS | {"StreamingResponse", "HTMLResponse"}
_S_LABELED_ARG = {"_log_queue_issue": 2}     # the callee labels this argument
_S_IDENTITY_VARS = {"being"}
_S_LISTING = {"glob", "rglob", "iterdir", "listdir", "scandir", "walk"}
_S_NAME_ATTRS = {"name", "stem", "suffix", "parts", "suffixes"}
_S_STR_METHODS = {"split", "rsplit", "partition", "rpartition", "replace",
                  "strip", "lstrip", "rstrip", "lower", "upper", "removesuffix",
                  "removeprefix", "join", "format", "casefold", "title", "get"}
_S_PATH_METHODS = {"with_name", "with_suffix", "with_stem", "joinpath",
                   "relative_to", "resolve", "absolute", "expanduser",
                   "as_posix"}
_S_FLOW_TEXT_FUNCS = {"str", "repr", "fspath", "basename", "format"}
_S_HTTP_METHODS = {"post", "put", "patch", "delete", "request", "send",
                   "urlopen", "get"}
_S_BODY_ATTRS = {"content", "text"}
_S_BODY_METHODS = {"json", "read", "aiter_raw", "aiter_bytes", "aiter_text",
                   "aiter_lines", "iter_bytes", "iter_text", "iter_lines",
                   "iter_raw"}
_S_ROUTE_DECOS = {"get", "post", "put", "patch", "delete", "api_route"}
# (file, function) -> reason: flows the rules see, allowed as they stand.
_S_FLOW_ALLOWED = {
    ("letta_proxy.py", "passthrough"):
        "BODY: relays a 2xx answer — the caged client's own data; every other "
        "status becomes fixed text + ref (review round 4)",
    ("scripts/probe_lifecycle.py", "_remove_orchestra_path"):
        "FNAME: the Hearth-owned Orchestra tree, whose names the Conductor "
        "itself writes (<being>__<date>.log, the program entry)",
    ("scripts/probe_lifecycle.py", "_drain_images_queue_subdir"):
        "FNAME: runs only on a hearth-probe-* disposable home (assert_name_safe)"
        " — its files are test artifacts, never a being's",
    ("scripts/probe_lifecycle.py", "_drain_scaffold_subdir"):
        "FNAME: the same — a disposable probe home only",
    ("scripts/probe_lifecycle.py", "cmd_doctor"):
        "FNAME: the doctor CLI — an operator's terminal",
}


def _s_scan_flows(path: Path, rel: str) -> list[dict]:
    """The FNAME and BODY rules above, per function."""
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    lines = text.splitlines()
    parent: dict = {}
    for p in ast.walk(tree):
        for c in ast.iter_child_nodes(p):
            parent[c] = p
    funcs = [n for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    by_name = {f.name: f for f in funcs}

    def owner(node):
        cur = parent.get(node)
        while cur is not None and not isinstance(
                cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            cur = parent.get(cur)
        return cur

    def unwrap(node):
        while (isinstance(node, ast.Call) and _s_callee(node.func) in
               ("sorted", "list", "reversed", "enumerate", "tuple", "set")
               and node.args):
            node = node.args[0]
        return node

    def names(t) -> set:
        return {n.id for n in ast.walk(t) if isinstance(n, ast.Name)}

    def carries(expr, tainted, source) -> bool:
        if source(expr):
            return True
        if isinstance(expr, ast.Name):
            return expr.id in tainted
        if isinstance(expr, ast.Attribute):
            return (expr.attr in _S_NAME_ATTRS
                    and carries(expr.value, tainted, source))
        if isinstance(expr, ast.Subscript):
            return carries(expr.value, tainted, source)
        if isinstance(expr, ast.JoinedStr):
            return any(carries(v.value, tainted, source) for v in expr.values
                       if isinstance(v, ast.FormattedValue))
        if isinstance(expr, ast.BinOp) and isinstance(
                expr.op, (ast.Add, ast.Mod, ast.Div)):
            return (carries(expr.left, tainted, source)
                    or carries(expr.right, tainted, source))
        if isinstance(expr, ast.Call):
            name = _s_callee(expr.func)
            if name in _S_FLOW_TEXT_FUNCS and expr.args:
                return carries(expr.args[0], tainted, source)
            if isinstance(expr.func, ast.Attribute) and name in _S_STR_METHODS:
                return carries(expr.func.value, tainted, source)
            if isinstance(expr.func, ast.Attribute) and name in _S_PATH_METHODS:
                return (carries(expr.func.value, tainted, source)
                        or any(carries(a, tainted, source) for a in expr.args))
            return False
        if isinstance(expr, (ast.Tuple, ast.List)):
            return any(carries(e, tainted, source) for e in expr.elts)
        if isinstance(expr, ast.IfExp):
            return (carries(expr.body, tainted, source)
                    or carries(expr.orelse, tainted, source))
        if isinstance(expr, ast.Await):
            return carries(expr.value, tainted, source)
        return False

    def propagate(fn, seeded, source, iter_source) -> set:
        tainted = set(seeded)
        for _ in range(5):
            before = len(tainted)
            for node in ast.walk(fn):
                if owner(node) is not fn:
                    continue
                if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                    it = unwrap(node.iter)
                    if iter_source(it) or carries(it, tainted, source):
                        tainted |= names(node.target)
                    elif (isinstance(node.target, ast.Tuple)
                          and isinstance(it, (ast.Tuple, ast.List))):
                        for row in it.elts:          # for a, b in ((X, Y), ...)
                            if isinstance(row, (ast.Tuple, ast.List)):
                                for i, el in enumerate(row.elts):
                                    if i < len(node.target.elts) and (
                                            iter_source(el)
                                            or carries(el, tainted, source)):
                                        tainted |= names(node.target.elts[i])
                elif isinstance(node, ast.Assign):
                    if (iter_source(node.value)
                            or carries(node.value, tainted, source)):
                        for t in node.targets:
                            tainted |= names(t)
                elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) \
                        and node.value is not None:
                    if carries(node.value, tainted, source):
                        tainted |= names(node.target)
            if len(tainted) == before:
                break
        return tainted

    def sink_of(node):
        cur, p = node, parent.get(node)
        while p is not None:
            if isinstance(p, (ast.FormattedValue, ast.JoinedStr, ast.Tuple,
                              ast.List)) or (
                    isinstance(p, ast.BinOp)
                    and isinstance(p.op, (ast.Mod, ast.Add))) or (
                    isinstance(p, ast.Attribute) and p.value is cur
                    and p.attr in _S_NAME_ATTRS | _S_BODY_ATTRS):
                cur, p = p, parent.get(p)
                continue
            if isinstance(p, ast.keyword):
                if p.arg == "raw":
                    return None
                cur, p = p, parent.get(p)
                continue
            if isinstance(p, ast.Call) and cur is not p.func:
                name = _s_callee(p.func)
                if name not in _S_FLOW_SINKS:
                    return None
                idx = _S_LABELED_ARG.get(name)
                if idx is not None and idx < len(p.args) and p.args[idx] is cur:
                    return None
                return name
            return None
        return None

    def hit(kind, node, fn, detail):
        ln = getattr(node, "lineno", 0)
        return {"file": rel, "line": ln, "kind": kind, "detail": detail,
                "func": fn.name, "in_return": False,
                "src": lines[ln - 1].strip() if 0 < ln <= len(lines) else ""}

    out: list[dict] = []

    def no_source(_e):
        return False

    def listing(it):
        it = unwrap(it)
        return isinstance(it, ast.Call) and _s_callee(it.func) in _S_LISTING

    seeds = {f.name: set() for f in funcs}

    def all_taint():
        result = {}
        for f in funcs:                  # breadth-first: outer before inner
            start = set(seeds[f.name])
            enclosing = owner(f)
            if enclosing is not None and enclosing.name in result:
                start |= result[enclosing.name]       # closure captures
            result[f.name] = propagate(f, start, no_source, listing)
        return result

    for _round in range(3):
        changed = False
        taint = all_taint()
        for f in funcs:
            for node in ast.walk(f):
                if not (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id in by_name
                        and node.func.id not in _S_FLOW_SINKS):
                    continue
                target = by_name[node.func.id]
                params = [a.arg for a in target.args.args]
                pairs = list(zip(params, node.args)) + [
                    (k.arg, k.value) for k in node.keywords if k.arg in params]
                for pname, arg in pairs:
                    if (carries(arg, taint[f.name], no_source)
                            and pname not in seeds[target.name]):
                        seeds[target.name].add(pname)
                        changed = True
        if not changed:
            break
    taint = all_taint()
    for fn in funcs:
        tainted = taint[fn.name] - _S_IDENTITY_VARS
        if not tainted:
            continue
        for node in ast.walk(fn):
            if (owner(node) is fn and isinstance(node, ast.Name)
                    and isinstance(node.ctx, ast.Load) and node.id in tainted):
                sink = sink_of(node)
                if sink:
                    out.append(hit("FNAME", node, fn, f"{node.id} -> {sink}()"))

    for fn in funcs:
        holders = set()
        for a in fn.args.args:
            if a.annotation is not None and ast.unparse(a.annotation) == "httpx.Response":
                holders.add(a.arg)
        for node in ast.walk(fn):
            if owner(node) is not fn or not isinstance(node, ast.Assign):
                continue
            v = node.value.value if isinstance(node.value, ast.Await) else node.value
            if (isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute)
                    and v.func.attr in _S_HTTP_METHODS):
                recv = v.func.value
                rname = recv.id if isinstance(recv, ast.Name) else _s_callee(recv)
                if v.func.attr == "get" and not (
                        isinstance(node.value, ast.Await)
                        or any(k in rname.lower() for k in
                               ("client", "session", "http", "requests"))):
                    continue
                for t in node.targets:
                    holders |= names(t)
        if not holders:
            continue

        def body_source(e, holders=holders):
            if (isinstance(e, ast.Attribute) and isinstance(e.value, ast.Name)
                    and e.value.id in holders and e.attr in _S_BODY_ATTRS):
                return True
            return (isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute)
                    and isinstance(e.func.value, ast.Name)
                    and e.func.value.id in holders
                    and e.func.attr in _S_BODY_METHODS)

        bodies = propagate(fn, set(), body_source, lambda _it: False)
        is_route = any(isinstance(d, ast.Call)
                       and _s_callee(d.func) in _S_ROUTE_DECOS
                       for d in fn.decorator_list)
        for node in ast.walk(fn):
            if owner(node) is not fn:
                continue
            if isinstance(node, ast.Call) and _s_callee(node.func) in _S_FLOW_SINKS:
                args = list(node.args) + [k.value for k in node.keywords
                                          if k.arg != "raw"]
                if any(carries(a, bodies, body_source) for a in args):
                    out.append(hit("BODY", node, fn,
                                   f"-> {_s_callee(node.func)}()"))
            if (is_route and isinstance(node, ast.Return)
                    and node.value is not None
                    and carries(node.value, bodies, body_source)):
                out.append(hit("BODY", node, fn, "returned from a route"))
    return out


def _s_sweep():
    """(unlisted hits, allow-list entries that matched nothing)."""
    hits: list[dict] = []
    for p in _s_files():
        rel = str(p.relative_to(REPO))
        if rel in _S_EXCLUDED_FILES:
            continue
        hits += _s_scan(p, rel) + _s_scan_flows(p, rel)
    seen, unlisted, used, used_flow = set(), [], set(), set()
    for h in hits:
        key = (h["file"], h["line"], h["kind"])
        if key in seen:
            continue
        seen.add(key)
        if (h["file"], h["func"]) in _S_CLI_FUNCS:
            continue
        if (h["file"].startswith("scripts/register_") and h["in_return"]
                and h["kind"] == "TEXT"):
            continue
        if (h["kind"] in ("FNAME", "BODY")
                and (h["file"], h["func"]) in _S_FLOW_ALLOWED):
            used_flow.add((h["file"], h["func"]))
            continue
        match = [i for i, (f, fn, frag, _r) in enumerate(_S_ALLOWED)
                 if f == h["file"] and fn == h["func"] and frag in h["src"]]
        if match:
            used.update(match)
            continue
        unlisted.append(h)
    stale = [_S_ALLOWED[i][:3] for i in range(len(_S_ALLOWED)) if i not in used]
    stale += [key for key in _S_FLOW_ALLOWED if key not in used_flow]
    return unlisted, stale


def run_sd() -> None:
    print("S (d). the sweep as a standing guard")
    unlisted, stale = _s_sweep()
    check("S11 the sweep: no exception text, request path, traceback, name "
          "found on disk or foreign response body reaches a log / print / die "
          "/ response call in the running Hearth or a captured child, except "
          "the listed, justified uses",
          not unlisted,
          "; ".join(f"{h['file']}:{h['line']} {h['kind']} ({h['detail']}) in "
                    f"{h['func']}" for h in unlisted[:12])
          + (f" … +{len(unlisted) - 12}" if len(unlisted) > 12 else ""))
    check("S11b every listed exception still matches a real site (a stale entry "
          "would silently widen the list)", not stale, f"stale={stale}")

    # S11c — the scanner's own rules, on a synthetic snippet.
    snippet = "\n".join([
        "import logging",                                        # 1
        "logger = logging.getLogger('x')",                       # 2
        "def f(request):",                                       # 3
        "    try:",                                              # 4
        "        pass",                                          # 5
        "    except OSError as e:",                              # 6
        "        if 'no such table' in str(e).lower():",         # 7 logic
        "            return 0",                                  # 8
        "        logger.warning('code %s', e.errno)",            # 9 metadata
        "        log_failure(logger, 'r', raw=e)",               # 10 opt-in
        "        logger.warning('failed: %s', e)",               # 11 TEXT
        "        raise ValueError(f'bad: {e}')",                 # 12 TEXT
        "    logger.info('path %s', request.url.path)",          # 13 REQ
    ])
    with tempfile.TemporaryDirectory() as td:
        snip = Path(td) / "snippet.py"
        snip.write_text(snippet, encoding="utf-8")
        found = sorted((h["kind"], h["line"]) for h in _s_scan(snip, "snippet.py"))
    check("S11c the scanner itself: a comparison, an errno and the raw= line are "
          "not text; a log argument, an f-string and a request path are",
          found == [("REQ", 13), ("TEXT", 11), ("TEXT", 12)], f"found={found}")

    # S11d — the flow rules (Codex round 4), on a synthetic snippet.
    flow_snippet = "\n".join([
        "import logging",                                             # 1
        "logger = logging.getLogger('x')",                            # 2
        "def sweep(queue_dir, being):",                               # 3
        "    for p in sorted(queue_dir.glob('*.request.json')):",     # 4
        "        rid = p.name.split('.', 1)[0]",                      # 5
        "        logger.warning('bad %s for %s', rid, being)",        # 6 FNAME
        "        logger.info('ok %s', _queue_label(p.name))",         # 7 labeled
        "        _log_queue_issue(30, 'x %s %s', p.name, rid)",       # 8 FNAME (rid)
        "        helper(p)",                                          # 9
        "def helper(path):",                                          # 10
        "    print(f'moved {path.name}')",                            # 11 FNAME
        "async def relay(client):",                                   # 12
        "    r = await client.get('http://x')",                       # 13
        "    n = int(r.json()['retry'])",                             # 14 a cast
        "    logger.info('retry %s', n)",                             # 15
        "    note('x', raw=r.text)",                                  # 16 raw=
        "    return JSONResponse(content=r.json())",                  # 17 BODY
    ])
    with tempfile.TemporaryDirectory() as td:
        snip = Path(td) / "flows.py"
        snip.write_text(flow_snippet, encoding="utf-8")
        found = sorted((h["kind"], h["line"])
                       for h in _s_scan_flows(snip, "flows.py"))
    check("S11d the flow rules: a listed file's derived id, a name passed one "
          "call deep and a relayed JSON body are caught; a labeled name, a "
          "being's name, the labeler's own argument, a numeric cast and the "
          "raw= line are not",
          found == [("BODY", 17), ("FNAME", 6), ("FNAME", 8), ("FNAME", 11)],
          f"found={found}")


# ── Y — Codex round 4 ───────────────────────────────────────────────────────
# Y (a): the Hands proxy relayed an upstream HTTP error BODY verbatim
# (passthrough copied the returned httpx.Response) and an established SSE
# stream's error frame as raw bytes — neither raises, so no boundary ran.
# Codex's reproduction: the actual router through httpx.ASGITransport with a
# synthetic scoped token and a fake upstream, switch off and on.
_REAL_ASYNC_CLIENT = httpx.AsyncClient     # the test's own transport client
Y_RUN = "run-00000000-0000-4000-8000-0000000000a3"   # a non-sentinel run id


class _UpStream:
    def __init__(self, status: int, chunks, exc: BaseException | None = None):
        self.status_code = status
        self._chunks = list(chunks)
        self._exc = exc               # raised after the chunks (a cut stream)

    async def aiter_raw(self):
        for c in self._chunks:
            yield c
        if self._exc is not None:
            raise self._exc

    async def aclose(self):
        pass


class _UpClient:
    """letta_proxy's httpx.AsyncClient against a fake Letta: a plain request
    answers `plain` (status, JSON body); a stream answers `stream` (status,
    raw chunks); the cid->agent read answers AGENT. Since fix round 3 (Grok
    M2) a run-scoped GET /v1/agents/{id} reads its row with get() - to scrub
    it before it crosses - so every other get() answers `plain` too."""
    plain: tuple = (200, {})
    stream: tuple = (200, [])

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        if "/v1/conversations/" not in url:
            return await self.request("GET", url, headers=headers)
        return types.SimpleNamespace(status_code=200,
                                     json=lambda: {"agent_id": AGENT})

    async def request(self, method, url, content=None, headers=None):
        status, body = _UpClient.plain
        return httpx.Response(status, json=body,
                              request=httpx.Request(method, url))

    def build_request(self, method, url, content=None, headers=None):
        return types.SimpleNamespace(
            method=method, url=url, content=content, headers=headers)

    async def send(self, req, stream=False):
        if not turn_post(req):
            return await send_plain(self, req)
        status, chunks, *exc = _UpClient.stream
        return _UpStream(status, chunks, exc[0] if exc else None)

    async def aclose(self):
        pass


def _drive_proxy_up(method: str, path: str, *, raw: bool = False,
                    body: bytes | None = None):
    """The real proxy router behind httpx.ASGITransport with _UpClient as its
    upstream. Returns (status, body bytes, log lines, every lock released)."""
    locks: dict = {}

    async def _go():
        router = letta_proxy.create_letta_proxy_router(
            lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
            "http://127.0.0.1:9", "upstream-placeholder",
            agent_for_token=lambda t: {"tok-errb": AGENT}.get(t),
            lease=_ProxyLease())
        app = FastAPI()
        app.include_router(router)
        async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app),
                                      base_url="http://proxy.test") as c:
            r = await c.request(method, path, content=body,
                                headers={"authorization": "Bearer tok-errb",
                                         "content-type": "application/json"})
        # An upstream error answer is still drained by the stream owner after
        # the handler has answered: wait (bounded) for its release.
        loop = asyncio.get_running_loop()
        end = loop.time() + 3.0
        while loop.time() < end and any(lk.locked() for lk in locks.values()):
            await asyncio.sleep(0.01)
        return r, not any(lk.locked() for lk in locks.values())

    hx = logging.getLogger("httpx")
    saved = hx.level
    hx.setLevel(logging.WARNING)      # the test client's own URL log (client-side)
    try:
        with _captured(raw=raw) as cap, \
                mock.patch.object(letta_proxy.httpx, "AsyncClient", _UpClient):
            r, released = asyncio.run(_go())
    finally:
        hx.setLevel(saved)
    return r.status_code, r.content, cap.lines, released


Y_GOOD1 = b'data: {"message_type":"assistant_message","content":"hello"}\n\n'
Y_DONE = b"data: [DONE]\n\n"


def _y_error_frame() -> bytes:
    return (b"event: error\ndata: "
            + json.dumps({"detail": _sentinel_text()}).encode() + b"\n\n")


def run_ya() -> None:
    print("Y (a). the Hands proxy never relays an upstream error's text")
    turn = "/v1/conversations/conv-errb/messages"
    turn_body = b'{"messages": [{"role": "user", "content": "hi"}]}'

    _UpClient.plain = (500, {"detail": _sentinel_text()})
    st, body, lines, _rel = _drive_proxy_up("GET", f"/v1/agents/{AGENT}")
    text, log = body.decode("utf-8", "replace"), "\n".join(lines)
    ref = _wire_ref(text)
    check("Y1 an upstream HTTP 500 on a plain route: still 500, fixed text + "
          "ref, never the upstream body; the log names the route template "
          "and the ref, nothing private",
          st == 500 and ref is not None and not _leaks(text)
          and any(ref in ln and "/v1/agents/{agent_id}" in ln for ln in lines)
          and not _leaks(log),
          f"status={st} body={text[:100]!r} log_leaks={_leaks(log)}")

    st, body, lines, _rel = _drive_proxy_up("GET", f"/v1/agents/{AGENT}",
                                            raw=True)
    text = body.decode("utf-8", "replace")
    ref = _wire_ref(text)
    check("Y1b switch on: the upstream body reaches the LOG on the raw line "
          "under the same ref, never the wire",
          st == 500 and ref is not None and not _leaks(text)
          and any(ref in ln and "error detail" in ln and CRED in ln
                  for ln in lines), f"status={st} ref={ref}")

    # Y1c (fix round 3, Grok M2): a 2xx agent read whose body is not the
    # asked agent's row (no id, the sentinel inside) is never relayed.
    saved_plain = _UpClient.plain
    _UpClient.plain = (200, {"agent_id": AGENT, "detail": _sentinel_text()})
    try:
        st, body, lines, _rel = _drive_proxy_up("GET", f"/v1/agents/{AGENT}")
    finally:
        _UpClient.plain = saved_plain
    text, log = body.decode("utf-8", "replace"), "\n".join(lines)
    ref = _wire_ref(text)
    check("Y1c a 2xx agent read that is not the asked agent's row is never "
          "relayed: 502, fixed text + ref; nothing of it on the wire or in "
          "the log",
          st == 502 and ref is not None and not _leaks(text)
          and any(ref in ln for ln in lines) and not _leaks(log),
          f"status={st} body={text[:100]!r} log_leaks={_leaks(log)}")

    stream = Y_GOOD1 + _y_error_frame() + Y_DONE
    i, n = len(Y_GOOD1), len(_y_error_frame())
    cuts = [i + 3, i + 9, i + n - 1]       # inside "event", after "event: e",
    chunks = [stream[:cuts[0]], stream[cuts[0]:cuts[1]],   # between its "\n\n"
              stream[cuts[1]:cuts[2]], stream[cuts[2]:]]
    for raw in (False, True):
        _UpClient.stream = (200, chunks)
        st, body, lines, released = _drive_proxy_up("POST", turn, raw=raw,
                                                     body=turn_body)
        text, log = body.decode("utf-8", "replace"), "\n".join(lines)
        ref = _wire_ref(text)
        tag = "Y2b switch on" if raw else "Y2"
        ok = (st == 200 and body.startswith(Y_GOOD1) and body.endswith(Y_DONE)
              and b"event: error\n" in body and ref is not None
              and not _leaks(text) and released
              and any(ref in ln and "upstream error frame" in ln for ln in lines))
        if raw:
            ok = ok and any(ref in ln and "error detail" in ln and CRED in ln
                            for ln in lines)
        else:
            ok = ok and not _leaks(log)
        check(f"{tag}: an SSE error frame split across four chunks in an "
              "established stream is replaced by a content-free error frame + "
              "ref; the frames around it pass byte for byte; the lock is "
              "released" + ("; the frame reaches only the raw log line"
                            if raw else "; nothing private in the log"),
              ok, f"status={st} released={released} wire_leaks={_leaks(text)} "
                  f"body_head={body[:90]!r}")

    em = {"message_type": "error_message", "error_type": "llm_error",
          "message": _sentinel_text(), "detail": _sentinel_text(),
          "run_id": Y_RUN, "seq_id": 7}
    _UpClient.stream = (200, [Y_GOOD1, b"data: " + json.dumps(em).encode()
                              + b"\n\n", Y_DONE])
    st, body, lines, released = _drive_proxy_up("POST", turn, body=turn_body)
    text = body.decode("utf-8", "replace")
    frames = [f for f in text.split("\n\n") if '"error_message"' in f]
    try:
        scrubbed = json.loads(frames[0].split("data: ", 1)[1]) if frames else {}
    except Exception:
        scrubbed = {}
    check("Y3 a Letta error_message data frame stays an error_message frame "
          "(type, run, sequence kept) with its message replaced by fixed text "
          "+ ref and its detail cleared",
          st == 200 and not _leaks(text) and released
          and scrubbed.get("error_type") == "llm_error"
          and scrubbed.get("run_id") == Y_RUN and scrubbed.get("seq_id") == 7
          and scrubbed.get("detail") is None
          and _wire_ref(str(scrubbed.get("message"))) is not None
          and body.startswith(Y_GOOD1) and body.endswith(Y_DONE),
          f"status={st} scrubbed={str(scrubbed)[:120]!r} leaks={_leaks(text)}")

    _UpClient.stream = (500, [json.dumps({"detail": _sentinel_text()}).encode()])
    st, body, lines, released = _drive_proxy_up("POST", turn, body=turn_body)
    text, log = body.decode("utf-8", "replace"), "\n".join(lines)
    ref = _wire_ref(text)
    check("Y4 an upstream error ANSWER on the stream route: its status with "
          "fixed text + ref, never its body; drained and the lock released",
          st == 500 and ref is not None and not _leaks(text) and released
          and any(ref in ln for ln in lines) and not _leaks(log),
          f"status={st} released={released} body={text[:100]!r}")

    flt = getattr(letta_proxy, "_ErrorFrameFilter", None)
    secret = _sentinel_text().encode()
    y5 = (b": keepalive\r\n\r\n" + b'data: {"a": 1}\r\n\r\n'
          + b"event: error\r\ndata: " + secret + b"\r\n\r\n"
          + b"id: 9\rdata: {\"b\": 2}\r\r"
          + b'data: {"message_type": "error_message", "error_type": "x", '
            b'"message": "' + secret + b'", "run_id": "run-y5"}\n\n'
          + Y_DONE)
    mask = re.compile(rb"\(ref: [0-9a-f]{8}\)")
    outs = set()
    whole = b""
    if flt is not None:
        with _captured():
            f = flt(BEING)
            whole = f.feed(y5) + f.close()
            outs.add(mask.sub(b"(ref: R)", whole))
            for cut in range(1, len(y5)):
                f = flt(BEING)
                got = f.feed(y5[:cut]) + f.feed(y5[cut:]) + f.close()
                outs.add(mask.sub(b"(ref: R)", got))
    check("Y5 the frame filter, split at every byte: one result, the same as "
          "unsplit — the keep-alive, data, CR-only and [DONE] frames byte for "
          "byte, both error shapes replaced, nothing private",
          flt is not None and len(outs) == 1
          and b": keepalive\r\n\r\n" in whole and b'data: {"a": 1}\r\n\r\n' in whole
          and b"id: 9\rdata: {\"b\": 2}\r\r" in whole and whole.endswith(Y_DONE)
          and whole.count(b"(ref: ") == 2 and not _leaks(whole.decode("utf-8", "replace")),
          f"filter={'present' if flt else 'missing'} distinct={len(outs)}")


# Y (b): uvicorn's own access log wrote every request's concrete path and full
# query string to the journal. Codex's reproduction: the actual app's request
# through installed uvicorn's H11Protocol / RequestResponseCycle with an
# in-memory connection — no listener, no service.
Y_QUERY = "QUERY-SENTINEL-review"
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")


class _H11Transport:
    def __init__(self) -> None:
        self.out = bytearray()
        self.closed = False

    def get_extra_info(self, name, default=None):
        return {"sockname": ("127.0.0.1", 8094),
                "peername": ("127.0.0.1", 50123)}.get(name, default)

    def write(self, data) -> None:
        self.out += data

    def close(self) -> None:
        self.closed = True

    def is_closing(self) -> bool:
        return self.closed

    def pause_reading(self) -> None:
        pass

    def resume_reading(self) -> None:
        pass

    def set_protocol(self, _p) -> None:
        pass

    # what a WebSocket protocol taking the connection over may also call
    def set_write_buffer_limits(self, high=None, low=None) -> None:
        pass

    def get_write_buffer_size(self) -> int:
        return 0

    def abort(self) -> None:
        self.closed = True

    def can_write_eof(self) -> bool:
        return False

    def write_eof(self) -> None:
        pass


@contextlib.contextmanager
def _uvicorn_logging_restored():
    saved = {}
    for name in _UVICORN_LOGGERS:
        lg = logging.getLogger(name)
        saved[name] = (lg.handlers[:], lg.propagate, lg.level)
    try:
        yield
    finally:
        for name, (handlers, propagate, level) in saved.items():
            lg = logging.getLogger(name)
            lg.handlers = handlers
            lg.propagate = propagate
            lg.setLevel(level)


def _launch_kwargs() -> tuple[dict, dict]:
    """The production launch kwargs (the pre-fix tree passed only log_level)."""
    main = getattr(server, "UVICORN_RUN_KWARGS", None) or {"log_level": "info"}
    proxy = (getattr(server, "PROXY_UVICORN_KWARGS", None)
             or {"log_level": "warning"})
    return dict(main), dict(proxy)


def _drive_uvicorn(*, with_proxy_config: bool, extra_headers: bytes = b""):
    """One request through installed uvicorn exactly as a production connection
    meets it: the main Config (and, after a normal start-up, the Hands door's
    Config the lifespan builds), THEN the per-connection protocol the Config
    selects (HttpTools here, as in production) — which reads whether uvicorn's
    access logger is live, and hands an upgrade to the WebSocket protocol the
    Config loaded, if any — and only then the capture. Returns (raw response,
    log lines, the protocol's access_log flag, access logger has handlers)."""
    import uvicorn
    from uvicorn.server import ServerState
    main_kw, proxy_kw = _launch_kwargs()
    path = f"/api/session-logs/{BEING}/{X_FILE}?tail_bytes=bad&note={Y_QUERY}"

    async def _go(cap):
        config = uvicorn.Config(server.app, **main_kw)
        if with_proxy_config:
            uvicorn.Config(server.proxy_app, **proxy_kw)
        config.load()
        live = logging.getLogger("uvicorn.access").hasHandlers()
        state = ServerState()
        proto = config.http_protocol_class(config=config, server_state=state,
                                           app_state={},
                                           _loop=asyncio.get_running_loop())
        for name in _UVICORN_LOGGERS:
            logging.getLogger(name).addHandler(cap)
        t = _H11Transport()
        proto.connection_made(t)
        proto.data_received(f"GET {path} HTTP/1.1\r\nHost: errb.test\r\n"
                            .encode() + extra_headers + b"\r\n")
        loop = asyncio.get_running_loop()
        end = loop.time() + 5.0
        while loop.time() < end:
            if t.out and not [tk for tk in state.tasks if not tk.done()]:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)        # let a protocol's trailing log line land
        return bytes(t.out), proto.access_log, live

    with _uvicorn_logging_restored(), _captured() as cap:
        try:
            out, access_flag, live = asyncio.run(_go(cap))
        finally:
            for name in _UVICORN_LOGGERS:
                with contextlib.suppress(ValueError):
                    logging.getLogger(name).removeHandler(cap)
    return out, cap.lines, access_flag, live


def run_yb() -> None:
    print("Y (b). uvicorn's access log never writes a concrete path or query")
    tree = ast.parse((REPO / "server.py").read_text(encoding="utf-8"))
    run_ok = cfg_ok = False
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "uvicorn"):
            continue
        spread = {k.value.id for k in node.keywords
                  if k.arg is None and isinstance(k.value, ast.Name)}
        explicit = {k.arg for k in node.keywords if k.arg}
        if node.func.attr == "run":
            run_ok = ("UVICORN_RUN_KWARGS" in spread
                      and not {"access_log", "log_level", "ws"} & explicit)
        if (node.func.attr == "Config" and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "proxy_app"):
            cfg_ok = ("PROXY_UVICORN_KWARGS" in spread
                      and not {"access_log", "log_level", "ws"} & explicit)
    main_kw = getattr(server, "UVICORN_RUN_KWARGS", {}) or {}
    proxy_kw = getattr(server, "PROXY_UVICORN_KWARGS", {}) or {}
    check("Y6 the production launch (the unit's ExecStart runs server.py): "
          "uvicorn.run(app, **UVICORN_RUN_KWARGS) and the Hands door's "
          "uvicorn.Config(proxy_app, **PROXY_UVICORN_KWARGS), both "
          "access_log=False and (round 5) ws='none'",
          run_ok and cfg_ok and main_kw.get("access_log") is False
          and proxy_kw.get("access_log") is False
          and main_kw.get("ws") == "none" and proxy_kw.get("ws") == "none",
          f"run={run_ok} proxy_config={cfg_ok} main={main_kw} proxy={proxy_kw}")

    needles = X_NEEDLES + (Y_QUERY,)
    out, lines, access_flag, _live = _drive_uvicorn(with_proxy_config=False)
    log = "\n".join(lines)
    check("Y7a the private-path request with a query value through installed "
          "uvicorn (the Hands door not bound): the app's 422, and no logger "
          "writes the filename or the query value",
          out.startswith(b"HTTP/1.1 422") and access_flag is False
          and not any(n in log for n in needles)
          and any(X_TEMPLATE in ln for ln in lines),
          f"status_line={out[:20]!r} access_log={access_flag} "
          f"leaks={[n for n in needles if n in log]}")

    out, lines, access_flag, live = _drive_uvicorn(with_proxy_config=True)
    log = "\n".join(lines)
    check("Y7b after a normal start-up (the main Config, then the Hands "
          "door's): uvicorn's access logger has no handler at all — its "
          "silence no longer depends on the door's log level",
          live is False and access_flag is False
          and not any(n in log for n in needles),
          f"handlers={live} access_log={access_flag}")


# Y (c): the proxy's path sanitizer tested SPELLING, so any lowercase phrase
# joined by hyphens or underscores was logged verbatim at the 405 catch-all.
# Codex's reproduction: GET /v1/files/private-transcript-line/download through
# the actual router.
def _proxy_block_lines(path: str) -> tuple[int, list[str]]:
    locks: dict = {}
    hx = logging.getLogger("httpx")
    saved = hx.level
    hx.setLevel(logging.WARNING)       # the test client's own URL log
    try:
        with _captured() as cap:
            router = letta_proxy.create_letta_proxy_router(
                lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
                "http://127.0.0.1:9", "upstream-placeholder",
                agent_for_token=lambda _t: None, lease=_ProxyLease())
            app = FastAPI()
            app.include_router(router)
            r = TestClient(app, raise_server_exceptions=False).get(path)
    finally:
        hx.setLevel(saved)
    return r.status_code, [ln for ln in cap.lines if "BLOCK" in ln]


def run_yc() -> None:
    print("Y (c). the BLOCK line keeps only Letta's own path words")
    st, lines = _proxy_block_lines("/v1/files/private-transcript-line/download")
    check("Y8 Codex's all-lowercase phrase at the catch-all: the 405, and the "
          "line is exactly 'BLOCK GET /v1/files/<seg>/download -> 405 (not "
          "forwarded)'",
          st == 405 and len(lines) == 1
          and lines[0].endswith("BLOCK GET /v1/files/<seg>/download -> 405 "
                                "(not forwarded)")
          and "private-transcript-line" not in lines[0],
          f"status={st} lines={lines}")

    words = [f"private-phrase-{c}" for c in "abcdefghijklmnopqrstuvwxyzabcd"]
    st, lines = _proxy_block_lines("/v1/agents/" + "/".join(words) + "/messages")
    line = lines[0] if lines else ""
    shown = line.split("BLOCK GET ", 1)[-1].split(" -> ", 1)[0]
    check("Y9 a 30-segment path: the logged path stops after 8 segments with "
          "'…' — no phrase, and every kept segment is a fixed Letta word or a "
          "placeholder",
          st == 405 and len(lines) == 1 and "private-phrase" not in line
          and shown.endswith("/…") and shown.count("/") <= 9
          and all(seg in ("", "…", "<seg>", "<id>")
                  or seg in letta_proxy.__dict__.get("_LETTA_PATH_WORDS", ())
                  for seg in shown.split("/")),
          f"status={st} shown={shown!r}")


# Y (d): the ComfyUI watcher logged a queue file's NAME — and the request id
# taken from it — although it globs ANY *.request.json. Codex's reproduction:
# a synthetic Images queue holding a privately named file with
# "{invalid-json", through the actual _process_request.
Y_QNAME = f"SENTINEL-private-note-{CRED}"


def _drive_queue(name: str, content: str, *, raw: bool = False):
    hc = server.hearth_comfy
    with tempfile.TemporaryDirectory() as td, _captured(raw=raw) as cap:
        root = Path(td) / "beings"
        qd = root / BEING / "Images" / hc.QUEUE_DIR_NAME
        qd.mkdir(parents=True)
        req = qd / f"{name}.request.json"
        req.write_text(content, encoding="utf-8")
        asyncio.run(hc._process_request(root, BEING, qd, req))
        answered = (qd / f"{name}.result.json").exists()
        removed = not req.exists()
    return cap.lines, answered, removed


def run_yd() -> None:
    print("Y (d). a ComfyUI line names a queue file only when the house named it")
    ref_re = re.compile(r"\[ref=([0-9a-f]{8})\]")
    lines, answered, removed = _drive_queue(Y_QNAME, "{invalid-json")
    log = "\n".join(lines)
    check("Y10 Codex's malformed queue file (a private name, '{invalid-json'): "
          "answered and removed as before; the line says 'JSONDecodeError' and "
          "names the file by digest + ref, never by its name",
          answered and removed and "<queue file #" in log
          and "JSONDecodeError" in log and ref_re.search(log) is not None
          and not _leaks(log),
          f"answered={answered} removed={removed} leaks={_leaks(log)}")

    rejected = json.dumps({"schema_version": "9", "request_id": Y_QNAME,
                           "being": BEING, "workflow": "flux_schnell",
                           "prompt": "hello"})
    lines, answered, removed = _drive_queue(Y_QNAME, rejected)
    log = "\n".join(lines)
    check("Y11 a readable but rejected request with a private name: the "
          "rejection keeps the house's own sentence (the field it failed), "
          "names the file by digest + ref, never by its name",
          answered and removed and "schema_version" in log
          and "<queue file #" in log and ref_re.search(log) is not None
          and not _leaks(log),
          f"answered={answered} removed={removed} leaks={_leaks(log)}")

    lines, _answered, _removed = _drive_queue(Y_QNAME, "{invalid-json",
                                              raw=True)
    m = ref_re.search("\n".join(lines))
    check("Y12 switch on: the name reaches the log only on the raw line, under "
          "the same ref",
          m is not None
          and any(m.group(1) in ln and "error detail" in ln
                  and "SENTINEL-private-note" in ln for ln in lines)
          and not any("SENTINEL-private-note" in ln and "error detail" not in ln
                      for ln in lines),
          f"ref={m.group(1) if m else None}")

    import uuid
    rid = str(uuid.uuid4())
    lines, _answered, _removed = _drive_queue(rid, "{invalid-json")
    check("Y13 a request the image tool named (its uuid4) is still named as it "
          "stands, so an operator can follow it",
          any(rid in ln and "cannot read request" in ln for ln in lines),
          f"lines={[ln[:90] for ln in lines if 'cannot read' in ln]}")

    import time
    hc = server.hearth_comfy
    with tempfile.TemporaryDirectory() as td, _captured() as cap:
        qd = Path(td) / "beings" / BEING / "Images" / hc.QUEUE_DIR_NAME
        qd.mkdir(parents=True)
        stale_req = qd / f"{Y_QNAME}.request.json"
        stale_req.write_text("{}", encoding="utf-8")
        stale_tmp = qd / f".req_tmp_{Y_QNAME}.part"
        stale_tmp.write_text("x", encoding="utf-8")
        old = time.time() - hc.REQUEST_TTL - 60
        for p in (stale_req, stale_tmp):
            os.utime(p, (old, old))
        hc._cleanup_stale(qd, BEING)
        swept = not stale_req.exists() and not stale_tmp.exists()
    log = "\n".join(cap.lines)
    check("Y14 the cleanup sweep, a stale request and a stale temp part with "
          "private names: both swept as before; their lines name them by "
          "digest only",
          swept and log.count("<queue file #") >= 2 and not _leaks(log),
          f"swept={swept} leaks={_leaks(log)}")


# Y (e): the same class, found by S11's filename rule in the Hands watcher —
# it globs ANY file in a being's Hands/.queue and logged the names it met.
def _drive_hands_queue(files: dict, *, age: float = 0.0, raw: bool = False):
    """One tick of the real _hands_watch_being over a temp queue holding
    `files` ({name: content}), each aged `age` seconds; the lease check and
    the inbox note are stubbed. Returns (log lines, names left)."""
    import time
    with tempfile.TemporaryDirectory() as td, _captured(raw=raw) as cap, \
            contextlib.ExitStack() as st:
        qd = Path(td) / "Hands" / ".queue"
        qd.mkdir(parents=True)
        for name, content in files.items():
            p = qd / name
            p.write_text(content, encoding="utf-8")
            if age:
                old = time.time() - age
                os.utime(p, (old, old))
        st.enter_context(mock.patch.object(server.oc, "lease_busy",
                                           lambda _b: False))
        st.enter_context(mock.patch.object(server, "_write_hands_inbox_note",
                                           lambda *_a, **_k: None))
        asyncio.run(server._hands_watch_being(BEING, qd))
        left = sorted(p.name for p in qd.iterdir())
    return cap.lines, left


def run_ye() -> None:
    print("Y (e). a Hands watcher line names a queue file only when the tool named it")
    ref_re = re.compile(r"\[ref=([0-9a-f]{8})\]")
    lines, left = _drive_hands_queue({f"{Y_QNAME}.request.json": "{invalid"})
    log = "\n".join(lines)
    check("Y15 a corrupt Hands request with a private name: dropped as before; "
          "the line names it by digest + ref, never by its name",
          left == [] and "dropped corrupt request <queue file #" in log
          and ref_re.search(log) is not None and not _leaks(log),
          f"left={left} leaks={_leaks(log)}")

    lines, _left = _drive_hands_queue({f"{Y_QNAME}.request.json": "{invalid"},
                                      raw=True)
    m = ref_re.search("\n".join(lines))
    check("Y16 switch on: the dropped file's name only on the raw line, under "
          "the same ref",
          m is not None
          and any(m.group(1) in ln and "error detail" in ln
                  and "SENTINEL-private-note" in ln for ln in lines)
          and not any("SENTINEL-private-note" in ln and "error detail" not in ln
                      for ln in lines), f"ref={m.group(1) if m else None}")

    lines, left = _drive_hands_queue(
        {f"{Y_QNAME}.processing.json": "{}"},
        age=server.HANDS_PROCESSING_TTL + 60)
    log = "\n".join(lines)
    check("Y17 a stale claim with a private name: swept as before; the line "
          "names it by digest only",
          left == [] and "expired stale claim <queue file #" in log
          and not _leaks(log), f"left={left} leaks={_leaks(log)}")

    tool_id = "20261003T120000Z-1a2b3c4d"
    lines, _left = _drive_hands_queue({f"{tool_id}.request.json": "{invalid"})
    check("Y18 a request the request_hands tool named (<stamp>-<8 hex>) is "
          "still named as it stands",
          any(f"{tool_id}.processing.json" in ln and "dropped corrupt request"
              in ln for ln in lines),
          f"lines={[ln[:100] for ln in lines if 'dropped' in ln]}")


# ── Q — Codex round 5 (the closing round) ───────────────────────────────────
# Q (a): a stream cut mid-frame. The filter used to relay its buffered
# remainder as a "last frame" — and a truncated error_message holds the
# error's private text but does not parse. Codex's reproduction: a complete
# assistant frame, then an unterminated error_message frame, then the
# upstream fails (a disconnect; a read timeout).
Q_TURN = "/v1/conversations/conv-errb/messages"
Q_TURN_BODY = b'{"messages": [{"role": "user", "content": "hi"}]}'


def _q_cut_frame() -> bytes:
    return (b'data: {"message_type":"error_message","message":"'
            + _sentinel_text().encode() + b" ")      # no closing JSON, no blank line


def run_qa() -> None:
    print("Q (a). a stream cut mid-frame never relays the unterminated remainder")
    for tag, exc in (("Q1 a disconnect",
                      httpx.ReadError("synthetic mid-frame disconnect")),
                     ("Q2 a read timeout",
                      httpx.ReadTimeout("synthetic mid-frame read timeout"))):
        for raw in (False, True):
            _UpClient.stream = (200, [Y_GOOD1, _q_cut_frame()], exc)
            st, body, lines, released = _drive_proxy_up("POST", Q_TURN, raw=raw,
                                                         body=Q_TURN_BODY)
            text, log = body.decode("utf-8", "replace"), "\n".join(lines)
            ref = _wire_ref(text)
            ok = (st == 200 and body.startswith(Y_GOOD1) and released
                  and b"event: error" in body and ref is not None
                  and not _leaks(text)
                  and any(ref in ln and "ended mid-frame" in ln for ln in lines))
            if raw:
                ok = ok and any(ref in ln and "error detail" in ln and CRED in ln
                                for ln in lines)
            else:
                ok = ok and not _leaks(log)
            check(f"{tag} inside an error_message frame, after its private bytes"
                  " arrived" + (" (switch on)" if raw else "") + ": the frame "
                  "before it passes, the cut remainder becomes a content-free "
                  "error frame + ref, the lock is released"
                  + ("; the remainder only on the raw log line" if raw else
                     "; nothing private in the log"),
                  ok, f"status={st} released={released} wire_leaks={_leaks(text)} "
                      f"tail={body[len(Y_GOOD1):][:90]!r}")

    _UpClient.stream = (200, [Y_GOOD1, b"data: [DONE]\r", b"\r"])
    st, body, _lines, released = _drive_proxy_up("POST", Q_TURN,
                                                 body=Q_TURN_BODY)
    check("Q3 a COMPLETE frame whose blank line is a held-back CR at a clean EOF "
          "is still a frame: relayed byte for byte, no error added",
          st == 200 and released and body == Y_GOOD1 + b"data: [DONE]\r\r",
          f"status={st} body_tail={body[len(Y_GOOD1):]!r}")


# Q (b): the filter only decoded a frame holding the literal bytes
# "error_message"; JSON escaping spells the same discriminator without them.
# Every data frame is now classified by its DECODED content.
def _q_relay(frames: list[bytes], *, raw: bool = False, chunk: int = 0):
    stream = b"".join(frames)
    if chunk:
        chunks = [stream[i:i + chunk] for i in range(0, len(stream), chunk)]
    else:
        chunks = list(frames)
    _UpClient.stream = (200, chunks)
    return _drive_proxy_up("POST", Q_TURN, raw=raw, body=Q_TURN_BODY)


def run_qb() -> None:
    print("Q (b). every data frame is classified by its decoded content")
    secret = _sentinel_text()
    escaped = ('data: {"message_\\u0074ype": "error_messa\\u0067e", '
               '"error_type": "llm_error", "message": ' + json.dumps(secret)
               + ', "detail": ' + json.dumps(secret) + ', "run_id": "' + Y_RUN
               + '", "seq_id": 7}\n\n').encode()
    for raw in (False, True):
        st, body, lines, released = _q_relay([Y_GOOD1, escaped, Y_DONE],
                                             raw=raw, chunk=7)
        text, log = body.decode("utf-8", "replace"), "\n".join(lines)
        ref = _wire_ref(text)
        ok = (st == 200 and released and ref is not None and not _leaks(text)
              and body.startswith(Y_GOOD1) and body.endswith(Y_DONE)
              and '"error_message"' in text)
        ok = ok and (any(ref in ln and "error detail" in ln and CRED in ln
                         for ln in lines) if raw else not _leaks(log))
        check("Q4 an error_message whose key and discriminator are spelled with "
              "JSON escapes, in 7-byte chunks" + (" (switch on)" if raw else "")
              + ": recognized and replaced exactly like the plain spelling; the "
              "frames around it byte for byte; the lock released",
              ok, f"status={st} released={released} leaks={_leaks(text)}")

    for tag, frame in (
            ("Q5 Letta's {\"error\": ...} stream chunk",
             b'data: {"error": "Stream failed: ' + secret.encode()
             + b'", "code": "INTERNAL_SERVER_ERROR"}\n\n'),
            ("Q6 a data frame that is not JSON (sse_formatter of a string)",
             b"data: Stream failed: " + secret.encode() + b"\n\n"),
            ("Q7 a data frame that is a JSON string, not an object",
             b"data: " + json.dumps(secret).encode() + b"\n\n")):
        st, body, _lines, released = _q_relay([Y_GOOD1, frame, Y_DONE])
        text = body.decode("utf-8", "replace")
        check(f"{tag}: replaced by an error frame + ref; nothing private on the "
              "wire; the frames around it byte for byte",
              st == 200 and released and _wire_ref(text) is not None
              and not _leaks(text) and body.startswith(Y_GOOD1)
              and body.endswith(Y_DONE),
              f"status={st} leaks={_leaks(text)} mid={body[len(Y_GOOD1):][:80]!r}")


# Q (c): a recognized error frame used to keep its non-data lines (an SSE
# comment), any string run_id and an error_type accepted by spelling. It is
# now rebuilt from permitted fields only.
def _q_error_obj(**over) -> dict:
    obj = {"message_type": "error_message", "error_type": "llm_error",
           "message": "upstream said no", "detail": None, "run_id": Y_RUN,
           "seq_id": 3}
    obj.update(over)
    return obj


def _q_rebuilt(body: bytes) -> tuple[list[bytes], dict]:
    """The middle frame of a [GOOD1, error, DONE] relay: its lines and data."""
    mid = body[len(Y_GOOD1):len(body) - len(Y_DONE)]
    lines = [ln for ln in mid.split(b"\n") if ln]
    data = {}
    for ln in lines:
        if ln.startswith(b"data: "):
            try:
                data = json.loads(ln[6:])
            except Exception:
                data = {}
    return lines, data


def run_qc() -> None:
    print("Q (c). a recognized error frame is rebuilt from permitted fields only")
    secret = _sentinel_text()
    shapes = (("an event: error frame", b"event: error\n"),
              ("a data error_message frame", b""))
    cases = (
        ("Q8 a sentinel in error_type", b"",
         _q_error_obj(error_type=CRED)),
        ("Q9 sentinels in an SSE comment and an id line",
         b": " + secret.encode() + b"\nid: " + CRED.encode() + b"\n",
         _q_error_obj()),
        ("Q10 a run_id holding a sentinel", b"",
         _q_error_obj(run_id=f"{secret}")),
        ("Q10b a 5000-character run_id", b"",
         _q_error_obj(run_id="run-" + "a" * 5000)),
    )
    for tag, prefix, obj in cases:
        for shape_name, event_line in shapes:
            frame = (prefix + event_line + b"data: " + json.dumps(obj).encode()
                     + b"\n\n")
            st, body, _lines, released = _q_relay([Y_GOOD1, frame, Y_DONE])
            text = body.decode("utf-8", "replace")
            lines, data = _q_rebuilt(body)
            expect_type = ("internal_error" if obj["error_type"] == CRED
                           else obj["error_type"])
            expect_run = obj["run_id"] if obj["run_id"] == Y_RUN else ""
            check(f"{tag}, in {shape_name}: the rebuilt frame keeps only the "
                  "permitted fields — no sentinel, no comment or id line, the "
                  "type from Letta's vocabulary, the run id only in Letta's form",
                  st == 200 and released and not _leaks(text)
                  and "a" * 100 not in text
                  and all(ln.startswith((b"event: error", b"data: "))
                          for ln in lines)
                  and data.get("error_type") == expect_type
                  and data.get("run_id") == expect_run
                  and data.get("detail") is None
                  and _wire_ref(str(data.get("message"))) is not None,
                  f"status={st} lines={[ln[:60] for ln in lines]} "
                  f"leaks={_leaks(text)}")

    letta = _q_error_obj(error_type="llm_rate_limit", seq_id=3,
                         message="Rate limit exceeded for LLM model provider.",
                         detail=f"provider said: {secret}")
    frame = b"event: error\ndata: " + json.dumps(letta).encode() + b"\n\n"
    st, body, _lines, released = _q_relay([Y_GOOD1, frame, Y_DONE])
    lines, data = _q_rebuilt(body)
    check("Q11 a well-formed Letta 0.16.8 error frame (llm_rate_limit, a real "
          "run id, seq 3, the provider's text in detail): exactly an event line "
          "and a data line, with its type, run and sequence kept and nothing "
          "else of the original",
          st == 200 and released and len(lines) == 2
          and lines[0] == b"event: error"
          and set(data) == {"message_type", "error_type", "message", "detail",
                            "run_id", "seq_id"}
          and data["error_type"] == "llm_rate_limit" and data["run_id"] == Y_RUN
          and data["seq_id"] == 3 and data["detail"] is None
          and not _leaks(body.decode("utf-8", "replace")),
          f"status={st} data={data}")


# Q (d): uvicorn's WebSocket protocol logs a rejected upgrade's URL (path +
# query) on uvicorn.error at INFO, whatever access_log says. Codex's
# reproduction: the production Config and the protocol it selects, a
# WebSocket upgrade to a private path and query, the main-only start-up.
def run_qd() -> None:
    print("Q (d). a WebSocket upgrade never puts its URL in a log")
    upgrade = (b"Connection: Upgrade\r\nUpgrade: websocket\r\n"
               b"Sec-WebSocket-Version: 13\r\n"
               b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n")
    out, lines, _flag, _live = _drive_uvicorn(with_proxy_config=False,
                                              extra_headers=upgrade)
    log = "\n".join(lines)
    needles = X_NEEDLES + (Y_QUERY,)
    check("Q12 a WebSocket upgrade to a private path and query, under the "
          "main-only start-up (the Hands door not bound): answered, and no "
          "logger writes the path or the query — no WebSocket protocol is "
          "loaded, so uvicorn answers it as plain HTTP",
          out.startswith(b"HTTP/1.1 4") and not any(n in log for n in needles),
          f"status_line={out[:24]!r} leaks={[n for n in needles if n in log]}")


# Q (e) — Codex round 6 (LAND, one non-blocking MEDIUM): the installed SDK's
# _sleep_for_retry() logs "Retrying request to <url> in <delay> seconds" at
# INFO on letta_client, and an agent-scoped URL carries the raw agent id; the
# lifespan quieted httpx and httpcore but not letta_client. Codex's
# reproduction: the real POST /api/memory through httpx.ASGITransport, a real
# installed Letta client over httpx.MockTransport answering 500 to every block
# read, production logging levels, the switch off.
def run_qe() -> None:
    print("Q (e). the Letta SDK's retry notice never logs an agent-scoped URL")
    import letta_client
    calls = {"n": 0}

    def _letta(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500, json={"detail": _sentinel_text()},
                              request=request)

    sdk = letta_client.Letta(
        base_url="http://letta.test", api_key="synthetic-placeholder",
        http_client=httpx.Client(transport=httpx.MockTransport(_letta)))
    # The lifespan's quieted loggers (the pre-fix lifespan quieted these two).
    quiet = tuple(getattr(server, "QUIET_LOGGERS", ("httpx", "httpcore")))
    saved = {name: logging.getLogger(name).level
             for name in quiet + ("letta_client",)}

    async def _go():
        async with _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=server.app),
                                      base_url="http://errb.test") as c:
            return await c.post("/api/memory", json={
                "being": BEING, "label": "persona", "value": BLOCK})

    @contextlib.contextmanager
    def _quiet_lease(*_a, **_k):
        yield

    with _captured() as cap, contextlib.ExitStack() as st:
        st.enter_context(mock.patch.object(server, "client", sdk))
        st.enter_context(mock.patch.object(server, "_resolve_agent_id",
                                           lambda _b: AGENT))
        st.enter_context(mock.patch.object(
            server.oc, "lease_busy", lambda *_a, **_k: False))
        st.enter_context(mock.patch.object(server.oc, "turn_lease", _quiet_lease))
        logging.getLogger().setLevel(logging.INFO)    # the lifespan's basicConfig
        for name in quiet:
            logging.getLogger(name).setLevel(logging.WARNING)
        error_surface.set_raw_diagnostics(False)
        try:
            r = asyncio.run(_go())
        finally:
            for name, level in saved.items():
                logging.getLogger(name).setLevel(level)
    log = "\n".join(cap.lines)
    ref = _wire_ref(r.text)
    check("Q13 POST /api/memory with a real Letta client over httpx.MockTransport "
          "answering 500 to every block read (the SDK retried), at production "
          "logging levels, switch off: the stable 500 + ref, the same ref in the "
          "log, and the synthetic agent id in no logger record",
          r.status_code == 500 and calls["n"] >= 2 and ref is not None
          and any(ref in ln for ln in cap.lines) and AGENT not in log
          and "5e1f0000" not in log and not _leaks(r.text),
          f"status={r.status_code} calls={calls['n']} ref={ref} "
          f"agent_in_log={AGENT in log}")


def run_z() -> None:
    print("Z. the probe itself is hermetic")
    check("Z0 server was imported through the synthetic config fixture — "
          ".env.letta served synthetically, no real .env* file opened",
          _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked
          and server.LETTA_BASE_URL == "http://127.0.0.1:9",
          f"served={_ENV_FIXTURE.served} blocked={_ENV_FIXTURE.blocked}")


def main() -> int:
    print("Probe — ERR-B (OCT-04) error and diagnostic privacy")
    for section in (run_z, run_a, run_b, run_c, run_d, run_e, run_m, run_f,
                    run_g, run_h, run_u, run_v, run_w, run_x,
                    run_sa, run_sb, run_sc, run_sd, run_ya, run_yb, run_yc,
                    run_yd, run_ye, run_qa, run_qb, run_qc, run_qd,
                    run_qe):
        try:
            section()
        except Exception as exc:   # a crashed section is a failure, not a skip
            check(f"{section.__name__} ran to completion", False,
                  f"{type(exc).__name__}")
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
