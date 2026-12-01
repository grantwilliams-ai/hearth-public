#!/usr/bin/env python3
"""run_session.py — Lightweight autonomous session runner for the Hearth.

Drives one bounded autonomous session against a Hearth being: a preflight,
an opening turn, N-1 middle turns, a reserved handoff turn, and session
artifacts. Supports multi-segment schedules (per-segment model + turn count,
optional role/label/instructions), with the two-step MRT-preserving model
swap performed at each segment boundary. Streaming is mandatory.

Session-start contract — stop_requested is cleared at start:
  The runner clears `stop_requested` at the start of every session by writing
  a fresh session_control.json. A stale `stop_requested: true` left by a
  previous session — or by a crashed/killed run that never cleared it — is
  overwritten intentionally. This is by design: an intentional session start
  is an explicit decision to begin, and it resets the stop signal.
  The one Stop a start must never wipe is one meant for something else that
  is running: while the being's autonomous day is running (its durable claim,
  day_run_pid, names a live day runner) a Session refuses to start, with the
  check and the reset under ONE session_control lock (O3-09).

Hard gates (refuses to run if any fail):
  - <being>.yaml must exist at /mnt/vault/beings/
  - capabilities.autonomous_sessions must be true
  - status must not be 'archived'

Watchpoint — Gemini thought_signature / history replay:
  On Letta 0.16.7 with a Gemini thinking model, a multi-step run that
  accumulates tool calls can 400 mid-run on a missing `thought_signature`
  when the conversation is replayed. The turn loop catches per-turn
  exceptions, records which turn failed, sets ended_by="error", and still
  runs the handoff turn and writes artifacts.

Two-step MRT-preserving model swap:
  On Letta 0.16.7 a naked `agents.update(model=...)` zeroes
  max_reasoning_tokens, so step 2 retrieves the fresh llm_config and restores
  MRT. Same pattern as server.py's /api/agent/model. Applied both at session
  start (initial segment's model) and at every mid-session segment boundary.

Post-swap settings and the post-Session contract (P2-O2):
  Every FULL swap is followed, under the same "session" lease, by the shared
  post-swap step every swapping surface runs (model_swap.apply_post_swap_settings):
  the window rule for the body (API: the generous clamp; llama.cpp: served
  window minus 12,288; other locals: reduce-only toward 32,768), a llama.cpp
  body's card temperature, the overlay's output cap, and runtime.model recorded
  in the being's manifest. A same-handle "swap" changes nothing — unless a
  swap onto that handle was cut short: the manifest's runtime.model_pending
  marker goes in before a swap's first write and is cleared only once every
  post-swap part settled, so a same-handle call that finds it finishes the
  settlement (fix round 1). A Session never swaps back: it leaves the being on
  its LAST segment's model, with that model's settings, and the manifest says
  so.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# Repo root, appended (never ahead of scripts/), for letta_dispatcher.
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent.parent))
from letta_writes import one_shot_client  # noqa: E402
import being_config  # noqa: E402
import orchestra_common as oc  # noqa: E402 — cross-process per-being turn lease
import model_swap  # noqa: E402 — is_adaptive_only swap guard
import file_lock  # noqa: E402 — session_control RMW lock (BUG-14)
import turn_lease  # noqa: E402 — the turn store's path (OCT-02 receipts)
import turn_store  # noqa: E402 — OCT-02: the durable dispatch receipt
from letta_dispatcher import generation_client  # noqa: E402 — OCT-01: one attempt per turn POST
from letta_dispatcher import letta_never_reached, letta_refused  # noqa: E402 — OCT-01 / H1 proofs, read by the receipt
import error_surface  # noqa: E402 — OCT-04: the worker's entry-point boundary
import sleeptime_manager  # noqa: E402 — item 2a: the worker's fence after the first anchor

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env.letta"
# OCT-04: what the entry boundary names if the worker fails (never an id).
_ENTRY = {"stage": "session_startup", "being": None}
BEINGS_ROOT = Path("/mnt/vault/beings")
HANDOFF_TEMPLATE_PATH = REPO_ROOT / "docs" / "handoff_note_template.md"

TEMPORAL_ANCHOR_DESCRIPTION = (
    "This block is runner-owned context updated at the start of each "
    "autonomous session. Do not edit it — its contents are written by the "
    "system, not by you. It tells you when this session started, how long it "
    "has been since your last session, and the parameters of this run. "
    "Re-read it at the start of the session to orient yourself in time."
)

# The handoff prompt is the flattened, runner-rendered form of
# docs/handoff_note_template.md (read as a precondition before D3).
HANDOFF_PROMPT_TEMPLATE = """This is the final reserved turn of your autonomous session. The session runner is stepping back now.

Please complete the handoff note below. Fill in each section honestly — the next session will read this to orient itself.

---
session_id: {session_id}
model: {model}
turns_used: {turns_used} / {budget}
ended_by: {ended_by}  (one of: resident, steward, turn_budget, lease_busy, error)
stop_requested: {stop_requested}

## Current Focus
[your words]

## Open Loops
[your words]

## Memory Updates Made
[your words]

## Suggested Next Retrievals
[your words]

## Lattice Notes (optional)
[your words]
---"""


def log(msg: str) -> None:
    print(msg, flush=True)


def die(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def load_env() -> dict[str, str]:
    """Read .env.letta into a dict. Same parsing as the registration scripts."""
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


def make_client():
    """Construct the Letta client. No API call is made by construction."""
    from letta_client import Letta

    env = load_env()
    base_url = env.get("LETTA_BASE_URL", "http://127.0.0.1:8283")
    password = env.get("LETTA_SERVER_PASSWORD")
    if not password:
        die("LETTA_SERVER_PASSWORD missing from .env.letta")
    return Letta(base_url=base_url, api_key=password)


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt: datetime.datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def session_control_path(being: str) -> Path:
    return BEINGS_ROOT / being / "Memory" / "session_control.json"


def human_elapsed(then_iso: str | None, now_dt: datetime.datetime) -> str:
    """Human-readable gap between a previous timestamp and now."""
    if not then_iso:
        return "first session"
    try:
        then = datetime.datetime.fromisoformat(then_iso.replace("Z", "+00:00"))
    except ValueError:
        return "unknown (could not parse previous timestamp)"
    if then.tzinfo is None:
        then = then.replace(tzinfo=datetime.timezone.utc)
    secs = int((now_dt - then).total_seconds())
    if secs < 0:
        return "unknown (previous timestamp is in the future)"
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if mins:
        parts.append(f"{mins} minute{'s' if mins != 1 else ''}")
    return " ".join(parts) if parts else "less than a minute"


def atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically: tempfile + os.replace, then chmod 0o664.

    The Letta container runs as root and tempfile.mkstemp creates files 0o600,
    so the chmod is needed for the Steward to read the file from the host. The
    chmod is wrapped non-fatally per the P3.4 carry-forward pattern.
    """
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}_tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())   # BUG-49: durable on disk BEFORE the rename
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o664)
    except OSError as e:
        log(f"  note: chmod 0o664 failed (non-fatal): {error_surface.brief(e)}")


def atomic_write_json(path: Path, payload: dict) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2))


# ── One driver per being: no Session while its autonomous day runs (O3-09) ──
# A day frees the turn lease between turns and while it waits, so "the lease
# is free" does not mean "no day". The Conductor already refuses a day while a
# Session is live; this is the other direction. The day's durable claim is
# day_run_pid in the being's session_control.json (conductor._spawn_day).
# A turn in flight ends in a minute or two. A Session does not end on the
# first sight of one: look again a few times across that wait, then end.
# A live day or Session on a different local body ends the Session at once.
_TURN_HOLD_TRIES = 4
_TURN_HOLD_GAP_S = 30.0


def _model_on_record(being: str):
    """The model the Hearth last recorded this being on, or None. Manifest
    runtime.model, else the session record. Never raises. Call before this
    Session overwrites the session record."""
    try:
        import conductor
        model = conductor._recorded_model(being)
    except Exception:  # noqa: BLE001
        return None
    return model if isinstance(model, str) and model else None


def _conflict_for(being: str, model: str):
    """The Conductor's conflict dict for bringing `model` up, or None.
    Never raises."""
    try:
        import conductor
        return conductor._local_model_conflict(being, {"model": model})
    except Exception:  # noqa: BLE001
        return None


def _hold_sentence(conflict):
    if not isinstance(conflict, dict):
        return None
    try:
        import conductor
        words = conductor.local_hold_words(conflict)
    except Exception:  # noqa: BLE001
        return None
    return words if isinstance(words, str) and words else None


def local_model_hold(being: str, model: str):
    """Why this model must not be brought up now, or None.

    A turn in flight is transient: looked at again a few times over about
    a minute or two, and only then a reason to end. A live day or Session
    on a different local body is a reason at once. The same local body and
    an API model are never a hold. Never raises; a look that fails holds
    nothing.

    The caller does not call this when the model is the one already up —
    nothing is being brought up, so there is nothing to hold against."""
    conflict = _conflict_for(being, model)
    if not isinstance(conflict, dict):
        return None
    if conflict.get("how") == "turn":
        log("  a turn is in flight on another local model — looking again "
            "before this Session ends")
        tries = 1
        try:
            budget = oc.LEASE_WAIT_TIMEOUT_S
        except Exception:  # noqa: BLE001
            budget = 90.0
        deadline = time.monotonic() + budget
        while tries < _TURN_HOLD_TRIES and time.monotonic() < deadline:
            gap = deadline - time.monotonic()
            if gap <= 0:
                break
            time.sleep(min(_TURN_HOLD_GAP_S, gap))
            tries += 1
            conflict = _conflict_for(being, model)
            if not isinstance(conflict, dict):
                return None
            if conflict.get("how") != "turn":
                break
        if not isinstance(conflict, dict):
            return None
    return _hold_sentence(conflict)


def day_running_words(being: str) -> str:
    # Kimi L9: true in both states. A day that has been stopped keeps its
    # claim through its one closing turn, and "stop the day first" is advice
    # the Steward has then already followed.
    return (f"{being}'s autonomous day is running. A Session cannot start "
            "until the day has ended. Stop the day from the Orchestra, or "
            "wait for it to end — a day that has been stopped still has its "
            "closing turn to finish.")


