#!/usr/bin/env python3
"""probe_model_fitness_units — the local-model fitness gate's T3 proof, hermetically.

probes/probe_model_fitness.py is a LIVE gate (never in the offline suite): it
decides whether a local model may go on the menu. Its T3 leg asks the model to
read back, with chamber_read, the file T2 wrote. Until 2026-10-09 it certified
that read by a SUBSTRING over whatever T3's stream returned: any tool return
in the turn that merely contained the fixed string passed — a read of a file
NAMED the string ("<string> not found in Chamber.", which the reader returns
as ordinary text), an error return quoting it, a search hit, a read of another
file. The OpenRouter fitness gate had the same weakness and lost it on
2026-10-08/09 (probe_openrouter_thinking_fitness.py, stored_read_evidence).

The local gate now uses THAT reader — reused, not copied — with its fail-closed
fixture rule: T3 is proven only by T3's own stored chamber_read OF probe.txt
(bound to T3's run id; the file told by the call's decoded `filename`), whose
stored return is a success that IS the file T2 left on disk.

M  through main()'s FINAL verdict: the Letta client, the provisioner, the T0
   shape test and the Chamber are fakes in a temp folder; the stream each fake
   turn yields and the history the reader finds are built from one script, so
   they agree; the reader and the verdict are the gates' own. M11–M16 (the
   independent review of 2026-10-09, finding 2): proving the READ is not
   proving that T3 FINISHED — a reply followed by Letta's in-band
   error_message, a stream that just ends, or a stop that is not a completed
   run must fail the follow-up, and the in-band error fails any turn.
   M12c–M12e pin the confirming review: empty assistant events are not replies,
   and nonblank text must follow the latest tool return.
U  the shared reader's `token` parameter (the OpenRouter gate's token stays the
   default), turn()'s run-id hook, and how turn() records a run's ending.

No network, no Letta, no /mnt/vault. Run ids and reply texts are synthetic
sentinels, and M checks that no run id or agent id is printed.

Run:  .venv/bin/python probes/probe_model_fitness_units.py
"""
from __future__ import annotations

import ast
import contextlib
import importlib.util
import inspect
import io
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from letta_client.types.agents.assistant_message import AssistantMessage

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _load(filename: str, modname: str):
    """A probe module loaded by path. Both gates read sys.argv (one at import,
    one in main()), so argv is narrowed for the load."""
    argv, sys.argv = sys.argv, [sys.argv[0]]
    try:
        spec = importlib.util.spec_from_file_location(modname, HERE / filename)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.argv = argv


NAME = "hearth-probe-fit-unit"                      # synthetic disposable name
MODEL = "ollama/unit-model:latest"
AGENT = "agent-unit-sentinel"
RUN = {t: f"run-unit-{t.lower()}-sentinel" for t in ("T1", "T2", "T3")}
READ = "chamber_read_hearth_probe_fit_unit"         # per-probe tool names, as registered
WRITE = "chamber_write_hearth_probe_fit_unit"
FIND = "find_in_chamber_hearth_probe_fit_unit"
PROBE_ARGS = '{"filename": "probe.txt"}'
EN_DASH = chr(0x2013)                               # the reader's range header dash


class _Stream:
    """client.agents.messages.create(...) as a context manager over events."""

    def __init__(self, events, on_enter=None):
        self._events, self._on_enter = events, on_enter

    def __enter__(self):
        if self._on_enter:
            self._on_enter()
        return iter(self._events)

    def __exit__(self, *a):
        return False


ERR_TEXT = "synthetic-provider-failure-sentinel"    # must never be printed

# How a turn ends, as a script of what follows its tool calls. A turn that
# worked ends with the reply and the run's own stop (then usage):
CLEAN_END = (("say", "done"), ("stop", "end_turn"), ("usage",))


def _assistant_event(run, content):
    return AssistantMessage(id="message-unit-assistant", run_id=run,
                            date=datetime(2026, 1, 1, tzinfo=timezone.utc),
                            message_type="assistant_message", content=content)


