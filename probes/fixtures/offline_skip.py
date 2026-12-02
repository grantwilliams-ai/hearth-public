"""Skips for the offline suite: a check that needs something this copy does not have.

The public copy of the Hearth leaves out the house's runbooks, state notes,
live-machine probes and Git history, and a machine can lack what a harness
needs (for example the free storage the Hands cage insists on). A check that
needs one of those cannot run there. It does not pass and it does not fail: it
prints one line, `SKIP: <what it needed>`, and the file's other checks still run.

How a skip is kept from hiding a failure:

* Only the checks that need the missing thing are skipped. Every other check in
  the file still runs, and any failure still fails the file (exit 1).
* A named file counts as missing only when it is absent here AND this
  checkout's Git does not track it (`withheld`). In the private house those
  files are tracked, so a deleted runbook there is still a failure, never a skip.
* The hermetic guard runs last and its exit 97 still wins over a skip.

A file that skipped something and failed nothing exits EXIT_SKIPPED (77).
`scripts/run_offline_tests.py` reports it as SKIP, with its `SKIP:` lines as the
reason, and a SKIP is not a failure (FAIL=0 stays green).

Standard library only; importing this module does nothing.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

EXIT_SKIPPED = 77
REPO = Path(__file__).resolve().parents[2]

_reasons: list[str] = []


def _git(*args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", "-C", str(REPO), *args],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None


def withheld(*rels: str) -> list[str]:
    """The named repo-relative files that this copy does not carry: absent
    here and not tracked by this checkout's Git. A tracked file that is missing
    is NOT withheld; the check that reads it fails as it always did."""
    out = []
    for rel in rels:
        if (REPO / rel).exists():
            continue
        tracked = _git("ls-files", "--error-unmatch", "--", rel)
        if tracked is not None and tracked.returncode == 0:
            continue
        out.append(rel)
    return out


def has_own_git_history() -> bool:
    """True when this checkout is the top of its own Git work tree with a
    commit at HEAD (a folder that merely sits inside another repository, or a
    copy without .git, is not)."""
    top = _git("rev-parse", "--show-toplevel")
    if top is None or top.returncode != 0:
        return False
    if Path(top.stdout.strip()).resolve() != REPO.resolve():
        return False
    head = _git("rev-parse", "--verify", "--quiet", "HEAD")
    return head is not None and head.returncode == 0


def skip(reason: str) -> None:
    """Record that a check (or a group of checks) did not run, and why."""
    _reasons.append(reason)
    print(f"SKIP: {reason}", flush=True)


def skipped() -> list[str]:
    return list(_reasons)


def exit_code(failed: bool) -> int:
    """1 when any check failed; else 77 when something was skipped; else 0."""
    if failed:
        return 1
    return EXIT_SKIPPED if _reasons else 0


def unittest_main() -> int:
    """`unittest.main()` for the suite: a TestCase that calls
    `self.skipTest(reason)` makes the file a SKIP (when nothing failed)."""
    import unittest
    program = unittest.main(module="__main__", exit=False)
    result = program.result
    for _test, why in result.skipped:
        skip(why)
    return exit_code(not result.wasSuccessful())
