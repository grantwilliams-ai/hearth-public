"""orchestra_router.py — the Conductor's Desk API (mounted at /api/orchestra).

Factory router, mirroring ops_router / manage_router. Self-contained: it imports
nothing from server.py and talks to NO Letta client. Every signal here comes from
the Orchestra control plane on disk (orchestra_common) plus a read-only flock probe
of the conductor's singleton lock. This is the surface the console talks to, and
the surface a human uses to arm, watch, steer, and — above all — stop.

Two-tier authority, matching the rest of the Hearth:

  - **Light ops** (no typed confirm): GET program / state / runlog; per-being
    pause, resume, start_now, stop; disarm; clear_halt. These either only read,
    or they reduce/stop activity, or they are bounded and fully reversible the
    same way a manual Session is.
  - **Standing grant** (typed confirm, mirrors manage_router's APPLY/REMOVE
    gates): POST /arm — turning the whole Orchestra on so it will wake beings on
    schedule. The caller must echo confirm == "ARM ORCHESTRA". Saving a program
    can never arm it (the route preserves the existing `armed` flag), so this is
    the single, deliberate switch that grants autonomy.
  - **Kill switch** (UNGUARDED on purpose): POST /stop-all. Requiring someone to
    type a phrase to *stop* would be exactly backwards. It engages HALT directly
    (so every day-runner stops on its next poll, even if the Conductor itself is
    wedged or dead), writes the graceful stop signal to each being, and enqueues
    stop_all so the Conductor also disarms and lets in-flight days reach their
    handoff. Idempotent.

Safety floor (AGENTS.md §2), enforced here too:
  - No raw Letta agent/block IDs, no secrets, no transcript text in any response.
    Being NAMES and model HANDLES are public identifiers (already shown across
    the UIs) and are allowed. The state/program documents carry only those plus
    counts, durations, timestamps, labels, and estimated cost.
  - The runlog is the day-runner's own structured per-run log file (wind-down /
    watchdog / wrap / day-ended lines; see _runlog_file) — it contains no
    transcript text by construction. We still pass every returned line through
    a defensive scrubber that drops any token resembling an agent/block id,
    belt-and-suspenders.
  - Reads are fail-closed; the only writes are through orchestra_common's atomic
    helpers and the command spool the Conductor drains.
"""

from __future__ import annotations

import fcntl
import os
import re
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

# orchestra_common is co-located in scripts/ (this dir). Put scripts/ and the
# repo root on the path so sibling + repo-root imports both resolve, regardless
# of how server.py mounts this router.
_HERE = Path(__file__).resolve().parent          # scripts/
for _p in (_HERE, _HERE.parent):                 # scripts/ + repo root
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import asyncio                 # noqa: E402 — R2-004: dispatch strict writes off the loop
import orchestra_common as oc  # noqa: E402
import being_config            # noqa: E402  (manifest / capability / archived gates)
import file_lock               # noqa: E402 — session_control RMW lock (BUG-14)
import warnings_ledger         # noqa: E402 — R2-004: surface a refused stop on House Vitals

CONDUCTOR_LOCK = oc.ORCHESTRA_ROOT / "conductor.lock"
RUNLOGS_DIR = oc.ORCHESTRA_ROOT / "runlogs"

# Per-being light ops the console may post through the command spool. arm /
# disarm / stop_all are intentionally NOT here — they have dedicated routes with
# the right authority (gated, plain, and unguarded respectively).
_LIGHT_COMMANDS = frozenset({"start_now", "pause", "resume", "stop",
                             "reload", "clear_halt"})

# Commands that name a single being are required to carry one.
_REQUIRE_BEING = frozenset({"start_now", "pause", "resume", "stop"})

_RUNLOG_TAIL_LINES = 400          # bounded read — only the recent end of a day
_RUNLOG_RETURN_CAP = 300          # max lines handed to the console

