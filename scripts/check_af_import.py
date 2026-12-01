#!/usr/bin/env python3
"""W7B — AF import trust check.

Imports one .af file into Letta, swaps the imported copy to a target model,
optionally runs one streaming smoke turn, deletes the imported copy, and
writes a result markdown beside the AF.

Safety:
    - Never prints agent IDs, .env contents, secrets, or message content
    - Streaming-only message path (Letta 0.16.7 non-streaming is unreliable
      once history contains unsigned function calls)
    - Two-step model swap preserves max_reasoning_tokens
    - Deletes the imported copy by default
    - The smoke turn ("Reply exactly IMPORT_OK.") runs BY DEFAULT only when
      the imported copy resolves to a hearth-probe-* name (A-1): against
      anything else it would leave IMPORT_OK as a real lived exchange in the
      agent's history, so a non-probe target needs an explicit --smoke-turn.
      --no-smoke-turn still force-skips everywhere. (The Threshold's
      trust-check/rehearse boxes call wake_turn() directly as a function on
      disposables — argparse defaults do not affect them. wake_turn is
      streaming_smoke_turn plus ONE more attempt for a normal reply that
      merely lacks the marker; this CLI keeps the single attempt.)

Usage:
    .venv/bin/python scripts/check_af_import.py \\
        --af-file <path.af> \\
        --model openai/gpt-4o-2024-11-20
"""

from __future__ import annotations

import argparse
import json
from letta_writes import import_read_timeout, one_shot_client
import sys
import traceback
from datetime import datetime
from pathlib import Path

from letta_client import Letta

sys.path.insert(0, str(Path(__file__).resolve().parent))  # scripts/ for model_swap
# Repo root, appended (never ahead of scripts/), for letta_dispatcher.
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent.parent))
import model_swap  # noqa: E402 — is_adaptive_only swap guard
from letta_dispatcher import generation_client  # noqa: E402 — OCT-01: one attempt per turn POST

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"
MRT_DEFAULT = 1024
SMOKE_PROMPT = "Reply exactly IMPORT_OK."
SMOKE_MARKER = "IMPORT_OK"
# wake_turn's second attempt: firmer wording, the same marker, still bland.
SMOKE_RETRY_PROMPT = "Reply with only the single word IMPORT_OK and nothing else."
# A NORMAL reply that merely lacks the marker — the one outcome wake_turn
# gives a second attempt. Content-free, like every authored reason below.
SMOKE_MARKER_ABSENT = "marker absent from assistant_message"


def log(msg: str) -> None:
    print(msg, flush=True)


def die(msg: str, code: int = 2) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def load_env() -> dict[str, str]:
    if not ENV_FILE.is_file():
        die(f"missing {ENV_FILE}")
    env: dict[str, str] = {}
    for raw in ENV_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def extract_imported_id(imported) -> str | None:
    """Letta 0.16.7 import_file returns an object with .agent_ids list.

    Handles other reasonable shapes defensively without printing the ID.
    """
    ids = getattr(imported, "agent_ids", None)
    if ids:
        return ids[0]
    nested = getattr(imported, "agent", None)
    if nested is not None:
        nid = getattr(nested, "id", None)
        if nid:
            return nid
    return getattr(imported, "id", None) or getattr(imported, "agent_id", None)


def af_copy_name(af_path: Path) -> str | None:
    """The name Letta gives the imported copy ('<agent name>_copy' under
    append_copy_suffix=True), read from the .af. None if it cannot be read."""
    try:
        doc = json.loads(af_path.read_text(encoding="utf-8"))
        name = doc["agents"][0]["name"]
    except Exception:
        return None
    return f"{name}_copy" if isinstance(name, str) and name else None


def copy_ids_named(client, copy_name: str | None) -> set[str] | None:
    """Ids of agents currently carrying the copy name; None if unknowable."""
    if not copy_name:
        return None
    try:
        return {a.id for a in client.agents.list(name=copy_name)
                if getattr(a, "name", None) == copy_name}
    except Exception:
        return None


