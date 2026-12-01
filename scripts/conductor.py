#!/usr/bin/env python3
"""conductor.py — the Hearth Orchestra daemon.

A single long-lived process (systemd: hearth-conductor.service) that keeps the
home's daily rhythm. Each tick it:

  1. drains the command spool (the console drops commands there);
  2. for every enabled being whose wake time has arrived today, and only if the
     Orchestra is ARMED and not HALTed, spawns one day_runtime child for that
     being's day (once per local day);
  3. supervises the children (reaps finished, tracks PIDs);
  4. writes the whole-Orchestra state.json the console reads.

It is intentionally thin: all the being-facing behavior lives in day_runtime.py.
The Conductor only decides *when* a day begins, *who* is awake, and *how* to stop
things; it never talks to Letta itself and never sees a transcript.

Design choices, matching the rest of the Hearth:
  - **File-based control plane** (program/state/commands/ledger under
    /mnt/vault/orchestra) with atomic writes — same idiom as session_control.json
    and the recipes store. Survives a restart.
  - **Children are supervised, not detached** (no start_new_session) so a
    `systemctl stop` can stop them cleanly; each honors a graceful stop and runs
    its handoff before exiting.
  - **Three stop tiers:** a per-being graceful stop (stop_requested in the
    being's session_control.json — the same signal the Sessions panel uses); a
    global HALT file the day-runners poll (instant, conductor-independent); and
    `systemctl stop` (SIGTERM broadcast). The console's STOP ALL writes HALT AND
    the per-being signal, so it works even if the Conductor is wedged.
  - **One autonomous life per being at a time.** The Conductor will not wake a
    being that already has a live manual Session (run_session.py), and refuses to
    double-wake within a day.
  - **One local model at a time.** A day on a local body (llama.cpp or Ollama)
    is held while another being's day is live, its Session runner is alive, or
    its turn is in flight, on a DIFFERENT local body (_local_model_conflict) —
    the house has one graphics card. The held day is retried every tick and
    its card says why. Same local body is allowed. An API model is never held.

Safety floor: state.json carries being names, model handles, phases, counts,
timestamps, estimated cost — never agent_ids, block values, or transcript text.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent          # scripts/
for _p in (_HERE, _HERE.parent):                 # scripts/ + repo root
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import being_config            # noqa: E402
import orchestra_common as oc  # noqa: E402
import file_lock               # noqa: E402 — session_control RMW lock (BUG-14)
import warnings_ledger         # noqa: E402 — R2-004: surface a refused stop on House Vitals
import error_surface           # noqa: E402 — OCT-04: bounded failure lines

REPO_ROOT = _HERE.parent
ENV_FILE = REPO_ROOT / ".env.letta"   # read for HEARTH_RAW_ERROR_DIAGNOSTICS only
# conductor.py and day_runtime.py are co-located in scripts/ (this dir).
DAY_RUNTIME = _HERE / "day_runtime.py"
CONDUCTOR_LOCK = oc.ORCHESTRA_ROOT / "conductor.lock"
RUNLOGS_DIR = oc.ORCHESTRA_ROOT / "runlogs"

TICK_SECONDS = 5.0                 # scheduler resolution
SHUTDOWN_GRACE_SECONDS = 180.0     # wait for children to run handoffs on stop

_STOP = {"requested": False}       # set by SIGTERM (systemctl stop)


def log(msg: str) -> None:
    print(f"[conductor {oc.iso(oc.utc_now())}] {msg}", flush=True)


class _ConductorLog:
    """error_surface's logger shape over log(): the bounded line goes through
    the same timestamped print the journal already reads."""

    def error(self, msg, *args) -> None:
        try:
            text = (msg % args) if args else str(msg)
        except Exception:
            text = str(msg)
        log(text)

    warning = error


def _log_failure(stage: str, e: BaseException, *, being=None,
                 context: dict | None = None) -> None:
    """OCT-04: ONE bounded line for a failure the loop survives — a ref, the
    stage, the being's name, the exception TYPE and a file:line stack; never
    its text (an SDK error's carries a response body, an OSError's a path).
    HEARTH_RAW_ERROR_DIAGNOSTICS adds the deliberate raw line."""
    error_surface.log_error(_ConductorLog(), error_surface.new_ref(), e,
                            stage=stage, being=being, context=context)


# ── single-instance guard ────────────────────────────────────────────────────
def _acquire_singleton() -> "object":
    oc.ensure_dirs()
    fd = os.open(str(CONDUCTOR_LOCK), os.O_RDWR | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit("conductor: another instance is already running")
    os.ftruncate(fd, 0)
    os.write(fd, json.dumps({"pid": os.getpid(),
                             "started": oc.iso(oc.utc_now())}).encode())
    os.fsync(fd)
    return fd  # keep open for the lifetime of the process


# ── manual-Session coexistence guard ─────────────────────────────────────────
def _manual_session_live(being: str) -> bool:
    """A Session runner is alive for this being — by the session_pid its
    session_control records and that process's argv (the rule the Hearth's
    own Session start uses, orchestra_common.session_runner_live). An
    unlocked look: _spawn_day looks again under the session_control lock."""
    return oc.session_runner_live(
        oc.read_json(_session_control_path(being), {}), being)


# ── child supervision ────────────────────────────────────────────────────────
class Child:
    __slots__ = ("being", "proc", "date", "started_at", "log_fh", "identity",
                 "claim_owed")

    def __init__(self, being: str, proc: subprocess.Popen, date: str,
                 log_fh, identity: str | None = None) -> None:
        self.being = being
        self.proc = proc
        self.date = date
        self.started_at = oc.iso(oc.utc_now())
        self.log_fh = log_fh
        self.identity = identity
        self.claim_owed = False    # D4: the durable claim write failed at spawn


_children: dict[str, Child] = {}   # being -> Child (one autonomous life each)


def _pid_alive(pid) -> bool:
    """NOT the day-claim rule any more (Kimi N3: that is
    orchestra_common.day_claim_live, which also reads the process's command
    line); nothing in this file calls it — kept only because tests still
    patch the name. True iff a process with this PID currently exists (mirrors
    ops_router._pid_alive; signal 0 is the existence/permission check). A
    missing/malformed/dead pid reads NOT alive — a stale claim to be adopted.
    An integer beyond the platform's pid range is malformed too: os.kill
    raises OverflowError (not an OSError) converting it, before any syscall.
    Never raises: the spawn guard, the arrival note, the console and Stop-all
    all read claims through it — the last three every program member's,
    disabled days too (Codex's confirming pass 4 on J3, finding 2). A JSON
    boolean is malformed as well: Python counts a bool as an int, so `true`
    would read as pid 1, which always exists (Grok's post-landing review of
    J3, finding 2)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except (OSError, OverflowError):
        return False
    return True


def _session_control_path(being: str):
    """The per-being session_control.json (the same path _graceful_stop_being
    and the runner's seed use). A patchable seam for hermetic tests."""
    return oc.BEINGS_ROOT / being / "Memory" / "session_control.json"


# Fixed, content-free. Never an argument list, a plan, or an error body.
_REFUSED_LAUNCH_LINE = (
    "this day's launch was refused before it could report how it finished\n")
_REFUSED_LAUNCH_WARNING = (
    "a day exited before it could report how it finished")


def _claim_still_ours(data: dict, pid, identity: str | None) -> bool:
    """True when this launch still owns the claim. A newer day writes a new
    pid and a new creation instant; a Session does not. Pid match alone is
    not enough once the pid can be reused."""
    if data.get("day_run_pid") != pid:
        return False
    claim_id = data.get("day_claim_created_at")
    if identity and claim_id not in (None, identity):
        return False
    return True


def _release_claim(being: str, pid, identity: str | None) -> str:
    """Pop this launch's claim fields if it still owns them.

    Returns 'released', 'superseded', or 'failed'. Never writes ended_by,
    ended_at, phase, day_summary, or date — those are a Session's fields too."""
    scp = _session_control_path(being)
    try:
        with file_lock.locked_file(scp, strict=True):
            data = oc.read_json(scp, {})
            if not _claim_still_ours(data, pid, identity):
                return "superseded"
            data.pop("day_run_pid", None)
            data.pop("day_claim_created_at", None)
            oc.atomic_write_json(scp, data)
            return "released"
    except Exception:  # noqa: BLE001 — lock or write failed; caller retries
        return "failed"


def _spawn_day(being: str, day: dict, date_local: str, mail_note: str) -> str:
    """Launch one autonomous day (scripts/day_runtime.py). Returns a result:
    STARTED / ALREADY_RUNNING / MANUAL_SESSION_LIVE / HELD_LOCAL_MODEL /
    SESSION_RECORD_UNREADABLE / HALTED / LAUNCH_FAILED. Callers record last_woken_date ONLY on STARTED."""
    try:
        oc.safe_being_name(being)   # single chokepoint for EVERY spawn path — a
        #  program.json key like "../../x" never reaches the runlog path or
        #  --being (the scheduler validates, start_now-all did not) (BUG-64)
    except ValueError:
        log(f"{being!r}: unsafe being name — not spawning")
        return "LAUNCH_FAILED"
    if oc.halt_active():
        log(f"{being}: HALT active — not spawning")
        return "HALTED"
    if being in _children and _children[being].proc.poll() is None:
        log(f"{being}: a day is already running — not spawning another")
        return "ALREADY_RUNNING"
    if _manual_session_live(being):
        log(f"{being}: a manual Session is live — deferring the autonomous day")
        return "MANUAL_SESSION_LIVE"
    # K-S1: one local model at a time. Starting this day would move the being
    # onto its local body — and the house serves ONE local body at a time, so
    # that would pull the model out from under another being's day or turn.
    # Held, not refused: nothing is recorded as woken, so the scheduler tries
    # again on the next tick; the reason is published on the being's card.
    conflict = _local_model_conflict(being, day)
    if conflict:
        if {k: v for k, v in _held.get(being, {}).items() if k != "by"} != conflict:
            doing = {"day": "has a day running",
                     "session": "has a Session running"}.get(
                         conflict["how"], "is mid-turn")
            log(f"{being}: day held — {conflict['other']} {doing} "
                f"on a different local model ({conflict['model']}); only one "
                f"local model runs at a time")
        _held[being] = dict(conflict, by=_held.get(being, {}).get("by", "schedule"))
        return "HELD_LOCAL_MODEL"
    _held.pop(being, None)
    # O1: the DURABLE whole-day claim. `_children` is process-local, so a
    # conductor restart that leaves a surviving day_runtime orphan would let a
    # scheduler tick OR a console start-now spawn a SECOND concurrent day (double
    # spend, interleaved daybooks). The claim (day_run_pid + day_claim_created_at
    # in session_control.json) makes "one autonomous life per being" durable
    # across a restart. Read the claim, spawn, and write the new claim under ONE
    # held session_control lock: the child pid is only known AFTER Popen, so the
    # guard READ must precede it and the claim WRITE must follow it — inside the
    # same lock the child's own seed waits on, so the seed reads THIS generation's
    # boundary. Fail closed: a claim we cannot acquire refuses the spawn — a
    # skipped day beats a double day.
    scp = _session_control_path(being)
    try:
        scp.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    proc = None
    log_fh = None
    plan_fd = None
    claim_owed = False
    try:
        with file_lock.locked_file(scp, strict=True):
            # Kimi M1 (the day's side of L10): a session record that is there
            # but cannot be read is not "no Session and no day" — both claims
            # live in it. Held, not started: nothing is recorded as woken, so
            # the next tick tries again.
            if oc.control_unreadable(scp):
                log(f"{being}: its session record (session_control.json in "
                    "its Memory folder) cannot be read, so the Conductor "
                    "cannot tell whether a Session or a day is already "
                    "running — day held; it is tried again on the next tick. "
                    "If nothing is running for it, the file is damaged: move "
                    "it out of the folder")
                return "SESSION_RECORD_UNREADABLE"
            data = oc.read_json(scp, {})
            claim_pid = data.get("day_run_pid")
            if oc.day_claim_live(data, being):
                log(f"{being}: a day is already running (durable claim, pid "
                    f"{claim_pid}) — not spawning another")
                return "ALREADY_RUNNING"
            # Kimi M1: one driver per being, on the day's side too. The look
            # for a Session above was taken before this lock; a Session start
            # publishes its session_pid under this same lock, so one that got
            # in between is seen here, before anything is spawned.
            if oc.session_runner_live(data, being):
                log(f"{being}: a manual Session is live — deferring the "
                    "autonomous day")
                return "MANUAL_SESSION_LIVE"
            # A missing / dead-pid claim is stale — adopt it. Capture the
            # creation instant ONCE: it is BOTH --spawned-at (the HR-006 boundary)
            # and the claim's created-at.
            created_at = oc.iso(oc.utc_now())
            # R06: the plan and the mail note go into an anonymous file BEFORE
            # the child exists. The write needs no reader, so it cannot block
            # this lock the way a full pipe would (the child's seed waits on
            # this same lock). argv keeps only routing: --being, --date,
            # --spawned-at, and the descriptor number. Never --day-json and
            # never --mail-note. An older day_runtime that does not know
            # --plan-fd exits on the unknown flag instead of starting with an
            # empty plan; that error names the flag, not the plan.
            try:
                plan_fd = oc.open_day_plan_fd(day, mail_note or "")
            except oc.DayPlanChannelError:
                log(f"{being}: the day plan could not be handed off — not spawning")
                return "LAUNCH_FAILED"
            except (OSError, TypeError, ValueError) as e:
                log(f"{being}: day plan could not be handed off "
                    f"({type(e).__name__}) — not spawning")
                return "LAUNCH_FAILED"
            RUNLOGS_DIR.mkdir(parents=True, exist_ok=True)
            log_path = RUNLOGS_DIR / f"{being}__{date_local}.log"
            try:
                log_fh = open(log_path, "a", encoding="utf-8")
            except OSError:
                log_fh = None
            argv = [sys.executable, str(DAY_RUNTIME),
                    "--being", being,
                    "--date", date_local,
                    # O1: --spawned-at is the claim's creation instant. The
                    # runner reads day_claim_created_at as the authoritative
                    # generation boundary and treats this as the fallback.
                    "--spawned-at", created_at,
                    "--plan-fd", str(plan_fd)]
            try:
                proc = subprocess.Popen(
                    argv,
                    stdout=log_fh if log_fh else subprocess.DEVNULL,
                    stderr=subprocess.STDOUT if log_fh else subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    pass_fds=(plan_fd,),
                    # NOT detached: stays in the conductor's process group so
                    # shutdown can reach it. day_runtime installs its own SIGTERM
                    # handler.
                )
            except OSError as e:
                log(f"{being}: failed to launch day_runtime "
                    f"({error_surface.brief(e)})")
                if log_fh:
                    log_fh.close()
                return "LAUNCH_FAILED"
            # Record the claim (the pid is known now) under the SAME held lock.
            data["day_run_pid"] = proc.pid
            data["day_claim_created_at"] = created_at
            data["day_launch_identity"] = created_at
            data["day_launch_date"] = date_local
            try:
                oc.atomic_write_json(scp, data)
            except Exception as e:  # noqa: BLE001 — never kill a spawned day over
                claim_owed = True                           # a bookkeeping write
                log(f"{being}: day claim write failed "
                    f"({type(e).__name__}); the in-process guard still holds "
                    "and the claim is written again on the next pass")
    except file_lock.LockUnavailable:
        log(f"{being}: session_control busy — not spawning (fail closed)")
        if log_fh:
            try:
                log_fh.close()
            except OSError:
                pass
        return "LAUNCH_FAILED"
    finally:
        if plan_fd is not None:
            try:
                os.close(plan_fd)
            except OSError:
                pass
    _children[being] = Child(being, proc, date_local, log_fh, created_at)
    if claim_owed:
        # D4: without the claim on disk only this process knows the day is
        # running — a Conductor restart could start a second one. Say so on
        # House Vitals; _reap_children writes the claim again while it lives.
        _children[being].claim_owed = True
        warnings_ledger.note("day_claim_write_failed",
                             f"the record that {being}'s day is running could "
                             "not be written; the Conductor keeps trying")
    _clear_refused_launch(being, date_local)
    log(f"{being}: autonomous day started (pid {proc.pid}, date {date_local})")
    return "STARTED"


def _identity_token(identity: str) -> str:
    token = "".join(ch if ch.isalnum() else "-" for ch in str(identity))
    return token.strip("-")[:160]


def _refusal_record_path(being: str, date: str, identity: str) -> Path:
    return (RUNLOGS_DIR / being
            / f"{date}__{_identity_token(identity)}__launch-refused")


def _refusal_record_paths(being: str, date: str) -> list[Path]:
    if not _is_date(date):
        return []
    run_dir = RUNLOGS_DIR / being
    try:
        if not run_dir.is_dir():
            return []
        found = [p for p in run_dir.glob(f"{date}__*__launch-refused")
                 if p.is_file()]
        old = run_dir / f"{date}__launch-refused"
        if old.is_file():
            found.append(old)
        return sorted(found)
    except OSError:
        return []


def _clear_refused_launch(being: str, date: str) -> None:
    """Drop this date's refusal records. A new start calls this after its own
    claim is written, so only earlier launches' records go."""
    if not _is_date(date):
        return
    try:
        oc.safe_being_name(being)
    except ValueError:
        return
    for path in _refusal_record_paths(being, date):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _write_refusal_record(being: str, date: str, identity: str) -> str:
    """One small record keyed by this launch's identity. 'wrote', 'exists',
    or 'failed'. Does not touch the flat capture or any per-run log."""
    if not _is_date(date) or not identity:
        return "failed"
    try:
        oc.safe_being_name(being)
    except ValueError:
        return "failed"
    try:
        path = _refusal_record_path(being, date, identity)
        if path.is_file():
            return "exists"
        oc.atomic_write_json(path, {
            "identity": identity,
            "ended_at": oc.iso(oc.utc_now()),
            "line": _REFUSED_LAUNCH_LINE.strip(),
        })
        return "wrote"
    except Exception:  # noqa: BLE001 — caller retries; the claim stays
        return "failed"


def _refusal_overlay(being: str, date: str, identity: str) -> dict | None:
    if not identity or not _is_date(date):
        return None
    path = _refusal_record_path(being, date, identity)
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and data.get("identity") not in (None, identity):
        return None
    ended = data.get("ended_at") if isinstance(data, dict) else None
    if not isinstance(ended, str) or not ended:
        ended = oc.iso(oc.utc_now())
    return {"ended_at": ended}


def _outcome_is_this_launch(data: dict, identity: str) -> bool:
    return bool(identity) and data.get("day_outcome_identity") == identity


def _keep_launch(data: dict, identity: str, date: str) -> None:
    if identity:
        data["day_launch_identity"] = identity
    if _is_date(date):
        data["day_launch_date"] = date


_noted_refusals: set[tuple[str, str]] = set()


def _note_launch_refused(_being: str) -> None:
    warnings_ledger.note("day_launch_refused", _REFUSED_LAUNCH_WARNING)


def _note_refusal_once(being: str, identity: str) -> None:
    key = (being, identity or "")
    if key in _noted_refusals:
        return
    _noted_refusals.add(key)
    _note_launch_refused(being)


def _settle_refused_launch(being: str, pid, identity: str | None,
                           date: str, *, owed: bool = False) -> str:
    """Write this launch's refusal record and release only its claim.

    Returns 'published', 'released', 'superseded', or 'failed'. A failed
    lock or write leaves the claim so the next tick can retry. A newer
    claim is not touched, and no record is written over it. `owed`: the
    claim write failed at spawn, so this launch owns no claim to match —
    still say so, unless another live day claim is already there."""
    scp = _session_control_path(being)
    try:
        with file_lock.locked_file(scp, strict=True):
            data = oc.read_json(scp, {})
            if not (owed and not oc.day_claim_live(data, being)):
                if not _claim_still_ours(data, pid, identity):
                    return "superseded"
            claim_id = data.get("day_claim_created_at")
            use_id = identity or (
                claim_id if isinstance(claim_id, str) and claim_id else "")
            if not use_id or not _is_date(date):
                data.pop("day_run_pid", None)
                data.pop("day_claim_created_at", None)
                oc.atomic_write_json(scp, data)
                return "released"
            _keep_launch(data, use_id, date)
            if _outcome_is_this_launch(data, use_id):
                data.pop("day_run_pid", None)
                data.pop("day_claim_created_at", None)
                oc.atomic_write_json(scp, data)
                return "released"
            if _write_refusal_record(being, date, use_id) == "failed":
                return "failed"
            data.pop("day_run_pid", None)
            data.pop("day_claim_created_at", None)
            oc.atomic_write_json(scp, data)
            return "published"
    except Exception:  # noqa: BLE001 — retry next tick; the child stays
        return "failed"


def _reconcile_one_dead_claim(being: str) -> None:
    """A restart has no child handle. Release a dead claim that stamped its
    own outcome. Otherwise write that launch's refusal record. A seed or a
    Session end is not an outcome. The date is the one stored with the launch."""
    scp = _session_control_path(being)
    note_id = None
    try:
        with file_lock.locked_file(scp, strict=True):
            data = oc.read_json(scp, {})
            pid = data.get("day_run_pid")
            identity = data.get("day_claim_created_at")
            if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
                return
            if not isinstance(identity, str) or not identity:
                return
            if oc.day_claim_live(data, being):
                return      # N3: a reused number is not a live day — swept
            if _outcome_is_this_launch(data, identity):
                data.pop("day_run_pid", None)
                data.pop("day_claim_created_at", None)
                oc.atomic_write_json(scp, data)
                return
            date = data.get("day_launch_date")
            if not _is_date(date):
                return
            if data.get("day_launch_identity") != identity:
                data["day_launch_identity"] = identity
            if _write_refusal_record(being, date, identity) == "failed":
                return
            data.pop("day_run_pid", None)
            data.pop("day_claim_created_at", None)
            oc.atomic_write_json(scp, data)
            note_id = identity
    except Exception:  # noqa: BLE001 — next tick retries; no false warning
        return
    if note_id:
        _note_refusal_once(being, note_id)


def _reconcile_dead_claims() -> None:
    try:
        prog = oc.read_json(oc.PROGRAM_PATH, {"schema_version": 1, "days": {}})
    except Exception:  # noqa: BLE001
        return
    for being in _program_days(prog):
        if being in _children:
            continue
        try:
            oc.safe_being_name(being)
        except ValueError:
            continue
        try:
            _reconcile_one_dead_claim(being)
        except Exception:  # noqa: BLE001
            continue


def _restamp_owed_claim(being: str, child: Child) -> None:
    """D4: write again the durable day claim whose write failed at spawn, for
    a child this process started and that is still running. The same lock and
    the same four fields as the spawn, with the same pid and creation instant
    (the child's --spawned-at), so every reader sees what the spawn meant to
    write. Never over another live day runner's claim, never into a record
    that cannot be read, never for a child that has exited (the reap settles
    that one). A failure leaves the claim owed; the next pass tries again."""
    scp = _session_control_path(being)
    try:
        with file_lock.locked_file(scp, strict=True):
            if oc.control_unreadable(scp):
                return
            data = oc.read_json(scp, {})
            if (data.get("day_run_pid") != child.proc.pid
                    and oc.day_claim_live(data, being)):
                return
            if child.proc.poll() is not None:
                return
            data["day_run_pid"] = child.proc.pid
            data["day_claim_created_at"] = child.identity
            data["day_launch_identity"] = child.identity
            data["day_launch_date"] = child.date
            oc.atomic_write_json(scp, data)
    except Exception:  # noqa: BLE001 — lock or write failed again; still owed
        return
    child.claim_owed = False
    log(f"{being}: the day claim that could not be written at the start is "
        "written now")


def _reap_children() -> None:
    try:
        _reconcile_dead_claims()
    except Exception:  # noqa: BLE001 — a dead-claim scan must not skip reaping
        pass
    done = []
    for being, child in _children.items():
        if child.proc.poll() is None:
            if child.claim_owed:
                _restamp_owed_claim(being, child)
            continue
        rc = child.proc.returncode
        log(f"{being}: day_runtime exited (rc={rc})")
        if child.log_fh:
            try:
                child.log_fh.close()
            except OSError:
                pass
        failed = (isinstance(rc, int) and not isinstance(rc, bool)
                  and rc != 0)
        if failed:
            outcome = _settle_refused_launch(
                being, child.proc.pid, child.identity, child.date,
                owed=child.claim_owed)
            if outcome == "failed":
                _note_refusal_once(being, child.identity or child.date)
                continue
            if outcome == "published":
                _note_refusal_once(being, child.identity or child.date)
            done.append(being)
            continue
        if child.claim_owed:
            # The claim was never written. A clean exit has nothing to release.
            done.append(being)
            continue
        released = _release_claim(being, child.proc.pid, child.identity)
        if released == "failed":
            continue
        if released == "released":
            _clear_refused_launch(being, child.date)
        done.append(being)
    for being in done:
        _children.pop(being, None)


# ── is this being's day live? (one rule for every reader) ───────────────────
def _day_is_live(being: str, scp: dict | None = None) -> bool:
    """True while `being`'s autonomous day is running: this Conductor's own
    live day_runtime child — or, after a Conductor restart, a surviving runner
    that is in no `_children` map but holds the DURABLE day claim (day_run_pid
    in session_control), live by the same rule _spawn_day uses to refuse a
    second day: the claim's process is this being's day runner
    (orchestra_common.day_claim_live — Kimi N3: a number since reused by
    something else is a stale claim, not a day). The one liveness rule for the ledger
    date, the arrival note, the console's running/phase, stop_all (Grok's
    manual review of J3, finding 3) and the service-stop shutdown (Grok's
    post-landing review, finding 1). `scp` is the being's session_control when
    the caller already read it. Never raises; unreadable reads "not live"."""
    child = _children.get(being)
    if child is not None and child.proc.poll() is None:
        return True
    if scp is None:
        try:
            scp = oc.read_json(_session_control_path(being), {})
        except Exception:  # noqa: BLE001 — unreadable: not live
            return False
    return oc.day_claim_live(scp, being)


def _live_days(candidates=None) -> list[str]:
    """The beings whose day is live right now (_day_is_live), from this
    Conductor's children and the program's beings — a surviving day was
    spawned from the program, so it is among them. Sorted; unsafe names are
    skipped (they never reach a session_control path)."""
    if candidates is None:
        candidates = _program_days(oc.read_json(oc.PROGRAM_PATH, {"days": {}}))
    live = []
    for b in sorted(set(_children) | set(candidates or ())):
        try:
            oc.safe_being_name(b)
        except ValueError:
            continue
        if _day_is_live(b):
            live.append(b)
    return live


# ── one local model at a time (K-S1) ─────────────────────────────────────────
# The house has one graphics card: one local body (a llama.cpp server or an
# Ollama model) is served at a time, and bringing up another takes the first
# one away — under a being's turn if one is in flight. Nothing enforced that:
# two due beings could start together on two local bodies, and a day could
# switch the model server under another being's turn. The spawn gate now holds
# a local-body day while ANOTHER being is busy on a DIFFERENT local body.
#
# What the Conductor can read, and what it cannot:
#   - "a day is running" is exact (_day_is_live — the durable claim);
#   - "a Session is running" is the recorded session_pid and its command
#     line (orchestra_common.session_runner_live) — the same look Session
#     start uses. A Session holds the turn lease only inside a turn, so
#     between turns the lease look alone missed it;
#   - "a turn is in flight" is the being's turn lease, probed without taking
#     it (oc.lease_busy) — exact at the instant of the probe. A turn that
#     starts AFTER the gate passed is not seen (the Lounge does not ask the
#     Conductor), so this half narrows the window; it does not close it;
#   - "which body is it on" is NOT read from Letta (the Conductor never talks
#     to Letta): it is the day plan's model for a live day, and otherwise the
#     model the Hearth last RECORDED for the being (the manifest's
#     runtime.model, written by every model apply; else the last day's
#     status). A being whose model was never recorded is not held against.
# The same local body on both sides is no conflict (one server serves both).
_LOCAL_BODY_PREFIXES = ("openai-proxy/", "ollama/")   # llama.cpp, Ollama

# being -> {"other", "model", "how": "day"|"session"|"turn",
#            "by": "schedule"|"start"}:
# the days the gate is holding. A marker only says "this day was tried and
# held"; whether it is STILL held is re-derived each tick (_assemble_state).
_held: dict[str, dict] = {}
# A scheduled hold dropped because the day is no longer due. Published once
# so the card can say the day did not start, until the day is started.
_missed: dict[str, dict] = {}
# A Start that was not acted on because the being was in the Lounge, or
# paused. Published on the same card field as a local-model hold, and
# cleared when the day starts or the wait ends.
_deferred: dict[str, dict] = {}


def _wait_clock(being: str, how: str) -> str | None:
    """HH:MM, in the house's zone, when this wait ends. None if it
    cannot be read — the card then does not invent a time."""
    try:
        path = (oc._pause_path(being) if how == "paused"
                else oc._floor_path(being))
        data = oc.read_json(path, {})
        exp = data.get("expires_at") if isinstance(data, dict) else None
        if not isinstance(exp, str) or not exp:
            return None
        at = datetime.fromisoformat(exp.replace("Z", "+00:00"))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        prog = oc.read_json(oc.PROGRAM_PATH, {})
        if not isinstance(prog, dict):
            prog = {}
        return at.astimezone(oc.tz_for(prog)).strftime("%H:%M")
    except Exception:  # noqa: BLE001
        return None


def _note_start_deferred(being: str) -> None:
    """Remember why Start was not acted on, for the day's card."""
    try:
        if oc.pause_active(being):
            how = "paused"
        elif oc.floor_active(being):
            how = "floor"
        else:
            _deferred.pop(being, None)
            return
        _deferred[being] = {"how": how, "until": _wait_clock(being, how)}
    except Exception:  # noqa: BLE001
        return


def _local_body(handle):
    """`handle` when it names a local body (llama.cpp / Ollama), else None."""
    if isinstance(handle, str) and handle.startswith(_LOCAL_BODY_PREFIXES):
        return handle
    return None


def _recorded_model(being: str):
    """The model the Hearth last recorded `being` on: the manifest's
    runtime.model, else the model its last day published. None when neither
    says. Never raises, never talks to Letta."""
    try:
        runtime = being_config.load(being).get("runtime")
        model = runtime.get("model") if isinstance(runtime, dict) else None
        if isinstance(model, str) and model:
            return model
    except Exception:  # noqa: BLE001 — no manifest / unreadable: fall through
        pass
    try:
        model = oc.read_json(_session_control_path(being), {}).get("model")
    except Exception:  # noqa: BLE001
        return None
    return model if isinstance(model, str) and model else None


def _house_beings() -> set:
    """Every being with a manifest in the house — a being with no day plan can
    still be mid-turn in the Lounge. Names only; unreadable -> none."""
    try:
        return {p.stem for p in being_config.BEINGS_ROOT.glob("*.yaml")}
    except OSError:
        return set()


def _turn_in_flight(being: str) -> bool:
    """Is `being`'s turn lease held right now (a probe; it takes nothing)?"""
    try:
        return bool(oc.lease_busy(being))
    except Exception:  # noqa: BLE001 — could not look: not a reason to hold
        return False


def _local_model_conflict(being: str, day: dict):
    """Why `being`'s day must not start now, or None: {"other", "model",
    "how"} — another being whose day is running ("day"), whose Session
    runner is alive ("session"), or whose turn is in flight ("turn") on a
    local body DIFFERENT from the one this day would run on. A day on an
    API model, or on a body nobody can name, is never held. The same local
    body is not a conflict. Never raises: a gate that cannot look holds
    nothing (and logs why)."""
    try:
        plan_model = day.get("model") if isinstance(day, dict) else None
        mine = _local_body(plan_model or _recorded_model(being))
        if not mine:
            return None
        days = _program_days(oc.read_json(oc.PROGRAM_PATH, {"days": {}}))
        for other in sorted(set(days) | set(_children) | _house_beings()):
            if other == being:
                continue
            try:
                oc.safe_being_name(other)
            except ValueError:
                continue
            try:
                scp = oc.read_json(_session_control_path(other), {})
            except Exception:  # noqa: BLE001
                scp = {}
            if _day_is_live(other, scp):
                how = "day"
                theirs = [days.get(other, {}).get("model"),
                          _recorded_model(other)]
            elif oc.session_runner_live(scp, other):
                how = "session"
                # The model the runner last published, else the one the
                # start recorded. Not the manifest: a Session can be on a
                # segment the home model does not name.
                theirs = [scp.get("current_model") or scp.get("model")]
            elif _turn_in_flight(other):
                how = "turn"
                theirs = [_recorded_model(other)]
            else:
                continue
            for handle in theirs:
                body = _local_body(handle)
                if body and body != mine:
                    return {"other": other, "model": body, "how": how}
        return None
    except Exception as e:  # noqa: BLE001
        _log_failure("conductor_local_model_gate", e, being=being)
        return None


def local_hold_words(conflict: dict) -> str:
    """The plain refusal for one _local_model_conflict result. Names the
    other being and the Stop control on the page that owns that hold.
    Kept short: the Well-Being Center shows the first 200 characters."""
    other = conflict.get("other") or "Another being"
    body = conflict.get("model") or "another local model"
    how = conflict.get("how")
    if how == "day":
        return (f"{other}'s day is running on another local model ({body}); "
                "only one local model runs at a time. Stop that day from the "
                "Orchestra, or wait for it to finish.")
    if how == "session":
        return (f"{other}'s Session is running on another local model "
                f"({body}); only one local model runs at a time. Stop that "
                "Session on the Sessions page.")
    return (f"{other} is mid-turn on another local model ({body}); only one "
            "local model runs at a time. Try again when that turn has "
            "finished.")


def model_switch_refusal(being: str, target_model: str):
    """Why `being` must not be switched onto `target_model` right now, in
    plain words, or None (Kimi M2, 2026-10-11). The day-spawn rule above,
    read from the other side — by the Well-Being Center's model apply and
    the Lounge's model switch, which were gated on the turn lease only (a
    day holds it per turn, so between turns a switch went through):
      (a) the being's OWN day is running — its model is the day's;
      (b) the target is a local body and ANOTHER being is busy on a
          different one (_local_model_conflict: a live day, a live Session,
          or a turn in flight).
    Read-only; never raises; a gate that cannot look refuses nothing."""
    if _day_is_live(being):
        return (f"{being}'s autonomous day is running, so its model cannot "
                "be changed now. Stop the day from the Orchestra, or wait "
                "for it to end (a stopped day still has its closing turn to "
                "finish).")
    conflict = _local_model_conflict(being, {"model": target_model})
    if not conflict:
        return None
    return local_hold_words(conflict)


# ── mail note: a real, useful arrival fact (who else is awake right now) ─────-
def _mail_note(being: str, candidates=None) -> str:
    """O3: the arrival card's one line about the rest of the house — the NAMES
    of the beings whose autonomous day is live right now (_day_is_live: a
    running day_runtime child of this Conductor, or a day that survived a
    Conductor restart), never the waking being itself; "" when no one else is
    awake, so the card says nothing. Passed to the child on the plan
    descriptor, never as --mail-note.
    `candidates` is the program's days when the caller has them. (It used to
    list every other ENABLED program day, running or not, and pointed at a
    "Commons" that is not a place.)"""
    others = [b for b in _live_days(candidates) if b != being]
    if not others:
        return ""
    return "Also awake in the Hearth right now: " + ", ".join(others) + "."


# ── command handling ─────────────────────────────────────────────────────────
def _persist_armed(value: bool) -> None:
    """Write program.armed without disturbing the rest of the program."""
    # GPT-NEW-008: hold the program.json RMW lock across read->flip->write (the
    # SAME sibling-dotfile file_lock _graceful_stop_being uses below for
    # session_control — BUG-14). Without it this armed flip and a concurrent
    # schedule save (orchestra_router.put_program) or the router's own
    # _persist_armed_direct read the same version and the last write drops the
    # other's change (a lost arm, or a save that resurrects stale armed).
    with file_lock.locked_file(oc.PROGRAM_PATH, strict=True):   # R2-004: fail closed
        prog = oc.read_json(oc.PROGRAM_PATH, {"schema_version": 1, "days": {}})
        prog["armed"] = bool(value)
        # O3-02: WHEN the Orchestra was opened. A wake time that had already
        # passed by then is not started that day (_due_today).
        oc.stamp_armed_at(prog, bool(value))
        oc.atomic_write_json(oc.PROGRAM_PATH, prog)


def _graceful_stop_being(being: str) -> None:
    """Write the Sessions stop signal so the day-runner finishes its turn, runs
    its handoff, and exits."""
    scp = oc.BEINGS_ROOT / being / "Memory" / "session_control.json"
    # BUG-14: hold the sibling-dotfile RMW lock so this stop_requested can't be
    # dropped by a status/turn writer reading between our read and write.
    # R2-004: fail-closed, but a STOP must never be silently dropped. The strict
    # acquire already waits (a stop is worth waiting for); if it still refuses,
    # record it on House Vitals and re-raise so the caller surfaces the failure.
    try:
        with file_lock.locked_file(scp, strict=True):
            data = oc.read_json(scp)
            data["stop_requested"] = True
            data["stop_requested_at"] = oc.iso(oc.utc_now())
            data["stop_requested_by"] = "conductor"
            oc.atomic_write_json(scp, data)
    except file_lock.LockUnavailable:
        warnings_ledger.note("session_stop_refused",
                             f"conductor stop for {being} could not be written "
                             "(settings busy)")
        raise


def _program_days(prog) -> dict:
    """The program's days mapping, SHAPE-GUARDED at consumption (review O3):
    the Conductor reads program.json straight from disk, so a hand-edited
    non-dict `days` (or a non-dict day value) used to raise AttributeError
    out of _schedule/_assemble_state on EVERY tick — no wakes, state.json
    frozen — while the conductor still probed as alive. Mirrors the
    clamp-at-consumption pattern (BUG-66)."""
    days = prog.get("days", {}) if isinstance(prog, dict) else {}
    if not isinstance(days, dict):
        return {}
    return {b: d for b, d in days.items() if isinstance(d, dict)}


def _handle_commands(state: dict) -> dict:
    for path, cmd in oc.drain_commands():
        action = cmd.get("action")
        being = cmd.get("being")
        log(f"command: {action}" + (f" {being}" if being else ""))
        mark = True
        try:
            if action == "arm":
                _persist_armed(True)
            elif action == "disarm":
                # Stops NEW wakes; running days continue to their handoff.
                _persist_armed(False)
            elif action == "reload":
                pass  # program is re-read every tick anyway
            elif action == "clear_halt":
                oc.clear_halt()
            elif action == "start_now":
                prog = oc.read_json(oc.PROGRAM_PATH, {"days": {}})
                days = _program_days(prog)   # O3 shape guard
                date_local = oc.now_local(prog).strftime("%Y-%m-%d")
                targets = ([being] if being
                           else [b for b, d in days.items()
                                 if d.get("enabled", True)])
                for b in targets:
                    day = days.get(b)
                    if not day:
                        continue
                    if oc.day_should_wait(b):
                        # a manual pause or a live Steward floor — don't wake a
                        # being the Steward believes is held; clear the pause to
                        # force it. Mirrors the scheduler. (BUG-65)
                        # The card says why, through the same held line a
                        # local-model hold uses. Cleared when the day starts.
                        _note_start_deferred(b)
                        log(f"start_now {b}: paused / live floor — not waking")
                        continue
                    res = _spawn_day(b, day, date_local, _mail_note(b, days))
                    if res == "STARTED":
                        _deferred.pop(b, None)
                        state.setdefault("beings", {}).setdefault(
                            b, {})["last_woken_date"] = date_local
                    else:
                        log(f"start_now {b}: {res}")
                        if res == "HELD_LOCAL_MODEL" and b in _held:
                            # A Start is one request: it is not retried, and
                            # the card says to press Start again (K-S1).
                            _held[b]["by"] = "start"
            elif action == "pause":
                if being:
                    oc.set_pause(being, holder="steward", ttl_s=24 * 3600)
            elif action == "resume":
                if being:
                    oc.clear_pause(being)   # clears only the pause, never the floor
            elif action == "stop":
                if being:
                    _graceful_stop_being(being)
            elif action == "stop_all":
                oc.engage_halt(reason=cmd.get("issued_by", "steward"))
                _persist_armed(False)
                # Every LIVE day: this Conductor's children and a day that
                # survived a Conductor restart alike (Grok's manual review of
                # J3, finding 3) — never a dead claim.
                for b in _live_days():
                    _graceful_stop_being(b)
        except Exception as e:  # noqa: BLE001
            _log_failure("conductor_command", e, being=being,
                         context={"action": action})
            if action in ("stop", "stop_all"):
                # O2 (review): an ACCEPTED stop is never silently consumed —
                # a failed graceful-stop write (lock refusal, disk error)
                # leaves the command in the spool for the next tick's retry
                # instead of dropping it while the day runs on.
                mark = False
        finally:
            if mark:
                oc.mark_processed(path)
    return state


# ── scheduling ───────────────────────────────────────────────────────────────
def _later_than(stamp, moment) -> bool:
    """True when the ISO instant `stamp` is later than the aware datetime
    `moment`. Absent or unreadable -> False (it holds nothing back)."""
    if not isinstance(stamp, str) or not stamp:
        return False
    try:
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    try:
        return at > moment
    except TypeError:      # a clock with no zone cannot be compared
        return False


def _due_today(day: dict, prog: dict) -> bool:
    """True if the being's wake time has arrived (or passed) for today — and
    the day was scheduled for it BEFORE it arrived (O3-02).

    Opening the Orchestra at 3 pm used to start, within seconds and all
    together, every day whose wake time (09:00, say) had already passed; so
    did saving such a wake time while the Orchestra was open. A wake time is
    now started only if it arrived AFTER the Orchestra was opened
    (program.armed_at) and after the day's wake time was last set
    (day.wake_set_at — the save that set it or switched the day on). One that
    had already passed waits for its next scheduled time (tomorrow), or for an
    explicit Start. A stamp that is absent (a program written before this
    rule) holds nothing back."""
    hhmm = oc.parse_hhmm(day.get("wake", "")) if day.get("wake") else None
    if hhmm is None:
        return False  # no wake time => only start_now wakes this being
    now = oc.now_local(prog)
    wake_at = now.replace(hour=hhmm[0], minute=hhmm[1], second=0, microsecond=0)
    if now < wake_at:
        return False
    return not (_later_than(prog.get("armed_at"), wake_at)
                or _later_than(day.get("wake_set_at"), wake_at))


def _schedule(state: dict) -> dict:
    prog = oc.read_json(oc.PROGRAM_PATH, {"schema_version": 1, "days": {}})
    armed = bool(prog.get("armed"))
    if not armed or oc.halt_active():
        return state
    date_local = oc.now_local(prog).strftime("%Y-%m-%d")
    for being, day in _program_days(prog).items():   # O3 shape guard
        try:
            oc.safe_being_name(being)
        except ValueError:
            continue
        if not day.get("enabled", True):
            continue
        if oc.day_should_wait(being):
            continue  # manual pause or live Steward floor — don't start a day
        bstate = state.setdefault("beings", {}).setdefault(being, {})
        if bstate.get("last_woken_date") == date_local:
            continue  # already woke today
        if being in _children and _children[being].proc.poll() is None:
            continue  # a day is running
        if not _due_today(day, prog):
            continue
        if _spawn_day(being, day, date_local,
                      _mail_note(being, _program_days(prog))) == "STARTED":
            bstate["last_woken_date"] = date_local
    return state


# ── state assembly ───────────────────────────────────────────────────────────
def _is_date(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is not None


def _day_ledger_date(being: str, scp: dict, child_alive: bool,
                     date_local: str, prog: dict) -> str:
    """O7: the local date the being's CURRENT day ledgers (and logs) under.

    The runner ledgers every turn under the date its day BEGAN (its --date),
    so totalling under the clock's date showed zeros once a day ran past
    midnight. A running day reads the date this Conductor spawned it for; a
    day still running after a Conductor restart — in no `_children` map, but
    holding the DURABLE day claim — reads the date it ran under; so does a day
    that ENDED today (the runner seeds its date into session_control); a day
    that ended on an earlier date — or no runner date at all — reads today's
    date (no day today: zeros, as before)."""
    child = _children.get(being)
    if child_alive and child is not None and _is_date(child.date):
        return child.date
    run_date = scp.get("date")
    if not _is_date(run_date):
        return date_local
    # Codex on J3, finding 5: a surviving runner's claim (day_run_pid) is live
    # by the SAME rule _spawn_day uses to refuse a second day — its pid exists
    # (_day_is_live, the one rule every reader shares).
    if child_alive or _day_is_live(being, scp):
        return run_date
    try:
        ended = datetime.fromisoformat(str(scp.get("ended_at")).replace("Z", "+00:00"))
        if ended.tzinfo is None:
            ended = ended.replace(tzinfo=timezone.utc)
        if ended.astimezone(oc.tz_for(prog)).strftime("%Y-%m-%d") == date_local:
            return run_date
    except (ValueError, TypeError):
        pass
    return date_local


def _assemble_state(state: dict) -> dict:
    prog = oc.read_json(oc.PROGRAM_PATH, {"schema_version": 1, "days": {}})
    date_local = oc.now_local(prog).strftime("%Y-%m-%d")
    beings_out: dict = {}
    for being, day in _program_days(prog).items():   # O3 shape guard
        try:
            oc.safe_being_name(being)
        except ValueError:
            continue
        scp = oc.read_json(oc.BEINGS_ROOT / being / "Memory" / "session_control.json")
        child_alive = (being in _children and _children[being].proc.poll() is None)
        # Grok's manual review of J3, finding 3: a day that survived a
        # Conductor restart is LIVE for the console too (running, its phase),
        # not only for the ledger date — the one rule, _day_is_live.
        live = _day_is_live(being, scp)
        launch_id = scp.get("day_launch_identity")
        launch_date = scp.get("day_launch_date")
        refusal = None
        if (not live and isinstance(launch_id, str) and launch_id
                and _is_date(launch_date)
                and not _outcome_is_this_launch(scp, launch_id)):
            refusal = _refusal_overlay(being, launch_date, launch_id)
        day_date = launch_date if refusal else _day_ledger_date(
            being, scp, child_alive, date_local, prog)
        # K-S1: is this day STILL held by the one-local-model rule? Derived
        # now, never remembered: a marker (_held) only says the day was tried
        # and held; it is shown while the same check still holds it, and
        # dropped the moment it does not (or the day is live, or a scheduled
        # hold has nothing left to retry it because the Orchestra is closed).
        prev = state.get("beings", {}).get(being, {})
        held = None
        if being in _held:
            by = _held[being].get("by", "schedule")
            fresh = None
            due = bool(prog.get("armed")) and _due_today(day, prog)
            # A scheduled hold is kept only while the day is still due.
            # Re-saving a held day's wake to a time already past used to
            # leave the card promising a start the scheduler will not make.
            if not live and (by == "start" or due):
                fresh = _local_model_conflict(being, day)
            if fresh:
                held = _held[being] = dict(fresh, by=by)
                _missed.pop(being, None)
            else:
                dropped = _held.pop(being, None)
                # Dropped because the day is no longer due, not because the
                # other being finished and not because the Orchestra closed.
                if (dropped and by == "schedule" and not live and not due
                        and bool(prog.get("armed"))):
                    how = dropped.get("how")
                    _missed[being] = {
                        "other": dropped.get("other") or "another being",
                        "how": how if how in ("day", "session", "turn") else "day",
                    }
        if being in _missed and (live or held
                                 or prev.get("last_woken_date") == date_local):
            _missed.pop(being, None)
        # A Start that was not acted on (Lounge floor, or a pause). Shown
        # on the same card field as a local-model hold, and only while that
        # is not already the reason. Cleared when the day is running, or
        # when the wait itself has ended.
        if live:
            _deferred.pop(being, None)
        elif held is None and being in _deferred:
            if oc.day_should_wait(being):
                how = "paused" if oc.pause_active(being) else "floor"
                # The floor can be extended after Start. Say the time it
                # ends now, not the time it ended when Start was pressed.
                until = _wait_clock(being, how)
                _deferred[being] = {"how": how, "until": until}
                held = {"how": how, "by": "start", "other": being,
                        "until": until or ""}
            else:
                _deferred.pop(being, None)
        led = oc.ledger_total(being, day_date)
        # §9 console fields. day_runtime publishes per-turn status into the
        # being's session_control.json; the Conductor reads those + the ledger
        # and is the SOLE state.json author. Metadata + the being's curated
        # day_summary ONLY — no note content, transcript, block values, or ids.
        beings_out[being] = {
            "enabled": bool(day.get("enabled", True)),
            "wake": day.get("wake"),
            "running": bool(live),
            "phase": scp.get("phase") if live else (
                "ended" if scp.get("ended_at") else "idle"),
            "day_date": day_date,      # O7: the date the counts (and the log) are for
            "current_place": scp.get("current_place"),
            "model": scp.get("model"),
            "turns_today": led.get("turns", 0),
            "tokens_today": led.get("total_tokens", 0),
            "cost_today_usd": led.get("cost_usd", 0.0),
            "cost_estimate_unknown": bool(scp.get("cost_estimate_unknown", False)),
            "cost_ceiling_usd": day.get("daily_cost_ceiling_usd"),
            # Show the ENFORCED cap, not the raw program value: the day-runner
            # clamps at consumption (oc.clamp_inner_step_cap), so a hand-edited
            # program.json must not make the console display a brake setting
            # the runtime doesn't actually run with.
            "inner_step_cap": oc.clamp_inner_step_cap(
                day.get("inner_step_cap", oc.DEFAULT_INNER_STEP_CAP)),
            "token_budget": day.get("daily_token_budget"),
            "winding_down": bool(scp.get("winding_down", False)),
            "places_visited_today": scp.get("places_visited_today", {}),
            "produced": scp.get("produced", {}),
            "threads_touched": scp.get("threads_touched", 0),
            "notes_for_grant_pending": scp.get("notes_for_grant_pending", 0),
            "day_summary": scp.get("day_summary", ""),
            "last_woken_date": prev.get("last_woken_date"),
            "ended_by": scp.get("ended_by"),
            "ended_at": scp.get("ended_at"),
            "floor_held": oc.floor_active(being),
            "paused": oc.pause_active(being),
            "stop_requested": bool(scp.get("stop_requested")),
            "attention_flag": bool(scp.get("attention_flag", False)),
            # K-S1: {"other", "model", "how", "by"} while the one-local-model
            # rule holds this day, else None. Names and a model handle only.
            "held": held,
            # A scheduled hold dropped because the day was no longer due.
            # {"other", "how"} — the card says the day did not start.
            "missed": dict(_missed[being]) if being in _missed else None,
        }
        if refusal:
            beings_out[being]["running"] = False
            beings_out[being]["phase"] = "ended"
            beings_out[being]["ended_by"] = "error"
            beings_out[being]["ended_at"] = refusal["ended_at"]
            beings_out[being]["day_summary"] = ""
    for gone in [b for b in _held if b not in beings_out]:
        _held.pop(gone, None)      # no longer in the program: nothing to show
    for gone in [b for b in _missed if b not in beings_out]:
        _missed.pop(gone, None)
    for gone in [b for b in _deferred if b not in beings_out]:
        _deferred.pop(gone, None)
    out = {
        "schema_version": 1,
        "conductor": {"running": True, "pid": os.getpid(),
                      "armed": bool(prog.get("armed")),
                      "halted": oc.halt_active(),
                      "timezone": prog.get("timezone") or oc.HEARTH_TZ_DEFAULT,
                      "tick_seconds": TICK_SECONDS},
        "beings": beings_out,
    }
    # Keep last_woken_date bookkeeping in the in-memory state, too.
    state["beings"] = state.get("beings", {})
    for b, v in beings_out.items():
        state["beings"].setdefault(b, {})["last_woken_date"] = v["last_woken_date"]
    oc.write_state(out)
    return state


# ── shutdown ─────────────────────────────────────────────────────────────────
# Grok's post-landing review of J3, finding 1: a `systemctl restart
# hearth-conductor` runs _shutdown, and returning from it is what lets
# KillMode=mixed SIGKILL every process left in the unit. So it stops, waits
# out and — at the deadline — SIGTERMs every LIVE day by the one rule
# (_live_days): this Conductor's children AND a day an earlier Conductor
# started that survived it (a live durable claim, no child of ours). A
# survivor has no Popen here. It is followed through a Linux pidfd on its
# claim's pid (_PidHandle), taken BEFORE checking that the process is the
# being's day runner, and every later liveness poll and the deadline SIGTERM
# go through that descriptor — so they reach that process or nothing, never a
# later process given its number (Codex's confirming pass 6 on J3, finding 1:
# a check-then-kill on the number could signal a replacement). A claim
# outlives its day (the runner never clears its own) and its number can be
# reused, so a claim that names no running day runner for its being, or one
# no pidfd can be had for, gets the stop but is never waited on or
# signalled. Limit: _live_days sees the program's beings and our children,
# so a surviving day whose being was taken out of the program after its
# Conductor died is not seen here; program membership covers a deploy restart.
_PROC_ROOT = Path("/proc")


class _PidHandle:
    """A Linux pidfd (os.pidfd_open) on one process. Liveness and SIGTERM go
    through the descriptor, so they reach THAT process or nothing — never a
    later process that reuses its number. Opening raises as os.pidfd_open
    does (ProcessLookupError: already gone). A seam for hermetic tests.

    alive() means STILL RUNNING, not merely "still has a process-table entry"
    (Codex's confirming pass 7 on J3): a day runner that has exited but that
    nothing has collected yet — a zombie — still answers signal 0, through a
    pidfd as by number, so signal 0 alone made the shutdown wait out the whole
    grace on a day that had already finished, SIGTERM it and report it "still
    running" and hard-killed. The kernel marks a pidfd readable the moment its
    process exits, collected or not, so readability is asked first."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._fd = os.pidfd_open(pid)

    def alive(self) -> bool:
        if self._fd is None:
            return False
        try:
            poller = select.poll()
            poller.register(self._fd, select.POLLIN)
            events = poller.poll(0)
        except Exception:  # noqa: BLE001 — no answer from poll: the signal-0
            events = None  # answer below stands, as before. Never raises.
        if events:
            # Readable: it has exited (POLLIN; POLLHUP too once collected) —
            # or the descriptor itself is gone (POLLNVAL). Not running.
            return False
        try:
            signal.pidfd_send_signal(self._fd, 0)
        except PermissionError:
            return True       # exists, owned by another user
        except OSError:
            return False      # it has ended (ESRCH), or the descriptor is gone
        return True

    def terminate(self) -> None:
        if self._fd is None:
            return
        try:
            signal.pidfd_send_signal(self._fd, signal.SIGTERM)
        except OSError:
            pass              # it has ended: there is no one to signal

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


_PYTHON_EXE = re.compile(rb"python[0-9.]*")
_NEGATIVE_NUMBER = re.compile(rb"-\d+|-\d*\.\d+")


def _runner_being(argv: list) -> bytes | None:
    """The being a day-runner command line runs, or None when it is not one.
    The shape must be the launch _spawn_day emits — a Python interpreter, then
    day_runtime.py in the SCRIPT position (not merely somewhere in the
    arguments) — and the tail is read for --being as the runner's argparse
    reads it (Codex's confirming pass 6 on J3, finding 2): the last
    `--being V` / `--being=V` wins; an empty argument stays an argument; a
    `--being` with no value after it, or followed by what argparse takes for
    an option, an abbreviation argparse finds ambiguous with --beings-root
    (--b … --bein), and anything after `--` select nothing."""
    if len(argv) < 2 or not _PYTHON_EXE.fullmatch(os.path.basename(argv[0])):
        return None
    if os.path.basename(argv[1]) != DAY_RUNTIME.name.encode():
        return None
    chosen = None
    tail = argv[2:]
    i = 0
    while i < len(tail):
        tok = tail[i]
        if tok == b"--":
            break
        if tok == b"--being":
            nxt = tail[i + 1] if i + 1 < len(tail) else None
            if nxt is None or (nxt.startswith(b"-") and nxt != b"-"
                               and not _NEGATIVE_NUMBER.fullmatch(nxt)):
                return None
            chosen = nxt
            i += 2
            continue
        name, sep, value = tok.partition(b"=")
        if sep and name == b"--being":
            chosen = value
        elif name.startswith(b"--b") and b"--being".startswith(name):
            return None
        i += 1
    return chosen


def _is_day_runtime(pid, being: str) -> bool:
    """True iff process `pid` is a day_runtime.py run for `being`: its command
    line (<_PROC_ROOT>/<pid>/cmdline, NUL-separated, empty arguments kept) is
    a day-runner launch whose --being is `being` (_runner_being). Never
    raises; anything unreadable or malformed is False."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if not being:
        return False
    try:
        raw = (_PROC_ROOT / str(pid) / "cmdline").read_bytes()
    except (OSError, ValueError):
        return False
    if raw.endswith(b"\0"):
        raw = raw[:-1]
    return _runner_being(raw.split(b"\0")) == os.fsencode(being)


def _surviving_runners(live, held: list) -> dict:
    """The live days that are not this Conductor's children — days an earlier
    Conductor started — as {being: {"pid", "date", "handle"}}. Each is held by
    a _PidHandle opened on its claim's pid FIRST; then its command line must
    name the being's day runner (_is_day_runtime), and the handle must still
    be alive after that read — so the line read was that process's, not a
    successor's. A claim that fails (no valid pid, no running process, no
    pidfd on this host, not its day runner) is logged and left out: it still
    gets the stop, like every live day, but nothing waits on it or signals
    it.

    `held` is the CALLER's list of every handle to close. Each handle is
    appended to it the moment it exists — before its identity is checked,
    before anything is logged — so the caller's cleanup owns it even when
    this function raises partway (a log line that cannot be written, say):
    a handle already collected for one survivor, and one just opened for the
    next, are both closed by the caller. A handle closed here early stays in
    `held`; closing it again is a no-op."""
    out: dict = {}
    for being in live:
        if being in _children:
            continue
        try:
            scp = oc.read_json(_session_control_path(being), {})
        except Exception:  # noqa: BLE001 — unreadable: nothing to follow
            scp = {}
        pid = scp.get("day_run_pid") if isinstance(scp, dict) else None
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            log(f"{being}: its day claim holds no valid pid — stop requested; "
                "nothing to wait on or signal")
            continue
        try:
            handle = _PidHandle(pid)
        except Exception as e:  # noqa: BLE001 — ended, or no pidfd on this host
            log(f"{being}: no safe handle on its day claim's process (pid "
                f"{pid}, {type(e).__name__}) — stop requested; nothing to wait "
                "on or signal")
            continue
        held.append(handle)     # owned by the caller's cleanup from here on
        if _is_day_runtime(pid, being) and handle.alive():
            out[being] = {"pid": pid, "date": scp.get("date"),
                          "handle": handle}
        else:
            handle.close()
            log(f"{being}: its day claim (pid {pid}) does not name a running "
                "day runner for it — stop requested; nothing to wait on or "
                "signal")
    return out


def _stop_and_wait_out(live, survivors: dict) -> None:
    """The service stop itself, for _shutdown: ask every live day to stop,
    wait out the grace, SIGTERM whoever is still running at the deadline, and
    name whoever is still running as this process is about to exit.
    `survivors` is _surviving_runners' mapping. Nothing here closes a
    survivor's handle — _shutdown does, on every way out of this function."""
    for being in sorted(set(_children) | set(live)):
        try:
            _graceful_stop_being(being)
        except file_lock.LockUnavailable:
            # R2-004: the refused stop is already recorded on House Vitals by
            # _graceful_stop_being — don't abort the broadcast to the OTHER
            # children over it; each day-runner also stops on its next HALT/stop
            # poll during the reap below. Per-being isolated, surfaced not silent.
            log(f"shutdown: stop signal for {being} deferred (settings busy) "
                "— recorded on House Vitals; it stops on its next poll")
        except Exception as e:  # noqa: BLE001 — nor over any other failed write
            _log_failure("conductor_shutdown_stop", e, being=being)
    deadline = time.monotonic() + SHUTDOWN_GRACE_SECONDS
    while time.monotonic() < deadline:
        _reap_children()
        survivors = {b: s for b, s in survivors.items()
                     if s["handle"].alive()}
        if not _children and not survivors:
            break
        time.sleep(2.0)
    # Anyone still alive gets a SIGTERM (day-runner handler -> finish + handoff).
    for being, child in list(_children.items()):
        if child.proc.poll() is None:
            log(f"{being}: still running at grace deadline — SIGTERM")
            try:
                child.proc.terminate()
            except Exception:
                pass
    for being, s in survivors.items():
        if s["handle"].alive():
            log(f"{being}: still running at grace deadline (pid {s['pid']}, a "
                "day an earlier Conductor started) — SIGTERM")
            s["handle"].terminate()
    time.sleep(3.0)
    _reap_children()
    # LEGIBILITY at the hard-kill boundary: any child still alive past this
    # point is NOT ended by us — with KillMode=mixed, systemd SIGKILLs the
    # unit's remaining processes the moment this process exits. That is a
    # hard, mid-turn end (no wrap, no archive/prune, no distinct exit line of
    # its own), so say so distinctly here — in the conductor journal AND in
    # the day's own log file — instead of exiting as if the stop were clean.
    for being, child in list(_children.items()):
        if child.proc.poll() is None:
            log(f"{being}: STILL RUNNING at conductor exit (pid {child.proc.pid}) "
                f"— the service manager will SIGKILL it now; the day ends hard, "
                f"mid-turn, without its wrap or archive")
            if child.log_fh:
                try:
                    child.log_fh.write(
                        f"[conductor {oc.iso(oc.utc_now())}] day hard-killed at "
                        f"service stop: the shutdown grace "
                        f"({int(SHUTDOWN_GRACE_SECONDS)}s) expired before this "
                        f"day finished — no wrap, no archive; the active "
                        f"daybook is left intact\n")
                    child.log_fh.flush()
                except (OSError, ValueError):
                    pass
    # A survivor is in this service's control group only if an earlier run
    # of this same service spawned it, so its lines say both outcomes. Its
    # day log is the stdout capture its own Conductor opened
    # (runlogs/<being>__<run date>.log).
    for being, s in survivors.items():
        if s["handle"].alive():
            log(f"{being}: STILL RUNNING at conductor exit (pid {s['pid']}, a "
                "day an earlier Conductor started) — inside this service the "
                "service manager SIGKILLs it now and the day ends hard, "
                "mid-turn, without its wrap or archive; outside it, it carries "
                "on with its stop requested")
            if _is_date(s["date"]):
                try:
                    with open(RUNLOGS_DIR / f"{being}__{s['date']}.log", "a",
                              encoding="utf-8") as fh:
                        fh.write(
                            f"[conductor {oc.iso(oc.utc_now())}] day "
                            f"hard-killed at service stop if it runs inside "
                            f"the Conductor's service: the shutdown grace "
                            f"({int(SHUTDOWN_GRACE_SECONDS)}s) expired before "
                            f"this day — started by an earlier Conductor — "
                            f"finished; no wrap, no archive; the active "
                            f"daybook is left intact (outside that service it "
                            f"carries on with its stop requested)\n")
                except OSError:
                    pass


def _shutdown() -> None:
    log("shutdown requested — broadcasting graceful stop to every live day")
    try:
        live = _live_days()
    except Exception as e:  # noqa: BLE001 — the children's stop must still run
        _log_failure("conductor_shutdown", e)
        live = []
    held: list = []     # every pidfd handle opened below, from the moment it exists
    try:
        survivors = _surviving_runners(live, held)
        _stop_and_wait_out(live, survivors)
    finally:
        # Closed on EVERY way out (Codex's confirming pass 7 on J3): an
        # exception in the stop or the wait used to skip this and leave each
        # survivor's pidfd open until the process exited. The cleanup owns a
        # handle from the moment it is opened, so a failure while they are
        # still being ACQUIRED is covered too (independent review of
        # 2026-10-09, finding 3).
        for handle in held:
            handle.close()
    # Mark state as not-running for the console.
    try:
        st = oc.read_state()
        st.setdefault("conductor", {})["running"] = False
        oc.write_state(st)
    except Exception:
        pass
    log("conductor stopped")


def _install_signals() -> None:
    def _h(_signum, _frame):
        _STOP["requested"] = True
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, _h)


# ── main loop ────────────────────────────────────────────────────────────────
def main() -> int:
    error_surface.configure_raw_diagnostics_from_file(ENV_FILE)   # OCT-04 switch
    _lock_fd = _acquire_singleton()   # noqa: F841 (held for process lifetime)
    _install_signals()
    oc.ensure_dirs()
    log("conductor started")
    state: dict = oc.read_state()
    state.setdefault("beings", {})

    while not _STOP["requested"]:
        try:
            _reap_children()
            state = _handle_commands(state)
            state = _schedule(state)
            state = _assemble_state(state)
        except Exception as e:  # noqa: BLE001 — never let the loop die silently
            _log_failure("conductor_tick", e)
        # Sleep in small slices so a stop is honored promptly.
        slept = 0.0
        while slept < TICK_SECONDS and not _STOP["requested"]:
            time.sleep(0.5)
            slept += 0.5

    _shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
