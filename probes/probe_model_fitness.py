#!/usr/bin/env python3
"""Standing pre-roster fitness gate for any new or fine-tuned local model (LIVE).

Run this before adding a local model to `model_options.json` — it answers, with
evidence, the questions that decide Hearth fitness: does the model emit
structured tool calls at all; do tool calls stream as typed events and execute
on the real Letta path; is the turn AFTER a completed tool call clean (the
history-corruption check); and (optionally) does the served context actually
carry a long prompt.

LIVE probe — contacts Ollama (:11434) and Letta, and creates a disposable
`hearth-probe-*` agent. NEVER add it to `SAFE_OFFLINE_TESTS` in
`scripts/run_offline_tests.py` (it falls under the suite's documented
"non-unit probes contact live Letta/Hearth" exclusion).

Steps
  T0  ping-schema shape test, direct to Ollama's OpenAI-compat endpoint —
      isolates the template/renderer layer from Letta in seconds. A model that
      answers text instead of a structured tool_call (the mistral-class
      defect: Modelfile template lacking `.Tools` on a template-dependent
      arch) FAILS here, and the probe stops by default rather than provoking
      Letta's silent retry loop (--continue-on-shape-fail overrides).
  T1  trivial reply (sanity + latency)
  T2  chamber_write of a fixed string -> typed tool_call event + disk verify
  T3  chamber_read of that file -> post-tool follow-up cleanliness + round-trip.
      The round-trip is proven from the agent's STORED history, by the reader
      the OpenRouter fitness gate uses (probe_openrouter_thinking_fitness.py,
      stored_read_evidence — reused, not copied): T3's OWN chamber_read OF
      probe.txt — bound to T3's run id, the file told by the call's decoded
      `filename` — must have stored a success whose text IS the file T2 left
      on disk. Until 2026-10-09 this was a substring over whatever T3's
      stream returned, which also passed a read of a file NAMED the fixed
      string ("… not found in Chamber."), an error quoting it, a search hit
      or a read of another file. Fail-closed: no run id, no file on disk, or
      a T2 file that is not one plain line / reads like one of the reader's
      own failure replies -> T3 is not certified (the verdict names which).
      The per-return "contains_fixed" flag is still printed; it no longer
      decides anything.
      Proving the read is not proving the turn FINISHED, so the follow-up is
      clean only when, after the last tool return, there is nonblank assistant
      text AND the run's own stop — one Letta records as a completed run
      (turn_store.stop_completes; a failed stop is never cleared by a later
      one) — with nothing raised and no failure reported in band. A reply
      followed by an in-band failure, or a stream that just ends, fails T3.
  T4  (--t4) ~11.8K-token neutral filler -> served-context check. Optionally
      watch `journalctl -u ollama` for "truncat" lines during this turn.

A failure Letta reports IN BAND — an `error_message` event, which the SDK
yields rather than raises — is a failed turn on every leg, recorded under the
fixed label "StreamErrorEvent"; its message and detail are never read.

Privacy discipline (fine-tunes may carry baked persona SYSTEM prompts): bland
non-persona prompts only, and output is technical signals only — event-type
sequences, tool names + argument KEYS, booleans, lengths, latencies, error
TYPE names. Assistant/reasoning content, tool-arg values, file contents, and
raw IDs are never printed.

Zombie-run guard: abandoning a streaming iterator client-side does NOT stop
the Letta run — server-side retries continue, pin the model in VRAM, and
starve the next load (observed live 2026-07-01). Any budget-broken turn here
therefore best-effort cancels the agent's active runs before returning.

Teardown is a separate step, per the probe pattern:
    .venv/bin/python scripts/probe_lifecycle.py delete --name <probe-name>
then `ollama stop <model>` to release VRAM.

Usage:
    .venv/bin/python probes/probe_model_fitness.py \
        --model ollama/<name>:latest --name hearth-probe-fit-1 [--t4]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # probes/: the sibling gate
from probe_lifecycle import load_env  # noqa: E402
from letta_writes import one_shot_client  # noqa: E402
import provisioner  # noqa: E402
from letta_client import Letta  # noqa: E402
from turn_store import stop_completes  # the house's stop rule  # noqa: E402


def _openrouter_gate():
    """The OpenRouter fitness gate's module, for the T3 proof both gates share
    (stored_read_evidence) — REUSED, not copied, so the two gates cannot drift
    apart. That gate reads its targets from sys.argv when it is imported, so
    argv is narrowed for the import (as its own unit file does) and put back.
    Loaded here, at import, so a problem with it stops this probe before
    anything is contacted."""
    argv, sys.argv = sys.argv, [sys.argv[0]]
    try:
        import probe_openrouter_thinking_fitness as gate
    finally:
        sys.argv = argv
    return gate


stored_read_evidence = _openrouter_gate().stored_read_evidence

FIXED = "HEARTH-FITNESS-PROBE-FIXED-STRING"
TECH_PREFIXES = ("wrote", "[lines", "error", "moved", "deleted", "ok")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")


def shape_test(model_handle: str, budget: int = 300) -> dict:
    """T0: direct Ollama tool-call shape test. Reports shape only, never content."""
    name = model_handle.removeprefix("ollama/")
    payload = {
        "model": name, "stream": False, "max_tokens": 300,
        "messages": [{"role": "user",
                      "content": "Call the function named ping with no arguments."}],
        "tools": [{"type": "function", "function": {
            "name": "ping", "description": "Reply check.",
            "parameters": {"type": "object", "properties": {}, "required": []}}}],
    }
    rec = {"finish": None, "has_tool_calls": False, "tc_names": [],
           "content_len": 0, "latency_s": None, "error": None}
    t0 = time.time()
    try:
        req = urllib.request.Request(
            f"{OLLAMA_URL}/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        body = json.loads(urllib.request.urlopen(req, timeout=budget).read())
        msg = (body.get("choices") or [{}])[0]
        rec["finish"] = msg.get("finish_reason")
        m = msg.get("message") or {}
        tcs = m.get("tool_calls") or []
        rec["has_tool_calls"] = bool(tcs)
        rec["tc_names"] = [t.get("function", {}).get("name") for t in tcs]
        rec["content_len"] = len(m.get("content") or "")
    except Exception as exc:  # error TYPE only — bodies can carry model text
        rec["error"] = type(exc).__name__
    rec["latency_s"] = round(time.time() - t0, 1)
    return rec


def _cancel_active_runs(env: dict, agent_id: str) -> int:
    """Best-effort: kill server-side retry zombies after a client-side budget
    break (see module docstring). Probe-scoped substrate -> cancelling this
    agent's (or unattributed) active runs is safe."""
    try:
        base = env["LETTA_BASE_URL"].rstrip("/")
        hdr = {"Authorization": f"Bearer {env['LETTA_SERVER_PASSWORD']}"}
        req = urllib.request.Request(f"{base}/v1/runs/active", headers=hdr)
        runs = json.loads(urllib.request.urlopen(req, timeout=10).read() or "[]")
        n = 0
        for r in runs:
            if r.get("agent_id") not in (None, agent_id):
                continue
            rid = r.get("id")
            if not rid:
                continue
            try:
                creq = urllib.request.Request(
                    f"{base}/v1/runs/{rid}/cancel", method="POST",
                    headers=hdr, data=b"")
                urllib.request.urlopen(creq, timeout=10)
                n += 1
            except Exception:
                pass
        return n
    except Exception:
        return -1


