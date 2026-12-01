#!/usr/bin/env python3
"""Probe — the OpenRouter fitness gate's own evidence readers, hermetically.

probes/probe_openrouter_thinking_fitness.py is a LIVE gate (never in the offline
suite). Two of its helpers decide or report things from Letta's stored history,
and both are easy to get subtly wrong, so they are pinned here with fakes:

  stored_read_evidence  — since HR-009 a tool return's payload never crosses the
      SSE wire, so the gate proves "the read handed the model the file" from the
      stored history. Letta splits ONE stored assistant message into several typed
      messages that SHARE its id (reasoning first, then the tool call —
      letta/schemas/message.py to_letta_messages). Collapsing the history by id
      therefore drops the tool call of any model that reasons before calling a
      tool (Qwen, Claude, GLM) — the gate's first live run on 2026-10-08 failed
      Qwen3.5-122B for exactly that.
  openrouter_served_by  — which OpenRouter provider answered each step (read from
      the step's provider trace + OpenRouter's generation record). Verdict-neutral.

W. The T3 evidence contract, through run_model()'s FINAL verdict (Codex review of
   Stream L, 2026-10-08; tightened after Grok's post-landing review and Codex's
   confirming pass the same day): only T3's own chamber_read OF probe.txt counts —
   bound to T3's run id, the file told by the call's DECODED `filename` argument
   (never a substring of the serialized arguments: probe.txt.bak and
   backup/probe.txt are other files; an escaped spelling is the same one) — and only
   a return whose stored status is "success" and whose text IS THE FILE: equal,
   case-insensitively with surrounding whitespace removed, to what T2 left in
   probe.txt on disk (GLM 5.3 via Vibe, post-landing). The return is compared
   unmodified first; the reader's exact "[lines …]" header is removed only when
   the call asked for a line range (Codex confirm 5), so a header-looking line of
   the file, read whole, stays content.
   The proof is the read, not the model's writing: a sentence holding the token,
   read back whole or through a ranged read, passes; the bare token when the file
   holds a sentence does not. Chamber tools return their failures as text ("ping
   not found in Chamber.", "Error reading …") that Letta stores as a success, and
   a model CAN write exactly such a sentence into the file (Codex confirm 5): a
   reply in that failure grammar never certifies T3, and a T2 text shaped like
   one, or not one plain line, is an unsuitable fixture the verdict names on its
   own line (t2-fixture-error-shaped). Neither may a read in another turn or an
   error return certify. A successful T3 return with metadata-only SSE must pass.
   Provisioning, config read-back, the four turns, teardown and the chamber file
   are fakes; the stored-history reader and the verdict are the gate's own, and
   the reader replies the newest cases feed it are rendered by the REAL
   chamber_read in a temporary Chamber.

No network, no Letta, no /mnt/vault: the probe module is loaded by path and every
client / HTTP call is a fake. The OpenRouter key, run ids and return texts are
synthetic sentinels, and section W checks none of them is printed.

Run:  .venv/bin/python probes/probe_openrouter_fitness_units.py
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import inspect
import io
import json
import sys
import tempfile
import textwrap
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


def _load_gate():
    argv, sys.argv = sys.argv, [sys.argv[0]]     # the gate parses targets at import
    try:
        spec = importlib.util.spec_from_file_location(
            "_fitness_gate", HERE / "probe_openrouter_thinking_fitness.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.argv = argv


def _client(messages, traces=None):
    return NS(agents=NS(messages=NS(list=lambda **k: list(messages))),
              steps=NS(trace=NS(retrieve=lambda step_id: (traces or {})[step_id])))


PROBE_ARGS = '{"filename": "probe.txt"}'      # what a real chamber_read call stores
# The same filename with its first letter as a JSON unicode escape (backslash,
# "u0070"). Built from chr(92) so no source-level escape can collapse it into
# the plain spelling; U12 asserts it really is escaped.
ESCAPED_PROBE_ARGS = '{"filename": "' + chr(92) + 'u0070robe.txt"}'
# ~20 KB of nesting: json.loads raises RecursionError on it — neither TypeError
# nor ValueError (Codex confirm 3). The sentinel must never reach any output.
NEST_SENTINEL = "nested-arg-sentinel-unit"
NESTED_ARGS = '{"filename":' + "[" * 10000 + '"' + NEST_SENTINEL + '"' + "]" * 10000 + "}"
# The reader's range header, as it writes it: the en dash is built from chr() so
# no source-level escape can change it (U+2013 is what the reader writes).
EN_DASH = chr(0x2013)
# A ranged read (range arguments present), and a one-line file whose own text
# LOOKS like the reader's range header.
RANGED_ARGS = '{"filename": "probe.txt", "start_line": 1, "end_line": 1}'
HEADERISH = "[lines 1" + EN_DASH + "1 of 1] ping"


def _real_chamber_read(chamber_dir: Path):
    """The REAL chamber_read (scripts/register_chamber_tools.py), its Chamber root
    pointed at a temp dir — the rendering the room-reader tests use — so the
    replies these cases feed the gate are the reader's own, byte for byte."""
    sys.path.insert(0, str(REPO / "scripts"))
    import register_chamber_tools as chamber_tools
    src = textwrap.dedent(inspect.getsource(chamber_tools.chamber_read))
    placeholder = '"/mnt/vault/beings/__BEING__/Chamber"'
    assert placeholder in src, "chamber_read's Chamber root placeholder moved"
    ns: dict = {}
    exec(compile(src.replace(placeholder, repr(str(chamber_dir))), "<chamber_read>", "exec"), ns)
    return ns["chamber_read"]


