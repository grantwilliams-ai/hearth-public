#!/usr/bin/env python3
"""Acceptance probe for the adaptive-only swap-path guard (LIVE).

Proves scripts/model_swap.py's is_adaptive_only guard: swapping a being ONTO an
adaptive-only OpenRouter Anthropic handle keeps max_reasoning_tokens = 0 (so it
never arms OpenRouter's explicit reasoning.max_tokens = the 400-prone style),
while every NON-adaptive target keeps the existing `before_mrt or 1024` restore
byte-for-byte. Includes a NEGATIVE CONTROL that force-arms MRT=1024 on Opus 4.8
to confirm the hazard is real (expects an HTTP 400).

WHICH HANDLES (since 2026-10-09; until then a list written here in July, which
had fallen behind the menu): the targets come from the menu itself,
model_options.json — by default EVERY paid row (api_models), in menu order,
each classed by model_swap's own rule:

  adaptive   model_swap.is_adaptive_only(handle): the swap must keep the
             reasoning budget at 0, and the turn after it must be clean;
  budget     every other paid row: the swap ARMS an explicit reasoning budget
             (the old one, else 1024) — which the fresh-provision fitness gate
             never sends — so the budget must be non-zero AND the turn after
             the swap must be clean (the provider accepts the budget);
  local      a local_models row, only when named with --handles: a control —
             the budget is checked, and NO turn is taken (no model is loaded).

A turn is CLEAN only when it really answered (turn_problem): a reply AND the
run's own completed stop, nothing raised, no error conveyed as an event. A
provider's refusal can arrive raised (the SDK raises for an HTTP 400) or in
band (Letta's error_message event, or a stop that is not a completed run),
and a stream can simply end; none of those is an answer, and each fails the
case under one fixed technical label.

  --handles a,b,c   exercise exactly these menu rows, in this order
  --list            print what a run would exercise and exit; contacts nothing

A handle that is not on the menu is refused before anything is contacted, and
so is a menu that cannot be read: a run of zero cases would "pass".

Method, per handle: fresh-provision a bland hearth-probe-sg-<nn> on a
NON-adaptive LOCAL baseline (ollama/mistral-small:24b; never given a turn),
read MRT; swap ONTO the target via model_swap.two_step_model_swap (the guarded
path); read MRT again; assert per class. Turns route through the REAL
dispatcher (letta_dispatcher.stream_message), streaming only. Teardown always
attempted; one case's failure never aborts others.

Reuses the fresh-provision + dispatcher-turn + zombie-cancel + teardown infra of
probe_openrouter_thinking_fitness.py. LIVE — spends one short paid turn per
paid row exercised (Grant-authorized; --handles narrows it, --list shows the
count first). NEVER add to SAFE_OFFLINE_TESTS; its selection and its verdict
are pinned hermetically by probes/probe_swap_guard_units.py.

Privacy: technical signals ONLY — MRT ints, temperature float, enable_reasoner
bool, event types, error TYPE names + numeric status. No API key values, no raw
agent/block IDs, no assistant content beyond the fixed probe string "ok".

Run (only on Grant's OK):  .venv/bin/python probes/probe_swap_guard.py
                           .venv/bin/python probes/probe_swap_guard.py --list
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))              # letta_dispatcher
sys.path.insert(0, str(ROOT / "scripts"))  # provisioner, probe_lifecycle, model_swap

from probe_lifecycle import load_env                      # noqa: E402
from register_chamber_tools import sanitize_being_identifier  # noqa: E402
import provisioner                                        # noqa: E402
import model_swap                                         # noqa: E402 — the code under test
from letta_client import Letta                            # noqa: E402
from letta_dispatcher import stream_message               # the REAL dispatcher  # noqa: E402
from turn_store import stop_completes                     # the house's stop rule  # noqa: E402

BASELINE = "ollama/mistral-small:24b"   # non-adaptive local starting model
PROBE_TEXT = "Reply with the word: ok."  # fixed probe string
TURN_BUDGET_S = 200

MENU_PATH = ROOT / "model_options.json"
# The negative control (a forced budget on an adaptive-only row, expecting the
# provider's 400) runs on this one handle, and only when it is among the cases.
NEG_CONTROL_HANDLE = "openrouter/anthropic/claude-opus-4.8"


# ── which handles (the menu, not a list kept here) ─────────────────────────

class SelectionError(ValueError):
    """The cases cannot be decided: the menu is unreadable or names no paid
    row, or --handles names nothing or a handle that is not on the menu."""


def menu_rows(path: Path = MENU_PATH) -> tuple[list, list]:
    """(paid handles, local handles) from model_options.json — api_models and
    local_models values, in menu order, each once. A row without a usable
    handle is skipped. Raises SelectionError when the file cannot be read, is
    not a mapping, or names no paid row."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SelectionError(
            f"the menu could not be read ({type(exc).__name__}): {path}") from None
    if not isinstance(data, dict):
        raise SelectionError(f"the menu is not a mapping: {path}")
    groups = []
    for key in ("api_models", "local_models"):
        rows: list = []
        entries = data.get(key)
        for entry in (entries if isinstance(entries, list) else []):
            value = entry.get("value") if isinstance(entry, dict) else None
            if isinstance(value, str) and value and value not in rows:
                rows.append(value)
        groups.append(rows)
    if not groups[0]:
        raise SelectionError(f"the menu names no paid (api_models) row: {path}")
    return groups[0], groups[1]