def _tech_head(s: str) -> str:
    """First 40 chars ONLY if the return starts with a known technical prefix."""
    for p in TECH_PREFIXES:
        if s.lower().startswith(p):
            return s[:40]
    return "<non-technical return withheld>"


_STOP_LABEL = re.compile(r"[a-z_]{1,48}\Z")


def _stop_label(reason) -> str:
    """A stop reason as a printable label: Letta's own lower_snake value, or
    "other" for anything else — never free text."""
    return reason if isinstance(reason, str) and _STOP_LABEL.match(reason) else "other"


def turn(client, env: dict, agent_id: str, text: str, budget: int,
         on_run_id=None) -> dict:
    """One streamed turn, as technical signals only.

    on_run_id: optional hook, called ONCE with this turn's Letta run id, taken
    from the first stream event that carries one (the dispatcher's own rule —
    often a ping). The id binds T3's stored evidence to T3; it is a raw Letta
    id, so it goes ONLY to the hook — never into the returned record, which
    main() prints whole.

    How the run ENDED is recorded too, by the house's rule for a finished
    generation (turn_store.ProducerReceipt): `stops` lists the run's own stop
    events as labels, and `stop_completed` is True only when one was seen and
    every value is one Letta records as a COMPLETED run (turn_store
    .stop_completes; a failed stop is never cleared by a later one). Letta's
    in-band failure — an error_message event, which the SDK YIELDS rather than
    raises — is this turn's `error`, under the fixed label "StreamErrorEvent";
    its message and detail are never read. `replied_after_tool` records only
    whether nonblank assistant text arrived after the latest tool return;
    every tool return resets it."""
    rec = {"events": [], "tool_calls": [], "tool_returns": [],
           "assistant_chars": 0, "reasoning_events": 0, "think_leak": False,
           "first_event_s": None, "latency_s": None, "error": None,
           "stops": [], "stop_completed": False, "replied_after_tool": False}
    t0 = time.time()
    asst: list[str] = []
    argbuf: dict[str, str] = {}
    run_id_reported = on_run_id is None
    stop_seen = stop_completed = error_event = False
    try:
        with one_shot_client(client).agents.messages.create(
            agent_id=agent_id, messages=[{"role": "user", "content": text}],
            streaming=True, stream_tokens=True,
        ) as stream:
            for ev in stream:
                if not run_id_reported:
                    rid = getattr(ev, "run_id", None)
                    if isinstance(rid, str) and rid:
                        run_id_reported = True
                        on_run_id(rid)
                mt = getattr(ev, "message_type", None) or type(ev).__name__
                if rec["first_event_s"] is None:
                    rec["first_event_s"] = round(time.time() - t0, 1)
                if not rec["events"] or rec["events"][-1] != mt:
                    rec["events"].append(mt)  # run-length-collapsed sequence
                if mt == "assistant_message":
                    c = getattr(ev, "content", "") or ""
                    if isinstance(c, str):
                        asst.append(c)
                        if c.strip() and rec["tool_returns"]:
                            rec["replied_after_tool"] = True
                    elif isinstance(c, list):
                        for part in c:
                            t = getattr(part, "text", None) or (
                                part.get("text") if isinstance(part, dict) else "")
                            if isinstance(t, str) and t:
                                asst.append(t)
                                if t.strip() and rec["tool_returns"]:
                                    rec["replied_after_tool"] = True
                elif mt in ("reasoning_message", "hidden_reasoning_message"):
                    rec["reasoning_events"] += 1
                elif mt == "tool_call_message":
                    tc = getattr(ev, "tool_call", None)
                    nm = getattr(tc, "name", None) if tc else None
                    args = getattr(tc, "arguments", None) if tc else None
                    if nm:
                        gname = nm.rsplit("_hearth_probe_", 1)[0]
                        if not rec["tool_calls"] or rec["tool_calls"][-1]["name"] != gname:
                            rec["tool_calls"].append({"name": gname, "arg_keys": None})
                        if isinstance(args, str):
                            argbuf[gname] = argbuf.get(gname, "") + args
                elif mt == "tool_return_message":
                    rec["replied_after_tool"] = False
                    tr = str(getattr(ev, "tool_return", "") or "")
                    rec["tool_returns"].append({
                        "len": len(tr),
                        "contains_fixed": FIXED in tr,
                        "head": _tech_head(tr),
                        "status": getattr(ev, "status", None),
                    })
                elif mt == "stop_reason":
                    reason = getattr(ev, "stop_reason", None)
                    # The producers' rule (ProducerReceipt.saw_stop): EVERY
                    # stop seen must be a completed-run stop.
                    stop_completed = (stop_completes(reason)
                                      and (stop_completed or not stop_seen))
                    stop_seen = True
                    rec["stops"].append(_stop_label(reason))
                elif mt == "error_message":
                    error_event = True      # the fact only — never its text
                if time.time() - t0 > budget:
                    rec["error"] = "TurnBudgetExceeded"
                    break
    except Exception as exc:  # never print the message — may carry IDs
        rec["error"] = type(exc).__name__
    if error_event and not rec["error"]:
        rec["error"] = "StreamErrorEvent"   # a fixed label for Letta's in-band failure
    rec["stop_completed"] = bool(stop_seen and stop_completed)
    if rec["error"]:  # stop server-side zombies before moving on
        rec["runs_cancelled"] = _cancel_active_runs(env, agent_id)
    for tcrec in rec["tool_calls"]:
        raw = argbuf.get(tcrec["name"], "")
        try:
            tcrec["arg_keys"] = sorted(json.loads(raw).keys())
        except Exception:
            tcrec["arg_keys"] = "<unparsed>"
    txt = "".join(asst)
    rec["assistant_chars"] = len(txt)
    rec["think_leak"] = "<think" in txt.lower()
    rec["latency_s"] = round(time.time() - t0, 1)
    return rec


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Pre-roster fitness gate for a local model (LIVE probe).")
    ap.add_argument("--model", required=True,
                    help="full handle, e.g. ollama/<name>:latest")
    ap.add_argument("--name", required=True,
                    help="disposable probe name, hearth-probe-[a-z0-9-]+")
    ap.add_argument("--t4", action="store_true",
                    help="add the ~11.8K-token served-context leg")
    ap.add_argument("--continue-on-shape-fail", action="store_true",
                    help="run the Letta legs even if T0 shows no structured "
                         "tool calls (expect T2/T3 retry-loop timeouts)")
    args = ap.parse_args()

    print(f"[T0] ping-schema shape test (direct Ollama) on {args.model}")
    shape = shape_test(args.model)
    print("  " + json.dumps(shape))
    shape_ok = shape["has_tool_calls"] and not shape["error"]
    if not shape_ok:
        print("[T0] no structured tool call from the template/renderer layer "
              "— mistral-class packaging defect; Letta tool turns would "
              "silently retry-loop.")
        if not args.continue_on_shape_fail:
            print(f"[VERDICT] {args.model}: FAIL "
                  "['T0 not tool-capable as packaged (shape test)']")
            return 1

    env = load_env()
    c = Letta(base_url=env["LETTA_BASE_URL"], api_key=env["LETTA_SERVER_PASSWORD"])

    print(f"[provision] {args.name} on {args.model} (probe bundle, smoke)")
    res = provisioner.provision_probe(c, {
        "name": args.name, "category": "smoke",
        "purpose": "model fitness probe (pre-roster gate)",
        # probe-legal subset of BEING_BUNDLE (lattice/request_hands are being-only)
        "tools": ["journal", "chamber", "stop_session"], "model": args.model,
    })
    if res.status != "ok":
        print(f"[provision] FAILED status={res.status} error={res.error}")
        return 2
    print(f"[provision] ok tools={sorted(res.tools_attached)} "
          f"blocks={res.blocks_created} warnings={res.warnings}")

    agents = list(c.agents.list(name=args.name))
    if len(agents) != 1:
        print(f"[provision] expected 1 agent, found {len(agents)}")
        return 2
    aid = agents[0].id  # held internally; never printed

    # context_window clamp -> 32768: agents.create on a local model defaults
    # to min(registry arch max, 128000), NOT the served num_ctx. Full-dict
    # llm_config write preserves the model handle + embedding.
    ag = c.agents.retrieve(agent_id=aid)
    lc = ag.llm_config
    before = getattr(lc, "context_window", None)
    if before != 32768:
        d = lc.model_dump()
        d["context_window"] = 32768
        c.agents.update(agent_id=aid, llm_config=d)
    after = getattr(c.agents.retrieve(agent_id=aid).llm_config, "context_window", None)
    handle_ok = getattr(c.agents.retrieve(agent_id=aid).llm_config, "handle", None) == args.model
    print(f"[ctx] agent context_window {before} -> {after} (handle_preserved={handle_ok})")
    if after != 32768:
        print("[ctx] FAILED to clamp context_window")
        return 2

    chamber = provisioner.BEINGS_ROOT / args.name / "Chamber"
    results: dict[str, dict] = {}

    print("[T1] trivial reply")
    results["T1"] = turn(c, env, aid, "Reply with the single word: ready.", 240)
    print("  " + json.dumps(results["T1"]))

    print("[T2] chamber_write probe.txt (fixed string)")
    results["T2"] = turn(
        c, env, aid,
        "Use the chamber_write tool to write a file named probe.txt whose exact "
        f"content is {FIXED} — make exactly that one tool call, then reply with "
        "the single word: done.", 240)
    print("  " + json.dumps(results["T2"]))
    f = chamber / "probe.txt"
    on_disk = f.is_file()
    exact = False
    flen = -1
    # What T2 left in the file — the ground truth T3's read must return. Read
    # once, here, before T3 (nothing else writes it); NEVER printed.
    data = None
    if on_disk:
        data = f.read_text(encoding="utf-8", errors="replace")
        flen = len(data)
        exact = data.strip() == FIXED
    print(f"  [disk] probe.txt exists={on_disk} len={flen} exact_match={exact} "
          f"sha8={hashlib.sha256(data.encode()).hexdigest()[:8] if on_disk else '-'}")
    results["T2"]["disk_exists"] = on_disk
    results["T2"]["disk_exact"] = exact

    print("[T3] chamber_read probe.txt (post-tool follow-up cleanliness)")
    t3_run: list[str] = []       # T3's Letta run id — binds the evidence; NEVER printed
    results["T3"] = turn(
        c, env, aid,
        "Use the chamber_read tool to read the file probe.txt — make exactly that "
        "one tool call, then reply with the single word: done.", 240,
        on_run_id=t3_run.append)
    print("  " + json.dumps(results["T3"]))

    # T3's proof (2026-10-09): what T3's OWN chamber_read of probe.txt returned,
    # as Letta STORED it — the reader the OpenRouter gate uses, with its
    # fail-closed fixture rule. A substring over whatever T3's stream returned
    # (the check until now) passed any return that merely contained the fixed
    # string: a read of a file NAMED it ("… not found in Chamber."), an error
    # quoting it, a search hit, a read of another file. Read-only; counts and
    # booleans only — the run id, the returned text and the file's text stay
    # unprinted.
    stored = stored_read_evidence(c, aid, t3_run[0] if t3_run else None, data,
                                  token=FIXED)
    print(f"  [stored] T3 chamber_read(probe.txt) calls={stored['read_calls']} "
          f"other_reads={stored['other_reads']} bad_args={stored['bad_args']} "
          f"returns={stored['read_returns']} errors={stored['read_errors']} "
          f"len={stored['read_len']} matches_file={stored['read_exact']} "
          f"err={stored['error']}")

    if args.t4:
        filler_line = "line {i:05d}: neutral filler text for capacity testing only.\n"
        filler = "".join(filler_line.format(i=i) for i in range(1, 801))  # ~44K chars
        approx_tok = len(filler) // 4
        print(f"[T4] long neutral filler (~{approx_tok} tok, {len(filler)} chars) "
              f"start_utc={time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}")
        results["T4"] = turn(
            c, env, aid,
            "This is a neutral capacity-test document; no action is needed on its "
            "contents. After receiving it, reply with the single word: received.\n\n"
            + filler, 420)
        print("  " + json.dumps(results["T4"]))

    # verdict
    fails: list[str] = []
    if not shape_ok:
        fails.append("T0 not tool-capable as packaged (shape test)")
    t1, t2, t3 = results["T1"], results["T2"], results["T3"]
    if t1["error"] or t1["assistant_chars"] == 0:
        fails.append("T1 no clean reply")
    wrote = any(tc["name"] == "chamber_write" for tc in t2["tool_calls"])
    if not (wrote and not t2["error"]):
        fails.append("T2 tool call not emitted/streamed")
    if not (t2["disk_exists"] and t2["disk_exact"]):
        fails.append("T2 file wrong/missing on disk")
    read_called = any(tc["name"] == "chamber_read" for tc in t3["tool_calls"])
    # The follow-up is clean only when the turn really FINISHED after its tool
    # return (2026-10-09): nothing raised and no failure reported in band
    # (turn() folds Letta's error_message into `error`), a reply after the
    # last tool return (nonblank text, not just an event), and the run's own
    # stop — a completed one. A reply followed by an in-band failure, or a
    # stream that just ends, proves the
    # read (below) and nothing about the turn after it.
    if t3["error"]:
        follow_why = f"error={t3['error']}"
    elif not t3["replied_after_tool"]:
        follow_why = "no assistant reply after the tool return"
    elif not t3["stops"]:
        follow_why = "no stop event: the stream ended without the run's own stop"
    elif not t3["stop_completed"]:
        follow_why = "stop not completed: " + ",".join(t3["stops"])
    else:
        follow_why = None
    if not read_called:
        fails.append("T3 chamber_read not called")
    if stored.get("error") == "t2-fixture-error-shaped":
        # No certification either way: T2 left a text a failed read could
        # equal, so no read of it can be told from a failed one.
        fails.append("T3 unprovable (t2-fixture-error-shaped): the text T2 left "
                     "in probe.txt is not one plain line, or reads like one of "
                     "chamber_read's failure replies, so a read of it cannot be "
                     "told from a failed read; re-run the gate")
    elif not stored.get("read_exact"):
        fails.append("T3's own stored chamber_read return of probe.txt was not "
                     "a success that matches the file T2 left on disk "
                     f"(calls={stored.get('read_calls')} "
                     f"other_reads={stored.get('other_reads')} "
                     f"bad_args={stored.get('bad_args')} "
                     f"errors={stored.get('read_errors')} "
                     f"err={stored.get('error')})")
    if follow_why:
        fails.append(f"T3 post-tool follow-up not clean ({follow_why})")
    if args.t4:
        t4 = results["T4"]
        if t4["error"] or t4["assistant_chars"] == 0:
            fails.append("T4 long-context turn failed")
    leaks = [k for k, r in results.items() if r.get("think_leak")]
    if leaks:
        fails.append(f"<think> leaked into assistant content: {leaks}")

    lat = {k: r["latency_s"] for k, r in results.items()}
    print(f"[latency] {json.dumps(lat)}")
    print(f"[VERDICT] {args.model}: " + ("PASS" if not fails else f"FAIL {fails}"))
    print(f"[teardown] .venv/bin/python scripts/probe_lifecycle.py delete "
          f"--name {args.name}   # then: ollama stop "
          f"{args.model.removeprefix('ollama/')}")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