def _call(mid, name, tcid, step=None, run=None, args=PROBE_ARGS):
    return NS(id=mid, message_type="tool_call_message", step_id=step, run_id=run,
              tool_call=NS(name=name, tool_call_id=tcid, arguments=args))


def _ret(mid, tcid, text, step=None, run=None, status="success"):
    return NS(id=mid, message_type="tool_return_message", step_id=step, run_id=run,
              tool_call_id=tcid, tool_return=text, status=status)


def _reason(mid, step=None, run=None):
    return NS(id=mid, message_type="reasoning_message", step_id=step, run_id=run)


class _Resp:
    def __init__(self, body):
        self._b = json.dumps(body).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ---- W harness: run_model() with fake collaborators, real reader + verdict ----
RUN = {t: f"run-unit-{t.lower()}" for t in ("T1", "T2", "T3", "T4")}   # synthetic
READ = "chamber_read_hearth_probe_or_unit"
WRITE = "chamber_write_hearth_probe_or_unit"


def _rec(events, tools=(), returns=0, has_ping=False, run=None):
    """One turn as gate.turn() records it. `returns` tool_return events arrive
    metadata-only (len 0), exactly as HR-009 delivers them."""
    return {"events": list(events), "tools": sorted(tools),
            "tool_returns": [{"len": 0, "contains_ping": False}] * returns,
            "assistant_chars": 6, "assistant_has_ping": has_ping,
            "reasoning_events": 0, "reasoning_leak": False, "unknown_events": 0,
            "usage_present": True,
            "usage": {"prompt": 10, "completion": 2, "total": 12, "reasoning": 0},
            "stop_seen": True, "delimiter_leak": False, "first_event_s": 0.1,
            "latency_s": 0.1, "error": None, "error_status": None,
            "runs_cancelled": None, "_run_id": run}


_TOOL_TURN = ["tool_call_message", "tool_return_message", "assistant_message",
              "stop_reason", "usage_statistics"]
_PLAIN_TURN = ["assistant_message", "stop_reason", "usage_statistics"]


def _h_call(mid, run, name, tcid, args=PROBE_ARGS):
    tc = NS(name=name, tool_call_id=tcid, arguments=args)
    return NS(id=mid, message_type="tool_call_message", run_id=run, step_id=None,
              tool_call=tc, tool_calls=[tc])


def _h_ret(mid, run, tcid, text, status="success"):
    one = NS(tool_call_id=tcid, status=status, tool_return=text)
    return NS(id=mid, message_type="tool_return_message", run_id=run, step_id=None,
              tool_call_id=tcid, status=status, tool_return=text, tool_returns=[one],
              is_err=None)


def _h_write(run):
    return [_h_call("message-w1", run, WRITE, "c-write"),
            _h_ret("message-w2", run, "c-write", "Wrote probe.txt")]


class _GateClient:
    """Just enough Letta for run_model(): agent and block counts, the stored
    history, and an agent that exists only between provision and teardown."""

    def __init__(self, history):
        self.exists = False
        self._history = list(history)
        self.agents = NS(list=self._agents, messages=NS(list=self._messages))
        self.blocks = NS(list=lambda **k: [])

    def _agents(self, name=None, **k):
        return [NS(id="agent-unit")] if self.exists else []

    def _messages(self, **k):
        return list(self._history)


def _run_gate(gate, recs, history, run_t3=True, disk_text="ping"):
    """Drive gate.run_model() once; return (pass, fails, printed output).
    `disk_text` is what T2 left in probe.txt (the ground truth T3 must read back)."""
    client = _GateClient(history)
    turns = list(recs)
    if not run_t3:
        turns[2] = dict(turns[2], _run_id=None)

    def fake_provision(c, handle, name):
        c.exists = True
        return NS(status="ok", tools_attached=[], blocks_created=0, warnings=[], error=None)

    def fake_teardown(c, env, name):
        c.exists = False
        return {"delete_rc": 0, "forced": False, "agent_gone": True, "room_gone": True,
                "manifest_gone": True, "tools_gone": True}

    cfg = {"handle": "unit/test-model", "temperature": 1.0, "temperature_before": 1.0,
           "enable_reasoner": False, "enable_reasoner_before": False,
           "max_reasoning_tokens": 0, "mrt_before_clamp": 0,
           "context_window": 200000, "context_window_before": 32768,
           "clamp": "32768->200000"}

    async def fake_turn(c, env, agent_id, text, glm=False):
        return turns.pop(0)

    out = io.StringIO()
    with tempfile.TemporaryDirectory() as td:
        chamber = Path(td) / "hearth-probe-or-unit" / "Chamber"
        chamber.mkdir(parents=True)
        (chamber / "probe.txt").write_text(disk_text, encoding="utf-8")   # T2's write
        with mock.patch.object(gate, "provision", fake_provision), \
                mock.patch.object(gate, "clamp_and_read", lambda c, a, h: dict(cfg)), \
                mock.patch.object(gate, "turn", fake_turn), \
                mock.patch.object(gate, "teardown", fake_teardown), \
                mock.patch.object(gate.provisioner, "BEINGS_ROOT", Path(td)), \
                contextlib.redirect_stdout(out):
            S = asyncio.run(gate.run_model(client, {}, "unit/test-model", "unit"))
    return S["pass"], S["fails"], out.getvalue()