def select_cases(handles=None, path: Path = MENU_PATH) -> list:
    """The cases a run exercises, as (target handle, short, class) — class
    drives the assertion (module docstring).

    handles None: every paid row of the menu, in menu order.
    handles a list: exactly those rows, in the order given (a repeat is taken
    once); each must be on the menu — a paid row, or a local row as a control.
    short is the case's two-digit number; its disposable is
    hearth-probe-sg-<short>. Raises SelectionError rather than return a
    selection that is empty or names an unknown handle."""
    api, local = menu_rows(path)
    if handles is None:
        chosen = list(api)
    else:
        chosen = []
        for h in handles:
            h = h.strip() if isinstance(h, str) else ""
            if h and h not in chosen:
                chosen.append(h)
        if not chosen:
            raise SelectionError("--handles names no handle")
        unknown = [h for h in chosen if h not in api and h not in local]
        if unknown:
            raise SelectionError(
                "not on the menu (model_options.json): " + ", ".join(unknown))
    cases = []
    for n, handle in enumerate(chosen, start=1):
        klass = ("adaptive" if model_swap.is_adaptive_only(handle)
                 else "budget" if handle in api else "local")
        cases.append((handle, f"{n:02d}", klass))
    return cases


_EXPECTS = {
    "adaptive": "reasoning budget stays 0; a clean turn after the swap",
    "budget": "reasoning budget armed (non-zero); a clean turn after the swap",
    "local": "reasoning budget non-zero; NO turn (no model is loaded)",
}


def print_plan(cases: list) -> None:
    """What a run exercises: one line per case — its disposable, its class and
    its handle (last) — then the cost in paid turns. Prints only."""
    print(f"swap-guard probe — baseline {BASELINE} (provisioned, never given a turn)")
    for klass in ("adaptive", "budget", "local"):
        print(f"  {klass:9} {_EXPECTS[klass]}")
    print()
    for handle, short, klass in cases:
        print(f"hearth-probe-sg-{short}  {klass:9} {handle}")
    paid = sum(1 for _h, _s, k in cases if k != "local")
    counts = ", ".join(f"{sum(1 for c in cases if c[2] == k)} {k}"
                       for k in ("adaptive", "budget", "local"))
    neg = any(h == NEG_CONTROL_HANDLE for h, _s, _k in cases)
    print(f"\n{len(cases)} case(s): {counts} — {paid} short paid turn(s)"
          + (f", plus the negative control on {NEG_CONTROL_HANDLE} (one more "
             "turn, expected to be refused)" if neg else ""))


# ── helpers ────────────────────────────────────────────────────────────────

def _dedupe_by_id(items) -> list:
    seen: dict = {}
    for it in items:
        i = getattr(it, "id", None)
        if i is not None and i not in seen:
            seen[i] = it
    return list(seen.values())


def _cancel_active_runs(env: dict, agent_id: str) -> int:
    """Best-effort kill of server-side zombie runs after a client-side break."""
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
                creq = urllib.request.Request(f"{base}/v1/runs/{rid}/cancel",
                                              method="POST", headers=hdr, data=b"")
                urllib.request.urlopen(creq, timeout=10)
                n += 1
            except Exception:
                pass
        return n
    except Exception:
        return -1