def remove_unidentified_copy(client, copy_name: str | None,
                             ids_before: set[str] | None) -> int | None:
    """Import answered without an id we can read, so the copy may be live.
    Find it by its copy name and delete what was not there before the import
    (the same name-lookup fallback restore_proof_restore uses). Returns how many
    were deleted — every copy it found — or None when a copy may still be
    live: it could not look, or it found one and the delete did not go
    through (the caller then says so; a failed delete is never "none found")."""
    if not copy_name or ids_before is None:
        return None
    try:
        found = [a for a in client.agents.list(name=copy_name)
                 if getattr(a, "name", None) == copy_name
                 and getattr(a, "id", None) not in ids_before]
    except Exception:
        return None
    removed = 0
    for a in found:
        try:
            client.agents.delete(agent_id=a.id)
            removed += 1
        except Exception:
            pass
    return removed if removed == len(found) else None


def copy_left_text(removed: int | None) -> str:
    """What to tell the Steward about a copy the import may have made, from
    remove_unidentified_copy's answer."""
    if removed is None:
        return ("a copy may still be live in the Letta registry (it could "
                "not be looked up, or it was found and could not be deleted) "
                "— check for an agent ending in '_copy' and remove it")
    if removed:
        return f"{removed} copy found by name and deleted"
    return "no copy was found by name"


def two_step_model_swap(client, agent_id: str, target_model: str) -> str:
    """Two-step MRT-preserving model swap (pattern from run_w7a_matrix.py).

    Returns the post-swap handle string. Raises on API error.
    """
    agent = client.agents.retrieve(agent_id=agent_id)
    before = agent.llm_config
    before_handle = before.handle or before.model
    before_mrt = before.max_reasoning_tokens
    if before_handle == target_model:
        return before_handle
    client.agents.update(agent_id=agent_id, model=target_model)
    fresh = client.agents.retrieve(agent_id=agent_id)
    new_cfg = fresh.llm_config.model_dump()
    desired_mrt = before_mrt or MRT_DEFAULT
    if model_swap.is_adaptive_only(target_model):
        # Adaptive-only OpenRouter Anthropic: keep MRT=0 (never arm a budget).
        new_cfg["max_reasoning_tokens"] = 0
    elif not new_cfg.get("max_reasoning_tokens"):
        new_cfg["max_reasoning_tokens"] = desired_mrt
    client.agents.update(agent_id=agent_id, llm_config=new_cfg)
    after = client.agents.retrieve(agent_id=agent_id).llm_config
    return after.handle or after.model


def list_memory_blocks(client, agent_id: str) -> list[tuple[str, int]]:
    """Returns [(label, char_count), ...] for each attached block."""
    blocks = client.agents.blocks.list(agent_id=agent_id)
    out: list[tuple[str, int]] = []
    for b in blocks:
        label = getattr(b, "label", None) or "(unlabeled)"
        value = getattr(b, "value", None) or ""
        out.append((label, len(value)))
    return out


def list_attached_tools(client, agent_id: str) -> list[str]:
    """Dedup by tool ID per Letta 0.16.7 duplicate-row bug. Returns names."""
    raw = client.agents.tools.list(agent_id=agent_id, limit=1000)
    seen_ids: set[str] = set()
    names: list[str] = []
    for t in raw:
        tid = getattr(t, "id", None)
        if tid and tid in seen_ids:
            continue
        if tid:
            seen_ids.add(tid)
        n = getattr(t, "name", None)
        if n:
            names.append(n)
    return sorted(names)


def message_type_breakdown(client, agent_id: str) -> tuple[int, dict[str, int]]:
    """Returns (total_count, {message_type: count}).

    B5: page on the id-cursor until a short page — a history longer than one
    default page must be read WHOLE or both the total and the breakdown
    undercount (the same after/limit loop _verify_import uses, minus its fastapi
    ceiling; this is a plain CLI helper with no fastapi dependency). Dedupe by id
    defensively (the tools.list duplicate-row precedent); a message shape with no
    .id, or a full page that adds nothing new, degrades to a stop rather than a
    loop."""
    msgs: list = []
    seen_ids: set = set()
    after = None
    _PAGE = 500
    while True:
        # Default order selects the newest page; after its last row is empty.
        kwargs = {"agent_id": agent_id, "limit": _PAGE, "order": "asc"}
        if after is not None:
            kwargs["after"] = after
        # One page per request (the reading _verify_import makes): list() on
        # the installed pager walks every later page inside the SDK, so this
        # loop's own cursor then re-asked for nothing (C01's shape).
        raw = client.agents.messages.list(**kwargs)
        items = getattr(raw, "items", None)
        page = list(items if items is not None
                    and not isinstance(raw, (list, tuple)) else raw)
        before = len(msgs)
        for m in page:
            mid = getattr(m, "id", None)
            if mid is not None and mid in seen_ids:
                continue
            if mid is not None:
                seen_ids.add(mid)
            msgs.append(m)
        if len(page) < _PAGE or len(msgs) == before:
            break
        last_id = getattr(page[-1], "id", None)
        if last_id is None:
            break
        after = last_id
    counts: dict[str, int] = {}
    for m in msgs:
        mt = getattr(m, "message_type", None) or type(m).__name__
        counts[mt] = counts.get(mt, 0) + 1
    return len(msgs), counts