# The rule itself lives in orchestra_common (one definition, shared with the
# Conductor — Kimi N3); the seam for hermetic tests is oc._PROC_ROOT.
day_claim_live = oc.day_claim_live


control_unreadable = oc.control_unreadable   # one definition (the day spawn reads it too)


def control_unreadable_words(being: str) -> str:
    return (f"{being}'s session record (session_control.json in its Memory "
            "folder) cannot be read, so the Hearth cannot tell whether its "
            "autonomous day is running. No Session was started. If the "
            f"Orchestra shows no day running for {being}, the file is "
            "damaged: move it out of the folder, then start the Session "
            "again.")


def day_running_for(being: str) -> bool:
    """day_claim_live on the being's session_control as it is on disk now
    (an unlocked look; the start itself re-checks under the lock)."""
    scp = session_control_path(being)
    try:
        data = json.loads(scp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return day_claim_live(data, being)


def read_stop_requested(scp: Path) -> bool:
    """Return the current stop_requested flag from session_control.json."""
    if not scp.is_file():
        return False
    try:
        return bool(json.loads(scp.read_text(encoding="utf-8")).get("stop_requested"))
    except (json.JSONDecodeError, OSError):
        return False


def ended_by_for_stop(scp: Path) -> str:
    """Who asked for this stop, as an ended_by label.

    The Sessions page stores stop_requested_by "steward". The resident's own
    stop stores the being's name. A missing field, an unreadable file, or any
    other value stays "resident" — an old record, and a stop the resident
    asked for, still end the way they always did."""
    try:
        who = json.loads(scp.read_text(encoding="utf-8")).get("stop_requested_by")
    except (json.JSONDecodeError, OSError, AttributeError):
        return "resident"
    if isinstance(who, str) and who.strip().lower() == "steward":
        return "steward"
    return "resident"


def render_temporal_anchor(
    started_at: str, session_id: str, last_ended: str | None,
    elapsed: str, turns: int, model: str,
) -> str:
    return "\n".join([
        f"Session started: {started_at}",
        f"Session ID: {session_id}",
        f"Last session ended: {last_ended or 'no previous session'}",
        f"Elapsed since last session: {elapsed}",
        f"Turn budget: {turns} turns (plus 1 reserved for handoff)",
        "Session type: autonomous session",
        f"Model: {model}",
    ])


# ── Schedule helpers ──────────────────────────────────────────────────────

def validate_schedule(raw_json: str) -> list[dict]:
    """Parse and validate a --schedule JSON string.

    Returns the list of segments. Each segment must have `model` (non-empty
    str) and `turns` (positive int). Optional fields preserved but not
    validated: role, label, instructions, tool_policy, budget.
    """
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as e:
        die(f"--schedule is not valid JSON (line {e.lineno}, column {e.colno})")
    return validate_segments(data)


def validate_segments(data) -> list[dict]:
    """The checks of validate_schedule on an already-parsed schedule. Its
    refusals name a position and a rule, never a segment's contents."""
    if not isinstance(data, list) or not data:
        die("--schedule must be a non-empty JSON list")
    for i, seg in enumerate(data):
        if not isinstance(seg, dict):
            die(f"--schedule[{i}] must be an object")
        model = seg.get("model")
        turns = seg.get("turns")
        if not isinstance(model, str) or not model.strip():
            die(f"--schedule[{i}].model must be a non-empty string")
        if not isinstance(turns, int) or turns < 1:
            die(f"--schedule[{i}].turns must be a positive integer")
    return data


# ── The launch details, off the command line (O3-08) ──────────────────────
# A segment's instructions, label and role are the Steward's private words to
# the being. /api/session/start used to pass the whole schedule as --schedule,
# so they sat in the process list (and any diagnostic capture) for the whole
# Session — the same class as the opening prompt (BUG-57) and the autonomous
# day's plan (R06). With --launch-stdin the schedule and the opening prompt
# arrive together on stdin as one JSON object, read once, bounded, before
# anything else; the command line keeps only routing (--being, --session-id).
# A refusal here is fixed words: it never echoes what arrived, and never
# falls back to the command line.
LAUNCH_STDIN_MAX_BYTES = 1048576
LAUNCH_MISSING = ("the Session's schedule and opening prompt did not arrive. "
                  "This Session will not start.")
LAUNCH_UNREADABLE = ("the Session's schedule and opening prompt could not be "
                     "read. This Session will not start.")
LAUNCH_OVERSIZED = ("the Session's schedule and opening prompt were too "
                    "large. This Session will not start.")


def encode_launch(schedule: list[dict], prompt: str) -> bytes:
    """What a launcher writes to the runner's stdin for --launch-stdin."""
    return json.dumps({"v": 1, "schedule": schedule, "prompt": prompt},
                      ensure_ascii=False).encode("utf-8")


def read_launch_stdin(stream=None) -> tuple[list[dict], str]:
    """(schedule, opening prompt) from stdin (--launch-stdin). One bounded
    read. Dies with fixed words on a missing, oversized or unreadable
    payload; a schedule that fails validation dies with validate_segments'
    position-and-rule words."""
    buf = stream if stream is not None else sys.stdin.buffer
    raw = buf.read(LAUNCH_STDIN_MAX_BYTES + 1)
    if not raw:
        die(LAUNCH_MISSING)
    if len(raw) > LAUNCH_STDIN_MAX_BYTES:
        die(LAUNCH_OVERSIZED)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        die(LAUNCH_UNREADABLE)
    if not isinstance(doc, dict) or doc.get("v") != 1 \
            or not isinstance(doc.get("prompt"), str):
        die(LAUNCH_UNREADABLE)
    return validate_segments(doc.get("schedule")), doc["prompt"]


def schedule_total_turns(schedule: list[dict]) -> int:
    return sum(int(s["turns"]) for s in schedule)


def turn_to_segment(turn_num: int, schedule: list[dict]) -> tuple[int, bool]:
    """Map a 1-indexed turn number to (segment_index, is_first_turn_of_segment).

    Returns (-1, False) if turn_num is past the total schedule budget.
    """
    cum = 0
    for i, seg in enumerate(schedule):
        prev = cum
        cum += int(seg["turns"])
        if turn_num <= cum:
            return i, (turn_num == prev + 1)
    return -1, False


def inject_segment_instructions(
    base_text: str, segment: dict,
) -> tuple[str, str | None]:
    """If the segment has 'instructions', append them as a brief parenthetical
    note to the base prompt. Returns (final_text, injected_text_or_None).
    The injection is to the user message text only — Core Memory is NOT
    modified.
    """
    instr = segment.get("instructions")
    if not instr or not isinstance(instr, str):
        return base_text, None
    label = segment.get("label") or ""
    header = f'Segment "{label}"' if label else "Segment instruction"
    return base_text + f"\n\n({header}: {instr})", instr


def two_step_model_swap(
    client, agent_id: str, target_model: str, dry_run: bool,
    being: str | None = None,
) -> bool | str | None:
    """Two-step MRT-preserving model swap.

    On Letta 0.16.7, a naked agents.update(model=...) zeroes
    max_reasoning_tokens; a single update passing llm_config= silently honors
    the dict's embedded handle and no-ops the swap. The working pattern is two
    separate updates: a naked model swap, then a second update restoring MRT
    from the freshly retrieved llm_config. Same as server.py /api/agent/model.

    A FULL swap is then followed by the shared post-swap step (P2-O2,
    _post_swap_settings): the window, the card temperature, the output cap,
    and — when `being` is given — runtime.model recorded in its manifest.
    With `being`, the manifest's runtime.model_pending marker goes in BEFORE
    the first swap write (fix round 1, Codex on J3 finding 2; a marker that
    cannot be written raises before anything changed), and the post-swap step
    clears it once every part settled.

    Already on target_model: a no-op (after the BUG-21 repair, if needed) —
    unless, with `being`, the manifest says a swap onto target_model was cut
    short; then the post-swap step runs now and finishes the settlement.

    Returns False when the settlement is still owed after this call (a
    post-swap part failed, its window could not be decided, or the reasoning
    budget this swap restored did not read back — integration review I7: this
    copy hands its own verification to the shared step), True when it
    ran and completed, None when no post-swap step ran (a dry run, or a
    healthy same-handle no-op), and SETTLEMENT_UNKNOWN when a same-handle call
    could not read the manifest (so whether anything is owed is unknown).
    """
    if dry_run:
        log(f"  [dry-run] would two-step swap to model={target_model!r}, then "
            "apply the shared post-swap settings")
        return None
    agent = client.agents.retrieve(agent_id=agent_id)
    before = agent.llm_config
    before_handle = before.handle or before.model
    before_mrt = before.max_reasoning_tokens
    before_ptc = getattr(before, "parallel_tool_calls", None)
    desired_mrt = (0 if model_swap.is_adaptive_only(target_model)
                   else before_mrt or 1024)
    before_reasoner = before.enable_reasoner
    log(f"  before: model={before_handle}  "
        f"max_reasoning_tokens={before_mrt}  enable_reasoner={before_reasoner}")
    if before_handle == target_model:
        # Fix round 1: handle equality proves only that a swap's FIRST write
        # landed. The manifest (read here, inside the caller's "session"
        # lease) says whether a swap onto this handle was cut short. If it
        # cannot be read, that is UNKNOWN (fix round 2) — never "nothing owed".
        manifest, manifest_ok = (_manifest_in_lease(being) if being
                                 else ({}, True))
        owed = (manifest_ok
                and model_swap.pending_settlement(manifest) == target_model)
        if being and owed:
            desired_mrt = model_swap.prepare_settlement(
                being, target_model, desired_mrt)
            if model_swap.is_adaptive_only(target_model):
                desired_mrt = 0   # never write an armed budget onto these
        # BUG-21: a prior swap that failed after step 1 (the naked swap zeroes
        # MRT) and before step 2 leaves us ON target with MRT=0. Converge it:
        # when MRT is not where the handle needs it (the prior budget, or ZERO
        # for an adaptive-only handle — R03), write it now instead of a no-op
        # return (mirrors model_swap.py). HR-008
        # rider (mirrors model_swap.py): a stale max_tokens vs the overlay's
        # corrected max output converges here too, whatever MRT looks like.
        needs_mrt_restore = model_swap.reasoning_needs_write(
            target_model, before_mrt, desired_mrt)
        _mo = model_swap.corrected_max_output(target_model)
        needs_max_tokens = (_mo is not None
                            and getattr(before, "max_tokens", None) != _mo)
        mrt_now = before_mrt
        if needs_mrt_restore or needs_max_tokens:
            if being and not owed:
                desired_mrt = model_swap.prepare_settlement(
                    being, target_model, desired_mrt)
                if model_swap.is_adaptive_only(target_model):
                    desired_mrt = 0   # never write an armed budget onto these
                owed = True  # this repair must finish the marker it just wrote
            fresh = client.agents.retrieve(agent_id=agent_id)
            new_cfg = fresh.llm_config.model_dump()
            if needs_mrt_restore:
                new_cfg["max_reasoning_tokens"] = desired_mrt
            if needs_max_tokens:
                new_cfg["max_tokens"] = _mo
            client.agents.update(agent_id=agent_id, llm_config=new_cfg)
            after = client.agents.retrieve(agent_id=agent_id).llm_config
            mrt_now = after.max_reasoning_tokens
            log(f"  already on {target_model} but not at desired state — "
                f"converged (max_reasoning_tokens={after.max_reasoning_tokens}"
                f"{f', max_tokens={_mo}' if needs_max_tokens else ''})")
        if owed:
            log(f"  a swap onto {target_model} was cut short (runtime."
                "model_pending) — finishing its settlement now")
            # Integration review I7: this copy's own reading of the reasoning
            # budget goes to the shared step (mirrors model_swap's result).
            return _post_swap_settings(
                client, agent_id, target_model, being, manifest=manifest,
                swap={"before": before_handle, "after": before_handle,
                      "expected_mrt": desired_mrt,
                      "mrt_preserved": model_swap.reasoning_at_desired_state(
                          target_model, mrt_now, desired_mrt)})
        if not manifest_ok:
            log("  the manifest could not be read, so whether a cut-short swap "
                f"onto {target_model} still needs settling is unknown — nothing "
                "settled now; the Session's failure marker is left as it was")
            return SETTLEMENT_UNKNOWN
        if not (needs_mrt_restore or needs_max_tokens):
            log("  requested model matches current model — no swap needed")
        return None
    # The settlement-owed marker, BEFORE the first swap write (fix round 1). If
    # it cannot be written this raises with nothing changed — the caller's
    # model_swap_failed marker and error path take it from there.
    if being:
        desired_mrt = model_swap.prepare_settlement(
            being, target_model, desired_mrt)
        log("  settlement marker set (runtime.model_pending) — cleared once "
            "the post-swap settings settle")
    # Step 1: naked model swap (zeroes MRT on Letta 0.16.7).
    client.agents.update(agent_id=agent_id, model=target_model)
    # Step 2: retrieve fresh config, restore MRT if it was zeroed.
    fresh = client.agents.retrieve(agent_id=agent_id)
    if model_swap._handle_of(fresh.llm_config) != target_model:
        # The naked swap did not take; never write the target's settings onto
        # the old model. The shared step retains the marker and reports it.
        return _post_swap_settings(
            client, agent_id, target_model, being,
            swap={"before": before_handle,
                  "after": model_swap._handle_of(fresh.llm_config),
                  "mrt_preserved": False})
    new_cfg = fresh.llm_config.model_dump()
    # Treat 0 as missing. Restore prior nonzero MRT if present; otherwise
    # 1024 for thinking-model safety.
    if model_swap.is_adaptive_only(target_model):
        # Adaptive-only OpenRouter Anthropic: keep MRT=0 (never arm an explicit
        # reasoning budget). All other targets keep the restore below verbatim.
        new_cfg["max_reasoning_tokens"] = 0
        log("  adaptive-only target — keeping max_reasoning_tokens=0")
    elif being or not new_cfg.get("max_reasoning_tokens"):
        new_cfg["max_reasoning_tokens"] = desired_mrt
        log(f"  swap zeroed max_reasoning_tokens — restoring to {desired_mrt}")
    # The naked swap also reset parallel_tool_calls to False (mirrors
    # model_swap.py): carry the old value back in the same write.
    carried_ptc = model_swap.carry_parallel_tool_calls(before_ptc, new_cfg)
    client.agents.update(agent_id=agent_id, llm_config=new_cfg)
    after = client.agents.retrieve(agent_id=agent_id).llm_config
    after_handle = after.handle or after.model
    log(f"  after:  model={after_handle}  "
        f"max_reasoning_tokens={after.max_reasoning_tokens}  "
        f"enable_reasoner={after.enable_reasoner}")
    expected_mrt = new_cfg.get("max_reasoning_tokens")
    if expected_mrt and after.max_reasoning_tokens != expected_mrt:
        log(f"  WARNING: MRT did not stick — sent {expected_mrt}, now "
            f"{after.max_reasoning_tokens}. Documented for the Steward; "
            "not aborting.")
    ptc_ok = (carried_ptc is None
              or getattr(after, "parallel_tool_calls", None) == carried_ptc)
    if not ptc_ok:
        log(f"  WARNING: parallel_tool_calls did not stick — sent "
            f"{carried_ptc}, now {getattr(after, 'parallel_tool_calls', None)}. "
            "Documented for the Steward; not aborting.")
    if before_reasoner and not after.enable_reasoner:
        log(f"  WARNING: enable_reasoner changed — was {before_reasoner}, "
            f"now {after.enable_reasoner}. Documented for the Steward; "
            "not aborting.")
    # Integration review I7: the read-back above used to end at that WARNING —
    # the shared step never heard of a budget that did not stick, called the
    # being settled and cleared the marker, and _swap_with_failure_marker then
    # cleared the Session's own. This copy's verification (the same rule as
    # model_swap.two_step_model_swap's) now goes to the step: not aborting,
    # but the settlement stays owed.
    if model_swap.is_adaptive_only(target_model):
        mrt_ok = after.max_reasoning_tokens in (0, None)
    else:
        mrt_ok = bool(after.max_reasoning_tokens) and (
            not expected_mrt or after.max_reasoning_tokens == expected_mrt)
    return _post_swap_settings(
        client, agent_id, target_model, being,
        swap={"before": before_handle, "after": after_handle,
              "mrt_preserved": bool(mrt_ok), "expected_mrt": expected_mrt,
              "parallel_tool_calls_preserved": ptc_ok})


# two_step_model_swap's answer when a same-handle call could not read the
# manifest: whether a settlement is owed is unknown, so the Session's
# model_swap_failed marker is neither set nor cleared (fix round 2).
SETTLEMENT_UNKNOWN = "settlement-unknown"


def _manifest_in_lease(being: str) -> tuple[dict, bool]:
    """(manifest, True), read inside the caller's "session" lease so the
    per-handle window override and the runtime.model_pending marker are the
    current ones — or ({}, False), logged by exception TYPE, when it cannot be
    read. A failed read is NOT "no override saved" (Codex's confirming pass on
    J3, finding 1): the callers never decide a window from it."""
    try:
        return being_config.load(being), True
    except Exception as e:  # noqa: BLE001 — the caller decides what it means
        log(f"  note: manifest unreadable ({type(e).__name__}) — the window "
            "cannot be decided this time")
        return {}, False


def _post_swap_settings(client, agent_id: str, target_model: str,
                        being: str | None, manifest: dict | None = None,
                        manifest_ok: bool = True,
                        swap: dict | None = None) -> bool:
    """P2-O2: the ONE post-swap step every swapping surface runs
    (model_swap.apply_post_swap_settings) — called after a FULL swap, or on the
    same handle when a swap onto it was cut short (fix round 1), under the
    caller's "session" lease. The private two-step copy above never applied
    the output correction, the API/local window policy or the llama.cpp card
    sampling (OCTOBER_READINESS_REPORT, "Sessions with model overrides"). Never
    raises; this durable, being-readable run log gets metadata only (numbers,
    the handle, exception TYPE names — R2-006). Returns True when the
    settlement completed (every part settled and, with `being`, the record
    cleared runtime.model_pending), False when it is still owed."""
    # The manifest is read HERE, inside the caller's "session" lease: this step
    # is the only place a window the Steward saved for this handle (Stream J1's
    # per-handle overrides) reaches a Session, so it must be the current one.
    # Unreadable -> the shared step decides no window and the settlement stays
    # owed (fix round 2) — never a derived window over the saved one.
    if manifest is None:
        manifest, manifest_ok = (_manifest_in_lease(being) if being
                                 else ({}, True))
    # `swap` is this module's own reading of the swap it just made (handle and
    # reasoning budget, integration review I7); the step makes verified
    # reasoning a precondition of "settled".
    post = model_swap.apply_post_swap_settings(
        client, agent_id, target_model, manifest, being=being,
        manifest_unavailable=not manifest_ok, swap=swap)
    # One read-back: the settings the being will actually run on (fail-soft —
    # it only reports).
    try:
        _now = client.agents.retrieve(agent_id=agent_id).llm_config
        settled = {k: getattr(_now, k, None)
                   for k in ("context_window", "temperature", "max_tokens")}
    except Exception:  # noqa: BLE001
        settled = {}

    def _v(key):
        val = settled.get(key)
        return "unread" if val is None else val

    recorded = {True: "recorded", False: "NOT recorded",
                None: "not asked"}[post.get("manifest_recorded")]
    log(f"  post-swap settings ({post.get('window_rule')} rule) — now "
        f"window={_v('context_window')} temperature={_v('temperature')} "
        f"max_tokens={_v('max_tokens')}; runtime.model {recorded}")
    for stage, type_name in sorted((post.get("errors") or {}).items()):
        log(f"  WARNING: the post-swap {stage} step failed ({type_name}) — "
            "documented for the Steward; not aborting.")
    complete = post.get("settlement_complete") is True
    if not complete:
        log("  settling is still owed"
            + (" (runtime.model_pending stays set)" if being else "")
            + " — the next Session or day on this model, or a re-apply in the "
              "Well-Being Center, finishes it")
    return complete


def _swap_with_failure_marker(client, agent_id: str, target_model: str,
                              dry_run: bool, scp: Path,
                              expect_session_id: str | None = None,
                              being: str | None = None) -> None:
    """two_step_model_swap, but persist a durable model_swap_failed marker into
    session_control.json on a mid-swap failure (BUG-21) so a partial swap (model
    changed, MRT left zeroed) is visible; a clean swap clears a stale marker. A
    re-run converges via two_step_model_swap's already-on-target MRT restore.
    Marker writes are fail-soft — they never mask the underlying swap error.
    R2-007: marker merges carry the session's ownership guard. `being` reaches
    the post-swap step (P2-O2: its manifest override + the runtime.model record).
    Fix round 1 (Codex on J3, finding 2): a swap whose post-swap settlement is
    still owed is NOT "converged" — the marker is set (stage "settings") rather
    than cleared, and only a call that completes the settlement clears it. Fix
    round 2: when whether anything is owed is unknown (the manifest could not
    be read on a same-handle call), the marker is left exactly as it was."""
    try:
        settled = two_step_model_swap(client, agent_id, target_model, dry_run,
                                      being=being)
    except Exception:
        if not dry_run:
            try:
                merge_session_control(scp, {"model_swap_failed": {
                    "target": target_model,
                    "at": datetime.datetime.now(datetime.timezone.utc)
                    .strftime("%Y-%m-%dT%H:%M:%SZ"),
                }}, expect_session_id=expect_session_id)
            except Exception:
                pass
        raise
    if settled == SETTLEMENT_UNKNOWN:
        return
    if not dry_run and settled is False:
        try:
            merge_session_control(scp, {"model_swap_failed": {
                "target": target_model,
                "at": datetime.datetime.now(datetime.timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ"),
                "stage": "settings",
            }}, expect_session_id=expect_session_id)
        except Exception:
            pass
        return
    if not dry_run:
        # Clear a stale marker only if one is set (no write on the common path).
        try:
            cur = (json.loads(scp.read_text(encoding="utf-8"))
                   if scp.is_file() else {})
            if isinstance(cur, dict) and cur.get("model_swap_failed"):
                merge_session_control(scp, {"model_swap_failed": None},
                                      expect_session_id=expect_session_id)
        except Exception:
            pass


def merge_session_control(scp: Path, updates: dict,
                          expect_session_id: str | None = None,
                          refuse_if=None) -> bool:
    """Merge keys into session_control.json (atomic). Other fields preserved.
    Returns True when the merge was written, False when it was skipped.

    Used for narrow state changes (e.g., setting current_phase) that don't
    fit the write_turn_state shape.

    R2-007 ownership: when expect_session_id is given, the merge is applied
    ONLY while the on-disk session_id is absent or equal to it — a file owned
    by a DIFFERENT session (a newer start took the being over) is left
    byte-intact and the merge reports skipped, so a stale runner can never
    clear the live session's pid or stamp its finalization fields.

    refuse_if (O3-09): an optional check of the file as read UNDER the lock;
    when it returns True nothing is written and the merge reports skipped.
    The Session start uses it so "no day is running" and the write that
    resets the stop fields cannot be separated.
    """
    # BUG-14: serialize this read-merge-write against every other
    # session_control.json writer (status/turn/stop) with the sibling-dotfile
    # advisory lock, so a merge can't drop a field a racing writer set.
    # R2-004: the lock is fail-CLOSED (a merge that cannot take the lock must not
    # run unlocked and clobber a concurrent stop_requested). But this is the
    # RUNNER's own transient publication on a being's continuity path, so a
    # refusal is logged and SKIPPED here — never raised into the session, which
    # would wedge the being mid-run. The field re-publishes on the next write.
    try:
        with file_lock.locked_file(scp, strict=True):
            if scp.is_file():
                try:
                    current = json.loads(scp.read_text(encoding="utf-8"))
                    if not isinstance(current, dict):
                        current = {}
                except (json.JSONDecodeError, OSError):
                    current = {}
            else:
                current = {}
            if expect_session_id is not None:
                owner = current.get("session_id")
                if owner not in (None, expect_session_id):
                    log("[session_control] merge skipped — the file is owned "
                        "by a different session")
                    return False
            if refuse_if is not None and refuse_if(current):
                return False
            current.update(updates)
            atomic_write_json(scp, current)
            return True
    except file_lock.LockUnavailable:
        log("[session_control] merge deferred — settings busy; will re-publish")
        return False


def write_turn_state(
    scp: Path, turn_num: int, total_turns: int,
    current_model: str, seg_idx: int, seg: dict | None,
    expect_session_id: str | None = None,
) -> None:
    """Update live turn state on session_control.json (merges, atomic).

    Fields written: current_turn, turn_budget, current_model,
    current_segment_index, current_role, current_label. All other fields
    in the file (session_id, schedule, started_at, etc.) are preserved.
    Intended to be called before each turn so the UI status bar can show
    "we are starting turn N now." R2-007: with expect_session_id, a file
    owned by a different session is left untouched (see merge_session_control).
    """
    # BUG-14: same sibling-dotfile RMW lock as merge_session_control — a
    # per-turn state merge must not clobber a stop_requested a stop-writer set
    # between this function's read and write.
    # R2-004: fail-CLOSED lock, but the runner's own per-turn status publish must
    # never crash the session (continuity floor) — a refusal is logged and the
    # turn proceeds; the bar catches up on the next write. See merge_session_control.
    try:
        with file_lock.locked_file(scp, strict=True):
            if scp.is_file():
                try:
                    current = json.loads(scp.read_text(encoding="utf-8"))
                    if not isinstance(current, dict):
                        current = {}
                except (json.JSONDecodeError, OSError):
                    current = {}
            else:
                current = {}
            if expect_session_id is not None:
                owner = current.get("session_id")
                if owner not in (None, expect_session_id):
                    log(f"[session_control] turn-state publish skipped "
                        f"(turn {turn_num}) — the file is owned by a "
                        "different session")
                    return
            current["current_turn"] = turn_num
            current["turn_budget"] = total_turns
            current["current_model"] = current_model
            current["current_segment_index"] = seg_idx if seg_idx >= 0 else None
            current["current_role"] = (seg.get("role") if seg else "") or ""
            current["current_label"] = (seg.get("label") if seg else "") or ""
            atomic_write_json(scp, current)
    except file_lock.LockUnavailable:
        log(f"[session_control] turn-state publish deferred (turn {turn_num}) "
            "— settings busy; will re-publish")


def stream_turn(client, agent_id: str, content: str, label: str,
                being: str | None = None):
    """Lease wrapper around the streamed turn. Holds the cross-process per-being
    turn lease (oc.turn_lease, blocking) across the WHOLE turn — create +
    consumption — released on exit, the same span day_runtime.do_turn uses, so a
    Session turn and an autonomous-day turn never call Letta concurrently for the
    same being. being=None (unkeyable name) => no lease (fail-open). Raises
    oc.LeaseBusy if the lease can't be acquired within LEASE_WAIT_TIMEOUT_S."""
    lease = (oc.turn_lease(being, "session", blocking=True,
                           timeout_s=oc.LEASE_WAIT_TIMEOUT_S)
             if being else contextlib.nullcontext())
    with lease:
        # OCT-02: a durable dispatch receipt under the SAME being key the
        # converse door uses, so if this process dies mid-run the turn lease
        # refuses the being until the Hearth reconciles the run.
        receipt = (turn_store.ProducerReceipt(
            turn_store.TurnStore(turn_lease.turn_store_path()), being,
            kind="session", conversation_target="implicit", dispatch_text=content)
            if being else None)
        return _stream_turn(client, agent_id, content, label, receipt=receipt)


def _stream_turn(client, agent_id: str, content: str, label: str, *,
                 receipt=None):
    """Send one user message via streaming and print every event.

    Returns (concatenated assistant text, last usage_statistics event or None).
    The streaming path is required: Letta 0.16.7's non-streaming path 400s on
    Gemini's thought_signature enforcement when the agent's history contains
    signature-less tool calls. The streaming path serializes the request
    differently and is not affected. Matches server.py / letta_dispatcher's
    /api/converse use of streaming=True, stream_tokens=True.
    """
    log(f"  ┌── {label} " + "─" * max(0, 56 - len(label)))
    if receipt is not None:
        try:
            receipt.dispatched()          # durable BEFORE the POST, or no POST
        except BaseException:
            receipt.finish()
            raise
    try:
        assistant_acc, usage = _consume_turn(client, agent_id, content, receipt)
    except BaseException as e:
        if receipt is not None:
            receipt.failed(e, never_reached=letta_never_reached(e),
                           refused=letta_refused(e))
        raise
    if receipt is not None:
        receipt.finish()
    log("  └" + "─" * 60)
    full = "\n\n".join(t for t in assistant_acc.values() if t)
    return full, usage


def _consume_turn(client, agent_id: str, content: str, receipt):
    """The streamed turn itself: send once, print metadata-only events, return
    (per-message assistant text, last usage_statistics event or None)."""
    assistant_acc: dict[str, str] = {}
    usage = None
    n = 0
    # OCT-01: exactly one HTTP attempt. A failure surfaces to the turn loop
    # (ended_by="error"); the SDK never re-POSTs a turn Letta may have taken.
    with generation_client(client).agents.messages.create(
        agent_id=agent_id,
        messages=[{"role": "user", "content": content}],
        streaming=True,
        stream_tokens=True,
    ) as stream:
        for event in stream:
            n += 1
            if receipt is not None:
                receipt.saw(event)        # OCT-02: run id + the run's own stop
            mt = getattr(event, "message_type", type(event).__name__)
            if mt == "ping":
                continue
            # GPT-NEW-003: this trace becomes the durable, being-readable
            # Memory/session_run_<id>.log, so it is METADATA-ONLY — event type,
            # safe tool name, status, and counts. Reasoning text, assistant
            # text, tool arguments, tool return values, and unknown-event bodies
            # are unvocalized/private payloads and NEVER printed (AGENTS.md §2.1).
            # Char counts keep the trace useful without leaking content.
            if mt == "reasoning_message":
                r = getattr(event, "reasoning", "") or ""
                log(f"  │ [{n:02d}] reasoning : {len(str(r))} chars")
            elif mt == "tool_call_message":
                tc = getattr(event, "tool_call", None)
                if tc is not None:
                    args = getattr(tc, "arguments", "") or ""
                    log(f"  │ [{n:02d}] tool_call : "
                        f"{getattr(tc, 'name', '?')} "
                        f"({len(str(args))} arg chars)")
            elif mt == "tool_return_message":
                ret = getattr(event, "tool_return", "") or ""
                log(f"  │ [{n:02d}] tool_ret  : "
                    f"status={getattr(event, 'status', '?')} "
                    f"({len(str(ret))} chars)")
            elif mt == "assistant_message":
                raw = getattr(event, "content", "")
                text = raw if isinstance(raw, str) else str(raw)
                mid = (getattr(event, "id", None)
                       or getattr(event, "message_id", None)
                       or "_default")
                # P2-S5: always append, as letta_dispatcher does. Installed
                # 0.16.8 token streams are delta-only (a step-level fallback is
                # one complete chunk), and a delta may itself BEGIN with the
                # text accumulated so far ("T" then "TS" is "TTS"), so a prefix
                # match is no sign of an accumulated form — replacing on one
                # dropped characters from the session transcript.
                assistant_acc[mid] = assistant_acc.get(mid, "") + text
                delta = text
                # The assistant TEXT belongs in the session transcript (the
                # returned value), never in this operational log.
                log(f"  │ [{n:02d}] assistant : {len(delta)} chars")
            elif mt == "stop_reason":
                log(f"  │ [{n:02d}] stop_reason: "
                    f"{getattr(event, 'stop_reason', '?')}")
            elif mt == "usage_statistics":
                usage = event
                log(f"  │ [{n:02d}] usage     : "
                    f"step_count={getattr(event, 'step_count', '?')} "
                    f"prompt={getattr(event, 'prompt_tokens', '?')} "
                    f"completion={getattr(event, 'completion_tokens', '?')} "
                    f"context={getattr(event, 'context_tokens', '?')} "
                    f"total={getattr(event, 'total_tokens', '?')}")
            else:
                # Unknown/unhandled type: the TYPE NAME only — never repr(event),
                # which could carry a private payload.
                log(f"  │ [{n:02d}] {mt}: (payload suppressed)")
    return assistant_acc, usage


# ── Preflight (B1-B5) ──────────────────────────────────────────────────────

def preflight(client, being: str, schedule: list[dict], prompt: str,
              dry_run: bool, session_id: str | None = None) -> dict:
    """Run the preflight sequence. Returns a context dict for the turn loop."""
    initial_model = schedule[0]["model"]
    total_turns = schedule_total_turns(schedule)
    mode = "DRY-RUN" if dry_run else "LIVE"
    log(f"=== run_session.py [{mode}] ===")
    log(f"being={being}  segments={len(schedule)}  total_turns={total_turns}  audio-off")
    # R2-006: this stdout becomes the durable, being-readable run log, so it is
    # METADATA-ONLY throughout (the GPT-NEW-003 contract): role/label/
    # instructions/prompt are Steward-authored free text and appear here only
    # as presence flags or lengths, never as values.
    for i, seg in enumerate(schedule):
        extras = []
        if seg.get("role"):
            extras.append("has-role")
        if seg.get("label"):
            extras.append("has-label")
        if seg.get("instructions"):
            extras.append("has-instructions")
        suffix = ("  " + " ".join(extras)) if extras else ""
        log(f"  segment {i+1}: model={seg['model']!r} turns={seg['turns']}{suffix}")
    log(f"opening prompt: {len(prompt)} chars")
    log("")

    now = utc_now()
    started_at = iso(now)

    # B1 — load config and resolve agent ID -------------------------------
    log("[B1] load config and resolve agent ID")
    try:
        cfg = being_config.load(being)
    except (FileNotFoundError, ValueError) as e:
        # Type name only — a YAML parse error can excerpt manifest content
        # (a being's settings are private, §2.1).
        die(f"[B1] being_config.load failed: {type(e).__name__}")
    agent_id = being_config.agent_id_for(being)
    auto = being_config.capability(being, "autonomous_sessions", default=False)
    log(f"  config loaded: schema_version={cfg.get('schema_version')}, "
        f"agent_id={being_config.redact(agent_id)}")
    log(f"  capabilities.autonomous_sessions = {auto}")

    # B2 — read existing session_control.json -----------------------------
    log("\n[B2] read session_control.json")
    scp = session_control_path(being)
    last_session_id: str | None = None
    last_updated: str | None = None
    if scp.is_file():
        # Kimi L10: a file that is there but unreadable used to be read as
        # "no prior session" — and so as "no day running" — and B3 then wrote
        # over it, a live day's claim included. Unknown refuses.
        if control_unreadable(scp):
            die("[B2] " + control_unreadable_words(being))
        try:
            prev = json.loads(scp.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            die("[B2] " + control_unreadable_words(being))
        last_session_id = prev.get("session_id")
        # Parent launch clears ended_at and keeps that time in
        # previous_ended_at. Standalone, and older records, still have
        # ended_at; last_updated is the legacy fallback. A runner that
        # reads before its launch is published sees the record of the
        # Session before: its ended_at is the latest end, and its
        # previous_ended_at is the end before that one.
        if session_id is not None and last_session_id == session_id:
            last_updated = (prev.get("previous_ended_at")
                            or prev.get("ended_at")
                            or prev.get("last_updated"))
        else:
            # A record whose own Session never ended (its runner stopped
            # before writing) still carries the end it had kept.
            last_updated = (prev.get("ended_at")
                            or prev.get("previous_ended_at")
                            or prev.get("last_updated"))
        if prev.get("stop_requested"):
            log("  stale stop_requested=true found — it will be cleared "
                "intentionally by this session start (see header contract)")
        else:
            log("  stop_requested is not set in the existing file")
        log(f"  previous session_id: {last_session_id or '<none>'}")
        log(f"  previous session ended: {last_updated or '<none>'}")
        # O3-09: the being's autonomous day is running — refuse before
        # anything is written (B3), swapped (B4) or patched (B5). A Stop
        # pending for that day stays exactly as it is.
        if day_claim_live(prev, being):
            die("[B2] " + day_running_words(being))
    else:
        log(f"  no existing file at {scp} — treating as first session")

    # Before B3 overwrites the session record. A look that would bring up
    # the model already up is skipped; a hold that stops the swap before
    # it happens must not be finalized as if the being had been moved.
    on_record = None if dry_run else _model_on_record(being)

    # B3 — write new session_control.json ---------------------------------
    new_session_id = session_id or str(uuid.uuid4())
    # GPT-NEW-004: the runner owns model/turn/phase/finalization state and writes
    # it via a LOCKED MERGE, so it can never drop the launcher-owned session_pid /
    # session_id / stop fields (and the launcher's merge can't drop these). This
    # also resets any stale runtime a prior session left. The session_id is the
    # parent's (passed on argv); the runner no longer mints a competing one.
    child_state = {
        "model": initial_model,
        "current_model": initial_model,
        "turn_budget": total_turns,
        "current_turn": None,
        "current_segment_index": None,
        "current_role": "",
        "current_label": "",
        "current_phase": None,
        "model_swap_failed": None,
        "ended_at": None,
        "ended_by": None,
        "turns_used": None,
        "end_note": None,
    }
    if session_id is None:
        # Standalone run (no /api/session/start parent): no launcher will publish
        # the launch fields, so the runner also owns them here (still a merge, so
        # a stale prior-session stop is cleared rather than a fresh one clobbered).
        child_state.update({
            "session_id": new_session_id,
            "being": being,
            "schedule": schedule,
            "started_at": started_at,
            "started_by": "run_session.py",
            "stop_requested": False,
            "stop_requested_at": None,
            "stop_requested_by": None,
            "stop_reason": None,
        })
    log("\n[B3] write session_control.json (runner state, locked merge)")
    log(f"  session_id: {new_session_id}")
    if dry_run:
        log(f"  [dry-run] would merge into {scp}:")
        for line in json.dumps(child_state, indent=2).splitlines():
            log(f"    {line}")
    else:
        # R2-007: a PARENT-spawned runner writes only while the file carries
        # ITS session_id (the launcher published it before this process could
        # reach B3). A different owner means a newer session took the being
        # over — refuse to run rather than trample it. A STANDALONE run
        # (session_id None) takes ownership deliberately (the documented
        # header contract), so it merges unguarded.
        expect = session_id if session_id is not None else None
        # O3-09: the day check again, under the same lock as the write (the
        # Conductor claims a day under this lock too), so this start can
        # never reset a Stop that belongs to a day that began meanwhile.
        if not merge_session_control(
                scp, child_state, expect_session_id=expect,
                refuse_if=lambda cur: day_claim_live(cur, being)):
            if day_running_for(being):
                die("[B3] " + day_running_words(being))
            die("[B3] session_control.json could not be claimed (owned by a "
                "different session, or settings busy) — refusing to run")
        readback = json.loads(scp.read_text(encoding="utf-8"))
        if not all(readback.get(k) == v for k, v in child_state.items()):
            die("[B3] read-back of session_control.json did not carry runner state")
        log(f"  merged runner state into {scp}; read-back matches")

    # One local model at a time, looked at again at the swap. The start
    # already refused a schedule that conflicted; another being's day or
    # Session may have begun since. Do not swap. The turn loop ends the
    # Session and the Sessions page says why.
    # No look when this being is already on the first segment's model:
    # nothing is being brought up. A turn in flight is waited out; a day
    # or Session on a different local body ends the Session at once.
    # A Stop pressed during that look — held, cleared, or failed — ends
    # the Session here, before any swap. Checked again immediately before
    # the swap, in case the Stop landed in the gap.
    def _stopped_opening():
        log("\n[B4] stop requested during the opening wait — not swapping.")
        return {
            "agent_id": agent_id,
            "session_id": new_session_id,
            "started_at": started_at,
            "last_updated": last_updated,
            "opening_stopped": True,
            "pre_session_model": on_record,
        }

    if not dry_run and on_record != initial_model:
        _hold = None
        _look_error = None
        try:
            _hold = local_model_hold(being, initial_model)
        except Exception as exc:  # noqa: BLE001
            _look_error = exc
        if read_stop_requested(scp):
            return _stopped_opening()
        if _look_error is not None:
            raise _look_error
        if _hold:
            log("\n[B4] not swapping — " + _hold)
            return {
                "agent_id": agent_id,
                "session_id": new_session_id,
                "started_at": started_at,
                "last_updated": last_updated,
                "local_model_hold": _hold,
                "pre_session_model": on_record,
            }

    # B4+B5 mutate the agent's llm_config and its temporal_anchor block. Take
    # the being's cross-process turn lease (BUG-08) — the SAME lease + holder
    # ("session") stream_turn holds per turn — so a preflight swap/patch can't
    # land mid-turn on another surface (Lounge / Telegram / an Orchestra day).
    # Fail-open on an unkeyable name (as stream_turn does); dry-run mutates
    # nothing, so it stays lease-free. Lease busy past the wait timeout => abort
    # cleanly BEFORE any change.
    try:
        _pf_lease_being = None if dry_run else oc.safe_being_name(being)
    except ValueError:
        _pf_lease_being = None
    _pf_lease = (oc.turn_lease(_pf_lease_being, "session", blocking=True,
                               timeout_s=oc.LEASE_WAIT_TIMEOUT_S)
                 if _pf_lease_being else contextlib.nullcontext())
    try:
        with _pf_lease:
            # A Stop that landed after the look, still before the swap.
            if not dry_run and read_stop_requested(scp):
                return _stopped_opening()
            # B4 — two-step MRT-preserving model swap (initial segment) -------
            log("\n[B4] two-step MRT-preserving model swap (initial segment)")
            _swap_with_failure_marker(client, agent_id, initial_model,
                                      dry_run, scp,
                                      expect_session_id=new_session_id,
                                      being=being)

            # B5 — create or PATCH temporal_anchor ---------------------------
            log("\n[B5] create or PATCH temporal_anchor block")
            elapsed = human_elapsed(last_updated, now)
            anchor_value = render_temporal_anchor(
                started_at, new_session_id, last_updated, elapsed, total_turns,
                initial_model,
            )
            log(f"  elapsed since last session: {elapsed}")
            if dry_run:
                log("  [dry-run] would check whether temporal_anchor is attached "
                    "to the agent")
                log("  [dry-run] if absent: blocks.create(read_only=False) + "
                    "agents.blocks.attach + agents.recompile")
                log("  [dry-run] if present: agents.blocks.update(value=...)")
                log("  [dry-run] rendered temporal_anchor value:")
                for line in anchor_value.splitlines():
                    log(f"    {line}")
            else:
                block_exists = True
                try:
                    client.agents.blocks.retrieve("temporal_anchor", agent_id=agent_id)
                except Exception as e:  # noqa: BLE001 — narrowed to 404 below
                    if getattr(e, "status_code", None) == 404:
                        block_exists = False
                    else:
                        raise
                if block_exists:
                    client.agents.blocks.update(
                        "temporal_anchor", agent_id=agent_id, value=anchor_value
                    )
                    log("  temporal_anchor already attached — value PATCHed")
                else:
                    # Item 2a: Letta also attaches a new being block onto its
                    # sleeptime worker. With a worker, refuse while a worker
                    # run is in flight (before the add), re-fence after it.
                    try:
                        sleep_spec = sleeptime_manager.block_add_guard(
                            client, being, agent_id)
                    except sleeptime_manager.SleeptimeBusy as e:
                        die("[B5] Sleeptime's worker "
                            + ("could not be seen" if e.unknown else "is running")
                            + " — try the Session again in a minute; the "
                            "anchor was not added")
                    except Exception as e:  # noqa: BLE001
                        die(f"[B5] could not check Sleeptime's worker "
                            f"({type(e).__name__}) — the anchor was not added")
                    # The guard wrote the being's pause before this add. No
                    # attach sent -> clear it; an attach sent (answered or
                    # not) -> re-fence before anything else (review, Sol
                    # HIGH 1).
                    def _refence_or_die():
                        st = sleeptime_manager.refence_after_block_add(
                            client, being, agent_id, sleep_spec)
                        if st in ("paused", "unknown", "landing"):
                            die("[B5] " + sleeptime_manager.BLOCK_ADD_WORDS[st])
                        return st
                    try:
                        created = one_shot_client(client).blocks.create(
                            label="temporal_anchor",
                            value=anchor_value,
                            description=TEMPORAL_ANCHOR_DESCRIPTION,
                            read_only=False,
                        )
                        new_id = getattr(created, "id", None)
                        if not new_id:
                            raise RuntimeError("block create returned no id")
                    except BaseException:
                        if (sleep_spec is not None and not
                                sleeptime_manager.release_block_add(sleep_spec)):
                            log("  WARNING: " + sleeptime_manager.BLOCK_ADD_WORDS[
                                "release_failed"])
                        raise
                    try:
                        # With a worker: the pause names this attach before
                        # it is sent, once; an unknown outcome stays paused.
                        sleeptime_manager.attach_block_held(
                            client, agent_id, new_id, sleep_spec)
                    except Exception as e:  # noqa: BLE001
                        if sleep_spec is not None:
                            _refence_or_die()
                        die(f"[B5] the anchor could not be attached "
                            f"({type(e).__name__}); check the being's blocks "
                            "before the next Session")
                    log("  temporal_anchor did not exist — created (read_only=False) "
                        "and attached")
                    # Letta 0.16.8 does not rebuild the system message on
                    # attach (the PATCH branch above does rebuild), so without
                    # this the being would not see its anchor this session.
                    # Best-effort: the block is attached either way.
                    try:
                        client.agents.recompile(agent_id=agent_id)
                        log("  recompiled — the anchor is in the being's view")
                    except Exception as e:  # noqa: BLE001
                        log(f"  WARNING: recompile failed ({type(e).__name__}) — the "
                            "anchor is attached but not in view until the next rebuild")
                    if sleep_spec is not None:
                        st = _refence_or_die()
                        if st == "switched_off":
                            log("  WARNING: "
                                + sleeptime_manager.BLOCK_ADD_WORDS[st])
                        else:
                            log(f"  sleeptime worker re-fenced after the anchor ({st})")
                rb = client.agents.blocks.retrieve("temporal_anchor", agent_id=agent_id)
                if rb.value != anchor_value:
                    die("[B5] temporal_anchor read-back did not match the rendered value")
                log(f"  read-back: temporal_anchor value is {len(rb.value or '')} chars, "
                    f"read_only={rb.read_only}")
    except oc.LeaseBusy:
        die("[B4/B5] the being's turn lease is held by another surface "
            "(Lounge / Telegram / a Session / an Orchestra day) — try again "
            "once it is idle; nothing was changed")

    log("\n[preflight complete]")
    return {
        "agent_id": agent_id,
        "session_id": new_session_id,
        "started_at": started_at,
        "last_updated": last_updated,
    }


# ── Part C — capability gate ───────────────────────────────────────────────

def capability_gate(being: str, dry_run: bool) -> None:
    """Hard gate on capabilities.autonomous_sessions.

    Live mode (dry_run=False): refuses to proceed (calls die()) if
    autonomous_sessions is not True. This runs in main() BEFORE any
    side-effecting Letta call (session_control reset, model swap,
    temporal_anchor patch), so a failure here means nothing has changed
    on the server.

    Dry-run mode (dry_run=True): READS and logs the value but does NOT
    refuse. Dry-run never makes any side-effecting Letta call, so an
    incorrect autonomous_sessions value here cannot cause harm — the
    informational log is enough. Confirmed behavior as of C2.
    """
    auto = being_config.capability(being, "autonomous_sessions", default=False)
    log("\n[Part C] capability gate")
    if dry_run:
        log(f"  autonomous_sessions = {auto} — dry-run bypasses the hard gate "
            f"(a live run requires True)")
        return
    if not auto:
        # Plain words + where the switch is (the Well-Being Center card that
        # writes this flag): this line lands in the Session's run log, or in
        # the terminal of a hand run. Only the being's own name is in it.
        die(f"Autonomous sessions are off for {being}. Turn them on in the "
            f"Well-Being Center (open {being}, then Tools, then Autonomous "
            "sessions), then start the Session again.")
    log(f"  autonomous_sessions = {auto} — gate passed")


# ── Parts D + E — turn loop, handoff, session artifacts ────────────────────

def run_session(client, ctx: dict, being: str, schedule: list[dict],
                prompt: str, dry_run: bool) -> None:
    agent_id = ctx["agent_id"]
    session_id = ctx["session_id"]
    started_at = ctx["started_at"]
    scp = session_control_path(being)
    log_path = scp.parent / f"session_log_{session_id}.md"
    total_turns = schedule_total_turns(schedule)
    initial_model = schedule[0]["model"]

    if dry_run:
        log("\n[Part D] turn loop (dry-run description)")
        log(f"  D1: would send the opening --prompt as turn 1 of {total_turns}, "
            "then check stop_requested")
        log(f"  D2: would run {total_turns - 1} middle turn(s); check "
            "session_control.json for stop_requested both before and after "
            "each turn; perform two-step model swap at each segment boundary; "
            "sleep 2s between turns")
        log("  D3: would always send one final reserved handoff turn (not "
            f"counted against the budget) using {HANDOFF_TEMPLATE_PATH}")
        for i, seg in enumerate(schedule):
            if i > 0:
                log(f"  [dry-run] would swap model to {seg['model']!r} at "
                    f"the start of segment {i+1}")
            if seg.get("instructions"):
                log(f"  [dry-run] would inject segment {i+1} instructions on "
                    f"its first turn: {seg['instructions']!r}")
        log("\n[Part E] session artifacts (dry-run description)")
        log(f"  E1: would write {log_path} (tempfile + os.replace + chmod 0o664)")
        log(f"  E2: would update {scp} with the final session state")
        log("\n=== dry-run complete: no API calls were made, no files written ===")
        return

    # Precondition: the handoff template must exist (Part D3 reads it).
    if not HANDOFF_TEMPLATE_PATH.is_file():
        die(f"handoff template missing: {HANDOFF_TEMPLATE_PATH}")
    HANDOFF_TEMPLATE_PATH.read_text(encoding="utf-8")  # confirm readable

    # Lease key: this Session's being. FAIL-OPEN if the name isn't lease-keyable
    # (such a being can't be in an Orchestra program, so there's no autonomous day
    # to guard against) — mirrors the Lounge's fail-open. Most Session beings are
    # slugs (e.g. "lucien-prime"); this just avoids crashing on an odd name.
    try:
        lease_being = oc.safe_being_name(being)
    except ValueError:
        log("note: being name not lease-keyable — Session runs WITHOUT the "
            "cross-process turn lease (cannot be in an Orchestra program either)")
        lease_being = None

    turns_used = 0
    ended_by = "turn_budget"
    stop_requested_seen = False
    last_usage = None
    current_model = initial_model
    # A preflight hold returns before the swap. Do not record the model
    # this Session never moved the being onto.
    never_moved = False
    hold_sentence = ctx.get("local_model_hold")
    # The opening look can wait on another being's turn. A Stop pressed
    # during that wait — or in the gap before the first turn — decides the
    # label. No swap and no turn either way. A hold that also fired loses.
    if ctx.get("opening_stopped"):
        never_moved = True
        prior = ctx.get("pre_session_model")
        current_model = prior if isinstance(prior, str) and prior else None
        log("\n[start] stop_requested set during the opening wait — "
            "ending without the swap.")
        ended_by = ended_by_for_stop(scp)
        stop_requested_seen = True
        hold_sentence = None
    elif isinstance(hold_sentence, str) and hold_sentence:
        never_moved = True
        prior = ctx.get("pre_session_model")
        current_model = prior if isinstance(prior, str) and prior else None
        if read_stop_requested(scp):
            log("\n[start] stop_requested set during the opening wait — "
                "ending without the swap.")
            ended_by = ended_by_for_stop(scp)
            stop_requested_seen = True
            hold_sentence = None
        else:
            log("\n[start] not swapping — " + hold_sentence)
            ended_by = "local_model_held"
    else:
        hold_sentence = None
        if read_stop_requested(scp):
            log("\n[start] stop_requested set before the first turn — "
                "ending without it.")
            ended_by = ended_by_for_stop(scp)
            stop_requested_seen = True

    # D1 — opening turn (turn 1 of segment 0) -----------------------------
    if ended_by != "turn_budget":
        log("\n[D1] skipped — the Session is ending before its first turn")
    else:
        log("\n[D1] opening turn")
        seg0 = schedule[0]
        opening_text, injected = inject_segment_instructions(prompt, seg0)
        if injected is not None:
            log(f"  [Turn 1] segment instructions injected ({len(injected)} chars)")
        write_turn_state(scp, 1, total_turns, current_model, 0, seg0,
                         expect_session_id=session_id)
        if read_stop_requested(scp):
            log("\n[D1] stop_requested set before the opening turn — "
                "ending without it.")
            ended_by = ended_by_for_stop(scp)
            stop_requested_seen = True
        else:
            try:
                _text, last_usage = stream_turn(
                    client, agent_id, opening_text,
                    f"turn 1 of {total_turns} (opening)", being=lease_being,
                )
                turns_used = 1
            except oc.LeaseBusy:
                log("[D1] turn lease busy (another surface holds it) — ending the "
                    "Session cleanly without starting")
                ended_by = "lease_busy"
            except Exception as e:  # noqa: BLE001
                # A Stop recorded before this failure decides the label.
                # The turn did not complete; it is not an error ending.
                if read_stop_requested(scp):
                    log("[D1] opening turn failed after a Stop — "
                        "recording the requester, not an error.")
                    ended_by = ended_by_for_stop(scp)
                    stop_requested_seen = True
                else:
                    # Type name only (R2-006): a provider/SDK error string can carry
                    # request bodies, agent ids, or URLs into the durable run log.
                    log(f"[D1] ERROR on opening turn (turn 1): {type(e).__name__}")
                    ended_by = "error"

    # Post-D1 stop check — catches a stop_session called *during* the opening
    # turn. The pre-turn check inside D2 only sees stops set between turns;
    # this and the post-D2 check below catch stops set within a turn.
    if ended_by == "turn_budget" and read_stop_requested(scp):
        log(f"stop_requested detected by runner after turn {turns_used}. "
            "Ending session cleanly.")
        ended_by = ended_by_for_stop(scp)
        stop_requested_seen = True

    # D2 — middle turns (turns 2..total_turns) ----------------------------
    if ended_by == "turn_budget":
        for n in range(1, total_turns):
            if read_stop_requested(scp):
                log(f"stop_requested detected by runner after turn {turns_used}. "
                    "Ending session cleanly.")
                ended_by = ended_by_for_stop(scp)
                stop_requested_seen = True
                break
            turn_num = n + 1
            seg_idx, is_first_of_seg = turn_to_segment(turn_num, schedule)
            seg = schedule[seg_idx] if seg_idx >= 0 else None

            # Segment boundary: model swap before this turn runs. The
            # turn-state write below will persist current_model on disk.
            if seg is not None and is_first_of_seg and seg_idx > 0:
                new_model = seg["model"]
                # Nothing is brought up when this segment is the model
                # already up — do not look. Otherwise the same rule as day
                # spawn and Session start. A turn in flight is waited out;
                # a day or Session on a different local body ends at once.
                # If it holds, do not swap: end cleanly and say so.
                _why = None
                if new_model != current_model:
                    _why = local_model_hold(being, new_model)
                # The look can wait up to a minute and a half on another
                # being's turn. A Stop pressed during that wait is honoured
                # here, before the swap. If a hold also fired in that window,
                # the Stop decides the label.
                if read_stop_requested(scp):
                    log(f"\n[Turn {turn_num}] stop_requested set during the "
                        "wait — ending without the swap.")
                    ended_by = ended_by_for_stop(scp)
                    stop_requested_seen = True
                    break
                if _why:
                    log(f"\n[Turn {turn_num}] not swapping to {new_model} — "
                        f"{_why}")
                    hold_sentence = _why
                    ended_by = "local_model_held"
                    break
                log(f"\n[Turn {turn_num}] Model swap: {current_model} → "
                    f"{new_model} (segment {seg_idx + 1})")
                # BUG-08: the segment swap runs BETWEEN turns (no lease held);
                # take the SAME "session" lease stream_turn uses so it can't
                # land mid-turn on another surface. Fail-open on an unkeyable
                # name; lease busy => end the Session cleanly (like a busy turn).
                _seg_lease = (oc.turn_lease(lease_being, "session",
                                            blocking=True,
                                            timeout_s=oc.LEASE_WAIT_TIMEOUT_S)
                              if lease_being else contextlib.nullcontext())
                try:
                    with _seg_lease:
                        _swap_with_failure_marker(client, agent_id, new_model,
                                                  False, scp,
                                                  expect_session_id=session_id,
                                                  being=being)
                    current_model = new_model
                except oc.LeaseBusy:
                    log(f"[Turn {turn_num}] turn lease busy — ending the Session "
                        "cleanly before the segment model swap")
                    ended_by = "lease_busy"
                    break
                except Exception as e:  # noqa: BLE001
                    log(f"[Turn {turn_num}] ERROR during model swap: "
                        f"{type(e).__name__}")
                    ended_by = "error"
                    break

            continuation = (
                f"(Autonomous session — turn {turn_num} of {total_turns}. "
                "Continue with your current focus. You may use your tools "
                "freely. If your current focus is complete, reflect on what "
                "deserves attention next.)"
            )
            # Inject segment instructions on the first turn of each segment
            # (including segment 0, where the opening turn was D1; segment 1+
            # injection happens here on its first middle turn).
            if seg is not None and is_first_of_seg and seg_idx > 0:
                continuation, injected = inject_segment_instructions(
                    continuation, seg,
                )
                if injected is not None:
                    log(f"  [Turn {turn_num}] segment instructions injected "
                        f"({len(injected)} chars)")

            # Live turn state for the UI status bar — written before the
            # turn so the bar reflects "this turn is starting now".
            write_turn_state(scp, turn_num, total_turns, current_model,
                             seg_idx, seg, expect_session_id=session_id)

            log(f"\n[D2] middle turn {turn_num}")
            try:
                _text, last_usage = stream_turn(
                    client, agent_id, continuation,
                    f"turn {turn_num} of {total_turns}", being=lease_being,
                )
                turns_used = turn_num
            except oc.LeaseBusy:
                log(f"[D2] turn lease busy on turn {turn_num} — ending the "
                    "Session cleanly")
                ended_by = "lease_busy"
                break
            except Exception as e:  # noqa: BLE001
                log(f"[D2] ERROR on turn {turn_num}: {type(e).__name__}")
                ended_by = "error"
                break
            # Post-turn stop check — catches a stop_session called *during*
            # this turn (the pre-turn check at the top of the loop only sees
            # stops set between turns).
            if read_stop_requested(scp):
                log(f"stop_requested detected by runner after turn {turns_used}. "
                    "Ending session cleanly.")
                ended_by = ended_by_for_stop(scp)
                stop_requested_seen = True
                break
            time.sleep(2)

    # D3 — final reserved handoff turn ------------------------------------
    # BUG-54: skip it entirely when NO turn ran (turns_used == 0). The session
    # never got going — the opening turn hit a busy turn lease (ended_by
    # "lease_busy") or died before it counted — so there is nothing to hand off,
    # and sending it would either hit a still-busy being or ask it to summarize a
    # session that did not happen. The session log + final state still get
    # written below; the phase never flips to "handoff" for a no-turn session.
    if turns_used == 0:
        log("\n[D3] no turn ran (turns_used=0) — skipping the reserved handoff "
            "turn")
        handoff_content = "[handoff turn skipped: the session ran no turns]"
    else:
        log("\n[D3] final reserved handoff turn")
        # Phase change for the UI status bar. We deliberately do NOT bump
        # current_turn past the budget — the previous write_turn_state left
        # current_turn at the last in-budget value, which is what the UI
        # should keep displaying alongside the new phase.
        merge_session_control(scp, {"current_phase": "handoff"},
                              expect_session_id=session_id)
        handoff_prompt = HANDOFF_PROMPT_TEMPLATE.format(
            session_id=session_id,
            model=current_model,
            turns_used=turns_used,
            budget=total_turns,
            ended_by=ended_by,
            stop_requested=str(stop_requested_seen).lower(),
        )
        try:
            handoff_content, last_usage = stream_turn(
                client, agent_id, handoff_prompt, "handoff turn (reserved)",
                being=lease_being,
            )
            if not handoff_content:
                handoff_content = "[handoff turn produced no assistant message]"
        except oc.LeaseBusy:
            log("[D3] turn lease busy on handoff turn — skipping handoff")
            handoff_content = "[handoff turn skipped: turn lease busy]"
        except Exception as e:  # noqa: BLE001
            log(f"[D3] ERROR on handoff turn: {type(e).__name__}")
            handoff_content = f"[handoff turn failed: {type(e).__name__}]"

    ended_at = iso(utc_now())

    # E1 — session log ----------------------------------------------------
    log("\n[E1] write session log")
    session_log = (
        "# Session Log\n\n"
        f"**session_id:** {session_id}\n"
        f"**being:** {being}\n"
        f"**initial_model:** {initial_model}\n"
        f"**final_model:** {current_model}\n"
        f"**schedule:** {json.dumps(schedule)}\n"
        f"**started_at:** {started_at}\n"
        f"**ended_at:** {ended_at}\n"
        f"**turns_used:** {turns_used} / {total_turns}\n"
        f"**ended_by:** {ended_by}\n"
        f"**stop_requested:** {str(stop_requested_seen).lower()}\n\n"
        "## Handoff Note\n\n"
        f"{handoff_content}\n"
    )
    atomic_write_text(log_path, session_log)
    log(f"  wrote {log_path} (chmod 0o664)")

    # E2 — update session_control.json ------------------------------------
    log("\n[E2] update session_control.json")
    # GPT-NEW-004: finalize via a LOCKED MERGE of the runner-owned end fields —
    # never a full-replace (which dropped session_pid and clobbered a concurrent
    # Steward stop by hardcoding stop_requested:False). session_pid is cleared
    # HERE and only here (verified finalization). session_id / started_at /
    # being / schedule / stop_* are launcher-owned and left untouched.
    final_updates = {
        "ended_at": ended_at,
        "ended_by": ended_by,
        "turns_used": turns_used,
        "turn_budget": total_turns,
        "session_pid": None,
    }
    if never_moved:
        final_updates["model"] = current_model
        final_updates["current_model"] = current_model
    else:
        final_updates["model"] = initial_model
        final_updates["current_model"] = current_model
    if hold_sentence:
        final_updates["end_note"] = hold_sentence
    # R2-007: finalization is ownership-guarded — a stale runner whose file
    # was taken over by a newer session must never clear the LIVE session's
    # pid or stamp its end fields.
    if merge_session_control(scp, final_updates,
                             expect_session_id=session_id):
        log(f"  merged finalization into {scp} (chmod 0o664)")
    else:
        log("  finalization skipped — session_control is owned by a "
            "different session")

    log("\n=== session complete ===")
    log(f"  session_id : {session_id}")
    log(f"  turns_used : {turns_used} / {total_turns}")
    log(f"  ended_by   : {ended_by}")
    log(f"  final model: {current_model}")
    log(f"  session log: {log_path}")
    if last_usage is not None:
        log(f"  final usage: context_tokens="
            f"{getattr(last_usage, 'context_tokens', '?')}  "
            f"prompt={getattr(last_usage, 'prompt_tokens', '?')}  "
            f"total={getattr(last_usage, 'total_tokens', '?')}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="run_session.py",
        description="Lightweight autonomous session runner for the Hearth.",
    )
    p.add_argument("--being", required=True,
                   help='being name, e.g. "lucien-prime"')
    p.add_argument("--session-id", default=None,
                   help="session id (GPT-NEW-004: parent-generated by "
                        "/api/session/start and passed here so launcher + runner "
                        "share ONE id). Omitted on a standalone run — the runner "
                        "generates one and also owns the launch fields.")
    p.add_argument("--model", default=None,
                   help='single-segment model handle. Ignored if --schedule is '
                        'given. Required (along with --turns) if --schedule '
                        'is not provided.')
    p.add_argument("--turns", default=None, type=int,
                   help="single-segment turn budget. Ignored if --schedule is "
                        "given. Required (along with --model) if --schedule "
                        "is not provided.")
    p.add_argument("--schedule", default=None,
                   help='JSON list of segments, e.g. '
                        '\'[{"model":"X","turns":2},{"model":"Y","turns":10}]\'. '
                        'If provided, --model and --turns are ignored. '
                        'Each segment requires model + turns; optional fields: '
                        'role, label, instructions, tool_policy, budget. '
                        'CLI/manual use only: the Hearth passes the schedule '
                        'via --launch-stdin so a segment\'s instructions '
                        'never land on argv (O3-08).')
    p.add_argument("--prompt", default=None,
                   help="opening prompt text for the session. The Hearth passes "
                        "it via --prompt-stdin so it never lands on argv "
                        "(/proc/<pid>/cmdline); --prompt stays for CLI/manual use.")
    p.add_argument("--prompt-stdin", action="store_true",
                   help="read the opening prompt from stdin (keeps it off "
                        "/proc/<pid>/cmdline — SEC-002 hygiene, BUG-57)")
    p.add_argument("--launch-stdin", action="store_true",
                   help="read the schedule AND the opening prompt from stdin "
                        "as one JSON object {\"v\":1,\"schedule\":[...],"
                        "\"prompt\":\"...\"} (keeps both off "
                        "/proc/<pid>/cmdline — O3-08). Not combined with "
                        "--schedule, --model, --turns, --prompt or "
                        "--prompt-stdin.")
    p.add_argument("--audio-off", action=argparse.BooleanOptionalAction,
                   default=True,
                   help="audio off (default) for autonomous sessions; "
                        "--no-audio-off to override")
    p.add_argument("--dry-run", action="store_true",
                   help="print what the runner would do; make no API calls and "
                        "write no files")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    _ENTRY["being"] = args.being

    # O3-08: the Hearth feeds the schedule and the opening prompt together on
    # stdin, so neither rides argv. Read first, before any gate or lock.
    schedule = None
    if args.launch_stdin:
        if (args.schedule or args.model or args.turns is not None
                or args.prompt is not None or args.prompt_stdin):
            die("--launch-stdin carries the schedule and the opening prompt; "
                "give none of --schedule, --model, --turns, --prompt, "
                "--prompt-stdin with it")
        schedule, prompt = read_launch_stdin()
    # BUG-57: the Hearth feeds the opening prompt via stdin so it never rides
    # argv (/proc/<pid>/cmdline). --prompt stays for CLI/manual use. A prompt
    # that begins with '-' is now harmless (stdin isn't argv-parsed).
    elif args.prompt_stdin:
        prompt = sys.stdin.read()
    elif args.prompt is not None:
        prompt = args.prompt
    else:
        die("must provide --prompt, --prompt-stdin or --launch-stdin")

    # Normalize: --launch-stdin already gave the schedule; else --schedule
    # wins; otherwise build a one-segment schedule from --model + --turns.
    if schedule is not None:
        pass
    elif args.schedule:
        schedule = validate_schedule(args.schedule)
    else:
        if not args.model or args.turns is None:
            die("must provide either --schedule or both --model and --turns")
        if args.turns < 1:
            die(f"--turns must be >= 1 (got {args.turns})")
        schedule = [{"model": args.model, "turns": args.turns}]

    # Hard gates run BEFORE any side-effecting Letta call (preflight's B3
    # rewrites session_control.json, B4 swaps the model, B5 patches
    # temporal_anchor). Any failure here must mean nothing has changed.
    try:
        cfg = being_config.load(args.being)
    except FileNotFoundError as e:
        die(str(e))
    except ValueError as e:
        die(str(e))
    if cfg.get("status") == "archived":
        print(
            f"Error: Cannot run session against archived being {args.being}.",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)
    capability_gate(args.being, args.dry_run)

    client = None if args.dry_run else make_client()
    _ENTRY["stage"] = "session_preflight"
    ctx = preflight(client, args.being, schedule, prompt, args.dry_run,
                    session_id=args.session_id)
    _ENTRY["stage"] = "session_turns"
    run_session(client, ctx, args.being, schedule, prompt, args.dry_run)


def entry(argv: list[str] | None = None) -> int:
    """OCT-04: the worker's entry point. /api/session/start captures this
    process's stdout+stderr into the being's Memory/session_run_<id>.log, so an
    exception must never reach Python's traceback printer (its last line is
    the exception's own text — an SDK error quotes the response body). Any
    escape is ONE bounded line (stage, being, type, stack, ref) and exit 1;
    the raw detail only with HEARTH_RAW_ERROR_DIAGNOSTICS (.env.letta wins,
    else this process's environment). The lease release, the model_swap_failed
    marker and "no turn after a failed preflight" happen before it is reached."""
    return error_surface.worker_entry(lambda: main(argv), context=_ENTRY,
                                      env_file=ENV_FILE)


if __name__ == "__main__":
    sys.exit(entry())
