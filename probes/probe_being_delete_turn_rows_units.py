#!/usr/bin/env python3
"""Probe — deleting a prepared home removes its turn-store rows (pre-move-in
close-out, Stream N6, 2026-10-09).

The gap: probe_lifecycle's delete purges the probe's rows from the turn store
(the durable turn IDs and dispatch receipts the converse door, Sessions, days
and Hands write under a being's name). being_lifecycle's delete did not, so a
deleted home's receipts stayed behind and had to be removed by hand.

Hermetic: the real being_lifecycle.cmd_delete over the real turn lease and a
REAL TurnStore — every path redirected into a TemporaryDirectory, INCLUDING the
turn store (probe_lifecycle.TURN_STORE_PATH is patched here, so this file is
private whatever the environment says). The Letta client is a stub; the
no-live-agent cascade makes no Letta call. Raw ids are synthetic sentinels.

  D  the dry run lists the rows and changes nothing
  X  the confirmed delete removes exactly this home's rows, reports the count
     only, and does it only after the home itself is gone
  P  the purge is scoped to ONE name (fix round 1, review finding 2): it never
     opens a TurnStore — whose constructor expires old rows and drops orphan
     receipts for EVERY name — so another being's rows, aged or unresolved or
     receipt-only, are byte-for-byte untouched; and the dry run and the delete
     count the same thing (turns plus receipts with no turn)
  F  a purge that fails is named by type and never aborts or falsely fails the
     removal; a refused or aborted delete purges nothing; a purge that fails
     half-way removes nothing (it is one transaction)

(The strictly read-only count the dry run uses — turn_store.record_counts — is
pinned in probes/probe_residue_report_units.py section E, with the residue
finding that names any rows a failed purge leaves behind.)

Run (always with a private turn store, warnings folder and temp folder):
    HEARTH_TURN_STORE=<scratch>/turns.sqlite3 HEARTH_WARNINGS_DIR=<scratch>/warnings \\
    TMPDIR=<scratch>/tmp .venv/bin/python3 probes/probe_being_delete_turn_rows_units.py
"""
from __future__ import annotations

import contextlib
import io
import shutil
import sqlite3
import sys
import tempfile
import time
from argparse import Namespace
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import being_lifecycle as bl  # noqa: E402
import probe_lifecycle as pl  # noqa: E402
import residue_report as rr  # noqa: E402 — the finding that names leftover rows
import turn_lease  # noqa: E402
import turn_store  # noqa: E402
from turn_store import TurnStore  # noqa: E402

import yaml  # noqa: E402

NAME = "teardown-check-01"
OTHER = "teardown-check-02"
AGENT_ID = "agent-SYNTHETIC-N6-TEARDOWN-0001"
TURN_SENTINEL = "turn-SYNTHETIC-N6-ROW"
TEXT_SENTINEL = "SYNTHETIC-FINAL-TEXT-MUST-NOT-PRINT"

_results: list[tuple[str, bool, str]] = []
_OUTPUT: list[str] = []


