#!/usr/bin/env python3
"""Probe — PRES-003 exact-boundary .af matcher in scripts/manage_router.

Two layers, both hermetic (no Letta, no real entity, no /mnt/vault writes):

  UNIT — manage_router._af_name_matches directly. This is the module-level
  matcher _last_snapshot now applies to the SHARED backups stream (it mirrors
  snapshot_create._af_name_matches). Confirms a name like 'ann' matches only
  its own .af and never a longer-named neighbour's ('anna_*', 'annabel-*',
  'announce*'); also the realistic auto-numbered-probe collision
  ('hearth-probe-0' vs 'hearth-probe-01-*').

  INTEGRATION — the /beings listing over create_manage_router(...) with a stub
  client and temp beings_root/probes_root/backups_root. A being 'ann' plus a
  shared backups stream holding ann.af, a newer ann_<date>.af, and a NEWEST
  anna_<date>.af (anna is NOT a being — its .af just shares the stream). Asserts
  the snapshot reported for 'ann' is ann's own newest .af and NEVER anna's. The
  mtimes are set so the OLD loose glob (`{name}*.af`) would have picked anna —
  so this case genuinely exercises the fix, not an always-pass.

Run:
    python probes/probe_last_snapshot_match_units.py

Mirrors probes/probe_model_favorites_units.py's idiom — a _record() PASS/FAIL
accumulator over a TestClient, sys.exit(0/1).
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
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO))

import being_config       # noqa: E402  (sys.path adjusted above)
import manage_router      # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import yaml  # noqa: E402


AGENT_ID = "agent-SECRET-DO-NOT-LEAK-123"
BEING = "ann"                      # the short name that the loose glob over-matched

_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


# ── UNIT: the boundary matcher manage_router now uses ──────────────────────

def _unit_cases() -> None:
    m = manage_router._af_name_matches

    # K-B2 (2026-10-11): one definition — the router uses snapshot_create's
    # matcher itself, so a fix to the original cannot leave a stale copy here.
    import snapshot_create
    _record("U one matcher: manage_router uses snapshot_create's own function",
            m is snapshot_create._af_name_matches, "expected the same object")

    # name='ann' MATCHES only its own .af.
    # (The third is the snapshot-export shape; "ann_restore.af" was an
    # invented shape no producer writes, and the fixed matcher refuses it.)
    should_match = ["ann.af", "ann-20260601.af", "ann_snapshot_20260601_101500.af"]
    for fname in should_match:
        _record(f"U match {fname!r}", m("ann", fname) is True, "expected match")

    # name='ann' does NOT match a longer-named neighbour in the shared stream.
    should_not = ["anna.af", "anna_20260601.af", "annabel-x.af", "announce.af"]
    for fname in should_not:
        _record(f"U no-match {fname!r}", m("ann", fname) is False, "expected no-match")

    # A normal exact name still resolves (the common, non-colliding case).
    _record("U exact name resolves",
            m("lucian", "lucian.af") is True
            and m("lucian", "lucian-20260601.af") is True
            and m("lucian", "lucian_snapshot_20260601_101500.af") is True
            and m("lucian", "lucian_restore.af") is False,
            "lucian.af / lucian-<date>.af / lucian_<label>_<date>_<time>.af; "
            "an invented shape is not matched")

    # Realistic auto-numbered-probe collision (the finding's lead example):
    # 'hearth-probe-0' must NOT pick up 'hearth-probe-01*'.
    _record("U probe-0 matches own",
            m("hearth-probe-0", "hearth-probe-0.af") is True
            and m("hearth-probe-0", "hearth-probe-0-20260601.af") is True,
            "exact + dash-dated")
    _record("U probe-0 rejects probe-01",
            m("hearth-probe-0", "hearth-probe-01.af") is False
            and m("hearth-probe-0", "hearth-probe-01-20260601.af") is False,
            "no prefix bleed onto the next auto-number")


# ── INTEGRATION: /beings attributes ann's OWN newest .af, never anna's ─────

class _Agents:
    def list(self):                       # _letta_reachable() catches -> up=False
        raise RuntimeError("offline — stub client")


class _StubClient:
    def __init__(self) -> None:
        self.agents = _Agents()


def _write_manifest(beings_root: Path, name: str) -> None:
    beings_root.mkdir(parents=True, exist_ok=True)
    (beings_root / f"{name}.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "status": "prepared_home",
                        "agent_id": AGENT_ID, "name": name}),
        encoding="utf-8",
    )


def _touch_af(backups_root: Path, fname: str, mtime: float) -> None:
    backups_root.mkdir(parents=True, exist_ok=True)
    p = backups_root / fname
    p.write_text("{}", encoding="utf-8")     # content irrelevant; never read
    os.utime(p, (mtime, mtime))


def _integration_case() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        probes_root = tmp / "probes"
        backups_root = tmp / "backups"

        _write_manifest(beings_root, BEING)        # only 'ann' is a being

        # Shared backups stream. Fixed mtimes so the NEWEST overall is anna's —
        # i.e. the OLD `glob("ann*.af")` would have returned anna_20260601.af.
        base = 1_700_000_000.0
        _touch_af(backups_root, "ann.af", base)                  # ann's oldest
        _touch_af(backups_root, "ann_20260601.af", base + 100)   # ann's newest own
        _touch_af(backups_root, "anna_20260601.af", base + 200)  # newest overall — NOT ann's

        router = manage_router.create_manage_router(
            client=_StubClient(),
            beings_root=beings_root,
            probes_root=probes_root,
            backups_root=backups_root,
        )
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        c = TestClient(app)

        # being_config.load() reads from being_config.BEINGS_ROOT (not the
        # factory arg); point it at the temp tree so the run stays hermetic.
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root):
            r = c.get("/api/manage/beings")

        ok_status = r.status_code == 200
        rows = r.json() if ok_status else []
        ann = next((e for e in rows if e.get("name") == BEING), None)
        snap = (ann or {}).get("last_snapshot")
        reported = (snap or {}).get("file")

        _record("I /beings ann snapshot is ann's own newest",
                 ok_status and reported == "ann_20260601.af",
                 f"status={r.status_code} reported={reported!r}")
        _record("I /beings never attributes anna's .af to ann",
                 reported != "anna_20260601.af" and reported is not None,
                 f"reported={reported!r}")
        # The listing must not leak the agent_id or a filesystem path.
        body = r.text
        _record("I no agent_id / path leak in /beings body",
                 AGENT_ID not in body and str(tmp) not in body,
                 "scanned response body")


def _integration_race_case() -> None:
    """BUG-23: a .af that vanishes / is quarantine-renamed (.af -> .af.incomplete)
    between glob and stat must be SKIPPED, not 500 the /beings listing. A broken
    symlink named to match the being reproduces the race (stat() raises)."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root = tmp / "beings"
        probes_root = tmp / "probes"
        backups_root = tmp / "backups"
        _write_manifest(beings_root, BEING)
        base = 1_700_000_000.0
        _touch_af(backups_root, "ann.af", base)                 # ann's real, older
        _touch_af(backups_root, "ann_20260601.af", base + 100)  # ann's newest survivor
        # A candidate the glob matches but stat() cannot reach — the race.
        os.symlink(backups_root / "does-not-exist.af",
                   backups_root / "ann_20260701.af")

        router = manage_router.create_manage_router(
            client=_StubClient(), beings_root=beings_root,
            probes_root=probes_root, backups_root=backups_root)
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        c = TestClient(app)
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root):
            r = c.get("/api/manage/beings")
        rows = r.json() if r.status_code == 200 else []
        ann = next((e for e in rows if e.get("name") == BEING), None)
        reported = ((ann or {}).get("last_snapshot") or {}).get("file")
        _record("I /beings survives a vanished .af (BUG-23) -> 200, newest survivor",
                 r.status_code == 200 and reported == "ann_20260601.af",
                 f"status={r.status_code} reported={reported!r}")