def read_cfg(client, agent_id: str) -> dict:
    lc = client.agents.retrieve(agent_id=agent_id).llm_config
    return {
        "handle": getattr(lc, "handle", None) or getattr(lc, "model", None),
        "mrt": getattr(lc, "max_reasoning_tokens", None),
        "temp": getattr(lc, "temperature", None),
        "enable_reasoner": getattr(lc, "enable_reasoner", None),
    }


def force_mrt(client, agent_id: str, value: int) -> None:
    """Directly write max_reasoning_tokens (simulates an UNGUARDED swap)."""
    lc = client.agents.retrieve(agent_id=agent_id).llm_config
    d = lc.model_dump()
    d["max_reasoning_tokens"] = value
    client.agents.update(agent_id=agent_id, llm_config=d)


_STOP_LABEL = re.compile(r"[a-z_]{1,48}\Z")


def _stop_label(reason) -> str:
    """A stop reason as a printable label: Letta's own lower_snake value, or
    "other" for anything else — never free text."""
    return reason if isinstance(reason, str) and _STOP_LABEL.match(reason) else "other"


async def streamed_turn(client, env: dict, agent_id: str, text: str) -> dict:
    """One streamed turn via the REAL dispatcher. Technical signals only.

    Whether the run really finished is read off the dispatcher's stream by the
    house's own rule for a finished generation (turn_store.ProducerReceipt
    .finish), and recorded as `completed`:
      * nothing was raised (the SDK raises for an HTTP refusal) and the turn
        budget was not exceeded;
      * no error arrived as an EVENT — Letta's in-band error_message, which
        the SDK YIELDS rather than raises. The dispatcher redacts it to an
        "unknown" event and reports the fact, never the text, through its
        content-free on_error_event hook — so the hook is supplied here;
      * the run's own stop event was seen, and every value of it is one Letta
        records as a COMPLETED run (turn_store.stop_completes: end_turn,
        max_steps, tool_rule, requires_approval); a failed, cancelled or
        unknown stop is never cleared by a later one. A stream that simply
        ends — empty, or cut off after some text — has no stop.
    The dispatcher's own is_complete flag is NOT read: it is False on every
    event stream_message yields (it belongs to the Hearth's verified
    turn_result, a layer above this one). turn_problem() below turns the
    record into the verdict, which also wants a reply."""
    rec = {"error": None, "status": None, "asst_chars": 0, "replied": False,
           "completed": False, "events": [], "stops": [], "error_events": 0,
           "runs_cancelled": None, "latency_s": None}
    t0 = time.monotonic()
    asst: dict = {}
    stop_seen = stop_completed = False

    def _on_error_event() -> None:          # the fact only; never its text
        rec["error_events"] += 1

    gen = stream_message(client, agent_id, text, on_error_event=_on_error_event)
    try:
        async for ev in gen:
            et = ev.get("event_type")
            if not rec["events"] or rec["events"][-1] != et:
                rec["events"].append(et)
            if et == "assistant_message":
                mid = ev.get("message_id") or "_"
                c = ev.get("content")
                if isinstance(c, str):
                    asst[mid] = c
            elif et == "stop_reason":
                reason = ev.get("content")
                # The producers' rule (ProducerReceipt.saw_stop): EVERY stop
                # seen must be a completed-run stop.
                stop_completed = (stop_completes(reason)
                                  and (stop_completed or not stop_seen))
                stop_seen = True
                rec["stops"].append(_stop_label(reason))
            if time.monotonic() - t0 > TURN_BUDGET_S:
                rec["error"] = "TurnBudgetExceeded"
                break
    except Exception as exc:                # never print the message (may carry IDs)
        rec["error"] = type(exc).__name__
        st = getattr(exc, "status_code", None)
        rec["status"] = st if isinstance(st, int) else None
    finally:
        try:
            await gen.aclose()
        except Exception:
            pass
    if rec["error"]:
        rec["runs_cancelled"] = _cancel_active_runs(env, agent_id)
    rec["asst_chars"] = sum(len(v) for v in asst.values())
    rec["replied"] = any(v.strip() for v in asst.values())
    rec["completed"] = bool(not rec["error"] and not rec["error_events"]
                            and stop_seen and stop_completed)
    rec["latency_s"] = round(time.monotonic() - t0, 1)
    return rec