def check(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, bool(ok), detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {case}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


class _StubClient:
    """No live agent by this name -> the shortest cascade; no Letta call."""

    def __init__(self, *a, **k):
        class _Agents:
            def list(self, name=None, limit=None):
                return []
        self.agents = _Agents()


def seed(store_path: Path, being: str, n: int, *, with_receipts: bool = True) -> None:
    """n finished turns for `being`: a turn row each, and a settled receipt."""
    store = TurnStore(store_path)
    for i in range(n):
        tid = f"{TURN_SENTINEL}-{being}-{i}"
        store.claim(being, "implicit", tid, "hash-" + tid)
        if with_receipts:
            store.mark_dispatched(being, "implicit", tid, owner_pid=1,
                                  conversation_target="implicit",
                                  dispatch_hash=turn_store.dispatch_hash("x"))
        store.finish(being, "implicit", tid, state="completed",
                     safe_status="ok", message_ids=[], final_text=TEXT_SENTINEL)


def rows(store_path: Path, being: str) -> tuple[int, int]:
    """(turn rows, receipt rows) for a name — a plain read, no TurnStore()."""
    db = sqlite3.connect(store_path)
    try:
        t = db.execute("SELECT COUNT(*) FROM turns WHERE being=?", (being,)).fetchone()[0]
        r = db.execute("SELECT COUNT(*) FROM turn_receipts WHERE being=?",
                       (being,)).fetchone()[0]
        return int(t), int(r)
    finally:
        db.close()


@contextlib.contextmanager
def home(*, seed_rows: int = 3, store_exists: bool = True,
         deregister_raises: bool = False):
    """A prepared home `NAME` in a temp tree, with a private REAL turn store.
    Yields (beings_root, store_path)."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings = tmp / "beings"
        (beings / NAME).mkdir(parents=True)
        (beings / f"{NAME}.yaml").write_text(yaml.safe_dump(
            {"schema_version": 1, "status": "active", "agent_id": AGENT_ID,
             "name": NAME}), encoding="utf-8")
        orch = tmp / "orchestra"
        for sub in ("leases", "floor", "pauses"):
            (orch / sub).mkdir(parents=True)
        store_path = tmp / "state" / "turns.sqlite3"
        if store_exists:
            seed(store_path, NAME, seed_rows)
            seed(store_path, OTHER, 2)

        def _dereg(client, tools, dry_run=False):
            if deregister_raises:
                raise RuntimeError("injected mid-cascade failure")

        # pl.BEINGS_ROOT too: the delete asks probe_lifecycle who else owns a
        # scaffold (scaffold_owner_names) — unpatched, that would list the live
        # beings folder. Every root this delete can reach is in the tempdir.
        with mock.patch.object(bl, "BEINGS_ROOT", beings), \
                mock.patch.object(pl, "BEINGS_ROOT", beings), \
                mock.patch.object(bl, "LOG_FILE", beings / "_lifecycle.log"), \
                mock.patch.object(bl, "Letta", _StubClient), \
                mock.patch.object(turn_lease, "LEASES_DIR", tmp / "leases"), \
                mock.patch.dict("os.environ", {"HEARTH_TURN_STORE": str(store_path)}), \
                mock.patch.object(pl, "TURN_STORE_PATH", store_path), \
                mock.patch.object(pl, "ORCHESTRA_ROOT", orch), \
                mock.patch.object(pl, "load_env", lambda: {
                    "LETTA_BASE_URL": "http://x", "LETTA_SERVER_PASSWORD": "pw"}), \
                mock.patch.object(pl, "_get_probe_tools", lambda c, ident: []), \
                mock.patch.object(pl, "_deregister_tools", _dereg):
            yield beings, store_path


def run_delete(*, dry_run: bool = False):
    """Drive cmd_delete. Returns (rc | ("exit", code) | ("raised", type), out, err)."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = bl.cmd_delete(Namespace(name=NAME, confirmed=not dry_run,
                                         dry_run=dry_run, external_ack=False))
    except SystemExit as e:
        rc = ("exit", e.code)
    except Exception as e:  # noqa: BLE001 — an injected failure is the observation
        rc = ("raised", type(e).__name__)
    _OUTPUT.extend([out.getvalue(), err.getvalue()])
    return rc, out.getvalue(), err.getvalue()


def home_gone(beings: Path) -> bool:
    return not (beings / NAME).exists() and not (beings / f"{NAME}.yaml").exists()


# ── D: the dry run ───────────────────────────────────────────────────────────
def section_dry_run() -> None:
    print("[SECTION D] the dry run lists the rows and changes nothing")
    with home(seed_rows=3) as (beings, store_path):
        before = store_path.read_bytes()
        rc, out, _err = run_delete(dry_run=True)
        lines = [ln for ln in out.splitlines() if "turn records" in ln]
        check("D01 the dry-run plan has a turn-records line with the count",
              rc == 0 and len(lines) == 1 and lines[0].split()[-1] == "3"
              and lines[0].startswith("  turn records:"), repr(lines))
        check("D02 the dry run changed nothing: the store is byte-identical, the "
              "home stands",
              store_path.read_bytes() == before and rows(store_path, NAME) == (3, 3)
              and (beings / NAME).exists() and (beings / f"{NAME}.yaml").exists())
    with home(store_exists=False) as (beings, store_path):
        rc, out, _err = run_delete(dry_run=True)
        lines = [ln for ln in out.splitlines() if "turn records" in ln]
        check("D03 no turn store on this host: the plan says 0 and creates none",
              rc == 0 and len(lines) == 1 and lines[0].split()[-1] == "0"
              and not store_path.exists() and not store_path.parent.exists(),
              repr(lines))
    with home(seed_rows=1) as (beings, store_path):
        store_path.write_bytes(b"this is not a database " * 64)
        rc, out, _err = run_delete(dry_run=True)
        lines = [ln for ln in out.splitlines() if "turn records" in ln]
        check("D04 a store that cannot be read: the plan says unknown, never 0",
              rc == 0 and len(lines) == 1 and lines[0].split()[-1] == "unknown",
              repr(lines))
    # A receipts table with no turns table is an incomplete restore, not an
    # empty store (fix round 1, review finding 5).
    with home(seed_rows=2) as (beings, store_path):
        _sql(store_path, "DROP TABLE turns")
        rc, out, _err = run_delete(dry_run=True)
        lines = [ln for ln in out.splitlines() if "turn records" in ln]
        check("D05 a store with receipts but no turns table: the plan says "
              "unknown, never 0",
              rc == 0 and len(lines) == 1 and lines[0].split()[-1] == "unknown",
              repr(lines))


