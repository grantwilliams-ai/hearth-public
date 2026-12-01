"""
Hearth — audio and voice configuration.

Loads from .env (Hearth runtime env; copy from .env.example).
Falls back to environment variables already in the process.

Exports:
  PROFILES          — list of voice profile dicts (key, name, engine,
                      tts_url, voice, model) the Lounge offers
  LOUNGE_DEFAULT_VOICE — key of the Lounge's default voice profile, or None
  STT_URL           — Faster-Whisper / Speaches endpoint
  CACHE_MAX_ENTRIES — LRU audio cache size

Letta credentials and server host/port are NOT here; they live in
server.py which reads .env.letta directly.

Adapted from Cantor Voicebox config.py v0.1.0.
"""

import ipaddress
import json
import logging
import os
import urllib.parse
from pathlib import Path

log = logging.getLogger("hearth.config")

HERE = Path(__file__).resolve().parent


def _load_env() -> None:
    """Tiny .env loader — no python-dotenv dependency. Reads KEY=value
    lines, ignores comments, does not override pre-existing env vars."""
    env_path = HERE / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()


# ── Voice profiles ────────────────────────────────────────────────────────

def _load_profiles() -> list[dict]:
    """Load voice profiles from voice_profiles.json (gitignored, user-
    managed), falling back to voice_profiles.example.json (committed).
    Adapted from Cantor Voicebox config.py v0.1.0."""
    return _lounge_voices(_read_voice_file())[0]