def turn_problem(t: dict):
    """None when a turn really answered — a reply and the run's own completed
    stop, nothing raised, no error event — else WHY NOT, as one fixed
    technical label (an exception's type and status; never a provider's
    words). The order is the order of blame:

      <Type>/<status>        the SDK raised (an HTTP refusal), or the budget ran out
      StreamErrorEvent       Letta's error_message, conveyed as an event
      NoStopEvent            the stream ended without the run's own stop —
                             an empty stream, or one cut off mid-reply
      StopNotCompleted:<r>   the run stopped, but not as a completed run
      EmptyReply             the run completed and said nothing"""
    if t.get("error"):
        return f"{t['error']}/{t.get('status')}"
    if t.get("error_events"):
        return "StreamErrorEvent"
    if not t.get("stops"):
        return "NoStopEvent"
    if not t.get("completed"):
        return "StopNotCompleted:" + ",".join(t["stops"])
    if not t.get("replied"):
        return "EmptyReply"
    return None


def is_refusal(problem) -> bool:
    """True when a turn_problem label says the run was REFUSED or FAILED — the
    SDK raised, Letta conveyed an error event, or the run stopped as something
    other than a completed run. False for a turn that merely gave no answer
    (nothing came, it was cut off, it ran out of time, it completed and said
    nothing) and for a clean one. The negative control reads only the first
    kind as its hazard confirmed."""
    return bool(problem) and not str(problem).startswith(
        ("NoStopEvent", "EmptyReply", "TurnBudgetExceeded"))


def _turn_line(t: dict) -> str:
    """One turn's record as a redacted line (technical signals only)."""
    return (f"  [turn] events={t['events']} asst_chars={t['asst_chars']} "
            f"stops={t['stops']} error_events={t['error_events']} "
            f"completed={t['completed']} lat_s={t['latency_s']} "
            f"err={t['error']} status={t['status']} -> "
            f"{turn_problem(t) or 'clean'}")


def provision(client, name: str) -> None:
    res = provisioner.provision_probe(client, {
        "name": name, "category": "smoke", "max_turns": 40,
        "purpose": "swap-guard acceptance (adaptive-only MRT guard)",
        "tools": [], "model": BASELINE,   # bland: no tools needed for a trivial reply
    })
    if res.status != "ok":
        raise RuntimeError(f"provision status={res.status}")


def _delete(name: str, force: bool = False) -> int:
    cmd = [sys.executable, str(ROOT / "scripts" / "probe_lifecycle.py"),
           "delete", "--name", name]
    if force:
        cmd.append("--force")
    return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True).returncode


def teardown(client, env: dict, name: str) -> dict:
    ident = sanitize_being_identifier(name)
    out = {"delete_rc": None, "forced": False, "agent_gone": None, "tools_gone": None}
    try:
        rows = _dedupe_by_id(list(client.agents.list(name=name)))
        if rows:
            _cancel_active_runs(env, rows[0].id)
    except Exception:
        pass
    out["delete_rc"] = _delete(name)
    gone = len(_dedupe_by_id(list(client.agents.list(name=name)))) == 0
    if not gone:
        out["forced"] = True
        out["delete_rc"] = _delete(name, force=True)
        gone = len(_dedupe_by_id(list(client.agents.list(name=name)))) == 0
    out["agent_gone"] = gone
    try:
        leftover = [t for t in _dedupe_by_id(list(client.tools.list()))
                    if ident in (getattr(t, "name", "") or "")]
        out["tools_gone"] = (len(leftover) == 0)
    except Exception as exc:
        out["tools_gone"] = f"err:{type(exc).__name__}"
    return out


# ── one case ────────────────────────────────────────────────────────────────

