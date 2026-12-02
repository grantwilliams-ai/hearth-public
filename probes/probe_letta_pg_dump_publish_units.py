#!/usr/bin/env python3
"""Units for how the Letta DB dump PUBLISHES its archive
(`ops/letta-pg-dump.sh`, sections 2-5): a dump enters the final
`letta-<UTC>.dump` namespace only private, complete and validated.

Why this exists (October readiness review, OCT 03, 2026-10-03): the job wrote
pg_dump's output straight to the final name, made it mode 600 only after
pg_dump finished (under systemd's default umask the archive was readable by
every local user for the whole dump), had no interruption cleanup, and left
the final-named file in place when the integrity check failed. The Hearth's
freshness reader (`scripts/ops_router.py`) and the cold-start runbook both
take the newest final-named file, so a partial or invalid archive could
become the "newest dump" -- the freshness signal AND the restore candidate --
on exactly the night the job failed.

What the script must now do, and what these units pin:

  A  success: pg_dump writes into a hidden temp in the dump dir itself
     (`.letta-<stamp>.partial.<random>`), private (0600) from its first byte;
     the integrity check reads that same temp while no final name exists for
     the run; one same-directory rename publishes `letta-<stamp>.dump` (0600);
     no temp is left behind; an earlier dump is untouched
  B  pg_dump fails                  -> no final, no temp, non-zero exit
  C  pg_dump "succeeds" but is empty -> no final, no temp, non-zero exit
  D  the integrity check fails       -> no final, no temp, non-zero exit
  E  interrupted while pg_dump runs: SIGTERM to the script alone, and
     SIGTERM / SIGINT / SIGHUP to its whole process group (systemd's stop or
     start timeout; a terminal's Ctrl-C or hang-up) -> a PROMPT exit of
     128+N, no final, no temp, and the in-flight docker client stopped too
  F  interrupted during the integrity check -> no final, no temp, non-zero
  G  a partial left by an earlier run (SIGKILL / power loss) is never
     deleted by this run -- it is counted and warned about instead
  H  retention keeps the newest KEEP final dumps and never prunes the dump
     this run just published, even when skewed-clock names sort above it
  I  a fresh host's dump dir is created traversable (0755) -- the Hearth's
     stat-only status reader runs as `core` -- while the dump inside is 0600
  J  a final name that already exists (two runs inside one second) is never
     replaced: the rename is no-clobber, its outcome verified, the run fails
  K  a failed flush of the archive publishes nothing; a failed flush of the
     directory entry, after the rename, fails the run -- no "dump OK", no
     pruning even with retention full -- while the complete archive and every
     earlier one stay in place
  L  the restore/verify selector that ops/COLD_START_RUNBOOK.md and
     ops/INSTALL.md quote verbatim (this probe runs that exact text): only
     non-empty regular files with the exact completed name, newest first by
     modification time -- the same dump the Hall's freshness reader reports --
     so a newer `.partial.dump`, an empty final, the hidden temp and
     skewed-clock names never win, and its "next newest" is never one either

  In every failure (B-F) a pre-existing valid dump survives, byte-for-byte
  and still 0600, as the newest final dump.

HERMETIC + SAFE: the script runs under `bash` with a FAKE `docker` first on
PATH, and its dump directory pointed at a tmp tree via the script's own
`LETTA_PG_DUMP_DIR` override. No real docker, no sudo, no systemd, no
/mnt/vault read or write, no network. Every run uses umask 022 -- systemd's
default UMask for a service -- so the "private at every stage" checks measure
the shape the installed unit actually runs with. Interrupted runs get their
own session, and its whole process group is SIGKILLed afterwards, so no fake
child outlives a check. Group L reads the two docs, runs their selector text
under `bash` on tmp fixtures, and asks the Hall's stat-only freshness reader
(`ops_router._newest_dump`, pointed at the same tmp dir) for its answer.

Runner: .venv/bin/python3 probes/probe_letta_pg_dump_publish_units.py
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPT = REPO / "ops" / "letta-pg-dump.sh"
# The restore/verify selector both docs quote verbatim (group L).
SELECTOR_DOCS = (REPO / "ops" / "COLD_START_RUNBOOK.md", REPO / "ops" / "INSTALL.md")
SELECTOR_RE = re.compile(r"^newest_dump\(\) \{.*?^\}$", re.M | re.S)
REVERSE_NAME_RE = re.compile(r"letta-\*\.dump\s*\|\s*sort -r")

KEEP = 14                                      # the script's local retention
SERVICE_UMASK = 0o022                          # systemd's default UMask
SEED_NAME = "letta-20260101T000000Z.dump"      # an earlier, valid nightly dump
SEED_BYTES = b"PGDMP an earlier, valid nightly archive\n"
SEED_EPOCH = 1_767_225_600                     # 2026-01-01T00:00:00Z
STALE_PARTIAL = ".letta-20260102T013000Z.partial.Zz9Yy8"
PAUSE_SECONDS = 30.0      # how long the fake blocks when told to pause
PROMPT_SECONDS = 10.0     # an interrupted run must be gone well before that

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


FAKE_DOCKER = r"""#!/bin/bash
# Fake `docker` for probe_letta_pg_dump_publish_units.py. `inspect` always
# reports the database running, so every run reaches the dump. `exec` plays
# pg_dump / pg_restore in the shape chosen by $FAKE_DUMP_MODE / $FAKE_GATE_MODE
# and appends what it can SEE of the in-progress file to $FAKE_DOCKER_LOG:
#   <stage>|<octal mode>|<dir>|<name>|<final-named dumps present, comma-joined>
sub="${1:-}"
observe() {
    # $1 = stage; $2 = the fd that carries the in-progress file (1 = pg_dump's
    # output, 0 = pg_restore's input).
    local p finals
    p=$(readlink "/proc/$$/fd/$2")
    finals=$(cd "$LETTA_PG_DUMP_DIR" && ls -1 letta-*.dump 2>/dev/null | tr '\n' ',')
    printf '%s|%s|%s|%s|%s\n' "$1" "$(stat -c %a "$p")" "$(dirname "$p")" \
        "$(basename "$p")" "$finals" >> "$FAKE_DOCKER_LOG"
}
pause_here() {
    # Tell the harness "mid-step" (with this PID, which the exec below keeps),
    # then block until a signal arrives.
    printf '%s\n' "$$" > "$FAKE_READY"
    exec sleep "${FAKE_PAUSE:-30}"
}
case "$sub" in
  inspect)
    printf 'true\n' ;;
  exec)
    if printf '%s ' "$@" | grep -q pg_dump; then
        observe dump 1
        case "${FAKE_DUMP_MODE:-ok}" in
          ok)    printf 'PGDMP fake custom-format archive\n' ;;
          fail)  printf 'PGDMP half an arch'
                 printf 'pg_dump: error: query failed: server closed the connection unexpectedly\n' >&2
                 exit 1 ;;
          empty) : ;;
          pause) printf 'PGDMP half an arch'; pause_here ;;
          *)     printf 'fake docker: unknown FAKE_DUMP_MODE\n' >&2; exit 98 ;;
        esac
    elif printf '%s ' "$@" | grep -q pg_restore; then
        observe gate 0
        case "${FAKE_GATE_MODE:-ok}" in
          ok)    # Like the real pg_restore: an archive must start "PGDMP"
                 # (an empty or redirected-away stdin fails here).
                 magic=$(head -c 5)
                 cat >/dev/null
                 if [ "$magic" != "PGDMP" ]; then
                     printf 'pg_restore: error: input file is too short or not a custom-format archive\n' >&2
                     exit 1
                 fi ;;
          fail)  cat >/dev/null
                 printf 'pg_restore: error: did not find magic string in file header\n' >&2
                 exit 1 ;;
          pause) pause_here ;;
          *)     printf 'fake docker: unknown FAKE_GATE_MODE\n' >&2; exit 98 ;;
        esac
    else
        printf 'fake docker: unexpected exec\n' >&2; exit 90
    fi
    ;;
  *)
    printf 'fake docker: unexpected subcommand %s\n' "$sub" >&2; exit 91 ;;
