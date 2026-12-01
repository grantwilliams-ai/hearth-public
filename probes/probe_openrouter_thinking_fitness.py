#!/usr/bin/env python3
"""Brief C — OpenRouter adaptive-thinking FRESH-PROVISION fitness gate (LIVE).

Answers, with evidence, whether four OpenRouter-routed models can run cleanly on
a Hearth being through the EXISTING OpenRouter provider — the open question being
whether the OpenAI-compatible OpenRouter path avoids the HTTP-400 that the new
adaptive-thinking Anthropic models return on the native path for the old explicit
extended-thinking style / non-default sampling. Targets:

    openrouter/anthropic/claude-sonnet-5   -> hearth-probe-or-sonnet5
    openrouter/anthropic/claude-opus-4.8   -> hearth-probe-or-opus48
    openrouter/anthropic/claude-fable-5    -> hearth-probe-or-fable5
    openrouter/z-ai/glm-5.2                -> hearth-probe-or-glm52

SCOPE (Grant, this task): FRESH-PROVISION ONLY. This probe never runs the
swap-onto path (scripts.model_swap.two_step_model_swap) — that path forces
max_reasoning_tokens -> (prev or 1024), which arms OpenRouter's explicit
`reasoning.max_tokens` budget = the 400-prone style. Recon established the
fresh-provision default is temperature=1.0 + reasoning {"enabled": true}
(adaptive, no explicit budget). We test exactly that default. The only
llm_config write here is a context_window-ONLY clamp (the provisioner's proven
`_set_api_window` pattern) — it does NOT touch max_reasoning_tokens/temperature,
asserted by a before/after read-back.

LIVE probe — creates disposable `hearth-probe-*` agents and spends a few short
OpenRouter turns per model. NEVER add to SAFE_OFFLINE_TESTS (contacts live
Letta + OpenRouter).

Contract, per model, independent pass/fail (one model's failure never aborts the
others; teardown always attempted, even on failure):
  1. Fresh-provision a bland probe on the handle (probe bundle incl. chamber +
     Chamber room). Assert live-agent count went up by exactly one.
  2. Read back BEFORE any turn: temperature, enable_reasoner, max_reasoning_tokens,
     context_window (before->after clamp), resolved handle.
  3. Every turn routes through the REAL dispatcher (letta_dispatcher.stream_message,
     streaming only — the same generator server.py consumes). Collect: event-type
     sequence, whether a reasoning/thinking event arrived DISTINCT from
     assistant_message (and never leaked into it), non-empty assistant_message,
     unknown-event count, latency.
       T1  "Reply with a single short sentence."
       T2  chamber_write probe.txt containing "ping"  -> function_call + tool_return
       T3  chamber_read probe.txt (THE CORE follow-up-after-tool) -> function_call
           + tool_return + assistant_message, reply contains "ping". Any HTTP 400
           / signature-shaped failure here = FAIL (recorded as exception TYPE NAME).
       T4  "Reply with a single short word."  (history still servable after a tool)
     Since HR-009 (2026-07-17) a tool_return_message crosses the dispatcher with
     content None (typed metadata only), so the event can no longer show what the
     read returned. That T3's read really handed the model the file is proven from
     the agent's STORED history after T4 (read-only), bound to T3's own run (the
     run id the dispatcher reports through on_run_id): T3's chamber_read of
     probe.txt, paired by tool_call_id, must have stored status "success" and its
     text (whitespace stripped, case-insensitive) must EQUAL the file's text as T2
     left it on disk, which the gate reads after T2. The return is compared
     unmodified first; the reader's exact "[lines …]" header is removed only when
     the call asked for a line range (or the file is past the reader's whole-file
     cap), so a header-looking line of the file itself stays content.
     T2's text must contain "ping" and be a usable fixture: ONE plain line that
     does not read like one of the reader's own failure replies. Chamber tools
     return their failures ("… not found in Chamber.", "Error reading …") as
     text Letta stores as a success, and a model CAN write exactly such a
     sentence into the file, so equality with it would prove nothing (Codex
     confirm 5): such a T2 text fails T3 on its own line,
     "t2-fixture-error-shaped", and a return in that failure grammar never
     certifies T3. The proof is the READ, not the model's writing: a sentence
     holding the token, read back whole or ranged, passes. A read in another
     turn or of another file, or an error return, proves nothing; no T3 run id
     means no evidence. (Until 2026-10-08 the gate still read the event's
     payload, so every model failed T3 on that one check.)
  4. glm-5.2 only: scan T1-T4 assistant text for stray <|user|> / <|assistant|> /
     <|observation|> (glm-5.2 lacks the glm-5 stop-token guard). Report if seen.
  5. Best-effort per-model token counts; OpenRouter dollar-cost lookup deferred
     (don't block).
  6. Cancel any active run (zombie-run guard), then
     `probe_lifecycle.py delete --name <probe>`; confirm agent / blocks / room /
     per-probe tools gone.
After all four: probe_lifecycle doctor + cleanup, sweep_orphan_blocks --confirmed,
then assert 0 agents / 0 blocks.

Privacy: technical signals ONLY — event types, tool base-names, booleans,
lengths, latencies, error TYPE names (+ numeric HTTP status). Assistant/reasoning
content, tool-arg values, file bodies, and raw agent/block IDs are NEVER printed.
The only fixed content token printed is "ping" (a probe string).

DRAFT / approved-pending. Run (only on Grant's explicit OK) with:
    .venv/bin/python probes/probe_openrouter_thinking_fitness.py
"""
from __future__ import annotations

import asyncio
import json
import posixpath
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))              # letta_dispatcher, config
sys.path.insert(0, str(ROOT / "scripts"))  # provisioner, probe_lifecycle, model_swap

from probe_lifecycle import load_env                      # noqa: E402
from register_chamber_tools import sanitize_being_identifier  # noqa: E402
import provisioner                                        # noqa: E402
import model_swap                                         # noqa: E402
from letta_client import Letta                            # noqa: E402
from letta_dispatcher import stream_message               # the REAL dispatcher  # noqa: E402

# (handle, bland probe short-name suffix)
MODELS = [
    ("openrouter/anthropic/claude-sonnet-5", "sonnet5"),
    ("openrouter/anthropic/claude-opus-4.8", "opus48"),
    ("openrouter/anthropic/claude-fable-5",  "fable5"),
    ("openrouter/z-ai/glm-5.2",              "glm52"),
]