async def run_case(client, env: dict, target: str, short: str, klass: str,
                   blocks_before: int) -> dict:
    name = f"hearth-probe-sg-{short}"
    S = {"target": target, "short": short, "class": klass, "before": None,
         "after": None, "swap": None, "turn": None, "neg": None,
         "block_delta": None, "fails": [], "pass": False}
    print(f"\n{'='*76}\n[CASE] {klass:16} {target}  ->  {name}\n{'='*76}")
    try:
        provision(client, name)
        rows = _dedupe_by_id(list(client.agents.list(name=name)))
        if len(rows) != 1:
            S["fails"].append(f"expected 1 agent, found {len(rows)}")
            return S
        aid = rows[0].id                    # held internally; never printed

        S["before"] = read_cfg(client, aid)
        print(f"[before] baseline={BASELINE} mrt={S['before']['mrt']} "
              f"temp={S['before']['temp']} enable_reasoner={S['before']['enable_reasoner']}")

        # THE swap under test (guarded path)
        S["swap"] = model_swap.two_step_model_swap(client, aid, target)
        S["after"] = read_cfg(client, aid)
        a = S["after"]
        print(f"[after ] handle={a['handle']} mrt={a['mrt']} "
              f"temp={a['temp']} enable_reasoner={a['enable_reasoner']} "
              f"swap_reports_mrt_preserved={S['swap'].get('mrt_preserved')}")

        if a["handle"] != target:
            S["fails"].append(f"swap did not land handle (got {a['handle']})")

        if klass == "adaptive":
            if a["mrt"] != 0:
                S["fails"].append(f"ADAPTIVE mrt={a['mrt']} != 0 (guard did not fire)")
            if a["temp"] != 1.0:
                S["fails"].append(f"ADAPTIVE temp={a['temp']} != 1.0")
            # enable_reasoner: reported; the guard writes ONLY max_reasoning_tokens
            # (diff-verified), so this reflects the target model's Letta default.
            print("[adaptive] streamed dispatcher turn (expect a reply and a "
                  "completed stop — NO refusal)...")
            S["turn"] = await streamed_turn(client, env, aid, PROBE_TEXT)
            t = S["turn"]
            print(_turn_line(t))
            problem = turn_problem(t)
            if problem:
                S["fails"].append(
                    f"ADAPTIVE turn not clean after the swap: {problem} "
                    "(expected a reply and a completed stop)")

            if target == NEG_CONTROL_HANDLE:
                # NEGATIVE CONTROL: force MRT=1024 (unguarded-swap simulation) ->
                # expect the provider's refusal. It can arrive RAISED (HTTP 400)
                # or IN BAND (an error event, or a stop that is not a completed
                # run): each is the hazard confirmed (is_refusal). A stream
                # that just ends, a turn that ran out of time, or a completed
                # run that says nothing proves neither way.
                print("[neg-control] force max_reasoning_tokens=1024 then turn "
                      "(expect a refusal)...")
                force_mrt(client, aid, 1024)
                ncfg = read_cfg(client, aid)
                nturn = await streamed_turn(client, env, aid, PROBE_TEXT)
                nproblem = turn_problem(nturn)
                confirmed = is_refusal(nproblem)
                S["neg"] = {"forced_mrt": ncfg["mrt"],
                            "enable_reasoner_at_neg": ncfg["enable_reasoner"],
                            "turn_error": nturn["error"], "turn_status": nturn["status"],
                            "asst_chars": nturn["asst_chars"],
                            "problem": nproblem, "confirmed": confirmed}
                print(f"  [neg] forced_mrt={ncfg['mrt']} enable_reasoner={ncfg['enable_reasoner']} "
                      f"-> {nproblem or 'a clean reply'} asst_chars={nturn['asst_chars']}")
                if confirmed:
                    print(f"  [neg] CONFIRMED hazard: unguarded MRT=1024 -> {nproblem}")
                elif nproblem:
                    print(f"  [neg] INCONCLUSIVE ({nproblem}): the forced turn neither "
                          "answered nor was refused; report explicitly, does NOT fail "
                          "the guard")
                else:
                    print("  [neg] NO refusal — hazard weaker than modeled "
                          f"(enable_reasoner={ncfg['enable_reasoner']}); "
                          "report explicitly, does NOT fail the guard")
        else:
            # every non-adaptive target (a paid "budget" row, or a "local"
            # control): MRT must stay non-zero
            expected = (S["before"]["mrt"] or 1024)
            if a["mrt"] in (0, None):
                S["fails"].append(
                    f"{klass} mrt={a['mrt']} is 0/None (guard OVER-fired on a non-adaptive target!)")
            print(f"[control] mrt after swap = {a['mrt']} (expected non-zero, "
                  f"~before_mrt-or-1024={expected}) -> "
                  f"{'OK non-zero' if a['mrt'] not in (0, None) else 'WRONG'}")
            if klass == "budget":
                # The swap just armed an explicit reasoning budget on a PAID
                # row — the one thing the fresh-provision fitness gate never
                # sends. A provider that refuses it (as the adaptive-only rows
                # do) shows on the first turn after the swap, so take it. A
                # "local" control gets no turn: that would load a model.
                print("[budget] streamed dispatcher turn after the swap (expect a "
                      "reply and a completed stop — NO refusal)...")
                S["turn"] = await streamed_turn(client, env, aid, PROBE_TEXT)
                t = S["turn"]
                print(_turn_line(t))
                problem = turn_problem(t)
                if problem:
                    S["fails"].append(
                        f"BUDGET turn not clean after the swap: {problem} "
                        "(expected a reply and a completed stop: the provider "
                        "must accept the armed budget)")
    except Exception as exc:                # one case must not abort the others
        S["fails"].append(f"unexpected {type(exc).__name__}")
    finally:
        try:
            td = teardown(client, env, name)
            print(f"[teardown] {td}")
            if not td.get("agent_gone"):
                S["fails"].append("teardown: agent not gone")
            if td.get("tools_gone") is not True:
                S["fails"].append(f"teardown: tools not gone ({td.get('tools_gone')})")
            blocks_after = len(_dedupe_by_id(list(client.blocks.list())))
            S["block_delta"] = blocks_after - blocks_before
            if S["block_delta"] != 0:
                S["fails"].append(f"teardown: block delta {S['block_delta']} != 0")
        except Exception as exc:
            S["fails"].append(f"teardown crashed {type(exc).__name__}")

    S["pass"] = not S["fails"]
    print(f"[VERDICT] {target}: " + ("PASS" if S["pass"] else f"FAIL {S['fails']}"))
    return S


