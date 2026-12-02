#!/usr/bin/env python3
"""Probe — the cold-start runbook's "Roll back the promotion" block can never
start the house against an empty database (Codex on J3, finding 1 — HIGH).

Hermetic, shell-only: the probe extracts the FIRST ```bash block under
"### Roll back the promotion" in ops/COLD_START_RUNBOOK.md and runs that exact
text under bash with every command that could touch the house replaced by a
recording shell function — `sudo`, `mv`, `systemctl`, `docker`, `curl`,
`python3`, `sleep`. Nothing real is stopped, started, moved or contacted: the
`mv` stand-in refuses any path outside the probe's own tempdir (it records the
refusal and fails), and the paths the block works on are pointed into that
tempdir through LETTA_PGDATA / HEARTH_REPO.

The failure the block must survive: a rollback resumed in a fresh terminal (no
STAMP), or any failed rename, used to run `compose up` and start the Hearth
anyway — Compose then initialises an EMPTY database at the live path and the
house starts against it.

  R01 no OLD_PGDATA                         -> stops before touching anything
  R02 OLD_PGDATA not a before-restore folder -> stops before touching anything
  R03 OLD_PGDATA names a missing folder      -> stops before touching anything
  R04 OLD_PGDATA holds no database           -> stops before touching anything
  R05 no EXPECT_AGENTS                       -> stops before touching anything
  R06 the failed attempt cannot be moved     -> never `up`, never a service start
  R07 the old database cannot be moved back  -> never `up`, never a service start
  R08 Letta never answers                    -> `up` ran, no service start
  R09 the agents COUNT differs               -> `up` ran, no service start
  R10 the happy path                         -> writers stopped first, the old
      database back in place, the failed attempt kept, `up`, health, COUNT,
      and only then the services and the smoke

Run:  .venv/bin/python probes/probe_cold_start_rollback_units.py
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
RUNBOOK = REPO / "ops" / "COLD_START_RUNBOOK.md"
STAMP = "20261008T120000Z"

_results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))


def rollback_block() -> str:
    """The first ```bash fenced block under the rollback heading."""
    text = RUNBOOK.read_text(encoding="utf-8")
    at = text.find("### Roll back the promotion")
    if at < 0:
        return ""
    m = re.search(r"^```bash\n(.*?)^```", text[at:], re.M | re.S)
    return m.group(1) if m else ""


# Recording stand-ins. `sudo` only lets through the three commands the block
# may need; `mv` refuses anything outside the probe's tempdir, so even a block
# that still names /home/core paths can never move a real folder.
STUBS = r'''
LOG="$1"
_in_tmp() { local p; for p in "$@"; do case "$p" in "$J3_TMP"/*) ;; *) return 1 ;; esac; done; return 0; }
sudo() {
  echo "sudo $*" >> "$LOG"
  case "$1" in
    mv|test|systemctl) "$@" ;;
    *) echo "UNEXPECTED sudo $1" >> "$LOG"; return 1 ;;
  esac
}
mv() {
  echo "mv $*" >> "$LOG"
  if [ -n "${FAIL_MV_MATCH:-}" ] && [[ "$*" == *"$FAIL_MV_MATCH"* ]]; then return 1; fi
  if ! _in_tmp "$@"; then echo "REFUSED mv outside the probe tempdir" >> "$LOG"; return 1; fi
  command mv "$@"
}
systemctl() { echo "systemctl $*" >> "$LOG"; return 0; }
docker() {
  echo "docker $*" >> "$LOG"
  if [ "$1" = exec ]; then echo "${STUB_COUNT:-3}"; fi
  return 0
}
curl() { echo "curl $*" >> "$LOG"; [ "${STUB_HEALTH:-ok}" = ok ]; }
python3() { echo "python3 $*" >> "$LOG"; return 0; }
sleep() { :; }
'''


def run(block: str, *, old: str | None = "db", expect: str | None = "3",
        count: str = "3", health: str = "ok", fail_mv: str = "",
        old_name: str = f"pgdata.before-restore-{STAMP}") -> dict:
    """Run the block once in a fresh tempdir. old: "db" = a populated old
    folder, "empty" = an empty one, "missing" = none, None = OLD_PGDATA unset."""
    with tempfile.TemporaryDirectory(prefix="hearth-rollback-") as td:
        t = Path(td)
        live = t / "pgdata"
        live.mkdir()
        (live / "PG_VERSION").write_text("17\n")
        (live / "attempt.marker").write_text("the failed attempt\n")
        (t / "repo").mkdir()
        old_dir = t / old_name
        if old == "db":
            old_dir.mkdir()
            (old_dir / "PG_VERSION").write_text("17\n")
            (old_dir / "original.marker").write_text("the original database\n")
        elif old == "empty":
            old_dir.mkdir()
        script = t / "rollback.sh"
        script.write_text(STUBS + "\n" + block, encoding="utf-8")
        log = t / "calls.log"
        log.write_text("")
        env = {k: v for k, v in os.environ.items()
               if k not in ("OLD_PGDATA", "EXPECT_AGENTS", "STAMP", "LETTA_PGDATA")}
        env.update({"J3_TMP": str(t), "LETTA_PGDATA": str(live),
                    "HEARTH_REPO": str(t / "repo"), "STUB_COUNT": count,
                    "STUB_HEALTH": health, "FAIL_MV_MATCH": fail_mv})
        if old is not None:
            env["OLD_PGDATA"] = str(old_dir)
        if expect is not None:
            env["EXPECT_AGENTS"] = expect
        proc = subprocess.run(["bash", str(script), str(log)], env=env, cwd=td,
                              capture_output=True, text=True, timeout=60)
        calls = log.read_text().splitlines()
        failed = sorted(p.name for p in t.glob("pgdata.failed-restore-*"))
        return {
            "rc": proc.returncode, "calls": calls, "stderr": proc.stderr,
            "live_is_original": (live / "original.marker").is_file(),
            "live_exists": live.exists(),
            "old_still_there": old_dir.is_dir(),
            "failed_kept": failed,
            "failed_has_attempt": any((t / f / "attempt.marker").is_file()
                                      for f in failed),
        }


def _idx(calls: list[str], pred) -> int:
    return next((i for i, c in enumerate(calls) if pred(c)), -1)


def _up(c: str) -> bool:
    return c.startswith("docker compose") and " up" in c


def _start(c: str) -> bool:
    return c.startswith("systemctl start")


def _touched(r: dict) -> bool:
    """Anything beyond the read-only checks: a stop, a compose call, a move."""
    return any(c.startswith(("systemctl", "docker", "mv ")) for c in r["calls"])


def _safe(r: dict) -> bool:
    return (r["rc"] != 0 and _idx(r["calls"], _up) < 0
            and _idx(r["calls"], _start) < 0)


def main() -> int:
    print("Probe — cold-start rollback block (Codex J3 finding 1)")
    if osk.withheld("ops/COLD_START_RUNBOOK.md"):
        osk.skip("every check runs the rollback block of ops/COLD_START_RUNBOOK.md, "
                 "left out of this copy")
        return osk.exit_code(False)
    block = rollback_block()
    check("R00 the runbook has a bash block under 'Roll back the promotion'",
          bool(block.strip()), "no block found")
    if not block.strip():
        return 1

    for name, kw, why in (
        ("R01 no OLD_PGDATA (a fresh terminal)", {"old": None}, "unset"),
        ("R02 OLD_PGDATA is not a before-restore folder",
         {"old_name": "pgdata-backup"}, "wrong shape"),
        ("R03 OLD_PGDATA names a missing folder", {"old": "missing"}, "missing"),
        ("R04 OLD_PGDATA holds no database", {"old": "empty"}, "empty"),
        ("R05 no EXPECT_AGENTS", {"expect": None}, "unset"),
    ):
        r = run(block, **kw)
        check(f"{name}: stops before touching anything ({why})",
              _safe(r) and not _touched(r) and r["live_exists"]
              and not r["failed_kept"],
              f"rc={r['rc']} calls={r['calls']}")

    r = run(block, fail_mv=".failed-restore-")
    check("R06 the failed attempt cannot be moved aside: never `up`, never a "
          "service start; both folders where they were",
          _safe(r) and r["live_exists"] and r["old_still_there"]
          and not r["live_is_original"], f"rc={r['rc']} calls={r['calls']}")

    r = run(block, fail_mv=".before-restore-")
    check("R07 the old database cannot be moved back: never `up`, never a "
          "service start; the old folder intact, the attempt kept aside",
          _safe(r) and r["old_still_there"] and r["failed_has_attempt"]
          and not r["live_exists"], f"rc={r['rc']} calls={r['calls']}")

    r = run(block, health="down")
    check("R08 Letta never answers: the house is NOT started",
          r["rc"] != 0 and _idx(r["calls"], _up) >= 0
          and _idx(r["calls"], _start) < 0, f"rc={r['rc']} calls={r['calls']}")

    r = run(block, count="0")
    check("R09 the agents COUNT differs from EXPECT_AGENTS: the house is NOT "
          "started", r["rc"] != 0 and _idx(r["calls"], _start) < 0
          and "0" in r["stderr"], f"rc={r['rc']} calls={r['calls']}")

    r = run(block)
    c = r["calls"]
    stop = _idx(c, lambda x: x.startswith("systemctl stop")
                and "hearth" in x and "hearth-conductor" in x
                and "letta-pg-dump.timer" in x)
    down = _idx(c, lambda x: x.startswith("docker compose") and " down" in x)
    mv_aside = _idx(c, lambda x: x.startswith("mv ") and ".failed-restore-" in x)
    mv_back = _idx(c, lambda x: x.startswith("mv ") and ".before-restore-" in x)
    up = _idx(c, _up)
    health = _idx(c, lambda x: x.startswith("curl "))
    count = _idx(c, lambda x: x.startswith("docker exec"))
    start = _idx(c, _start)
    smoke = _idx(c, lambda x: x.startswith("python3") and "post_restart_smoke" in x)
    check("R10 the happy path: writers stopped FIRST, down, attempt aside, old "
          "back, up, health, COUNT — and only then the services and the smoke",
          r["rc"] == 0 and -1 < stop < down < mv_aside < mv_back < up < health
          < count < start < smoke,
          f"rc={r['rc']} order={[stop, down, mv_aside, mv_back, up, health, count, start, smoke]} "
          f"stderr={r['stderr'][-200:]!r}")
    check("R10 ... the original database is live again and the failed attempt "
          "is kept (renamed, never deleted)",
          r["live_is_original"] and r["failed_has_attempt"]
          and not r["old_still_there"], repr(r))

    failed = [n for n, ok, _ in _results if not ok]
    print(f"\nRESULT: {len(_results) - len(failed)}/{len(_results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