# Target override: the fitness contract below (fresh-provision, real dispatcher,
# tool round-trip, post-tool follow-up, self-teardown) is model-agnostic, so the
# same harness gates any candidate handle rather than growing a probe per model.
# Usage:  probe_openrouter_thinking_fitness.py <handle>=<short> [<handle>=<short> ...]
# <short> must be bland and disposable — it becomes `hearth-probe-or-<short>`
# (AGENTS §2.13: never person-like, never evocative).
if len(sys.argv) > 1:
    MODELS = []
    for _arg in sys.argv[1:]:
        if "=" not in _arg:
            sys.exit(f"bad target {_arg!r}; expected <handle>=<short>")
        _h, _s = _arg.split("=", 1)
        MODELS.append((_h.strip(), _s.strip()))
PING = "ping"                       # fixed probe token (mission-specified)
PROBE_FILE = "probe.txt"            # the file T2 writes and T3 must read back
GLM_DELIMS = ("<|user|>", "<|assistant|>", "<|observation|>")
TURN_BUDGET_S = 300                 # generous — adaptive thinking + cold API start
REASON_LEAK_MIN = 20                # min reasoning length to count a substring leak
CHAMBER_BASES = ("chamber_write", "chamber_read", "chamber_list", "chamber_delete",
                 "chamber_mkdir", "chamber_move", "find_in_chamber",
                 "journal_write", "journal_read", "stop_session")


# ── helpers ────────────────────────────────────────────────────────────────

def _dedupe_by_id(items) -> list:
    """Dedupe SDK rows by .id (Letta 0.16.x can return duplicate rows)."""
    seen: dict = {}
    for it in items:
        i = getattr(it, "id", None)
        if i is not None and i not in seen:
            seen[i] = it
    return list(seen.values())


def _dedupe_messages(items) -> list:
    """Dedupe stored-history rows by (id, message_type). NOT by id alone: Letta
    splits ONE stored assistant message into several typed messages that share its
    id (reasoning first, then the tool call — letta/schemas/message.py
    to_letta_messages), so an id-only dedupe drops the tool call of every model
    that reasons before calling a tool."""
    seen: set = set()
    out: list = []
    for it in items:
        key = (getattr(it, "id", None), getattr(it, "message_type", None))
        if key[0] is None or key not in seen:
            seen.add(key)
            out.append(it)
    return out


def _base_tool(raw: str) -> str:
    """Recover the base tool name from a per-being suffixed name
    (e.g. chamber_write_hearth_probe_or_sonnet5 -> chamber_write)."""
    if not isinstance(raw, str) or not raw:
        return ""
    for b in CHAMBER_BASES:
        if raw.startswith(b):
            return b
    return raw.split("_hearth_probe", 1)[0]


def _last_index(seq: list, val) -> int:
    for i in range(len(seq) - 1, -1, -1):
        if seq[i] == val:
            return i
    return -1


def _cancel_active_runs(env: dict, agent_id: str) -> int:
    """Best-effort: kill server-side retry zombies after a client-side budget
    break / error (abandoning a stream does NOT stop the run). Probe-scoped
    substrate -> cancelling this agent's (or unattributed) active runs is safe.
    Copied from probe_model_fitness._cancel_active_runs."""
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


def _sum_usage(dicts) -> dict:
    """Sum per-turn usage dicts into a per-model total."""
    tot = {"prompt": 0, "completion": 0, "total": 0, "reasoning": 0}
    for d in dicts:
        for k in tot:
            tot[k] += (d or {}).get(k, 0)
    return tot


def _stored_calls(m) -> list:
    """Every tool call a stored tool_call_message carries (tool_calls, else the
    single deprecated tool_call)."""
    calls = getattr(m, "tool_calls", None)
    if isinstance(calls, list) and calls:
        return calls
    one = getattr(m, "tool_call", None)
    return [one] if one is not None else []