PROBE_PREFIX = "hearth-probe-"   # AGENTS.md §2.13: every test entity carries it


def residents(agents) -> list:
    """Names of live agents that are not probes — someone's, until removed."""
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
    """Did the run leave the house as it found it? Nobody home: zero agents and zero
    blocks, as always. Someone home: the same counts as at the start — zero would
    never be true again, and would fail every run for good."""
    return (a1 == a0 and b1 == b0) if occupied else (a1 == 0 and b1 == 0)


def _sweep(env: dict, blocks: bool = True) -> None:
    for args in (["doctor"], ["cleanup"]):
        p = subprocess.run([sys.executable, str(ROOT / "scripts" / "probe_lifecycle.py"), *args],
                           cwd=str(ROOT), capture_output=True, text=True)
        print(f"[sweep] probe_lifecycle {args[0]} rc={p.returncode}")
    if not blocks:
        # sweep_orphan_blocks deletes EVERY block attached to no agent, house-wide. With a
        # resident that includes a block the Steward detached on purpose and kept.
        print("[sweep] sweep_orphan_blocks NOT run: someone lives here, and it would delete any "
              "block a resident has detached and kept. Each probe's own delete removes its blocks.")
        return
    p = subprocess.run([sys.executable, str(ROOT / "scripts" / "sweep_orphan_blocks.py"), "--confirmed"],
                       cwd=str(ROOT), capture_output=True, text=True)
    print(f"[sweep] sweep_orphan_blocks --confirmed rc={p.returncode}")


def _fmt(v, w: int) -> str:
    return str(v)[:w].ljust(w)


