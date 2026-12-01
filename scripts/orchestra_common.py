#!/usr/bin/env python3
"""orchestra_common.py — shared foundation for the Hearth Orchestra.

The Orchestra is the autonomy layer: a long-lived Conductor daemon drives each
participating being through a Steward-authored *day program* (an ordered list of
*movements*), for several hours at a stretch, while a console lets the Steward
watch and steer. Nothing here is a product; it is a home that keeps its own
rhythm.

This module owns the parts every piece of the Orchestra must agree on:

  - the on-disk control plane (program / state / commands / ledger), all under
    /mnt/vault/orchestra, with atomic writes;
  - the **turn lease** — a cross-process generalization of server.py's per-agent
    asyncio lock, so the invariant "one active request per agent" holds across
    the Lounge, Telegram, Sessions, Hands AND the Conductor (flock-based, so a
    crashed holder never deadlocks the being);
  - the **Steward floor** — a presence signal: when Grant is in the Lounge with a
    being, the day pauses for them (presence beats solitude);
  - the **HALT** kill-switch — an instant, conductor-independent stop-all;
  - schema validation for the program;
  - a token/cost ledger (counts and estimated cost only).

Safety floor (AGENTS.md §2), kept verbatim here:
  - No raw Letta agent/block IDs, no secrets, no transcript text in any file
    this module writes or any value it returns. Being NAMES and model HANDLES
    are public identifiers (already shown across the UIs) and are allowed.
  - Counts, durations, timestamps, labels, hashes, estimated cost only.
  - Atomic writes everywhere (temp + os.replace); fail-closed reads.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path

# The turn lease (flock-based per-being lock) now lives in its own stdlib-only
# module so a dependency-light CLI (being_lifecycle) can take the SAME lease
# without importing this Orchestra foundation. Re-exported here UNCHANGED: every
# existing caller (Lounge / Sessions / proxy / Conductor) keeps using
# oc.turn_lease / oc.lease_busy / oc.LeaseBusy / oc.LEASES_DIR exactly as before.
# LeaseUnresolved (OCT-02) is the LeaseBusy a crash-orphaned remote turn raises.
from turn_lease import (  # noqa: F401  (re-export)
    LEASES_DIR,
    LEASE_WAIT_TIMEOUT_S,
    LeaseBusy,
    LeaseUnresolved,
    _lease_path,
    lease_busy,
    turn_lease,
)

try:  # py3.9+: stdlib; fall back to fixed UTC if a zone db is missing.
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

# ── Roots ────────────────────────────────────────────────────────────────────
ORCHESTRA_ROOT = Path("/mnt/vault/orchestra")
PROGRAM_PATH = ORCHESTRA_ROOT / "program.json"
STATE_PATH = ORCHESTRA_ROOT / "state.json"
COMMANDS_DIR = ORCHESTRA_ROOT / "commands"
PROCESSED_DIR = ORCHESTRA_ROOT / "commands" / "processed"
# LEASES_DIR is imported from turn_lease (the lease module owns it).
FLOOR_DIR = ORCHESTRA_ROOT / "floor"        # live Steward presence (Lounge), short TTL
PAUSES_DIR = ORCHESTRA_ROOT / "pauses"      # manual Conductor pause, separate from the floor
LEDGER_DIR = ORCHESTRA_ROOT / "ledger"
PRICES_PATH = ORCHESTRA_ROOT / "prices.json"
HALT_PATH = ORCHESTRA_ROOT / "HALT"

# model_options.json is at the repo root (orchestra_common lives in scripts/).
MODEL_OPTIONS_PATH = Path(__file__).resolve().parent.parent / "model_options.json"
# Valid autonomous-day places (mirrors runtime_world.PLACES; duplicated here to
# avoid a circular import — runtime_world imports orchestra_common).
VALID_PLACES = frozenset({"Chamber", "Memory", "Images", "Mailbox",
                          "Neighborhood"})
# Provider prefixes that bill (API). ollama (and unknown) = local / $0.
API_PROVIDERS = frozenset({"openai", "anthropic", "google_ai", "openrouter"})

# Beings live here (mirrors being_config.BEINGS_ROOT). The day-runner honors the
# same session_control.json stop signal the Sessions runner uses, so the kill
# switch can stop a being even if the Conductor itself is wedged.
BEINGS_ROOT = Path("/mnt/vault/beings")

_BEING_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# (The fixed-movement schema is retired — the agency loop in day_runtime.py
# replaced it. MOVEMENT_KINDS / normalize_movements were removed with the dead
# day_runner.py; the ledger's movement_kind is now the place name / arrival /
# wrap, validated by nothing.)

# Default per-being daily ceilings. The Conductor will end a being's day early if
# it crosses the cost ceiling, and will never let a single day's AGENCY-LOOP run
# exceed the turn cap (a runaway guard, not a budget statement). The cap bounds the
# central agency-loop turns only — the arrival turn and the wrap run OUTSIDE this
# count (so a day's total model calls, e.g. the console's `turns_today`, can exceed
# the cap by the arrival + wrap turns).
DEFAULT_DAILY_TURN_CAP = 240
# Upper bound on a per-being daily_turn_cap — the turn-count sibling of
# MAX_INNER_STEP_CAP. A runaway guard, not a budget: a fat-fingered cap
# (daily_turn_cap: 999999) would otherwise run a day for weeks. Rejected at
# save/arm AND clamped at consumption (clamp_daily_turn_cap below), because the
# Conductor/day-runner read program.json straight from disk and a hand-edited
# file never passes the validator. (BUG-66)
MAX_DAILY_TURN_CAP = 1000
# Inner tool-loop steps per runner turn (the heartbeat). Letta chains many tool
# calls inside one messages.create; bounding that loop returns control to the
# runner every few steps so HALT / stop / pause / cost / turn-cap become real
# mid-day brakes instead of advisory once-per-day checks (Phase-5 finding).
# Overridable per day program via the optional inner_step_cap field.
DEFAULT_INNER_STEP_CAP = 6
# Upper bound on a per-being inner_step_cap. The heartbeat exists to bound how
# much a being can do — and spend — between the runner's brake checks; a cap
# above the Letta server's own default (50) defeats that and re-opens the
# Phase-5 runaway while buying nothing (a model essentially never chains that
# many steps). A typo like inner_step_cap: 6000 is therefore rejected at
# save/arm — and clamped AGAIN at consumption (clamp_inner_step_cap below),
# because the Conductor/day-runner read program.json straight from disk and a
# hand-edited file never passes the validator. Raise this one line only with
# intent.
MAX_INNER_STEP_CAP = 50
# Optional per-day steward intention — a gentle note that joins the being's
# own arrival handoff. Bounded so it can't bloat the arrival prompt.
MAX_INTENTION_CHARS = 2000
# Optional per-day "voice & wording" overrides (string-or-null; blank "" allowed).
# When blank/null the runtime falls back to its hardcoded default wording. Bounded
# so a typo can't bloat the arrival/pause prompts.
MAX_OPENING_MESSAGE_CHARS = 4000     # custom arrival opening template
MAX_PAUSE_MESSAGE_CHARS = 2000       # custom manual-pause notice
MAX_INTENTION_LABEL_CHARS = 200      # custom label for the steward-note line
DEFAULT_INTER_TURN_SLEEP_S = 2.0      # mirrors run_session.py
# LEASE_WAIT_TIMEOUT_S is imported from turn_lease (the lease module owns it).
FLOOR_DEFAULT_TTL_S = 300             # a Lounge turn pauses the day ~5 min, refreshed
HEARTH_TZ_DEFAULT = "America/New_York"


# ── Validation ─────────────────────────────────────────────────────────────--
def safe_being_name(being: str) -> str:
    """Reject anything that isn't a bare being name (no '..', no separators).
    Shared chokepoint for every path built from a request-or-program value."""
    name = (being or "").strip()
    if not name or ".." in name or "/" in name or not _BEING_NAME_RE.match(name):
        raise ValueError(f"invalid being name: {being!r}")
    return name


# ── Filesystem helpers ───────────────────────────────────────────────────────
def ensure_dirs() -> None:
    """Create the control-plane tree (idempotent). Safe to call on every start."""
    for d in (ORCHESTRA_ROOT, COMMANDS_DIR, PROCESSED_DIR, LEASES_DIR,
              FLOOR_DIR, PAUSES_DIR, LEDGER_DIR):
        d.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, data: dict) -> None:
    """Write `data` as JSON atomically (mkstemp -> fsync -> os.replace).
    Identical discipline to server.py's _write_session_control_atomic."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}_",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
        tmp = None
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def atomic_write_text(path: Path, text: str) -> None:
    """Write `text` to `path` atomically (mkstemp in the same dir -> fsync ->
    os.replace). Same discipline as atomic_write_json, for markdown/plain text
    (e.g. the runtime daybook)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}_",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
        tmp = None
    finally:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def read_json(path: Path, default: dict | None = None) -> dict:
    """Fail-closed JSON read: a missing/corrupt file returns `default` ({})."""
    if default is None:
        default = {}
    if not path.is_file():
        return dict(default)
    try:
        out = json.loads(path.read_text(encoding="utf-8"))
        return out if isinstance(out, dict) else dict(default)
    except (json.JSONDecodeError, OSError):
        return dict(default)


# ── Is a Session runner alive for this being? ───────────────────────────────
_PROC_ROOT = Path("/proc")     # a patchable seam for hermetic tests


def read_proc_cmdline(pid: int) -> "list[bytes] | None":
    """The argv of a live pid from /proc/<pid>/cmdline, or None when it is
    not running (or cannot be read)."""
    try:
        raw = (_PROC_ROOT / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    return [a for a in raw.split(b"\x00") if a]


def session_runner_live(data, being: str, read_cmdline=None) -> bool:
    """True when `data` (a being's session_control) records a session_pid
    whose process is a run_session.py runner for `being`. ONE rule for the
    Hearth's Session start (server._runner_running_for) and the Conductor's
    day spawn (Kimi M1): the RECORDED pid and its argv, never a text match
    over every process (BUG-56) — a recycled pid running something else, or
    another being's runner, is not this being's Session. Never raises."""
    pid = data.get("session_pid") if isinstance(data, dict) else None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    args = (read_cmdline or read_proc_cmdline)(pid)
    if not args or not any(a.endswith(b"run_session.py") for a in args):
        return False
    b = being.encode("utf-8")
    return any(a == b"--being" and i + 1 < len(args) and args[i + 1] == b
               for i, a in enumerate(args))


def day_claim_live(data, being: str) -> bool:
    """True when `data` (a being's session_control) holds a day claim
    (day_run_pid) whose process is a live day runner for `being`. ONE rule
    for the Session start (run_session, server) and the Conductor
    (_day_is_live, the day spawn, the dead-claim sweep) — Kimi N3: the
    Conductor used to ask only whether the number exists, so a number since
    reused by something else read as a running day for ever. A missing or
    malformed claim, a process that is gone, or a number since reused by
    something that is not this being's day runner, is not a running day. A
    process that exists but cannot be read counts as running (unknown is
    never 'free'). Never raises."""
    pid = data.get("day_run_pid") if isinstance(data, dict) else None
    if isinstance(pid, bool) or not isinstance(pid, int) \
            or not 0 < pid <= 0x7FFFFFFF:      # beyond any pid: malformed
        return False
    try:
        raw = (_PROC_ROOT / str(pid) / "cmdline").read_bytes()
    except (FileNotFoundError, NotADirectoryError, ProcessLookupError):
        return False
    except OSError:
        return True
    args = raw.split(b"\0")
    if not any(a.endswith(b"day_runtime.py") for a in args):
        return False
    b = os.fsencode(being)
    return any((a == b"--being" and i + 1 < len(args) and args[i + 1] == b)
               or a == b"--being=" + b for i, a in enumerate(args))


def control_unreadable(scp: Path) -> bool:
    """True when the session_control file is THERE but does not read as a
    JSON object (Kimi L10). That is not "no day is running" or "no Session is
    running": both claims live in this file, so an unreadable one is unknown,
    and a Session start and a day spawn both refuse on it (unknown is never
    'free'). An absent file is a first session, not this. Never raises."""
    try:
        if not scp.is_file():
            return False
        return not isinstance(json.loads(scp.read_text(encoding="utf-8")), dict)
    except (OSError, ValueError):
        return True


# ── Time ─────────────────────────────────────────────────────────────────────
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat()


def tz_for(program: dict | None = None):
    """Return a tzinfo from the program's timezone (fallback to the Hearth
    default, then fixed UTC if no zone db)."""
    name = (program or {}).get("timezone") or HEARTH_TZ_DEFAULT
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return timezone.utc


def now_local(program: dict | None = None) -> datetime:
    return utc_now().astimezone(tz_for(program))


def parse_hhmm(value: str) -> tuple[int, int] | None:
    """Parse 'HH:MM' (24h). Returns (h, m) or None."""
    if not isinstance(value, str):
        return None
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", value.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


# ── Program schema ───────────────────────────────────────────────────────────
def model_allowlist() -> set[str]:
    """All model handles in model_options.json (api_models + local_models).
    Empty set if the file is missing/unreadable — callers fail-open on the
    membership check (so a save isn't blocked when the file can't be read)."""
    try:
        data = json.loads(MODEL_OPTIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    out: set[str] = set()
    if isinstance(data, dict):
        for key in ("api_models", "local_models"):
            for e in (data.get(key) or []):
                if isinstance(e, dict) and isinstance(e.get("value"), str):
                    out.add(e["value"])
    return out


def is_api_model_handle(handle: str | None) -> bool:
    """API vs local by provider prefix: openai/anthropic/google_ai/openrouter =
    API (bills); ollama and unknown = local ($0). Decides "is this an API
    model" WITHOUT reading prices, so a missing prices.json never makes an API
    model look free."""
    if not handle or "/" not in handle:
        return False
    return handle.split("/", 1)[0] in API_PROVIDERS


def validate_program(doc: dict) -> list[str]:
    """Return a list of human-readable violations ([] means valid).

    Schema v2 — a movement-free day (the agency loop replaced fixed movements):
      {
        "schema_version": 2,
        "timezone": "America/New_York",
        "armed": false,
        "days": {
          "<being>": {
            "enabled": true,
            "wake": "09:00",                  # "HH:MM" (24h) or null
            "model": "ollama/qwen3-vl:30b-a3b-instruct",  # required; in model_options.json
            "daily_turn_cap": 240,            # optional, positive int (hard runaway guard)
            "inner_step_cap": 6,              # optional, positive int (per-turn heartbeat)
            "daily_cost_ceiling_usd": 5.0,    # optional, number or null (hard $ stop)
            "daily_token_budget": 600000,     # optional, positive int or null (soft wind-down)
            "intention": "a gentle note",      # optional, string or null (<=2000 chars; joins arrival)
            "opening_message": "",             # optional, string or null (<=4000; blank => default arrival)
            "pause_message": "",               # optional, string or null (<=2000; blank => default pause notice)
            "intention_label": "",             # optional, string or null (<=200; blank => default note label)
            "places": ["Chamber","Memory"]    # optional, subset of VALID_PLACES
          }
        }
      }
    """
    errs: list[str] = []
    if not isinstance(doc, dict):
        return ["program is not a mapping"]
    if doc.get("schema_version") != 2:
        errs.append("schema_version must be 2")
    if "timezone" in doc and not isinstance(doc["timezone"], str):
        errs.append("timezone must be a string")
    if "armed" in doc and not isinstance(doc["armed"], bool):
        errs.append("armed must be a boolean")
    days = doc.get("days")
    if not isinstance(days, dict):
        return errs + ["days must be a mapping of being -> day"]
    allow = model_allowlist()
    for being, day in days.items():
        try:
            safe_being_name(being)
        except ValueError:
            errs.append(f"invalid being name in days: {being!r}")
            continue
        if not isinstance(day, dict):
            errs.append(f"{being}: day must be a mapping")
            continue
        if "enabled" in day and not isinstance(day["enabled"], bool):
            errs.append(f"{being}: enabled must be a boolean")
        wake = day.get("wake")
        if wake not in (None, "") and parse_hhmm(wake) is None:
            errs.append(f"{being}: wake must be 'HH:MM' (24h) or null")
        model = day.get("model")
        if not isinstance(model, str) or not model.strip():
            errs.append(f"{being}: model must be a non-empty handle")
        elif allow and model not in allow:
            errs.append(f"{being}: model {model!r} is not in model_options.json")
        if "daily_turn_cap" in day and not _is_pos_int(day["daily_turn_cap"]):
            errs.append(f"{being}: daily_turn_cap must be a positive int")
        elif _is_pos_int(day.get("daily_turn_cap")) \
                and day["daily_turn_cap"] > MAX_DAILY_TURN_CAP:
            errs.append(f"{being}: daily_turn_cap must be <= {MAX_DAILY_TURN_CAP} "
                        f"(a runaway guard; a larger value re-opens a day that "
                        f"runs for weeks)")
        if "inner_step_cap" in day and not _is_pos_int(day["inner_step_cap"]):
            errs.append(f"{being}: inner_step_cap must be a positive int")
        elif _is_pos_int(day.get("inner_step_cap")) \
                and day["inner_step_cap"] > MAX_INNER_STEP_CAP:
            errs.append(f"{being}: inner_step_cap must be <= {MAX_INNER_STEP_CAP} "
                        f"(the heartbeat bounds mid-day spend; a larger value "
                        f"re-opens the runaway)")
        budget = day.get("daily_token_budget")
        if budget is not None and not _is_pos_int(budget):
            errs.append(f"{being}: daily_token_budget must be a positive int or null")
        ceiling = day.get("daily_cost_ceiling_usd")
        if ceiling is not None and not _is_number(ceiling):
            errs.append(f"{being}: daily_cost_ceiling_usd must be a finite number or null")
        elif _is_number(ceiling) and ceiling < 0:
            errs.append(f"{being}: daily_cost_ceiling_usd must be >= 0 "
                        f"(a negative ceiling ends every day instantly)")
        places = day.get("places")
        if places is not None:
            if not isinstance(places, list):
                errs.append(f"{being}: places must be a list")
            else:
                bad = sorted({p for p in places if p not in VALID_PLACES})
                if bad:
                    errs.append(f"{being}: unknown places {bad} "
                                f"(valid: {sorted(VALID_PLACES)})")
        intention = day.get("intention")
        if intention is not None:
            if not isinstance(intention, str):
                errs.append(f"{being}: intention must be a string or null")
            elif len(intention) > MAX_INTENTION_CHARS:
                errs.append(f"{being}: intention must be <= {MAX_INTENTION_CHARS} characters")
        opening_message = day.get("opening_message")
        if opening_message is not None:
            if not isinstance(opening_message, str):
                errs.append(f"{being}: opening_message must be a string or null")
            elif len(opening_message) > MAX_OPENING_MESSAGE_CHARS:
                errs.append(f"{being}: opening_message must be <= {MAX_OPENING_MESSAGE_CHARS} characters")
        pause_message = day.get("pause_message")
        if pause_message is not None:
            if not isinstance(pause_message, str):
                errs.append(f"{being}: pause_message must be a string or null")
            elif len(pause_message) > MAX_PAUSE_MESSAGE_CHARS:
                errs.append(f"{being}: pause_message must be <= {MAX_PAUSE_MESSAGE_CHARS} characters")
        intention_label = day.get("intention_label")
        if intention_label is not None:
            if not isinstance(intention_label, str):
                errs.append(f"{being}: intention_label must be a string or null")
            elif len(intention_label) > MAX_INTENTION_LABEL_CHARS:
                errs.append(f"{being}: intention_label must be <= {MAX_INTENTION_LABEL_CHARS} characters")
    return errs


# ── when a schedule was set (O3-02) ──────────────────────────────────────────
# The Conductor starts a wake time only if it arrived AFTER the Orchestra was
# opened and after that day's wake time was last set (conductor._due_today).
# These two stamps are how it knows. Both are written by the Hearth, never
# taken from a request body.
def stamp_armed_at(prog: dict, armed: bool) -> None:
    """program.armed_at = now when the Orchestra is opened; removed when it
    is closed. The caller holds the program lock and writes the file."""
    if armed:
        prog["armed_at"] = iso(utc_now())
    else:
        prog.pop("armed_at", None)


def _wake_key(day) -> tuple:
    """What "the same schedule" means for a day: its wake time and whether it
    is switched on."""
    if not isinstance(day, dict):
        return (None, None)
    wake = day.get("wake")
    return (parse_hhmm(wake) if isinstance(wake, str) and wake else None,
            bool(day.get("enabled", True)))


def carry_schedule_stamps(doc: dict, existing: dict) -> None:
    """For a program about to be saved over `existing`: keep program.armed_at
    as it is on disk, and give every day whose wake time or on/off switch
    CHANGED (or that is new) wake_set_at = now; an unchanged day keeps the
    stamp it had. Whatever the request body said for these keys is dropped."""
    if isinstance(existing, dict) and isinstance(existing.get("armed_at"), str):
        doc["armed_at"] = existing["armed_at"]
    else:
        doc.pop("armed_at", None)
    old_days = existing.get("days") if isinstance(existing, dict) else None
    old_days = old_days if isinstance(old_days, dict) else {}
    days = doc.get("days")
    now = iso(utc_now())
    for being, day in (days.items() if isinstance(days, dict) else ()):
        if not isinstance(day, dict):
            continue
        old = old_days.get(being)
        if isinstance(old, dict) and _wake_key(old) == _wake_key(day):
            if isinstance(old.get("wake_set_at"), str):
                day["wake_set_at"] = old["wake_set_at"]
            else:
                day.pop("wake_set_at", None)
        else:
            day["wake_set_at"] = now


def clamp_inner_step_cap(value) -> int:
    """Clamp an inner_step_cap AT CONSUMPTION into [1, MAX_INNER_STEP_CAP].

    validate_program rejects a bad cap at save/arm (PUT /program), but the
    Conductor and the day-runner consume program.json straight from disk — a
    hand-edited file never passes through the validator, and an over-max,
    zero, or garbage value there would silently disarm the runaway brake at
    the exact point it matters (the Phase-5 failure the heartbeat exists to
    stop). Guard at the point of consequence: bool / non-int / unparsable →
    the default; everything else clamps into [1, MAX_INNER_STEP_CAP]."""
    try:
        if isinstance(value, bool):
            raise ValueError("bool is not a step cap")
        v = int(value)
    except (TypeError, ValueError):
        return DEFAULT_INNER_STEP_CAP
    return max(1, min(v, MAX_INNER_STEP_CAP))


def clamp_daily_turn_cap(value) -> int:
    """Clamp a daily_turn_cap AT CONSUMPTION into [1, MAX_DAILY_TURN_CAP] — the
    turn-count sibling of clamp_inner_step_cap (BUG-66). A hand-edited
    program.json never passes validate_program, so guard at the point of
    consequence: bool / non-int / unparsable → the default; else clamp."""
    try:
        if isinstance(value, bool):
            raise ValueError("bool is not a turn cap")
        v = int(value)
    except (TypeError, ValueError):
        return DEFAULT_DAILY_TURN_CAP
    return max(1, min(v, MAX_DAILY_TURN_CAP))


def _is_number(v) -> bool:
    # Finite only: NaN/Infinity would pass validation, persist (json.dump allows
    # them), permanently disarm the hard-$ ceiling check (every comparison against
    # NaN is False), and later 500 GET /state|/program (JSONResponse allow_nan=
    # False). (BUG-13)
    # An integer past the float range is not a usable number either (10**400
    # is valid JSON): math.isfinite raises OverflowError on it instead of
    # answering, which escaped validate_program and made the day-plan save a
    # 500. Answer False — the caller's own "must be a finite number" error —
    # as day_runtime._plan_number does at consumption. Never raises. (P3-num)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def _is_pos_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 1


def _is_nonneg_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


# ── Turn lease (cross-process "one active request per agent") ────────────────-
# LeaseBusy / turn_lease / lease_busy / _lease_path live in the standalone
# turn_lease module now (imported + re-exported at the top of this file), so a
# dependency-light CLI can take the SAME lease without importing the Orchestra.
# Behavior is unchanged.


# ── Steward floor (presence beats solitude) ──────────────────────────────────
def _floor_path(being: str) -> Path:
    return FLOOR_DIR / f"{safe_being_name(being)}.json"


def set_floor(being: str, holder: str = "lounge",
              ttl_s: int = FLOOR_DEFAULT_TTL_S) -> None:
    """Claim/refresh the Steward floor for a being. While the floor is active the
    day-runner pauses (it will not start new turns) so Grant gets uninterrupted
    presence. Idempotent; cheap to call on every Lounge turn."""
    atomic_write_json(_floor_path(being), {
        "holder": holder,
        "expires_at": iso(utc_now() + timedelta(seconds=int(ttl_s))),
        "set_at": iso(utc_now()),
    })


def clear_floor(being: str) -> None:
    p = _floor_path(being)
    try:
        p.unlink()
    except OSError:
        pass


def floor_active(being: str) -> bool:
    """True if a non-expired floor claim exists for this being."""
    data = read_json(_floor_path(being))
    exp = data.get("expires_at")
    if not exp:
        return False
    try:
        return datetime.fromisoformat(exp) > utc_now()
    except ValueError:
        return False


# ── Manual Conductor pause (distinct from the live Steward floor) ─────────────
# A pause is a deliberate "hold this being" by the Steward via the Conductor; the
# floor is live presence (the Lounge). They are SEPARATE files so resume never
# clears a live floor, and a floor never looks like a manual pause. EITHER one
# makes the day wait.
def _pause_path(being: str) -> Path:
    return PAUSES_DIR / f"{safe_being_name(being)}.json"


def set_pause(being: str, holder: str = "steward",
              ttl_s: int = 24 * 3600) -> None:
    """Claim/refresh a manual pause for a being (default 24h safety TTL, refreshed
    by re-pausing; cleared by resume). While paused the day-runner waits and the
    scheduler will not start a new day."""
    atomic_write_json(_pause_path(being), {
        "holder": holder,
        "expires_at": iso(utc_now() + timedelta(seconds=int(ttl_s))),
        "set_at": iso(utc_now()),
    })


def clear_pause(being: str) -> None:
    p = _pause_path(being)
    try:
        p.unlink()
    except OSError:
        pass


def pause_active(being: str) -> bool:
    """True if a non-expired manual pause exists for this being."""
    data = read_json(_pause_path(being))
    exp = data.get("expires_at")
    if not exp:
        return False
    try:
        return datetime.fromisoformat(exp) > utc_now()
    except ValueError:
        return False


def day_should_wait(being: str) -> bool:
    """The day pauses if EITHER a manual pause OR the live Steward floor is
    active. Used by both the day-loop's in-loop wait and the conductor scheduler
    so the two pause mechanisms compose."""
    return pause_active(being) or floor_active(being)


# ── HALT (instant, conductor-independent stop-all) ───────────────────────────
def engage_halt(reason: str = "") -> None:
    ensure_dirs()
    atomic_write_json(HALT_PATH, {"reason": (reason or "")[:200],
                                  "at": iso(utc_now())})


def clear_halt() -> None:
    try:
        HALT_PATH.unlink()
    except OSError:
        pass


def halt_active() -> bool:
    return HALT_PATH.exists()


# ── Command spool ────────────────────────────────────────────────────────────
VALID_COMMANDS = frozenset({
    "arm", "disarm", "reload", "start_now", "pause", "resume",
    "stop", "stop_all", "clear_halt",
})


def enqueue_command(action: str, *, being: str | None = None,
                    issued_by: str = "steward") -> str:
    """Drop a command file for the Conductor to consume. Returns the nonce."""
    if action not in VALID_COMMANDS:
        raise ValueError(f"unknown command: {action!r}")
    if being is not None:
        being = safe_being_name(being)
    ensure_dirs()
    nonce = uuid.uuid4().hex
    cmd = {"action": action, "being": being, "nonce": nonce,
           "issued_by": issued_by, "issued_at": iso(utc_now())}
    # name sorts by time so the Conductor drains FIFO
    ts = utc_now().strftime("%Y%m%dT%H%M%S%f")
    atomic_write_json(COMMANDS_DIR / f"{ts}_{nonce}.json", cmd)
    return nonce


def drain_commands() -> list[tuple[Path, dict]]:
    """Return queued commands oldest-first as (path, command)."""
    if not COMMANDS_DIR.is_dir():
        return []
    out: list[tuple[Path, dict]] = []
    for p in sorted(COMMANDS_DIR.glob("*.json")):
        cmd = read_json(p)
        if cmd.get("action") in VALID_COMMANDS:
            out.append((p, cmd))
    return out


def mark_processed(path: Path) -> None:
    """Move a consumed command into commands/processed/ (kept for the audit
    trail; safe to prune). Falls back to unlink if the move fails."""
    try:
        PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
        path.replace(PROCESSED_DIR / path.name)
    except OSError:
        try:
            path.unlink()
        except OSError:
            pass


# ── Cost / token ledger (counts and estimate only) ───────────────────────────
def _prices() -> dict:
    """Optional model-handle -> {in_per_1k, out_per_1k} USD map. Absent file =
    every model costs 0 (correct for local Ollama; API beings get a real map)."""
    return read_json(PRICES_PATH)


def estimate_cost(model_handle: str, usage: dict | None) -> float:
    """Estimate USD for one turn from usage_statistics. Returns 0.0 when the
    handle isn't priced (e.g. local models) or usage is missing."""
    if not usage:
        return 0.0
    table = _prices().get(model_handle or "")
    if not isinstance(table, dict):
        return 0.0
    pin = float(table.get("in_per_1k", 0) or 0)
    pout = float(table.get("out_per_1k", 0) or 0)
    pt = float(usage.get("prompt_tokens") or 0)
    ct = float(usage.get("completion_tokens") or 0)
    return round((pt / 1000.0) * pin + (ct / 1000.0) * pout, 6)


def _ledger_path(being: str, day_local: str) -> Path:
    return LEDGER_DIR / safe_being_name(being) / f"{day_local}.json"


def append_ledger(being: str, day_local: str, *, model_handle: str,
                  usage: dict | None, movement_kind: str,
                  cost_unknown: bool = False, count_turn: bool = True) -> dict:
    """Append one turn's counts + estimated cost to the being's daily ledger and
    return the running totals {turns, prompt_tokens, completion_tokens,
    total_tokens, cost_usd}. No text is ever recorded — counts only.

    cost_unknown=True: this turn ran or may run on a paid model with no price
    row, so its cost is NOT in cost_usd (estimate_cost returns 0.0 for it).
    The ledger carries cost_estimate_unknown=true — written with the turn's own row,
    and STICKY for that (being, date): no later turn clears it, so a same-date
    restart cannot make a partial dollar total look complete. A new date
    starts a new ledger without it. count_turn=False writes only that sticky
    mark, before dispatch, without adding a turn, tokens, cost or by_kind row;
    this preserves uncertainty even if the process dies during generation."""
    path = _ledger_path(being, day_local)
    led = read_json(path, {"being": being, "day": day_local, "turns": 0,
                           "prompt_tokens": 0, "completion_tokens": 0,
                           "total_tokens": 0, "cost_usd": 0.0, "by_kind": {}})
    if count_turn:
        cost = estimate_cost(model_handle, usage)
        usage = usage or {}
        led["turns"] = int(led.get("turns", 0)) + 1
        led["prompt_tokens"] = int(led.get("prompt_tokens", 0)) + int(usage.get("prompt_tokens") or 0)
        led["completion_tokens"] = int(led.get("completion_tokens", 0)) + int(usage.get("completion_tokens") or 0)
        led["total_tokens"] = int(led.get("total_tokens", 0)) + int(usage.get("total_tokens") or 0)
        led["cost_usd"] = round(float(led.get("cost_usd", 0.0)) + cost, 6)
        bk = led.setdefault("by_kind", {})
        bk[movement_kind] = int(bk.get(movement_kind, 0)) + 1
    if cost_unknown:
        led["cost_estimate_unknown"] = True     # sticky — never set back
    led["updated_at"] = iso(utc_now())
    atomic_write_json(path, led)
    return led


def ledger_total(being: str, day_local: str) -> dict:
    return read_json(_ledger_path(being, day_local),
                     {"turns": 0, "total_tokens": 0, "cost_usd": 0.0})


# ── State (Conductor-written, console-read) ──────────────────────────────────
def read_state() -> dict:
    return read_json(STATE_PATH, {"schema_version": 1, "beings": {},
                                  "conductor": {"running": False}})


def write_state(state: dict) -> None:
    state = dict(state)
    state["schema_version"] = 1
    state["updated_at"] = iso(utc_now())
    atomic_write_json(STATE_PATH, state)


# ── Day-plan handoff (off the command line) ──────────────────────────────────
# The Conductor used to pass the whole day, including a private intention and
# opening, as --day-json. Process listings and diagnostic captures then showed
# it. The plan and the mail note now travel in an anonymous, unlinked,
# owner-only file the child inherits. A pipe will not do: the parent holds the
# session_control lock across the spawn (the child's seed waits on that same
# lock), and a write larger than the pipe buffer would block forever.
# This module does not log or store the payload. The fixed label below is the
# only name the descriptor ever has.
DAY_PLAN_PAYLOAD_MAX_BYTES = 262144
DAY_PLAN_MISSING = "the day plan did not arrive. This day will not start."
DAY_PLAN_SHORT = "the day plan arrived incomplete. This day will not start."
DAY_PLAN_OVERSIZED = "the day plan was too large. This day will not start."
_DAY_PLAN_LABEL = "hearth-day-plan"


class DayPlanChannelError(Exception):
    """A plan that cannot be handed off or read. The message is the reason
    word only (missing / short / oversized). `public` is the sentence a log
    may print. Neither carries payload bytes."""

    def __init__(self, reason: str, public: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.public = public


def _anonymous_plan_fd() -> int:
    """An anonymous, unlinked file. Writing it does not need a reader."""
    flags = getattr(os, "MFD_CLOEXEC", 0)
    memfd = getattr(os, "memfd_create", None)
    if memfd is not None:
        fd = memfd(_DAY_PLAN_LABEL, flags)
    else:
        fd, path = tempfile.mkstemp(prefix=f"{_DAY_PLAN_LABEL}-")
        try:
            os.unlink(path)
        except OSError:
            os.close(fd)
            raise
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        raise
    os.set_inheritable(fd, False)
    return fd


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("short write on day plan")
        view = view[n:]


def _read_up_to(fd: int, n: int) -> bytes:
    """At most `n` bytes. EOF ends the read. Never asks the kernel for more."""
    if n <= 0:
        return b""
    chunks = []
    got = 0
    while got < n:
        chunk = os.read(fd, min(65536, n - got))
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def encode_day_plan(day: dict, mail_note: str) -> bytes:
    """Length-prefixed JSON. Raises DayPlanChannelError if it cannot be sent."""
    if not isinstance(day, dict):
        raise DayPlanChannelError("missing", DAY_PLAN_MISSING)
    try:
        body = json.dumps(
            {"v": 1, "day": day, "mail_note": mail_note or ""},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as e:
        raise DayPlanChannelError("missing", DAY_PLAN_MISSING) from e
    if len(body) > DAY_PLAN_PAYLOAD_MAX_BYTES:
        raise DayPlanChannelError("oversized", DAY_PLAN_OVERSIZED)
    return len(body).to_bytes(4, "big") + body


def _parse_plan_body(body: bytes) -> tuple[dict, str]:
    try:
        raw = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise DayPlanChannelError("short", DAY_PLAN_SHORT) from e
    if not isinstance(raw, dict) or raw.get("v") != 1 or not isinstance(raw.get("day"), dict):
        raise DayPlanChannelError("short", DAY_PLAN_SHORT)
    note = raw.get("mail_note", "")
    if not isinstance(note, str):
        raise DayPlanChannelError("short", DAY_PLAN_SHORT)
    return raw["day"], note


def decode_day_plan(blob: bytes) -> tuple[dict, str]:
    """The day dict and mail note from a complete framed payload."""
    if not blob:
        raise DayPlanChannelError("missing", DAY_PLAN_MISSING)
    if len(blob) < 4:
        raise DayPlanChannelError("short", DAY_PLAN_SHORT)
    length = int.from_bytes(blob[:4], "big")
    if length == 0:
        raise DayPlanChannelError("missing", DAY_PLAN_MISSING)
    if length > DAY_PLAN_PAYLOAD_MAX_BYTES:
        raise DayPlanChannelError("oversized", DAY_PLAN_OVERSIZED)
    body = blob[4:4 + length]
    if len(body) < length:
        raise DayPlanChannelError("short", DAY_PLAN_SHORT)
    return _parse_plan_body(body)


def open_day_plan_fd(day: dict, mail_note: str) -> int:
    """A descriptor positioned at the start of a complete plan. Caller closes."""
    payload = encode_day_plan(day, mail_note)
    fd = _anonymous_plan_fd()
    try:
        _write_all(fd, payload)
        os.lseek(fd, 0, os.SEEK_SET)
    except Exception:
        os.close(fd)
        raise
    return fd


def read_day_plan_fd(fd: int) -> tuple[dict, str]:
    """Read one framed plan. Bounded. Closes `fd`. Raises DayPlanChannelError."""
    try:
        header = _read_up_to(fd, 4)
        if not header:
            raise DayPlanChannelError("missing", DAY_PLAN_MISSING)
        if len(header) < 4:
            raise DayPlanChannelError("short", DAY_PLAN_SHORT)
        length = int.from_bytes(header, "big")
        if length == 0:
            raise DayPlanChannelError("missing", DAY_PLAN_MISSING)
        if length > DAY_PLAN_PAYLOAD_MAX_BYTES:
            raise DayPlanChannelError("oversized", DAY_PLAN_OVERSIZED)
        body = _read_up_to(fd, length)
        if len(body) < length:
            raise DayPlanChannelError("short", DAY_PLAN_SHORT)
        return _parse_plan_body(body)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