def _snapshot_create_cases() -> None:
    """K-B2: the shared helper in scripts/snapshot_create.py matches only the
    real producer shapes, so a name that is a prefix of another resident's
    ('lucien' / 'lucien-prime') cannot collide."""
    import snapshot_create
    m = snapshot_create._af_name_matches
    own = ["lucien.af", "lucien-restorepoint-20261011T101500Z-ab12cd34.af",
           "lucien-2026-10-11.af", "lucien-20261011.af",
           "lucien_snapshot_20261011_101500.af"]
    for f in own:
        _record(f"S match {f!r}", m("lucien", f) is True, "own file")
    other = ["lucien-prime.af", "lucien-prime-restorepoint-20261011T101500Z-ab12cd34.af",
             "lucien-prime-2026-10-11.af", "lucien_prime_snapshot_20261011_101500.af",
             "lucien2.af", "lucien-restorepoint.af", "xlucien.af", "lucien.afx",
             "lucien-restorepoint-1.af.incomplete"]
    for f in other:
        _record(f"S no-match {f!r}", m("lucien", f) is False, "not lucien's")
    _record("S the longer name still matches its own files",
            m("lucien-prime", "lucien-prime-restorepoint-1-ab.af") is True
            and m("lucien-prime", "lucien-prime.af") is True, "own files")
    _record("S probe-0 vs probe-01 still separated",
            m("hearth-probe-0", "hearth-probe-0-20260601.af") is True
            and m("hearth-probe-0", "hearth-probe-01-20260601.af") is False, "")
    _record("S empty name matches nothing", m("", "x.af") is False, "")

    # D2 (2026-10-11): a sibling whose name continues with DIGITS. The date in
    # a dated export must be a real calendar date, and the tail only what a
    # producer writes, so the sibling's files are not the shorter name's.
    rp = "-restorepoint-20261011T101500Z-ab12cd34.af"
    digit_siblings = [
        ("ann", "ann-2026-2026-10-11.af"),          # Kimi's case
        ("ann", "ann-2026" + rp),
        ("ann", "ann-2026.af"),
        ("ann", "ann-2026-10-2026-10-11.af"),
        ("ann", "ann-2026-10" + rp),
        ("ann", "ann-2026-10.af"),
        ("ann", "ann-2026-10-11" + rp),
        ("ann", "ann-2026-10-11-2026-10-12.af"),
        ("ann", "ann-20261011-20261012.af"),
        ("x", "x-1012-2026-10-11.af"),
        ("x", "x-1012" + rp),
        ("x", "x-1012.af"),
        ("x", "x-1012_20261011.af"),
        ("ann", "ann_2026_20261011.af"),            # underscore forms
        ("ann", "ann_2026_snapshot_20261011_101500.af"),
        ("ann", "ann_2026-10-11_snapshot_20261011_101500.af"),
        ("ann", "ann-2026-13-01.af"),               # no month 13
        ("ann", "ann-2026-10-32.af"),               # no day 32
        ("ann", "ann-2026-10-11-notes.af"),         # a tail no producer writes
    ]
    for name, f in digit_siblings:
        _record(f"S digit sibling: {name!r} does not own {f!r}",
                m(name, f) is False, "another home's file")
    still_own = [
        ("ann", "ann-2026-10-11.af"), ("ann", "ann_20261011.af"),
        ("ann", "ann-20261011T101500Z.af"), ("ann", "ann-2026-10-11_101500.af"),
        ("ann-2026", "ann-2026-2026-10-11.af"), ("ann-2026", "ann-2026" + rp),
        ("ann-2026-10", "ann-2026-10-2026-10-11.af"),
        ("x-1012", "x-1012-2026-10-11.af"), ("x-1012", "x-1012.af"),
    ]
    for name, f in still_own:
        _record(f"S still its own: {name!r} owns {f!r}", m(name, f) is True, "")

    # The longest-name rule: where no pattern can tell (the bare file of a home
    # named like a date), the caller's list of home names decides.
    homes = frozenset({"ann", "ann-2026-10-11", "ann-restorepoint-a", "bo"})
    _record("S longest name wins: the dated-looking file is the longer home's",
            m("ann", "ann-2026-10-11.af", homes) is False
            and m("ann-2026-10-11", "ann-2026-10-11.af", homes) is True, "")
    _record("S longest name wins: a home named '<name>-restorepoint-…'",
            m("ann", "ann-restorepoint-a.af", homes) is False
            and m("ann", "ann-restorepoint-a" + rp, homes) is False
            and m("ann-restorepoint-a", "ann-restorepoint-a" + rp, homes) is True, "")
    _record("S longest name wins: without that home the file is still ann's",
            m("ann", "ann-2026-10-11.af", frozenset({"ann", "bo"})) is True
            and m("ann", "ann-2026-10-11.af") is True
            and m("ann", "ann" + rp, homes) is True, "")

    # _af_home_names: manifests and home folders, names only; a missing root
    # adds nothing and does not raise.
    with tempfile.TemporaryDirectory() as td:
        b, pr = Path(td) / "beings", Path(td) / "probes"
        b.mkdir()
        (b / "ann.yaml").write_text("", encoding="utf-8")
        (b / "ann-2026-10-11").mkdir()
        (b / ".hidden.yaml").write_text("", encoding="utf-8")
        got = snapshot_create._af_home_names(b, pr)
        _record("S home names: manifest stems + home folders, missing root tolerated",
                got == frozenset({"ann", "ann-2026-10-11"}), f"got {sorted(got)}")