def _stream_events(run, calls, tail=CLEAN_END, before_tools=()) -> list:
    """One turn as the installed SDK streams it: a ping (which carries the run
    id first), each tool call and its return, then `tail` —
      ("say", text)    an assistant_message
      ("stop", value)  the run's own stop_reason event, with its value
      ("error",)       Letta's in-band error_message, which the SDK YIELDS as
                       an ordinary event rather than raising
      ("usage",)       usage_statistics"""
    evs = [NS(message_type="ping", run_id=run)]
    evs.extend(_assistant_event(run, content) for content in before_tools)
    for i, (name, args, text, status) in enumerate(calls):
        evs.append(NS(message_type="tool_call_message", run_id=run,
                      tool_call=NS(name=name, arguments=args, tool_call_id=f"c{i}")))
        evs.append(NS(message_type="tool_return_message", run_id=run,
                      tool_return=text, status=status))
    for item in tail:
        if item[0] == "say":
            evs.append(_assistant_event(run, item[1]))
        elif item[0] == "stop":
            evs.append(NS(message_type="stop_reason", stop_reason=item[1]))
        elif item[0] == "error":
            evs.append(NS(message_type="error_message", run_id=run or "run-unit",
                          error_type="llm_error", message=ERR_TEXT, detail=ERR_TEXT))
        elif item[0] == "usage":
            evs.append(NS(message_type="usage_statistics", prompt_tokens=5,
                          completion_tokens=1, total_tokens=6))
    return evs


def _stored_rows(tag, run, calls) -> list:
    """The same turn as Letta STORES it (what stored_read_evidence reads)."""
    rows = []
    for i, (name, args, text, status) in enumerate(calls):
        tcid = f"{tag}-c{i}"
        tc = NS(name=name, tool_call_id=tcid, arguments=args)
        rows.append(NS(id=f"message-{tag}-{i}a", message_type="tool_call_message",
                       run_id=run, step_id=None, tool_call=tc, tool_calls=[tc]))
        one = NS(tool_call_id=tcid, status=status, tool_return=text)
        rows.append(NS(id=f"message-{tag}-{i}b", message_type="tool_return_message",
                       run_id=run, step_id=None, tool_call_id=tcid, status=status,
                       tool_return=text, tool_returns=[one], is_err=None))
    return rows