# ── X: the confirmed delete ──────────────────────────────────────────────────
def section_delete() -> None:
    print("[SECTION X] the confirmed delete removes this home's rows")
    with home(seed_rows=3) as (beings, store_path):
        rc, out, err = run_delete()
        check("X01 the delete completes (rc 0) and the home is gone",
              rc == 0 and home_gone(beings), f"rc={rc} err={err.strip()[-200:]}")
        check("X02 this home's turn rows AND receipts are gone from the store",
              rows(store_path, NAME) == (0, 0), repr(rows(store_path, NAME)))
        check("X03 another name's rows are untouched",
              rows(store_path, OTHER) == (2, 2), repr(rows(store_path, OTHER)))
        check("X03b …and the residue report finds nothing left under the deleted "
              "home's name",
              rr.turn_record_findings(store_path, {OTHER}) == ([], []),
              repr(rr.turn_record_findings(store_path, {OTHER})))
        lines = [ln for ln in out.splitlines() if "turn records" in ln]
        check("X04 the delete summary reports the count, and only the count",
              lines == ["  turn records: removed 3"], repr(lines))
        check("X05 the summary still ends with the home removed",
              out.rstrip().splitlines()[-1].startswith(f"removed prepared home: {NAME}")
              or f"removed prepared home: {NAME}" in out, out[-200:])

    with home(store_exists=False) as (beings, store_path):
        rc, out, _err = run_delete()
        lines = [ln for ln in out.splitlines() if "turn records" in ln]
        check("X06 no turn store on this host: removed 0, and none is created",
              rc == 0 and home_gone(beings)
              and lines == ["  turn records: removed 0"]
              and not store_path.exists(), repr(lines))

    # Order: the rows go only AFTER the home itself is removed — the scaffold
    # and manifest are the retry anchors, and a delete that stops short of them
    # must leave the home's receipts as they were.
    with home(seed_rows=3) as (beings, store_path):
        seen: list[dict] = []          # EVERY call, in order
        real_purge = pl._purge_turn_records

        def _purge_spy(name):
            seen.append({"scaffold": (beings / NAME).exists(),
                         "manifest": (beings / f"{NAME}.yaml").exists(),
                         "lease_held": turn_lease.lease_busy(NAME)})
            return real_purge(name)

        with mock.patch.object(pl, "_purge_turn_records", _purge_spy):
            rc, _out, _err = run_delete()
        check("X07 the purge is the shared probe_lifecycle call, made exactly "
              "ONCE, after the scaffold and manifest are gone, inside the held "
              "turn lease",
              rc == 0 and seen == [{"scaffold": False, "manifest": False,
                                    "lease_held": True}], repr(seen))

    # This harness itself stays inside its tempdir: the delete asks who else
    # owns a scaffold, and every such listing must be of the temp beings root.
    with home(seed_rows=1) as (beings, store_path):
        listed: list[Path] = []
        real_owners = pl.scaffold_owner_names

        def _owners_spy():
            listed.append(pl.BEINGS_ROOT)
            return real_owners()

        with mock.patch.object(pl, "scaffold_owner_names", _owners_spy):
            rc, _out, _err = run_delete()
        check("X08 hermetic: every beings-root listing this delete made was of "
              "the temp tree", rc == 0 and bool(listed)
              and all(r == beings for r in listed), repr(listed))


# ── P: the purge is scoped to one name ───────────────────────────────────────
THIRD = "teardown-check-03"     # a name with a turn still unresolved
FOURTH = "teardown-check-04"    # a name left with a receipt alone
OLD_S = 40 * 24 * 60 * 60       # older than the store's 30-day retention