def _abnormal_end(stops: list, error_event: bool) -> str | None:
    """How a stream that raised nothing still did NOT end the way a finished
    reply does, or None when it did: Letta sends a stop reason, and a model
    that simply answered ends on `end_turn`. A failed run can reach the caller
    as events rather than an exception (Letta's error_message; a stop reason
    such as error or cancelled), and a stream can end early with no stop reason
    at all. Only the installed SDK's known vocabulary becomes public text."""
    if error_event:
        return "the run did not end normally (an error event)"
    if not stops:
        return "the run did not end normally (no stop reason)"
    for stop in stops:
        if stop != "end_turn":
            # letta-client 1.10.3 StopReasonType (probed on 2026-10-09).
            public_stops = {
                "error", "llm_api_error", "invalid_llm_response",
                "invalid_tool_call", "max_steps", "max_tokens_exceeded",
                "no_tool_call", "tool_rule", "cancelled",
                "insufficient_credits", "requires_approval",
                "context_window_overflow_in_system_prompt",
            }
            token = stop if isinstance(stop, str) and stop in public_stops else "unknown"
            return f"the run did not end normally (stop reason {token})"
    return None


def streaming_smoke_turn(client, agent_id: str,
                         prompt: str = SMOKE_PROMPT) -> tuple[bool, str]:
    """Send one streaming turn and check assistant_message for IMPORT_OK.

    Returns (passed, brief_reason). Never returns assistant content.

    The marker in any assistant message is a pass. Without it the reason says
    which of three things happened: no assistant message at all; a reply
    whose run did not end normally (_abnormal_end); or SMOKE_MARKER_ABSENT —
    a normal, finished reply that merely did not carry the marker.
    """
    assistant_acc: dict[str, str] = {}
    stops: list = []
    error_event = False
    unsupported_content = False
    try:
        # OCT-01: exactly one HTTP attempt for the smoke turn's POST.
        with generation_client(client).agents.messages.create(
            agent_id=agent_id,
            messages=[{"role": "user", "content": prompt}],
            streaming=True,
            stream_tokens=True,
        ) as stream:
            for event in stream:
                mt = getattr(event, "message_type", None) or type(event).__name__
                if mt == "stop_reason":
                    stops.append(getattr(event, "stop_reason", None))
                    continue
                if mt == "error_message":
                    error_event = True
                    continue
                if mt != "assistant_message":
                    continue
                raw = getattr(event, "content", "")
                if raw is None or (isinstance(raw, list) and not raw):
                    text = ""
                elif isinstance(raw, str):
                    text = raw
                else:
                    unsupported_content = True
                    continue
                mid = (getattr(event, "id", None)
                       or getattr(event, "message_id", None)
                       or "_default")
                prev = assistant_acc.get(mid, "")
                if text and prev and text.startswith(prev) and len(text) > len(prev):
                    assistant_acc[mid] = text
                else:
                    assistant_acc[mid] = prev + text
    except Exception as e:
        return (False, f"stream error: {type(e).__name__}: {e}")
    if unsupported_content:
        return (False, "unsupported assistant content")
    for text in assistant_acc.values():
        if SMOKE_MARKER in text:
            return (True, "marker present in assistant_message")
    if not assistant_acc:
        return (False, "no assistant_message events received")
    if not any(text.strip() for text in assistant_acc.values()):
        return (False, "no assistant text received")
    abnormal = _abnormal_end(stops, error_event)
    if abnormal:
        return (False, abnormal)
    return (False, SMOKE_MARKER_ABSENT)


