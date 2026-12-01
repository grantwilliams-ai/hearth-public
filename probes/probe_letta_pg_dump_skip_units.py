#!/usr/bin/env python3
"""Units for the Letta DB dump's "is the database up?" decision
(`ops/letta-pg-dump.sh`, section 1).

Why this exists (Codex review 2026-09-06, P1 #5): the back-ported "down !=
broken" skip decided the question with a NEGATED pipeline —

    if ! docker inspect -f '{{.State.Running}}' "$C" 2>/dev/null | grep -q true

so every outcome that is not the literal word `true` collapsed into one
branch: a stopped container (a real resting state) but ALSO an unreachable
Docker daemon, a permission failure, and malformed inspect output. All of them
exited 0, the timer stayed green, and the nightly database backup could be
broken for weeks without a single red unit. The whole point of the skip was to
keep `systemctl --failed` meaningful; conflating "resting" with "broken" spends
that credibility the other way.

What the script must now do, and what these units pin:

  - stdout exactly `false`, exit 0 (container exists, stopped) -> CLEAN SKIP
  - nonzero exit whose stderr says the object does not exist -> CLEAN SKIP
    (that IS this machine's normal resting shape: `compose down` REMOVES the
    containers, so "no such object" is the usual cold-host reading)
  - stdout `true` -> proceed to the dump
  - anything else (daemon unreachable, permission denied, unexpected text,
    empty output) -> say WHY and exit NON-ZERO

  - the informative staleness lines ("newest dump N days old" / "no previous
    dump") survive on the skip path — a silent skip is its own small lie

  - a docker WARNING printed BEFORE the real answer changes no verdict: the
    classification reads the whole of stderr, not its first line, so a resting
    host stays green and a genuine daemon failure reports the CAUSE rather than
    the warning that preceded it (group E)

HERMETIC + SAFE: the script runs under `bash` with a FAKE `docker` first on
PATH (a tiny stub driven by $FAKE_DOCKER_MODE), and its dump directory pointed
at a tmp tree via the script's own `LETTA_PG_DUMP_DIR` override. No real
docker, no sudo, no systemd, no /mnt/vault read or write, no network.

Runner: .venv/bin/python3 probes/probe_letta_pg_dump_skip_units.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
SCRIPT = REPO / "ops" / "letta-pg-dump.sh"

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


FAKE_DOCKER = r"""#!/bin/bash
# Fake `docker` for probe_letta_pg_dump_skip_units.py. The shape of the answer
# is chosen by $FAKE_DOCKER_MODE; the strings are the ones real docker emits.
sub="${1:-}"
case "$sub" in
  inspect)
    case "${FAKE_DOCKER_MODE:-}" in
      running)   printf 'true\n' ;;
      stopped)   printf 'false\n' ;;
      missing)   printf 'Error: No such object: %s\n' "${@: -1}" >&2; exit 1 ;;
      # Real docker prints housekeeping WARNINGs BEFORE its error. Under
      # systemd as root, an unreadable /root/.docker/config.json is exactly
      # that shape — and it is the resting host's everyday reading.
      missing_warned)
                 printf 'WARNING: Error loading config file: /root/.docker/config.json: permission denied\n' >&2
                 printf 'Error: No such object: %s\n' "${@: -1}" >&2; exit 1 ;;
      daemon)    printf 'Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n' >&2; exit 1 ;;
      daemon_warned)
                 printf 'WARNING: Error loading config file: /root/.docker/config.json: permission denied\n' >&2
                 printf 'Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?\n' >&2; exit 1 ;;
      denied)    printf 'permission denied while trying to connect to the Docker daemon socket\n' >&2; exit 1 ;;
      malformed) printf '<no value>\n' ;;
      empty)     : ;;
      *)         printf 'fake docker: unknown FAKE_DOCKER_MODE\n' >&2; exit 99 ;;
    esac
    ;;
  exec)
    if printf '%s ' "$@" | grep -q pg_dump; then
        printf 'PGDMP-fake-archive-bytes\n'
    elif printf '%s ' "$@" | grep -q pg_restore; then
        cat >/dev/null
    else
        printf 'fake docker: unexpected exec\n' >&2; exit 90
    fi
    ;;
  *)
    printf 'fake docker: unexpected subcommand %s\n' "$sub" >&2; exit 91 ;;