esac
"""


FAKE_DATE = r"""#!/bin/bash
# Fake `date` (group J only): the run's stamp is pinned to $FAKE_STAMP so a
# final name can already exist; every other call is the real date.
if [ "$#" -eq 2 ] && [ "$1" = "-u" ] && [ "$2" = "+%Y%m%dT%H%M%SZ" ]; then
    printf '%s\n' "$FAKE_STAMP"
else
    exec @REAL@ "$@"
fi
"""

FAKE_SYNC = r"""#!/bin/bash
# Fake `sync` (group K only): fails for a regular file ($FAKE_SYNC_MODE=file)
# or for a directory (=dir) the way a failing disk does; else the real sync.
target="${@: -1}"
case "${FAKE_SYNC_MODE:-}" in
  file) if [ -f "$target" ]; then
            printf "sync: error syncing '%s': Input/output error\n" "$target" >&2; exit 1
        fi ;;
  dir)  if [ -d "$target" ]; then
            printf "sync: error syncing '%s': Input/output error\n" "$target" >&2; exit 1
        fi ;;
esac
exec @REAL@ "$@"
"""


@dataclass
class Run:
    rc: int | None
    out: str
    err: str
    db_dir: Path
    obs: list[dict] = field(default_factory=list)
    elapsed: float | None = None        # signal -> exit, interrupted runs only
    child_gone: bool | None = None      # the paused fake child is gone


def _install_fake(root: Path) -> Path:
    bindir = root / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    stub = bindir / "docker"
    stub.write_text(FAKE_DOCKER)
    stub.chmod(0o755)
    return bindir


def _seed_valid(db_dir: Path) -> Path:
    db_dir.mkdir(parents=True, exist_ok=True)
    seed = db_dir / SEED_NAME
    seed.write_bytes(SEED_BYTES)
    seed.chmod(0o600)
    os.utime(seed, (SEED_EPOCH, SEED_EPOCH))
    return seed


def _env(root: Path, bindir: Path, db_dir: Path, *, dump: str, gate: str,
         pause: float = PAUSE_SECONDS) -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["LETTA_PG_DUMP_DIR"] = str(db_dir)
    env["FAKE_DUMP_MODE"] = dump
    env["FAKE_GATE_MODE"] = gate
    env["FAKE_DOCKER_LOG"] = str(root / "observed.log")
    env["FAKE_READY"] = str(root / "ready")
    env["FAKE_PAUSE"] = str(pause)
    return env


def _observations(root: Path) -> list[dict]:
    log = root / "observed.log"
    rows: list[dict] = []
    if log.is_file():
        for line in log.read_text().splitlines():
            stage, mode, dirname, name, finals = line.split("|", 4)
            rows.append({"stage": stage, "mode": mode, "dir": dirname,
                         "name": name,
                         "finals": [f for f in finals.split(",") if f]})
    return rows


def _install_wrapper(bindir: Path, name: str, template: str) -> None:
    """Put a fake `name` (wrapping the real one) first on PATH."""
    real = shutil.which(name)
    if not real:
        raise RuntimeError(f"no real `{name}` on PATH to wrap")
    stub = bindir / name
    stub.write_text(template.replace("@REAL@", real))
    stub.chmod(0o755)


def run_script(root: Path, *, dump: str = "ok", gate: str = "ok",
               db_dir: Path | None = None, seed: bool = True,
               stamp: str | None = None, sync_mode: str | None = None) -> Run:
    """One uninterrupted run with a fake docker and a tmp dump dir; `stamp`
    pins the run's UTC stamp (fake date), `sync_mode` makes the flush of a
    "file" or a "dir" fail (fake sync)."""
    bindir = _install_fake(root)
    env_extra: dict[str, str] = {}
    if stamp:
        _install_wrapper(bindir, "date", FAKE_DATE)
        env_extra["FAKE_STAMP"] = stamp
    if sync_mode:
        _install_wrapper(bindir, "sync", FAKE_SYNC)
        env_extra["FAKE_SYNC_MODE"] = sync_mode
    db_dir = db_dir or (root / "db")
    if seed:
        _seed_valid(db_dir)
    env = _env(root, bindir, db_dir, dump=dump, gate=gate)
    env.update(env_extra)
    proc = subprocess.run(
        ["bash", str(SCRIPT)], env=env,
        capture_output=True, text=True, timeout=60, cwd=str(root),
        umask=SERVICE_UMASK,
    )
    return Run(proc.returncode, proc.stdout, proc.stderr, db_dir,
               _observations(root))


def _pid_gone(pid: int | None, wait_s: float = 3.0) -> bool:
    """True once `pid` no longer runs (absent, or a zombie awaiting reaping)."""
    if pid is None:
        return False
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            raw = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return True
        if raw.rsplit(")", 1)[-1].split()[0] == "Z":
            return True
        time.sleep(0.05)
    return False


def run_interrupted(root: Path, *, stage: str, sig: int, to_group: bool,
                    pause: float = PAUSE_SECONDS) -> Run:
    """Start a run whose fake docker pauses in `stage` ("dump" or "gate"),
    wait until it is mid-step, deliver `sig` (to the script alone, or to its
    whole process group the way systemd's stop and a terminal do), and
    collect the outcome."""
    bindir = _install_fake(root)
    db_dir = root / "db"
    _seed_valid(db_dir)
    ready = root / "ready"
    env = _env(root, bindir, db_dir,
               dump="pause" if stage == "dump" else "ok",
               gate="pause" if stage == "gate" else "ok", pause=pause)
    proc = subprocess.Popen(
        ["bash", str(SCRIPT)], env=env, cwd=str(root), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, umask=SERVICE_UMASK,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and proc.poll() is None:
            text = ready.read_text().strip() if ready.is_file() else ""
            if text:
                child_pid = int(text)
                break
            time.sleep(0.02)
        sent = time.monotonic()
        if proc.poll() is None:
            if to_group:
                os.killpg(proc.pid, sig)
            else:
                proc.send_signal(sig)
        try:
            out, err = proc.communicate(timeout=pause + 15)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, err = proc.communicate()
        elapsed = time.monotonic() - sent
        gone = _pid_gone(child_pid)
    finally:
        try:   # nothing from this run may outlive the check
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    return Run(proc.returncode, out, err, db_dir, _observations(root),
               elapsed=elapsed, child_gone=gone)


def doc_selectors(doc: Path) -> list[str]:
    """Every `newest_dump() { ... }` definition quoted in `doc`."""
    return SELECTOR_RE.findall(doc.read_text()) if doc.is_file() else []


def run_selector(selector: str, dump_dir: Path, rank: int = 1) -> str:
    """Run the docs' own selector text, exactly as quoted, against dump_dir."""
    prog = selector + '\nnewest_dump "$1" "$2"\n'
    proc = subprocess.run(["bash", "-c", prog, "_", str(dump_dir), str(rank)],
                          capture_output=True, text=True, timeout=30)
    return proc.stdout.strip()


def reader_newest(dump_dir: Path) -> tuple[str | None, int | None, int]:
    """What the Hall's freshness reader (scripts/ops_router.py) reports."""
    if str(REPO / "scripts") not in sys.path:
        sys.path.insert(0, str(REPO / "scripts"))
    import ops_router  # noqa: E402  (stat-only; no network, no service)
    ops_router.LETTA_DUMP_DIR = dump_dir
    return ops_router._newest_dump()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone().isoformat()


def _put(path: Path, data: bytes, epoch: int) -> Path:
    path.write_bytes(data)
    os.utime(path, (epoch, epoch))
    return path


def finals(db_dir: Path) -> list[str]:
    return sorted(p.name for p in db_dir.glob("letta-*.dump"))


def partials(db_dir: Path) -> list[str]:
    return sorted(p.name for p in db_dir.glob(".letta-*.partial.*"))


def entries(db_dir: Path) -> list[str]:
    return sorted(p.name for p in db_dir.iterdir()) if db_dir.is_dir() else []


def mode_of(path: Path) -> int:
    return path.stat().st_mode & 0o777


def stage(run: Run, name: str) -> dict | None:
    return next((o for o in run.obs if o["stage"] == name), None)


def seed_survives(tag: str, run: Run) -> None:
    """The earlier valid dump is intact, still private, and still the newest
    (indeed the only) final dump -- the freshness/restore candidate."""
    seed = run.db_dir / SEED_NAME
    intact = (seed.is_file() and seed.read_bytes() == SEED_BYTES
              and mode_of(seed) == 0o600)
    check(f"{tag} the earlier valid dump survives byte-for-byte and 0600",
          intact, "intact" if intact else "changed or missing")
    check(f"{tag} the earlier valid dump is still the newest final dump",
          finals(run.db_dir) == [SEED_NAME], f"finals={finals(run.db_dir)}")


def nothing_left(tag: str, run: Run) -> None:
    left = partials(run.db_dir)
    check(f"{tag} no temp/partial file is left behind", left == [],
          f"left={left}")


def main() -> int:
    if not SCRIPT.is_file():
        print(f"FATAL: {SCRIPT} not found")
        return 1

    # ── A. success: private temp -> integrity check -> one atomic rename ──
    with tempfile.TemporaryDirectory(prefix="pgdumppub-ok-") as tmp:
        run = run_script(Path(tmp))
        new = [n for n in finals(run.db_dir) if n != SEED_NAME]
        check("A1 a successful run exits 0 and reports the dump",
              run.rc == 0 and "dump OK" in run.out, f"rc={run.rc}")
        check("A2 exactly one new final dump is published",
              len(new) == 1, f"new={new}")
        published = run.db_dir / new[0] if new else None
        check("A3 the published dump is 0600 and non-empty",
              bool(published) and mode_of(published) == 0o600
              and published.stat().st_size > 0,
              f"{oct(mode_of(published))} {published.stat().st_size}B"
              if published else "none")
        check("A4 nothing but final dumps remains in the dump dir (no temp)",
              entries(run.db_dir) == finals(run.db_dir),
              f"entries={entries(run.db_dir)}")
        dump_obs = stage(run, "dump")
        temp_name = dump_obs["name"] if dump_obs else ""
        check("A5 pg_dump writes into a hidden .partial temp, not the final name",
              temp_name.startswith(".letta-") and ".partial." in temp_name,
              f"in-progress file: {temp_name!r}")
        check("A6 the temp lives in the dump dir itself (the publish is a "
              "same-directory rename)",
              bool(dump_obs) and dump_obs["dir"] == str(run.db_dir.resolve()),
              f"dir={dump_obs['dir'] if dump_obs else None}")
        check("A7 the in-progress file is 0600 while pg_dump writes it",
              bool(dump_obs) and dump_obs["mode"] == "600",
              f"mode={dump_obs['mode'] if dump_obs else None}")
        gate_obs = stage(run, "gate")
        check("A8 the integrity check reads that same private temp (still 0600)",
              bool(gate_obs) and gate_obs["name"] == temp_name
              and gate_obs["mode"] == "600",
              f"gate read {gate_obs['name'] if gate_obs else None!r} "
              f"mode {gate_obs['mode'] if gate_obs else None}")
        check("A9 no final name exists for this run until the check has passed",
              bool(dump_obs) and bool(gate_obs)
              and dump_obs["finals"] == [SEED_NAME]
              and gate_obs["finals"] == [SEED_NAME],
              f"finals seen during dump={dump_obs['finals'] if dump_obs else None}, "
              f"during check={gate_obs['finals'] if gate_obs else None}")
        stamp = temp_name[len(".letta-"):].split(".partial.", 1)[0]
        check("A10 the final name carries the temp's own UTC stamp",
              bool(new) and new[0] == f"letta-{stamp}.dump",
              f"temp stamp {stamp!r} -> {new}")
        seed = run.db_dir / SEED_NAME
        check("A11 the earlier dump is untouched by a successful run",
              seed.read_bytes() == SEED_BYTES and mode_of(seed) == 0o600, "")

    # ── B. pg_dump fails ─────────────────────────────────────────────────
    with tempfile.TemporaryDirectory(prefix="pgdumppub-dumpfail-") as tmp:
        run = run_script(Path(tmp), dump="fail")
        check("B1 a pg_dump failure exits non-zero and says so",
              run.rc not in (0, None) and "pg_dump failed" in run.err,
              f"rc={run.rc}")
        nothing_left("B2", run)
        seed_survives("B3", run)
        dump_obs = stage(run, "dump")
        check("B4 the doomed output was private (0600) while it existed",
              bool(dump_obs) and dump_obs["mode"] == "600",
              f"mode={dump_obs['mode'] if dump_obs else None}")

    # ── C. pg_dump "succeeds" but writes nothing ─────────────────────────
    with tempfile.TemporaryDirectory(prefix="pgdumppub-empty-") as tmp:
        run = run_script(Path(tmp), dump="empty")
        check("C1 an empty archive exits non-zero", run.rc not in (0, None),
              f"rc={run.rc}")
        nothing_left("C2", run)
        seed_survives("C3", run)

    # ── D. the integrity check fails ─────────────────────────────────────
    with tempfile.TemporaryDirectory(prefix="pgdumppub-gatefail-") as tmp:
        run = run_script(Path(tmp), gate="fail")
        check("D1 an integrity failure exits non-zero and names the check",
              run.rc not in (0, None) and "integrity check failed" in run.err,
              f"rc={run.rc}")
        nothing_left("D2", run)
        seed_survives("D3", run)
        check("D4 the failure says nothing was published",
              "nothing published" in run.err.lower(),
              f"stderr: {run.err.strip()[-160:]!r}")

    # ── E. interrupted while pg_dump runs ────────────────────────────────
    shapes = [
        ("E1", signal.SIGTERM, False, "SIGTERM to the script alone"),
        ("E2", signal.SIGTERM, True, "SIGTERM to the process group (systemd stop)"),
        ("E3", signal.SIGINT, True, "SIGINT to the process group (Ctrl-C)"),
        ("E4", signal.SIGHUP, True, "SIGHUP to the process group (hang-up)"),
    ]
    for tag, sig, to_group, label in shapes:
        with tempfile.TemporaryDirectory(prefix=f"pgdumppub-{tag}-") as tmp:
            run = run_interrupted(Path(tmp), stage="dump", sig=sig,
                                  to_group=to_group)
            check(f"{tag} {label}: the job exits promptly",
                  run.elapsed is not None and run.elapsed < PROMPT_SECONDS,
                  f"{run.elapsed:.2f}s (the fake would block {PAUSE_SECONDS:.0f}s)"
                  if run.elapsed is not None else "no timing")
            check(f"{tag} {label}: it handles the signal and exits 128+N",
                  run.rc == 128 + int(sig), f"rc={run.rc}")
            check(f"{tag} {label}: it says it was interrupted",
                  "interrupted" in run.err.lower(),
                  f"stderr: {run.err.strip()[-160:]!r}")
            nothing_left(f"{tag}", run)
            seed_survives(f"{tag}", run)
            check(f"{tag} {label}: the in-flight docker client is stopped too",
                  run.child_gone is True, f"child_gone={run.child_gone}")

    # ── F. interrupted during the integrity check ────────────────────────
    with tempfile.TemporaryDirectory(prefix="pgdumppub-F1-") as tmp:
        run = run_interrupted(Path(tmp), stage="gate", sig=signal.SIGTERM,
                              to_group=True)
        check("F1 SIGTERM to the group during the check: exits 143 promptly",
              run.rc == 143 and run.elapsed is not None
              and run.elapsed < PROMPT_SECONDS,
              f"rc={run.rc} {run.elapsed:.2f}s" if run.elapsed is not None
              else f"rc={run.rc}")
        nothing_left("F1", run)
        seed_survives("F1", run)
    # The check is a short foreground step (it reads the archive's table of
    # contents), so a signal that reaches only the script is acted on when
    # the check returns -- and must still never publish.
    with tempfile.TemporaryDirectory(prefix="pgdumppub-F2-") as tmp:
        run = run_interrupted(Path(tmp), stage="gate", sig=signal.SIGTERM,
                              to_group=False, pause=2.0)
        check("F2 SIGTERM to the script alone during the check: exits 143",
              run.rc == 143, f"rc={run.rc}")
        nothing_left("F2", run)
        seed_survives("F2", run)

    # ── G. another run's leftover partial: never deleted, always warned ──
    with tempfile.TemporaryDirectory(prefix="pgdumppub-stale-") as tmp:
        root = Path(tmp)
        db_dir = root / "db"
        db_dir.mkdir()
        stale = db_dir / STALE_PARTIAL
        stale.write_bytes(b"PGDMP half of an old interrupted archive")
        run = run_script(root)
        check("G1 a successful run leaves another run's partial alone",
              stale.is_file()
              and stale.read_bytes() == b"PGDMP half of an old interrupted archive",
              "")
        check("G2 ... and warns about it, with the count",
              "WARNING" in run.err and "1 leftover partial" in run.err,
              f"stderr: {run.err.strip()[-200:]!r}")
        check("G3 ... while still publishing exactly one new dump, no temp of its own",
              run.rc == 0 and len(finals(db_dir)) == 2
              and partials(db_dir) == [STALE_PARTIAL],
              f"rc={run.rc} finals={finals(db_dir)} partials={partials(db_dir)}")
    with tempfile.TemporaryDirectory(prefix="pgdumppub-stale-fail-") as tmp:
        root = Path(tmp)
        db_dir = root / "db"
        db_dir.mkdir()
        stale = db_dir / STALE_PARTIAL
        stale.write_bytes(b"old")
        run = run_script(root, dump="fail")
        check("G4 a failing run cleans only its own temp, never another's",
              run.rc not in (0, None) and partials(db_dir) == [STALE_PARTIAL],
              f"rc={run.rc} partials={partials(db_dir)}")

    # ── H. retention ─────────────────────────────────────────────────────
    with tempfile.TemporaryDirectory(prefix="pgdumppub-keep-") as tmp:
        root = Path(tmp)
        db_dir = root / "db"
        db_dir.mkdir()
        olds = [db_dir / f"letta-202601{d:02d}T013000Z.dump" for d in range(1, 16)]
        for p in olds:
            p.write_bytes(b"PGDMP old")
            p.chmod(0o600)
        (db_dir / STALE_PARTIAL).write_bytes(b"old")
        run = run_script(root, seed=False)
        kept = finals(db_dir)
        fresh = [n for n in kept if not n.startswith("letta-202601")]
        check("H1 retention keeps exactly the newest KEEP final dumps",
              run.rc == 0 and len(kept) == KEEP, f"rc={run.rc} kept={len(kept)}")
        check("H2 ... pruning the two oldest by stamp and keeping the fresh dump",
              olds[0].name not in kept and olds[1].name not in kept
              and len(fresh) == 1, f"fresh={fresh}")
        check("H3 retention never touches a partial",
              partials(db_dir) == [STALE_PARTIAL], f"partials={partials(db_dir)}")
    with tempfile.TemporaryDirectory(prefix="pgdumppub-skew-") as tmp:
        # A clock that once ran ahead leaves names that sort ABOVE tonight's
        # stamp. Name-order retention must still never delete the dump this
        # run has just made -- the newest valid dump by any honest measure.
        root = Path(tmp)
        db_dir = root / "db"
        db_dir.mkdir()
        for d in range(1, KEEP + 1):
            p = db_dir / f"letta-209901{d:02d}T013000Z.dump"
            p.write_bytes(b"PGDMP skewed")
            p.chmod(0o600)
        run = run_script(root, seed=False)
        fresh = [n for n in finals(db_dir) if not n.startswith("letta-2099")]
        check("H4 skewed-clock names never get tonight's fresh dump pruned",
              run.rc == 0 and len(fresh) == 1, f"rc={run.rc} fresh={fresh}")

    # ── I. fresh host: dump dir created traversable, dump file private ───
    with tempfile.TemporaryDirectory(prefix="pgdumppub-fresh-") as tmp:
        root = Path(tmp)
        db_dir = root / "fresh" / "letta" / "db"
        run = run_script(root, db_dir=db_dir, seed=False)
        made = finals(db_dir)
        dir_modes = [oct(mode_of(p)) for p in (root / "fresh", root / "fresh" / "letta", db_dir)
                     if p.exists()]
        check("I1 a missing dump dir (and parents) is created 0755",
              run.rc == 0 and dir_modes == ["0o755"] * 3, f"rc={run.rc} modes={dir_modes}")
        check("I2 ... and the dump inside it is 0600",
              len(made) == 1 and mode_of(db_dir / made[0]) == 0o600,
              f"made={made}")

    # ── J. a final name that already exists is never replaced ────────────
    # Two runs inside one second share a stamp. The rename is no-clobber and
    # its outcome is verified, so the second run fails loudly instead of
    # overwriting the first run's dump.
    with tempfile.TemporaryDirectory(prefix="pgdumppub-clash-") as tmp:
        root = Path(tmp)
        db_dir = root / "db"
        db_dir.mkdir()
        clash = db_dir / "letta-20991231T235959Z.dump"
        clash.write_bytes(b"PGDMP the first run's dump in this second\n")
        clash.chmod(0o600)
        run = run_script(root, stamp="20991231T235959Z")
        check("J1 a run whose final name already exists exits non-zero",
              run.rc not in (0, None) and "could not publish" in run.err,
              f"rc={run.rc} stderr: {run.err.strip()[-160:]!r}")
        check("J2 ... and leaves the existing dump byte-for-byte as it was",
              clash.read_bytes() == b"PGDMP the first run's dump in this second\n"
              and mode_of(clash) == 0o600, "")
        nothing_left("J3", run)

    # ── K. the flushes ────────────────────────────────────────────────────
    with tempfile.TemporaryDirectory(prefix="pgdumppub-syncfile-") as tmp:
        run = run_script(Path(tmp), sync_mode="file")
        check("K1 a failed flush of the archive exits non-zero and publishes nothing",
              run.rc not in (0, None) and "could not flush" in run.err,
              f"rc={run.rc} stderr: {run.err.strip()[-160:]!r}")
        nothing_left("K1", run)
        seed_survives("K1", run)
    with tempfile.TemporaryDirectory(prefix="pgdumppub-syncdir-") as tmp:
        # The archive was flushed and renamed, but its directory entry could
        # not be flushed: a crash could still undo the rename. The run must
        # not call that a success or prune anything -- retention is FULL here,
        # so a pruning run would remove the oldest dump -- and must not delete
        # the complete, validated archive either.
        root = Path(tmp)
        db_dir = root / "db"
        db_dir.mkdir()
        priors = [db_dir / f"letta-202601{d:02d}T013000Z.dump" for d in range(1, KEEP + 1)]
        for p in priors:
            p.write_bytes(b"PGDMP prior")
            p.chmod(0o600)
        run = run_script(root, seed=False, sync_mode="dir")
        new = [n for n in finals(db_dir) if not n.startswith("letta-202601")]
        check("K2 a failed directory flush after the rename exits non-zero",
              run.rc not in (0, None), f"rc={run.rc}")
        check("K2 ... and does not report 'dump OK'", "dump OK" not in run.out,
              f"stdout has dump OK={'dump OK' in run.out}")
        kept = sum(p.is_file() for p in priors)
        check("K2 ... and prunes nothing, with retention already full",
              kept == KEEP, f"earlier dumps kept {kept}/{KEEP}")
        check("K2 ... and leaves the complete, validated archive in place (0600, non-empty)",
              len(new) == 1 and mode_of(db_dir / new[0]) == 0o600
              and (db_dir / new[0]).stat().st_size > 0, f"new={new}")
        check("K2 ... and says the archive exists but its publication could not be "
              "confirmed durable (never 'nothing published')",
              "could not be confirmed" in run.err
              and "nothing published" not in run.err.lower(),
              f"stderr: {run.err.strip()[-220:]!r}")
        nothing_left("K2", run)

    # ── L. the restore/verify selector the docs quote ────────────────────
    # ops/COLD_START_RUNBOOK.md and ops/INSTALL.md choose "the newest dump"
    # with ONE helper, quoted verbatim in both, and this group runs that very
    # text. It takes only non-empty regular files carrying the exact
    # completed name, newest first by modification time -- the same rule as
    # the Hall's freshness reader -- so the restore instructions and the Hall
    # agree on the last usable dump. (Reverse filename order picked an empty
    # final, its "next newest" a .partial.dump, and it put skewed-clock names
    # first.)
    held = osk.withheld(*(str(doc.relative_to(REPO)) for doc in SELECTOR_DOCS))
    if held:
        osk.skip(f"group L (L1-L9) runs the newest_dump selector quoted in "
                 f"{' and '.join(held)}, left out of this copy")
        return _result()
    per_doc = {doc.name: doc_selectors(doc) for doc in SELECTOR_DOCS}
    texts = [s for found in per_doc.values() for s in found]
    check("L1 the runbook and INSTALL.md each quote the newest_dump selector exactly once",
          all(len(found) == 1 for found in per_doc.values()),
          ", ".join(f"{name}: {len(found)}" for name, found in per_doc.items()))
    check("L2 ... and the two quotes are identical (one tested text)",
          len(texts) == 2 and texts[0] == texts[1], "")
    reverse = [doc.name for doc in SELECTOR_DOCS
               if doc.is_file() and REVERSE_NAME_RE.search(doc.read_text())]
    check("L3 neither doc still picks a dump by reverse filename order",
          not reverse, f"still in: {reverse}")
    selector = texts[0] if texts else ""

    with tempfile.TemporaryDirectory(prefix="pgdumppub-select-") as tmp:
        d = Path(tmp)
        # The freshness reader's rejected shapes, each NEWER than the good dumps.
        older = _put(d / "letta-20260714T013000Z.dump", b"PGDMP o" * 100, 1_752_456_000)
        good = _put(d / "letta-20260715T013000Z.dump", b"PGDMP n" * 130, 1_752_542_400)
        _put(d / "letta-20260716T013000Z.partial.dump", b"p" * 5000, 1_752_628_800)
        _put(d / "letta-20260717T013000Z.dump", b"", 1_752_715_200)
        _put(d / ".letta-20260718T013000Z.partial.Ab12Cd", b"t" * 6000, 1_752_801_600)
        pick1 = run_selector(selector, d, 1) if selector else ""
        pick2 = run_selector(selector, d, 2) if selector else ""
        pick3 = run_selector(selector, d, 3) if selector else ""
        check("L4 the selector skips a newer .partial.dump, an empty final and the hidden temp",
              pick1 == str(good), f"picked {Path(pick1).name if pick1 else None!r}")
        check("L5 ... its 'next newest' (rank 2) is the next COMPLETED dump, then nothing",
              pick2 == str(older) and pick3 == "",
              f"rank2={Path(pick2).name if pick2 else None!r} rank3={pick3!r}")
        at, nbytes, count = reader_newest(d)
        check("L6 ... and it names the same dump the Hall's freshness reader reports",
              bool(pick1) and at == _iso(Path(pick1).stat().st_mtime)
              and nbytes == Path(pick1).stat().st_size,
              f"reader at={at} bytes={nbytes} count={count}")

    with tempfile.TemporaryDirectory(prefix="pgdumppub-select-skew-") as tmp:
        d = Path(tmp)
        # Names a clock that once ran ahead left behind sort ABOVE tonight's;
        # tonight's dump is the newest by modification time.
        for day in range(1, KEEP + 1):
            _put(d / f"letta-209901{day:02d}T013000Z.dump", b"PGDMP skewed",
                 1_759_000_000 + day)
        tonight = _put(d / "letta-20261003T013000Z.dump", b"PGDMP tonight", 1_759_460_000)
        pick = run_selector(selector, d, 1) if selector else ""
        check("L7 skewed-clock names never outrank tonight's dump in the selector",
              pick == str(tonight), f"picked {Path(pick).name if pick else None!r}")
        at, nbytes, _count = reader_newest(d)
        check("L8 ... and the Hall's freshness reader agrees",
              at == _iso(tonight.stat().st_mtime) and nbytes == tonight.stat().st_size,
              f"reader at={at} bytes={nbytes}")

    with tempfile.TemporaryDirectory(prefix="pgdumppub-select-none-") as tmp:
        d = Path(tmp)
        _put(d / "letta-20260716T013000Z.partial.dump", b"p" * 5000, 1_752_628_800)
        _put(d / "letta-20260717T013000Z.dump", b"", 1_752_715_200)
        pick = run_selector(selector, d, 1) if selector else "<no selector in the docs>"
        check("L9 with no completed dump the selector prints nothing",
              pick == "", f"picked {pick!r}")
    return _result()


def _result() -> int:
    passed = sum(1 for _, ok, _ in _results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(_results)} checks passed")
    print("=" * 60)
    return osk.exit_code(passed != len(_results))


if __name__ == "__main__":
    raise SystemExit(main())