def _sql(store_path: Path, statement: str, args: tuple = ()) -> list:
    db = sqlite3.connect(store_path)
    try:
        got = db.execute(statement, args).fetchall()
        db.commit()
        return got
    finally:
        db.close()


def _everyone_else(store_path: Path) -> tuple:
    """Every row that is NOT the deleted home's, exactly as stored."""
    return (_sql(store_path, "SELECT * FROM turns WHERE being != ? "
                             "ORDER BY being, conversation_key, turn_id", (NAME,)),
            _sql(store_path, "SELECT * FROM turn_receipts WHERE being != ? "
                             "ORDER BY being, conversation_key, turn_id", (NAME,)))


def _age(store_path: Path, being: str, i: int) -> None:
    old = time.time() - OLD_S
    _sql(store_path, "UPDATE turns SET created_at=?, updated_at=? "
                     "WHERE being=? AND turn_id=?",
         (old, old, being, f"{TURN_SENTINEL}-{being}-{i}"))


def _drop_turn_keep_receipt(store_path: Path, being: str, i: int) -> None:
    _sql(store_path, "DELETE FROM turns WHERE being=? AND turn_id=?",
         (being, f"{TURN_SENTINEL}-{being}-{i}"))


def section_scoped() -> None:
    """Opening a TurnStore runs the store's GLOBAL housekeeping: it expires old
    finished rows for EVERY name and drops every receipt whose turn row is gone.
    A delete of one home must do neither — it holds only that home's lease —
    and must report the count it actually removed. All seeding below happens
    first; the aged and receipt-only rows are planted by plain SQL afterwards
    (opening a TurnStore would sweep them)."""
    print("[SECTION P] the purge touches only the deleted name, and counts what "
          "it removes")
    check("P00 turn_store.purge_being exists (a purge with no global cleanup)",
          callable(getattr(turn_store, "purge_being", None)),
          "no scoped purge in turn_store")

    # P01-P04: other names' rows — aged, unresolved, receipt-only — survive
    # byte for byte.
    with home(seed_rows=3) as (beings, store_path):
        store = TurnStore(store_path)
        store.claim(THIRD, "implicit", "turn-open", "hash-open")
        store.mark_dispatched(THIRD, "implicit", "turn-open", owner_pid=1,
                              conversation_target="implicit",
                              dispatch_hash=turn_store.dispatch_hash("x"))
        del store
        seed(store_path, FOURTH, 1)
        _age(store_path, OTHER, 0)                     # past retention
        _drop_turn_keep_receipt(store_path, FOURTH, 0)  # a receipt alone
        before = _everyone_else(store_path)
        opened: list = []
        real_init = TurnStore.__init__

        def _spy_init(self, *a, **k):
            opened.append(a)
            return real_init(self, *a, **k)

        with mock.patch.object(TurnStore, "__init__", _spy_init):
            rc, out, err = run_delete()
        after = _everyone_else(store_path)
        check("P01 the delete completes and removes the home's own rows",
              rc == 0 and rows(store_path, NAME) == (0, 0)
              and "  turn records: removed 3" in out.splitlines(),
              f"rc={rc} rows={rows(store_path, NAME)} err={err.strip()[-160:]}")
        check("P02 every OTHER name's rows are exactly as they were — a finished "
              "row past retention, a receipt left alone, an open turn",
              before == after and rows(store_path, OTHER) == (2, 2)
              and rows(store_path, FOURTH) == (0, 1)
              and rows(store_path, THIRD) == (1, 1),
              f"other={rows(store_path, OTHER)} fourth={rows(store_path, FOURTH)} "
              f"third={rows(store_path, THIRD)}")
        check("P03 the unrelated being's unresolved turn is still unresolved",
              turn_store.unresolved_count(store_path, THIRD) == 1,
              f"unresolved={turn_store.unresolved_count(store_path, THIRD)}")
        check("P04 the purge never opened a TurnStore (no global housekeeping)",
              opened == [], f"TurnStore opened {len(opened)} time(s)")

    # P05-P06: the home's own odd rows — one past retention, one receipt whose
    # turn row is gone. The plan and the delete count the same three records.
    with home(seed_rows=3) as (beings, store_path):
        _age(store_path, NAME, 0)
        _drop_turn_keep_receipt(store_path, NAME, 1)
        rc, out, _err = run_delete(dry_run=True)
        planned = [ln.split()[-1] for ln in out.splitlines() if "turn records" in ln]
        rc2, out2, _err2 = run_delete()
        removed = [ln for ln in out2.splitlines() if "turn records" in ln]
        check("P05 the dry run counts turns plus receipts with no turn (3)",
              rc == 0 and planned == ["3"], repr(planned))
        check("P06 the delete removes and reports that same count, and nothing "
              "of the home is left",
              rc2 == 0 and removed == ["  turn records: removed 3"]
              and rows(store_path, NAME) == (0, 0),
              f"{removed} rows={rows(store_path, NAME)}")

    # P07: the purge does not initialise or migrate the store it opens.
    with tempfile.TemporaryDirectory() as td:
        old = Path(td) / "turns.sqlite3"
        db = sqlite3.connect(old)
        db.execute("CREATE TABLE turns (being TEXT NOT NULL, conversation_key TEXT "
                   "NOT NULL, turn_id TEXT NOT NULL, request_hash TEXT NOT NULL, "
                   "state TEXT NOT NULL, safe_status TEXT NOT NULL, message_ids TEXT, "
                   "final_text TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)")
        for being in (NAME, OTHER):
            db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (being, "implicit", "t", "h", "completed", "ok", None, None,
                        1.0, 1.0))
        db.commit()
        db.close()
        with mock.patch.object(pl, "TURN_STORE_PATH", old):
            try:
                removed_n = pl._purge_turn_records(NAME)
            except Exception as e:  # noqa: BLE001 — the class is the observation
                removed_n = type(e).__name__
        tables = sorted(r[0] for r in _sql(
            old, "SELECT name FROM sqlite_master WHERE type='table'"))
        left = _sql(old, "SELECT being FROM turns ORDER BY being")
        check("P07 a store from before the receipts table: its own row is "
              "removed, the other name's row (ancient) stays, and no table is "
              "added",
              removed_n == 1 and tables == ["turns"] and left == [(OTHER,)],
              f"removed={removed_n} tables={tables} left={left}")

    # P08: no store on this host — nothing to purge, and none is created.
    with tempfile.TemporaryDirectory() as td:
        missing = Path(td) / "none" / "turns.sqlite3"
        with mock.patch.object(pl, "TURN_STORE_PATH", missing):
            removed_n = pl._purge_turn_records(NAME)
        check("P08 no store: purge is 0 and creates nothing",
              removed_n == 0 and not missing.exists()
              and not missing.parent.exists(), f"removed={removed_n}")


