#!/usr/bin/env python3
"""GPT-NEW-003 + R2-006 — a Session run's stdout trace becomes the durable,
being-readable Memory/session_run_<id>.log. It must be METADATA-ONLY: phase,
event type, safe tool name, status, and counts — NEVER reasoning text,
assistant text, tool arguments, tool return values, an unknown event's repr,
the opening prompt, segment role/label/instructions, or raw exception strings
(AGENTS.md §2.1: no private payloads in logs).

HERMETIC: Part 1 feeds run_session._stream_turn a fake stream whose private
fields each carry a UNIQUE sentinel; Part 2 (R2-006) drives the REAL
preflight() and run_session() with sentinel-bearing prompt / role / label /
instructions / exceptions against a fake client + tmp session_control, and
asserts no sentinel reaches stdout (the run log) while the .md session
ARTIFACT deliberately keeps the schedule the being already received in-turn.
Registered in SAFE_OFFLINE_TESTS. Red on pre-fix code (sentinels leak);
green after.
"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import run_session as rs  # noqa: E402

_results: list[tuple[str, bool, str]] = []

# One unique sentinel per private field — none may ever reach the run log.
S_REASON = "SENTINEL-REASONING-a1b2"
S_ARGS = "SENTINEL-TOOLARGS-c3d4"
S_RET = "SENTINEL-TOOLRET-e5f6"
S_ASST = "SENTINEL-ASSISTANT-0718"
S_UNK = "SENTINEL-UNKNOWN-9a8b"
SENTINELS = {
    "reasoning text": S_REASON,
    "tool arguments": S_ARGS,
    "tool return value": S_RET,
    "assistant text": S_ASST,
    "unknown-event body": S_UNK,
}

# Safe fields that MUST still appear (operator usefulness preserved).
SAFE = {
    "reasoning event type": "reasoning",
    "tool_call event type": "tool_call",
    "safe tool name": "chamber_write",
    "tool_ret event type": "tool_ret",
    "tool status": "success",
    "assistant event type": "assistant",
    "usage counts": "step_count=3",
    "stop_reason": "end_turn",
}


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {case}" + (f" — {detail}" if detail else ""))


class _FakeStream:
    """Context-manager iterator of fake typed events (mirrors the Letta stream)."""

    def __init__(self, events):
        self._events = events

    def __enter__(self):
        return iter(self._events)

    def __exit__(self, *exc):
        return False


class _FakeClient:
    def __init__(self, events):
        self._events = events
        self.agents = SimpleNamespace(
            messages=SimpleNamespace(create=self._create))

    def _create(self, agent_id=None, messages=None, streaming=None,
                stream_tokens=None):
        return _FakeStream(self._events)


def _events():
    return [
        SimpleNamespace(message_type="reasoning_message", reasoning=S_REASON),
        SimpleNamespace(
            message_type="tool_call_message",
            tool_call=SimpleNamespace(
                name="chamber_write",
                arguments='{"path": "note.md", "body": "' + S_ARGS + '"}')),
        SimpleNamespace(message_type="tool_return_message", status="success",
                        tool_return="wrote note.md :: " + S_RET),
        SimpleNamespace(message_type="assistant_message", id="msg-1",
                        content="Here is my reply, " + S_ASST),
        SimpleNamespace(message_type="stop_reason", stop_reason="end_turn"),
        SimpleNamespace(message_type="usage_statistics", step_count=3,
                        prompt_tokens=100, completion_tokens=50,
                        context_tokens=1000, total_tokens=1150),
        # Unknown/unhandled type — repr(event) would carry the sentinel.
        SimpleNamespace(message_type="approval_request_message",
                        secret_body=S_UNK),
    ]


# ── Part 2 (R2-006): the WHOLE runner is metadata-only, not just _stream_turn ─
S_PROMPT = "SENTINEL-PROMPT-11aa"
S_ROLE = "SENTINEL-ROLE-22bb"
S_LABEL = "SENTINEL-LABEL-33cc"
S_INSTR = "SENTINEL-INSTR-44dd"
S_INSTR2 = "SENTINEL-INSTR2-55ee"
S_EXC = "SENTINEL-EXC-66ff"
S_CFG = "SENTINEL-CFG-77aa"


class _PreflightClient:
    """Just enough Letta surface for preflight B5 + run_session (via a patched
    stream_turn). The temporal_anchor block echoes updates so read-back passes."""
    def __init__(self):
        self._anchor = SimpleNamespace(value="", read_only=False)
        self.agents = SimpleNamespace(
            blocks=SimpleNamespace(retrieve=self._retrieve, update=self._update,
                                   attach=lambda *a, **k: None))
        self.blocks = SimpleNamespace(create=self._create)

    def _retrieve(self, label, agent_id=None):
        return self._anchor

    def _update(self, label, agent_id=None, value=None):
        self._anchor.value = value

    def _create(self, **kw):
        self._anchor = SimpleNamespace(value=kw.get("value", ""),
                                       read_only=False, id="blk-anchor")
        return self._anchor


def _run_runner_block() -> None:
    schedule = [
        {"model": "ollama/m-one:1b", "turns": 1, "role": S_ROLE,
         "label": S_LABEL, "instructions": S_INSTR},
        {"model": "ollama/m-two:1b", "turns": 1, "role": S_ROLE,
         "label": S_LABEL, "instructions": S_INSTR2},
    ]
    saved = {
        "load": rs.being_config.load,
        "aid": rs.being_config.agent_id_for,
        "cap": rs.being_config.capability,
        "scp": rs.session_control_path,
        "swap": rs._swap_with_failure_marker,
        "hold": rs.local_model_hold,
        "stream": rs.stream_turn,
        "lease": rs.oc.turn_lease,
        "safe": rs.oc.safe_being_name,
        "sleep": rs.time.sleep,
    }
    with tempfile.TemporaryDirectory() as td:
        scp = Path(td) / "Memory" / "session_control.json"
        scp.parent.mkdir(parents=True)
        try:
            rs.being_config.load = lambda b: {"schema_version": 2}
            rs.being_config.agent_id_for = lambda b: "agent-000"
            rs.being_config.capability = lambda b, k, default=False: True
            rs.session_control_path = lambda b: scp
            rs._swap_with_failure_marker = lambda *a, **k: None
            rs.local_model_hold = lambda *a, **k: None
            rs.oc.turn_lease = lambda *a, **k: contextlib.nullcontext()
            rs.oc.safe_being_name = lambda n: n
            rs.time.sleep = lambda s: None

            # ── preflight: prompt + role/label must not reach stdout ──
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ctx = rs.preflight(_PreflightClient(), "probe-redact", schedule,
                                   "The private opening prompt " + S_PROMPT,
                                   False, session_id="sid-redact")
            out = buf.getvalue()
            for label, sent in (("opening prompt", S_PROMPT),
                                ("segment role", S_ROLE),
                                ("segment label", S_LABEL),
                                ("segment instructions", S_INSTR)):
                _record(f"R2-006 preflight: {label} sentinel absent from run log",
                        sent not in out, "LEAKED" if sent in out else "absent")
            _record("R2-006 preflight: prompt length still logged (usefulness)",
                    "opening prompt:" in out and "chars" in out, "present")
            _record("R2-006 preflight: segment metadata flags still logged",
                    "has-role" in out and "has-label" in out
                    and "has-instructions" in out, "present")

            # ── run_session: instructions / swap line / exceptions ──
            calls = {"n": 0}

            def _fake_stream(client, agent_id, content, label, being=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    return "an assistant reply", {"step_count": 1}
                raise RuntimeError("provider blew up: " + S_EXC)

            rs.stream_turn = _fake_stream
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rs.run_session(_PreflightClient(), ctx, "probe-redact",
                               schedule, "prompt " + S_PROMPT, False)
            out2 = buf2.getvalue()
            for label, sent in (("segment instructions (D1)", S_INSTR),
                                ("segment instructions (D2)", S_INSTR2),
                                ("segment role (swap line)", S_ROLE),
                                ("segment label (swap line)", S_LABEL),
                                ("exception detail", S_EXC),
                                ("opening prompt", S_PROMPT)):
                _record(f"R2-006 runner: {label} sentinel absent from run log",
                        sent not in out2, "LEAKED" if sent in out2 else "absent")
            _record("R2-006 runner: injection still visible as a count",
                    "segment instructions injected (" in out2, "present")
            _record("R2-006 runner: error still visible as a type name",
                    "ERROR on turn 2: RuntimeError" in out2, "present")

            # The .md session ARTIFACT (the being's own record): the handoff
            # failure is type-name only, while the schedule the being already
            # received in-turn deliberately stays.
            md = (scp.parent / "session_log_sid-redact.md").read_text(
                encoding="utf-8")
            _record("R2-006 artifact: raw exception detail absent from the "
                    ".md handoff note", S_EXC not in md,
                    "LEAKED" if S_EXC in md else "absent")
            _record("R2-006 artifact: the schedule stays in the being's own "
                    ".md record (deliberate)", S_INSTR in md, "present")

            # ── B1 die(): a config-load error must not excerpt the manifest ──
            def _raise_cfg(b):
                raise ValueError("bad manifest: " + S_CFG)
            rs.being_config.load = _raise_cfg
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err), \
                        contextlib.redirect_stdout(io.StringIO()):
                    rs.preflight(_PreflightClient(), "probe-redact", schedule,
                                 "p", False, session_id="sid-2")
                died = False
            except SystemExit:
                died = True
            _record("R2-006 B1: config-load failure dies without excerpting "
                    "the manifest",
                    died and S_CFG not in err.getvalue(),
                    "LEAKED" if S_CFG in err.getvalue() else
                    ("absent" if died else "did not die"))
        finally:
            rs.being_config.load = saved["load"]
            rs.being_config.agent_id_for = saved["aid"]
            rs.being_config.capability = saved["cap"]
            rs.session_control_path = saved["scp"]
            rs._swap_with_failure_marker = saved["swap"]
            rs.local_model_hold = saved["hold"]
            rs.stream_turn = saved["stream"]
            rs.oc.turn_lease = saved["lease"]
            rs.oc.safe_being_name = saved["safe"]
            rs.time.sleep = saved["sleep"]


def main() -> int:
    print("Probe — Session run-log redaction (GPT-NEW-003 + R2-006)")
    buf = io.StringIO()
    client = _FakeClient(_events())
    with contextlib.redirect_stdout(buf):
        full, _usage = rs._stream_turn(client, "aid-x", "do a thing", "test turn")
    out = buf.getvalue()

    # 1) No private sentinel may appear in the captured run-log stdout.
    for label, sent in SENTINELS.items():
        _record(f"{label} sentinel absent from run log", sent not in out,
                "LEAKED" if sent in out else "absent")

    # 2) The safe, useful fields must still appear.
    for label, tok in SAFE.items():
        _record(f"safe field present: {label} ({tok})", tok in out,
                "present" if tok in out else "MISSING")

    # 3) The return value still carries the assistant text — the session
    #    transcript path is unaffected; only the operational LOG is redacted.
    _record("assistant text still returned to caller (transcript unaffected)",
            S_ASST in (full or ""), "returned")

    # 4) R2-006 — the rest of the runner (preflight + run_session + die).
    _run_runner_block()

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