def wake_turn(client, agent_id: str) -> tuple[bool, str, int]:
    """The Threshold's wake turn (trust-check and rehearse): the smoke turn,
    with ONE more attempt when the first reply was a normal, finished one that
    merely did not carry the marker.

    The wake turn exists to prove the imported agent can take a turn and
    answer — not to grade the donor model's obedience. A small local model
    primed by the imported history sometimes answers in that history's own
    pattern instead of echoing the marker; that stopped the one-card move-in
    cold three times on record (2026-07-16, 2026-07-19, 2026-10-09) while the
    identical request passed straight after. So that ONE outcome is asked
    again, once, with a firmer prompt. Everything else is final on the first
    attempt and never retried: a stream error, no assistant message, a run
    that did not end normally — those are real. Two marker-less replies fail.

    Each attempt is exactly one HTTP request (OCT-01, in streaming_smoke_turn).
    A second attempt adds one more turn to the caller's THROWAWAY import, which
    the caller deletes either way.

    Returns (passed, brief_reason, attempts) — the reason is the last
    attempt's; never assistant content.
    """
    passed, reason = streaming_smoke_turn(client, agent_id)
    if passed or reason != SMOKE_MARKER_ABSENT:
        return (passed, reason, 1)
    passed, reason = streaming_smoke_turn(client, agent_id, SMOKE_RETRY_PROMPT)
    return (passed, reason, 2)


def verify_deletion(client, agent_id: str) -> bool:
    """True iff agent_id is absent from the full agent list.

    This proves ONLY that the agent is gone — not block/tool residue.
    scripts/residue_report.py is the authoritative zero-residue proof (agents,
    groups, blocks, tools, scaffolds, locks); this is the fast in-band
    agent-absence check callers run right after a delete."""
    for a in client.agents.list(limit=1000):
        if getattr(a, "id", None) == agent_id:
            return False
    return True


