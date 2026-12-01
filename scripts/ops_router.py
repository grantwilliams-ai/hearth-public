"""Hearth ops router — read-only whole-Hearth operations status.

Mounted by server.py at prefix /api/ops (factory pattern, mirroring
manage_router / the Letta proxy). Self-contained: it imports nothing from
server.py and talks to no Letta client — every signal here comes from the
local filesystem and read-only `systemctl show` queries.

Stage 1 (Preservation & Backup work) ships exactly ONE route:
  GET /backups/status   whole-Hearth backup health (local + Restic/offsite +
                        the Layer-B letta-pg-dump — additive `letta_db`, HR-004)

Safety posture (AGENTS.md §2 / HEARTH_CHARTER.md §4):
  - READ-ONLY. No service starts/triggers, no writes, no mutations.
  - This is a NAMED, WHITELISTED status reader, not a generic command runner.
    The unit names and paths are module constants; no request input reaches a
    shell. Every subprocess call uses an argv list (never shell=True) and only
    runs `systemctl show <hard-coded-unit> -p <read-only props>`.
  - /etc/restic/r2-env is NEVER opened or read. Its existence + ownership +
    mode are checked via os.stat ONLY (configured = root-owned, mode 600).
  - The Layer-B DB dumps are likewise NEVER opened: freshness is os.stat
    metadata only (mtime + size + count) over COMPLETED dumps (no `.partial`
    name, not zero bytes), and no dump filename crosses the wire — only
    times/sizes/counts (§2.1).
  - We cannot list Restic snapshots without root creds, so the response makes
    no claim about a verified offsite snapshot — only the timer's last
    scheduled run. snapshot_listing_available is reported false.
  - The response carries only already-public operational paths (/mnt/backup,
    the R2 bucket name) — no other filesystem paths, no IDs, no secrets.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

logger = logging.getLogger("hearth.ops")

# ── Whitelisted units + paths (module constants — never request-derived) ──────
VAULT_BACKUP_TIMER = "vault-backup.timer"
VAULT_BACKUP_SERVICE = "vault-backup.service"
RESTIC_BACKUP_TIMER = "restic-backup.timer"
RESTIC_BACKUP_SERVICE = "restic-backup.service"

# Local backup drive "latest" markers written by /mnt/vault/tools/backup-vault.sh.
LOCAL_DAILY_LATEST = Path("/mnt/backup/daily/beings.latest")
LOCAL_WEEKLY_LATEST = Path("/mnt/backup/weekly/full.latest")
LOCAL_BACKUP_DESTINATION = "/mnt/backup (local backup drive)"

# Restic/R2 credentials file — STAT ONLY, never opened.
RESTIC_ENV_FILE = Path("/etc/restic/r2-env")
RESTIC_DESTINATION = "Cloudflare R2 — bucket: vault"
RESTIC_NOTE = ("Snapshot listing and integrity verify require steward "
               "privilege (root).")

# Layer-B DB dump (letta-pg-dump) — the nightly pg_dump of Letta's Postgres,
# the ONLY backup layer carrying archival passages + profile threads, and
# deliberately failure-decoupled from Restic (HEARTH_STATE §17) — so this
# status block is its only detection path (HR-004). Dump files are STAT ONLY,
# never opened.
LETTA_DUMP_TIMER = "letta-pg-dump.timer"
LETTA_DUMP_SERVICE = "letta-pg-dump.service"
LETTA_DUMP_DIR = Path("/mnt/vault/backups/letta/db")

# Read-only systemd properties we query. None of these can mutate state.
_SHOW_PROPS = ("ActiveState,LastTriggerUSec,NextElapseUSecRealtime,"
               "ExecMainStatus,ExecMainExitTimestamp")

_SYSTEMCTL = "/usr/bin/systemctl"
_SYSTEMCTL_TIMEOUT = 5  # seconds — a local read-only query

# Local backup action (Stage 3a). The script is a module constant — never
# request-derived — and the ONLY request input is a two-value mode enum mapped
# to a fixed flag. No shell, no arbitrary args.
BACKUP_SCRIPT = Path("/mnt/vault/tools/backup-vault.sh")
_LOCAL_MODES = ("daily", "full")  # daily → no flag; full → "--full"

# backup-vault.sh's human log. We surface ONLY a tiny allowlisted high-level
# summary of the most recent run (snapshot counts, drive-free) — never the raw
# rsync error lines, which carry deep filesystem paths and being-adjacent names.
BACKUP_LOG = Path("/mnt/backup/backup.log")
_LOG_TAIL_LINES = 200   # bounded read — only the recent end of the log
_LOG_SUMMARY_CAP = 15   # max lines returned to the UI

# A log line's MESSAGE (after the "[timestamp] " prefix) is kept only if it
# starts with one of these safe high-level prefixes.
_LOG_ALLOW_PREFIXES = (
    "===", "Daily snapshot done", "Weekly snapshot done", "Daily snapshots:",
    "Weekly snapshots:", "Backup drive free:", "Pruning old snapshot:",
    "Backup summary",
)
# Belt-and-suspenders: after the allowlist, any surviving line containing one of
# these is DROPPED (paths, rsync chatter, errors/warnings, the snapshot arrow).
_LOG_GUARD_SUBSTRINGS = (
    "/", "\\", "rsync:", "error", "Error", "warning", "Warning", "→",
)

# Lockfile for manual-run overlap protection. Lives on the backup drive so it
# survives a hearth restart: a long detached run started before the restart is
# still detectable afterwards (we re-read the file and probe the PID). A stale
# lock whose PID is no longer alive is treated as "not running".
LOCAL_RUN_LOCKFILE = Path("/mnt/backup/.hearth-local-backup.lock")

# Last manual-run result (in-memory; null until the first run completes in this
# process). Not persisted across restart by design — only the in-flight lock is.
_local_run_state: dict[str, object] = {"last_result": None}
# One starter at a time (D3): held across the scheduled-run check, the
# manual-run check, the spawn and the lock write, so two near-simultaneous
# requests cannot both pass the checks and both launch.
_local_run_start_lock = asyncio.Lock()


class LocalRunRequest(BaseModel):
    """POST /backups/local/run body. `mode` is the ONLY input — validated
    strictly against the two-value enum in the route (absent/empty → daily).
    Defined at module scope so FastAPI resolves it as a body model under
    `from __future__ import annotations` (a factory-local class would be read
    as a query param)."""
    mode: str | None = None


def _systemctl_show(unit: str) -> dict[str, str]:
    """Run `systemctl show <unit> -p <props>` (argv, no shell) and parse the
    KEY=VALUE lines into a dict. Returns {} on any failure (binary missing,
    timeout, non-zero). `unit` is always a module constant, never request
    input."""
    try:
        proc = subprocess.run(
            [_SYSTEMCTL, "show", unit, "-p", _SHOW_PROPS],
            capture_output=True, text=True, timeout=_SYSTEMCTL_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("ops: systemctl show failed for %s (%s)",
                       unit, type(e).__name__)
        return {}
    if proc.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            key, _, val = line.partition("=")
            out[key.strip()] = val.strip()
    return out


# systemd renders these timestamps as e.g. "Wed 2026-06-03 18:02:53 EDT", or
# "n/a"/"" when never triggered. We parse the date + time tokens and attach the
# host's current local UTC offset, then emit ISO-8601. (%Z can't reliably parse
# zone abbreviations like EDT, so we avoid it.)
_EMPTY_TS = {"", "n/a", "0"}


def _systemd_ts_to_iso(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if value in _EMPTY_TS:
        return None
    parts = value.split()
    # Expect: <weekday> <YYYY-MM-DD> <HH:MM:SS> <TZ>. Be tolerant.
    if len(parts) < 3:
        return None
    date_str, time_str = parts[1], parts[2]
    try:
        naive = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    local_tz = datetime.now().astimezone().tzinfo
    return naive.replace(tzinfo=local_tz).isoformat()


def _exit_ok(props: dict[str, str]) -> bool | None:
    """True/False from ExecMainStatus (0 == clean exit); None if unknown."""
    raw = props.get("ExecMainStatus")
    if raw is None or raw == "":
        return None
    try:
        return int(raw) == 0
    except ValueError:
        return None


def _mtime_iso(path: Path) -> str | None:
    """ISO-8601 mtime of `path` ITSELF, or None if missing/unreadable.
    Never reads file contents.

    A `*.latest` marker is a symlink that backup-vault.sh rewrites with
    `ln -snf` only on a successful run, so the LINK's own mtime is the time
    that backup published. Following it (Path.stat) reads the dated snapshot
    dir instead, whose mtime is the rsync-preserved mtime of the SOURCE beings
    tree — months stale on a house backed up last night, which made the Hall's
    Backup cell read a permanent false "overdue" (INSTRUMENTS-01). Hence
    os.lstat; a regular path is unaffected (lstat == stat when it is not a
    link)."""
    try:
        st = os.lstat(path)  # the LINK's own mtime — never the target's
    except OSError:
        return None
    return datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).astimezone().isoformat()


def _restic_configured() -> bool:
    """Restic is 'configured' iff the creds file exists, is owned by root, and
    is mode 600. STAT ONLY — the file is never opened or read."""
    try:
        st = os.stat(RESTIC_ENV_FILE)
    except OSError:
        return False
    is_root_owned = (st.st_uid == 0)
    mode_600 = (stat.S_IMODE(st.st_mode) == 0o600)
    return bool(is_root_owned and mode_600)


def _newest_dump() -> tuple[str | None, int | None, int]:
    """Newest COMPLETED Layer-B dump in LETTA_DUMP_DIR as (mtime ISO, size in
    bytes, count of completed dumps). os.stat metadata ONLY — the same
    stat-only discipline as _restic_configured; dump files are never opened.
    Fail-open: a missing/unreadable dir reads as (None, None, 0) and an
    unstat-able entry is skipped, never raised.

    Only a completed dump is freshness evidence (OCT 03): a name carrying
    `.partial` (an in-progress or abandoned write) or a zero-byte file (the
    pre-2026-10-03 job killed mid-write) is neither counted nor eligible as
    newest, so a failed night shows the last GOOD dump's age. The dump job's
    own temp (`.letta-<stamp>.partial.<random>`, hidden) never matches the
    glob at all."""
    newest_mtime: float | None = None
    newest_bytes: int | None = None
    count = 0
    try:
        entries = list(LETTA_DUMP_DIR.glob("letta-*.dump"))
    except OSError:
        return None, None, 0
    for path in entries:
        if ".partial" in path.name:
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_size == 0:
            continue
        count += 1
        if newest_mtime is None or st.st_mtime > newest_mtime:
            newest_mtime, newest_bytes = st.st_mtime, st.st_size
    if newest_mtime is None:
        return None, None, count
    newest_at = datetime.fromtimestamp(
        newest_mtime, tz=timezone.utc).astimezone().isoformat()
    return newest_at, newest_bytes, count


# ── Local-backup lockfile helpers (manual-run overlap protection) ─────────────
def _read_lock() -> dict | None:
    try:
        data = json.loads(LOCAL_RUN_LOCKFILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pid_alive(pid) -> bool:
    """True iff a process with this PID currently exists. Signal 0 performs the
    existence/permission check without delivering a signal.

    The pid comes from a JSON lockfile, so it is checked before it is used —
    the rule conductor._pid_alive holds for a day claim (kept here rather than
    imported: this router stays free of the Orchestra daemon's module). Only a
    positive int is a pid: a JSON boolean is an int in Python, so `true` would
    read as pid 1, which always exists; 0 and a negative number address a
    process group or every process, where the null signal also succeeds. An
    integer past the platform's pid range makes os.kill raise OverflowError
    (not an OSError) converting it, before any syscall. Each of these is a
    malformed lock — NOT alive, i.e. stale. Never raises."""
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


def _local_run_active() -> bool:
    """A manual run is in flight iff the lockfile names a still-alive PID. A
    missing/malformed lock, or one whose PID is dead (stale), counts as idle."""
    data = _read_lock()
    if not data:
        return False
    pid = data.get("pid")
    if not isinstance(pid, int):
        return False
    return _pid_alive(pid)


def _write_lock(pid: int, started_at: str, mode: str) -> None:
    try:
        LOCAL_RUN_LOCKFILE.write_text(
            json.dumps({"pid": pid, "started_at": started_at, "mode": mode}),
            encoding="utf-8")
    except OSError as e:
        logger.warning("local-backup: could not write lockfile (%s)",
                       type(e).__name__)


def _clear_lock() -> None:
    try:
        LOCAL_RUN_LOCKFILE.unlink()
    except OSError:
        pass


_LOG_PREFIX_RE = __import__("re").compile(r"^\[[^\]]*\]\s+(.*)$")
# backup-vault.sh colorizes log lines (GREEN/YELLOW/RED); strip the ANSI SGR
# codes first so the allowlist sees the real message and the UI never receives
# escape sequences.
_ANSI_RE = __import__("re").compile(r"\x1b\[[0-9;]*m")


def _local_backup_log_summary() -> list[str]:
    """Allowlisted high-level summary of the MOST RECENT run block in
    backup-vault.sh's log. Read-only and fail-safe: any missing file, parse
    uncertainty, or exception returns [] rather than risk leaking a path.

    Two independent filters protect the output:
      1. ALLOWLIST — a line's message (after the "[ts] " prefix) must start with
         one of _LOG_ALLOW_PREFIXES (=== headers, snapshot-done, counts, etc).
      2. HARD GUARD — any surviving line containing a path/rsync/error/arrow
         token (_LOG_GUARD_SUBSTRINGS) is dropped anyway.
    The leading [timestamp] is safe and kept; the result is capped at 15 lines."""
    try:
        raw = BACKUP_LOG.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    try:
        # Strip ANSI color codes up front so the allowlist sees the real message
        # and no escape sequence can reach the UI.
        lines = [_ANSI_RE.sub("", ln) for ln in raw.splitlines()][-_LOG_TAIL_LINES:]

        # Isolate the most recent run block: from the LAST "Vault backup started"
        # header through the LAST "Backup complete" (or end-of-file if a run is
        # still going). No start header found → nothing trustworthy to show.
        start_idx = None
        for i, ln in enumerate(lines):
            if "=== Vault backup started" in ln:
                start_idx = i
        if start_idx is None:
            return []
        block = lines[start_idx:]
        end_idx = None
        for i, ln in enumerate(block):
            if "=== Backup complete" in ln:
                end_idx = i
        if end_idx is not None:
            block = block[:end_idx + 1]

        out: list[str] = []
        for ln in block:
            stripped = ln.strip()
            if not stripped:
                continue
            m = _LOG_PREFIX_RE.match(stripped)
            message = m.group(1).strip() if m else stripped
            # 1) allowlist on the message
            if not any(message.startswith(p) for p in _LOG_ALLOW_PREFIXES):
                continue
            # 2) hard guard on the WHOLE line
            if any(bad in stripped for bad in _LOG_GUARD_SUBSTRINGS):
                continue
            out.append(stripped)
            if len(out) >= _LOG_SUMMARY_CAP:
                break
        return out
    except Exception:  # noqa: BLE001 — any parsing surprise → fail safe to []
        return []


async def _await_local_run(proc, started_at: str, mode: str) -> None:
    """Background task: wait for the detached backup child, record a redacted
    result (no output captured — the script logs to /mnt/backup/backup.log on
    its own), and clear the lock. If the event loop dies on a server restart,
    the child keeps running and the stale lock is reaped on the next check."""
    try:
        rc = await proc.wait()
    except Exception:  # noqa: BLE001 — never let a background task crash silently
        rc = None
    finished_at = datetime.now(timezone.utc).astimezone().isoformat()
    _local_run_state["last_result"] = {
        "mode": mode,
        "started_at": started_at,
        "finished_at": finished_at,
        "exit_ok": (rc == 0),
    }
    # Clear only this run's own lock (D3): if the lockfile names another PID, a
    # different run wrote it and is still accounted for by its own reaper.
    held = _read_lock()
    if held is None or held.get("pid") == getattr(proc, "pid", None):
        _clear_lock()


def create_ops_router() -> APIRouter:
    """Build the read-only ops router. No Letta client, no write endpoints."""
    router = APIRouter()

    @router.get("/backups/status")
    async def backups_status() -> JSONResponse:
        """Whole-Hearth backup health, read-only.

        local:    vault-backup.timer/.service + /mnt/backup freshness markers.
        restic:   restic-backup.timer/.service + creds-file presence (stat only).
        letta_db: letta-pg-dump.timer/.service + dump-dir freshness (stat only)
                  — ADDITIVE (HR-004); older clients simply ignore it.

        Fail-open throughout: any systemctl/stat failure degrades that field to
        null/"unknown" — this endpoint never 500s. No secrets, no IDs, no .af
        contents, no dump filenames, and no paths beyond the public operational
        ones declared as module constants.
        """
        vb_timer = _systemctl_show(VAULT_BACKUP_TIMER)
        vb_service = _systemctl_show(VAULT_BACKUP_SERVICE)
        rb_timer = _systemctl_show(RESTIC_BACKUP_TIMER)
        rb_service = _systemctl_show(RESTIC_BACKUP_SERVICE)
        ld_timer = _systemctl_show(LETTA_DUMP_TIMER)
        ld_service = _systemctl_show(LETTA_DUMP_SERVICE)

        local = {
            # "configured" == the local backup mechanism is installed/armed,
            # i.e. vault-backup.timer is active (mirrors restic.configured keying
            # off the creds file). Whether it has actually RUN is carried
            # separately by last_successful_daily / last_successful_full.
            "configured": vb_timer.get("ActiveState") == "active",
            "service_state": vb_service.get("ActiveState") or "unknown",
            "last_run": _systemd_ts_to_iso(vb_timer.get("LastTriggerUSec")),
            "next_run": _systemd_ts_to_iso(vb_timer.get("NextElapseUSecRealtime")),
            "last_exit_ok": _exit_ok(vb_service),
            "last_successful_daily": _mtime_iso(LOCAL_DAILY_LATEST),
            "last_successful_full": _mtime_iso(LOCAL_WEEKLY_LATEST),
            "destination": LOCAL_BACKUP_DESTINATION,
        }

        restic = {
            "configured": _restic_configured(),
            "service_state": rb_service.get("ActiveState") or "unknown",
            "last_scheduled_run": _systemd_ts_to_iso(rb_timer.get("LastTriggerUSec")),
            "next_run": _systemd_ts_to_iso(rb_timer.get("NextElapseUSecRealtime")),
            "last_exit_ok": _exit_ok(rb_service),
            "destination": RESTIC_DESTINATION,
            "snapshot_listing_available": False,
            "note": RESTIC_NOTE,
        }

        newest_dump_at, newest_dump_bytes, dump_count = _newest_dump()
        letta_db = {
            # "configured" mirrors local: the dump mechanism is installed/armed
            # iff letta-pg-dump.timer is active. Whether it has actually RUN is
            # carried separately by newest_dump_at / dump_count.
            "configured": ld_timer.get("ActiveState") == "active",
            "service_state": ld_service.get("ActiveState") or "unknown",
            "last_run": _systemd_ts_to_iso(ld_timer.get("LastTriggerUSec")),
            "next_run": _systemd_ts_to_iso(ld_timer.get("NextElapseUSecRealtime")),
            "last_exit_ok": _exit_ok(ld_service),
            "newest_dump_at": newest_dump_at,
            "newest_dump_bytes": newest_dump_bytes,
            "dump_count": dump_count,
        }

        return JSONResponse(content={"local": local, "restic": restic,
                                     "letta_db": letta_db})

    # ── Local backup action (Stage 3a) ───────────────────────────────────────
    @router.post("/backups/local/run")
    async def local_backup_run(req: LocalRunRequest) -> JSONResponse:
        """Run the local Vault backup script as core (no root). Detached +
        non-blocking: launches the hard-coded script with at most a fixed
        "--full" flag, returns 202 immediately, and a background task records
        the result when the child exits.

          202 {status:"started", mode, started_at}
          400 mode not in {daily, full}
          409 a scheduled (vault-backup.service active) OR a manual run is in flight
          500 the script could not be launched

        The ONLY input is `mode`; it never reaches a shell. No output is echoed
        (the script logs to /mnt/backup/backup.log itself)."""
        mode = (req.mode or "daily").strip().lower()
        if mode not in _LOCAL_MODES:
            return JSONResponse(
                status_code=400,
                content={"status": "error",
                         "error": "mode must be 'daily' or 'full'"})

        async with _local_run_start_lock:
            # Overlap (refuse, never queue): a scheduled run via the timer's service…
            if _systemctl_show(VAULT_BACKUP_SERVICE).get("ActiveState") == "active":
                return JSONResponse(
                    status_code=409,
                    content={"status": "busy",
                             "error": "a scheduled local backup is currently running"})
            # …or a manual run we previously launched (PID-checked lockfile).
            if _local_run_active():
                return JSONResponse(
                    status_code=409,
                    content={"status": "busy",
                             "error": "a manual local backup is already running"})

            flags = ("--full",) if mode == "full" else ()
            started_at = datetime.now(timezone.utc).astimezone().isoformat()
            try:
                # argv list — no shell. start_new_session detaches the child so a
                # routine hearth restart does not interrupt a multi-minute run.
                proc = await asyncio.create_subprocess_exec(
                    str(BACKUP_SCRIPT), *flags,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True)
            except Exception as e:  # noqa: BLE001 — OSError + spawn failures alike
                logger.warning("local-backup: launch failed (%s)", type(e).__name__)
                return JSONResponse(
                    status_code=500,
                    content={"status": "error",
                             "error": "could not start local backup"})

            _write_lock(proc.pid, started_at, mode)

        asyncio.create_task(_await_local_run(proc, started_at, mode))
        return JSONResponse(
            status_code=202,
            content={"status": "started", "mode": mode, "started_at": started_at})

    @router.get("/backups/local/run-status")
    async def local_backup_run_status() -> JSONResponse:
        """Manual local-backup run-state. `running` reflects the PID-checked
        lockfile (a manual run this endpoint launched); a scheduled run's
        busy-state is visible separately via /backups/status. `log_summary` is a
        tiny allowlisted high-level digest of the most recent run (counts +
        drive-free) — never raw rsync/path lines (see _local_backup_log_summary)."""
        return JSONResponse(content={
            "running": _local_run_active(),
            "last_result": _local_run_state["last_result"],
            "log_summary": _local_backup_log_summary(),
        })

    return router