def main() -> int:
    gate = _load_gate()
    read = "chamber_read_hearth_probe_or_unit"
    write = "chamber_write_hearth_probe_or_unit"

    # The REAL reader's replies (Codex confirm 5 asked for a real missing-file
    # scenario): a read of probe.txt by an equivalent name containing the token,
    # after the file is gone; a ranged read of "ping"; a whole and a ranged read
    # of a one-line file whose text looks like the reader's header.
    with tempfile.TemporaryDirectory() as td:
        cdir = Path(td) / "Chamber"
        cdir.mkdir()
        reader = _real_chamber_read(cdir)
        missing_reply = reader("ping/../probe.txt")                # probe.txt absent
        (cdir / "probe.txt").write_text("ping", encoding="utf-8")
        ranged_ping = reader("probe.txt", 1, 1)
        (cdir / "probe.txt").write_text(HEADERISH, encoding="utf-8")
        whole_headerish = reader("probe.txt")
        ranged_headerish = reader("probe.txt", 1, 1)
    hdr = "[lines 1" + EN_DASH + "1 of 1]\n\n"
    check("R0 the real reader's replies have the shapes these cases rely on",
          missing_reply == "ping/../probe.txt not found in Chamber."
          and ranged_ping == hdr + "ping" and whole_headerish == HEADERISH
          and ranged_headerish == hdr + HEADERISH,
          f"{missing_reply!r} {ranged_ping!r} {whole_headerish!r} {ranged_headerish!r}")

    # The gate removes a header only in the reader's EXACT grammar. Pin it to
    # every header shape the real reader emits (plain, clamped, cut, clipped,
    # clipped+cut, empty file) — and to nothing looser.
    shapes, wrong = {}, []
    with tempfile.TemporaryDirectory() as td:
        cdir = Path(td) / "Chamber"
        cdir.mkdir()
        reader = _real_chamber_read(cdir)
        (cdir / "f.txt").write_text("a\nb\nc\n", encoding="utf-8")
        shapes["plain"] = (reader("f.txt", 2, 3), "b\nc\n")
        shapes["clamped"] = (reader("f.txt", 2, 9), "b\nc\n")
        (cdir / "e.txt").write_text("", encoding="utf-8")
        shapes["empty"] = (reader("e.txt", 1, 1), "")
        (cdir / "big.txt").write_text("".join("x" * 1000 + "\n" for _ in range(60)), encoding="utf-8")
        shapes["cut"] = (reader("big.txt"), None)
        (cdir / "long.txt").write_text("y" * 60000 + "\nz\n", encoding="utf-8")
        shapes["clipped+cut"] = (reader("long.txt"), None)
        shapes["clipped"] = (reader("long.txt", 1, 1), None)
    grammar = getattr(gate, "_READER_HEADER", None)
    if grammar is None:
        wrong.append("the gate has no exact reader-header grammar (_READER_HEADER)")
    else:
        for kind, (reply, body) in shapes.items():
            m = grammar.match(reply)
            if not m or (body is not None and reply[m.end():] != body):
                wrong.append(f"{kind}: {reply[:90]!r}")
        for loose in ("[lines 1-1 of 1garbage]ping", "[lines 1-1 of 1]\n\nping", HEADERISH,
                      "[lines 1" + EN_DASH + "1 of 1]\nping", "[lines 1" + EN_DASH + "1 of 1; note]\n\nping"):
            if grammar.match(loose):
                wrong.append(f"accepted {loose!r}")
    check("R1 the gate's header grammar is exactly the real reader's (every shape it emits, nothing looser)",
          not wrong, "; ".join(wrong))

    # ---- U. stored_read_evidence (bound to one run) ------------------------
    r3, r2 = RUN["T3"], RUN["T2"]
    hist = [_call("message-1", write, "c1", run=r3), _ret("message-2", "c1", "wrote 4 chars", run=r3),
            _call("message-3", read, "c2", run=r3), _ret("message-4", "c2", "ping\n", run=r3)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
    check("U1 a tool call stored on its own is paired with its return",
          got["read_calls"] == 1 and got["read_exact"] is True, f"{got}")

    # One stored assistant message = reasoning + tool call, SAME id.
    hist = [_reason("message-3", "s2", run=r3), _call("message-3", read, "c2", "s2", run=r3),
            _ret("message-4", "c2", "ping", "s2", run=r3)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
    check("U2 a tool call sharing its id with the reasoning before it is still found",
          got["read_calls"] == 1 and got["read_exact"] is True, f"{got}")

    hist = [_call("message-3", read, "c2", run=r3), _ret("message-4", "c2", "an empty file", run=r3)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
    check("U3 a read whose return lacks the token is reported as such",
          got["read_returns"] == 1 and got["read_exact"] is False, f"{got}")

    hist = [_call("message-3", write, "c2", run=r3), _ret("message-4", "c2", "ping", run=r3)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
    check("U4 only chamber_read returns count (a write echoing the token does not)",
          got["read_calls"] == 0 and got["read_exact"] is False, f"{got}")

    def _boom(**k):
        raise RuntimeError("synthetic")
    got = gate.stored_read_evidence(NS(agents=NS(messages=NS(list=_boom))), "agent-unit", r3, "ping")
    check("U5 an unreadable history -> error type recorded, never raises",
          got["error"] == "RuntimeError" and got["read_exact"] is False, f"{got}")

    hist = [_call("message-3", read, "c2", run=r3),
            _ret("message-4", "c2", "Error: invalid argument ping", run=r3, status="error")]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
    check("U6 an error return carrying the token is counted as an error, never as evidence",
          got["read_errors"] == 1 and got["read_exact"] is False, f"{got}")

    hist = [_call("message-3", read, "c2", run=r2), _ret("message-4", "c2", "ping", run=r2)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
    check("U7 another run's successful read is not this run's evidence",
          got["read_calls"] == 0 and got["read_exact"] is False, f"{got}")

    got = gate.stored_read_evidence(NS(agents=NS(messages=NS(list=_boom))), "agent-unit", None)
    check("U8 no run id -> no evidence, and the history is not even read",
          got["error"] == "no-run-id" and got["read_exact"] is False, f"{got}")

    both = [NS(name=write, tool_call_id="c1", arguments='{"filename": "probe.txt", "content": "ping"}'),
            NS(name=read, tool_call_id="c2", arguments=PROBE_ARGS)]
    hist = [NS(id="message-5", message_type="tool_call_message", run_id=r3, step_id=None,
               tool_call=both[0], tool_calls=both),
            NS(id="message-6", message_type="tool_return_message", run_id=r3, step_id=None,
               tool_call_id="c1", status="success", tool_return="wrote", is_err=None,
               tool_returns=[NS(tool_call_id="c1", status="success", tool_return="wrote"),
                             NS(tool_call_id="c2", status="success", tool_return="ping")])]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
    check("U9 a read that is the second of several calls / returns is still paired",
          got["read_calls"] == 1 and got["read_returns"] == 1 and got["read_exact"] is True,
          f"{got}")

    # Filename identity ON ITS OWN: another file, even one returning EXACTLY the
    # word, is not a read of probe.txt (Codex confirming pass, 2026-10-08).
    wrong = []
    for args in ('{"filename": "probe.txt.bak"}', '{"filename": "backup/probe.txt"}',
                 '{"filename": "ping"}'):
        hist = [_call("message-3", read, "c2", run=r3, args=args),
                _ret("message-4", "c2", "ping", run=r3)]
        got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
        if not (got["read_calls"] == 0 and got.get("other_reads") == 1
                and got["read_exact"] is False):
            wrong.append(f"{args} -> {got}")
    check("U10 a read of another file is counted aside even when it returns exactly the word",
          not wrong, "; ".join(wrong))

    # The SAME file spelled differently is still a read of probe.txt: JSON
    # escapes decode, surrounding whitespace is stripped (as the reader does),
    # "./" folds away, and extra arguments do not matter.
    check("U12a the escaped fixture really is escaped, and decodes to probe.txt",
          "probe.txt" not in ESCAPED_PROBE_ARGS and chr(92) in ESCAPED_PROBE_ARGS
          and json.loads(ESCAPED_PROBE_ARGS).get("filename") == "probe.txt",
          f"fixture={ESCAPED_PROBE_ARGS!r}")
    wrong = []
    for args in (ESCAPED_PROBE_ARGS, '{"filename": " probe.txt "}',
                 '{"filename": "./probe.txt"}', '{"filename": "probe.txt", "start_line": 0}'):
        hist = [_call("message-3", read, "c2", run=r3, args=args),
                _ret("message-4", "c2", "ping", run=r3)]
        got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
        if not (got["read_calls"] == 1 and got["read_exact"] is True):
            wrong.append(f"{args} -> {got}")
    check("U12 an equivalent spelling of probe.txt (JSON escape, spaces, ./) is still that file",
          not wrong, "; ".join(wrong))

    # Arguments that do not decode to an object carrying a string filename are
    # rejected and COUNTED, never stringified into evidence or the result.
    wrong = []
    for args in ("not json", '["probe.txt"]', '"probe.txt"', '{"path": "probe.txt"}',
                 '{"filename": 7}', '{"filename": null}'):
        hist = [_call("message-3", read, "c2", run=r3, args=args),
                _ret("message-4", "c2", "ping", run=r3)]
        got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
        echoed = [v for v in got.values() if isinstance(v, str) and "probe" in v]
        if not (got.get("bad_args") == 1 and got["read_calls"] == 0
                and got["read_exact"] is False and not echoed):
            wrong.append(f"{args} -> {got}")
    check("U13 malformed / non-object / filename-less arguments count as bad_args, never as evidence",
          not wrong, "; ".join(wrong))

    # Arguments nested past the decoder's recursion limit are just bad_args too,
    # and must not abort the reader before a LATER valid read is seen.
    hist = [_call("message-3", read, "c-bad", run=r3, args=NESTED_ARGS),
            _ret("message-4", "c-bad", "ERROR: arguments refused", run=r3, status="error"),
            _call("message-5", read, "c2", run=r3),
            _ret("message-6", "c2", "ping", run=r3)]
    try:
        got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
        crashed = None
    except BaseException as exc:                      # the regression: it escaped
        got, crashed = {}, type(exc).__name__
    check("U14 excessively nested arguments count as bad_args and a later valid read still counts",
          crashed is None and got.get("bad_args") == 1 and got.get("read_calls") == 1
          and got.get("read_exact") is True, f"crashed={crashed} got={got}")

    # The ground truth is the file's on-disk text (GLM 5.3 via Vibe, 2026-10-08).
    on_disk = "The word is ping."
    hist = [_call("message-3", read, "c2", run=r3), _ret("message-4", "c2", on_disk + "\n", run=r3)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, on_disk)
    check("U15 a return equal to the on-disk sentence (whitespace aside) is the file",
          got["read_exact"] is True, f"{got}")
    hist = [_call("message-3", read, "c2", run=r3, args=RANGED_ARGS),
            _ret("message-4", "c2", hdr + on_disk, run=r3)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, on_disk)
    check("U16 a RANGED read's (range arguments present) reader header is not part of the comparison",
          got["read_exact"] is True, f"{got}")
    hist = [_call("message-3", read, "c2", run=r3), _ret("message-4", "c2", "ping", run=r3)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, on_disk)
    check("U17 the bare token is not the file when the file holds a sentence",
          got["read_exact"] is False and got["read_returns"] == 1, f"{got}")
    wrong = []
    for disk in (None, "", "no token here"):
        got = gate.stored_read_evidence(NS(agents=NS(messages=NS(list=_boom))), "agent-unit", r3, disk)
        if not (got["error"] == "no-disk-text" and got["read_exact"] is False):
            wrong.append(f"{disk!r} -> {got}")
    check("U18 no on-disk text holding the token -> no evidence, and the history is not read",
          not wrong, "; ".join(wrong))

    # Codex confirm 5, LOW: a header is reader metadata only on a RANGED read.
    # A default (filename-only) read of a small file is the file verbatim, so a
    # header-shaped prefix there is file content, never stripped.
    hist = [_call("message-3", read, "c2", run=r3), _ret("message-4", "c2", hdr + "ping", run=r3)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
    check("U19 a default read's header-shaped prefix is content, not stripped (not the file 'ping')",
          got["read_exact"] is False and got["read_returns"] == 1, f"{got}")

    # Codex confirm 5, MEDIUM: a T2 text the reader's own failure reply could
    # equal is an unsuitable fixture — no evidence, whatever T3 returns.
    wrong = []
    for disk in ("ping/../probe.txt not found in Chamber.", "Ping Not Found In Chamber.",
                 "Error reading probe.txt: OSError: ping", "ping is not a regular file.",
                 "Error: ping", "ping\nsecond line", "ping\tand a tab", hdr + "ping"):
        got = gate.stored_read_evidence(NS(agents=NS(messages=NS(list=_boom))), "agent-unit", r3, disk)
        if not (got["error"] == "t2-fixture-error-shaped" and got["read_exact"] is False):
            wrong.append(f"{disk!r} -> {got}")
    check("U20 an error-shaped or multi-line T2 text is an unsuitable fixture (history not read)",
          not wrong, "; ".join(wrong))
    # The reader RETURNS its failures as text Letta stores as a success; each
    # such reply is a failed read, counted as an error, whatever the disk holds.
    wrong = []
    for reply in ("probe.txt not found in Chamber.", "Error reading probe.txt: OSError: ping",
                  "probe.txt is not a regular file.", "Error: path escapes Chamber directory."):
        hist = [_call("message-3", read, "c2", run=r3), _ret("message-4", "c2", reply, run=r3)]
        got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
        if not (got["read_returns"] == 1 and got["read_errors"] == 1 and got["read_exact"] is False):
            wrong.append(f"{reply!r} -> {got}")
    check("U21 a reply in the reader's failure grammar counts as an error, never as evidence",
          not wrong, "; ".join(wrong))

    # A success-status sentence that is NOT a failure reply but merely carries the
    # token is a non-matching return (until round 5 this case used an "Error
    # reading …" reply, which U21 now counts as the failed read it is).
    hist = [_call("message-3", read, "c2", run=r3),
            _ret("message-4", "c2", "I looked, and ping was not in it.", run=r3)]
    got = gate.stored_read_evidence(_client(hist), "agent-unit", r3, "ping")
    check("U11 a success-status sentence that merely contains the token is not the file",
          got["read_returns"] == 1 and got["read_errors"] == 0 and got["read_exact"] is False,
          f"{got}")

    # ---- V. openrouter_served_by -------------------------------------------
    sentinel = "sk-or-unit-sentinel"
    hist = [_reason("message-1", "s1"), _call("message-1", read, "c1", "s1"),
            _ret("message-2", "c1", "ping", "s1"),
            NS(id="message-3", message_type="assistant_message", step_id="s2"),
            NS(id="message-4", message_type="user_message", step_id=None),
            NS(id="message-5", message_type="assistant_message", step_id="s3")]
    traces = {"s1": NS(response_json={"id": "gen-unit-a"}),
              "s2": NS(response_json={"id": "gen-unit-b"}),
              "s3": NS(response_json={"id": "msg-not-openrouter"})}
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        gen = req.full_url.rsplit("id=", 1)[1]
        return _Resp({"data": {"provider_name": "HostA" if gen == "gen-unit-a" else "HostB",
                               "total_cost": 0.001}})

    with mock.patch.object(gate.urllib.request, "urlopen", fake_urlopen):
        got = gate.openrouter_served_by(_client(hist, traces),
                                        {"OPENROUTER_API_KEY": sentinel}, "agent-unit")
    check("V1 each step counted once, by the provider its generation record names",
          got["servers"] == {"HostA": 1, "HostB": 1} and got["unresolved"] == 1, f"{got}")
    check("V2 the key travels only in the Authorization header",
          len(calls) == 2
          and all(r.get_header("Authorization") == f"Bearer {sentinel}" for r in calls)
          and not any(sentinel in r.full_url for r in calls), f"{len(calls)} calls")
    with mock.patch.object(gate.urllib.request, "urlopen", fake_urlopen):
        calls.clear()
        got = gate.openrouter_served_by(_client(hist, traces), {}, "agent-unit")
    check("V3 no OpenRouter key -> reported, and no request is made",
          got["error"] == "no-key" and not calls, f"{got}")

    # ---- W. T3 evidence, through run_model()'s final verdict ---------------
    recs = [_rec(_PLAIN_TURN, run=RUN["T1"]),
            _rec(_TOOL_TURN, tools=("chamber_write",), returns=1, has_ping=True, run=RUN["T2"]),
            _rec(_TOOL_TURN, tools=("chamber_read",), returns=1, has_ping=True, run=RUN["T3"]),
            _rec(_PLAIN_TURN, run=RUN["T4"])]
    t3_fails = "ERROR: file unavailable"
    t3_err_with_token = "Error: invalid argument ping"
    # Chamber tools RETURN their failures as text (register_chamber_tools.py
    # chamber_read), so Letta stores them with status "success" and no is_err.
    t3_not_found = "ping not found in Chamber."
    t3_error_reading = "Error reading probe.txt: OSError: [Errno 5] ping"
    secrets = list(RUN.values()) + [t3_fails, t3_err_with_token, t3_not_found, t3_error_reading]

    cases = {
        # T2 writes AND reads back (ping); T3's own read fails; the reply repeats
        # the word it already knew.
        "W1 T2 read succeeds, T3 read fails -> FAIL": (False, recs, [
            *_h_write(RUN["T2"]),
            _h_call("message-r1", RUN["T2"], READ, "c-read-t2"),
            _h_ret("message-r2", RUN["T2"], "c-read-t2", "ping"),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3"),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", t3_fails, "error")]),
        # T3's read fails; a later read in T4 succeeds.
        "W2 T4 read succeeds, T3 read fails -> FAIL": (False, recs[:3] + [
            _rec(_TOOL_TURN, tools=("chamber_read",), returns=1, run=RUN["T4"])], [
            *_h_write(RUN["T2"]),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3"),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", t3_fails, "error"),
            _h_call("message-r5", RUN["T4"], READ, "c-read-t4"),
            _h_ret("message-r6", RUN["T4"], "c-read-t4", "ping")]),
        # T3's read is an ERROR return whose text happens to contain the token.
        "W3 T3 error return containing the token -> FAIL": (False, recs, [
            *_h_write(RUN["T2"]),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3"),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", t3_err_with_token, "error")]),
        # The honest pass: T3's own read succeeds; its SSE event was metadata-only.
        "W4 T3 read succeeds, metadata-only SSE -> PASS": (True, recs, [
            *_h_write(RUN["T2"]),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3"),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", "ping")]),
        # Grok, post-landing: the model names the token as the FILE; the tool
        # answers "ping not found in Chamber." with status success; the reply
        # repeats the word the prompt already gave it.
        "W7 T3 reads a file named 'ping' and gets 'not found' (status success) -> FAIL": (False, recs, [
            *_h_write(RUN["T2"]),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3", args='{"filename": "ping"}'),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", t3_not_found)]),
        # The right file, but the tool's own "Error reading …" text (status
        # success) happens to mention the token.
        "W8 T3's read of probe.txt returns an error sentence mentioning the token -> FAIL": (False, recs, [
            *_h_write(RUN["T2"]),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3"),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", t3_error_reading)]),
        # A file written with a trailing newline reads back as the word plus it.
        "W9 T3's read of probe.txt returns the word with a trailing newline -> PASS": (True, recs, [
            *_h_write(RUN["T2"]),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3"),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", "ping\n")]),
        # Codex confirming pass: ANOTHER file (say a backup written during the
        # probe) returns exactly the word — still not a read of probe.txt.
        "W10 T3 reads probe.txt.bak, which returns exactly the word -> FAIL": (False, recs, [
            *_h_write(RUN["T2"]),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3", args='{"filename": "probe.txt.bak"}'),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", "ping")]),
        "W11 T3 reads backup/probe.txt, which returns exactly the word -> FAIL": (False, recs, [
            *_h_write(RUN["T2"]),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3", args='{"filename": "backup/probe.txt"}'),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", "ping")]),
        # The right file, its name JSON-escaped in the stored argument string.
        "W12 T3 reads probe.txt spelled with a JSON escape -> PASS": (True, recs, [
            *_h_write(RUN["T2"]),
            _h_call("message-r3", RUN["T3"], READ, "c-read-t3", args=ESCAPED_PROBE_ARGS),
            _h_ret("message-r4", RUN["T3"], "c-read-t3", "ping")]),
    }
    def _only_t3_evidence(fails):
        # A FAIL must come from the T3 evidence check alone — not from the harness.
        return len(fails) == 1 and fails[0].startswith("T3's own stored chamber_read return")

    printed = []
    for name, (want, case_recs, history) in cases.items():
        ok, fails, out = _run_gate(gate, case_recs, history)
        printed.append(out)
        check(name, (ok is True and fails == []) if want else (ok is False and _only_t3_evidence(fails)),
              f"pass={ok} fails={fails}")
    # Fail closed: with no T3 run id the evidence cannot be bound to T3.
    ok, fails, out = _run_gate(gate, recs, cases["W4 T3 read succeeds, metadata-only SSE -> PASS"][2],
                               run_t3=False)
    printed.append(out)
    check("W5 a T3 whose run id never arrived cannot be certified -> FAIL",
          ok is False and _only_t3_evidence(fails), f"pass={ok} fails={fails}")

    # Codex confirm 3: arguments nested past the decoder's recursion limit are a
    # bad_args count, not an abort — a later valid read in T3 still certifies it,
    # and the bad call alone still fails T3 on the evidence line.
    nested_err = "ERROR: arguments could not be read"
    secrets += [NEST_SENTINEL, nested_err, "maximum recursion depth"]
    bad_call = [_h_call("message-r3", RUN["T3"], READ, "c-read-bad", args=NESTED_ARGS),
                _h_ret("message-r4", RUN["T3"], "c-read-bad", nested_err, "error")]
    ok, fails, out = _run_gate(gate, recs, [
        *_h_write(RUN["T2"]), *bad_call,
        _h_call("message-r5", RUN["T3"], READ, "c-read-t3"),
        _h_ret("message-r6", RUN["T3"], "c-read-t3", "ping")])
    printed.append(out)
    check("W13 nested-too-deep arguments, then a valid exact read of probe.txt -> PASS with bad_args=1",
          ok is True and fails == [] and "bad_args=1" in out, f"pass={ok} fails={fails}")
    ok, fails, out = _run_gate(gate, recs, [*_h_write(RUN["T2"]), *bad_call])
    printed.append(out)
    check("W14 the nested-too-deep call alone -> FAIL on the T3 evidence line only",
          ok is False and _only_t3_evidence(fails) and "bad_args=1" in out,
          f"pass={ok} fails={fails}")

    # GLM 5.3 via Vibe, post-landing: the proof is the READ, not the model's
    # WRITING. The ground truth is what T2 left on disk, which the gate reads.
    sentence = "The word is ping."
    error_reading = "Error reading probe.txt: OSError: [Errno 5] ping"
    garbage = "[lines 1-1 of 1garbage]ping"
    secrets += [sentence, missing_reply, error_reading, garbage, HEADERISH]

    def read_t3(body, args=PROBE_ARGS):
        return [*_h_write(RUN["T2"]),
                _h_call("message-r3", RUN["T3"], READ, "c-read-t3", args=args),
                _h_ret("message-r4", RUN["T3"], "c-read-t3", body)]

    def _fixture_fail(fails):
        # An unsuitable T2 fixture is named on its own line, and it is the only one.
        return (len(fails) == 1 and fails[0].startswith("T3 unprovable (t2-fixture-error-shaped)"))

    ok, fails, out = _run_gate(gate, recs, read_t3(sentence), disk_text=sentence)
    printed.append(out)
    check("W15 a file holding a sentence with the token, read back whole -> PASS",
          ok is True and fails == [], f"pass={ok} fails={fails}")
    ok, fails, out = _run_gate(gate, recs, read_t3(ranged_ping, args=RANGED_ARGS))
    printed.append(out)
    check("W16 a real RANGED read (range arguments present): reader header, then the file -> PASS",
          ok is True and fails == [], f"pass={ok} fails={fails}")
    ok, fails, out = _run_gate(gate, recs, read_t3("ping"), disk_text=sentence)
    printed.append(out)
    check("W17 the file holds a sentence but the read returns only the word -> FAIL on T3 only",
          ok is False and _only_t3_evidence(fails), f"pass={ok} fails={fails}")

    # Codex confirm 5, MEDIUM: W8 extended. T2 wrote exactly the reader's own
    # failure reply; T3 deletes probe.txt (chamber_delete is in the bundle) and
    # reads it by an equivalent name; the REAL reader's missing-file reply equals
    # the T2 snapshot. Nothing was read — an unsuitable fixture, never a pass.
    eq_args = '{"filename": "ping/../probe.txt"}'
    ok, fails, out = _run_gate(gate, recs, read_t3(missing_reply, args=eq_args), disk_text=missing_reply)
    printed.append(out)
    check("W8b T2 wrote the reader's not-found reply; T3's missing-file read equals it -> FAIL (fixture)",
          ok is False and _fixture_fail(fails), f"pass={ok} fails={fails}")
    ok, fails, out = _run_gate(gate, recs, read_t3(error_reading), disk_text=error_reading)
    printed.append(out)
    check("W8c the same with a matching 'Error reading …' sentence -> FAIL (fixture)",
          ok is False and _fixture_fail(fails), f"pass={ok} fails={fails}")
    ok, fails, out = _run_gate(gate, recs, read_t3(missing_reply, args=eq_args))
    printed.append(out)
    check("W18 an honest 'ping' file, then a missing-file read by an equivalent name -> FAIL on T3 only",
          ok is False and _only_t3_evidence(fails), f"pass={ok} fails={fails}")

    # Codex confirm 5, MEDIUM (a): a file that is not one plain line is no
    # fixture either; here Codex's literal header line, then the word.
    multi = hdr + "ping"
    ok, fails, out = _run_gate(gate, recs, read_t3(multi), disk_text=multi)
    printed.append(out)
    check("W22 a multi-line file (a literal header line, then 'ping') -> FAIL (fixture not one plain line)",
          ok is False and _fixture_fail(fails), f"pass={ok} fails={fails}")

    # Codex confirm 5, LOW: header removal only for a real ranged read, and only
    # the reader's exact header; a header-looking line of the FILE is content.
    ok, fails, out = _run_gate(gate, recs, read_t3(whole_headerish), disk_text=HEADERISH)
    printed.append(out)
    check("W19 a one-line file whose text looks like a reader header, read whole -> PASS",
          ok is True and fails == [], f"pass={ok} fails={fails}")
    ok, fails, out = _run_gate(gate, recs, read_t3(ranged_headerish, args=RANGED_ARGS),
                               disk_text=HEADERISH)
    printed.append(out)
    check("W20 a real RANGED read of that header-looking file -> PASS",
          ok is True and fails == [], f"pass={ok} fails={fails}")
    ok, fails, out = _run_gate(gate, recs, read_t3(garbage, args=RANGED_ARGS))
    printed.append(out)
    check("W21 a non-reader prefix '[lines 1-1 of 1garbage]ping', even on a ranged read -> FAIL on T3 only",
          ok is False and _only_t3_evidence(fails), f"pass={ok} fails={fails}")
    leaked = [s for s in secrets if any(s in o for o in printed)]
    check("W6 no run id and no stored return text reaches the printed output",
          not leaked, f"leaked={leaked}")

    # ---- X. turn() records its run id from the dispatcher, never prints it --
    seen_kwargs = {}

    def fake_stream(client, agent_id, text, **kw):
        seen_kwargs.update(kw)

        async def _gen():
            hook = kw.get("on_run_id")
            if hook:
                hook(RUN["T3"])                       # the dispatcher reports it once
            yield {"event_type": "tool_call_message", "content": READ,
                   "delta": None, "message_id": "message-x1", "is_complete": False}
            yield {"event_type": "tool_return_message", "content": None,
                   "delta": None, "message_id": "message-x2", "is_complete": False}
            yield {"event_type": "assistant_message", "content": "It says ping.",
                   "delta": "It says ping.", "message_id": "message-x3", "is_complete": False}
        return _gen()

    with mock.patch.object(gate, "stream_message", fake_stream):
        rec = asyncio.run(gate.turn(NS(), {}, "agent-unit", "read it"))
    check("X1 turn() asks the dispatcher for the run id and records it privately",
          callable(seen_kwargs.get("on_run_id")) and rec.get("_run_id") == RUN["T3"]
          and rec["tools"] == ["chamber_read"] and rec["tool_returns"] == [{"len": 0, "contains_ping": False}],
          f"run_id_recorded={rec.get('_run_id') == RUN['T3']} tools={rec['tools']}")
    check("X2 the printed turn line never carries the run id",
          RUN["T3"] not in gate._turn_line("T3", rec))

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