def _integration_sibling_case() -> None:
    """D2: two real homes, 'ann' and 'ann-2026-10-11'. The newest files in the
    shared stream are the longer-named home's; /beings gives each its own."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings_root, probes_root = tmp / "beings", tmp / "probes"
        backups_root = tmp / "backups"
        sib = BEING + "-2026-10-11"
        _write_manifest(beings_root, BEING)
        _write_manifest(beings_root, sib)
        base = 1_700_000_000.0
        own = BEING + "-restorepoint-20261010T101500Z-ab12cd34.af"
        sib_rp = sib + "-restorepoint-20261011T101500Z-ab12cd34.af"
        _touch_af(backups_root, own, base)
        _touch_af(backups_root, sib_rp, base + 100)
        _touch_af(backups_root, sib + ".af", base + 200)   # reads as ann's dated export
        router = manage_router.create_manage_router(
            client=_StubClient(), beings_root=beings_root,
            probes_root=probes_root, backups_root=backups_root)
        app = FastAPI()
        app.include_router(router, prefix="/api/manage")
        c = TestClient(app)
        with mock.patch.object(being_config, "BEINGS_ROOT", beings_root):
            r = c.get("/api/manage/beings")
        rows = r.json() if r.status_code == 200 else []
        got = {e.get("name"): (e.get("last_snapshot") or {}).get("file")
               for e in rows}
        _record("I sibling homes: 'ann' is shown its own restore point",
                got.get(BEING) == own, f"got {got.get(BEING)!r}")
        _record("I sibling homes: the longer-named home is shown its own newest",
                got.get(sib) == sib + ".af", f"got {got.get(sib)!r}")


def run() -> None:
    print("UNIT — manage_router._af_name_matches:")
    _unit_cases()
    print("UNIT — snapshot_create._af_name_matches (shared helper):")
    _snapshot_create_cases()
    print("INTEGRATION — /beings snapshot attribution:")
    _integration_case()
    _integration_race_case()
    _integration_sibling_case()


def main() -> int:
    print("Probe — PRES-003 exact-boundary .af matcher (manage_router)")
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