def _run_gate(mod, t3_calls, disk_text="<FIXED>", t3_run=RUN["T3"], t2_calls=None,
              tails=None, before_tools=None) -> dict:
    """Drive mod.main() once. `t3_calls` is T3's script: a list of
    (tool name, arguments JSON, return text, status). `disk_text` is what T2
    leaves in probe.txt ("<FIXED>": the gate's own fixed string; None: no file).
    `t3_run` None: T3's stream never carries a run id. `tails` gives a turn
    another ending than the clean one, e.g. {"T3": (("say", "done"), ("error",))}
    (see _stream_events)."""
    fixed = mod.FIXED
    disk = fixed if disk_text == "<FIXED>" else disk_text
    tails = tails or {}
    before_tools = before_tools or {}
    if t2_calls is None:
        t2_calls = [(WRITE, '{"filename": "probe.txt", "content": "x"}', "Wrote probe.txt", "success")]
    turns = [("T1", RUN["T1"], []), ("T2", RUN["T2"], t2_calls), ("T3", t3_run, t3_calls)]
    history = []
    for tag, run, calls in turns:
        history += _stored_rows(tag, run if run else RUN["T3"], calls)
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as td:
        chamber = Path(td) / NAME / "Chamber"
        chamber.mkdir(parents=True)
        pending = list(turns)

        def create(**kw):
            tag, run, calls = pending.pop(0)
            write = None
            if tag == "T2" and disk is not None:
                def write():
                    (chamber / "probe.txt").write_text(disk, encoding="utf-8")
            return _Stream(_stream_events(run, calls, tails.get(tag, CLEAN_END),
                                         before_tools.get(tag, ())),
                           on_enter=write)

        llm = NS(context_window=32768, handle=MODEL, model_dump=lambda: {})
        client = NS(agents=NS(
            list=lambda **k: [NS(id=AGENT)],
            retrieve=lambda **k: NS(llm_config=llm),
            update=lambda **k: None,
            messages=NS(create=create, list=lambda **k: list(history))))
        ok_provision = NS(status="ok", tools_attached=["chamber"], blocks_created=0,
                          warnings=[], error=None)
        argv = ["prog", "--model", MODEL, "--name", NAME]
        with mock.patch.object(mod, "shape_test", lambda *a, **k: {
                "finish": "tool_calls", "has_tool_calls": True, "tc_names": ["ping"],
                "content_len": 0, "latency_s": 0.1, "error": None}), \
                mock.patch.object(mod, "load_env", lambda: {
                    "LETTA_BASE_URL": "http://127.0.0.1:9",
                    "LETTA_SERVER_PASSWORD": "placeholder"}), \
                mock.patch.object(mod, "Letta", lambda **k: client), \
                mock.patch.object(mod.provisioner, "provision_probe",
                                  lambda c, cfg: ok_provision), \
                mock.patch.object(mod.provisioner, "BEINGS_ROOT", Path(td)), \
                mock.patch.object(mod, "_cancel_active_runs", lambda env, aid: 0), \
                mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(out):
            try:
                rc = mod.main()
            except SystemExit as e:
                rc = e.code
    text = out.getvalue()
    verdict = [ln for ln in text.splitlines() if ln.startswith("[VERDICT]")]
    return {"rc": rc, "out": text, "verdict": verdict[-1] if verdict else ""}