# ── F: failures ──────────────────────────────────────────────────────────────
def section_failures() -> None:
    print("[SECTION F] a failed purge never aborts or falsely fails the removal")
    with home(seed_rows=3) as (beings, store_path):
        def _locked(name):
            raise sqlite3.OperationalError("database is locked")

        with mock.patch.object(pl, "_purge_turn_records", _locked):
            rc, out, err = run_delete()
        check("F01 the purge raised: the delete still completes (rc 0), the home "
              "is gone", rc == 0 and home_gone(beings), f"rc={rc}")
        check("F02 the failure is named by type on stderr, and says the rows "
              "were left",
              "turn records could not be removed (OperationalError)" in err
              and "database is locked" not in err and "left in place" in err,
              err.strip()[-240:])
        check("F03 the summary claims no removal count it did not make",
              not any("turn records: removed" in ln for ln in out.splitlines()),
              out[-240:])
        # The warning says the residue report lists what was left. It does: the
        # home is gone, so its name owns nothing, and the report names its rows.
        residue, unverifiable = rr.turn_record_findings(store_path, {OTHER})
        check("F04 the rows are still there, and the residue report names them "
              "(as the warning says)",
              rows(store_path, NAME) == (3, 3) and unverifiable == []
              and len(residue) == 1 and f"{NAME} ×3" in residue[0],
              f"{residue} {unverifiable}")
        log_path = beings / "_lifecycle.log"
        log = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
        check("F05 the lifecycle log records the removal as done (not failed)",
              f"| delete | {NAME} | ok" in log, log[-200:] or "no log line written")

    # A delete that stops mid-cascade (before the home is removed) purges nothing.
    with home(seed_rows=3, deregister_raises=True) as (beings, store_path):
        rc, _out, _err = run_delete()
        check("F06 a delete that stops mid-cascade leaves the home AND its rows",
              rc == ("raised", "RuntimeError") and (beings / NAME).exists()
              and rows(store_path, NAME) == (3, 3), f"rc={rc}")

    # A refused delete (the being is mid-turn) purges nothing.
    with home(seed_rows=3) as (beings, store_path):
        with turn_lease.turn_lease(NAME, "lounge", blocking=False):
            rc, _out, _err = run_delete()
        check("F07 a refused delete (lease held) leaves the home AND its rows",
              rc == ("exit", 2) and (beings / NAME).exists()
              and rows(store_path, NAME) == (3, 3), f"rc={rc}")

    # A REAL failure half-way through the purge (nothing mocked): the home's
    # receipts are deleted first, then a trigger refuses its turn rows. The
    # purge is ONE transaction, so nothing of it stands.
    with home(seed_rows=3) as (beings, store_path):
        _sql(store_path, "CREATE TRIGGER refuse_turn_delete BEFORE DELETE ON turns "
                         "BEGIN SELECT RAISE(ABORT, 'refused by test trigger'); END")
        rc, out, err = run_delete()
        check("F08 a purge that fails half-way removes NOTHING: the home's rows "
              "and receipts all stand, the failure is named by type only, and "
              "the removal still completes",
              rc == 0 and home_gone(beings) and rows(store_path, NAME) == (3, 3)
              and "turn records could not be removed (IntegrityError)" in err
              and "refused by test trigger" not in err
              and not any("turn records: removed" in ln for ln in out.splitlines()),
              f"rc={rc} rows={rows(store_path, NAME)} err={err.strip()[-200:]}")

    # A store holding receipts but no turns table (an incomplete restore) at
    # delete time: the purge does not write into a store whose shape it does
    # not recognise, and never calls it "removed 0".
    with home(seed_rows=2) as (beings, store_path):
        _sql(store_path, "DROP TABLE turns")
        before = store_path.read_bytes()
        rc, out, err = run_delete()
        residue, unverifiable = rr.turn_record_findings(store_path, {OTHER})
        check("F09 receipts but no turns table: the purge refuses (named by "
              "type), the store is byte-identical, no count is claimed, the "
              "removal still completes — and the residue report says "
              "UNVERIFIABLE, not clean",
              rc == 0 and home_gone(beings) and store_path.read_bytes() == before
              and "turn records could not be removed (TurnStoreUnreadable)" in err
              and not any("turn records: removed" in ln for ln in out.splitlines())
              and residue == [] and len(unverifiable) == 1,
              f"rc={rc} err={err.strip()[-200:]} report={residue} {unverifiable}")