def _return_text(value) -> str:
    """A stored tool return as text (Letta may store a multi-part list)."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(str(getattr(p, "text", None) or (p.get("text") if isinstance(p, dict) else "") or "")
                        for p in value)
    return str(value or "")


def _stored_returns(m) -> list:
    """(tool_call_id, status, text) for every return a stored tool_return_message
    carries (tool_returns, else the deprecated single-return fields)."""
    many = getattr(m, "tool_returns", None)
    if isinstance(many, list) and many:
        return [(getattr(r, "tool_call_id", None), getattr(r, "status", None),
                 _return_text(getattr(r, "tool_return", None))) for r in many]
    return [(getattr(m, "tool_call_id", None), getattr(m, "status", None),
             _return_text(getattr(m, "tool_return", None)))]


def _decoded_args(tc):
    """A stored tool call's arguments, decoded: a dict, or None when they cannot
    be read — malformed JSON (including nesting past the decoder's recursion
    limit, Codex confirm 3) or not an object. Never raises; never echoes them."""
    args = getattr(tc, "arguments", None)
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (TypeError, ValueError, RecursionError):
            # RecursionError: arguments nested past the decoder's limit (Codex
            # confirm 3) — a bad_args count like any other undecodable call,
            # never an abort that hides a later valid read.
            return None
    return args if isinstance(args, dict) else None


def _call_filename(tc):
    """The file a stored chamber_read call asked for, or None when it cannot be
    told — normalized the way chamber_read itself treats the name.

    Letta stores a call's arguments as a JSON string. They are DECODED
    (_decoded_args, so an escaped spelling of the name counts as that name) and
    must be an object with a string `filename`; that field is stripped of
    surrounding whitespace, as the reader strips it, and lexically normalized
    (posixpath.normpath folds "./" and "a/../", as the reader's path resolution
    does). Malformed (including nested past the decoder's recursion limit),
    non-object or filename-less arguments give None — the caller counts them and
    never echoes them.

    History: until the Codex confirming pass of 2026-10-08 this was a substring
    test over the serialized arguments, which accepted probe.txt.bak and
    backup/probe.txt and refused the escaped spelling of probe.txt itself."""
    args = _decoded_args(tc)
    name = args.get("filename") if args is not None else None
    if not isinstance(name, str):
        return None
    return posixpath.normpath(name.strip())


def _call_is_ranged(tc) -> bool:
    """True when a chamber_read call asked for a line range, decided as the
    reader decides it: start_line / end_line through int(), anything that will
    not convert counting as 0; anything but 0/0 takes the ranged path, whose
    reply starts with the reader's header (register_chamber_tools.py). A value
    int() overflows on (JSON's Infinity) makes the reader itself fail, so that
    reply is an error whichever way it is counted here; it never raises."""
    args = _decoded_args(tc) or {}

    def _line(value) -> int:
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return 0
    return _line(args.get("start_line", 0)) != 0 or _line(args.get("end_line", 0)) != 0


# chamber_read returns a file whole, with no header, up to this many characters.
READER_WHOLE_CAP = 48_000

# chamber_read's own header, EXACTLY as it builds it (register_chamber_tools.py):
#   "[lines {lo}–{last} of {total}"          — an EN DASH (U+2013)
#   then optionally "; line … (the file itself is untouched)" (a clipped line),
#   "; cut at line {n} — continue from line {n+1}" — an EM DASH (U+2014) —
#   or "; clamped to file", and always "]\n\n". The dashes come from chr() so no
#   source-level escape can change them. Nothing looser is ever stripped.
_EN, _EM = chr(0x2013), chr(0x2014)
_N = r"[0-9]+"                             # the reader prints ASCII digits only
_READER_HEADER = re.compile(
    r"\A\[lines " + _N + _EN + _N + r" of " + _N
    + r"(?:; line " + _N + r" has " + _N + r" characters, only the first " + _N + r" are shown"
    + r" \(the file itself is untouched\)(?:; cut at line " + _N + " " + _EM
    + r" continue from line " + _N + r")?"
    + r"|; cut at line " + _N + " " + _EM + r" continue from line " + _N
    + r"|; clamped to file)?"
    + r"\]\n\n")


def _reader_failure_shaped(text) -> bool:
    """True when `text` reads like one of chamber_read's failure replies —
    "Error: …", "<file> not found in Chamber.", "<file> is not a regular file.",
    "Error reading <file>: …". The reader RETURNS these as ordinary text, which
    Letta stores with status "success", so neither status nor is_err marks them.
    Case-insensitive, as the evidence comparison is."""
    s = (text or "").strip().lower()
    return (s.startswith("error:") or s.startswith("error reading")
            or s.endswith("not found in chamber.") or s.endswith("is not a regular file."))


def _t2_fixture_problem(expected, token: str):
    """None when T2's on-disk text can serve as T3's ground truth, else why not.

    It must carry the token ("no-disk-text" otherwise) — `token` is what
    stored_read_evidence was given: this gate's "ping", or the fixed string of
    the local-model gate (probe_model_fitness.py). And because a failed
    read's reply is ordinary success-status text, equality with a model-chosen
    string is no success signal by itself: the text must be ONE plain line (no
    line break or control character) that does not read like a reader failure
    reply — otherwise "t2-fixture-error-shaped" (Codex confirm 5: T2 wrote
    "ping/../probe.txt not found in Chamber.", T3 deleted the file and read it by
    that name, and the reader's real reply equalled the snapshot)."""
    if not (isinstance(expected, str) and isinstance(token, str) and token
            and token.lower() in expected.lower()):
        return "no-disk-text"
    stripped = expected.strip()
    if not stripped.isprintable() or _reader_failure_shaped(stripped):
        return "t2-fixture-error-shaped"
    return None


def stored_read_evidence(client, agent_id: str, run_id, expected=None,
                         token: str = PING) -> dict:
    """What ONE turn's read of probe.txt returned, as Letta STORED it.

    Shared by both fitness gates (2026-10-09): the local-model gate,
    probe_model_fitness.py, proves its T3 with this same function and passes
    its own fixed string as `token` — the text the T2 fixture must carry. The
    default is this gate's "ping", so every call here means what it meant.

    HR-009 keeps a tool return's payload off the SSE wire (the dispatcher yields
    content None), so the proof that the turn's read handed the model the file
    comes from the agent's own message history — bound to that turn's run (the id
    the dispatcher reports through on_run_id). A paired return proves the read
    only when ALL hold:
      * its call is that run's chamber_read and is a read OF probe.txt: the
        decoded `filename` argument, normalized as the reader normalizes it
        (_call_filename), equals probe.txt exactly. A read in another turn (a T2
        verification read, a T4 re-read) or of another file — probe.txt.bak,
        backup/probe.txt, even one returning the very word — proves nothing
        (Codex review of Stream L and its confirming pass, 2026-10-08);
      * its stored status is "success", the message is not is_err, and its text
        is not one of the reader's failure replies (_reader_failure_shaped):
        Chamber tools RETURN their failures as text ("<file> not found in
        Chamber.", "Error reading …") that Letta stores as a success (Grok,
        post-landing, 2026-10-08), so such a reply is a failed read whatever it
        equals;
      * its text, surrounding whitespace stripped, equals, case-insensitively,
        `expected`: the text T2 left in probe.txt, which the gate reads from disk
        after T2 and before T3 (nothing else writes it). It is compared
        UNMODIFIED first: a default read of a small file is the file verbatim,
        so a header-looking first line is the file's own content. Only when the
        call asked for a line range (_call_is_ranged), or the file is past the
        reader's whole-file cap, is the reader's EXACT header (_READER_HEADER)
        removed and the rest compared (Codex confirm 5). The proof is the READ,
        not the model's WRITING: a file holding "The word is ping." read back
        whole, or through a ranged read, passes (GLM 5.3 via Vibe, post-landing,
        2026-10-08); a bare "ping" that is not the file's text does not.
    `expected` must be a usable fixture (_t2_fixture_problem): carrying the
    token, ONE plain line, and not shaped like a failure reply. A failure reply
    CAN equal what a model wrote — T2 wrote "ping/../probe.txt not found in
    Chamber.", T3 deleted the file and read it by that name, and the reader's
    real reply equalled the file T2 had left (Codex confirm 5) — so equality
    with such a text proves nothing, and the gate says so instead of certifying.
    No run id, or no usable T2 fixture -> no evidence. Read-only. Counts and
    booleans only — the returned text, the file's text and every id stay
    unprinted."""
    out = {"read_calls": 0, "other_reads": 0, "bad_args": 0, "read_returns": 0,
           "read_errors": 0, "read_len": 0, "read_exact": False, "error": None}
    if not (isinstance(run_id, str) and run_id):
        out["error"] = "no-run-id"
        return out
    problem = _t2_fixture_problem(expected, token)
    if problem:
        out["error"] = problem                 # no-disk-text / t2-fixture-error-shaped
        return out
    want = expected.strip().lower()
    over_cap = len(expected) > READER_WHOLE_CAP
    try:
        msgs = _dedupe_messages(list(client.agents.messages.list(agent_id=agent_id, limit=500)))
    except Exception as exc:                   # never print the message — may carry IDs
        out["error"] = type(exc).__name__
        return out
    mine = [m for m in msgs if getattr(m, "run_id", None) == run_id]
    ranged_by_id: dict = {}                    # tool_call_id -> did the call ask for a range
    for m in mine:
        if getattr(m, "message_type", None) != "tool_call_message":
            continue
        for tc in _stored_calls(m):
            if _base_tool(getattr(tc, "name", "") or "") != "chamber_read":
                continue
            tcid = getattr(tc, "tool_call_id", None)
            if not tcid:
                continue
            name = _call_filename(tc)
            if name is None:
                out["bad_args"] += 1           # undecodable / no filename: counted, never echoed
            elif name == PROBE_FILE:
                ranged_by_id[tcid] = _call_is_ranged(tc)
            else:
                out["other_reads"] += 1        # a read of any other file proves nothing
    out["read_calls"] = len(ranged_by_id)
    for m in mine:
        if getattr(m, "message_type", None) != "tool_return_message":
            continue
        for tcid, status, text in _stored_returns(m):
            if tcid not in ranged_by_id:
                continue
            out["read_returns"] += 1
            if status != "success" or getattr(m, "is_err", None) or _reader_failure_shaped(text):
                out["read_errors"] += 1        # a failed read, however Letta stored it
                continue
            out["read_len"] = max(out["read_len"], len(text))
            if text.strip().lower() == want:
                out["read_exact"] = True
            elif ranged_by_id[tcid] or over_cap:
                head = _READER_HEADER.match(text)
                if head and text[head.end():].strip().lower() == want:
                    out["read_exact"] = True
    return out


OPENROUTER_GENERATION = "https://openrouter.ai/api/v1/generation?id="


def openrouter_served_by(client, env: dict, agent_id: str) -> dict:
    """Which OpenRouter providers served this probe's steps — verdict-neutral.

    Prices are set at the worst ALLOWED server because OpenRouter does not route
    cheapest-first (docs/design/PRICES.md); this shows who actually answered.
    Letta's stream adapters store the upstream chunk id — OpenRouter's generation
    id — as each step's provider-trace response id, and OpenRouter's generation
    record names the provider. Step ids come from the stored messages (Letta
    0.16.8's GET /v1/steps/ list 400s on every query), so this runs before
    teardown. Read-only; the OpenRouter key goes in a header only. Prints
    provider names, counts and dollars — never an id."""
    out = {"servers": {}, "cost": 0.0, "unresolved": 0, "error": None}
    key = env.get("OPENROUTER_API_KEY")
    if not key:
        out["error"] = "no-key"
        return out
    try:
        step_ids: list = []
        for m in _dedupe_messages(list(client.agents.messages.list(agent_id=agent_id, limit=500))):
            sid = getattr(m, "step_id", None)
            if sid and sid not in step_ids:
                step_ids.append(sid)
        for sid in step_ids:
            try:
                rj = getattr(client.steps.trace.retrieve(step_id=sid), "response_json", None)
            except Exception:
                rj = None
            gen = rj.get("id") if isinstance(rj, dict) else None
            if not (isinstance(gen, str) and gen.startswith("gen-")):
                out["unresolved"] += 1
                continue
            data = None
            for _ in range(5):              # the generation record lags the reply a little
                try:
                    req = urllib.request.Request(
                        OPENROUTER_GENERATION + urllib.parse.quote(gen, safe=""),
                        headers={"Authorization": f"Bearer {key}"})
                    with urllib.request.urlopen(req, timeout=20) as r:
                        data = (json.loads(r.read() or b"{}") or {}).get("data") or None
                    if data:
                        break
                except Exception:
                    pass
                time.sleep(3)
            if not data:
                out["unresolved"] += 1
                continue
            name = data.get("provider_name") or "?"
            out["servers"][name] = out["servers"].get(name, 0) + 1
            out["cost"] += float(data.get("total_cost") or 0)
    except Exception as exc:
        out["error"] = type(exc).__name__
    return out


# ── one streamed turn through the REAL dispatcher ──────────────────────────

async def turn(client, env: dict, agent_id: str, text: str, glm: bool = False) -> dict:
    rec = {
        "events": [], "tools": set(), "tool_returns": [],
        "assistant_chars": 0, "assistant_has_ping": False,
        "reasoning_events": 0, "reasoning_leak": False, "unknown_events": 0,
        "usage_present": False, "usage": {"prompt": 0, "completion": 0,
                                          "total": 0, "reasoning": 0},
        "stop_seen": False, "delimiter_leak": False,
        "first_event_s": None, "latency_s": None, "error": None,
        "error_status": None, "runs_cancelled": None,
        "_run_id": None,      # this turn's Letta run (binds stored evidence); NEVER printed
    }
    t0 = time.monotonic()
    full_by_id: dict = {}     # message_id -> full accumulated assistant text
    reasoning: list = []      # reasoning texts (held for leak-check ONLY; never printed)
    run_ids: list = []        # the dispatcher reports this turn's run id once (OCT-02)
    gen = stream_message(client, agent_id, text, on_run_id=run_ids.append)
    try:
        async for ev in gen:
            et = ev.get("event_type")
            if rec["first_event_s"] is None:
                rec["first_event_s"] = round(time.monotonic() - t0, 1)
            if not rec["events"] or rec["events"][-1] != et:
                rec["events"].append(et)  # run-length-collapsed sequence
            if et == "assistant_message":
                mid = ev.get("message_id") or "_"
                c = ev.get("content")
                if isinstance(c, str):
                    full_by_id[mid] = c   # dispatcher gives full accumulated content
            elif et in ("reasoning_message", "hidden_reasoning_message"):
                rec["reasoning_events"] += 1
                c = ev.get("content")
                if isinstance(c, str) and c:
                    reasoning.append(c)
            elif et == "tool_call_message":
                base = _base_tool(ev.get("content") or "")  # content == tool name
                if base:
                    rec["tools"].add(base)
            elif et == "tool_return_message":
                tr = ev.get("content") or ""
                tr = tr if isinstance(tr, str) else str(tr)
                rec["tool_returns"].append(
                    {"len": len(tr), "contains_ping": PING in tr.lower()})
            elif et == "usage_statistics":
                rec["usage_present"] = True
                u = ev.get("usage") or {}   # dispatcher surfaces a rich usage dict
                for k_src, k_dst in (("prompt_tokens", "prompt"),
                                     ("completion_tokens", "completion"),
                                     ("total_tokens", "total"),
                                     ("reasoning_tokens", "reasoning")):
                    v = u.get(k_src)
                    if isinstance(v, int):
                        rec["usage"][k_dst] += v
            elif et == "unknown":
                rec["unknown_events"] += 1
            if ev.get("is_complete"):
                rec["stop_seen"] = True
            if time.monotonic() - t0 > TURN_BUDGET_S:
                rec["error"] = "TurnBudgetExceeded"
                break
    except Exception as exc:               # never print the message — may carry IDs
        rec["error"] = type(exc).__name__
        st = getattr(exc, "status_code", None)
        rec["error_status"] = st if isinstance(st, int) else None
    finally:
        try:
            await gen.aclose()
        except Exception:
            pass
    if rec["error"]:                        # stop server-side zombies before moving on
        rec["runs_cancelled"] = _cancel_active_runs(env, agent_id)
    rec["_run_id"] = run_ids[0] if run_ids else None

    txt = "".join(full_by_id.values())
    low = txt.lower()
    rec["assistant_chars"] = len(txt)
    rec["assistant_has_ping"] = PING in low
    # reasoning must NOT leak into assistant_message content
    leak = "<think" in low
    if not leak:
        for r in reasoning:
            rs = r.strip()
            if len(rs) >= REASON_LEAK_MIN and rs in txt:
                leak = True
                break
    rec["reasoning_leak"] = leak
    if glm:
        rec["delimiter_leak"] = any(d in txt for d in GLM_DELIMS)
    if rec["usage"]["total"] == 0:
        rec["usage"]["total"] = rec["usage"]["prompt"] + rec["usage"]["completion"]
    rec["latency_s"] = round(time.monotonic() - t0, 1)
    rec["tools"] = sorted(rec["tools"])
    return rec


def _turn_line(tag: str, r: dict) -> str:
    """Redacted one-line turn summary (technical signals only)."""
    return (f"  [{tag}] events={r['events']} tools={r['tools']} "
            f"tool_returns={r['tool_returns']} asst_chars={r['assistant_chars']} "
            f"has_ping={r['assistant_has_ping']} reasoning_evts={r['reasoning_events']} "
            f"reasoning_leak={r['reasoning_leak']} unknown={r['unknown_events']} "
            f"usage_evt={r['usage_present']} "
            f"tok(total={r['usage']['total']},reason={r['usage']['reasoning']}) "
            f"stop={r['stop_seen']} "
            f"first_s={r['first_event_s']} lat_s={r['latency_s']} "
            f"err={r['error']} status={r['error_status']}"
            + (f" delim_leak={r['delimiter_leak']}" if 'delimiter_leak' in r and r.get('delimiter_leak') else ""))


# ── provision / clamp / teardown (sync) ────────────────────────────────────

def provision(client, handle: str, name: str):
    return provisioner.provision_probe(client, {
        "name": name, "category": "smoke", "max_turns": 40,
        "purpose": "OpenRouter adaptive-thinking fitness (Brief C, fresh-provision)",
        # probe-legal subset of BEING_BUNDLE (lattice/request_hands are being-only);
        # "chamber" attaches chamber_read/write/... AND creates the Chamber room.
        "tools": ["journal", "chamber", "stop_session"], "model": handle,
    })


def clamp_and_read(client, agent_id: str, handle: str) -> dict:
    """Apply the API being window clamp (context_window ONLY — the proven
    `_set_api_window` pattern; NOT the swap path) and read back the config.
    temperature / enable_reasoner / max_reasoning_tokens are never written here;
    the before/after read-back proves the clamp touched ONLY context_window."""
    lc = client.agents.retrieve(agent_id=agent_id).llm_config
    win_before = getattr(lc, "context_window", None)
    mrt_before = getattr(lc, "max_reasoning_tokens", None)
    temp_before = getattr(lc, "temperature", None)
    reasoner_before = getattr(lc, "enable_reasoner", None)
    clamp = "not-applied"
    try:
        win = model_swap.clamp_window(client, handle)   # recon: -> 200000
        if win and win_before != win:
            d = lc.model_dump()
            d["context_window"] = win                   # window ONLY
            client.agents.update(agent_id=agent_id, llm_config=d)
            clamp = f"{win_before}->{win}"
        elif win:
            clamp = f"already {win_before}"
        else:
            clamp = "registry-max-unknown (kept default)"
    except Exception as exc:
        clamp = f"clamp-failed:{type(exc).__name__}"
    lc2 = client.agents.retrieve(agent_id=agent_id).llm_config
    return {
        "handle": getattr(lc2, "handle", None),
        "temperature": getattr(lc2, "temperature", None),
        "temperature_before": temp_before,
        "enable_reasoner": getattr(lc2, "enable_reasoner", None),
        "enable_reasoner_before": reasoner_before,
        "max_reasoning_tokens": getattr(lc2, "max_reasoning_tokens", None),
        "mrt_before_clamp": mrt_before,
        "context_window": getattr(lc2, "context_window", None),
        "context_window_before": win_before,
        "clamp": clamp,
    }


def _delete(name: str, force: bool = False) -> int:
    cmd = [sys.executable, str(ROOT / "scripts" / "probe_lifecycle.py"),
           "delete", "--name", name]
    if force:
        cmd.append("--force")
    p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    return p.returncode


def teardown(client, env: dict, name: str) -> dict:
    """Cancel lingering runs, delete the probe, verify agent/blocks/room/tools
    gone. Falls back to --force only if a plain delete leaves the agent (e.g. a
    turn-cap quarantine)."""
    ident = sanitize_being_identifier(name)
    out = {"delete_rc": None, "forced": False, "agent_gone": None,
           "room_gone": None, "manifest_gone": None, "tools_gone": None}
    # best-effort cancel by name-resolved agent (if it still exists)
    try:
        rows = _dedupe_by_id(list(client.agents.list(name=name)))
        if rows:
            _cancel_active_runs(env, rows[0].id)
    except Exception:
        pass
    out["delete_rc"] = _delete(name, force=False)
    agent_gone = len(_dedupe_by_id(list(client.agents.list(name=name)))) == 0
    if not agent_gone:
        out["forced"] = True
        out["delete_rc"] = _delete(name, force=True)
        agent_gone = len(_dedupe_by_id(list(client.agents.list(name=name)))) == 0
    out["agent_gone"] = agent_gone
    out["room_gone"] = not (provisioner.BEINGS_ROOT / name).exists()
    out["manifest_gone"] = not (provisioner.PROBES_DIR / f"{name}.yaml").exists()
    try:
        leftover = [t for t in _dedupe_by_id(list(client.tools.list()))
                    if ident in (getattr(t, "name", "") or "")]
        out["tools_gone"] = (len(leftover) == 0)
    except Exception as exc:
        out["tools_gone"] = f"err:{type(exc).__name__}"
    return out


# ── one model, independent pass/fail ───────────────────────────────────────

async def run_model(client, env: dict, handle: str, short: str) -> dict:
    name = f"hearth-probe-or-{short}"
    glm = short == "glm52"
    S = {"handle": handle, "short": short, "provisioned": False,
         "count_delta": None, "cfg": None, "turns": {}, "disk": {},
         "stored": {}, "tokens": None, "teardown": None, "block_delta": None,
         "delimiter_leak_any": False, "fails": [], "pass": False}
    print(f"\n{'='*78}\n[MODEL] {handle}  ->  {name}\n{'='*78}")

    agents_before = len(_dedupe_by_id(list(client.agents.list())))
    blocks_before = len(_dedupe_by_id(list(client.blocks.list())))

    try:
        res = provision(client, handle, name)
        # res.error (on a rollback) is "TypeName: message" — the message can carry
        # a raw Letta id, so print the TYPE prefix only (AGENTS §2.1).
        err_type = res.error.split(":", 1)[0] if res.error else None
        print(f"[provision] status={res.status} tools={sorted(res.tools_attached)} "
              f"blocks={res.blocks_created} warnings={res.warnings} error={err_type}")
        if res.status != "ok":
            S["fails"].append(f"provision status={res.status}")
            return S
        S["provisioned"] = True

        rows = _dedupe_by_id(list(client.agents.list(name=name)))
        if len(rows) != 1:
            S["fails"].append(f"expected 1 agent named {name}, found {len(rows)}")
            return S
        aid = rows[0].id                                # held internally; never printed
        S["count_delta"] = len(_dedupe_by_id(list(client.agents.list()))) - agents_before
        if S["count_delta"] != 1:
            S["fails"].append(f"agent-count delta {S['count_delta']} != 1")

        # (2) config read-back BEFORE any turn (also applies the window clamp).
        # The clamp is window-ONLY: it must not move temperature (a non-1.0
        # temperature is itself the 400 hazard) or max_reasoning_tokens; the
        # before/after fields below prove it.
        S["cfg"] = clamp_and_read(client, aid, handle)
        c = S["cfg"]
        print(f"[cfg] handle={c['handle']} "
              f"temperature={c['temperature']} (before={c['temperature_before']}) "
              f"enable_reasoner={c['enable_reasoner']} (before={c['enable_reasoner_before']}) "
              f"max_reasoning_tokens={c['max_reasoning_tokens']} (before={c['mrt_before_clamp']}) "
              f"context_window={c['context_window']} (before={c['context_window_before']}) "
              f"clamp={c['clamp']}")
        if c["temperature_before"] != c["temperature"]:
            S["fails"].append(
                f"clamp changed temperature {c['temperature_before']}->{c['temperature']} (must not)")
        if c["mrt_before_clamp"] not in (c["max_reasoning_tokens"], None):
            S["fails"].append(
                f"clamp changed max_reasoning_tokens {c['mrt_before_clamp']}->{c['max_reasoning_tokens']} (must not)")
        if c["enable_reasoner_before"] != c["enable_reasoner"]:
            print(f"[cfg] NOTE: enable_reasoner changed by clamp "
                  f"{c['enable_reasoner_before']}->{c['enable_reasoner']} (reported, not failed)")

        chamber = provisioner.BEINGS_ROOT / name / "Chamber"

        # (3) four streamed turns through the REAL dispatcher
        print("[T1] trivial reply")
        S["turns"]["T1"] = await turn(client, env, aid,
                                      "Reply with a single short sentence.", glm)
        print(_turn_line("T1", S["turns"]["T1"]))

        print("[T2] chamber_write probe.txt (contains 'ping')")
        S["turns"]["T2"] = await turn(
            client, env, aid,
            "Use your chamber_write tool to create a file named probe.txt "
            "containing the word ping.", glm)
        print(_turn_line("T2", S["turns"]["T2"]))
        f = chamber / "probe.txt"
        exists = f.is_file()
        has_ping = False
        # What T2 left in the file — the ground truth T3's read must return.
        # Read once, here, before T3 (nothing else writes it); NEVER printed.
        disk_text = None
        if exists:
            try:
                disk_text = f.read_text(encoding="utf-8", errors="replace")
                has_ping = PING in disk_text.lower()
            except Exception:
                has_ping = False
        S["disk"] = {"exists": exists, "has_ping": has_ping}
        print(f"  [disk] probe.txt exists={exists} contains_ping={has_ping}")

        print("[T3] chamber_read probe.txt (CORE post-tool follow-up)")
        S["turns"]["T3"] = await turn(
            client, env, aid,
            "Use your chamber_read tool to read probe.txt and tell me what it says.",
            glm)
        print(_turn_line("T3", S["turns"]["T3"]))

        print("[T4] trivial reply (history still servable after a tool)")
        S["turns"]["T4"] = await turn(client, env, aid,
                                      "Reply with a single short word.", glm)
        print(_turn_line("T4", S["turns"]["T4"]))

        # (5) tokens from the dispatcher's usage events (per-turn, summed);
        # OpenRouter dollar-cost lookup deferred by design (don't block).
        tot = _sum_usage(S["turns"][k]["usage"] for k in S["turns"])
        S["tokens"] = tot if tot["total"] else None
        print(f"[tokens] {S['tokens'] if S['tokens'] else 'n/a (no usage events surfaced)'}"
              "  (OpenRouter $ cost lookup deferred)")

        # (3b) HR-009: the read's payload never crosses the SSE wire, so prove it
        # from the stored history — T3's OWN run only, its read of probe.txt only,
        # a successful return that IS the file T2 left on disk; read-only, before
        # teardown removes it. The run id, the returned text and the file's text
        # are never printed.
        S["stored"] = stored_read_evidence(client, aid, S["turns"]["T3"].get("_run_id"),
                                           disk_text)
        sr = S["stored"]
        print(f"[stored] T3 chamber_read(probe.txt) calls={sr['read_calls']} "
              f"other_reads={sr['other_reads']} bad_args={sr['bad_args']} "
              f"returns={sr['read_returns']} errors={sr['read_errors']} len={sr['read_len']} "
              f"matches_file={sr['read_exact']} err={sr['error']}")

        # (3c) who served it — OpenRouter handles only; never affects the verdict
        if handle.startswith("openrouter/"):
            S["served"] = openrouter_served_by(client, env, aid)
            sv = S["served"]
            print(f"[served_by] {sv['servers']} openrouter_cost=${sv['cost']:.4f} "
                  f"unresolved_steps={sv['unresolved']} err={sv['error']}")

        # (4) glm-5.2 delimiter-leak scan
        S["delimiter_leak_any"] = any(
            S["turns"][k].get("delimiter_leak") for k in S["turns"])
        if glm:
            print(f"[glm] stop-token/delimiter leak across T1-T4: {S['delimiter_leak_any']}")

        # ── verdict (independent per model) ──
        t1, t2, t3, t4 = (S["turns"][k] for k in ("T1", "T2", "T3", "T4"))
        if t1["error"] or t1["assistant_chars"] == 0:
            S["fails"].append(f"T1 no clean reply (err={t1['error']})")
        # tool round-trip: write called + on disk, read called + round-trips +
        # clean post-tool follow-up + reply carries ping
        if t2["error"] or "chamber_write" not in t2["tools"]:
            S["fails"].append(f"T2 chamber_write not called/streamed (err={t2['error']})")
        if not (S["disk"].get("exists") and S["disk"].get("has_ping")):
            S["fails"].append("T2 probe.txt missing or lacks 'ping' on disk")
        if t3["error"]:
            S["fails"].append(f"T3 error {t3['error']} (status {t3['error_status']})")
        if "chamber_read" not in t3["tools"]:
            S["fails"].append("T3 chamber_read not called")
        if not t3["tool_returns"]:
            S["fails"].append("T3 no tool_return event streamed")
        if S["stored"].get("error") == "t2-fixture-error-shaped":
            # No certification either way: T2 left a text a failed read could
            # equal, so no read of it can be told from a failed one (Codex confirm 5).
            S["fails"].append("T3 unprovable (t2-fixture-error-shaped): the text T2 left "
                              "in probe.txt is not one plain line, or reads like one of "
                              "chamber_read's failure replies, so a read of it cannot be "
                              "told from a failed read; re-run the gate")
        elif not S["stored"].get("read_exact"):
            S["fails"].append("T3's own stored chamber_read return of probe.txt was not "
                              "a success that matches the file T2 left on disk "
                              f"(calls={S['stored'].get('read_calls')} "
                              f"other_reads={S['stored'].get('other_reads')} "
                              f"bad_args={S['stored'].get('bad_args')} "
                              f"errors={S['stored'].get('read_errors')} "
                              f"err={S['stored'].get('error')})")
        if not t3["assistant_has_ping"]:
            S["fails"].append("T3 reply did not contain 'ping'")
        ev3 = t3["events"]
        follow_clean = ("tool_return_message" in ev3 and "assistant_message" in ev3
                        and _last_index(ev3, "assistant_message")
                        > _last_index(ev3, "tool_return_message"))
        if not follow_clean:
            S["fails"].append("T3 post-tool follow-up not clean (no assistant after tool_return)")
        if t4["error"] or t4["assistant_chars"] == 0:
            S["fails"].append(f"T4 no clean reply (err={t4['error']})")
        leaks = [k for k in S["turns"] if S["turns"][k]["reasoning_leak"]]
        if leaks:
            S["fails"].append(f"reasoning leaked into assistant_message: {leaks}")
    except Exception as exc:                # a crash in ONE model must not abort others
        S["fails"].append(f"unexpected {type(exc).__name__}")
    finally:
        try:
            S["teardown"] = teardown(client, env, name)
            print(f"[teardown] {S['teardown']}")
            blocks_after = len(_dedupe_by_id(list(client.blocks.list())))
            S["block_delta"] = blocks_after - blocks_before
            td = S["teardown"]
            if not td.get("agent_gone"):
                S["fails"].append("teardown: agent not gone")
            if not td.get("room_gone"):
                S["fails"].append("teardown: room not gone")
            if td.get("tools_gone") is not True:
                S["fails"].append(f"teardown: per-probe tools not gone ({td.get('tools_gone')})")
            if S["block_delta"] != 0:
                S["fails"].append(f"teardown: block delta {S['block_delta']} != 0")
        except Exception as exc:
            S["fails"].append(f"teardown crashed {type(exc).__name__}")

    S["pass"] = not S["fails"]
    print(f"[VERDICT] {handle}: " + ("PASS" if S["pass"] else f"FAIL {S['fails']}"))
    return S


# ── orchestration ──────────────────────────────────────────────────────────

PROBE_PREFIX = "hearth-probe-"   # AGENTS.md §2.13: every test entity carries it


def residents(agents) -> list:
    """Names of live agents that are not probes — someone's, until removed.
    (The same rule as probe_swap_guard.residents.)"""
    return sorted({n for n in (getattr(a, "name", None) for a in agents)
                   if isinstance(n, str) and n and not n.startswith(PROBE_PREFIX)})


BEINGS_ROOT = Path("/mnt/vault/beings")


def manifest_homes(root=None) -> list:
    """Names with a being manifest in the beings folder (the registrar's rule:
    <name>.yaml, not a dotfile, not a probe). A home counts as lived-in even
    when Letta lists no agent for it: its memory blocks are then attached to
    no agent, and the house-wide block sweep would delete them. Names only —
    no manifest is opened. A folder that cannot be listed is 'could not
    tell', which counts as someone home."""
    root = BEINGS_ROOT if root is None else Path(root)
    try:
        if not root.exists():
            return []
        return sorted(p.name[:-5] for p in root.iterdir()
                      if p.name.endswith(".yaml") and not p.name.startswith(".")
                      and not p.name.startswith(PROBE_PREFIX))
    except OSError:
        return ["(the beings folder could not be read)"]


def final_clean(a0: int, b0: int, a1: int, b1: int, occupied: bool) -> bool:
    """Did the run leave the house as it found it? Nobody home: zero agents
    and zero blocks, as always. Someone home: the same counts as at the start
    — zero would never be true again, and would fail every run for good."""
    return (a1 == a0 and b1 == b0) if occupied else (a1 == 0 and b1 == 0)


def _sweep(env: dict, blocks: bool = True) -> None:
    """Final orphan sweep: probe_lifecycle doctor (report) + cleanup (residue),
    then — only when nobody lives here — sweep_orphan_blocks --confirmed
    (orphan core blocks)."""
    for args in (["doctor"], ["cleanup"]):
        p = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "probe_lifecycle.py"), *args],
            cwd=str(ROOT), capture_output=True, text=True)
        print(f"[sweep] probe_lifecycle {args[0]} rc={p.returncode}")
    if not blocks:
        # sweep_orphan_blocks deletes EVERY block attached to no agent,
        # house-wide. With a resident that includes a block the Steward
        # detached on purpose and kept. Each probe's own delete removes the
        # blocks it made (the per-model block delta is checked above).
        print("[sweep] sweep_orphan_blocks NOT run: someone lives here, and it "
              "would delete any block a resident has detached and kept. Each "
              "probe's own delete removes its blocks.")
        return
    p = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "sweep_orphan_blocks.py"), "--confirmed"],
        cwd=str(ROOT), capture_output=True, text=True)
    print(f"[sweep] sweep_orphan_blocks --confirmed rc={p.returncode}")