def _read_voice_file() -> dict:
    """The voice file as written (the profile list and the two optional
    Lounge settings), or {} when there is no file."""
    primary = HERE / "voice_profiles.json"
    fallback = HERE / "voice_profiles.example.json"
    if primary.exists():
        source = primary
    elif fallback.exists():
        log.warning(
            "voice_profiles.json not found; using %s (example fallback)",
            fallback.name,
        )
        source = fallback
    else:
        log.warning(
            "no voice profiles file found (tried %s and %s); "
            "starting with empty profiles list",
            primary.name, fallback.name,
        )
        return {}
    data = json.loads(source.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _lounge_voices(data: dict) -> tuple[list[dict], str | None]:
    """(the profiles the Lounge offers, the key it selects by default).

    Two optional top-level settings in the voice file, both absent = exactly
    the behaviour before them (every profile offered, no default):

      "lounge_engine":  "piper"        offer only profiles of this engine. The
                                       others stay in the file, untouched, and
                                       are neither listed, probed nor called.
      "lounge_default": "piper_alloy"  the voice a being with no saved choice
                                       gets. It must be one of the offered
                                       profiles; anything else is no default.

    Nothing here falls back: an engine name that matches no profile offers no
    voice at all (never the other engine's), and says so in the log.
    """
    listed = data.get("profiles")
    profiles = [p for p in (listed if isinstance(listed, list) else [])
                if isinstance(p, dict) and p.get("key")]
    engine = data.get("lounge_engine")
    if isinstance(engine, str) and engine.strip():
        profiles = [p for p in profiles if p.get("engine") == engine.strip()]
        if not profiles:
            log.warning("lounge_engine is set but no voice profile has that "
                        "engine; the Lounge offers no voice")
    default = data.get("lounge_default")
    if not (isinstance(default, str) and default.strip()):
        return profiles, None
    default = default.strip()
    if not any(p["key"] == default for p in profiles):
        log.warning("lounge_default is not one of the offered voice profiles; "
                    "the Lounge has no default voice")
        return profiles, None
    return profiles, default


PROFILES, LOUNGE_DEFAULT_VOICE = _lounge_voices(_read_voice_file())


# ── Audio config ──────────────────────────────────────────────────────────

STT_URL: str = os.getenv("STT_URL", "http://localhost:8001")
CACHE_MAX_ENTRIES: int = int(os.getenv("CACHE_MAX_ENTRIES", "200"))


# ── Chat intake guard — GLOBAL DEFAULT for the large-input policy ───────────
#
# These two constants are the GLOBAL DEFAULT that the per-being large-input
# policy inherits from. A being's beings_root/<name>.yaml `large_input_policy`
# block (set via the Being Manager) overrides per-being; absent → these apply.
# Resolution + enforcement live in server.py /api/converse (Backend Step B),
# fail-safe back to these values. The Being Manager surfaces this as the
# "global default" (manage_router._global_input_policy reads them).
#
# Conservative single-turn char cap to keep a chat message well under Letta's
# context window and avoid compaction evicting it from live context (see AGENTS.md §6).
# This is the reference cap; it is window-sized per being at resolve time (a big-
# window model gets a proportionally larger cap).
MAX_TURN_CHARS: int = 32000
# Global large-input default. GUARD_ENABLED False → default Allow (exploration-
# friendly); True → default is LARGE_INPUT_DEFAULT_MODE at a window-sized
# MAX_TURN_CHARS. Per-being modes (allow / block / route_to_file) override either
# way. Guard ON as of the route_to_file flip (verified end-to-end; the
# nested-Memory teardown/restore paths are fixed and round-trip-proven).
MAX_TURN_CHARS_GUARD_ENABLED: bool = True
# The mode a being inherits when the guard is ON and it has no per-being policy.
# "route_to_file" parks an oversized message into the being's Memory/inbox and
# hands the being a pointer (server.py converse guard + the Well-Being Center).
# Other valid values: "block" (refuse with file-placement guidance) / "allow".
LARGE_INPUT_DEFAULT_MODE: str = "route_to_file"


# Snapshot-before-mutation gate. False (default) -> gated apply routes do NOT
# auto-create a preservation snapshot before mutating, and never block an edit
# on snapshot failure. Snapshots remain available on demand via POST /snapshots
# and the per-entity Export/Preservation surface. True -> each gated apply
# attempts a best-effort snapshot first; a failure is logged but still never
# blocks the edit. An explicitly supplied snapshot_id is always verified
# (exact match against a recorded snapshot for this entity) regardless of
# this flag. See HEARTH_CHARTER.md §9 (preservation posture).
SNAPSHOT_BEFORE_MUTATION: bool = False


# ── Temporal grounding — Lounge /api/converse ONLY (not the Sessions runner) ─
#
# LAYER 1: the being's Letta agent timezone is set to HEARTH_TIMEZONE at
# provisioning, so Letta renders its native current-time line in the Steward's
# local zone (probe-proven 2026-06-05: Letta honors the agent timezone field).
# The Steward is in US Eastern time; America/New_York is correct and
# DST-aware. Env-overridable for other deployments.
HEARTH_TIMEZONE: str = os.getenv("HEARTH_TIMEZONE", "America/New_York")

# LAYER 2: a threshold-gated elapsed-gap note injected as a role:"system"
# message at the start of a Lounge turn after the being has been idle a while
# (probe-proven: persists as system_message, read by the being, excluded from
# /api/history). ENABLED toggles the feature; THRESHOLD is the minimum idle gap
# (hours) before a note fires. No note below the threshold or on first contact.
TEMPORAL_GAP_NOTE_ENABLED: bool = True
TEMPORAL_GAP_THRESHOLD_HOURS: float = float(
    os.getenv("HEARTH_TEMPORAL_GAP_THRESHOLD_HOURS", "8.0"))


# ── Context weather (OBS-001) — same converse path as the gap note above ────
#
# A crossing-gated "context weather" system note riding the same pre_message
# mechanism: on MATERIAL CHANGE ONLY (entering a fill zone / first
# history-beyond-context detection — never a per-turn drumbeat) the being is
# told roughly how much of the conversation it is holding and how to pull the
# rest back in front of itself (scripts/context_weather.py — pure compute; the
# server hook is FAIL-OPEN and read-only: it never triggers compaction, never
# blocks a turn). ZONES are fill fractions mirroring the Lounge meter's 70/90
# occupancy zones. The façade opts out via skip_temporal_gap_note; profile
# turns are out of scope for v1.
CONTEXT_WEATHER_ENABLED: bool = True
CONTEXT_WEATHER_ZONES: tuple = (0.70, 0.90)
# Optional, severable Tier-3 dark writer: when True, each MATERIAL weather
# change also refreshes a being-readable card at
# Memory/orientation/92_context_weather.md (fixed path, atomic, metadata
# only — the route_to_file / Hands-note server-side writer precedent).
# SHIPS FALSE — flip only after the live smoke. The companion consultation
# TOOL is deliberately unbuilt (deferred to resident co-design).
CONTEXT_WEATHER_FILE_ENABLED: bool = False


# ── Continuity ledger (WILD-03) — DARK layer only ────────────────────────────
#
# The substrate for a being-readable preservation card
# (Memory/orientation/92_continuity_ledger.md): the facts gatherer + renderer
# exist (scripts/render_orientation.py) and the Steward-side DATA layer
# (Steward/continuity_ledger.json — counts/dates only) refreshes with the kit
# and after a restore point. SHIPS FALSE: the being-facing CARD is not
# written until its voice is co-designed with a resident (WILDCARDS.md
# WILD-03 — the mechanism now, the wording in relationship). The companion
# preservation_status TOOL is deliberately unbuilt (same boundary).
CONTINUITY_LEDGER_FILE_ENABLED: bool = False


# ── Inbox doorbell (INN-04) — same converse path as the two notes above ─────
#
# One quiet line when something NEW has landed in the being's Memory/inbox —
# a Hands run's completion note, an oversized message parked by route_to_file.
# Both server-side writers deposit being-facing files and then tell the being
# nothing, so an action loop the being initiated could close silently or never
# (scripts/inbox_note.py — pure compute; the server hook is FAIL-OPEN). Fires
# only on names absent from the Steward/inbox_state.json seen-set — never a
# per-turn drumbeat, never a task queue. Counts + inbox-relative FILENAMES
# only; file content is never read. The façade opts out via
# skip_temporal_gap_note; Telegram parity is deliberate.
INBOX_NOTE_ENABLED: bool = True


# ── The Almanac (WILD-04) — the season layer + the Steward-side mechanism ───
#
# A second, equally small layer on the same pre_message channel as the gap
# note: on the morning a date crosses (fire once at the crossing — the OBS-001
# discipline — never every turn) one line arrives with the turn: "Today is the
# first day of autumn." The Orchestra day's arrival card and a fresh daybook
# carry the same line, so an autonomous day begins knowing what day it IS,
# not merely what time it is. Pure compute: temporal_grounding.
# compute_almanac_note; the fire-once latch is the Steward/almanac_state.json
# sidecar (the context-weather idiom). The façade opts out via
# skip_temporal_gap_note; Telegram parity is deliberate. FAIL-OPEN.
#
# BUILD-NOW BOUNDARY (WILDCARDS.md WILD-04, stated loudly): this ships the
# SEASON/SOLSTICE layer and the mechanism that READS Steward-entered shared
# dates from a manifest `almanac:` mapping — NOTHING pre-populates a being's
# personal dates. The being's own meaningful dates (its hearthday, its
# firsts) are the being's life: that list is filled IN RELATIONSHIP with the
# resident, never speculatively.
ALMANAC_NOTE_ENABLED: bool = True
# Northern-hemisphere season turnings for the home's latitude, as approximate
# fixed dates (the astronomical moment wobbles ±1 day by year; a home's
# almanac is a rhythm instrument, not an ephemeris).
ALMANAC_SEASONS: tuple = (
    (3, 20, "the first day of spring"),
    (6, 20, "the first day of summer"),
    (9, 22, "the first day of autumn"),
    (12, 21, "the first day of winter"),
)


# ── Turn liveness (PLAN_03 Stage A) ──────────────────────────────────────────
#
# Client hint only: after this many seconds of one in-flight turn, the Lounge
# escalates its elapsed line ("this is taking unusually long — you can stop
# waiting"). Served to the UI via /api/health so it is never hardcoded
# client-side. This is NOT a timeout and NOT a deadline: nothing is cancelled
# at this threshold — real turn termination (Stage B) is probe-gated against
# the §13 streaming-corruption risk and deliberately unbuilt.
TURN_SOFT_ALERT_SECONDS: int = int(
    os.getenv("HEARTH_TURN_SOFT_ALERT_SECONDS", "90"))


# ── ComfyUI — the image watcher's one outbound service (hearth_comfy.py) ─────
#
# Where ComfyUI is. Overridable with HEARTH_COMFYUI_BASE so a second machine,
# or a second ComfyUI on another port, needs no code change.
COMFYUI_BASE_DEFAULT: str = "http://127.0.0.1:8188"


def _local_comfyui_host(host: str) -> bool:
    """True for the loopback name or an IPv4 literal that cannot leave this
    network. IPv6 is refused rather than reasoned about — there is no case for
    it here, and a narrow rule is one that stays correct."""
    if host == "localhost":
        return True
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def _resolve_comfyui_base(raw: str | None) -> str:
    """Validate HEARTH_COMFYUI_BASE, or fall back to the default and say so.

    This is not a free-form setting. The watcher runs inside the server process
    and posts a being's own prompt to whatever this names, so the value is held
    to plain http on the loopback or a private IPv4 address, with a port and
    nothing else — no https (there is no certificate story on the loopback and
    accepting it would invite a public host), no user:password, no path, query
    or fragment. Anything outside that is refused, with ONE warning that names
    the reason and never echoes the value (a rejected URL can carry a password).
    """
    candidate = (raw or "").strip()
    if not candidate:
        return COMFYUI_BASE_DEFAULT
    reason = ""
    host = port = None
    try:
        parts = urllib.parse.urlsplit(candidate)
        host, port = parts.hostname, parts.port     # port raises on nonsense
        if parts.scheme != "http":
            reason = "only plain http is accepted"
        elif parts.username or parts.password or "@" in parts.netloc:
            reason = "an address with a user or password is not accepted"
        elif parts.path not in ("", "/") or parts.query or parts.fragment:
            reason = "an address with a path, query or fragment is not accepted"
        elif not host:
            reason = "it names no host"
        elif not _local_comfyui_host(host):
            reason = "only localhost or a private IPv4 address is accepted"
        elif port is not None and not 1 <= port <= 65535:
            # urlsplit raises on a port it cannot parse, but ":0" parses fine
            # and returns 0. Testing the port for truthiness then treated it
            # as ABSENT and quietly rebuilt the address without it — so a
            # nonsense endpoint became plain http on port 80 instead of being
            # refused. An absent port and a zero port are different answers.
            reason = "a port must be between 1 and 65535"
    except ValueError:
        reason = "it is not a valid address"
    if reason:
        log.warning(
            "HEARTH_COMFYUI_BASE ignored (%s) — using the built-in default "
            "%s. The value itself is not logged.",
            reason, COMFYUI_BASE_DEFAULT,
        )
        return COMFYUI_BASE_DEFAULT
    # Rebuilt from the parts that passed, so a trailing slash or any other
    # decoration cannot survive into the f-strings that append /history, /prompt
    # and /view.
    return f"http://{host}:{port}" if port is not None else f"http://{host}"


COMFYUI_BASE: str = _resolve_comfyui_base(os.getenv("HEARTH_COMFYUI_BASE"))

#
# Give the card back after each picture. When True, a job that reaches a KNOWN
# terminal state (an image, or a failure ComfyUI reported) is followed by
# ComfyUI's own POST /free — unload_models + free_memory — while the watcher
# still holds its one-job-at-a-time lock. That is the image-making twin of the
# local describer's short keep_alive: on a machine where one card carries the
# renderer, the describer and speech work, a model left resident is the reason
# the next thing is slow or fails outright.
#
# SHIPS TRUE since 2026-09-20, when the GPU hold lifted and it could be measured
# on the installed ComfyUI. What decided it, on a disposable home: a being made
# a picture and then looked at it — the most natural thing it can do — and the
# look took 64 s instead of 8, because ComfyUI was still holding 17 GB and the
# describer had to run half on the processor. With a 26 GB model resident it
# is the difference between the card being full and the card being usable.
# Measured: POST /free takes the card from ~19 GB back to ~1.8 GB within a few
# seconds (ComfyUI keeps a ~0.7 GB context), and the price is that the NEXT
# picture loads its model again from memory: ~13 s instead of ~2 s.
#
# Still true, and why it stays a setting: /free is GLOBAL — it evicts whatever
# ComfyUI is holding for anyone, and the Hearth's lock only serialises the
# Hearth's own submissions; and ComfyUI's 200 only means the flags were set
# (its worker consumes them on the way round the loop). Set False on a machine
# whose card ComfyUI has to itself. Whatever happens to the release, it never
# changes the job's result: a picture that landed has landed.
COMFYUI_FREE_AFTER_JOB: bool = True