def write_result_markdown(
    af_path: Path,
    *,
    imported_name: str,
    final_model: str,
    blocks: list[tuple[str, int]],
    tools: list[str],
    msg_total: int,
    msg_counts: dict[str, int],
    smoke_ran: bool,
    smoke_passed: bool,
    smoke_reason: str,
    deletion_attempted: bool,
    deletion_verified: bool,
    smoke_skip_reason: str = "`--no-smoke-turn`",
    delete_call_ok: bool = True,
) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = af_path.parent / f"{af_path.stem}_import_check_{timestamp}.md"
    lines: list[str] = []
    lines.append("# W7B — AF Import Trust Check")
    lines.append("")
    lines.append(f"**Date:** `{datetime.now().isoformat(timespec='seconds')}`  ")
    lines.append(f"**AF file:** `{af_path.name}`  ")
    lines.append(f"**Generated by:** `scripts/check_af_import.py`")
    lines.append("")
    lines.append("## Structural report")
    lines.append("")
    lines.append(f"- **Imported agent name:** `{imported_name}`")
    lines.append(f"- **Model handle (post-swap):** `{final_model}`")
    lines.append("")
    lines.append("### Memory blocks")
    lines.append("")
    if blocks:
        lines.append("| label | chars |")
        lines.append("|---|---|")
        for label, n in blocks:
            lines.append(f"| `{label}` | {n} |")
    else:
        lines.append("(none)")
    lines.append("")
    lines.append("### Attached tools")
    lines.append("")
    lines.append(f"**Count:** {len(tools)}")
    lines.append("")
    if tools:
        for name in tools:
            lines.append(f"- `{name}`")
    else:
        lines.append("(none)")
    lines.append("")
    lines.append("### Messages")
    lines.append("")
    lines.append(f"**Total:** {msg_total}")
    lines.append("")
    if msg_counts:
        breakdown = ", ".join(
            f"{k}: {v}" for k, v in sorted(msg_counts.items())
        )
        lines.append(f"**Breakdown:** {breakdown}")
    else:
        lines.append("**Breakdown:** (none)")
    lines.append("")
    lines.append("## Smoke turn")
    lines.append("")
    if not smoke_ran:
        lines.append(f"Skipped ({smoke_skip_reason}).")
    else:
        lines.append(f"**Result:** {'PASS' if smoke_passed else 'FAIL'}  ")
        lines.append(f"**Reason:** {smoke_reason}")
    lines.append("")
    lines.append("## Deletion")
    lines.append("")
    if not deletion_attempted:
        lines.append("Skipped (`--keep-imported`).")
    else:
        if not delete_call_ok:
            lines.append("- Imported copy deleted: NO — the delete call failed; "
                         "the imported copy may still exist")
        elif deletion_verified:
            lines.append("- Imported copy deleted: yes")
        else:
            lines.append("- Imported copy deleted: not confirmed — the delete "
                         "call went through but the copy could not be confirmed "
                         "gone")
        if deletion_verified:
            lines.append("- Verification: imported ID absent from agent list")
        else:
            lines.append("- WARNING: imported ID still present in agent list "
                         "(or could not be checked)")
    lines.append("")
    out_path.write_text("\n".join(lines) + "\n")
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="W7B AF import trust check"
    )
    parser.add_argument("--af-file", required=True, help="path to .af file")
    parser.add_argument(
        "--model",
        default="openai/gpt-4o-2024-11-20",
        help="target model handle for post-import swap",
    )
    parser.add_argument(
        "--no-smoke-turn",
        action="store_true",
        help="skip the streaming smoke turn (force-skip; wins over "
             "--smoke-turn)",
    )
    parser.add_argument(
        "--smoke-turn",
        action="store_true",
        help="run the streaming smoke turn even when the imported copy is "
             "NOT a hearth-probe-* agent. Default: the turn runs only for "
             "probe-named imports — it leaves 'IMPORT_OK' as a real turn in "
             "the agent's history, which must never be a real being's first "
             "lived exchange",
    )
    parser.add_argument(
        "--keep-imported",
        action="store_true",
        help="skip deletion of the imported copy (default: delete)",
    )
    args = parser.parse_args()

    af_path = Path(args.af_file)
    if not af_path.is_file():
        die(f"AF file not found: {af_path}")

    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")

    client = Letta(base_url=base_url, api_key=password)

    overall_ok = True
    imported_id: str | None = None
    imported_name = "(unknown)"
    final_model = "(unknown)"
    blocks: list[tuple[str, int]] = []
    tools: list[str] = []
    msg_total = 0
    msg_counts: dict[str, int] = {}
    smoke_passed = False
    smoke_reason = "(not run)"
    deletion_verified = False
    delete_call_ok = True

    # --- import ---
    copy_name = af_copy_name(af_path)
    ids_before = copy_ids_named(client, copy_name)
    try:
        with open(af_path, "rb") as f:
            imported = one_shot_client(client).agents.import_file(
                file=f, append_copy_suffix=True,
                timeout=import_read_timeout(),
            )
    except Exception as e:
        # A lost answer (a timeout, an unreadable reply) can come after the
        # server has already made the copy — look for it by name here too.
        removed = remove_unidentified_copy(client, copy_name, ids_before)
        die(f"import_file failed: {type(e).__name__}: {e}; "
            + copy_left_text(removed), code=1)

    imported_id = extract_imported_id(imported)
    if not imported_id:
        # The import answered, so a copy may be live. Remove it by name (as
        # restore_proof_restore does) before stopping — never leave a full
        # copy of a resident in the shared registry.
        removed = remove_unidentified_copy(client, copy_name, ids_before)
        die("could not extract imported agent ID from import_file response; "
            + copy_left_text(removed), code=1)

    try:
        agent = client.agents.retrieve(agent_id=imported_id)
        imported_name = getattr(agent, "name", "(unknown)")
    except Exception as e:
        log(f"WARNING: could not retrieve imported agent name: "
            f"{type(e).__name__}: {e}")
        overall_ok = False

    log(f"imported agent name: {imported_name}")

    # --- model swap ---
    try:
        final_model = two_step_model_swap(client, imported_id, args.model)
        log(f"model swapped to: {final_model}")
    except Exception as e:
        log(f"model swap failed: {type(e).__name__}: {e}")
        try:
            handles: list[str] = []
            for m in client.models.list():
                h = getattr(m, "handle", None) or getattr(m, "model", None)
                if h:
                    handles.append(h)
            log("available model handles:")
            for h in handles:
                log(f"  {h}")
        except Exception as le:
            log(f"could not list models: {type(le).__name__}: {le}")
        # cleanup before exit
        try:
            client.agents.delete(agent_id=imported_id)
            log("imported copy deleted: yes")
        except Exception as de:
            log(f"WARNING: failed to delete imported copy: "
                f"{type(de).__name__}: {de}")
        return 1

    # --- structural report ---
    try:
        blocks = list_memory_blocks(client, imported_id)
    except Exception as e:
        log(f"WARNING: blocks listing failed: {type(e).__name__}: {e}")
        overall_ok = False

    try:
        tools = list_attached_tools(client, imported_id)
    except Exception as e:
        log(f"WARNING: tools listing failed: {type(e).__name__}: {e}")
        overall_ok = False

    try:
        msg_total, msg_counts = message_type_breakdown(client, imported_id)
    except Exception as e:
        log(f"WARNING: messages listing failed: {type(e).__name__}: {e}")
        overall_ok = False

    log("")
    log("=== structural report ===")
    log(f"imported agent name:    {imported_name}")
    log(f"model handle:           {final_model}")
    log("memory blocks:")
    if blocks:
        for label, n in blocks:
            log(f"  {label}: {n} chars")
    else:
        log("  (none)")
    log(f"attached tool count:    {len(tools)}")
    if tools:
        log("tool names:")
        for name in tools:
            log(f"  {name}")
    log(f"message count:          {msg_total}")
    if msg_counts:
        breakdown = ", ".join(
            f"{k}: {v}" for k, v in sorted(msg_counts.items())
        )
        log(f"message type breakdown: {breakdown}")
    else:
        log("message type breakdown: (none)")
    log("")

    # --- smoke turn ---
    # A-1: the smoke turn writes "IMPORT_OK" into the imported copy's history.
    # Default: run it ONLY when the copy resolved to a hearth-probe-* name;
    # an unknown/unretrievable name counts as non-probe (safe default = skip).
    # --smoke-turn overrides for a deliberate run; --no-smoke-turn force-skips.
    is_probe_target = imported_name.startswith("hearth-probe-")
    run_smoke = (not args.no_smoke_turn
                 and (args.smoke_turn or is_probe_target))
    smoke_skip_reason = "`--no-smoke-turn`"
    if args.no_smoke_turn:
        log("smoke turn: skipped (--no-smoke-turn)")
    elif not run_smoke:
        smoke_skip_reason = ("imported copy is not a `hearth-probe-*` agent; "
                             "pass `--smoke-turn` to run it deliberately")
        log("smoke turn: skipped — imported copy is not a hearth-probe-* "
            "agent; the turn would leave 'IMPORT_OK' as a real turn in its "
            "history. Pass --smoke-turn to run it deliberately.")
    else:
        smoke_passed, smoke_reason = streaming_smoke_turn(
            client, imported_id
        )
        if smoke_passed:
            log("smoke turn: PASS")
        else:
            log(f"smoke turn: FAIL — {smoke_reason}")
            overall_ok = False

    # --- deletion ---
    deletion_attempted = not args.keep_imported
    if args.keep_imported:
        log("deletion: skipped (--keep-imported)")
    else:
        try:
            client.agents.delete(agent_id=imported_id)
            log("imported copy deleted: yes")
        except Exception as e:
            delete_call_ok = False
            log(f"WARNING: agents.delete failed: {type(e).__name__}: {e}")
            overall_ok = False
        try:
            deletion_verified = verify_deletion(client, imported_id)
        except Exception as e:
            log(f"WARNING: post-delete verification failed: "
                f"{type(e).__name__}: {e}")
            overall_ok = False
        if deletion_verified:
            log("verification: imported ID absent from agent list")
        else:
            log("WARNING: imported ID still present in agent list")
            overall_ok = False

    # --- result markdown ---
    try:
        out_path = write_result_markdown(
            af_path,
            imported_name=imported_name,
            final_model=final_model,
            blocks=blocks,
            tools=tools,
            msg_total=msg_total,
            msg_counts=msg_counts,
            smoke_ran=run_smoke,
            smoke_passed=smoke_passed,
            smoke_reason=smoke_reason,
            deletion_attempted=deletion_attempted,
            deletion_verified=deletion_verified,
            smoke_skip_reason=smoke_skip_reason,
            delete_call_ok=delete_call_ok,
        )
        log(f"result written to: {out_path}")
    except Exception as e:
        log(f"WARNING: result markdown write failed: "
            f"{type(e).__name__}: {e}")
        overall_ok = False

    return 0 if overall_ok else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(f"FATAL: {type(e).__name__}: {e}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)