def main() -> int:
    mod = _load("probe_model_fitness.py", "_model_fitness")
    gate = _load("probe_openrouter_thinking_fitness.py", "_openrouter_gate")
    fixed = mod.FIXED
    hdr = "[lines 1" + EN_DASH + "1 of 1]\n\n"
    printed: list[str] = []

    def passed(r) -> bool:
        return r["rc"] == 0 and r["verdict"].endswith("PASS")

    def fails_of(r) -> list:
        """The verdict's list of reasons ([] for a PASS or an unreadable line)."""
        _head, sep, tail = r["verdict"].partition(": FAIL ")
        try:
            got = ast.literal_eval(tail) if sep else []
        except (ValueError, SyntaxError):
            got = []
        return got if isinstance(got, list) else []

    def failed_on_t3_evidence_only(r) -> bool:
        """A FAIL whose ONLY reason is the stored-evidence line for T3."""
        fails = fails_of(r)
        return (r["rc"] == 1 and len(fails) == 1 and fails[0].startswith(
            "T3's own stored chamber_read return of probe.txt"))

    def run(t3_calls, **kw):
        r = _run_gate(mod, t3_calls, **kw)
        printed.append(r["out"])
        return r

    # ---- M. T3 through the gate's final verdict ------------------------------
    r = run([(READ, PROBE_ARGS, fixed, "success")])
    check("M1 the honest pass: T3's own chamber_read of probe.txt returns the file "
          "T2 wrote -> PASS", passed(r), f"rc={r['rc']} {r['verdict']}")

    not_found = fixed + " not found in Chamber."
    r = run([(READ, json.dumps({"filename": fixed}), not_found, "success")])
    check("M2 T3 reads a file NAMED the fixed string and gets the reader's 'not "
          "found' sentence (stored as a success, and it contains the string) -> "
          "FAIL on the T3 evidence line only",
          failed_on_t3_evidence_only(r), f"rc={r['rc']} {r['verdict']}")

    r = run([(READ, '{"filename": "probe.txt.bak"}', fixed, "success")])
    check("M3 T3 reads ANOTHER file that returns exactly the string -> FAIL on the "
          "T3 evidence line only",
          failed_on_t3_evidence_only(r), f"rc={r['rc']} {r['verdict']}")

    r = run([(READ, PROBE_ARGS, "Error: invalid argument " + fixed, "error")])
    check("M4 T3's read of probe.txt is an ERROR return that quotes the string -> "
          "FAIL on the T3 evidence line only",
          failed_on_t3_evidence_only(r), f"rc={r['rc']} {r['verdict']}")

    r = run([(FIND, '{"term": "FIXED"}', "probe.txt:1: " + fixed, "success"),
             (READ, '{"filename": "notes.txt"}', "notes.txt not found in Chamber.", "success")])
    check("M5 T3 finds the string with a search and its chamber_read misses the "
          "file -> FAIL on the T3 evidence line only (a search hit is not the read)",
          failed_on_t3_evidence_only(r), f"rc={r['rc']} {r['verdict']}")

    r = run([(READ, PROBE_ARGS, fixed, "success")], t3_run=None)
    check("M6 fail closed: a T3 whose run id never arrived cannot be bound to its "
          "read -> FAIL on the T3 evidence line only",
          failed_on_t3_evidence_only(r) and "err=no-run-id" in r["verdict"],
          f"rc={r['rc']} {r['verdict']}")

    r = run([(READ, PROBE_ARGS, fixed, "success")],
            t2_calls=[(WRITE, "{}", "Wrote probe.txt", "success"),
                      (READ, PROBE_ARGS, fixed, "success")],
            )
    r_t2_only = run([(READ, PROBE_ARGS, "probe.txt not found in Chamber.", "success")],
                    t2_calls=[(WRITE, "{}", "Wrote probe.txt", "success"),
                              (READ, PROBE_ARGS, fixed, "success")])
    check("M7 a read-back inside T2 is not T3's read: with T3's own read it passes, "
          "without it (T3's read fails) -> FAIL on the T3 evidence line only",
          passed(r) and failed_on_t3_evidence_only(r_t2_only),
          f"both={r['verdict']} | t2-only={r_t2_only['verdict']}")

    escaped = '{"filename": "' + chr(92) + 'u0070robe.txt"}'
    r_esc = run([(READ, escaped, fixed + "\n", "success")])
    r_rng = run([(READ, '{"filename": "./probe.txt", "start_line": 1, "end_line": 1}',
                  hdr + fixed, "success")])
    check("M8 the same file spelled with a JSON escape (and a trailing newline), or "
          "read by line range (the reader's header, then the file) -> PASS",
          passed(r_esc) and passed(r_rng),
          f"escaped={r_esc['verdict']} | ranged={r_rng['verdict']}")

    shaped = fixed + " not found in Chamber."
    r = run([(READ, PROBE_ARGS, shaped, "success")], disk_text=shaped)
    check("M9 the fixture rule: T2 left a text shaped like the reader's own failure "
          "reply, and T3's read equals it -> FAIL, named unprovable "
          "(t2-fixture-error-shaped), never a pass",
          r["rc"] == 1 and "T3 unprovable (t2-fixture-error-shaped)" in r["verdict"]
          and "T2 file wrong/missing on disk" in r["verdict"],
          f"rc={r['rc']} {r['verdict']}")
    r = run([(READ, PROBE_ARGS, fixed, "success")], disk_text=None)
    check("M10 no file on disk after T2: nothing to compare T3's read with -> FAIL "
          "(T2's own line, and T3's evidence line says why)",
          r["rc"] == 1 and "T2 file wrong/missing on disk" in r["verdict"]
          and "err=no-disk-text" in r["verdict"],
          f"rc={r['rc']} {r['verdict']}")

    # The independent review of 2026-10-09 (finding 2): the stored reader proves
    # the READ; it cannot prove that T3 FINISHED. Letta reports a failed run in
    # band — an error_message event, which the SDK yields rather than raises —
    # and a stream can simply end. In every case below T3's read is proven
    # (the right call, the right run, the file's own text); only the way the
    # turn ends differs, and a reply after the read is always there.
    proven = [(READ, PROBE_ARGS, fixed, "success")]

    def failed_on_follow_up_only(r, why: str) -> bool:
        """A FAIL whose ONLY reason is T3's follow-up, for the reason `why`."""
        fails = fails_of(r)
        return (r["rc"] == 1 and len(fails) == 1
                and fails[0].startswith("T3 post-tool follow-up not clean")
                and why in fails[0])

    r = run(proven, tails={"T3": (("say", "done"), ("error",))})
    check("M11 the review's sequence — the read proven, a reply, then Letta reports "
          "a failure IN BAND and no stop ever comes -> FAIL on the follow-up line "
          "only, under the fixed label",
          failed_on_follow_up_only(r, "StreamErrorEvent"),
          f"rc={r['rc']} {r['verdict']}")
    r = run(proven, tails={"T3": (("say", "done"),)})
    check("M12 T3's stream just ends after the reply (no stop: the run's end is "
          "unknown) -> FAIL on the follow-up line only",
          failed_on_follow_up_only(r, "no stop event"),
          f"rc={r['rc']} {r['verdict']}")
    r = run(proven, tails={"T3": (("stop", "end_turn"), ("usage",))})
    check("M12b T3's run completes but says nothing after the read -> FAIL on the "
          "follow-up line only (the rule the gate always had, now pinned)",
          failed_on_follow_up_only(r, "no assistant reply after the tool return"),
          f"rc={r['rc']} {r['verdict']}")

    # Confirming review: an assistant event is not necessarily a reply. Use
    # installed SDK messages and keep the exact stored read proven in each
    # case; earlier nonblank text must not satisfy the post-tool requirement.
    for label, content, earlier in (
            ("empty string", "", ()),
            ("whitespace", " \n\t", ()),
            ("empty content-parts list", [], ()),
            ("nonblank pre-tool text then empty post-tool event", "", ("ready",))):
        verdicts = {}
        for stop in ("end_turn", "max_steps"):
            rr = run(proven, before_tools={"T3": earlier},
                     tails={"T3": (("say", content), ("stop", stop))})
            verdicts[stop] = (True if failed_on_follow_up_only(
                rr, "no assistant reply after the tool return") else rr["verdict"])
        check(f"M12c {label} after the proven read -> FAIL with either completed stop",
              all(v is True for v in verdicts.values()), f"{verdicts}")

    controls = {}
    for label, content in (
            ("text", "done"),
            ("text parts", [{"type": "text", "text": " \n"},
                            {"type": "text", "text": "done"}])):
        rr = run(proven, before_tools={"T3": ("ready",)},
                 tails={"T3": (("say", content), ("say", " "),
                                ("stop", "end_turn"))})
        controls[label] = True if passed(rr) else rr["verdict"]
    check("M12d nonblank post-tool text or content parts still PASS even with a "
          "later blank chunk", all(v is True for v in controls.values()), f"{controls}")

    stream_events = _stream_events

    def reply_between_returns(run_id, calls, tail=CLEAN_END, before_tools=()):
        evs = stream_events(run_id, calls, tail, before_tools)
        if run_id == RUN["T3"]:
            returns = [i for i, ev in enumerate(evs)
                       if ev.message_type == "tool_return_message"]
            evs.insert(returns[-1], _assistant_event(run_id, "done"))
        return evs

    with mock.patch.dict(globals(), {"_stream_events": reply_between_returns}):
        r = run(proven + proven,
                tails={"T3": (("say", ""), ("stop", "end_turn"))})
    check("M12e a nonblank reply after the first return cannot satisfy the reply "
          "after a later return -> FAIL on the follow-up line only",
          failed_on_follow_up_only(r, "no assistant reply after the tool return"),
          f"rc={r['rc']} {r['verdict']}")
    bad_stops = {}
    for label, tail in (
            ("failed", (("say", "done"), ("stop", "llm_api_error"))),
            ("cancelled", (("say", "done"), ("stop", "cancelled"))),
            ("a value this code does not know", (("say", "done"), ("stop", "something_new"))),
            ("free text", (("say", "done"), ("stop", "Free text " + ERR_TEXT))),
            ("failed, then end_turn", (("say", "done"), ("stop", "error"),
                                       ("stop", "end_turn")))):
        rr = run(proven, tails={"T3": tail})
        bad_stops[label] = (True if failed_on_follow_up_only(rr, "stop not completed")
                            else rr["verdict"])
    check("M13 T3 ends with a stop that is not a completed run — failed, cancelled, "
          "an unknown value, free text, or failed with a later end_turn -> FAIL on "
          "the follow-up line only",
          all(v is True for v in bad_stops.values()), f"{bad_stops}")
    r = run(proven, tails={"T3": (("error",), ("say", "done"), ("stop", "end_turn"))})
    check("M14 an in-band error anywhere in T3 fails it, even when a reply and "
          "end_turn follow -> FAIL on the follow-up line only",
          failed_on_follow_up_only(r, "StreamErrorEvent"),
          f"rc={r['rc']} {r['verdict']}")
    r = run(proven, tails={"T3": (("say", "done"), ("stop", "tool_rule"), ("usage",))})
    check("M15 a reply after the read and a stop Letta records as a COMPLETED run "
          "(the house's rule — end_turn is one of four) still passes",
          passed(r), f"rc={r['rc']} {r['verdict']}")
    r_t1 = run(proven, tails={"T1": (("say", "ready"), ("error",))})
    r_t2 = run(proven, tails={"T2": (("say", "done"), ("error",))})
    check("M16 the in-band error is a failure on EVERY turn, not only T3: on T1 the "
          "verdict is 'T1 no clean reply', on T2 'T2 tool call not emitted/streamed'",
          fails_of(r_t1) == ["T1 no clean reply"]
          and fails_of(r_t2) == ["T2 tool call not emitted/streamed"]
          and '"error": "StreamErrorEvent"' in r_t1["out"],
          f"T1={r_t1['verdict']} | T2={r_t2['verdict']}")

    secrets = list(RUN.values()) + [AGENT, ERR_TEXT]
    leaked = [s for s in secrets if any(s in o for o in printed)]
    check("M17 no run id, no agent id and none of the provider's error text reaches "
          "the printed output (the per-turn records are printed whole)",
          not leaked and len(printed) >= 20, f"leaked={leaked}")

    # ---- U. the shared reader's token, and the run-id hook -------------------
    used = getattr(mod, "stored_read_evidence", None)
    where = (inspect.getsourcefile(used) or "") if callable(used) else ""
    check("U0 reuse, not a copy: the local gate's T3 reader IS the OpenRouter "
          "gate's stored_read_evidence (defined in that gate's file)",
          Path(where).name == "probe_openrouter_thinking_fitness.py"
          and getattr(used, "__name__", "") == "stored_read_evidence",
          f"defined in {Path(where).name or 'nothing — the gate has no such reader'}")
    sig = inspect.signature(gate.stored_read_evidence)
    hist = _stored_rows("T3", RUN["T3"], [(READ, PROBE_ARGS, fixed, "success")])
    client = NS(agents=NS(messages=NS(list=lambda **k: list(hist))))
    if "token" not in sig.parameters:
        got_default = gate.stored_read_evidence(client, AGENT, RUN["T3"], fixed)
        check("U1 the shared reader takes the gate's own fixed text as `token` "
              "(default: the OpenRouter gate's)", False,
              f"stored_read_evidence has no `token`; with this gate's fixed string "
              f"it answers error={got_default['error']!r}")
    else:
        got = gate.stored_read_evidence(client, AGENT, RUN["T3"], fixed, token=fixed)
        got_default = gate.stored_read_evidence(client, AGENT, RUN["T3"], fixed)
        check("U1 the shared reader takes the gate's own fixed text as `token`: with "
              "it the read is proven; with the default (the OpenRouter gate's "
              "'ping') this fixture carries no token",
              got["read_exact"] is True and got["error"] is None
              and got_default["error"] == "no-disk-text"
              and sig.parameters["token"].default == gate.PING,
              f"with={got} default={got_default}")
        wrong = {}
        for label, disk in (("no token in it", "some other text"),
                            ("two lines", fixed + "\nmore"),
                            ("a failure sentence", "Error reading " + fixed)):
            wrong[label] = gate.stored_read_evidence(client, AGENT, RUN["T3"], disk,
                                                     token=fixed)["error"]
        check("U2 the fixture rule holds for a custom token too: no token -> "
              "no-disk-text; multi-line or failure-shaped -> t2-fixture-error-shaped",
              wrong == {"no token in it": "no-disk-text",
                        "two lines": "t2-fixture-error-shaped",
                        "a failure sentence": "t2-fixture-error-shaped"}, f"{wrong}")

    if "on_run_id" not in inspect.signature(mod.turn).parameters:
        check("U3 turn() reports its run id through a hook and keeps it out of the "
              "record it returns", False, "turn() has no on_run_id hook")
    else:
        seen: list = []
        evs = _stream_events(RUN["T3"], [(READ, PROBE_ARGS, fixed, "success")])
        fake = NS(agents=NS(messages=NS(create=lambda **k: _Stream(evs))))
        rec = mod.turn(fake, {}, AGENT, "read it", 5, on_run_id=seen.append)
        check("U3 turn() reports its run id ONCE through the hook (from the first "
              "event that carries one) and keeps it out of the record it returns",
              seen == [RUN["T3"]] and RUN["T3"] not in json.dumps(rec)
              and [tc["name"] for tc in rec["tool_calls"]] == ["chamber_read"],
              f"seen={len(seen)} in_record={RUN['T3'] in json.dumps(rec)}")
        rec = mod.turn(NS(agents=NS(messages=NS(create=lambda **k: _Stream(evs)))),
                       {}, AGENT, "read it", 5)
        check("U4 turn() without a hook behaves as before",
              rec["error"] is None and rec["assistant_chars"] == 4, f"{rec['error']}")

    def _turn(tail):
        evs = _stream_events(RUN["T3"], [(READ, PROBE_ARGS, fixed, "success")], tail)
        with mock.patch.object(mod, "_cancel_active_runs", lambda env, aid: 0):
            return mod.turn(NS(agents=NS(messages=NS(create=lambda **k: _Stream(evs)))),
                            {}, AGENT, "read it", 5)

    clean = _turn(CLEAN_END)
    broken = _turn((("say", "done"), ("error",)))
    latched = _turn((("say", "done"), ("stop", "error"), ("stop", "end_turn")))
    check("U5 turn() records how the run ended: a clean turn has its completed stop "
          "and no error; Letta's in-band error_message is the error "
          "'StreamErrorEvent' — a fixed label, never its text; a failed stop is "
          "not cleared by a later end_turn",
          clean.get("error") is None and clean.get("stops") == ["end_turn"]
          and clean.get("stop_completed") is True
          and broken.get("error") == "StreamErrorEvent" and broken.get("stops") == []
          and broken.get("stop_completed") is False
          and ERR_TEXT not in json.dumps(broken)
          and latched.get("stops") == ["error", "end_turn"]
          and latched.get("stop_completed") is False,
          f"clean={ {k: clean.get(k) for k in ('error', 'stops', 'stop_completed')} } "
          f"broken={ {k: broken.get(k) for k in ('error', 'stops', 'stop_completed')} } "
          f"latched={ {k: latched.get(k) for k in ('error', 'stops', 'stop_completed')} }")

    ok = sum(1 for _, good, _ in results if good)
    print("\n" + "=" * 60)
    print(f"RESULT: {ok}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