esac
"""


def run_script(root: Path, mode: str) -> tuple[int, str, str, Path]:
    """Run the dump script with a fake docker and a tmp dump dir."""
    bindir = root / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    stub = bindir / "docker"
    stub.write_text(FAKE_DOCKER)
    stub.chmod(0o755)

    db_dir = root / "db"
    db_dir.mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    env["FAKE_DOCKER_MODE"] = mode
    env["LETTA_PG_DUMP_DIR"] = str(db_dir)

    proc = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(root),
    )
    return proc.returncode, proc.stdout, proc.stderr, db_dir


def dumps_in(db_dir: Path) -> list[Path]:
    return sorted(db_dir.glob("letta-*.dump"))


def main() -> int:
    if not SCRIPT.is_file():
        print(f"FATAL: {SCRIPT} not found")
        return 1

    # ── A. running: the decision must let the dump through ───────────────
    with tempfile.TemporaryDirectory(prefix="pgdumpskip-run-") as tmp:
        rc, out, err, db_dir = run_script(Path(tmp), "running")
        made = dumps_in(db_dir)
        check("A1 Running=true completes with exit 0", rc == 0, f"rc={rc}")
        check("A2 Running=true reaches the dump step and reports it",
              "dump OK" in out, f"rc={rc}, saw dump-OK={'dump OK' in out}")
        check("A3 Running=true writes exactly one dump into the dump dir",
              len(made) == 1, f"{len(made)} file(s)")
        check("A4 the fresh dump is mode 600 and non-empty",
              bool(made) and (made[0].stat().st_mode & 0o777) == 0o600
              and made[0].stat().st_size > 0,
              f"{oct(made[0].stat().st_mode & 0o777)} {made[0].stat().st_size}B"
              if made else "no dump")
        check("A5 the dump dir override is honoured (nothing outside tmp)",
              bool(made) and str(made[0]).startswith(tmp), "tmp-scoped")

    # ── B. stopped container: the one true resting state ─────────────────
    with tempfile.TemporaryDirectory(prefix="pgdumpskip-stop-") as tmp:
        rc, out, err, db_dir = run_script(Path(tmp), "stopped")
        check("B1 Running=false skips CLEAN (exit 0)", rc == 0, f"rc={rc}")
        check("B2 the skip says so out loud", "SKIPPED" in out,
              f"saw SKIPPED={'SKIPPED' in out}")
        check("B3 the skip writes no dump", dumps_in(db_dir) == [], "")
        check("B4 with no previous dump the skip says the dir is empty",
              "No previous dump" in out, "")

    with tempfile.TemporaryDirectory(prefix="pgdumpskip-stop2-") as tmp:
        root = Path(tmp)
        (root / "db").mkdir(parents=True, exist_ok=True)
        seeded = root / "db" / "letta-20260101T000000Z.dump"
        seeded.write_text("seeded")
        rc, out, err, db_dir = run_script(root, "stopped")
        check("B5 the skip stays informative: newest dump + its age in days",
              rc == 0 and "days old" in out and seeded.name in out,
              f"rc={rc}, age-line={'days old' in out}")
        check("B6 the skip leaves the existing dump alone",
              seeded.is_file() and seeded.read_text() == "seeded", "")

    # ── C. absent container: also resting (compose down removes it) ──────
    with tempfile.TemporaryDirectory(prefix="pgdumpskip-gone-") as tmp:
        rc, out, err, db_dir = run_script(Path(tmp), "missing")
        check("C1 'No such object' skips CLEAN (exit 0)", rc == 0, f"rc={rc}")
        check("C2 the absent-container skip says so out loud", "SKIPPED" in out,
              f"saw SKIPPED={'SKIPPED' in out}")
        check("C3 the absent-container skip writes no dump",
              dumps_in(db_dir) == [], "")

    # ── D. everything else is BROKEN, not resting ────────────────────────
    broken = [
        ("D1", "daemon", "an unreachable Docker daemon"),
        ("D2", "denied", "a permission failure"),
        ("D3", "malformed", "unexpected inspect output"),
        ("D4", "empty", "empty inspect output"),
    ]
    for tag, mode, label in broken:
        with tempfile.TemporaryDirectory(prefix=f"pgdumpskip-{mode}-") as tmp:
            rc, out, err, db_dir = run_script(Path(tmp), mode)
            check(f"{tag} {label} FAILS the job (non-zero exit)", rc != 0,
                  f"rc={rc}")
            check(f"{tag}b {label} is not reported as a skip",
                  "SKIPPED" not in out, f"saw SKIPPED={'SKIPPED' in out}")
            check(f"{tag}c {label} names its reason on stderr",
                  "ERROR" in err and "inspect" in err.lower(),
                  f"stderr-has-reason={'inspect' in err.lower()}")
            check(f"{tag}d {label} writes no dump", dumps_in(db_dir) == [], "")

    # ── E. a WARNING line before the real answer must not change the verdict ─
    # docker routinely prints housekeeping warnings ahead of its error, and
    # classifying on only the FIRST stderr line reads the warning instead of
    # the cause: the resting host goes red every night (the exact alarm
    # fatigue this block exists to prevent) and a genuine daemon failure is
    # reported as a config-file warning.
    with tempfile.TemporaryDirectory(prefix="pgdumpskip-gone-warned-") as tmp:
        rc, out, err, db_dir = run_script(Path(tmp), "missing_warned")
        check("E1 a WARNING before 'No such object' still skips CLEAN (exit 0)",
              rc == 0, f"rc={rc}")
        check("E2 that skip is still announced as a skip", "SKIPPED" in out,
              f"saw SKIPPED={'SKIPPED' in out}")
        check("E3 that skip writes no dump", dumps_in(db_dir) == [], "")

    with tempfile.TemporaryDirectory(prefix="pgdumpskip-daemon-warned-") as tmp:
        rc, out, err, db_dir = run_script(Path(tmp), "daemon_warned")
        check("E4 a WARNING before a daemon error still FAILS the job",
              rc != 0, f"rc={rc}")
        check("E5 the failure names the CAUSE, not the preceding warning",
              "Cannot connect to the Docker daemon" in err,
              f"stderr-names-cause={'Cannot connect to the Docker daemon' in err}")

    passed = sum(1 for _, ok, _ in _results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(_results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
