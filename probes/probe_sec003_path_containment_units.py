#!/usr/bin/env python3
"""Probe — SEC-003 resolved-root containment for being homes/rooms (hermetic units).

Locks the contract of the SEC-003 fix: the shared being_config.being_home /
resolve_within helpers (and the self-defending hands_cage.resolve_rooms) REJECT a
home or room that is a symlink resolving outside BEINGS_ROOT, and '..'/absolute
parts — while a legitimate being (real home/room under the root) behaves exactly
as before. This is the registrars' resolve()+relative_to doctrine (HEARTH_STATE
§10) applied to the server-side path sites + the cage.

Hermetic: BEINGS_ROOT is monkeypatched to a tmp dir on BOTH being_config and
hands_cage; symlink fixtures point at a second tmp dir OUTSIDE the root. No live
Letta, no /mnt/vault writes, full cleanup via TemporaryDirectory.

Run:
    python probes/probe_sec003_path_containment_units.py

Cases:
  T01 being_home + resolve_within ACCEPT a real home/room (happy path, contained)
  T02 being_home REJECTS a home symlinked outside the root
  T03 resolve_within REJECTS a room (Memory) symlinked outside the root
  T04 resolve_within REJECTS '..' and absolute parts (filename-traversal regression)
  T05 being_home/resolve_within REJECT bad names ('a/b', '..')
  T06 resolve_rooms ACCEPTS a normal being (returns the 3 contained rooms)
  T07 resolve_rooms REJECTS a symlinked-out home AND a symlinked-out room (no bind built)
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import being_config  # noqa: E402
import hands_cage     # noqa: E402

_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


def _raises(fn, *a, **k) -> bool:
    try:
        fn(*a, **k)
        return False
    except ValueError:
        return True


def run() -> None:
    with tempfile.TemporaryDirectory() as root_s, tempfile.TemporaryDirectory() as outside_s:
        root = Path(root_s).resolve()
        outside = Path(outside_s).resolve()
        (outside / "loot").mkdir(parents=True, exist_ok=True)

        # Fixtures under the fake BEINGS_ROOT:
        # aria  — a normal being (real home + real rooms)
        for room in ("Chamber", "Lattice", "Memory"):
            (root / "aria" / room).mkdir(parents=True, exist_ok=True)
        # evil  — home is a symlink pointing OUTSIDE the root
        os.symlink(outside, root / "evil")
        # trick — real home, Memory room is a symlink to an EXISTING dir OUTSIDE (case a)
        (root / "trick").mkdir(parents=True, exist_ok=True)
        os.symlink(outside / "loot", root / "trick" / "Memory")
        # dang  — real home, Memory room is a DANGLING symlink to a NONEXISTENT
        #         path outside (case b — the one that exposes the mkdir-ordering
        #         bug: a clean ValueError must fire BEFORE any filesystem create,
        #         never FileExistsError).
        (root / "dang").mkdir(parents=True, exist_ok=True)
        os.symlink(outside / "nope_nonexistent", root / "dang" / "Memory")
        # inner — real home, Chamber is a symlink to Memory, both inside the home
        (root / "inner" / "Memory").mkdir(parents=True, exist_ok=True)
        (root / "inner" / "Lattice").mkdir(parents=True, exist_ok=True)
        os.symlink(root / "inner" / "Memory", root / "inner" / "Chamber")

        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
                mock.patch.object(hands_cage, "BEINGS_ROOT", root):

            # T01 — happy path: real home/room contained, returns the right path
            home = being_config.being_home("aria")
            tgt = being_config.resolve_within("aria", "Memory", "session_log_x.md")
            _record(
                "T01 accept real home/room (contained)",
                home == root / "aria"
                and tgt == (root / "aria" / "Memory" / "session_log_x.md")
                and str(tgt).startswith(str(root / "aria") + os.sep),
                f"home={home} tgt={tgt}",
            )

            # T02 — home symlinked outside -> reject
            _record(
                "T02 reject home symlinked outside root",
                _raises(being_config.being_home, "evil")
                and _raises(being_config.resolve_within, "evil", "Memory"),
                "being_home('evil') / resolve_within('evil',...) must raise",
            )

            # T03 — room (Memory) symlinked outside -> reject (home itself is fine)
            ok_home = (being_config.being_home("trick") == root / "trick")
            _record(
                "T03 reject room symlinked outside root",
                ok_home and _raises(being_config.resolve_within, "trick", "Memory", "x.md"),
                f"home_ok={ok_home}; resolve_within('trick','Memory','x.md') must raise",
            )

            # T04 — '..' and absolute parts rejected (traversal regression)
            _record(
                "T04 reject '..' and absolute parts",
                _raises(being_config.resolve_within, "aria", "..", "escape")
                and _raises(being_config.resolve_within, "aria", "Memory", "..", "..", "etc")
                and _raises(being_config.resolve_within, "aria", "/etc/passwd"),
                "resolve_within with .. / absolute must raise",
            )

            # T05 — bad names rejected
            _record(
                "T05 reject bad being names",
                _raises(being_config.being_home, "a/b")
                and _raises(being_config.being_home, "..")
                and _raises(being_config.being_home, ""),
                "being_home('a/b' | '..' | '') must raise",
            )

            # T05b — BUG-43: dot-only / underscore-or-dot-prefixed / reserved
            # names must be rejected at the chokepoint (being_home('.') otherwise
            # resolves to BEINGS_ROOT itself, containing anything under it).
            _record(
                "T05b reject '.', '_shared', '_Archive', 'shared' (BUG-43)",
                _raises(being_config._safe_being_name, ".")
                and _raises(being_config._safe_being_name, "_shared")
                and _raises(being_config._safe_being_name, "_Archive")
                and _raises(being_config._safe_being_name, "shared")
                and _raises(being_config.being_home, ".")
                and _raises(being_config.resolve_within, ".", "Memory"),
                "'.'/'_shared'/'_Archive'/'shared' + being_home('.') must raise",
            )

            # T06 — resolve_rooms accepts a normal being (3 contained rooms)
            rooms = hands_cage.resolve_rooms("aria")
            rooms_ok = (
                set(rooms) == {"Chamber", "Lattice", "Memory"}
                and all(str(p.resolve()).startswith(str((root / "aria").resolve()) + os.sep)
                        for p in rooms.values())
            )
            _record(
                "T06 resolve_rooms accepts a normal being",
                rooms_ok,
                f"rooms={ {k: str(v) for k, v in rooms.items()} }",
            )

            # T07 — resolve_rooms rejects a symlinked-out home AND BOTH room cases
            # with a CLEAN ValueError (_raises is ValueError-specific: a
            # FileExistsError from a mis-ordered mkdir would propagate and FAIL the
            # probe). (a) room -> existing dir outside; (b) room -> DANGLING symlink.
            rejected_evil = _raises(hands_cage.resolve_rooms, "evil")
            rejected_trick = _raises(hands_cage.resolve_rooms, "trick")   # case (a)
            rejected_dang = _raises(hands_cage.resolve_rooms, "dang")     # case (b)
            rejected_inner = _raises(hands_cage.resolve_rooms, "inner")
            # "builds no bind": no escaping room dir was ever created under `outside`
            no_bind = (not (outside / "loot" / "Chamber").exists()
                       and not (outside / "nope_nonexistent").exists())
            _record(
                "T07 resolve_rooms rejects home + room(existing & dangling) symlinks, no bind built",
                rejected_evil and rejected_trick and rejected_dang and rejected_inner
                and no_bind and (root / "inner" / "Chamber").is_symlink(),
                f"evil={rejected_evil} trick(a)={rejected_trick} dang(b)={rejected_dang} "
                f"inner={rejected_inner} no_bind={no_bind}",
            )

            # T08 — the SESSION-PATH contract the endpoints depend on: an escaping
            # Memory room makes the exact resolve_within(...,"Memory", <leaf>) calls
            # used by session_start/session_stop raise a CLEAN ValueError (the
            # endpoints map that to 400, never a 500), for BOTH an existing-dir-out
            # symlink (trick) and a dangling symlink (dang); a normal being returns
            # a contained path. (being_config layer only — no FastAPI, no live Letta.)
            runlog = "session_run_abcd1234.log"
            session_paths_reject = all(
                _raises(being_config.resolve_within, b, "Memory", leaf)
                for b in ("trick", "dang")
                for leaf in ("session_control.json", runlog)
            )
            ctrl = being_config.resolve_within("aria", "Memory", "session_control.json")
            log = being_config.resolve_within("aria", "Memory", runlog)
            normal_contained = (
                ctrl == root / "aria" / "Memory" / "session_control.json"
                and log == root / "aria" / "Memory" / runlog
            )
            _record(
                "T08 session_control/run-log paths: escaping Memory -> ValueError, normal contained",
                session_paths_reject and normal_contained,
                f"reject={session_paths_reject} normal_contained={normal_contained}",
            )


def main() -> int:
    print("Probe — SEC-003 resolved-root containment (hermetic units)")
    run()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print()
    if passed == total:
        print(f"ALL {total} CHECKS PASSED")
        return 0
    print(f"{passed}/{total} passed — {total - passed} FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