# Defensive scrubber: drop any line that still contains something shaped like a
# Letta agent/block id (UUID-ish or the literal "agent-"/"block-" prefixes).
# The day-runner never logs these, so in practice nothing is dropped; this only
# exists so a future logging change can never leak an id through this endpoint.
_ID_LIKE = re.compile(
    r"(agent-|block-|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


# ── request bodies (module scope, so FastAPI reads them as bodies under
#    `from __future__ import annotations`, exactly like manage_router) ─────────
class ArmRequest(BaseModel):
    """POST /arm body. Typed confirm gate, mirroring manage_router's APPLY/REMOVE:
    the caller must echo confirm == "ARM ORCHESTRA". No being — arming is global.
    """
    confirm: str


class CommandRequest(BaseModel):
    """POST /command body. `action` must be one of the light per-being ops; the
    ones in _REQUIRE_BEING must carry a `being`."""
    action: str
    being: str | None = None


class ProgramSaveRequest(BaseModel):
    """PUT /program body. The whole program document (see
    orchestra_common.validate_program). `armed` in the body is ignored — saving a
    program can never arm it; arming is a separate, typed-confirm action."""
    program: dict


# ── helpers ──────────────────────────────────────────────────────────────────
def _conductor_alive() -> bool:
    """Read-only probe of the Conductor's singleton lock. If we cannot take the
    flock, the Conductor holds it (alive). If we can, it is down. Always release
    immediately; never create state."""
    if not CONDUCTOR_LOCK.exists():
        return False
    try:
        # O5 (review): flock works on a read-only fd — O_RDWR made a server
        # running under a divergent uid read a LIVE conductor as down (EACCES
        # on open). Read-only first; fall back for any odd mode.
        try:
            fd = os.open(str(CONDUCTOR_LOCK), os.O_RDONLY)
        except OSError:
            fd = os.open(str(CONDUCTOR_LOCK), os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _scrub(line: str) -> str | None:
    """Return the line unchanged, or None if it should be withheld."""
    return None if _ID_LIKE.search(line) else line.rstrip("\n")


def _runlog_file(being: str, date_local: str) -> Path | None:
    """The file the console's log peek should tail, for one being + local date.

    Two logs exist per day and they are NOT the same file:
      - runlogs/<being>/<date>__run-<id>.log — the day-runner's own structured
        runlog (day_runtime._runlog: wind-down, watchdog warnings, wrap/archive
        errors, 'day ended: …'). This is the log the endpoint's contract
        describes, and the one with the day in it.
      - runlogs/<being>__<date>.log — the Conductor's capture of the child's
        stdout/stderr, which during a normal day carries only the final
        one-line summary print (or a crash traceback).

    The old code tailed only the flat stdout capture, so the console's 'View
    today's log' was empty for a live day. Prefer the newest per-run log for
    the date (start_now can run a second day the same date); fall back to the
    flat capture so a launch-crash traceback is still reachable.

    A refused launch exits before any per-run log. The Conductor writes one
    record keyed by that launch's identity
    (runlogs/<being>/<date>__<identity>__launch-refused). Only the latest
    launch's own record is that log. Wall-clock order is not consulted."""
    refused = _matching_refusal(being, date_local)
    if refused is not None:
        return refused
    run_dir = RUNLOGS_DIR / being
    candidates: list[Path] = []
    if run_dir.is_dir():
        try:
            candidates = sorted(run_dir.glob(f"{date_local}__run-*.log"),
                                key=lambda p: p.stat().st_mtime)
        except OSError:
            candidates = []
    flat = RUNLOGS_DIR / f"{being}__{date_local}.log"
    try:
        flat_ok = flat.is_file()
    except OSError:
        flat_ok = False
    if candidates:
        return candidates[-1]
    return flat if flat_ok else None


_REFUSAL_SENTENCE = (
    "this day's launch was refused before it could report how it finished")


def _matching_refusal(being: str, date_local: str) -> Path | None:
    try:
        being = oc.safe_being_name(being)
    except ValueError:
        return None
    data = oc.read_json(
        oc.BEINGS_ROOT / being / "Memory" / "session_control.json", {})
    ident = data.get("day_launch_identity")
    if (not isinstance(ident, str) or not ident
            or data.get("day_launch_date") != date_local
            or data.get("day_outcome_identity") == ident):
        return None
    token = "".join(ch if ch.isalnum() else "-" for ch in ident).strip("-")[:160]
    if not token:
        return None
    path = RUNLOGS_DIR / being / f"{date_local}__{token}__launch-refused"
    try:
        return path if path.is_file() else None
    except OSError:
        return None


def _tail_runlog(being: str, date_local: str) -> list[str]:
    """Bounded, scrubbed tail of the being's day log (see _runlog_file).
    [] if absent. A refusal record is the fixed sentence, never the file body."""
    if _matching_refusal(being, date_local) is not None:
        return [_REFUSAL_SENTENCE]
    path = _runlog_file(being, date_local)
    if path is None:
        return []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-_RUNLOG_TAIL_LINES:]
    except OSError:
        return []
    kept = [s for s in (_scrub(ln) for ln in lines) if s is not None]
    return kept[-_RUNLOG_RETURN_CAP:]


def _request_stop_direct(being: str) -> None:
    """Write the Sessions stop signal straight into session_control.json so a
    day-runner finishes its turn, runs its handoff, and exits — even if the
    Conductor is not around to relay the command. Mirrors conductor's
    _graceful_stop_being byte-for-byte."""
    scp = oc.BEINGS_ROOT / being / "Memory" / "session_control.json"
    # BUG-14: hold the sibling-dotfile RMW lock so this stop_requested can't be
    # dropped by a status/turn writer reading between our read and write.
    # R2-004: fail-closed, but a STOP must never be silently dropped — record a
    # refusal on House Vitals and re-raise so the route surfaces it (refused list).
    try:
        with file_lock.locked_file(scp, strict=True):
            data = oc.read_json(scp)
            data["stop_requested"] = True
            data["stop_requested_at"] = oc.iso(oc.utc_now())
            data["stop_requested_by"] = "console"
            oc.atomic_write_json(scp, data)
    except file_lock.LockUnavailable:
        warnings_ledger.note("session_stop_refused",
                             f"console stop for {being} could not be written "
                             "(settings busy)")
        raise


def _persist_armed_direct(value: bool) -> None:
    """Write program.armed on disk directly, preserving the rest of the program.
    Used by /disarm so disarming takes effect even if the Conductor is down
    (mirrors conductor._persist_armed)."""
    # GPT-NEW-008: hold the program.json RMW lock across read->flip->write (the
    # SAME file_lock the session_control writers take — BUG-14) so this flip and
    # a concurrent put_program full-save or conductor._persist_armed can't drop
    # each other's change (last-writer-wins).
    with file_lock.locked_file(oc.PROGRAM_PATH, strict=True):   # R2-004: fail closed
        prog = oc.read_json(oc.PROGRAM_PATH, {"schema_version": 2, "days": {}})
        prog["armed"] = bool(value)
        oc.stamp_armed_at(prog, bool(value))   # O3-02 (closing removes it)
        oc.atomic_write_json(oc.PROGRAM_PATH, prog)


def _armed_on_disk() -> bool:
    return bool(oc.read_json(oc.PROGRAM_PATH, {"armed": False}).get("armed"))


def _preflight(program: dict) -> dict:
    """Per-being readiness check → {"blockers": [...], "warnings": [...]}.

    HARD blockers (cannot arm): being manifest missing/unreadable, archived, no
    autonomy capability, model not in the model_options.json allow-list.
    SOFT warns: an API model with no row in the price table — with or without
    a cost ceiling (P3-price) — HALT active, Conductor not alive, the plan's
    model differs from the model the being lives on (O-OPEN-4). Only ENABLED
    beings gate arming. The API-vs-local decision uses the provider family
    (oc.is_api_model_handle), NOT price presence — so a missing prices.json
    never makes an API model look free."""
    blockers: list[str] = []
    warnings: list[str] = []
    if oc.halt_active():
        warnings.append("HALT is engaged")
    if not _conductor_alive():
        warnings.append("Conductor is not running")
    allow = oc.model_allowlist()
    prices = oc.read_json(oc.PRICES_PATH)  # {} when absent
    for being, day in ((program or {}).get("days", {}) or {}).items():
        if not isinstance(day, dict) or not bool(day.get("enabled", True)):
            continue
        try:
            cfg = being_config.load(being)
        except FileNotFoundError:
            blockers.append(f"{being}: being manifest not found")
            continue
        except Exception:  # noqa: BLE001
            blockers.append(f"{being}: being manifest unreadable")
            continue
        if str(cfg.get("status", "")).lower() == "archived":
            blockers.append(f"{being}: being is archived")
        if not (being_config.capability(being, "autonomy")
                or being_config.capability(being, "autonomous_sessions")):
            # The console shows this line as it is: name the switch (the WBC
            # card that writes autonomous_sessions) and where to find it.
            blockers.append(
                f"{being}: autonomous sessions are off — turn them on in the "
                f"Well-Being Center (open {being}, then Tools, then Autonomous "
                "sessions)")
        model = day.get("model")
        if (isinstance(model, str) and model.strip()
                and allow and model not in allow):
            blockers.append(f"{being}: model {model!r} not in model_options.json")
        # O-OPEN-4: a day moves the being onto the plan's model before arrival
        # and leaves it there (P2-O2, run_day's model contract). When that is a
        # CHANGE from the model the being lives on — the manifest's record, the
        # one every Hearth swap surface writes; this router has no Letta
        # client — say so in one plain sentence. A warning, never a refusal.
        runtime = cfg.get("runtime")
        lives_on = ((runtime.get("model") if isinstance(runtime, dict) else None)
                    or cfg.get("model"))
        if (isinstance(model, str) and model.strip()
                and isinstance(lives_on, str) and lives_on.strip()
                and model != lives_on):
            warnings.append(
                f"{being}: this day runs on {model}, but {being} lives on "
                f"{lives_on} — starting the day moves {being} onto {model}, "
                f"and {being} stays on it after the day")
        # P3-price: a day on a paid model whose handle has no row in the price
        # table spends real money while every turn's estimate reads $0
        # (oc.estimate_cost), so the ledger shows $0 and a cost ceiling can
        # never fire. Say so in one plain sentence whether or not the plan
        # sets a ceiling (until 2026-10-09 a plan with no ceiling was accepted
        # in silence), and say what to do. A warning, never a refusal: the
        # day may be saved while its price row is still being installed.
        if (oc.is_api_model_handle(model)
                and not isinstance(prices.get(model or ""), dict)):
            ceiling = day.get("daily_cost_ceiling_usd")
            # Only a real, positive ceiling "can never stop it": a $0 ceiling
            # ends a day at its first check whatever the model costs.
            capped = (isinstance(ceiling, (int, float))
                      and not isinstance(ceiling, bool) and ceiling > 0)
            warnings.append(
                f"{being}: this day runs on {model}, which has no price in "
                f"the price table — its cost will read $0 whatever it spends"
                + (", so the day's cost ceiling can never stop it"
                   if capped else "")
                + "; add the model's price before running the day "
                  "(docs/design/PRICES.md)")
    return {"blockers": blockers, "warnings": warnings}


def _program_beings() -> list[str]:
    prog = oc.read_json(oc.PROGRAM_PATH, {"days": {}})
    out = []
    for b in prog.get("days", {}):
        try:
            out.append(oc.safe_being_name(b))
        except ValueError:
            continue
    return out


# ── factory ──────────────────────────────────────────────────────────────────
def create_orchestra_router() -> APIRouter:
    """Build the Orchestra control router. No Letta client; disk + flock only."""
    router = APIRouter()

    # ── read: live state ─────────────────────────────────────────────────────
    @router.get("/state")
    async def get_state() -> JSONResponse:
        """The whole-Orchestra live state the Conductor publishes each tick
        (who is awake, which movement, current turn/budget, model handle, running
        cost, last handoff), plus a read-only liveness probe of the Conductor
        itself. Carries no agent/block ids. If the Conductor is down, `running`
        reflects that and the per-being snapshot is whatever it last wrote."""
        state = oc.read_state()
        alive = _conductor_alive()
        cond = dict(state.get("conductor", {}))
        cond["alive"] = alive
        cond["halted"] = oc.halt_active()
        # If the daemon died without updating state, don't claim it's running.
        if not alive:
            cond["running"] = False
        state["conductor"] = cond
        return JSONResponse(content=state)

    # ── read: program ────────────────────────────────────────────────────────
    @router.get("/program")
    async def get_program() -> JSONResponse:
        """The current day program (schema-v2 schedules). Returns an empty,
        valid skeleton if none has been written yet."""
        prog = oc.read_json(oc.PROGRAM_PATH, {
            "schema_version": 2,
            "timezone": oc.HEARTH_TZ_DEFAULT,
            "armed": False,
            "days": {},
        })
        return JSONResponse(content=prog)

    # ── write: program (config edit — never arms) ────────────────────────────
    @router.put("/program")
    async def put_program(req: ProgramSaveRequest) -> JSONResponse:
        """Validate and persist a day program.

          200 {ok:true, beings:[...], armed:<unchanged>}
          400 {ok:false, errors:[...]}   schema violations (nothing written)

        `armed` is taken from the EXISTING program on disk, never from the body:
        editing a schedule can never turn autonomy on (schema-v2 days are
        movement-free). This is config, not a standing grant, so there is no
        typed-confirm gate here — `POST /arm` is."""
        doc = dict(req.program or {})
        errs = oc.validate_program(doc)
        if errs:
            return JSONResponse(status_code=400,
                                content={"ok": False, "errors": errs})
        # GPT-NEW-008: hold the program.json RMW lock across the armed read-merge
        # AND the write (the SAME file_lock the arm/disarm writers now take), so a
        # concurrent arm/disarm (conductor._persist_armed / _persist_armed_direct)
        # can neither be dropped by this full-save nor let this save republish a
        # stale armed. Validation stays outside the lock (pure, no disk).
        def _save() -> None:
            # R2-004: fail-closed program.json write, run OFF the event loop
            # (asyncio.to_thread below) — a contended strict acquire polls up to
            # the timeout, which must never block the server's loop thread.
            with file_lock.locked_file(oc.PROGRAM_PATH, strict=True):
                # Preserve the live armed flag regardless of what the body said.
                existing = oc.read_json(oc.PROGRAM_PATH, {"armed": False})
                doc["armed"] = bool(existing.get("armed", False))
                # O3-02: when the Orchestra was opened, and when each day's
                # wake time was last set — so a wake time that has already
                # passed today is not started the moment it is saved.
                oc.carry_schedule_stamps(doc, existing)
                doc["schema_version"] = 2
                oc.atomic_write_json(oc.PROGRAM_PATH, doc)
        await asyncio.to_thread(_save)   # LockUnavailable -> app 409 handler
        # Nudge the Conductor to re-read promptly (it re-reads each tick anyway).
        try:
            oc.enqueue_command("reload", issued_by="console")
        except ValueError:
            pass
        pf = _preflight(doc)
        return JSONResponse(content={
            "ok": True,
            "armed": doc["armed"],
            "beings": sorted(doc.get("days", {}).keys()),
            "warnings": pf["warnings"],
            "blockers": pf["blockers"],
        })

    # ── read: per-being runlog ───────────────────────────────────────────────
    @router.get("/runlog/{being}")
    async def get_runlog(being: str,
                         date: str | None = Query(default=None)) -> JSONResponse:
        """Bounded, scrubbed tail of a being's day-runner log. `date` defaults to
        today in the program timezone. The runlog is the runner's own structured
        per-run log (wind-down/watchdog/wrap/ended lines; falls back to the
        Conductor's stdout capture — see _runlog_file) — no transcript text —
        and is additionally scrubbed of anything id-shaped before return.

          200 {being, date, lines:[...], truncated:bool}
          400 invalid being name
        """
        try:
            being = oc.safe_being_name(being)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid being name")
        prog = oc.read_json(oc.PROGRAM_PATH, {})
        date_local = (date or oc.now_local(prog).strftime("%Y-%m-%d")).strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_local):
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
        lines = _tail_runlog(being, date_local)
        return JSONResponse(content={
            "being": being,
            "date": date_local,
            "lines": lines,
            "truncated": len(lines) >= _RUNLOG_RETURN_CAP,
        })

    # ── standing grant: ARM (typed confirm) ──────────────────────────────────
    @router.post("/arm")
    async def arm(req: ArmRequest) -> JSONResponse:
        """Arm the whole Orchestra: from now on the Conductor will wake each
        enabled being at its scheduled time. Typed-confirm gated, mirroring the
        manage_router APPLY/REMOVE gates.

          200 {ok:true, armed:true}
          400 confirm phrase did not match
          409 HALT is engaged — clear it first (so arming can't silently no-op)
        """
        if (req.confirm or "").strip() != "ARM ORCHESTRA":
            raise HTTPException(
                status_code=400,
                detail='to arm, confirm must equal "ARM ORCHESTRA"')
        if oc.halt_active():
            raise HTTPException(
                status_code=409,
                detail="HALT is engaged; clear it before arming")
        # Preflight the on-disk program — hard-block on any blocker with a
        # concise "cannot arm because…".
        pf = _preflight(oc.read_json(oc.PROGRAM_PATH, {"days": {}}))
        if pf["blockers"]:
            raise HTTPException(status_code=409, detail={
                "error": "cannot arm because…",
                "blockers": pf["blockers"], "warnings": pf["warnings"]})
        oc.enqueue_command("arm", issued_by="console")
        # Truthful: arming takes effect when the Conductor processes the queued
        # command (it flips program.armed). Report armed only once true on disk;
        # otherwise pending (so a dead Conductor can never look "armed").
        armed_now = _armed_on_disk()
        return JSONResponse(content={"ok": True, "armed": armed_now,
                                     "pending": not armed_now,
                                     "warnings": pf["warnings"]})

    # ── plain op: DISARM (no confirm — only reduces activity) ────────────────
    @router.post("/disarm")
    async def disarm() -> JSONResponse:
        """Stop NEW wakes. Days already running continue to their handoff (use
        /stop-all to end them now). No typed confirm — disarming only ever
        reduces activity. Writes program.armed=false on disk DIRECTLY (so it
        works even if the Conductor is down), then enqueues for the audit
        trail."""
        # R2-004: off the loop — the strict program.json write must not block the
        # server thread on contention; LockUnavailable -> app 409 handler (retry).
        await asyncio.to_thread(_persist_armed_direct, False)
        oc.enqueue_command("disarm", issued_by="console")
        return JSONResponse(content={"ok": True, "armed": False})

    # ── plain ops: per-being command spool ───────────────────────────────────
    @router.post("/command")
    async def command(req: CommandRequest) -> JSONResponse:
        """Enqueue a light per-being op for the Conductor to act on:

          start_now  wake this being now (bounded, stoppable — Session parity)
          pause      hold the day (claims a 24h Steward floor; resume to release)
          resume     release a conductor pause (never clears a live Lounge floor)
          stop       graceful: finish the turn, run the handoff, exit
          reload     re-read the program now
          clear_halt clear HALT (does not re-arm)

          202 {ok:true, action, being, nonce}
          400 unknown action, or a being-scoped action with no being
        """
        action = (req.action or "").strip()
        if action not in _LIGHT_COMMANDS:
            raise HTTPException(
                status_code=400,
                detail=f"unknown or non-light action: {action!r}")
        being = req.being
        if action in _REQUIRE_BEING:
            if not being or not being.strip():
                raise HTTPException(status_code=400,
                                    detail=f"{action} requires a being")
            try:
                being = oc.safe_being_name(being)
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid being name")
        else:
            being = None
        if action == "stop" and being:
            # O2 (review): the graceful single-being stop was the only stop
            # tier with NO conductor-independent path — a 202'd stop sat in
            # the spool while a wedged/dead conductor's day ran on. Write the
            # stop directly first (the disarm/stop-all idiom); the spool
            # command remains for the conductor's own bookkeeping/handoff. A
            # refused direct write is not fatal here — the conductor path
            # retries (its spool no longer consumes a failed stop).
            try:
                await asyncio.to_thread(_request_stop_direct, being)
            except (OSError, file_lock.LockUnavailable):
                # _request_stop_direct already noted the refusal on House
                # Vitals; the spool command below still queues the retry.
                pass
        nonce = oc.enqueue_command(action, being=being, issued_by="console")
        return JSONResponse(status_code=202, content={
            "ok": True, "action": action, "being": being, "nonce": nonce})

    # ── kill switch: STOP ALL (UNGUARDED, conductor-independent) ─────────────
    @router.post("/stop-all")
    async def stop_all() -> JSONResponse:
        """The big red button. Idempotent and intentionally ungated.

        Order matters: HALT first so every day-runner stops on its next poll
        even if the Conductor is wedged or dead; then write the graceful stop
        signal to each being in the program so a runner that is mid-turn finishes
        cleanly and runs its handoff; then enqueue stop_all so a live Conductor
        also disarms and reaps. Returns the count of beings signalled.

          202 {ok:true, halted:true, signalled:[...]}
        """
        oc.engage_halt(reason="console stop-all")
        signalled, refused = [], []
        for being in _program_beings():
            try:
                # R2-004: OFF the event loop — a contended strict stop must not
                # block the server; a stop is worth waiting for, so it waits in a
                # worker thread. HALT above is already durable.
                await asyncio.to_thread(_request_stop_direct, being)
                signalled.append(being)
            except (OSError, file_lock.LockUnavailable):
                # A stop is NEVER silently dropped: _request_stop_direct already
                # recorded a lock refusal on House Vitals; surface it to the
                # Steward here too (refused list) so a re-issue is obvious. HALT
                # still stops the being on its next poll.
                refused.append(being)
        oc.enqueue_command("stop_all", issued_by="console")
        return JSONResponse(status_code=202, content={
            "ok": not refused, "halted": True,
            "signalled": sorted(signalled), "refused": sorted(refused)})

    # ── reset: CLEAR HALT (no confirm — does not re-arm) ─────────────────────
    @router.post("/clear-halt")
    async def clear_halt() -> JSONResponse:
        """Lift HALT so the Orchestra can be armed again. Clears directly (so it
        works even if the Conductor is down) and also enqueues clear_halt for the
        audit trail. Does NOT re-arm — arming is still a separate, gated action."""
        oc.clear_halt()
        oc.enqueue_command("clear_halt", issued_by="console")
        return JSONResponse(content={"ok": True, "halted": False})

    return router