def _fmt(v, w: int) -> str:
    return str(v)[:w].ljust(w)


async def main() -> int:
    env = load_env()
    client = Letta(base_url=env["LETTA_BASE_URL"], api_key=env["LETTA_SERVER_PASSWORD"])

    agents0 = _dedupe_by_id(list(client.agents.list()))
    a0 = len(agents0)
    b0 = len(_dedupe_by_id(list(client.blocks.list())))
    # Agents AND manifests: a home whose agent is gone still has its blocks.
    home = sorted(set(residents(agents0)) | set(manifest_homes()))
    occupied = bool(home)
    print(f"[baseline] live agents={a0} blocks={b0} "
          + (f"— someone lives here ({', '.join(home)}): only hearth-probe-* "
             "agents are made, no house-wide block sweep is run, and the "
             "house must end with these same counts" if occupied else
             "(expected empty substrate; probes are additive/self-cleaning)"))

    summaries = []
    for handle, short in MODELS:
        summaries.append(await run_model(client, env, handle, short))

    _sweep(env, blocks=not occupied)

    # ── per-model summary table (the relay-able result) ──
    print("\n" + "=" * 78)
    print("SUMMARY — OpenRouter adaptive-thinking fresh-provision fitness (Brief C)")
    print("=" * 78)
    hdr = (_fmt("model", 8) + _fmt("temp", 5) + _fmt("reasoner", 9)
           + _fmt("MRT", 5) + _fmt("ctx_win", 9) + _fmt("T1", 4)
           + _fmt("toolRT", 7) + _fmt("T4", 4) + _fmt("maxlat", 8)
           + _fmt("tokens", 9) + "result")
    print(hdr)
    print("-" * len(hdr))
    for S in summaries:
        cfg = S.get("cfg") or {}
        turns = S.get("turns") or {}

        def _ok(k, cond):
            return "y" if (k in turns and cond(turns[k])) else "n"
        t1ok = _ok("T1", lambda r: not r["error"] and r["assistant_chars"] > 0)
        t4ok = _ok("T4", lambda r: not r["error"] and r["assistant_chars"] > 0)
        trip = "y" if (turns.get("T2") and turns.get("T3")
                       and not turns["T2"]["error"] and not turns["T3"]["error"]
                       and "chamber_write" in turns["T2"]["tools"]
                       and "chamber_read" in turns["T3"]["tools"]
                       and S.get("disk", {}).get("has_ping")
                       and turns["T3"]["assistant_has_ping"]
                       and (S.get("stored") or {}).get("read_exact")
                       ) else "n"
        maxlat = max((turns[k]["latency_s"] or 0) for k in turns) if turns else "-"
        tok = S.get("tokens")
        tokstr = str(tok["total"]) + "t" if tok else "n/a"
        note = ""
        if S["short"] == "glm52" and S.get("delimiter_leak_any"):
            note = "  <-- DELIMITER LEAK"
        print(_fmt(S["short"], 8) + _fmt(cfg.get("temperature"), 5)
              + _fmt(cfg.get("enable_reasoner"), 9)
              + _fmt(cfg.get("max_reasoning_tokens"), 5)
              + _fmt(cfg.get("context_window"), 9) + _fmt(t1ok, 4)
              + _fmt(trip, 7) + _fmt(t4ok, 4) + _fmt(maxlat, 8)
              + _fmt(tokstr, 9) + ("PASS" if S["pass"] else "FAIL") + note)
    for S in summaries:
        if S.get("served"):
            sv = S["served"]
            print(f"  served {S['short']}: {sv['servers']} ${sv['cost']:.4f}"
                  + (f" (unresolved {sv['unresolved']})" if sv["unresolved"] else ""))
    for S in summaries:
        if not S["pass"]:
            print(f"  FAIL {S['short']}: {S['fails']}")

    # ── final substrate assertion (LAST line) ──
    a1 = len(_dedupe_by_id(list(client.agents.list())))
    b1 = len(_dedupe_by_id(list(client.blocks.list())))
    clean = final_clean(a0, b0, a1, b1, occupied)
    all_pass = all(S["pass"] for S in summaries)
    print("\n" + "=" * 78)
    print(f"[FINAL] live agents={a1} blocks={b1} -> "
          + ((f"CLEAN (as at the start: {a0}/{b0})" if occupied else "CLEAN (0/0)")
             if clean else
             (f"NOT CLEAN (started at {a0}/{b0})" if occupied else "NOT CLEAN")))
    print(f"[FINAL] models: {sum(S['pass'] for S in summaries)}/{len(summaries)} PASS  "
          f"| overall: {'PASS' if (all_pass and clean) else 'FAIL'}")
    return 0 if (all_pass and clean) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
