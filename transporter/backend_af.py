#!/usr/bin/env python3
"""Transporter v1 — back-end emitter (TRANSPORTER_V1_SPEC.md §5).

Consumes the standard intermediate plus a DONOR .af (the v2 export of a
freshly provisioned, empty being — `provision_being` then `export_file`) and
emits ONE warm-start .af ready for `import_file(..., as the being)`.

Why a donor: the donor supplies everything we must not hand-fabricate —
tool set, llm/embedding config, block scaffolding, agent envelope — all of
which the carry matrix proved CARRY cleanly. This emitter touches exactly
three things, all per the proven Phase-2 recipe:

  1. agents[0]["messages"]               — authored 19-key turns, oldest →
     newest, EARLIEST in the array (array position governs order, not
     created_at).
  2. agents[0]["in_context_message_ids"] — donor system head + the trailing
     recent-window tail (this is what makes the tail live-in-context).
  3. core block values                   — persona / human / self_state /
     threads from Grant-authored memory_blocks (empty slot → donor
     placeholder kept, as provisioner does today).

Hard rules encoded from the carry matrix / Phase-2 addendum:
  * message ids are file-local "message-<int>" — a uuid suffix hard-fails
    import (HTTP 400 "should have integer suffix");
  * created_at carries natively (ISO-8601 with offset) and is NOT what
    orders the stream;
  * only user/assistant text turns with signature: null are authored —
    never tool / approval / system turns (stays off the §13 unsigned-
    function-call corruption path);
  * otid: fresh uuid per turn (not relied on either way).

This script never contacts a server. Import + verify + teardown live in the
bland E2E (validation plan step 2), run against a disposable hearth-probe-*.

Usage:
  python3 backend_af.py intermediate.json --donor donor.af -o warmstart.af \
      [--donor-turns drop|after] [--max-live-turn-chars 8000] \
      [--max-live-window-tokens N] [--no-conv-markers] \
      [--history-package history_package.md]
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import tempfile
import sys
import uuid
from typing import Any

from transporter_common import (
    sha256_file,
    sha256_text,
    validate_intermediate,
)

# Fallback authored-message key template, from the carry-matrix recon (§5 of
# the spec). Used ONLY if the donor has no user/assistant message to mirror —
# in that case a warning is emitted and the key set must be re-verified in the
# bland E2E before any real use.
FALLBACK_TEMPLATE_KEYS: dict[str, Any] = {
    "id": None, "content": None, "created_at": None, "role": None,
    "model": None, "otid": None, "name": None, "sender_id": None,
    "group_id": None, "batch_item_id": None, "tool_call_id": None,
    "tool_calls": None, "approval_request_id": None, "approve": None,
    "denial_reason": None, "tool_returns": [], "approvals": [],
    "type": "message",
}

# Total live-window token budget (spec §7). The per-turn char cap bounds a
# single live turn; this bounds the SUM of the live tail, which can overflow the
# context window in aggregate and trigger import compaction even when no single
# turn is oversize. Default budget = LIVE_BUDGET_FRACTION × donor context_window;
# if the donor's context_window can't be read, fall back to a conservative fixed
# char budget. ~4 chars/token estimate (matches the §7 recon convention).
LIVE_BUDGET_FRACTION = 0.5
FALLBACK_LIVE_WINDOW_CHARS = 24000
CHARS_PER_TOKEN = 4


def load_json(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def donor_context_window(agent: dict) -> int | None:
    """Best-effort read of the donor's context_window from its llm config.

    Tries the canonical agents[0].llm_config.context_window first, then falls
    back to the first positive-int 'context_window' found anywhere under the
    agent (robust to 0.16.7 schema drift). Returns None when not determinable —
    the caller then uses the conservative fixed-char fallback budget."""
    llm = agent.get("llm_config")
    if isinstance(llm, dict):
        cw = llm.get("context_window")
        if isinstance(cw, int) and cw > 0:
            return cw
    found: list[int] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "context_window" and isinstance(v, int) and v > 0:
                    found.append(v)
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(agent)
    return found[0] if found else None


def count_donor_turns(af_path) -> tuple[int, int]:
    """Count the donor's (system, non-system) messages WITHOUT surfacing any
    content — the freshness readout for plan surfaces (a fresh 0-turn donor
    export is system-head-only, so non-system == 0). Loads the .af once and
    discards it; counts roles only (AGENTS §2.1: raw .af contents never
    surface). Raises ValueError on anything that isn't a readable
    single-agent .af — plan endpoints catch it and report "unreadable"
    instead of crashing (they must stay read-only-safe)."""
    try:
        af = load_json(str(af_path))
    except Exception as e:
        raise ValueError("donor unreadable") from e
    agents = af.get("agents") if isinstance(af, dict) else None
    if (not isinstance(agents, list) or len(agents) != 1
            or not isinstance(agents[0], dict)):
        raise ValueError("donor is not a single-agent .af")
    msgs = agents[0].get("messages") or []
    if not isinstance(msgs, list):
        raise ValueError("donor messages malformed")
    system = sum(1 for m in msgs
                 if isinstance(m, dict) and m.get("role") == "system")
    return system, len(msgs) - system


def freshness_warning(donor_turns_mode: str, non_system: int) -> str | None:
    """The A-4 donor-freshness warning: in the default `drop` mode a donor
    carrying prior non-system turns silently loses them — say so. In `after`
    mode the turns are deliberately kept, so no warning. None == quiet."""
    if donor_turns_mode == "drop" and non_system > 0:
        return (f"donor carries {non_system} prior non-system turn(s) — "
                "a fresh 0-turn donor is expected; they were dropped")
    return None


def pick_template(donor_msgs: list[dict], warnings: list[str]) -> dict:
    """Mirror the key set of a real donor user/assistant message so authored
    objects match the live schema exactly (robust to minor schema drift)."""
    for m in donor_msgs:
        if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
            t = {k: (None if not isinstance(v, list) else [])
                 for k, v in m.items()}
            if "type" in m:
                t["type"] = m["type"]
            return t
    warnings.append(
        "donor has no user/assistant message to mirror — using the recon "
        "fallback key template; RE-VERIFY key set in the bland E2E")
    return dict(FALLBACK_TEMPLATE_KEYS)


def author_message(template: dict, role: str, text: str, ts: str,
                   model: str | None) -> dict:
    m = copy.deepcopy(template)
    m["id"] = None                      # numbered in final renumber pass
    m["role"] = role
    m["content"] = [{"type": "text", "text": text, "signature": None}]
    m["created_at"] = ts
    m["model"] = model if role == "assistant" else None
    m["otid"] = str(uuid.uuid4())
    for k in ("name", "sender_id", "group_id", "batch_item_id",
              "tool_call_id", "tool_calls", "approval_request_id",
              "approve", "denial_reason"):
        if k in m:
            m[k] = None
    for k in ("tool_returns", "approvals"):
        if k in m:
            m[k] = []
    if "type" in m:
        m["type"] = "message"
    return m


def set_block_values(doc: Any, values: dict[str, str],
                     applied: dict[str, bool]) -> None:
    """Update every block object (dict with matching 'label' and a 'value'
    key) anywhere in the .af. Covers top-level blocks and any agent-embedded
    copies without assuming which the importer reads."""
    if isinstance(doc, dict):
        label = doc.get("label")
        # isinstance(label, str) first: a tool's json_schema can carry a
        # parameter literally named "label" whose value is a schema dict —
        # `label in values` on an unhashable dict would otherwise raise.
        if (isinstance(label, str) and label in values and "value" in doc
                and values[label].strip()):
            doc["value"] = values[label]
            applied[label] = True
        for v in doc.values():
            set_block_values(v, values, applied)
    elif isinstance(doc, list):
        for v in doc:
            set_block_values(v, values, applied)


def turn_marker(prev_conv: str | None, conv: str) -> str | None:
    """Inline boundary marker when the merged stream crosses a conversation
    (spec §4: the merged thread stays legible).

    Returns None on the very FIRST turn (prev_conv is None): the opening message
    has nothing before it, so a "continued from" marker there is spurious.
    Markers fire only on a genuine crossing after turn 1.

    Gap-5 caveat (no behavior change): marker application is user-turn-only (see
    main()) and the front-end emits one global chronological turn-stream. So
    genuinely time-overlapping conversations can interleave (A/B/A/B) and a
    crossing that lands on an assistant turn shows no marker. Fine for our 1–2-
    conversation, mostly-sequential corpus; revisit only for heavily concurrent
    histories."""
    if prev_conv is None:
        return None
    if conv != prev_conv:
        return f"[— continued from conversation: “{conv}” —]\n\n"
    return None


def _atomic_write_text(path: str, text: str) -> None:
    """Write text atomically: a temp file in the same dir, fsync, os.replace.

    OBS-e: a hand-run of this CLI (outside the router) used to write -o / the
    history package with a plain open('w'), so a crash / timeout-kill mid-write
    left a TRUNCATED file under the final name. This gives the CLI path the same
    crash-safety the router's BUG-51 temp-promote gives the box path. The temp
    name is a dotfile with a .tmp suffix, so it can never match a *.af status
    glob."""
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(
        dir=d, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("intermediate")
    ap.add_argument("--donor", required=True,
                    help=".af exported from a freshly provisioned being")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--donor-turns", choices=["drop", "after"], default="drop",
                    help="donor's own non-system boot turns: drop (default, "
                         "mostly-authored variant) or keep after authored "
                         "history (append variant)")
    ap.add_argument("--max-live-turn-chars", type=int, default=8000,
                    help="turns longer than this are never live-in-context "
                         "(spec §7 over-window doctrine)")
    ap.add_argument("--max-live-window-tokens", type=int, default=None,
                    help="cap the SUM of live-tail tokens (est len//4); oldest "
                         "live turns demote to present-not-in-context until "
                         "under budget. Default 0.5 × donor context_window; "
                         "overrides that fraction when set (spec §7)")
    ap.add_argument("--history-package",
                    help="write archival-tier turns to this Memory-package "
                         "markdown (required if remainder == 'archival')")
    ap.add_argument("--conv-markers", action=argparse.BooleanOptionalAction,
                    default=True,
                    help="emit inline boundary markers on conversation "
                         "crossings (default on; --no-conv-markers disables)")
    args = ap.parse_args()

    warnings: list[str] = []

    inter = load_json(args.intermediate)
    errs = validate_intermediate(inter)
    if errs:
        print("INTERMEDIATE INVALID — refusing to emit:")
        for e in errs:
            print(" -", e)
        return 1

    af = load_json(args.donor)
    agents = af.get("agents")
    if not isinstance(agents, list) or len(agents) != 1:
        print("DONOR INVALID: expected exactly one agent in the .af "
              f"(found {0 if not agents else len(agents)})")
        return 1
    agent = agents[0]
    donor_msgs: list[dict] = agent.get("messages", []) or []
    donor_in_ctx: list[str] = agent.get("in_context_message_ids", []) or []

    template = pick_template(donor_msgs, warnings)

    donor_system = [m for m in donor_msgs if m.get("role") == "system"]
    donor_other = [m for m in donor_msgs if m.get("role") != "system"]
    donor_system_in_ctx = [m for m in donor_system
                           if m.get("id") in donor_in_ctx]
    if not donor_system:
        warnings.append("donor carries no system message — verify the "
                        "import accepts a system-less stream in the E2E")
    fw = freshness_warning(args.donor_turns, len(donor_other))
    if fw:
        warnings.append(fw)

    # --- Tiering --------------------------------------------------------
    turns = inter["turns"]
    window = inter["window_policy"]["recent_in_context"]
    remainder = inter["window_policy"]["remainder"]

    archival_turns: list[dict] = []
    message_turns: list[dict] = turns
    if remainder == "archival":
        if not args.history_package:
            print("remainder == 'archival' requires --history-package "
                  "(archival passages do NOT carry through .af — carry "
                  "matrix; the package is the durable carrier)")
            return 1
        if len(turns) > window:
            archival_turns = turns[:-window]
            message_turns = turns[-window:]

    # --- Author messages -------------------------------------------------
    authored: list[dict] = []
    live_flags: list[bool] = []
    prev_conv: str | None = None
    oversize = 0
    for t in message_turns:
        text = t["text"]
        if args.conv_markers:
            marker = turn_marker(prev_conv, t["source_conv"])
            if marker and t["role"] == "user":
                text = marker + text
            prev_conv = t["source_conv"]
        msg = author_message(template, t["role"], text, t["ts"],
                             t["source_model"])
        authored.append(msg)
        # F-T6: the turn's OWN text is what the cap is about. The boundary
        # marker just prepended (about 45 characters) used to push a turn of
        # exactly the cap over it and out of live memory.
        too_big = len(t["text"]) > args.max_live_turn_chars
        if too_big:
            oversize += 1
        live_flags.append(not too_big)

    # Trailing-window live selection, skipping oversize turns (§7: an
    # over-window single message must never be one live turn). live_idx is built
    # newest → oldest (so live_idx[-1] is the oldest live turn).
    live_idx: list[int] = []
    for i in range(len(authored) - 1, -1, -1):
        if len(live_idx) >= window:
            break
        if live_flags[i]:
            live_idx.append(i)
    if len(live_idx) < min(window, len(authored)):
        warnings.append(f"live tail is {len(live_idx)} turns "
                        f"(window {window}); {oversize} oversize turn(s) "
                        "demoted to present-not-in-context")

    # Total live-window TOKEN budget (spec §7): bound the SUM of the live tail,
    # not just turn count + per-turn chars. Default budget = fraction × donor
    # context_window; conservative fixed-char fallback if it can't be read.
    ctx_window = donor_context_window(agent)
    if args.max_live_window_tokens is not None:
        budget_tokens = args.max_live_window_tokens
        budget_basis = "override"
    elif ctx_window:
        budget_tokens = int(LIVE_BUDGET_FRACTION * ctx_window)
        budget_basis = f"{LIVE_BUDGET_FRACTION:g}×context_window({ctx_window})"
    else:
        budget_tokens = FALLBACK_LIVE_WINDOW_CHARS // CHARS_PER_TOKEN
        budget_basis = (f"fallback {FALLBACK_LIVE_WINDOW_CHARS} chars "
                        "(donor context_window unreadable)")

    def _est_tokens(i: int) -> int:
        return len(authored[i]["content"][0]["text"]) // CHARS_PER_TOKEN

    # Demote the OLDEST live turns (pop from the tail of live_idx) to present-
    # not-in-context until the live tail fits the budget. Demoted turns stay in
    # `messages` (durable history); they only leave in_context_message_ids.
    live_tail_tokens = sum(_est_tokens(i) for i in live_idx)
    budget_demoted = 0
    while live_idx and live_tail_tokens > budget_tokens:
        oldest = live_idx.pop()
        live_tail_tokens -= _est_tokens(oldest)
        budget_demoted += 1
    if budget_demoted:
        warnings.append(f"{budget_demoted} live turn(s) demoted to present-not-"
                        f"in-context to fit the live-tail token budget "
                        f"({budget_tokens} tokens; basis {budget_basis})")
    live_set = set(live_idx)

    # --- Assemble final stream (array position governs order) ------------
    final_msgs: list[dict] = []
    in_context_objs: list[dict] = []

    for m in donor_system:                       # system head stays first
        final_msgs.append(m)
        if m in donor_system_in_ctx or not donor_in_ctx:
            in_context_objs.append(m)

    for i, m in enumerate(authored):             # history, oldest → newest
        final_msgs.append(m)
        if i in live_set:
            in_context_objs.append(m)

    if args.donor_turns == "after":              # append variant
        final_msgs.extend(donor_other)
        for m in donor_other:
            if m.get("id") in donor_in_ctx:
                in_context_objs.append(m)

    # --- Renumber: file-local message-<int>, never uuid suffixes ---------
    for n, m in enumerate(final_msgs):
        m["id"] = f"message-{n}"
    agent["messages"] = final_msgs
    agent["in_context_message_ids"] = [m["id"] for m in in_context_objs]

    # --- Blocks -----------------------------------------------------------
    applied = {k: False for k in ("persona", "human", "self_state", "threads")}
    set_block_values(af, inter["memory_blocks"], applied)
    authored_blocks = [k for k, v in applied.items() if v]
    placeholder_blocks = [
        k for k in applied
        if not applied[k] and inter["memory_blocks"].get(k, "").strip()]
    if placeholder_blocks:
        warnings.append(f"authored block text supplied but no matching "
                        f"donor block found for: {placeholder_blocks}")

    # --- History package (archival tier) ----------------------------------
    package_digest = None
    if archival_turns and args.history_package:
        lines = [f"# History package — {inter['being']}",
                 f"Source: {inter['source']['provider']} · "
                 f"{inter['source']['export']}",
                 f"Turns: {len(archival_turns)} (older than the live/history "
                 "window; durable record for the Memory room)", ""]
        prev = None
        for t in archival_turns:
            if t["source_conv"] != prev:
                lines.append(f"\n## Conversation: {t['source_conv']}\n")
                prev = t["source_conv"]
            who = inter["being"] if t["role"] == "assistant" else "Steward"
            lines.append(f"**{who}** · {t['ts']}\n\n{t['text']}\n")
        text = "\n".join(lines)
        _atomic_write_text(args.history_package, text)   # OBS-e
        package_digest = sha256_text(text)

    # --- Emit --------------------------------------------------------------
    af_text = json.dumps(af, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(args.out, af_text)                # OBS-e
    out_digest = sha256_file(args.out)

    # Counts/hashes-only report (AGENTS §2)
    print("backend_af: OK")
    # Truthful drop-branch telemetry (A-4): the kept count stays 0 in drop
    # mode, but the REAL non-system count is printed with a (dropped) note —
    # never masked as a bare 0.
    kept_other = len(donor_other) if args.donor_turns == "after" else 0
    dropped_note = (f"  [{len(donor_other)} dropped]"
                    if args.donor_turns == "drop" and donor_other else "")
    print(f"  donor messages kept (system/other): "
          f"{len(donor_system)}/{kept_other}{dropped_note}")
    print(f"  authored turns in stream           : {len(authored)}")
    print(f"  live-in-context ids                : "
          f"{len(agent['in_context_message_ids'])} "
          f"(window {window}, oversize demoted {oversize})")
    print(f"  live-tail token budget             : "
          f"{budget_tokens} ({budget_basis})")
    print(f"  live-tail tokens (est) / demoted   : "
          f"{live_tail_tokens} / {budget_demoted} for budget")
    print(f"  archival-tier turns → package      : {len(archival_turns)}")
    print(f"  blocks authored / left placeholder : "
          f"{authored_blocks or '—'} / "
          f"{[k for k, v in applied.items() if not v] or '—'}")
    if package_digest:
        print(f"  history package sha256             : {package_digest}")
    print(f"  warm-start .af sha256              : {out_digest}")
    for w in warnings:
        print(f"  WARNING: {w}")
    print("  next: bland E2E — import_file to a disposable hearth-probe-*, "
          "verify present/ordered/roles/back-dated/live-in-context, tear "
          "down to 0/0 (spec §9)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
