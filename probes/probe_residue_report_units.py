#!/usr/bin/env python3
"""Units for the authoritative residue tooling (residue_report.py +
sweep_orphan_tools.py) — the pure classifiers, no live Letta.

The standing lesson these tools implement (rejected rehearsal plan,
2026-07-16): per-probe "full cleanup" self-checks let residue through every
time; cleanliness must be proven by ONE name-agnostic command. These units pin
the classifiers' judgment calls:

  - only tool_type=="custom" tools are ever orphan candidates (Letta's own
    letta_*/builtin rows are infrastructure)
  - the standing generic day-runtime signals (go_to/leave_room/end_day) are
    expected even fully detached on an empty substrate
  - ownership is CONSERVATIVE: any registered suffix match reads as owned
    (never swept) — the BUG-44 prefix-sibling trap resolves toward safety
  - a sleeptime worker is expected only in a group MANAGED by a registered
    agent (the BUG-06 structural rule); everything else is orphan
  - lock dotfiles / probe scaffolds for unregistered names are residue; a
    registered being's probes/<name>/ dir is NOT (the §17 .af-export quirk)
  - turn-store rows keyed to a name that owns no scaffold are residue (N6,
    2026-10-09); the count is a strictly read-only look at the store; an
    unreadable store, or no readable owner at all, is UNVERIFIABLE — never clean
  - first-run acceptance (2026-07-16, live): the report found and drove the
    sweep of 1 orphan tool (probe_filesystem) + 4 lifecycle lock dotfiles,
    then read CLEAN.

HERMETIC + SAFE: pure functions + tmp trees only. Registered in
SAFE_OFFLINE_TESTS.

Runner: .venv/bin/python probes/probe_residue_report_units.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import residue_report as rr          # noqa: E402
import sweep_orphan_tools as st      # noqa: E402

_results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    _results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _tool(name, ttype="custom", tid=None):
    return NS(id=tid or f"tool-{name}", name=name, tool_type=ttype)


def _seed_turns(store_path: Path, being: str, n: int) -> None:
    """n finished turns for `being` in a REAL TurnStore (a turn row + its
    receipt each). Synthetic ids; the text must never surface in a finding."""
    from turn_store import TurnStore
    store = TurnStore(store_path)
    for i in range(n):
        tid = f"turn-SYNTHETIC-RESIDUE-{being}-{i}"
        store.claim(being, "implicit", tid, "hash-" + tid)
        store.finish(being, "implicit", tid, state="completed", safe_status="ok",
                     message_ids=[], final_text="SYNTHETIC-TEXT-MUST-NOT-PRINT")


def _section_turn_records() -> None:
    import sqlite3
    import turn_store

    counts_fn = getattr(turn_store, "record_counts", None)
    classify = getattr(rr, "classify_turn_records", None)
    findings = getattr(rr, "turn_record_findings", None)
    check("E0 the read-only count, the classifier and the report step exist",
          callable(counts_fn) and callable(classify) and callable(findings),
          f"record_counts={callable(counts_fn)} classify_turn_records="
          f"{callable(classify)} turn_record_findings={callable(findings)}")
    if not (callable(counts_fn) and callable(classify) and callable(findings)):
        return

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # E1-E7 — turn_store.record_counts: a LOOK, never a touch. Opening a
        # TurnStore creates the file, migrates it and deletes expired rows; a
        # read-only report may do none of that.
        missing = tmp / "none" / "turns.sqlite3"
        check("E1 a missing store reads as {} and is NOT created",
              counts_fn(missing) == {} and not missing.exists()
              and not missing.parent.exists(),
              f"file exists={missing.exists()} folder exists={missing.parent.exists()}")

        store_path = tmp / "state" / "turns.sqlite3"
        _seed_turns(store_path, "lucien-prime", 4)
        _seed_turns(store_path, "disposable-01", 3)
        _seed_turns(store_path, "hearth-probe-wl", 1)
        before = (store_path.read_bytes(), store_path.stat().st_mtime_ns,
                  sorted(p.name for p in store_path.parent.iterdir()))
        got = counts_fn(store_path)
        after = (store_path.read_bytes(), store_path.stat().st_mtime_ns,
                 sorted(p.name for p in store_path.parent.iterdir()))
        check("E2 names and row counts only",
              got == {"lucien-prime": 4, "disposable-01": 3, "hearth-probe-wl": 1},
              f"{got}")
        check("E3 the store is byte- and mtime-identical after the count, and "
              "no side file appeared", before == after,
              f"dir before={before[2]} after={after[2]}")

        # a receipt whose turn row is gone still belongs to its name
        db = sqlite3.connect(store_path)
        db.execute("DELETE FROM turns WHERE being=?", ("hearth-probe-wl",))
        db.commit()
        db.close()
        check("E4 a name left with receipts alone is still counted",
              counts_fn(store_path).get("hearth-probe-wl") == 1,
              f"{counts_fn(store_path)}")

        old = tmp / "old" / "turns.sqlite3"
        old.parent.mkdir()
        db = sqlite3.connect(old)
        db.execute("CREATE TABLE turns (being TEXT NOT NULL, conversation_key TEXT "
                   "NOT NULL, turn_id TEXT NOT NULL, request_hash TEXT NOT NULL, "
                   "state TEXT NOT NULL, safe_status TEXT NOT NULL, message_ids "
                   "TEXT, final_text TEXT, created_at REAL NOT NULL, updated_at "
                   "REAL NOT NULL)")
        db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?)",
                   ("disposable-01", "implicit", "t", "h", "completed", "ok",
                    None, None, 1.0, 1.0))
        db.commit()
        db.close()
        check("E5 a store written before the receipts table existed is counted",
              counts_fn(old) == {"disposable-01": 1}, f"{counts_fn(old)}")

        empty = tmp / "empty" / "turns.sqlite3"
        empty.parent.mkdir()
        sqlite3.connect(empty).close()
        check("E6 a store with no tables yet reads as {}",
              counts_fn(empty) == {}, f"{counts_fn(empty)}")

        junk = tmp / "junk" / "turns.sqlite3"
        junk.parent.mkdir()
        junk.write_bytes(b"this is not a database " * 64)
        raised, text = "nothing", ""
        try:
            counts_fn(junk)
        except turn_store.TurnStoreUnreadable as e:
            raised, text = "TurnStoreUnreadable", str(e)
        except Exception as e:  # noqa: BLE001 — the class is the observation
            raised = type(e).__name__
        check("E7 a store that cannot be read RAISES TurnStoreUnreadable (no "
              "path in its text) — 'could not look' is never 'none'",
              raised == "TurnStoreUnreadable" and str(junk) not in text,
              f"{raised}: {text}")

        # A receipts table with NO turns table is an incomplete restore or a
        # damaged file — not a new, empty store. Its surviving receipts must
        # never read as "no records" (fix round 1, review finding 5).
        partial = tmp / "partial" / "turns.sqlite3"
        partial.parent.mkdir()
        _seed_turns(partial, "disposable-01", 2)
        db = sqlite3.connect(partial)
        db.execute("DROP TABLE turns")
        db.commit()
        db.close()
        partial_before = partial.read_bytes()
        raised, text = "nothing", ""
        try:
            raised = f"returned {counts_fn(partial)!r}"
        except turn_store.TurnStoreUnreadable as e:
            raised, text = "TurnStoreUnreadable", str(e)
        except Exception as e:  # noqa: BLE001 — the class is the observation
            raised = type(e).__name__
        check("E7b receipts with no turns table RAISES TurnStoreUnreadable — "
              "surviving receipts never read as an empty store (no path in its "
              "text; the file is untouched)",
              raised == "TurnStoreUnreadable" and str(partial) not in text
              and partial.read_bytes() == partial_before, f"{raised}: {text}")

        # E8-E9 — the pure classifier.
        owners = {"lucien-prime", "hearth-probe-live", "_shared"}
        counts = {"lucien-prime": 40, "hearth-probe-live": 3,
                  "disposable-01": 12, "hearth-probe-wl": 1}
        check("E8 rows for a name that owns no scaffold are residue; an "
              "owner's rows never are",
              classify(counts, owners)
              == [("disposable-01", 12), ("hearth-probe-wl", 1)],
              f"{classify(counts, owners)}")
        check("E9 no rows, or only owners' rows -> nothing to report",
              classify({}, owners) == [] and classify({"lucien-prime": 9},
                                                      owners) == [],
              "expected []")

        # E10-E14 — the report step over the REAL store seeded above.
        residue, unverifiable = findings(store_path, {"lucien-prime"})
        check("E10 one residue line names each unowned name with its row count",
              len(residue) == 1 and unverifiable == []
              and "disposable-01 ×3" in residue[0]
              and "hearth-probe-wl ×1" in residue[0]
              and "lucien-prime" not in residue[0], f"{residue} {unverifiable}")
        check("E11 the line says how to remove them, and carries names and "
              "counts only (no turn id, no text)",
              "turn_store.purge_being" in residue[0]
              and "delete_being" not in residue[0]   # that one sweeps EVERY name
              and "SYNTHETIC" not in residue[0], f"{residue}")
        check("E12 every name owned -> no finding at all",
              findings(store_path, {"lucien-prime", "disposable-01",
                                    "hearth-probe-wl"}) == ([], []),
              f"{findings(store_path, {'lucien-prime', 'disposable-01', 'hearth-probe-wl'})}")

        # INSTRUMENTS-08, applied here: with NO owner readable (the bring-up
        # shape — a restored store before the beings root is populated) every
        # name would classify as unowned. Unknown is not a finding.
        residue, unverifiable = findings(store_path, set())
        check("E13 no scaffold owner readable + rows present -> UNVERIFIABLE, "
              "never residue (and it names the root it read)",
              residue == [] and len(unverifiable) == 1
              and str(rr.BEINGS_ROOT) in unverifiable[0], f"{residue} {unverifiable}")
        check("E13 a missing store with no owners is genuinely nothing",
              findings(missing, set()) == ([], []), f"{findings(missing, set())}")

        residue, unverifiable = findings(junk, {"lucien-prime"})
        check("E14 an unreadable store -> UNVERIFIABLE (named by type), never "
              "clean",
              residue == [] and len(unverifiable) == 1
              and "TurnStoreUnreadable" in unverifiable[0]
              and str(junk) not in unverifiable[0], f"{residue} {unverifiable}")

        residue, unverifiable = findings(partial, {"lucien-prime"})
        check("E14b receipts with no turns table -> UNVERIFIABLE, never the "
              "clean ([], []) an empty store gives",
              residue == [] and len(unverifiable) == 1
              and "TurnStoreUnreadable" in unverifiable[0],
              f"{residue} {unverifiable}")

        # E15-E17 — the whole report, its verdict and its exit code, with the
        # Letta side stubbed clean and every root in the tmp tree: the turn
        # store is the ONLY thing that differs between the runs.
        _report_end_to_end(tmp, store_path, junk, partial)


def _report_end_to_end(tmp: Path, store_path: Path, junk: Path,
                       partial: Path) -> None:
    import contextlib
    import io
    from unittest import mock

    import probe_lifecycle as pl
    import sweep_orphan_blocks
    import turn_store

    roots = tmp / "report-roots"
    for sub in ("beings", "probes", "snapshots", "af"):
        (roots / sub).mkdir(parents=True)
    (roots / "beings" / "lucien-prime.yaml").write_text("agent_id: ag-being\n")
    (roots / "beings" / "lucien-prime").mkdir()

    class _Client:
        def __init__(self, *a, **k):
            self.agents = NS(list=lambda *a, **k: [NS(id="ag-being",
                                                      name="lucien-prime")])
            # No archives at all: the orphan-archive step (2026-10-22) has
            # nothing to judge and makes no REST call.
            self.archives = NS(list=lambda *a, **k: [])

    real_inventory = rr.manifest_inventory   # its root defaults are bound at def time

    def _run(turn_store_path: Path) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(rr, "BEINGS_ROOT", roots / "beings"), \
                mock.patch.object(rr, "PROBES_ROOT", roots / "probes"), \
                mock.patch.object(rr, "SNAPSHOTS_ROOT", roots / "snapshots"), \
                mock.patch.object(rr, "AF_BACKUPS_ROOT", roots / "af"), \
                mock.patch.object(rr, "manifest_inventory",
                                  lambda: real_inventory(
                                      beings_root=roots / "beings",
                                      probes_root=roots / "probes")), \
                mock.patch.object(rr, "Letta", _Client), \
                mock.patch.object(rr, "_all_groups", lambda base, pw: []), \
                mock.patch.object(sweep_orphan_blocks, "load_env", lambda: {
                    "LETTA_BASE_URL": "http://hermetic",
                    "LETTA_SERVER_PASSWORD": "pw"}), \
                mock.patch.object(sweep_orphan_blocks, "orphan_blocks",
                                  lambda client: []), \
                mock.patch.object(st, "_bounded_list", lambda fn, label: fn()), \
                mock.patch.object(st, "orphan_tool_report", lambda client: {
                    "orphans": [], "owned_detached": []}), \
                mock.patch.object(pl, "BEINGS_ROOT", roots / "beings"), \
                mock.patch.object(pl, "ORCHESTRA_ROOT", roots / "orchestra"), \
                mock.patch.object(pl, "TURN_STORE_PATH", turn_store_path), \
                contextlib.redirect_stdout(out):
            rc = rr.main()
        return rc, out.getvalue()

    rc, out = _run(store_path)
    line = next((ln for ln in out.splitlines() if "TURN-STORE ROWS" in ln), "")
    check("E15 the report reads RESIDUE (exit 1) for unowned turn rows, naming "
          "them and never the registered being",
          rc == 1 and "VERDICT: RESIDUE" in out and "disposable-01 ×3" in line
          and "hearth-probe-wl ×1" in line and "lucien-prime" not in line,
          f"rc={rc} line={line!r}")

    # Removing exactly what the line names, the way the line says to, brings
    # the report back to CLEAN — and leaves the registered being's rows alone.
    removed = (turn_store.purge_being(store_path, "disposable-01"),
               turn_store.purge_being(store_path, "hearth-probe-wl"))
    check("E16a the removal the line names takes exactly those rows (3 and the "
          "one receipt left alone) and no one else's",
          removed == (3, 1)
          and turn_store.record_counts(store_path) == {"lucien-prime": 4},
          f"removed={removed} left={turn_store.record_counts(store_path)}")
    rc, out = _run(store_path)
    check("E16 with those rows removed the report reads CLEAN (exit 0), and "
          "the verdict names turn-store rows among what it checked",
          rc == 0 and "VERDICT: CLEAN" in out and "turn-store rows" in out
          and "TURN-STORE ROWS" not in out, f"rc={rc} tail={out[-200:]!r}")

    # The restore-point classification is exact, not a substring: a stray file
    # whose name merely CONTAINS the registered name is still stray.
    (roots / "af" / "lucien-prime-restorepoint-20261011T000000-ab12cd34.af").write_text("{}")
    (roots / "af" / "xlucien-prime-restorepoint-20261011T000000-ab12cd34.af").write_text("{}")
    rc, out = _run(store_path)
    af_line = next((ln for ln in out.splitlines() if "naming no registered" in ln), "")
    check("E16b a restore point that merely contains the registered name is "
          "listed as naming no registered entity; the being's own is not",
          "xlucien-prime-restorepoint" in af_line
          and "lucien-prime-restorepoint-2026" not in af_line.replace("xlucien", ""),
          f"line={af_line!r}")
    for f in (roots / "af").glob("*.af"):
        f.unlink()

    rc, out = _run(junk)
    check("E17 an unreadable turn store makes the whole report UNVERIFIABLE "
          "(exit 2) — never clean",
          rc == 2 and "VERDICT: UNVERIFIABLE" in out
          and "turn store could not be read" in out, f"rc={rc} tail={out[-200:]!r}")

    rc, out = _run(partial)
    check("E17b a turn store holding receipts but no turns table makes the "
          "report UNVERIFIABLE (exit 2) — never CLEAN",
          rc == 2 and "VERDICT: UNVERIFIABLE" in out
          and "turn store could not be read" in out
          and "VERDICT: CLEAN" not in out, f"rc={rc} tail={out[-200:]!r}")

    # A surviving registry is not evidence that the OTHER ownership root was
    # readable. Exercise the actual report, not a hand-built owner union.
    (roots / "probes" / "hearth-probe-unit.yaml").write_text("agent_id: ag-probe\n")
    for missing_root in ("beings", "probes"):
        root = roots / missing_root
        parked = roots / (missing_root + "-parked")
        root.rename(parked)
        try:
            inv = real_inventory(beings_root=roots / "beings",
                                 probes_root=roots / "probes")
            check(f"E18 {missing_root} missing is tracked separately from names",
                  inv.get("roots_readable", {}).get(missing_root) is False,
                  repr(inv))
            rc, out = _run(store_path)
            check(f"E19 {missing_root} missing with the other registry present: "
                  "UNVERIFIABLE, no turn-row deletion recommendation",
                  rc == 2 and "VERDICT: UNVERIFIABLE" in out
                  and "TURN-STORE ROWS" not in out
                  and "ownership root" in out, f"rc={rc} tail={out[-600:]!r}")
        finally:
            parked.rename(root)


def main() -> int:
    # ── A. classify_tools ────────────────────────────────────────────────
    suffixes = {"_lucien_prime", "_prefix_x"}
    rows = [
        _tool("probe_filesystem"),                       # orphan (the real one)
        _tool("journal_write_lucien_prime"),             # owned (registered)
        _tool("go_to"),                                  # standing signal
        _tool("send_message", ttype="letta_core"),       # letta core — ignored
        _tool("web_search", ttype="letta_builtin"),      # builtin — ignored
        _tool("chamber_read_deadprobe"),                 # orphan (no owner)
        _tool("attached_custom"),                        # attached — ignored
    ]
    out = st.classify_tools(rows, attached_ids={"tool-attached_custom"},
                            suffixes=suffixes)
    names = lambda k: sorted(getattr(t, "name") for t in out[k])  # noqa: E731
    check("A1 orphans = custom + detached + unowned + non-standing",
          names("orphans") == ["chamber_read_deadprobe", "probe_filesystem"],
          f"{names('orphans')}")
    check("A2 a registered entity's detached tool is OWNED, never an orphan",
          names("owned_detached") == ["journal_write_lucien_prime"],
          f"{names('owned_detached')}")
    check("A3 standing generic signals are expected even detached",
          names("standing_detached") == ["go_to"],
          f"{names('standing_detached')}")
    check("A4 letta_* / builtin rows are never candidates",
          all(getattr(t, "tool_type") == "custom"
              for k in ("orphans", "owned_detached", "standing_detached")
              for t in out[k]), "")

    # A5 — BUG-44 prefix-sibling trap resolves CONSERVATIVELY: with only
    # being "x" registered, prefix-x's leftover tool suffix-matches "_x" and
    # reads OWNED (not swept) — over-matching toward ownership is the safe
    # direction for a deleter.
    out5 = st.classify_tools([_tool("journal_write_prefix_x")],
                             attached_ids=set(), suffixes={"_x"})
    check("A5 prefix-sibling suffix match reads OWNED (never swept)",
          [getattr(t, "name") for t in out5["owned_detached"]]
          == ["journal_write_prefix_x"] and not out5["orphans"], "")

    # ── B. classify_agents ───────────────────────────────────────────────
    agents = [
        {"id": "ag-being", "name": "lucien-prime"},
        {"id": "ag-worker", "name": "sleeptime-worker"},
        {"id": "ag-stray", "name": "old-test-agent"},
    ]
    groups = [
        {"id": "g1", "manager_type": "sleeptime",
         "manager_agent_id": "ag-being", "agent_ids": ["ag-being", "ag-worker"]},
        {"id": "g2", "manager_type": "sleeptime",
         "manager_agent_id": "ag-foreign", "agent_ids": ["ag-foreign", "ag-x"]},
    ]
    ag = rr.classify_agents(agents, groups, registered_ids={"ag-being"})
    check("B1 registered agent + its structural worker are expected",
          "lucien-prime" not in ag["orphan_agents"]
          and ag["worker_agents"] == ["sleeptime-worker"],
          f"{ag}")
    check("B2 an unregistered agent is an orphan",
          ag["orphan_agents"] == ["old-test-agent"], f"{ag['orphan_agents']}")
    check("B3 a group with an unregistered manager is an orphan group",
          ag["orphan_groups"] == 1, f"{ag['orphan_groups']}")

    # ── B4-B6. INSTRUMENTS-08: an empty registry is UNKNOWN, not "nothing owns
    # these agents". With no manifest readable, every live agent classifies as
    # an orphan and the report would print a residue verdict at the beings.
    check("B4 empty registry + live agents -> UNVERIFIABLE line, not residue",
          bool(rr.registry_unprovable(set(), 3)),
          str(rr.registry_unprovable(set(), 3)))
    check("B4 the line says what could not be proven (registry / agent count)",
          "registry" in (rr.registry_unprovable(set(), 3) or "")
          and "3" in (rr.registry_unprovable(set(), 3) or ""),
          str(rr.registry_unprovable(set(), 3)))
    check("B5 a populated registry is verifiable — orphans stay residue",
          rr.registry_unprovable({"ag-being"}, 3) is None)
    check("B6 an empty registry with ZERO live agents is genuinely clean",
          rr.registry_unprovable(set(), 0) is None)

    # B7. The line points at the vault root the tool actually reads, so it
    # cannot go stale if that root moves (the same name-the-constant rule this
    # wave opened with).
    _saved_root = rr.BEINGS_ROOT
    try:
        rr.BEINGS_ROOT = Path("/srv/elsewhere/beings")
        _line = rr.registry_unprovable(set(), 1) or ""
        check("B7 the unverifiable line names BEINGS_ROOT, not a baked-in path",
              "/srv/elsewhere/beings" in _line, _line)
    finally:
        rr.BEINGS_ROOT = _saved_root

    # B8-B10. Suppressing the residue verdict must not also swallow the names.
    # The exact case this tool exists for — a probe agent left live after a
    # failed teardown, its manifest already deleted — lands in the unprovable
    # branch, so the report must still say WHICH agent to look at.
    notes = rr.unprovable_agent_notes(
        {"orphan_agents": ["hearth-probe-wl", "disposable-01"],
         "orphan_groups": 2, "worker_agents": []})
    check("B8 the unprovable branch still names the would-be orphan agents",
          any("hearth-probe-wl" in n and "disposable-01" in n for n in notes),
          f"{notes}")
    check("B9 the note says plainly that this is not a residue finding",
          any("residue" in n.lower() for n in notes), f"{notes}")
    check("B10 groups with an unregistered manager are counted too",
          any("2" in n and "manager" in n for n in notes), f"{notes}")
    check("B10 nothing to name -> no notes at all (no empty headings)",
          rr.unprovable_agent_notes(
              {"orphan_agents": [], "orphan_groups": 0,
               "worker_agents": ["w"]}) == [], "expected []")

    # ── C. filesystem classifiers (tmp trees) ────────────────────────────
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        beings = root / "beings"
        probes = root / "probes"
        beings.mkdir()
        probes.mkdir()
        # registered manifests
        (beings / "lucien-prime.yaml").write_text("agent_id: ag-being\n")
        (probes / "hearth-probe-live.yaml").write_text("agent_id: ag-p\n")
        # lock dotfiles: registered (kept) vs residue (flagged)
        for n in (".lucien-prime.yaml.lock", ".lucien-prime.lock",
                  ".hearth-probe-wl.lock", ".wbapi.lock"):
            (beings / n).touch()
        (beings / ".hidden-not-a-lock").touch()
        locks = rr.classify_lock_dotfiles(
            beings, registered={"lucien-prime", "hearth-probe-live"})
        check("C1 lock dotfiles for unregistered names are residue; "
              "registered + non-lock dotfiles are not",
              locks == [".hearth-probe-wl.lock", ".wbapi.lock"], f"{locks}")

        # probe scaffolds: manifested probe dir OK, being's .af-export dir OK,
        # orphan dir flagged; flat files ignored.
        (probes / "hearth-probe-live").mkdir()
        (probes / "lucien-prime").mkdir()      # §17 quirk: being .af exports
        (probes / "dead-scaffold").mkdir()
        (probes / "RESULTS.md").write_text("history\n")
        sc = rr.classify_probe_scaffolds(
            probes, registered_probes={"hearth-probe-live"},
            registered_beings={"lucien-prime"})
        check("C2 probe dirs with no manifest are residue; manifested probe "
              "+ being .af-export dirs are not",
              sc == ["dead-scaffold"], f"{sc}")

        # manifest inventory incl. the unreadable case
        (beings / "broken.yaml").write_text(": not yaml: [\n")
        inv = rr.manifest_inventory(beings_root=beings, probes_root=probes)
        check("C3 manifest inventory maps name -> agent_id and surfaces "
              "unreadable manifests",
              inv["beings"].get("lucien-prime") == "ag-being"
              and inv["probes"].get("hearth-probe-live") == "ag-p"
              and inv["unreadable"] == ["broken"], f"{inv}")

        # registered names/suffixes derivation (sweeper side)
        names = st.registered_names(beings_root=beings, probes_root=probes)
        sfx = st.registered_suffixes({"lucien-prime"})
        check("C4 registered names come from manifests only; suffixes use "
              "the sanitized ident",
              "lucien-prime" in names and "dead-scaffold" not in names
              and sfx == {"_lucien_prime"}, f"names={sorted(names)} sfx={sfx}")

        # INFO listing: unregistered snapshot trees
        snaps = root / "snapshots"
        snaps.mkdir()
        (snaps / "lucien-prime").mkdir()
        (snaps / "former-resident").mkdir()
        lst = rr.unregistered_names_in(snaps, registered={"lucien-prime"})
        check("C5 unregistered snapshot trees are listed (INFO, not residue)",
              lst == ["former-resident"], f"{lst}")

        warm = root / "warm"
        alias = warm / "qwen"
        alias.mkdir(parents=True)
        live_key = rr.warm_state.being_key_for("ag-being")
        (alias / f"{live_key}.json").write_text("{}", encoding="utf-8")
        (alias / "deadbeefdeadbeef.json").write_text("{}", encoding="utf-8")
        (alias / "deadbeefdeadbeef.bin").write_text("x", encoding="utf-8")
        check("C6 a living home's warm file is not counted; files for no "
              "stored agent id are",
              rr.warm_files_unowned(["ag-being"], warm) == 2
              and rr.warm_files_unowned(["ag-being", "other"], warm) == 2
              and rr.warm_files_unowned([], warm) == 3,
              f"owned={rr.warm_files_unowned(['ag-being'], warm)}")
        import os
        if os.geteuid() != 0:
            sealed = root / "sealed-warm"
            (sealed / "glm").mkdir(parents=True)
            sealed.chmod(0)
            try:
                unread = rr.warm_files_unowned(["ag-being"], sealed)
            finally:
                sealed.chmod(0o700)
            check("C6b an unreadable warm folder is not reported as zero",
                  unread is None, repr(unread))

    # ── D. the standing-tool set derives from the registrar itself ───────
    # ... plus the web capability's one global page reader (register_web_tools),
    # which is attached to nobody while every being has the capability off.
    check("D1 standing tools derive from register_runtime_tools.SIGNAL_FUNCS "
          "and register_web_tools.TOOL_NAME",
          st.STANDING_TOOL_NAMES == frozenset({"go_to", "leave_room", "end_day",
                                               "read_webpage"}),
          f"{sorted(st.STANDING_TOOL_NAMES)}")

    # ── E. turn-store rows for names that own no scaffold (N6, 2026-10-09) ─
    # The turn store keeps a being's durable turn IDs and dispatch receipts
    # under its NAME. A deleted home used to leave them behind (and a test run
    # without a private store can plant them), and nothing in this report saw
    # the file. Three pieces: a strictly read-only count (turn_store), a pure
    # classifier, and the report step that words the finding.
    _section_turn_records()

    passed = sum(1 for _, ok, _ in _results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(_results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
