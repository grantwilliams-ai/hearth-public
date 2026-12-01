#!/usr/bin/env python3
"""Offline unit tests for the Orchestra residue sweep in probe_lifecycle.py, and
for the turn-record purge + read-only count a lifecycle delete uses.

NO Letta, NO real /mnt/vault writes: ORCHESTRA_ROOT, COMMUNITY_ROOT, PROBES_DIR,
LOG_FILE and TURN_STORE_PATH are monkeypatched to a tempdir for the duration of
the run, so the lifecycle log, every removal and every turn row land in the temp
tree. Mirrors the check()/results/counter harness of test_conductor.py.

Run:  .venv/bin/python scripts/test_probe_lifecycle.py
"""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import probe_lifecycle as pl  # noqa: E402
import yaml  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _capture(fn, *a, **k) -> tuple[object, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rv = fn(*a, **k)
    return rv, buf.getvalue()


def _raises_systemexit(fn, *a, **k) -> bool:
    try:
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            fn(*a, **k)
        return False
    except SystemExit:
        return True


# ── _remove_orchestra_path ───────────────────────────────────────────────────
def _test_remove_orchestra_path(orch: Path) -> None:
    leases = orch / "leases"
    leases.mkdir(parents=True, exist_ok=True)

    # symlink target → die (SystemExit), removes nothing
    (orch / "real_target").write_text("x", encoding="utf-8")
    sl = leases / "hearth-probe-a.lease"
    sl.symlink_to(orch / "real_target")
    died = _raises_systemexit(pl._remove_orchestra_path, "hearth-probe-a", sl,
                              kind="file", dry_run=False)
    check("remove_path: symlink target → die", died and sl.is_symlink(),
          "die() raised; symlink left untouched")
    sl.unlink()

    # absent target → returns False, no output
    rv, out = _capture(pl._remove_orchestra_path, "hearth-probe-a",
                       leases / "hearth-probe-a.lease", kind="file", dry_run=False)
    check("remove_path: absent → False / silent", rv is False and out == "",
          f"rv={rv!r} out={out!r}")

    # real dir removed
    d = orch / "ledger" / "hearth-probe-a"
    d.mkdir(parents=True)
    (d / "2026-06-14.json").write_text("{}", encoding="utf-8")
    rv, out = _capture(pl._remove_orchestra_path, "hearth-probe-a", d,
                       kind="dir", dry_run=False)
    check("remove_path: real dir removed", rv is True and not d.exists()
          and "removed Orchestra dir" in out, f"exists={d.exists()}")

    # real file removed
    f = leases / "hearth-probe-a.lease"
    f.write_text("lease", encoding="utf-8")
    rv, out = _capture(pl._remove_orchestra_path, "hearth-probe-a", f,
                       kind="file", dry_run=False)
    check("remove_path: real file removed", rv is True and not f.exists()
          and "removed Orchestra file" in out, f"exists={f.exists()}")

    # dry_run → "would remove", removes nothing
    d2 = orch / "runlogs" / "hearth-probe-a"
    d2.mkdir(parents=True)
    rv, out = _capture(pl._remove_orchestra_path, "hearth-probe-a", d2,
                       kind="dir", dry_run=True)
    check("remove_path: dry_run previews, removes nothing",
          rv is True and d2.exists() and "would remove Orchestra dir" in out,
          f"exists={d2.exists()} out~={out.strip()!r}")
    pl.shutil.rmtree(d2)


# ── _remove_orchestra_artifacts ──────────────────────────────────────────────
def _mk_being_artifacts(orch: Path, name: str) -> dict:
    led = orch / "ledger" / name
    rl = orch / "runlogs" / name
    led.mkdir(parents=True, exist_ok=True)
    (led / "2026-06-14.json").write_text("{}", encoding="utf-8")
    rl.mkdir(parents=True, exist_ok=True)
    (rl / "2026-06-14__run-abc123.log").write_text("log", encoding="utf-8")
    flat = orch / "runlogs" / f"{name}__2026-06-14.log"
    flat.parent.mkdir(parents=True, exist_ok=True)
    flat.write_text("flat", encoding="utf-8")
    lease = orch / "leases" / f"{name}.lease"
    floor = orch / "floor" / f"{name}.json"
    pause = orch / "pauses" / f"{name}.json"
    for p in (lease, floor, pause):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    return {"ledger": led, "runlogs_dir": rl, "flat": flat,
            "lease": lease, "floor": floor, "pause": pause}


def _all_present(paths: dict) -> bool:
    return all(p.exists() for p in paths.values())


def _all_absent(paths: dict) -> bool:
    return all(not p.exists() for p in paths.values())


def _test_remove_orchestra_artifacts(orch: Path) -> None:
    a = _mk_being_artifacts(orch, "hearth-probe-a")
    ab = _mk_being_artifacts(orch, "hearth-probe-ab")

    # sweep the SHORT name → its artifacts gone, the LONGER neighbour intact
    _rv, out = _capture(pl._remove_orchestra_artifacts, "hearth-probe-a",
                        dry_run=False)
    check("sweep removes both runlog shapes (subdir + flat)",
          not a["runlogs_dir"].exists() and not a["flat"].exists(),
          f"subdir={a['runlogs_dir'].exists()} flat={a['flat'].exists()}")
    check("sweep removes ledger/lease/floor/pause",
          not a["ledger"].exists() and not a["lease"].exists()
          and not a["floor"].exists() and not a["pause"].exists(), "")
    check("collision-safe: sweeping -a leaves -ab intact", _all_present(ab),
          f"ab present={_all_present(ab)}")

    # reverse direction: re-make a representative -a pair, sweep -ab, -a survives
    (orch / "leases" / "hearth-probe-a.lease").write_text("x", encoding="utf-8")
    (orch / "ledger" / "hearth-probe-a").mkdir(parents=True, exist_ok=True)
    pl._remove_orchestra_artifacts("hearth-probe-ab", dry_run=False)
    check("collision-safe: sweeping -ab leaves -a intact",
          (orch / "leases" / "hearth-probe-a.lease").exists()
          and (orch / "ledger" / "hearth-probe-a").exists()
          and _all_absent(ab), "both directions verified")
    # cleanup the recreated -a remnants
    (orch / "leases" / "hearth-probe-a.lease").unlink()
    pl.shutil.rmtree(orch / "ledger" / "hearth-probe-a")

    # nothing present → "(none present)"
    _rv, out = _capture(pl._remove_orchestra_artifacts, "hearth-probe-none",
                        dry_run=False)
    check("sweep with nothing present → '(none present)'",
          "(none present)" in out, out.strip())


# ── _report_community_contributions ──────────────────────────────────────────
def _test_report_community(comm: Path, probes: Path) -> None:
    board = comm / "Board.md"
    # Fixture stamped EXACTLY like register_community_tools (em-dash U+2014),
    # plus a non-probe post and a longer-name post to prove no false positives.
    body_secret = "BODY-CONTENT-MUST-NOT-LEAK"
    board.write_text(
        f"# Board\n\n### hearth-probe-a — 2026-06-14T09:00:00Z\n{body_secret}\n"
        f"\n### someone-else — 2026-06-14T10:00:00Z\nother\n"
        f"\n### hearth-probe-ab — 2026-06-14T11:00:00Z\nlonger name\n",
        encoding="utf-8")
    before = board.read_bytes()

    # a create-only area with a file whose CONTENT must not leak
    contrib = comm / "Rooms" / "Contributions"
    contrib.mkdir(parents=True, exist_ok=True)
    (contrib / "note.md").write_text("FILE-BODY-MUST-NOT-LEAK", encoding="utf-8")

    log = pl.LOG_FILE
    log_before = log.read_text(encoding="utf-8") if log.is_file() else ""

    # live run
    _rv, out = _capture(pl._report_community_contributions, "hearth-probe-a",
                        dry_run=False)
    dash_ok = ("Board.md: 1 post" in out
               and "2026-06-14T09:00:00Z" in out)
    check("report: dash-agnostic match finds the em-dash post (count 1)",
          dash_ok, out.strip().replace(chr(10), " | ")[:160])
    check("report: no board/file CONTENT leaks",
          body_secret not in out and "FILE-BODY-MUST-NOT-LEAK" not in out, "")
    check("report: flags create-only area as non-empty + prints its path",
          "non-empty" in out and str(contrib) in out, "")
    check("report: Board.md NOT modified (live)", board.read_bytes() == before, "")
    log_after = log.read_text(encoding="utf-8") if log.is_file() else ""
    check("report: live run writes a lifecycle-log line",
          "manual Community cleanup" in log_after
          and "hearth-probe-a" in log_after
          and len(log_after) > len(log_before), "")

    # dry-run: no log line, no file change, explicit note
    log_before2 = log.read_text(encoding="utf-8") if log.is_file() else ""
    _rv, out = _capture(pl._report_community_contributions, "hearth-probe-a",
                        dry_run=True)
    log_after2 = log.read_text(encoding="utf-8") if log.is_file() else ""
    check("report: dry-run writes NO lifecycle-log line",
          log_after2 == log_before2
          and "(dry-run: no lifecycle-log line written)" in out, "")
    check("report: Board.md NOT modified (dry-run)",
          board.read_bytes() == before, "")

    # nothing to review (fresh empty community tree)
    comm2 = comm.parent / "EmptyCommunitySpace"
    comm2.mkdir(parents=True, exist_ok=True)
    saved = pl.COMMUNITY_ROOT
    pl.COMMUNITY_ROOT = comm2
    try:
        _rv, out = _capture(pl._report_community_contributions,
                            "hearth-probe-z", dry_run=False)
    finally:
        pl.COMMUNITY_ROOT = saved
    check("report: empty community → 'nothing to review'",
          "nothing to review" in out, out.strip())


def _test_probe_scaffold_primary(beings: Path) -> None:
    name = "hearth-probe-primary"
    yaml_path, memory_dir = pl._create_probe_scaffold(name, "agent-fixture")
    doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    check("probe scaffold: explicit implicit Primary Conversation",
          doc.get("primary_conversation") == {"mode": "implicit"},
          str(doc.get("primary_conversation")))
    pl._rollback_probe_scaffold(yaml_path, memory_dir)
    check("probe scaffold: rollback remains complete",
          not yaml_path.exists() and not memory_dir.parent.exists(), "")


# ── turn records: the shared purge + its read-only count ─────────────────────
def _test_turn_records(store_path: Path) -> None:
    """The two helpers a lifecycle delete uses for the turn store (the durable
    turn IDs + dispatch receipts): _purge_turn_records — probe_lifecycle's own
    delete step, and since 2026-10-09 being_lifecycle's too — and
    _count_turn_records, the read-only count a dry-run plan prints."""
    from turn_store import TurnStore

    # no store on this host: nothing to count, nothing to purge, none created
    count_fn = getattr(pl, "_count_turn_records", None)
    check("turn records: a read-only count helper exists", callable(count_fn),
          f"_count_turn_records callable={callable(count_fn)}")
    if not callable(count_fn):
        return
    check("turn records: no store → count 0, purge 0, and no store is created",
          count_fn("hearth-probe-a") == 0
          and pl._purge_turn_records("hearth-probe-a") == 0
          and not store_path.exists() and not store_path.parent.exists(),
          f"exists={store_path.exists()}")

    store = TurnStore(store_path)
    for name, n in (("hearth-probe-a", 3), ("hearth-probe-ab", 2)):
        for i in range(n):
            tid = f"turn-fixture-{name}-{i}"
            store.claim(name, "implicit", tid, "hash-" + tid)
            store.finish(name, "implicit", tid, state="completed",
                         safe_status="ok", message_ids=[], final_text=None)

    before = store_path.read_bytes()
    check("turn records: count is exact per name (not a prefix match)",
          count_fn("hearth-probe-a") == 3 and count_fn("hearth-probe-ab") == 2
          and count_fn("hearth-probe") == 0, "")
    check("turn records: counting leaves the store byte-identical",
          store_path.read_bytes() == before, "")

    removed = pl._purge_turn_records("hearth-probe-a")
    check("turn records: purge returns the count it removed", removed == 3,
          f"removed={removed}")
    check("turn records: collision-safe — purging -a leaves -ab intact",
          count_fn("hearth-probe-a") == 0 and count_fn("hearth-probe-ab") == 2, "")
    check("turn records: purging a name with no rows is a clean 0",
          pl._purge_turn_records("hearth-probe-a") == 0, "")

    # The purge is scoped to ONE name. Opening a TurnStore (what this helper
    # used to do) runs the store's housekeeping for EVERY name — expired
    # finished rows, and every receipt whose turn row is gone — so a probe's
    # delete could remove another name's rows, and remove some of its own
    # before counting them. Rows are planted by plain SQL from here on: the
    # already-open `store` is used only to write, never re-opened.
    import sqlite3
    import time

    for i in range(2):
        tid = f"turn-fixture-hearth-probe-c-{i}"
        store.claim("hearth-probe-c", "implicit", tid, "hash-" + tid)
        store.mark_dispatched("hearth-probe-c", "implicit", tid, owner_pid=1,
                              conversation_target="implicit", dispatch_hash="h")
        store.finish("hearth-probe-c", "implicit", tid, state="completed",
                     safe_status="ok", message_ids=[], final_text=None)
    old = time.time() - 40 * 24 * 60 * 60          # past the 30-day retention
    db = sqlite3.connect(store_path)
    db.execute("UPDATE turns SET created_at=?, updated_at=? WHERE being=? "
               "AND turn_id=?", (old, old, "hearth-probe-ab",
                                 "turn-fixture-hearth-probe-ab-0"))
    db.execute("DELETE FROM turns WHERE being=? AND turn_id=?",
               ("hearth-probe-c", "turn-fixture-hearth-probe-c-0"))
    db.commit()
    db.close()

    check("turn records: the count is turns plus receipts left without a turn",
          count_fn("hearth-probe-c") == 2, f"count={count_fn('hearth-probe-c')}")
    opened: list = []
    real_init = TurnStore.__init__

    def _spy_init(self, *a, **k):
        opened.append(a)
        return real_init(self, *a, **k)

    TurnStore.__init__ = _spy_init
    try:
        removed = pl._purge_turn_records("hearth-probe-c")
    finally:
        TurnStore.__init__ = real_init
    check("turn records: the purge removes and returns that same count",
          removed == 2 and count_fn("hearth-probe-c") == 0, f"removed={removed}")
    check("turn records: the purge opens no TurnStore (no housekeeping for "
          "every name)", opened == [], f"TurnStore opened {len(opened)} time(s)")
    check("turn records: another name's row past retention is still there",
          count_fn("hearth-probe-ab") == 2, f"count={count_fn('hearth-probe-ab')}")

    # LAST (it damages the store): a receipts table with NO turns table is an
    # incomplete restore, not an empty store. The count must not say 0, and the
    # purge must not write into a store whose shape it does not recognise.
    db = sqlite3.connect(store_path)
    db.execute("DROP TABLE turns")
    db.commit()
    db.close()
    before = store_path.read_bytes()
    seen = []
    for fn in (count_fn, pl._purge_turn_records):
        try:
            seen.append(f"returned {fn('hearth-probe-ab')!r}")
        except Exception as exc:  # noqa: BLE001 — the class is the observation
            seen.append(type(exc).__name__)
    check("turn records: receipts with no turns table — the count and the "
          "purge both refuse (TurnStoreUnreadable) and the file is untouched",
          seen == ["TurnStoreUnreadable", "TurnStoreUnreadable"]
          and store_path.read_bytes() == before, repr(seen))


def main() -> int:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    orch = root / "orchestra"
    comm = root / "shared" / "CommunitySpace"
    probes = root / "probes"
    beings = root / "beings"
    for d in (orch, comm, probes, beings):
        d.mkdir(parents=True, exist_ok=True)

    saved = {
        "ORCHESTRA_ROOT": pl.ORCHESTRA_ROOT, "COMMUNITY_ROOT": pl.COMMUNITY_ROOT,
        "PROBES_DIR": pl.PROBES_DIR, "BEINGS_ROOT": pl.BEINGS_ROOT,
        "LOG_FILE": pl.LOG_FILE, "TURN_STORE_PATH": pl.TURN_STORE_PATH,
    }
    pl.ORCHESTRA_ROOT = orch
    pl.COMMUNITY_ROOT = comm
    pl.PROBES_DIR = probes          # so log_action() writes into the tempdir...
    pl.BEINGS_ROOT = beings
    pl.LOG_FILE = probes / "_lifecycle.log"   # ...not the real /mnt/vault/probes
    # The turn store too: private to this run whatever the environment says.
    pl.TURN_STORE_PATH = root / "turn-store" / "turns.sqlite3"
    try:
        _test_remove_orchestra_path(orch)
        _test_remove_orchestra_artifacts(orch)
        _test_report_community(comm, probes)
        _test_probe_scaffold_primary(beings)
        _test_turn_records(pl.TURN_STORE_PATH)
    finally:
        for k, v in saved.items():
            setattr(pl, k, v)
        tmp.cleanup()

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