async def run(cases: list) -> int:
    """The live run over `cases` (select_cases' output)."""
    env = load_env()
    client = Letta(base_url=env["LETTA_BASE_URL"], api_key=env["LETTA_SERVER_PASSWORD"])

    agents0 = _dedupe_by_id(list(client.agents.list()))
    a0 = len(agents0)
    b0 = len(_dedupe_by_id(list(client.blocks.list())))
    # Agents AND manifests: a home whose agent is gone still has its blocks.
    home = sorted(set(residents(agents0)) | set(manifest_homes()))
    occupied = bool(home)
    print(f"[baseline] live agents={a0} blocks={b0}"
          + (f" — someone lives here ({', '.join(home)}): only hearth-probe-sg-* agents are made, "
             "and the house must end with these same counts" if occupied else ""))

    summaries = []
    for target, short, klass in cases:
        b_before = len(_dedupe_by_id(list(client.blocks.list())))
        summaries.append(await run_case(client, env, target, short, klass, b_before))

    _sweep(env, blocks=not occupied)

    # ── summary table ──
    print("\n" + "=" * 76)
    print("SUMMARY — adaptive-only swap-path guard acceptance")
    print("=" * 76)
    hdr = (_fmt("case", 6) + _fmt("class", 10) + _fmt("mrt_before", 11)
           + _fmt("mrt_after", 10) + _fmt("temp", 5) + _fmt("expect", 9)
           + _fmt("turn", 20) + _fmt("result", 7) + "handle")
    print(hdr)
    print("-" * len(hdr))
    for S in summaries:
        b = S.get("before") or {}
        a = S.get("after") or {}
        expect = "MRT==0" if S["class"] == "adaptive" else "MRT!=0"
        t = S.get("turn") or {}
        turn = "-"                                  # a "local" control takes no turn
        if S["class"] in ("adaptive", "budget") and t:
            turn = turn_problem(t) or "clean"
        print(_fmt(S["short"], 6) + _fmt(S["class"], 10) + _fmt(b.get("mrt"), 11)
              + _fmt(a.get("mrt"), 10) + _fmt(a.get("temp"), 5) + _fmt(expect, 9)
              + _fmt(turn, 20) + _fmt("PASS" if S["pass"] else "FAIL", 7) + S["target"])
    for S in summaries:
        if not S["pass"]:
            print(f"  FAIL {S['short']} {S['target']}: {S['fails']}")

    # negative-control callout
    neg = next((S["neg"] for S in summaries if S.get("neg")), None)
    if neg:
        print(f"\n[NEGATIVE CONTROL — opus-4.8, forced MRT={neg['forced_mrt']}, "
              f"enable_reasoner={neg['enable_reasoner_at_neg']}]")
        if neg["confirmed"]:
            print(f"  Unguarded-style config -> {neg['problem']} "
                  "= hazard CONFIRMED (this is exactly what the guard prevents).")
        elif neg["problem"]:
            print(f"  Unguarded-style config -> {neg['problem']}: INCONCLUSIVE — the "
                  "forced turn neither answered nor was refused. Reported for the "
                  "record; the guard's MRT=0 behavior is unaffected either way.")
        else:
            print("  Unguarded-style config produced NO refusal — the modeled hazard did "
                  "NOT reproduce here. Reported for the record; the guard's MRT=0 "
                  "behavior is unaffected either way.")

    # ── final substrate assertion (LAST) ──
    a1 = len(_dedupe_by_id(list(client.agents.list())))
    b1 = len(_dedupe_by_id(list(client.blocks.list())))
    clean = final_clean(a0, b0, a1, b1, occupied)
    all_pass = all(S["pass"] for S in summaries)
    print("\n" + "=" * 76)
    print(f"[FINAL] live agents={a1} blocks={b1} -> "
          + ((f"CLEAN (as at the start: {a0}/{b0})" if occupied else "CLEAN (0/0)") if clean
             else (f"NOT CLEAN (started at {a0}/{b0})" if occupied else "NOT CLEAN")))
    print(f"[FINAL] cases: {sum(S['pass'] for S in summaries)}/{len(summaries)} PASS  "
          f"| overall: {'PASS' if (all_pass and clean) else 'FAIL'}")
    return 0 if (all_pass and clean) else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Swap-path guard acceptance (LIVE). Targets come from the "
                    "menu, model_options.json: by default every paid row.")
    ap.add_argument("--handles", default=None, metavar="a,b,c",
                    help="exercise exactly these menu rows (comma-separated), in "
                         "this order; a local row is a control (no turn)")
    ap.add_argument("--list", action="store_true",
                    help="print what a run would exercise and exit; contacts nothing")
    args = ap.parse_args(argv)
    try:
        cases = select_cases(None if args.handles is None
                             else args.handles.split(","))
    except SelectionError as exc:           # refused before anything is contacted
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print_plan(cases)
    if args.list:
        return 0
    print()
    return asyncio.run(run(cases))


if __name__ == "__main__":
    sys.exit(main())