def section_symlink_rmtree() -> None:
    """B2b: rmtree must not follow a home swapped for a symlink after the
    path check. .resolve() would delete the target; the bare path raises."""
    print("[SECTION S] rmtree does not follow a swapped-in symlink")
    with home(seed_rows=0, store_exists=False) as (beings, _store):
        victim = beings.parent / "victim"
        victim.mkdir()
        marker = victim / "keep.txt"
        marker.write_text("keep", encoding="utf-8")

        calls = {"n": 0}

        def swapped(name, being_dir):
            calls["n"] += 1
            if calls["n"] == 1:
                return True
            if being_dir.is_dir() and not being_dir.is_symlink():
                shutil.rmtree(being_dir)
            if not being_dir.exists():
                being_dir.symlink_to(victim, target_is_directory=True)
            return True

        with mock.patch.object(bl, "_validate_scaffold_path", swapped):
            rc, _out, err = run_delete()
        check("S01 a home swapped for a symlink after the path check: the "
              "target survives and the delete dies",
              marker.is_file() and marker.read_text(encoding="utf-8") == "keep"
              and isinstance(rc, tuple) and rc[0] == "exit",
              f"rc={rc} marker={marker.exists()} err={err.strip()[-200:]}")


def main() -> int:
    print("probe_being_delete_turn_rows_units — a home's delete leaves no turn rows (N6)")
    section_dry_run()
    section_delete()
    section_scoped()
    section_failures()
    section_symlink_rmtree()

    leaked = [o for o in _OUTPUT
              if AGENT_ID in o or TURN_SENTINEL in o or TEXT_SENTINEL in o]
    check("LEAK no agent id, turn id or stored text in any delete output",
          not leaked, f"{len(leaked)} leaky outputs")

    failed = [c for c, ok, _ in _results if not ok]
    print(f"\nSummary: {len(_results) - len(failed)}/{len(_results)} PASS"
          + (f" — FAILURES: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
