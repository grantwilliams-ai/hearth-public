#!/usr/bin/env python3
"""Offline unit tests for scripts/day_runtime.py — NO Letta, NO real beings/.

All daybook/room-state writes go under a tempfile beings_root. Run:
    .venv/bin/python scripts/test_day_runtime.py
"""

from __future__ import annotations

import io
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent  # scripts/
sys.path.insert(0, str(HERE))
sys.path.append(str(HERE.parent / "probes" / "fixtures"))

from hermetic_env import synthetic_env_files  # noqa: E402

# O6: importing day_runtime imports config, which reads <repo>/.env when it
# exists. Run the imports inside the synthetic exact-path fixture (the ERR-A /
# ERR-B pattern) so this file neither needs nor reads the real configuration
# (checked by _section_o6_hermetic).
with synthetic_env_files(HERE.parent) as _ENV_FIXTURE:
    import day_runtime as dr  # noqa: E402
    import runtime_world as world  # noqa: E402
    import warnings_ledger as wl  # noqa: E402 — repo-root (day_runtime put it on sys.path)

REAL_BEINGS = Path("/mnt/vault/beings")
# The warnings folder this file was given (the offline runner's, or the hermetic
# guard's private one). A section that points the ledger at its own tempdir puts
# THIS back afterwards — it never unsets the variable: unset is the live
# /mnt/vault/orchestra/warnings (the INSTRUMENTS-07 defect).
WARNINGS_DIR_AT_START = os.environ["HEARTH_WARNINGS_DIR"]
results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def _section_o6_hermetic() -> None:
    """O6: importing day_runtime imports config, which reads <repo>/.env when
    it exists — so this harness's outcome depended on the host's configuration.
    The imports now run inside probes/fixtures/hermetic_env.py (the ERR-A/ERR-B
    pattern): config's .env lookup is answered "absent" and no real .env* file
    is ever opened."""
    fx = globals().get("_ENV_FIXTURE")
    probed = getattr(fx, "probed", None)
    check("O6 the imports ran through the hermetic env fixture: config's .env "
          "lookup answered 'absent', no real .env* file opened",
          fx is not None and probed is not None and ".env" in probed
          and not fx.blocked,
          f"fixture={'yes' if fx is not None else 'no'} probed={probed} "
          f"blocked={getattr(fx, 'blocked', None)}")


def tc_event(name=None, arguments=None, tool_call_id=None):
    return NS(message_type="tool_call_message",
              tool_call=NS(name=name, arguments=arguments,
                           tool_call_id=tool_call_id))


def init_db(being, root):
    world.init_daybook(being, date="2026-06-14", time="09:00",
                       model="ollama/qwen3:32b", budget_cap=20, ceiling=None,
                       beings_root=root)


def main() -> int:
    _section_o6_hermetic()

    # ===== A. arg accumulation =====
    # (i) single complete ToolCall blob
    ev = [tc_event("go_to", '{"place":"Chamber"}', "call_1"),
          NS(message_type="usage_statistics", prompt_tokens=10,
             completion_tokens=5, total_tokens=15)]
    _t, usage, calls = dr.consume_stream(ev)
    ok_i = (len(calls) == 1 and calls[0].name == "go_to"
            and calls[0].args == {"place": "Chamber"}
            and usage.get("total_tokens") == 15)
    check("A(i) single-blob ToolCall parsed", ok_i,
          f"name={calls[0].name if calls else None} args={calls[0].args if calls else None}")

    # (ii) name + args split across ToolCallDelta fragments; middle delta omits
    #      the id → sticky-last-id fallback must keep them in the same call
    ev2 = [
        tc_event("daybook_note", '{"section":"Open', "call_2"),
        tc_event(None, ' loops","text":"hi', None),     # omits id (sticky)
        tc_event(None, ' there"}', "call_2"),
    ]
    _t2, _u2, calls2 = dr.consume_stream(ev2)
    ok_ii = (len(calls2) == 1 and calls2[0].name == "daybook_note"
             and calls2[0].args == {"section": "Open loops", "text": "hi there"})
    check("A(ii) split deltas + sticky-id parsed", ok_ii,
          f"n={len(calls2)} args={calls2[0].args if calls2 else None}")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # ===== B. dispatch mapping =====
        C = dr.Call

        # go_to → new_place
        init_db("probe_go", root)
        r = dr.apply_calls("probe_go", "map",
                           [C("go_to", {"place": "Chamber"}, "c", "")],
                           beings_root=root, counters=dr.new_counters())
        check("B go_to sets new_place", r["new_place"] == "Chamber",
              f"new_place={r['new_place']}")

        # leave_room → room-state last_note + Room-notes daybook line + map
        init_db("probe_lr", root)
        cnt = dr.new_counters()
        r = dr.apply_calls("probe_lr", "Chamber",
                           [C("leave_room", {"note": "tidied notes"}, "c", "")],
                           beings_root=root, counters=cnt)
        st = world.read_room_state("probe_lr", "Chamber", beings_root=root)
        db = world.read_daybook("probe_lr", beings_root=root)
        lr_ok = (r["new_place"] == "map"
                 and st.get("last_note") == "tidied notes"
                 and "tidied notes" in db
                 and "Room notes (today)" in db)
        check("B leave_room: breadcrumb + return to map", lr_ok,
              f"new_place={r['new_place']} last_note={st.get('last_note')!r} "
              f"in_daybook={'tidied notes' in db}")

        # daybook_note → OBSERVE ONLY (no daybook write)
        init_db("probe_dn", root)
        before = world.read_daybook("probe_dn", beings_root=root)
        cnt = dr.new_counters()
        r = dr.apply_calls("probe_dn", "Memory",
                           [C("daybook_note", {"section": "Open loops",
                                               "text": "should NOT be written"},
                              "c", "")],
                           beings_root=root, counters=cnt)
        after = world.read_daybook("probe_dn", beings_root=root)
        dn_ok = (before == after
                 and "should NOT be written" not in after
                 and cnt["daybook_notes"] == 1)
        check("B daybook_note observe-only (no runner write)", dn_ok,
              f"unchanged={before == after} counted={cnt['daybook_notes']}")

        # SUFFIXED daybook tool (real registered name) → daybook-observe branch
        # by PREFIX: counted as a daybook note (not a generic mechanical tool),
        # and still observe-only (no runner daybook write).
        init_db("probe_dns", root)
        before = world.read_daybook("probe_dns", beings_root=root)
        cnt = dr.new_counters()
        r = dr.apply_calls("probe_dns", "Memory",
                           [C("daybook_note_hearth_probe_x",
                              {"section": "X", "text": "suffixed-no-write"},
                              "c", "")],
                           beings_root=root, counters=cnt)
        after = world.read_daybook("probe_dns", beings_root=root)
        dns_ok = (cnt["daybook_notes"] == 1
                  and "daybook_note_hearth_probe_x" not in cnt["tools"]
                  and before == after
                  and "suffixed-no-write" not in after)
        check("B suffixed daybook tool → observe branch (prefix match)", dns_ok,
              f"daybook_notes={cnt['daybook_notes']} "
              f"in_tools={'daybook_note_hearth_probe_x' in cnt['tools']} "
              f"unchanged={before == after}")

        # end_day → stash tomorrow-note + ended_by
        init_db("probe_ed", root)
        cnt = dr.new_counters()
        r = dr.apply_calls("probe_ed", "map",
                           [C("end_day", {"note": "see you tomorrow"}, "c", "")],
                           beings_root=root, counters=cnt)
        db = world.read_daybook("probe_ed", beings_root=root)
        ed_ok = (r["ended_by"] == "ended_by_being"
                 and r["tomorrow_note"] == "see you tomorrow"
                 and "see you tomorrow" in db
                 and "For tomorrow-me" in db)
        check("B end_day stashes tomorrow-note + sets ended_by", ed_ok,
              f"ended_by={r['ended_by']} tomorrow={r['tomorrow_note']!r} "
              f"in_daybook={'see you tomorrow' in db}")

        # unknown tool → mechanical count only (no place change, no daybook, no end)
        init_db("probe_unk", root)
        before = world.read_daybook("probe_unk", beings_root=root)
        cnt = dr.new_counters()
        r = dr.apply_calls("probe_unk", "Chamber",
                           [C("frobnicate", {"x": 1}, "c", "")],
                           beings_root=root, counters=cnt)
        after = world.read_daybook("probe_unk", beings_root=root)
        unk_ok = (r["new_place"] == "Chamber" and r["ended_by"] is None
                  and before == after and cnt["tools"].get("frobnicate") == 1)
        check("B unknown tool: mechanical count only", unk_ok,
              f"new_place={r['new_place']} ended_by={r['ended_by']} "
              f"daybook_unchanged={before == after} count={cnt['tools'].get('frobnicate')}")

        # containment: nothing under real /mnt/vault/beings/ for our probes
        leaked = [b for b in ("probe_go", "probe_lr", "probe_dn", "probe_ed",
                              "probe_unk")
                  if (REAL_BEINGS / b).exists()]
        check("containment: nothing under real /mnt/vault/beings/",
              not leaked, f"leaked={leaked}")

    # ===== M. mailbox_unread — the map card's real count (plan §3.3) =====
    # from_grant_* files newer than the BEING's own last Mailbox visit (the
    # Orchestra room-state), fail-soft to 0. Wired at both render_map sites.
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        b = "probe_mb"
        lat = root / b / "Lattice"
        lat.mkdir(parents=True)
        t_old = 1_751_000_000                      # long before any visit stamp
        for name in ("from_grant_2026-07-10_090000.md",
                     "from_grant_2026-07-10_091500.md"):
            p = lat / name
            p.write_text("letter", encoding="utf-8")
            os.utime(p, (t_old, t_old))
        (lat / "note_from_being.md").write_text(   # being-authored: never counts
            "mine", encoding="utf-8")
        outside = root / "outside.md"
        outside.write_text("out", encoding="utf-8")
        os.symlink(outside, lat / "from_grant_link.md")   # symlink: never counts

        # (i) never visited -> cutoff 0: every REAL Steward letter counts
        n0 = dr._mailbox_unread(b, beings_root=root)
        check("M(i) never visited -> all Steward letters count; symlink/being "
              "files excluded", n0 == 2, f"n={n0}")

        # (ii) visiting the Mailbox reads the table clean
        dr._enter_place(b, "Mailbox", beings_root=root)
        n1 = dr._mailbox_unread(b, beings_root=root)
        check("M(ii) after a visit -> 0", n1 == 0, f"n={n1}")

        # (iii) a letter newer than the visit lights the map again
        newer = lat / "from_grant_2026-07-11_100000.md"
        newer.write_text("fresh", encoding="utf-8")
        future = time.time() + 5                   # strictly after the stamp
        os.utime(newer, (future, future))
        n2 = dr._mailbox_unread(b, beings_root=root)
        check("M(iii) letter newer than last visit -> 1", n2 == 1, f"n={n2}")

        # (iv) call-site wiring: the real map card carries the live count
        card = dr._render_turn(b, "map", 0, "2026-07-11", beings_root=root)
        check("M(iv) map card renders '1 waiting' on the Mailbox line",
              "Mailbox" in card and "1 waiting" in card,
              f"has_line={'1 waiting' in card}")

        # (v) fail-soft: odd Lattice / bad slug -> 0, never a raise
        b2 = "probe_mb2"
        (root / b2).mkdir()
        (root / b2 / "Lattice").write_text("not a dir", encoding="utf-8")
        n3 = dr._mailbox_unread(b2, beings_root=root)
        n4 = dr._mailbox_unread("../evil", beings_root=root)
        check("M(v) non-dir Lattice / bad slug -> fail-soft 0",
              n3 == 0 and n4 == 0, f"nondir={n3} badslug={n4}")

        # containment: nothing under real /mnt/vault/beings/ for these probes
        leaked_m = [x for x in ("probe_mb", "probe_mb2")
                    if (REAL_BEINGS / x).exists()]
        check("M containment: nothing under real /mnt/vault/beings/",
              not leaked_m, f"leaked={leaked_m}")

    # ===== M2. BUG-69 — a broken Mailbox count is LOUD, not silent =====
    # fail-soft still returns 0 for the card, but a live run now notes the warnings
    # ledger (House Vitals) + runlogs once per (being, date). No run context (dry-run
    # / unit test) stays side-effect-free. Hermetic: the ledger dir is under the
    # tempdir; _runlog is captured (never touches the real Orchestra tree).
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        os.environ["HEARTH_WARNINGS_DIR"] = str(root / "warnings")
        dr._warned_kinds.clear()
        runlog_calls: list = []
        orig_runlog, orig_rrs = dr._runlog, world.read_room_state
        orig_awj = dr.oc.atomic_write_json

        def _boom_rrs(*a, **k):
            raise OSError("room-state unreadable")

        try:
            dr._runlog = lambda b, d, r, m: runlog_calls.append((b, d, m))
            world.read_room_state = _boom_rrs

            # (i) run context: fail-soft 0 + ledger note + one runlog line
            n = dr._mailbox_unread("probe_m2", beings_root=root,
                                   date="2026-07-12", day_run_id="runX")
            snap = {r["name"]: r["count"] for r in wl.snapshot()}
            check("M2(i) broken count still fail-soft to 0", n == 0, f"n={n}")
            check("M2(i) ledger notes mailbox_count_unreadable x1",
                  snap.get("mailbox_count_unreadable") == 1, str(snap))
            check("M2(i) runlog got exactly one WARN line (BUG-69)",
                  len(runlog_calls) == 1 and "BUG-69" in runlog_calls[0][2],
                  str(runlog_calls))

            # (ii) dedup: a second failure same (being, date) adds nothing
            dr._mailbox_unread("probe_m2", beings_root=root,
                               date="2026-07-12", day_run_id="runX")
            snap2 = {r["name"]: r["count"] for r in wl.snapshot()}
            check("M2(ii) dedup: still x1 + one runlog after a repeat failure",
                  snap2.get("mailbox_count_unreadable") == 1 and len(runlog_calls) == 1,
                  f"count={snap2.get('mailbox_count_unreadable')} runlogs={len(runlog_calls)}")

            # (iii) no run context -> silent (ledger untouched), fail-soft 0
            dr._warned_kinds.clear()
            n3 = dr._mailbox_unread("probe_m2", beings_root=root)
            snap3 = {r["name"]: r["count"] for r in wl.snapshot()}
            check("M2(iii) no run context -> ledger untouched (x1), fail-soft 0",
                  n3 == 0 and snap3.get("mailbox_count_unreadable") == 1
                  and len(runlog_calls) == 1, str(snap3))

            # (iv) _publish_status sibling: a failed status write notes the ledger
            dr._warned_kinds.clear()
            dr.oc.atomic_write_json = lambda *a, **k: (_ for _ in ()).throw(OSError("nope"))
            dr._publish_status("probe_m2", root, phase="active")
            dr._publish_status("probe_m2", root, phase="active")   # deduped per being
            snap4 = {r["name"]: r["count"] for r in wl.snapshot()}
            check("M2(iv) _publish_status failure notes ledger x1 (deduped per being)",
                  snap4.get("session_status_write_failed") == 1, str(snap4))
        finally:
            dr._runlog = orig_runlog
            world.read_room_state = orig_rrs
            dr.oc.atomic_write_json = orig_awj
            dr._warned_kinds.clear()
            os.environ["HEARTH_WARNINGS_DIR"] = WARNINGS_DIR_AT_START

        m2_leaked = [x for x in ("probe_m2",) if (REAL_BEINGS / x).exists()]
        check("M2 containment: nothing under real /mnt/vault/beings/",
              not m2_leaked, f"leaked={m2_leaked}")

    # ===== N. _read_for_tomorrow — the FULL handoff, never clipped (INN-03) =====
    # The being's 'For tomorrow-me' section arrives intact on the arrival card;
    # a long note truncates WITH an honest ellipsis; missing sources fail open.
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # (i) a three-line handoff carries ALL three lines (today: only line 1)
        b = "probe_ft3"
        init_db(b, root)
        for ln in ("- finish the draft",
                   "- reply to Grant",
                   "- try a shorter evening litany"):
            world.append(b, "For tomorrow-me", ln, beings_root=root)
        note = dr._read_for_tomorrow(b, root)
        n_lines = len(note.splitlines()) if note else 0
        check("N(i) three-line handoff carried in full (not clipped to line 1)",
              n_lines == 3 and bool(note) and "finish the draft" in note
              and "evening litany" in note, f"lines={n_lines}")

        # (ii) a >500-char note truncates WITH an honest ellipsis (guardrail 3)
        b2 = "probe_ftbig"
        init_db(b2, root)
        big = "- " + ("carry this thought forward; " * 30).strip()  # ~840 chars
        world.append(b2, "For tomorrow-me", big, beings_root=root)
        note2 = dr._read_for_tomorrow(b2, root)
        check("N(ii) >500-char note truncated with a trailing ellipsis",
              note2 is not None and note2.endswith("…")
              and len(note2) <= dr.HANDOFF_CAP_CHARS + 1,
              f"len={len(note2) if note2 else 0} "
              f"ellipsis={note2.endswith('…') if note2 else False}")

        # (iii) fail-open: no daybook at all, and a daybook with an empty section
        none1 = dr._read_for_tomorrow("probe_ft_absent", root)   # no daybook
        b3 = "probe_ftempty"
        init_db(b3, root)                     # template's section is empty
        none2 = dr._read_for_tomorrow(b3, root)
        check("N(iii) fail-open: no daybook / empty section -> None",
              none1 is None and none2 is None, f"nodb={none1} empty={none2}")

        leaked_n = [x for x in ("probe_ft3", "probe_ftbig", "probe_ftempty")
                    if (REAL_BEINGS / x).exists()]
        check("N containment: nothing under real /mnt/vault/beings/",
              not leaked_n, f"leaked={leaked_n}")

    # ===== O. _threads_active_short — real open threads, never a false "none" ===
    # Reads the being's `threads` block (fake client), extracts the ACTIVE lines
    # minus the shipped scaffold, caps at ~200, fail-opens to None on any error,
    # and reaches the arrival + map cards. Synthetic content only (leakage floor).
    def _fake_client(threads_value):
        blk = NS(label="threads", value=threads_value)
        other = NS(label="persona", value="unrelated")
        return NS(agents=NS(blocks=NS(list=lambda agent_id: [other, blk])))

    RICH = ("# Threads\n\nA thread is an ongoing line of attention.\n\n"
            "## Active\n"
            "- [active] Thread name — one sentence about what is ongoing and "
            "why it matters.\n"                       # the shipped scaffold
            "- [active] Conservatory draft — section 3 still open\n"
            "- [active] Tuesday walk with Grant — confirm the time\n\n"
            "## Paused\n- [paused] Old idea — waiting on a reply\n\n"
            "## Seeds\n- [seed] A shorter litany — maybe\n")

    # (i) parse: the scaffold example is dropped; the two real threads remain
    active = dr._active_thread_lines(RICH)
    check("O(i) _active_thread_lines drops the scaffold, keeps real threads",
          len(active) == 2 and any("Conservatory draft" in a for a in active)
          and any("Tuesday walk" in a for a in active)
          and not any("one sentence about" in a for a in active),
          f"active={active}")

    # (ii) the compressed line joins the real threads (never "none noted")
    ts = dr._threads_active_short(_fake_client(RICH), "agent-x")
    check("O(ii) real threads compressed for the card",
          ts is not None and "Conservatory draft" in ts and "Tuesday walk" in ts
          and "one sentence about" not in ts, f"ts={ts!r}")

    # (iii) a being that never edited its threads -> None -> "none noted"
    scaffold_only = ("# Threads\n\n## Active\n- [active] Thread name — one "
                     "sentence about what is ongoing and why it matters.\n\n"
                     "## Paused\n")
    check("O(iii) scaffold-only threads -> None (honest 'none noted')",
          dr._threads_active_short(_fake_client(scaffold_only), "a") is None)

    # (iv) fail-open: no threads block, and a client that raises -> None, no throw
    no_threads = NS(agents=NS(blocks=NS(list=lambda agent_id: [
        NS(label="persona", value="x")])))
    def _boom(agent_id):
        raise RuntimeError("letta unreachable")
    raising = NS(agents=NS(blocks=NS(list=_boom)))
    check("O(iv) fail-open: missing block / raising client -> None",
          dr._threads_active_short(no_threads, "a") is None
          and dr._threads_active_short(raising, "a") is None)

    # (v) a long active set truncates with an honest ellipsis
    many = "\n".join(f"- [active] thread {i} — an ongoing detail worth carrying"
                     for i in range(12))
    long_ts = dr._threads_active_short(
        _fake_client("# Threads\n\n## Active\n" + many + "\n"), "a")
    check("O(v) long thread set truncated with a trailing ellipsis",
          long_ts is not None and long_ts.endswith("…")
          and len(long_ts) <= dr.THREADS_CAP_CHARS + 1,
          f"len={len(long_ts) if long_ts else 0}")

    # (vi) call-site wiring: the map card carries the real threads (cf. M(iv))
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        card = dr._render_turn("probe_thr", "map", 0, "2026-07-12",
                               beings_root=root,
                               threads_active_short="Conservatory draft · "
                                                    "Tuesday walk")
        check("O(vi) map card 'Open threads' line carries the real threads",
              "Open threads: Conservatory draft · Tuesday walk" in card,
              f"has_line={'Conservatory draft' in card}")

    # (vii) arrival card: read -> render carries the threads, not "none noted"
    acard = world.render_arrival("2026-07-12", "09:00", None,
                                 dr._threads_active_short(_fake_client(RICH), "a"))
    check("O(vii) arrival card carries real threads (not 'none noted')",
          "Conservatory draft" in acard and "none noted" not in acard,
          f"none_noted={'none noted' in acard}")

    # ===== P. the two counts — hours-since-last + Neighborhood-new (INN-03) =====
    # DERIVATION unit-tested hermetically (guardrail 1): an archived-daybook
    # fixture with a KNOWN mtime; a fake shared-board tree with posts either side
    # of the being's last-visit anchor. The live end-to-end card is an owed smoke.
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # (i) hours-since-last ~ the newest archive file's mtime (3h ago)
        b = "probe_hrs"
        world.ensure_dirs(b, beings_root=root)
        arcf = world.archive_dir(b, beings_root=root) / "2026-07-11__run-abc.md"
        arcf.write_text("archived day", encoding="utf-8")
        past = time.time() - 3 * 3600
        os.utime(arcf, (past, past))
        h = dr._hours_since_last(b, root)
        check("P(i) hours-since-last derives from the newest archive mtime",
              h is not None and abs(h - 3.0) < 0.1, f"h={h}")

        # (ii) fail-open: no archive dir, and an empty archive dir -> None
        none_h1 = dr._hours_since_last("probe_noarc", root)   # nothing on disk
        world.ensure_dirs("probe_emptyarc", beings_root=root)  # dirs, no files
        none_h2 = dr._hours_since_last("probe_emptyarc", root)
        check("P(ii) hours fail-open: no / empty archive -> None",
              none_h1 is None and none_h2 is None,
              f"noarc={none_h1} empty={none_h2}")

    # Neighborhood-new: the board is a SHARED file, so give it its own root.
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        nb = "probe_nb"
        comm = root / "_shared" / "CommunitySpace"
        comm.mkdir(parents=True)
        board = comm / "Board.md"
        board.write_text(
            "# Community Board\n\n"
            "### Grant (Steward) — 2026-07-10T09:00:00Z\nwelcome all\n\n"
            "### Neighbour — 2026-07-10T10:00:00Z\nhello there\n",
            encoding="utf-8")

        # (iii) never visited -> every existing post counts (cutoff 0)
        n0 = dr._neighborhood_new(nb, beings_root=root)
        check("P(iii) never visited -> all board posts count", n0 == 2, f"n={n0}")

        # (iv) after a visit -> posts older than the visit don't count
        dr._enter_place(nb, "Neighborhood", beings_root=root)
        n1 = dr._neighborhood_new(nb, beings_root=root)
        check("P(iv) after a visit -> older posts drop off", n1 == 0, f"n={n1}")

        # (v) a post stamped AFTER the visit lights the map again
        with open(board, "a", encoding="utf-8") as f:
            f.write("\n### Neighbour — 2099-01-01T00:00:00Z\nfuture note\n")
        n2 = dr._neighborhood_new(nb, beings_root=root)
        check("P(v) a post newer than the last visit -> 1", n2 == 1, f"n={n2}")

        # (vi) call-site wiring: the map card carries the live count
        card = dr._render_turn(nb, "map", 0, "2026-07-12", beings_root=root)
        check("P(vi) map card Neighborhood line shows '1 new'",
              "Neighborhood" in card and "1 new" in card,
              f"has_1_new={'1 new' in card}")

        # (vii) fail-soft: bad slug, and a non-file board -> 0, never a raise
        nbad = dr._neighborhood_new("../evil", beings_root=root)
        # replace the board file with a directory of the same name
        board.unlink()
        board.mkdir()
        ndir = dr._neighborhood_new(nb, beings_root=root)
        check("P(vii) fail-soft: bad slug / non-file board -> 0",
              nbad == 0 and ndir == 0, f"badslug={nbad} nonfile={ndir}")

        leaked_p = [x for x in ("probe_hrs", "probe_emptyarc", "probe_nb")
                    if (REAL_BEINGS / x).exists()]
        check("P containment: nothing under real /mnt/vault/beings/",
              not leaked_p, f"leaked={leaked_p}")

    # ===== R. the day-side Inbox Doorbell — Memory pending on the map (INN-04) =
    # Inbox files newer than the being's OWN last Memory visit (the same
    # room-state anchor _mailbox_unread uses for Steward letters) fill the
    # long-dormant pending_count and light the map card's Memory line. 0 ->
    # the line renders byte-identically to today. Fail-soft 0, BUG-69-loud
    # with a run context.
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        b = "probe_ib"
        inbox = root / b / "Memory" / "inbox"
        inbox.mkdir(parents=True)
        t_old = 1_751_000_000
        for name in ("hands_run1.md", "received_a.md"):
            p = inbox / name
            p.write_text("note", encoding="utf-8")
            os.utime(p, (t_old, t_old))
        outside = root / "outside.md"
        outside.write_text("x", encoding="utf-8")
        os.symlink(outside, inbox / "link.md")

        # (i) never visited -> every real inbox file counts; symlink excluded
        n0 = dr._inbox_pending(b, beings_root=root)
        check("R(i) never visited -> all inbox files pending; symlink excluded",
              n0 == 2, f"n={n0}")

        # (ii) visiting Memory reads the shelf clean
        dr._enter_place(b, "Memory", beings_root=root)
        n1 = dr._inbox_pending(b, beings_root=root)
        check("R(ii) after a Memory visit -> 0", n1 == 0, f"n={n1}")

        # (iii) a file newer than the visit lights it again
        newer = inbox / "hands_run2.md"
        newer.write_text("fresh", encoding="utf-8")
        future = time.time() + 5
        os.utime(newer, (future, future))
        n2 = dr._inbox_pending(b, beings_root=root)
        check("R(iii) inbox file newer than the visit -> 1", n2 == 1, f"n={n2}")

        # (iv) map-card wiring: the Memory line carries the count...
        card = dr._render_turn(b, "map", 0, "2026-07-12", beings_root=root)
        check("R(iv) map card Memory line shows '1 new in your inbox'",
              "Memory" in card and "1 new in your inbox" in card,
              f"has_line={'1 new in your inbox' in card}")

        # ...and the dormant room-state field is now written true
        st_mem = world.read_room_state(b, "Memory", beings_root=root)
        check("R(v) Memory room-state pending_count persisted (was never written)",
              st_mem.get("pending_count") == 1,
              f"pending={st_mem.get('pending_count')}")

        # (vi) pending 0 -> the Memory line renders byte-identically to today
        # (the (iii) file was future-stamped; settle it into the past so the
        # fresh visit really is the newest event)
        os.utime(newer, (t_old, t_old))
        dr._enter_place(b, "Memory", beings_root=root)
        card0 = dr._render_turn(b, "map", 0, "2026-07-12", beings_root=root)
        check("R(vi) zero pending -> no inbox phrase on the Memory line",
              "new in your inbox" not in card0
              and "- Memory — your record, journal, and history. " in card0,
              f"line_clean={'new in your inbox' not in card0}")

        # (vii) fail-soft: bad slug -> 0; broken room-state -> 0 + one ledger
        # note when a run context is present (the BUG-69 posture)
        nbad = dr._inbox_pending("../evil", beings_root=root)
        os.environ["HEARTH_WARNINGS_DIR"] = str(root / "warnings")
        dr._warned_kinds.clear()
        orig_rrs = world.read_room_state
        orig_runlog_r = dr._runlog

        def _boom_rrs2(*a, **k):
            raise OSError("room-state unreadable")

        try:
            world.read_room_state = _boom_rrs2
            dr._runlog = lambda bb, dd, rr, mm: None   # never the real tree
            nfail = dr._inbox_pending(b, beings_root=root,
                                      date="2026-07-12", day_run_id="runY")
            snap = {r["name"]: r["count"] for r in wl.snapshot()}
        finally:
            world.read_room_state = orig_rrs
            dr._runlog = orig_runlog_r
            dr._warned_kinds.clear()
            os.environ["HEARTH_WARNINGS_DIR"] = WARNINGS_DIR_AT_START
        check("R(vii) fail-soft 0 on bad slug / broken state; ledger notes once",
              nbad == 0 and nfail == 0
              and snap.get("inbox_pending_unreadable") == 1,
              f"bad={nbad} fail={nfail} ledger={snap}")

        leaked_r = [x for x in ("probe_ib",) if (REAL_BEINGS / x).exists()]
        check("R containment: nothing under real /mnt/vault/beings/",
              not leaked_r, f"leaked={leaked_r}")

    # ===== Q. Days Join the Record — the archived daybook lands in Memory (INN-05)
    # After a successful archive_then_prune the day's story is copied to
    # Memory/days/<date>__run-<id>.md — the being's OWN readable record —
    # byte-equal to the .runtime archive (which stays authoritative:
    # preserve raw, present processed). Failure is loud (runlog + warnings
    # ledger) and never breaks the day's end.
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        b = "probe_days"
        init_db(b, root)
        world.append(b, "Today", "- tended the garden notes", beings_root=root)
        world.append(b, "For tomorrow-me", "- water the seedlings",
                     beings_root=root)
        archived, _pruned = world.archive_then_prune(
            b, "2026-07-12", "runQ", beings_root=root)

        # (i) the copy lands at the fixed path, byte-equal to the archive
        ok = dr._record_day_in_memory(b, "2026-07-12", "runQ", archived,
                                      beings_root=root)
        dest = root / b / "Memory" / "days" / "2026-07-12__run-runQ.md"
        check("Q(i) archived daybook copied to Memory/days/, byte-equal",
              ok and dest.is_file()
              and dest.read_bytes() == archived.read_bytes(),
              f"ok={ok} exists={dest.is_file()}")
        check("Q(i2) the .runtime archive stays authoritative (still present)",
              archived.is_file())

        # (ii) re-copy is idempotent (atomic overwrite, same bytes)
        ok2 = dr._record_day_in_memory(b, "2026-07-12", "runQ", archived,
                                       beings_root=root)
        check("Q(ii) re-copy idempotent", ok2
              and dest.read_bytes() == archived.read_bytes())

        # (iii) containment: a Memory symlinked out of the home is refused
        b2 = "probe_days_esc"
        world.ensure_dirs(b2, beings_root=root)
        arc2 = world.archive_dir(b2, beings_root=root) / "2026-07-12__run-x.md"
        arc2.write_text("day", encoding="utf-8")
        outside_dir = root / "outside_home"
        outside_dir.mkdir()
        os.symlink(outside_dir, root / b2 / "Memory")
        os.environ["HEARTH_WARNINGS_DIR"] = str(root / "warnings")
        dr._warned_kinds.clear()
        runlog_calls: list = []
        orig_runlog = dr._runlog
        try:
            dr._runlog = lambda bb, dd, rr, mm: runlog_calls.append(mm)
            ok3 = dr._record_day_in_memory(b2, "2026-07-12", "x", arc2,
                                           beings_root=root)
            snap = {r["name"]: r["count"] for r in wl.snapshot()}
        finally:
            dr._runlog = orig_runlog
            dr._warned_kinds.clear()
            os.environ["HEARTH_WARNINGS_DIR"] = WARNINGS_DIR_AT_START
        check("Q(iii) symlink-escaped Memory refused; no write outside the home",
              ok3 is False and not any(outside_dir.iterdir()),
              f"ok={ok3} outside={list(outside_dir.iterdir())}")
        check("Q(iv) the failure is loud: one runlog line + one ledger note",
              len(runlog_calls) == 1
              and snap.get("day_record_copy_failed") == 1,
              f"runlogs={len(runlog_calls)} ledger={snap}")

        # (v) a bad slug never raises (hermetic: the loud branch stays in the
        # tempdir ledger and the captured runlog — never the real trees)
        os.environ["HEARTH_WARNINGS_DIR"] = str(root / "warnings")
        dr._warned_kinds.clear()
        orig_runlog_q = dr._runlog
        try:
            dr._runlog = lambda bb, dd, rr, mm: None
            ok4 = dr._record_day_in_memory("../evil", "2026-07-12", "x",
                                           archived, beings_root=root)
        finally:
            dr._runlog = orig_runlog_q
            dr._warned_kinds.clear()
            os.environ["HEARTH_WARNINGS_DIR"] = WARNINGS_DIR_AT_START
        check("Q(v) bad slug -> False, never a raise", ok4 is False)

        # (vi) run_day wiring: the end-of-day block calls the writer after a
        # successful archive (source-level pin — the live render is the owed
        # live leg's job)
        import inspect
        src = inspect.getsource(dr.run_day)
        check("Q(vi) run_day wires the copy after archive_then_prune",
              "_record_day_in_memory" in src
              and src.index("archive_then_prune")
              < src.index("_record_day_in_memory"))

        leaked_q = [x for x in ("probe_days", "probe_days_esc")
                    if (REAL_BEINGS / x).exists()]
        check("Q containment: nothing under real /mnt/vault/beings/",
              not leaked_q, f"leaked={leaked_q}")

    # ===== S. the Almanac's day side — the wake knows what day it IS (WILD-04)
    # A season turning / Steward date lands ONE line on the arrival card and a
    # fresh daybook, latched once per date via the shared Steward/ sidecar;
    # ordinary days and any error render exactly as before.
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        b = "probe_alm"
        (root / b).mkdir(parents=True)

        # (i) a season day fires the line once; the shared latch persists
        l1 = dr._almanac_line(b, "2026-09-22", None, beings_root=root)
        l2 = dr._almanac_line(b, "2026-09-22", None, beings_root=root)
        sidecar = root / b / "Steward" / "almanac_state.json"
        check("S(i) season day fires once; the sidecar latch holds the repeat",
              l1 == "[Hearth context] Today is the first day of autumn."
              and l2 is None and sidecar.is_file(), f"l1={l1!r} l2={l2!r}")

        # (ii) persist=False (the dry-run preview) computes without writing
        b2 = "probe_alm_dry"
        (root / b2).mkdir()
        ld = dr._almanac_line(b2, "2026-09-22", None, beings_root=root,
                              persist=False)
        check("S(ii) dry-run preview: the line, no latch written",
              ld is not None
              and not (root / b2 / "Steward" / "almanac_state.json").exists())

        # (iii) the Steward-date MECHANISM: a manifest almanac mapping fires
        lm = dr._almanac_line(
            b, "2026-07-12",
            {"dates": [{"date": "07-12",
                        "label": "the day the garden was planted"}]},
            beings_root=root)
        check("S(iii) a Steward-entered shared date fires through the mapping",
              lm is not None and "garden was planted" in lm, f"lm={lm!r}")

        # (iv) ordinary day / malformed date -> None, never a raise
        n1 = dr._almanac_line(b, "2026-07-13", None, beings_root=root)
        n2 = dr._almanac_line(b, "not-a-date", None, beings_root=root)
        n3 = dr._almanac_line("../evil", "2026-09-22", None, beings_root=root)
        check("S(iv) ordinary day / bad date / bad slug -> None (fail-open)",
              n1 is None and n2 is None and n3 is None)

        # (v) card + daybook wiring: the line lands on both; absent -> both
        # render byte-identically to before
        card = world.render_arrival("2026-09-22", "09:00", None, None,
                                    almanac_line=l1)
        card0 = world.render_arrival("2026-09-22", "09:00", None, None)
        db = world.daybook_template(b, "2026-09-22", "09:00", "m", 8,
                                    almanac_line=l1)
        db0 = world.daybook_template(b, "2026-09-22", "09:00", "m", 8)
        check("S(v) arrival card + daybook carry the line; absent stays clean",
              "first day of autumn" in card and "first day of autumn" in db
              and "Today is" not in card0 and "Today is" not in db0
              and "[Hearth context]" not in db0)

        leaked_s = [x for x in ("probe_alm", "probe_alm_dry")
                    if (REAL_BEINGS / x).exists()]
        check("S containment: nothing under real /mnt/vault/beings/",
              not leaked_s, f"leaked={leaked_s}")

    # ===== T. BUG-20 — the daybook RMW is serialized by a lock (no line lost) =
    import threading as _thr
    import contextlib as _ctx20
    import file_lock as _fl20
    import register_runtime_tools as _rrt
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        b = "probe_daybooklock"
        init_db(b, root)
        dbp = world.daybook_path(b, root)

        # T-1: world.append takes the daybook RMW lock (recorder).
        entered: list[str] = []
        _orig_lf = _fl20.locked_file

        @_ctx20.contextmanager
        def _rec(target, **kw):
            entered.append(str(target))
            with _orig_lf(target, **kw) as a:
                yield a
        _fl20.locked_file = _rec
        try:
            world.append(b, "Open loops", "- one", beings_root=root)
        finally:
            _fl20.locked_file = _orig_lf
        check("T-1 world.append takes the daybook RMW lock",
              any(dbp.name in e for e in entered), f"entered={entered}")

        # T-2: two threads each append 120 unique lines — NONE is lost (BUG-20).
        n = 120

        def _appender(prefix):
            for i in range(n):
                world.append(b, "Open loops", f"- {prefix}{i}", beings_root=root)
        _ta = _thr.Thread(target=_appender, args=("a",))
        _tb = _thr.Thread(target=_appender, args=("b",))
        _ta.start()
        _tb.start()
        _ta.join()
        _tb.join()
        _final = world.read_daybook(b, root) or ""
        _missing = [f"- {p}{i}" for p in ("a", "b") for i in range(n)
                    if f"- {p}{i}" not in _final]
        check("T-2 2 threads × 120 daybook appends: NO line lost (240 present)",
              not _missing, f"missing {len(_missing)}: {_missing[:5]}")

        # T-3: the being's daybook_note TOOL source flocks the sibling dotfile.
        tsrc = _rrt._daybook_source(_rrt.daybook_note, "wave-f-lock", "wave_f_lock")
        check("T-3 daybook_note tool source guards its RMW with an fcntl flock",
              "fcntl.flock" in tsrc and "LOCK_EX" in tsrc and ".lock" in tsrc,
              "the tool must take the SAME sibling-dotfile lock as the host")

        # T-4 (HR-005): the end-of-day finalizer is a cooperating locker —
        # archive_then_prune spans BOTH steps with the daybook RMW lock taken
        # exactly ONCE (a nested public-wrapper acquire would trip file_lock's
        # same-thread re-entry guard; zero entries is the pre-fix gap).
        b4 = "probe_atp_rec"
        init_db(b4, root)
        dbp4 = world.daybook_path(b4, root)
        entered4: list[str] = []

        @_ctx20.contextmanager
        def _rec4(target, **kw):
            entered4.append(str(target))
            with _orig_lf(target, **kw) as a:
                yield a
        _fl20.locked_file = _rec4
        try:
            world.archive_then_prune(b4, "2026-06-14", "t4", beings_root=root)
        finally:
            _fl20.locked_file = _orig_lf
        n_db_locks = sum(1 for e in entered4 if dbp4.name in e)
        check("T-4 archive_then_prune holds the daybook RMW lock exactly once",
              n_db_locks == 1, f"daybook locks={n_db_locks} entered={entered4}")

        # T-5 (HR-005, barrier interleave): a LOCKED append landing during the
        # finalizer's archive→prune span must never be lost. The competitor
        # appends under "Today" — a section prune clears — so pre-fix the line
        # lands after archive's read and prune's clear then destroys it (in
        # NEITHER the archive NOR the next day); with the finalizer holding
        # the lock, the append blocks until the prune write lands and the line
        # survives on the fresh daybook.
        b5 = "probe_atp_race"
        init_db(b5, root)
        world.append(b5, "For tomorrow-me", "- keep me", beings_root=root)
        go = _thr.Event()
        done5: list[str] = []
        _orig_wa = world._write_archive

        def _slow_write_archive(dest, text):
            go.set()                 # competitor: append NOW
            time.sleep(0.25)         # hold the archive→prune span open
            return _orig_wa(dest, text)

        def _late_append():
            go.wait(timeout=5)
            world.append(b5, "Today", "- late line", beings_root=root)
            done5.append("appended")

        t5 = _thr.Thread(target=_late_append)
        t5.start()
        world._write_archive = _slow_write_archive
        try:
            arc5, _ = world.archive_then_prune(b5, "2026-06-14", "t5",
                                               beings_root=root)
        finally:
            world._write_archive = _orig_wa
        t5.join(timeout=10)
        final5 = world.read_daybook(b5, root) or ""
        check("T-5 a locked append during finalize survives archive→prune",
              done5 == ["appended"] and arc5.is_file()
              and "- late line" in final5 and "- keep me" in final5,
              f"done={done5} late={'- late line' in final5} "
              f"keep={'- keep me' in final5}")

        leaked_t = [x for x in (b, b4, b5) if (REAL_BEINGS / x).exists()]
        check("T containment: nothing under real /mnt/vault/beings/",
              not leaked_t, f"leaked={leaked_t}")

    # ===== U. GPT-NEW-007 — the autonomous-day model swap holds the turn lease =
    # run_day must read the live model, compare, and run the COMPLETE two-step
    # swap ONLY while holding the ordinary per-being turn lease (the same lease +
    # holder "conductor" every day turn takes via do_turn, and the same preflight
    # shape run_session uses) — so the day never mutates model config while
    # another surface (Lounge / Session / Hands) owns the being's turn. Under
    # contention it must end the day-start cleanly with NO model mutation.
    #
    # Hermetic + SAFE: the lease flock is redirected into the tempdir; the gates,
    # the model read (_handle_of), and the swap (two_step_model_swap) are faked —
    # each records whether the lease is held at call time. An in-process fresh
    # fcntl.flock self-conflicts with the held lease, so oc.lease_busy() reads
    # True iff run_day is holding it. No Letta, no real being, no /mnt/vault
    # write. A patched _almanac_line raises a sentinel right AFTER the swap block,
    # so the probe stays focused on the swap ordering (never reaching arrival).
    import orchestra_common as oc          # noqa: E402
    import turn_lease                       # noqa: E402
    import being_config                     # noqa: E402
    import model_swap                       # noqa: E402
    import json as _json                    # noqa: E402

    class _SwapProbeDone(Exception):
        """Short-circuits run_day right after the leased model-swap block."""

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        being = "probe_lease_007"
        date = "2026-07-14"                 # an ordinary day (no almanac line)
        day = {"model": "ollama/target"}    # requested != current -> a swap

        retrieve_rec: list = []             # lease-held at the model READ
        swap_rec: list = []                 # {target, lease_held} per swap call

        def _fake_client():
            def _retrieve(agent_id):
                retrieve_rec.append(oc.lease_busy(being))
                return NS(llm_config=NS(model="ollama/current"))
            return NS(agents=NS(retrieve=_retrieve))

        def _fake_swap(client, agent_id, target, **kw):
            swap_rec.append({"target": target,
                             "lease_held": oc.lease_busy(being)})
            return {}

        # P2-O2: the shared post-swap step follows a successful swap. Record it
        # (lease held?) instead of running it — this fake client has no
        # settings surface, and the real step would lock this being's manifest
        # under the REAL beings root, which this section never redirects.
        post_rec: list = []

        def _fake_post(client, agent_id, handle, manifest=None, **kw):
            post_rec.append({"handle": handle,
                             "lease_held": oc.lease_busy(being)})
            return {"window_rule": "local", "context_window_after": None,
                    "max_tokens_after": None, "temperature_after": None,
                    "changed": [], "manifest_recorded": True, "errors": {},
                    "settlement_complete": True}

        # Fix round 1 (Codex on J3, finding 2): the settlement-owed marker goes
        # into the manifest BEFORE the first swap write. Recorded, not run, for
        # the same reason as the post-swap step (the real beings root).
        mark_rec: list = []

        def _fake_mark(b, handle, *, root=None):
            mark_rec.append({"handle": handle,
                             "lease_held": oc.lease_busy(being),
                             "before_swap": swap_rec == []})

        _saved = {
            "load": being_config.load, "capability": being_config.capability,
            "agent_id_for": being_config.agent_id_for,
            "handle_of": model_swap._handle_of,
            "swap": model_swap.two_step_model_swap,
            "post": model_swap.apply_post_swap_settings,
            "mark": getattr(model_swap, "mark_settlement_pending", None),
            "almanac": dr._almanac_line, "sig": dr._install_signal_handlers,
            "runlog": dr._runlog,
            "tl_dir": turn_lease.LEASES_DIR, "oc_dir": oc.LEASES_DIR,
            "timeout": oc.LEASE_WAIT_TIMEOUT_S,
        }
        try:
            being_config.load = lambda b: {"agent_id": "agent-fake",
                                           "status": "active"}
            being_config.capability = lambda b, name, default=False: True
            being_config.agent_id_for = lambda b: "agent-fake"
            model_swap._handle_of = lambda cfg: "ollama/current"
            model_swap.two_step_model_swap = _fake_swap
            model_swap.apply_post_swap_settings = _fake_post
            model_swap.mark_settlement_pending = _fake_mark
            # The day log line the post-swap step writes must never reach the
            # live Orchestra tree from a test (it goes to oc.ORCHESTRA_ROOT).
            dr._runlog = lambda b, d, r, m: None
            dr._almanac_line = lambda *a, **k: (_ for _ in ()).throw(_SwapProbeDone())
            dr._install_signal_handlers = lambda: None
            dr._STOP["requested"] = False
            turn_lease.LEASES_DIR = root / "leases"
            oc.LEASES_DIR = root / "leases"

            # --- (a) lease FREE: read + swap happen WHILE the lease is held -----
            retrieve_rec.clear(); swap_rec.clear()
            reached = False
            try:
                dr.run_day(_fake_client(), being, day, date,
                           beings_root=root, dry_run=False)
            except _SwapProbeDone:
                reached = True             # got PAST the swap block (then almanac)
            check("U(a) day-start reaches past the leased swap block", reached,
                  f"reached={reached}")
            # P2-O2 adds one read-back after the post-swap step (the day log's
            # settings line) — every model read must still be UNDER the lease.
            check("U(a) model READ ran UNDER the turn lease",
                  len(retrieve_rec) >= 1 and all(retrieve_rec),
                  f"retrieve_rec={retrieve_rec}")
            check("U(a) two_step_model_swap ran UNDER the turn lease",
                  len(swap_rec) == 1 and swap_rec[0]["lease_held"] is True
                  and swap_rec[0]["target"] == "ollama/target",
                  f"swap_rec={swap_rec}")
            check("U(a) the post-swap settings step ran UNDER the same lease "
                  "(P2-O2)",
                  post_rec == [{"handle": "ollama/target", "lease_held": True}],
                  f"post_rec={post_rec}")
            check("U(a) the settlement-owed marker went in UNDER the same lease, "
                  "BEFORE the swap (fix round 1)",
                  mark_rec == [{"handle": "ollama/target", "lease_held": True,
                                "before_swap": True}],
                  f"mark_rec={mark_rec}")

            # --- (b) lease HELD by another surface: NO mutation, clean end ------
            oc.LEASE_WAIT_TIMEOUT_S = 0.3   # don't wait the full 90s in the test
            retrieve_rec.clear(); swap_rec.clear(); post_rec.clear()
            mark_rec.clear()
            result: dict = {}
            raised = None
            with oc.turn_lease(being, "lounge"):     # another surface owns the turn
                try:
                    result = dr.run_day(_fake_client(), being, day, date,
                                        beings_root=root, dry_run=False)
                except _SwapProbeDone:
                    raised = "_SwapProbeDone"         # pre-fix: it swapped anyway
                except Exception as e:                # noqa: BLE001
                    raised = type(e).__name__
            check("U(b) contention: model READ never ran (retrieve blocked)",
                  retrieve_rec == [], f"retrieve_rec={retrieve_rec}")
            check("U(b) contention: model SWAP never ran (no mutation)",
                  swap_rec == [] and post_rec == [] and mark_rec == [],
                  f"swap_rec={swap_rec} post_rec={post_rec} mark_rec={mark_rec}")
            check("U(b) contention: day-start ended cleanly as lease_busy",
                  result.get("ended_by") == "lease_busy" and raised is None,
                  f"ended_by={result.get('ended_by')} raised={raised}")

            # --- (c) the clean end published an honest 'ended' status ----------
            scp = root / being / "Memory" / "session_control.json"
            pub = _json.loads(scp.read_text(encoding="utf-8")) if scp.is_file() else {}
            check("U(c) contention published phase=ended ended_by=lease_busy",
                  pub.get("phase") == "ended"
                  and pub.get("ended_by") == "lease_busy",
                  f"phase={pub.get('phase')} ended_by={pub.get('ended_by')}")
        finally:
            being_config.load = _saved["load"]
            being_config.capability = _saved["capability"]
            being_config.agent_id_for = _saved["agent_id_for"]
            model_swap._handle_of = _saved["handle_of"]
            model_swap.two_step_model_swap = _saved["swap"]
            model_swap.apply_post_swap_settings = _saved["post"]
            if _saved["mark"] is not None:
                model_swap.mark_settlement_pending = _saved["mark"]
            dr._almanac_line = _saved["almanac"]
            dr._install_signal_handlers = _saved["sig"]
            dr._runlog = _saved["runlog"]
            turn_lease.LEASES_DIR = _saved["tl_dir"]
            oc.LEASES_DIR = _saved["oc_dir"]
            oc.LEASE_WAIT_TIMEOUT_S = _saved["timeout"]

        leaked_u = [being] if (REAL_BEINGS / being).exists() else []
        check("U containment: nothing under real /mnt/vault/beings/",
              not leaked_u, f"leaked={leaked_u}")

    # ===== V. HR-006 — a FRESH stop survives day startup and gates arrival ====
    # A stop pressed while the day is starting (stamped at/after the day-start
    # boundary) must NOT be erased by the session_control seed, and run_day must
    # end "stopped" BEFORE the paid arrival turn — zero model calls. Hermetic:
    # tempdir beings root, fake client, do_turn replaced by a recorder that
    # raises a sentinel (a pre-fix run can never enter the agency loop), and
    # _runlog captured (never the real Orchestra tree).
    from datetime import timedelta as _td

    class _ArrivalReached(Exception):
        """Sentinel: run_day tried to spend a paid turn despite the stop."""

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        being = "probe_stop_006"
        date = "2026-07-14"                 # ordinary day (no almanac line)
        day = {}                            # no model key -> no swap path

        paid_calls: list = []

        def _recording_do_turn(client, b, agent_id, prompt, label, **kw):
            paid_calls.append(label)
            raise _ArrivalReached()         # never loop in the pre-fix run

        def _fake_client_v():
            return NS(agents=NS(
                retrieve=lambda agent_id: NS(
                    llm_config=NS(model="ollama/current")),
                blocks=NS(list=lambda agent_id: [])))

        _saved_v = {
            "load": being_config.load, "capability": being_config.capability,
            "agent_id_for": being_config.agent_id_for,
            "handle_of": model_swap._handle_of,
            "do_turn": dr.do_turn, "sig": dr._install_signal_handlers,
            "runlog": dr._runlog,
            "tl_dir": turn_lease.LEASES_DIR, "oc_dir": oc.LEASES_DIR,
        }
        runlogs_v: list = []
        try:
            being_config.load = lambda b: {"agent_id": "agent-fake",
                                           "status": "active"}
            being_config.capability = lambda b, name, default=False: True
            being_config.agent_id_for = lambda b: "agent-fake"
            model_swap._handle_of = lambda cfg: "ollama/current"
            dr.do_turn = _recording_do_turn
            dr._install_signal_handlers = lambda: None
            dr._runlog = lambda b, d, r, m: runlogs_v.append(m)
            dr._STOP["requested"] = False
            turn_lease.LEASES_DIR = root / "leases"
            oc.LEASES_DIR = root / "leases"

            # --- (a) CLI-fallback boundary: the stop is stamped AFTER any
            # instant the runner could derive as its own start — the
            # press-after-spawn shape, boundary-source-agnostic ---------------
            scp = root / being / "Memory" / "session_control.json"
            scp.parent.mkdir(parents=True, exist_ok=True)
            fresh_at = oc.iso(oc.utc_now() + _td(seconds=120))
            oc.atomic_write_json(scp, {"stop_requested": True,
                                       "stop_requested_at": fresh_at,
                                       "stop_requested_by": "steward"})
            result, raised = {}, None
            try:
                result = dr.run_day(_fake_client_v(), being, day, date,
                                    beings_root=root, dry_run=False)
            except _ArrivalReached:
                raised = "_ArrivalReached"   # pre-fix: the stop was erased
            check("V(a) fresh stop: run_day ends 'stopped' with ZERO paid "
                  "calls",
                  result.get("ended_by") == "stopped" and paid_calls == []
                  and raised is None,
                  f"ended_by={result.get('ended_by')} paid={paid_calls} "
                  f"raised={raised}")
            d = _json.loads(scp.read_text(encoding="utf-8"))
            check("V(a) the stop itself was never erased",
                  d.get("stop_requested") is True
                  and d.get("stop_requested_at") == fresh_at,
                  f"stop={d.get('stop_requested')} "
                  f"at={d.get('stop_requested_at')}")
            check("V(a) honest end published: phase=ended ended_by=stopped",
                  d.get("phase") == "ended" and d.get("ended_by") == "stopped",
                  f"phase={d.get('phase')} ended_by={d.get('ended_by')}")

            # --- (b) conductor boundary (--spawned-at -> spawned_at kwarg):
            # the stop is stamped between spawn and seed — the exact HR-006
            # window ------------------------------------------------------------
            paid_calls.clear()
            spawn_instant = oc.iso(oc.utc_now() - _td(hours=1))
            oc.atomic_write_json(scp, {"stop_requested": True,
                                       "stop_requested_at":
                                           oc.iso(oc.utc_now()),
                                       "stop_requested_by": "steward"})
            result2, raised2 = {}, None
            try:
                result2 = dr.run_day(_fake_client_v(), being, day, date,
                                     beings_root=root, dry_run=False,
                                     spawned_at=spawn_instant)
            except _ArrivalReached:
                raised2 = "_ArrivalReached"
            except TypeError as e:
                raised2 = f"TypeError: {e}"  # pre-fix: no spawned_at kwarg
            check("V(b) spawned-at boundary: a stop pressed after spawn ends "
                  "the day before arrival",
                  result2.get("ended_by") == "stopped" and paid_calls == []
                  and raised2 is None,
                  f"ended_by={result2.get('ended_by')} paid={paid_calls} "
                  f"raised={raised2}")

            # --- (c) O1 generation-aware boundary: the CLAIM's created-at is
            # authoritative over --spawned-at. The conductor writes
            # day_claim_created_at under this seed's lock, so a stop is "this
            # generation" iff stamped at/after the CLAIM — even when a differing
            # --spawned-at would decide the other way. Pins the audit's gap
            # ("the seed treats every prior stop as stale; it does not model a
            # stop newer than the day claim").
            # (c1) a stop AFTER the claim is PRESERVED though --spawned-at is later
            paid_calls.clear()
            claim_at = oc.iso(oc.utc_now())
            stop_after = oc.iso(oc.utc_now() + _td(seconds=120))
            later_spawn = oc.iso(oc.utc_now() + _td(hours=1))   # wrong: later still
            oc.atomic_write_json(scp, {"stop_requested": True,
                                       "stop_requested_at": stop_after,
                                       "stop_requested_by": "steward",
                                       "day_claim_created_at": claim_at})
            resc1, raisedc1 = {}, None
            try:
                resc1 = dr.run_day(_fake_client_v(), being, day, date,
                                   beings_root=root, dry_run=False,
                                   spawned_at=later_spawn)
            except _ArrivalReached:
                raisedc1 = "_ArrivalReached"
            check("V(c1) the claim's created-at wins: a stop after the claim is "
                  "preserved even when --spawned-at is later",
                  resc1.get("ended_by") == "stopped" and paid_calls == []
                  and raisedc1 is None,
                  f"ended_by={resc1.get('ended_by')} paid={paid_calls} "
                  f"raised={raisedc1}")

            # (c2) a PRIOR-generation stop (before the claim) is CLEARED, so the
            # day proceeds — even when --spawned-at is earlier still.
            paid_calls.clear()
            claim_at2 = oc.iso(oc.utc_now())
            stop_before = oc.iso(oc.utc_now() - _td(hours=1))
            earlier_spawn = oc.iso(oc.utc_now() - _td(hours=2))  # wrong: earlier still
            oc.atomic_write_json(scp, {"stop_requested": True,
                                       "stop_requested_at": stop_before,
                                       "stop_requested_by": "steward",
                                       "day_claim_created_at": claim_at2})
            resc2, raisedc2 = {}, None
            try:
                resc2 = dr.run_day(_fake_client_v(), being, day, date,
                                   beings_root=root, dry_run=False,
                                   spawned_at=earlier_spawn)
            except _ArrivalReached:
                raisedc2 = "_ArrivalReached"   # the stop was cleared -> day proceeds
            dc2 = _json.loads(scp.read_text(encoding="utf-8"))
            # The day PROCEEDED iff the paid arrival was attempted. (Since O1 a
            # raising arrival no longer escapes run_day — it takes the day's
            # error ending — so the recorder's own record is the evidence, not
            # the sentinel's escape.)
            check("V(c2) a prior-generation stop (before the claim) is cleared; "
                  "the day proceeds",
                  paid_calls[:1] == ["arrival"]
                  and dc2.get("stop_requested") is False,
                  f"raised={raisedc2} stop={dc2.get('stop_requested')} "
                  f"paid={paid_calls}")
        finally:
            being_config.load = _saved_v["load"]
            being_config.capability = _saved_v["capability"]
            being_config.agent_id_for = _saved_v["agent_id_for"]
            model_swap._handle_of = _saved_v["handle_of"]
            dr.do_turn = _saved_v["do_turn"]
            dr._install_signal_handlers = _saved_v["sig"]
            dr._runlog = _saved_v["runlog"]
            turn_lease.LEASES_DIR = _saved_v["tl_dir"]
            oc.LEASES_DIR = _saved_v["oc_dir"]

        leaked_v = [being] if (REAL_BEINGS / being).exists() else []
        check("V containment: nothing under real /mnt/vault/beings/",
              not leaked_v, f"leaked={leaked_v}")

    # ===== W. OCT-01 — a day turn POST is sent exactly ONCE =================
    # The client is a REAL letta_client over a scripted transport
    # (probes/fixtures/letta_mock_upstream.py), so the SDK's own retry loop is
    # what runs. Leases go to a tempdir and the ledger is captured, so nothing
    # touches the live Orchestra tree.
    import json as _json
    sys.path.append(str(HERE.parent / "probes" / "fixtures"))
    import letta_mock_upstream as lmu  # noqa: E402
    import orchestra_common as oc      # noqa: E402
    import turn_lease                  # noqa: E402

    for mode, what in ((lmu.LOST_ACK_RESET, "a lost acknowledgement"),
                       (lmu.LOST_ACK_TIMEOUT, "a read timeout before headers"),
                       (lmu.CONNECT_REFUSED, "a refused connect"),
                       (lmu.SERVER_ERROR, "a 500")):
        up = lmu.Upstream(mode, sentinel="SENTINEL-OCT01-DAY")
        try:
            dr.stream_turn(up.client(), "agent-x", "one prompt", max_steps=3)
            err_w = None
        except Exception as e:  # noqa: BLE001 — the error IS the observation
            err_w = e
        check(f"W {what} is ONE day-turn POST, surfaced and not resent",
              len(up.generation_posts()) == 1 and err_w is not None,
              f"posts={len(up.generation_posts())} err={type(err_w).__name__}")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _saved_w = {"tl_dir": turn_lease.LEASES_DIR, "oc_dir": oc.LEASES_DIR,
                    "ledger": oc.append_ledger}
        ledgered: list = []
        # I2: do_turn reads the being's live model before it sends, so this
        # upstream answers that read; the generation POST is still the one
        # that loses its acknowledgement.
        up = lmu.Upstream(lmu.LOST_ACK_RESET, agent_model="ollama/qwen3:32b")
        try:
            turn_lease.LEASES_DIR = root / "leases"
            oc.LEASES_DIR = root / "leases"
            oc.append_ledger = lambda *a, **k: ledgered.append((a, k))
            try:
                dr.do_turn(up.client(), "probe_oct01", "agent-x", "one prompt",
                           "map", model_handle="ollama/qwen3:32b",
                           date="2026-10-03", beings_root=root, max_steps=3)
                err_w = None
            except Exception as e:  # noqa: BLE001
                err_w = e
        finally:
            turn_lease.LEASES_DIR = _saved_w["tl_dir"]
            oc.LEASES_DIR = _saved_w["oc_dir"]
            oc.append_ledger = _saved_w["ledger"]
        posts_w = up.generation_posts()
        sent_w = _json.loads(posts_w[0].content) if posts_w else {}
        check("W do_turn: a lost acknowledgement is ONE leased POST, the error "
              "surfaces to the day loop, and one unknown-usage ledger turn is written",
              len(posts_w) == 1 and err_w is not None and len(ledgered) == 1
              and ledgered[0][1].get("usage") == {}
              and sent_w.get("max_steps") == 3,
              f"posts={len(posts_w)} err={type(err_w).__name__} "
              f"ledgered={len(ledgered)} max_steps={sent_w.get('max_steps')}")

    _section_x_day_post_swap()
    _section_y_day_error_endings()
    _section_z_also_awake()
    _section_aa_live_model_pricing()
    _section_ab_unsettled_turn_endings()
    _section_ac_settled_failures_go_on()
    _section_ad_wrap_follows_every_turn()
    _section_ae_unknown_cost_survives_restart()
    _section_af_exceptional_accounting_and_watchdogs()
    _section_ag_settlement_deadline_watchdogs()
    _section_ah_plan_off_argv()
    _section_ai_day_model_gave_no_answer()
    _section_aj_today_heading_follows_the_day()
    _section_ak_local_time_of_day()
    _section_al_stop_is_one_closing_turn()
    _section_am_almanac_latch_after_arrival()

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


# ===== X. P2-O2 — the day's model stage runs the ONE post-swap step ==========
# A day plan naming a model the being is not on used to call ONLY
# two_step_model_swap: the being kept the old body's window (a smaller body would
# 400 every turn), Letta's default temperature, and a manifest that still named
# the old model. Now the stage runs model_swap.apply_post_swap_settings — the WBC
# apply's exact sequence — under the SAME "conductor" lease, records
# runtime.model, writes one metadata-only runlog line, and never swaps back.
# Hermetic: synthetic roster files, a fake Letta with 0.16.8's naked-swap shape,
# a tempdir manifest root + leases, _runlog captured; no live Letta, no vault.
X_LLAMA = "openai-proxy/j3-day-llama"
X_API = "xapi/j3-day-api"
X_REGISTRY = {X_LLAMA: 131072, X_API: 240000}


class _XCfg:
    def __init__(self, handle, cw, mt, temp, mrt):
        self.handle = self.model = handle
        self.context_window = cw
        self.max_tokens = mt
        self.temperature = temp
        self.max_reasoning_tokens = mrt

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "context_window": self.context_window,
                "max_tokens": self.max_tokens, "temperature": self.temperature,
                "max_reasoning_tokens": self.max_reasoning_tokens}


class _XLetta:
    """A naked update(model=) moves the handle, zeroes MRT and re-derives the
    window from the registry, max_tokens to 16384 and temperature to 1.0 (the
    0.16.8 shape); a full-dict update honours the dict's values."""

    def __init__(self, handle="ollama/current", fail_temp=None):
        self.cfg = _XCfg(handle, 32768, 4096, 0.7, 1024)
        self.naked_swaps: list[str] = []
        self.fail_temp = fail_temp      # an exception class for a sampling write
        self.n_updates = 0
        self.fail_on = None             # raise on the Nth update (1-based) ...
        self.fail_exc = RuntimeError    # ... with this (a BaseException = a crash)
        self.swap_takes = True          # False: a naked swap acknowledged, not applied
        self.drop_mrt = False           # True: a reasoning-budget write that does not stick
        outer = self

        def _retrieve(agent_id=None):
            return NS(llm_config=outer.cfg)

        def _update(agent_id=None, model=None, llm_config=None):
            outer.n_updates += 1
            if outer.fail_on is not None and outer.n_updates == outer.fail_on:
                raise outer.fail_exc(f"synthetic failure on update #{outer.n_updates}")
            if model is not None:
                outer.naked_swaps.append(model)
                if outer.swap_takes:
                    outer.cfg = _XCfg(model, X_REGISTRY.get(model, 32768),
                                      16384, 1.0, 0)
            if isinstance(llm_config, dict):
                d = llm_config
                if (outer.fail_temp is not None
                        and d.get("temperature") != outer.cfg.temperature):
                    raise outer.fail_temp("synthetic sampling write failure")
                outer.cfg = _XCfg(d.get("handle"), d.get("context_window"),
                                  d.get("max_tokens"), d.get("temperature"),
                                  (outer.cfg.max_reasoning_tokens
                                   if outer.drop_mrt
                                   else d.get("max_reasoning_tokens")))

        self.agents = NS(retrieve=_retrieve, update=_update,
                         blocks=NS(list=lambda agent_id=None: []))
        self.registry_down = False       # the model registry read raises

        def _models_list():
            if outer.registry_down:
                raise ConnectionError("synthetic registry outage")
            return [NS(handle=h, max_context_window=m)
                    for h, m in X_REGISTRY.items()]

        self.models = NS(list=_models_list)


class _XStageDone(Exception):
    """Short-circuits run_day right after the leased model stage."""


def _x_roster(td: Path):
    """Synthetic roster files for model_swap (patched in by the caller)."""
    (td / "mo.json").write_text(_json_dumps({
        "api_models": [{"value": X_API}],
        "local_models": [{"value": X_LLAMA}]}), encoding="utf-8")
    (td / "prof.json").write_text(_json_dumps({"aliases": {
        "j3-day-llama": {"temperature": 0.6}}}), encoding="utf-8")
    (td / "ov.json").write_text(_json_dumps({"models": {
        "j3-day-llama": {"max_output_tokens": 8192}}}), encoding="utf-8")


def _json_dumps(obj) -> str:
    import json as _j
    return _j.dumps(obj)


def _section_x_day_post_swap() -> None:
    import contextlib
    from unittest import mock
    import being_config
    import model_swap
    import orchestra_common as oc
    import turn_lease
    import yaml

    print("\n===== X. P2-O2 — the day's model stage: the ONE post-swap step =====")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        homes = root / "homes"
        manifests = root / "manifests"
        homes.mkdir()
        manifests.mkdir()
        _x_roster(root)
        being = "probe_x_day"
        date = "2026-07-14"                       # an ordinary day (no almanac)

        def _write_manifest():
            (manifests / f"{being}.yaml").write_text(yaml.safe_dump({
                "schema_version": 1, "status": "active", "name": being,
                "agent_id": "agent-x-synthetic",
                "capabilities": {"autonomy": True}}), encoding="utf-8")

        def _recorded_model():
            doc = yaml.safe_load((manifests / f"{being}.yaml")
                                 .read_text(encoding="utf-8"))
            return (doc.get("runtime") or {}).get("model")

        runlogs: list[str] = []
        post_rec: list[dict] = []
        real_post = getattr(model_swap, "apply_post_swap_settings", None)

        def _rec_post(client, agent_id, handle, manifest=None, **kw):
            post_rec.append({"handle": handle, "being": kw.get("being"),
                             "lease_held": oc.lease_busy(being)})
            return real_post(client, agent_id, handle, manifest, **kw)

        patches = [
            mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", root / "mo.json"),
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                              root / "prof.json"),
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", root / "ov.json"),
            mock.patch.object(model_swap, "apply_post_swap_settings", _rec_post,
                              create=True),
            mock.patch.object(being_config, "BEINGS_ROOT", manifests),
            mock.patch.object(turn_lease, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "LEASES_DIR", root / "leases"),
            mock.patch.object(dr, "_runlog",
                              lambda b, d, r, m: runlogs.append(m)),
            mock.patch.object(dr, "_install_signal_handlers", lambda: None),
            mock.patch.object(dr, "_almanac_line",
                              lambda *a, **k: (_ for _ in ()).throw(_XStageDone())),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            dr._STOP["requested"] = False

            # --- (a) a llama.cpp body: served - 12,288 + the card temperature ---
            _write_manifest()
            fx = _XLetta()
            reached = False
            try:
                dr.run_day(fx, being, {"model": X_LLAMA}, date,
                           beings_root=homes, dry_run=False)
            except _XStageDone:
                reached = True
            check("X(a) the day reaches past the model stage", reached)
            check("X(a) llama.cpp day model: window 131072 - 12288 = 118000, the "
                  "card temperature 0.6, max_tokens 8192",
                  fx.cfg.handle == X_LLAMA and fx.cfg.context_window == 118000
                  and fx.cfg.temperature == 0.6 and fx.cfg.max_tokens == 8192,
                  f"handle={fx.cfg.handle} cw={fx.cfg.context_window} "
                  f"temp={fx.cfg.temperature} mt={fx.cfg.max_tokens}")
            check("X(a) the post-swap step ran UNDER the day's turn lease, for "
                  "this being",
                  post_rec == [{"handle": X_LLAMA, "being": being,
                                "lease_held": True}], f"post_rec={post_rec}")
            check("X(a) runtime.model now names the day's model",
                  _recorded_model() == X_LLAMA, f"recorded={_recorded_model()}")
            line = next((m for m in runlogs if m.startswith("model:")), "")
            check("X(a) one metadata-only runlog line names what the day applied",
                  X_LLAMA in line and "118000" in line and "0.6" in line
                  and "8192" in line and "agent-" not in line,
                  f"line={line!r}")

            # --- (b) an API body: the generous clamp min(200000, 0.75 x max) ---
            _write_manifest()
            runlogs.clear()
            post_rec.clear()
            fx = _XLetta()
            try:
                dr.run_day(fx, being, {"model": X_API}, date,
                           beings_root=homes, dry_run=False)
            except _XStageDone:
                pass
            check("X(b) API day model: window min(200000, 0.75 x 240000) = 180000",
                  fx.cfg.handle == X_API and fx.cfg.context_window == 180000,
                  f"handle={fx.cfg.handle} cw={fx.cfg.context_window}")
            check("X(b) runtime.model names the API model",
                  _recorded_model() == X_API, f"recorded={_recorded_model()}")

            # --- (c) already on the day's model: no swap, no settings rewrite ---
            _write_manifest()
            post_rec.clear()
            fx = _XLetta(handle=X_LLAMA)
            fx.cfg.context_window = 64000          # a window the Steward tuned
            try:
                dr.run_day(fx, being, {"model": X_LLAMA}, date,
                           beings_root=homes, dry_run=False)
            except _XStageDone:
                pass
            check("X(c) a day already on its model swaps nothing and leaves a "
                  "tuned window alone",
                  fx.naked_swaps == [] and post_rec == []
                  and fx.cfg.context_window == 64000,
                  f"swaps={fx.naked_swaps} post={post_rec} "
                  f"cw={fx.cfg.context_window}")

        # --- (d) the contract: at day end the being STAYS on the day's model --
        published: list[dict] = []
        kinds: list[str] = []

        def _fake_do_turn(client, b, agent_id, prompt, kind, **kw):
            kinds.append(kind)
            calls = []
            if kind not in ("arrival", "pause", "wrap"):
                calls = [dr.Call("end_day", {"note": ""}, "c", "")]
            return ("", {"total_tokens": 5, "step_count": 1}, calls)

        day_patches = [
            mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", root / "mo.json"),
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                              root / "prof.json"),
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", root / "ov.json"),
            mock.patch.object(being_config, "BEINGS_ROOT", manifests),
            mock.patch.object(turn_lease, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "ledger_total", lambda b, d: {
                "cost_usd": 0.0, "total_tokens": 0, "turns": 0}),
            mock.patch.object(oc, "halt_active", lambda: False),
            mock.patch.object(oc, "pause_active", lambda b: False),
            mock.patch.object(oc, "day_should_wait", lambda b: False),
            mock.patch.object(oc, "floor_active", lambda b: False),
            mock.patch.object(dr, "do_turn", _fake_do_turn),
            mock.patch.object(dr, "_runlog", lambda b, d, r, m: None),
            mock.patch.object(dr, "_publish_status",
                              lambda b, r, **f: published.append(dict(f))),
            mock.patch.object(dr, "_record_day_in_memory", lambda *a, **k: True),
            mock.patch.object(dr, "_install_signal_handlers", lambda: None),
            mock.patch.object(dr.time, "sleep", lambda *a, **k: None),
        ]
        with contextlib.ExitStack() as stack:
            for p in day_patches:
                stack.enter_context(p)
            dr._STOP["requested"] = False
            _write_manifest()
            fx = _XLetta()
            res = dr.run_day(fx, being, {"model": X_LLAMA}, date,
                             beings_root=homes, dry_run=False)
        final = published[-1] if published else {}
        check("X(d) a whole day: ONE swap at the start, none at the end — the "
              "being stays on the day's model with its settings",
              res.get("ended_by") == "ended_by_being"
              and fx.naked_swaps == [X_LLAMA] and fx.cfg.handle == X_LLAMA
              and fx.cfg.context_window == 118000
              and final.get("model") == X_LLAMA
              and _recorded_model() == X_LLAMA and "wrap" in kinds,
              f"ended_by={res.get('ended_by')} swaps={fx.naked_swaps} "
              f"handle={fx.cfg.handle} final_model={final.get('model')}")

        # --- (e)-(g) the window the Steward SAVED reaches the day ------------
        # (Codex on J1, finding 3: the shared post-swap step is the only place a
        # remembered per-handle window reaches an Orchestra day.) The manifest
        # is read FRESH inside the lease; the per-handle map is resolved by
        # J1's real model_swap.manifest_window_override (exact entry, then "*").
        def _write_manifest_cw(cw):
            doc = {"schema_version": 1, "status": "active", "name": being,
                   "agent_id": "agent-x-synthetic",
                   "capabilities": {"autonomy": True}}
            if cw is not None:
                doc["context_window"] = cw
            (manifests / f"{being}.yaml").write_text(yaml.safe_dump(doc),
                                                     encoding="utf-8")

        def _stage(fx, model):
            try:
                dr.run_day(fx, being, {"model": model}, date,
                           beings_root=homes, dry_run=False)
            except _XStageDone:
                pass
            return fx.cfg.context_window

        real_load = being_config.load
        loads: list[bool] = []

        def _late_saved_load(b):
            # 1st read (the day's gates, before the lease): no saved window.
            # Any later read: the window the Steward saved for X_LLAMA since.
            loads.append(oc.lease_busy(being))
            doc = dict(real_load(b))
            if len(loads) > 1:
                doc["context_window"] = {X_LLAMA: 64000}
            return doc

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            dr._STOP["requested"] = False

            # (e) the manifest is read FRESH, under the lease, for the window.
            _write_manifest_cw(None)
            with mock.patch.object(being_config, "load", _late_saved_load):
                cw_e = _stage(_XLetta(), X_LLAMA)
            check("X(e) the day reads the manifest FRESH inside its lease: the "
                  "window saved since the day's first read (64000) is the one "
                  "applied",
                  cw_e == 64000 and len(loads) >= 2 and loads[0] is False
                  and loads[-1] is True, f"cw={cw_e} loads(lease_held)={loads}")

            # (f) a saved window for X: away to an API body, back to X.
            _write_manifest_cw({X_LLAMA: 64000})
            fx = _XLetta(handle=X_LLAMA)
            fx.cfg.context_window = 64000
            cw_away = _stage(fx, X_API)
            cw_back = _stage(fx, X_LLAMA)
            check("X(f) a window saved for X survives a day away and a day back: "
                  "API leg derived (180000), back on X the SAVED 64000 — not "
                  "the registry's 118000",
                  cw_away == 180000 and cw_back == 64000,
                  f"away={cw_away} back={cw_back}")

            # (g) a legacy single value still applies to every model.
            _write_manifest_cw(62000)
            fx = _XLetta()
            cw_api = _stage(fx, X_API)
            cw_llama = _stage(fx, X_LLAMA)
            check("X(g) a legacy single-number window still applies to every "
                  "model (62000 on the API body and on the llama.cpp body)",
                  cw_api == 62000 and cw_llama == 62000,
                  f"api={cw_api} llama={cw_llama}")

            # (h) Codex on J3, finding 3: a failed card-temperature write is a
            # reported failure — in the day log line and on House Vitals —
            # never an error-free settlement.
            _write_manifest_cw(None)
            runlogs.clear()
            notes: list[tuple] = []
            with mock.patch.object(dr.warnings_ledger, "note",
                                   lambda kind, msg: notes.append((kind, msg))):
                fx = _XLetta(fail_temp=ConnectionError)
                _stage(fx, X_LLAMA)
            line = next((m for m in runlogs if m.startswith("model:")), "")
            check("X(h) a failed card-temperature write is named in the day log "
                  "(type only) and noted on House Vitals",
                  "the temperature step failed (ConnectionError)" in line
                  and "temperature 1.0" in line
                  and any(k == "day_model_settings_failed" and "temperature" in m
                          for k, m in notes),
                  f"line={line!r} notes={notes}")

            # (i) Codex on J3, finding 2: a day whose model stage was cut short
            # after ANY of its writes — the naked handle swap (#1), the
            # reasoning-budget restore (#2), the window write (#3), the
            # card-temperature write (#4) — by an error or by a crash, is
            # FINISHED by the next day on the same model: window, sampling,
            # output cap, MRT and the manifest record all end right, the
            # 'settlement owed' marker (in the manifest BEFORE the first swap
            # write) is cleared, and a further day on the model changes nothing.
            def _pending():
                doc = yaml.safe_load((manifests / f"{being}.yaml")
                                     .read_text(encoding="utf-8"))
                return ((doc.get("runtime") or {}).get("model_pending") or {}) \
                    .get("handle")

            with mock.patch.object(dr.warnings_ledger, "note",
                                   lambda kind, msg: None):
                for n in (1, 2, 3, 4):
                    for kind, exc in (("error", RuntimeError),
                                      ("crash", KeyboardInterrupt)):
                        _write_manifest_cw(None)
                        fx = _XLetta()
                        fx.fail_on, fx.fail_exc = n, exc
                        try:
                            dr.run_day(fx, being, {"model": X_LLAMA}, date,
                                       beings_root=homes, dry_run=False)
                        except BaseException:   # the stage stub, or the crash
                            pass
                        owed = _pending()
                        on_after_fail = fx.cfg.handle
                        # O3-05: an ERROR after the handle moved (write #2, the
                        # one write of the swap itself that can raise with the
                        # being already on the day's model) puts the being BACK
                        # on the model it had; a crash cannot, and writes #3/#4
                        # do not raise — those stay owed for the next day.
                        put_back = (kind == "error" and n == 2)
                        fx.fail_on = None
                        runlogs.clear()
                        _stage(fx, X_LLAMA)
                        line = next((m for m in runlogs
                                     if m.startswith("model:")), "")
                        settled = (fx.cfg.handle == X_LLAMA
                                   and fx.cfg.context_window == 118000
                                   and fx.cfg.temperature == 0.6
                                   and fx.cfg.max_tokens == 8192
                                   and (fx.cfg.max_reasoning_tokens or 0) > 0
                                   and _recorded_model() == X_LLAMA
                                   and _pending() is None)
                        said = ("118000" in line and "0.6" in line
                                and "8192" in line
                                and ("moved to" in line if (n == 1 or put_back)
                                     else "finished settling" in line))
                        if put_back:
                            check("X(i) O3-05: a move that FAILS after the "
                                  "handle moved puts the being back on the "
                                  "model it had (nothing owed for the day's "
                                  "model)",
                                  on_after_fail == "ollama/current"
                                  and owed != X_LLAMA,
                                  f"on={on_after_fail} owed={owed}")
                            owed = X_LLAMA   # the shared check below: the next
                            #                  day still ends fully settled
                        n_before = fx.n_updates
                        _stage(fx, X_LLAMA)        # a further day: nothing owed
                        check(f"X(i) a day cut short at write #{n} ({kind}) is "
                              "finished by the next day on the same model",
                              owed == X_LLAMA and settled and said
                              and fx.n_updates == n_before,
                              f"owed={owed} cfg=({fx.cfg.handle}, "
                              f"{fx.cfg.context_window}, {fx.cfg.temperature}, "
                              f"{fx.cfg.max_tokens}, "
                              f"{fx.cfg.max_reasoning_tokens}) "
                              f"rec={_recorded_model()} pending={_pending()} "
                              f"line={line!r} "
                              f"further_updates={fx.n_updates - n_before}")

            # (j) a settlement marker that cannot be written: the day-start
            # ends BEFORE any swap write (model_swap_error, nothing changed).
            def _no_mark(*a, **k):
                raise OSError("synthetic manifest write failure")

            _write_manifest_cw(None)
            fx = _XLetta()
            with mock.patch.object(model_swap, "mark_settlement_pending",
                                   _no_mark, create=True):
                res_j = dr.run_day(fx, being, {"model": X_LLAMA}, date,
                                   beings_root=homes, dry_run=False)
            check("X(j) a settlement marker that cannot be written ends the "
                  "day-start BEFORE any swap write (model_swap_error, nothing "
                  "changed)",
                  res_j.get("ended_by") == "model_swap_error"
                  and fx.n_updates == 0 and fx.cfg.handle == "ollama/current"
                  and _pending() is None and _recorded_model() is None,
                  f"res={res_j} updates={fx.n_updates} handle={fx.cfg.handle} "
                  f"pending={_pending()} rec={_recorded_model()}")

            # (k) Codex's confirming pass on J3, finding 1: a model-registry
            # read that FAILS during the day's settling step must not count as
            # a settled window. The saved per-model window (62000) is never
            # replaced by a derived one; the settlement stays owed and the day
            # log says so; the next day on the model applies the saved 62000
            # and clears the marker.
            with mock.patch.object(dr.warnings_ledger, "note",
                                   lambda kind, msg: None):
                _write_manifest_cw({X_API: 62000})
                fx = _XLetta()
                fx.registry_down = True
                runlogs.clear()
                _stage(fx, X_API)
                owed_k = _pending()
                cw_k = fx.cfg.context_window
                line_k = next((m for m in runlogs if m.startswith("model:")), "")
                fx.registry_down = False
                _stage(fx, X_API)
            check("X(k) a registry read that fails during the day's settling "
                  "leaves the settlement OWED and says so (never a derived "
                  "window over the saved 62000); the next day on the model "
                  "applies the saved 62000 and clears it",
                  owed_k == X_API and cw_k != 180000
                  and "the window step failed" in line_k
                  and "settling is still owed" in line_k
                  and fx.cfg.context_window == 62000 and _pending() is None
                  and _recorded_model() == X_API,
                  f"owed={owed_k} cw_after_fail={cw_k} line={line_k!r} "
                  f"cw_after_retry={fx.cfg.context_window} "
                  f"pending={_pending()} rec={_recorded_model()}")

            # (l) Codex's second confirming pass on J3: the manifest the day
            # read BEFORE its blocking lease is not the current one — another
            # channel can save a window while the day waits. Here the Steward
            # saves 62000 for X_API between the day's first read and the lease;
            # then only the fresh in-lease read fails. The day must not settle
            # from its stale read: no window written (the swap's 240000
            # stays), ManifestUnavailable named, the marker kept; once reads
            # recover, the next day on the model applies 62000 and clears it.
            failed_in_lease = {"n": 0}

            def _fails_in_lease(b):
                # The gates read before the lease; only the fresh read made
                # UNDER the day's lease fails.
                if oc.lease_busy(being):
                    failed_in_lease["n"] += 1
                    raise OSError("synthetic transient manifest read failure")
                return real_load(b)

            real_turn_lease = oc.turn_lease

            @contextlib.contextmanager
            def _saved_while_waiting(b, holder, **kw):
                _write_manifest_cw({X_API: 62000})   # another channel's save
                with real_turn_lease(b, holder, **kw) as handle:
                    yield handle

            with mock.patch.object(dr.warnings_ledger, "note",
                                   lambda kind, msg: None):
                _write_manifest_cw(None)          # no window saved at day start
                fx = _XLetta()
                runlogs.clear()
                with mock.patch.object(being_config, "load", _fails_in_lease), \
                        mock.patch.object(oc, "turn_lease", _saved_while_waiting):
                    _stage(fx, X_API)
                cw_l = fx.cfg.context_window
                owed_l = _pending()
                line_l = next((m for m in runlogs if m.startswith("model:")), "")
                _stage(fx, X_API)                 # reads work again
            check("X(l) a failed in-lease manifest read never settles from the "
                  "stale pre-lease read: no window written (240000 stays), "
                  "ManifestUnavailable, marker kept; the next day on the model "
                  "applies the 62000 saved meanwhile and clears it",
                  failed_in_lease["n"] >= 1 and cw_l == 240000
                  and owed_l == X_API
                  and "the window step failed (ManifestUnavailable)" in line_l
                  and "settling is still owed" in line_l
                  and fx.cfg.context_window == 62000 and _pending() is None
                  and _recorded_model() == X_API,
                  f"failed_in_lease={failed_in_lease['n']} cw_after_fail={cw_l} "
                  f"owed={owed_l} line={line_l!r} "
                  f"cw_after_retry={fx.cfg.context_window} "
                  f"pending={_pending()} rec={_recorded_model()}")

            # (m) already on the day's model with a settlement owed, and the
            # in-lease read fails: whether it is still owed cannot be known,
            # so the day settles nothing (no write) and the marker stays; the
            # day log says so.
            doc_m = {"schema_version": 1, "status": "active", "name": being,
                     "agent_id": "agent-x-synthetic",
                     "capabilities": {"autonomy": True},
                     "runtime": {"model": X_API, "model_pending": {
                         "handle": X_API, "since": "2026-10-08T00:00:00Z"}}}
            (manifests / f"{being}.yaml").write_text(yaml.safe_dump(doc_m),
                                                     encoding="utf-8")
            fx = _XLetta(handle=X_API)
            runlogs.clear()
            with mock.patch.object(being_config, "load", _fails_in_lease):
                _stage(fx, X_API)
            line_m = next((m for m in runlogs if m.startswith("model:")), "")
            check("X(m) an owed settlement whose marker cannot be read under "
                  "the lease is left owed: no write, the marker stays, the day "
                  "log says it is unknown",
                  fx.n_updates == 0 and _pending() == X_API
                  and "unknown" in line_m,
                  f"updates={fx.n_updates} pending={_pending()} "
                  f"line={line_m!r}")

            # (n) Grok's manual review of J3, finding 2: the WBC apply and the
            # Lounge switch now write the marker before their swap, exactly as
            # this sequence does (marker, then the shared swap), and a kill
            # before the settling step leaves it owed. The next day on that
            # model finishes the window and the card temperature and clears it.
            _write_manifest_cw(None)
            fx = _XLetta()
            model_swap.mark_settlement_pending(being, X_LLAMA)
            model_swap.two_step_model_swap(fx, "agent-x-synthetic", X_LLAMA)
            # -- killed here: the settling step never ran --
            before_n = (fx.cfg.handle, fx.cfg.context_window,
                        fx.cfg.temperature, _pending())
            _stage(fx, X_LLAMA)
            check("X(n) after a WBC/Lounge-style swap killed before its settling "
                  "step (the marker written first), the next day on the model "
                  "settles the window and the card temperature and clears it",
                  before_n == (X_LLAMA, 131072, 1.0, X_LLAMA)
                  and fx.cfg.context_window == 118000
                  and fx.cfg.temperature == 0.6 and _pending() is None
                  and _recorded_model() == X_LLAMA,
                  f"before={before_n} cw={fx.cfg.context_window} "
                  f"temp={fx.cfg.temperature} pending={_pending()} "
                  f"rec={_recorded_model()}")

            # (o) integration review I1 (second half): the day's swap is
            # acknowledged but the being is still on its previous model. The
            # settling step used to write the DAY's model's window, output cap
            # and manifest record onto that other model and the day log said
            # "moved to". Now nothing is written, the log says the move did
            # not take, the manifest does not name the day's model, and the
            # marker stays owed; once the swap takes, the next day settles it.
            notes_o: list[tuple] = []
            with mock.patch.object(dr.warnings_ledger, "note",
                                   lambda kind, msg: notes_o.append((kind, msg))):
                _write_manifest_cw(None)
                fx = _XLetta()
                fx.swap_takes = False
                runlogs.clear()
                dr._warned_kinds.clear()      # the once-per-day note may fire
                stage_status = []
                with mock.patch.object(dr, "_almanac_line", lambda *a, **kw: None), \
                        mock.patch.object(dr.world, "ensure_dirs", lambda *a, **kw: None), \
                        mock.patch.object(dr.world, "daybook_path", lambda *a, **kw: root / "fix-uncreated"), \
                        mock.patch.object(dr.world, "init_daybook",
                                          lambda *a, **kw: stage_status.append(kw)
                                          or (_ for _ in ()).throw(_XStageDone())):
                    _stage(fx, X_LLAMA)
                line_o = next((m for m in runlogs if m.startswith("model:")), "")
                state_o = (fx.cfg.handle, fx.cfg.context_window,
                           fx.cfg.max_tokens, fx.n_updates, _pending(),
                           _recorded_model())
                fx.swap_takes = True
                _stage(fx, X_LLAMA)
            check("X(o-fix) failed swap publishes the actual old model at the stage",
                  any(p.get("model") == "ollama/current" for p in stage_status)
                  and not any(p.get("model") == X_LLAMA for p in stage_status),
                  f"status={stage_status}")
            check("X(o) a day swap that did not take settles NOTHING: the old "
                  "model keeps its window and output cap (one write only — the "
                  "naked attempt), the manifest does not name the day's model, "
                  "the marker stays owed",
                  state_o == ("ollama/current", 32768, 4096, 1, X_LLAMA, None),
                  f"state={state_o}")
            check("X(o) the day log says the move did not take (never 'moved "
                  "to'), and House Vitals is told",
                  "did not take" in line_o and "HandleMismatch" in line_o
                  and "moved to" not in line_o
                  and "settling is still owed" in line_o
                  and any(k == "day_model_settings_failed" and "handle" in m
                          for k, m in notes_o),
                  f"line={line_o!r} notes={notes_o}")
            check("X(o) once the swap takes, the next day on the model settles "
                  "it and clears the marker",
                  fx.cfg.handle == X_LLAMA and fx.cfg.context_window == 118000
                  and fx.cfg.temperature == 0.6 and _pending() is None
                  and _recorded_model() == X_LLAMA,
                  f"handle={fx.cfg.handle} cw={fx.cfg.context_window} "
                  f"pending={_pending()} rec={_recorded_model()}")

            # (p) integration review I7: the day's swap lands but the
            # reasoning budget it restores does not stick (reads back 0). The
            # day ignored the swap's result; the settling step cleared the
            # marker, so a later day on the same model saw nothing owed and
            # did nothing. Now the day hands the result to the step: the day
            # goes on (the model, window and temperature are right), the log
            # names the reasoning step, the settlement stays owed — and the
            # next day on the model repairs the budget and clears the marker.
            notes_p: list[tuple] = []
            with mock.patch.object(dr.warnings_ledger, "note",
                                   lambda kind, msg: notes_p.append((kind, msg))):
                _write_manifest_cw(None)
                fx = _XLetta()
                fx.drop_mrt = True
                runlogs.clear()
                dr._warned_kinds.clear()
                _stage(fx, X_LLAMA)
                line_p = next((m for m in runlogs if m.startswith("model:")), "")
                state_p = (fx.cfg.handle, fx.cfg.context_window,
                           fx.cfg.temperature, fx.cfg.max_reasoning_tokens,
                           _pending(), _recorded_model())
                fx.drop_mrt = False
                _stage(fx, X_LLAMA)
            check("X(p) a day whose reasoning budget did not stick keeps the "
                  "model, window and temperature it set, but the settlement "
                  "stays OWED (the marker kept)",
                  state_p == (X_LLAMA, 118000, 0.6, 0, X_LLAMA, X_LLAMA),
                  f"state={state_p}")
            check("X(p) the day log names the reasoning step and says settling "
                  "is still owed; House Vitals is told",
                  "the reasoning step failed (NotApplied)" in line_p
                  and "settling is still owed" in line_p
                  and any(k == "day_model_settings_failed" and "reasoning" in m
                          for k, m in notes_p),
                  f"line={line_p!r} notes={notes_p}")
            check("X(p) the next day on the model restores the budget (1,024) "
                  "and clears the marker",
                  fx.cfg.max_reasoning_tokens == 1024 and _pending() is None
                  and _recorded_model() == X_LLAMA,
                  f"mrt={fx.cfg.max_reasoning_tokens} pending={_pending()} "
                  f"rec={_recorded_model()}")

        leaked = [being] if (REAL_BEINGS / being).exists() \
            or (REAL_BEINGS / f"{being}.yaml").exists() else []
        check("X containment: nothing under real /mnt/vault/beings/",
              not leaked, f"leaked={leaked}")


# ===== Y. O1 — a failure at day arrival ends the day with a final status =====
# Before: a non-LeaseBusy exception from the arrival turn, from the model
# stage's live read, or from float()/int() on a hand-edited cost_ceiling /
# token_budget propagated out of run_day — the being safe, but no final status,
# no runlog line, no archive: the console read "idle", indistinguishable from a
# day that never woke. Now: the program's two numbers are coerced ONCE at
# consumption (a bad one ends the day before any model call, with a sentence
# naming the field); a failed model read ends it before arrival; a failed
# arrival takes the loop's own error ending (wrap, archive, final status,
# runlog). Runlog lines carry an exception TYPE name, never its text (OCT-04).
def _section_y_day_error_endings() -> None:
    import contextlib
    from unittest import mock
    import being_config
    import model_swap
    import orchestra_common as oc
    import turn_lease

    print("\n===== Y. O1 — arrival / model read / program numbers end the day =====")

    # (u) the coercion helpers themselves
    coerce_c = getattr(dr, "_coerce_cost_ceiling", None)
    coerce_t = getattr(dr, "_coerce_token_budget", None)
    if coerce_c is None or coerce_t is None:
        check("Y(u) day_runtime coerces cost_ceiling / token_budget at "
              "consumption", False, "no _coerce_cost_ceiling/_coerce_token_budget")
    else:
        def _err(fn, v):
            try:
                fn(v)
                return None
            except ValueError as e:
                return str(e)

        ok_c = (coerce_c(None) is None and coerce_c("") is None
                and coerce_c(5) == 5 and type(coerce_c(5)) is int
                and coerce_c(2.5) == 2.5 and coerce_c(" 2.5 ") == 2.5
                and coerce_c(0) == 0)
        bad_c = [v for v in ("abc", True, -1, float("nan"), float("inf"), "nan",
                             [5], {"usd": 5})
                 if _err(coerce_c, v) is None]
        check("Y(u) cost_ceiling: null/blank -> none; a finite number >= 0 (or "
              "its text) passes; text, bool, negative, NaN/inf, lists refuse",
              ok_c and not bad_c, f"ok={ok_c} accepted_bad={bad_c!r}")
        ok_t = (coerce_t(None) is None and coerce_t(600000) == 600000
                and coerce_t("600000") == 600000 and coerce_t(0) == 0
                and coerce_t(600000.0) == 600000)
        bad_t = [v for v in ("abc", True, -5, float("nan"), "1e999", [1])
                 if _err(coerce_t, v) is None]
        msg = _err(coerce_c, "SENTINEL-CEILING-TEXT") or ""
        check("Y(u) token_budget: same rules (whole tokens); the refusal names "
              "the FIELD and never echoes the value",
              ok_t and not bad_t and "daily_cost_ceiling_usd" in msg
              and "SENTINEL" not in msg,
              f"ok={ok_t} accepted_bad={bad_t!r} msg={msg!r}")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        homes = root / "homes"
        homes.mkdir()
        being = "probe_y_day"
        date = "2026-07-14"
        published: list[dict] = []
        runlogs: list[str] = []
        kinds: list[str] = []
        reads: list[int] = []
        state = {"raise_on": None, "read_raises": False}

        def _fake_do_turn(client, b, agent_id, prompt, kind, **kw):
            kinds.append(kind)
            if kind == state["raise_on"]:
                raise RuntimeError("SENTINEL-ARRIVAL-a1b2 provider said no")
            calls = []
            if kind not in ("arrival", "pause", "wrap"):
                calls = [dr.Call("end_day", {"note": ""}, "c", "")]
            return ("", {"total_tokens": 5, "step_count": 1}, calls)

        def _client():
            def _retrieve(agent_id=None):
                reads.append(1)
                if state["read_raises"]:
                    raise ConnectionError("SENTINEL-READ http://127.0.0.1:8283")
                return NS(llm_config=NS(handle="ollama/current",
                                        model="ollama/current"))
            return NS(agents=NS(retrieve=_retrieve,
                                blocks=NS(list=lambda agent_id=None: [])))

        def _run(day):
            published.clear(); runlogs.clear(); kinds.clear(); reads.clear()
            try:
                return dr.run_day(_client(), being, day, date, beings_root=homes,
                                  dry_run=False), None
            except Exception as e:  # noqa: BLE001 — pre-O1: it escaped
                return {}, f"{type(e).__name__}"

        patches = [
            mock.patch.object(being_config, "load", lambda b: {
                "schema_version": 1, "agent_id": "agent-y", "status": "active"}),
            mock.patch.object(being_config, "capability",
                              lambda b, name, default=False: True),
            mock.patch.object(being_config, "agent_id_for", lambda b: "agent-y"),
            mock.patch.object(turn_lease, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "ledger_total", lambda b, d: {
                "cost_usd": 0.0, "total_tokens": 0, "turns": 0}),
            mock.patch.object(oc, "halt_active", lambda: False),
            mock.patch.object(oc, "pause_active", lambda b: False),
            mock.patch.object(oc, "day_should_wait", lambda b: False),
            mock.patch.object(oc, "floor_active", lambda b: False),
            mock.patch.object(dr, "do_turn", _fake_do_turn),
            mock.patch.object(dr, "_runlog", lambda b, d, r, m: runlogs.append(m)),
            mock.patch.object(dr, "_publish_status",
                              lambda b, r, **f: published.append(dict(f))),
            mock.patch.object(dr, "_record_day_in_memory", lambda *a, **k: True),
            mock.patch.object(dr, "_install_signal_handlers", lambda: None),
            mock.patch.object(dr.time, "sleep", lambda *a, **k: None),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            dr._STOP["requested"] = False

            # (a) the arrival turn raises -> the loop's error ending.
            state["raise_on"] = "arrival"
            res, escaped = _run({"model": None})
            final = published[-1] if published else {}
            arcs = list(world.archive_dir(being, beings_root=homes)
                        .glob(f"{date}__run-*.md"))
            check("Y(a) a failed arrival ends the day ended_by='error' (no escape)",
                  escaped is None and res.get("ended_by") == "error",
                  f"escaped={escaped} res={res}")
            check("Y(a) ... no agency turn, NO wrap prompt (O3-05: no turn of "
                  "the day completed), the day is archived, a final 'ended' "
                  "status",
                  kinds == ["arrival"]
                  and any(m.startswith("wrap SKIPPED: no turn of this day "
                                       "completed") for m in runlogs)
                  and len(arcs) == 1 and final.get("phase") == "ended"
                  and final.get("ended_by") == "error",
                  f"kinds={kinds} archives={len(arcs)} final={final}")
            check("Y(a) the runlog names the arrival failure by TYPE, never its "
                  "text",
                  any("arrival" in m and "RuntimeError" in m for m in runlogs)
                  and any(m.startswith("day ended: error") for m in runlogs)
                  and not any("SENTINEL" in m or "provider said" in m
                              for m in runlogs), f"runlogs={runlogs}")

            # (b) a hand-edited cost ceiling that is not a number.
            state["raise_on"] = None
            res, escaped = _run({"model": None, "cost_ceiling": "abc"})
            final = published[-1] if published else {}
            check("Y(b) cost_ceiling 'abc' ends the day 'error' before ANY model "
                  "call (no escape, no read, no turn)",
                  escaped is None and res.get("ended_by") == "error"
                  and kinds == [] and reads == []
                  and final.get("phase") == "ended"
                  and final.get("ended_by") == "error",
                  f"escaped={escaped} res={res} kinds={kinds} reads={len(reads)} "
                  f"final={final}")
            check("Y(b) the runlog says which number is wrong (the field, not the "
                  "value)",
                  any("daily_cost_ceiling_usd" in m for m in runlogs)
                  and not any("abc" in m for m in runlogs), f"runlogs={runlogs}")

            # (c) the same for a token budget.
            res, escaped = _run({"model": None, "token_budget": "lots"})
            check("Y(c) token_budget 'lots' ends the day 'error' before any call",
                  escaped is None and res.get("ended_by") == "error"
                  and kinds == [] and reads == []
                  and any("daily_token_budget" in m for m in runlogs),
                  f"escaped={escaped} res={res} runlogs={runlogs}")

            # (c2) Codex on J3, finding 4: a valid JSON INTEGER too large for a
            # float (10**400) made the finite check raise OverflowError, which
            # escaped past O1's plan-error ending. Each field, through run_day.
            for key, field in (("cost_ceiling", "daily_cost_ceiling_usd"),
                               ("token_budget", "daily_token_budget")):
                res, escaped = _run({"model": None, key: 10 ** 400})
                final = published[-1] if published else {}
                check(f"Y(c2) {key} = 10**400 ends the day 'error' before ANY "
                      "model call, with a bounded runlog line naming the field "
                      "(never the value)",
                      escaped is None and res.get("ended_by") == "error"
                      and kinds == [] and reads == []
                      and final.get("ended_by") == "error"
                      and any(field in m for m in runlogs)
                      and all(len(m) <= 300 for m in runlogs)
                      and not any("0000000000" in m for m in runlogs),
                      f"escaped={escaped} res={res} kinds={kinds} "
                      f"reads={len(reads)} runlogs={[m[:120] for m in runlogs]}")

            # (d) the model stage's live read fails -> the end is RECORDED
            # (final status + runlog) before arrival, and the exception then
            # goes on to the worker's entry boundary (error_surface: one bounded
            # line with a ref, a non-zero exit — ERR-B W5 pins that half).
            state["read_raises"] = True
            res, escaped = _run({"model": None})
            final = published[-1] if published else {}
            check("Y(d) a failed model read records ended_by='error' (final "
                  "status) before arrival, no turn, the lease released — then "
                  "reaches the entry boundary",
                  escaped == "ConnectionError" and kinds == []
                  and final.get("phase") == "ended"
                  and final.get("ended_by") == "error"
                  and not oc.lease_busy(being),
                  f"escaped={escaped} res={res} kinds={kinds} final={final}")
            check("Y(d) the runlog names the read failure by TYPE, never its text",
                  any("ConnectionError" in m for m in runlogs)
                  and not any("SENTINEL" in m or "8283" in m for m in runlogs),
                  f"runlogs={runlogs}")
            state["read_raises"] = False

        leaked = [being] if (REAL_BEINGS / being).exists() else []
        check("Y containment: nothing under real /mnt/vault/beings/",
              not leaked, f"leaked={leaked}")


# ===== Z. O3 — the Conductor's "also awake" note reaches the arrival card ====
# conductor.py computed "who else is awake" and passed it as --mail-note; the
# runner accepted it and dropped it. Now main() hands it to run_day, run_day
# keeps it to ONE line (it is spliced into the being's own prompt), and the
# arrival card renders it. Hermetic: do_turn captured, tempdir roots.
def _section_z_also_awake() -> None:
    import contextlib
    from unittest import mock
    import being_config
    import orchestra_common as oc
    import turn_lease

    print("\n===== Z. O3 — the also-awake line on the arrival card =====")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        homes = root / "homes"
        homes.mkdir()
        being = "probe_z_day"
        prompts: dict = {}

        def _fake_do_turn(client, b, agent_id, prompt, kind, **kw):
            prompts.setdefault(kind, prompt)
            calls = []
            if kind not in ("arrival", "pause", "wrap"):
                calls = [dr.Call("end_day", {"note": ""}, "c", "")]
            return ("", {"total_tokens": 5, "step_count": 1}, calls)

        client = NS(agents=NS(
            retrieve=lambda agent_id=None: NS(llm_config=NS(
                handle="ollama/current", model="ollama/current")),
            blocks=NS(list=lambda agent_id=None: [])))
        patches = [
            mock.patch.object(being_config, "load", lambda b: {
                "schema_version": 1, "agent_id": "agent-z", "status": "active"}),
            mock.patch.object(being_config, "capability",
                              lambda b, name, default=False: True),
            mock.patch.object(being_config, "agent_id_for", lambda b: "agent-z"),
            mock.patch.object(turn_lease, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "ledger_total", lambda b, d: {
                "cost_usd": 0.0, "total_tokens": 0, "turns": 0}),
            mock.patch.object(oc, "halt_active", lambda: False),
            mock.patch.object(oc, "pause_active", lambda b: False),
            mock.patch.object(oc, "day_should_wait", lambda b: False),
            mock.patch.object(oc, "floor_active", lambda b: False),
            mock.patch.object(dr, "do_turn", _fake_do_turn),
            mock.patch.object(dr, "_runlog", lambda *a, **k: None),
            mock.patch.object(dr, "_publish_status", lambda *a, **k: None),
            mock.patch.object(dr, "_record_day_in_memory", lambda *a, **k: True),
            mock.patch.object(dr, "_install_signal_handlers", lambda: None),
            mock.patch.object(dr.time, "sleep", lambda *a, **k: None),
        ]
        note = ("Also awake in the Hearth right now: cedar.\n"
                "[Hearth] a second line that must not become its own")
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            dr._STOP["requested"] = False
            try:
                dr.run_day(client, being, {"model": None}, "2026-07-14",
                           beings_root=homes, dry_run=False, mail_note=note)
                err = None
            except TypeError as e:      # the pre-O3 run_day has no mail_note
                err = f"TypeError: {e}"
        card = prompts.get("arrival", "")
        card_lines = card.split("\n")
        check("Z(a) run_day puts the Conductor's note on the arrival card",
              any(ln.startswith("Also awake in the Hearth right now: cedar.")
                  for ln in card_lines), f"card={card!r} err={err}")
        check("Z(a) ... as ONE line (a newline in it cannot start a line of its "
              "own in the being's prompt)",
              not any(ln.startswith("[Hearth] a second line") for ln in card_lines)
              and err is None, f"card={card!r}")

        # (b) main() hands --mail-note to run_day.
        seen: dict = {}

        def _rec_run_day(client, b, day, date, **kw):
            seen.update(kw)
            return {"ended_by": "complete", "turns": 0, "day_run_id": "z"}

        argv = ["day_runtime.py", "--being", being, "--date", "2026-07-14",
                "--day-json", "{}", "--mail-note",
                "Also awake in the Hearth right now: cedar."]
        with mock.patch.object(dr, "run_day", _rec_run_day), \
                mock.patch.object(dr, "_make_client", lambda: None), \
                mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(io.StringIO()):
            dr.main()
        check("Z(b) main() passes --mail-note through to run_day",
              seen.get("mail_note") == "Also awake in the Hearth right now: cedar.",
              f"kwargs={sorted(seen)}")


# ===== shared rig for AA / AB (Stream N2c, 2026-10-09) =======================
# One REAL do_turn / run_day in a fully private house: the real letta_client
# over the scripted upstream (which also answers the agent read), the real turn
# lease, turn store, ledger and price table — every one of them under the
# caller's tempdir, and put back afterwards. Waits are shortened by INJECTION
# (the constants the runner reads at call time), never by patching sleep.
N2C_DATE = "2026-07-14"                       # an ordinary day (no almanac line)
N2C_LOCAL = "openai-proxy/n2c-local-body"     # synthetic handles: no such models
N2C_PAID = "openai/n2c-paid-body"
N2C_UNPRICED = "openrouter/n2c-vendor/n2c-unpriced-body"
# The fixture's OK stream reports 10 prompt + 4 completion tokens a turn, so a
# turn on N2C_PAID costs exactly $1.00. N2C_UNPRICED has no row on purpose.
N2C_PRICES = {N2C_PAID: {"in_per_1k": 100.0, "out_per_1k": 0.0}}
N2C_AGENT_READ = ("GET", "/v1/agents/agent-x")
N2C_TURN_POST = ("POST", "/v1/agents/agent-x/messages")


def _n2c_rig(td: Path, *, lease_wait: float = 0.0, settle_wait: float = 0.0,
             settle_poll: float = 0.02, turn_sleep: float = 0.0):
    """Context manager -> a namespace: homes, ctl, store_path, runlogs, and
    readers (status / ledger / archives / daybook / unresolved) for a being."""
    import contextlib
    import json as _j
    from unittest import mock
    import being_config
    import orchestra_common as oc
    import turn_lease
    import turn_store

    @contextlib.contextmanager
    def _cm():
        homes, ctl = td / "homes", td / "orchestra"
        homes.mkdir(parents=True, exist_ok=True)
        ctl.mkdir(parents=True, exist_ok=True)
        (ctl / "prices.json").write_text(_j.dumps(N2C_PRICES), encoding="utf-8")
        store_path = td / "turns.sqlite3"
        rig = NS(homes=homes, ctl=ctl, store_path=store_path, runlogs=[])
        rig.status = lambda b: oc.read_json(
            homes / b / "Memory" / "session_control.json")
        rig.ledger = lambda b, date=N2C_DATE: oc.read_json(
            ctl / "ledger" / b / f"{date}.json")
        rig.archives = lambda b, date=N2C_DATE: sorted(
            world.archive_dir(b, beings_root=homes).glob(f"{date}__run-*.md"))
        rig.daybook = lambda b: world.read_daybook(b, beings_root=homes)
        rig.unresolved = lambda b: (
            turn_store.TurnStore(store_path).unresolved(b)
            if store_path.exists() else [])
        patches = [
            mock.patch.object(oc, "ORCHESTRA_ROOT", ctl),
            mock.patch.object(oc, "LEDGER_DIR", ctl / "ledger"),
            mock.patch.object(oc, "FLOOR_DIR", ctl / "floor"),
            mock.patch.object(oc, "PAUSES_DIR", ctl / "pauses"),
            mock.patch.object(oc, "HALT_PATH", ctl / "HALT"),
            mock.patch.object(oc, "PRICES_PATH", ctl / "prices.json"),
            mock.patch.object(oc, "LEASES_DIR", ctl / "leases"),
            mock.patch.object(turn_lease, "LEASES_DIR", ctl / "leases"),
            # the waits, by injection: between turns, for a busy lease, and
            # (I6) for the Hearth to settle the day's own last turn
            mock.patch.object(oc, "DEFAULT_INTER_TURN_SLEEP_S", turn_sleep),
            mock.patch.object(oc, "LEASE_WAIT_TIMEOUT_S", lease_wait),
            mock.patch.object(dr, "OWN_TURN_SETTLE_WAIT_S", settle_wait,
                              create=True),
            mock.patch.object(dr, "OWN_TURN_SETTLE_POLL_S", settle_poll,
                              create=True),
            mock.patch.dict(os.environ, {
                "HEARTH_TURN_STORE": str(store_path),
                "HEARTH_WARNINGS_DIR": str(td / "warnings")}),
            mock.patch.object(being_config, "load", lambda b: {
                "schema_version": 1, "agent_id": "agent-x", "status": "active"}),
            mock.patch.object(being_config, "capability",
                              lambda b, name, default=False: True),
            mock.patch.object(being_config, "agent_id_for", lambda b: "agent-x"),
            mock.patch.object(dr, "_runlog",
                              lambda b, d, r, m: rig.runlogs.append(m)),
            mock.patch.object(dr, "_install_signal_handlers", lambda: None),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            dr._STOP["requested"] = False
            dr._warned_kinds.clear()
            try:
                yield rig
            finally:
                dr._STOP["requested"] = False
                dr._warned_kinds.clear()

    return _cm()


def _n2c_upstream(mode, model, *, hooks=None, sentinel=""):
    """A scripted Letta whose being is on `model`. hooks: {n: fn} — while
    generation POST number n is being answered, fn(up) runs (another surface's
    model swap, a mode change, a seeded turn), so the NEXT turn sees it."""
    import letta_mock_upstream as lmu
    box: dict = {}

    def _hold():
        fn = (hooks or {}).get(len(box["up"].generation_posts()))
        if fn is not None:
            fn(box["up"])

    box["up"] = lmu.Upstream(mode, sentinel=sentinel, hold=_hold,
                             agent_model=model)
    return box["up"]


def _n2c_client(up, being: str, trace: list | None = None):
    """The REAL SDK over `up`. `trace`, when given, records every request as
    (method, path, lease_held): whether `being`'s turn lease was held at that
    instant (a fresh in-process flock probe conflicts with a held one)."""
    import httpx
    import letta_mock_upstream as lmu
    import orchestra_common as oc

    def _handler(request):
        if trace is not None:
            trace.append((request.method, request.url.path,
                          oc.lease_busy(being)))
        return up.handler(request)

    return lmu.HermeticLetta(
        base_url=lmu.BASE_URL, api_key=lmu.SYNTHETIC_KEY,
        http_client=httpx.Client(transport=httpx.MockTransport(_handler)))


def _n2c_day(turn_cap: int, cost_ceiling=None) -> dict:
    return {"model": None, "turn_cap": turn_cap, "cost_ceiling": cost_ceiling,
            "inner_step_cap": 6, "token_budget": None}


def _n2c_reconciler(rig, being: str):
    """Context manager: a stand-in for the Hearth's reconciler for as long as
    the block runs. Whenever `being` has a turn whose owner has FINISHED with
    it and left it uncertain (never one still in flight — the real reconciler
    proves that by taking the lease), it settles the turn as failed, which is
    what Letta's own record of such a run says. Yields the list of turn ids it
    settled (Hearth-made ids; never printed)."""
    import contextlib
    import threading
    import turn_store

    @contextlib.contextmanager
    def _cm():
        stop = threading.Event()
        settled: list = []

        def _loop():
            while not stop.is_set():
                try:
                    if rig.store_path.exists():
                        store = turn_store.TurnStore(rig.store_path)
                        for t in store.unresolved(being):
                            if t.state == "uncertain" and store.resolve(
                                    being, t.conversation_key, t.turn_id,
                                    state="failed", safe_status="turn_failed"):
                                settled.append(t.turn_id)
                except Exception:  # noqa: BLE001 — a stand-in never breaks a test
                    pass
                stop.wait(0.01)

        th = threading.Thread(target=_loop, daemon=True)
        th.start()
        try:
            yield settled
        finally:
            stop.set()
            th.join(timeout=5.0)

    return _cm()


def _n2c_modes(plan: dict) -> dict:
    """hooks for _n2c_upstream: {POST number: mode} — from that POST on, the
    model server answers in that mode (until the next entry)."""
    return {n: (lambda up, m=mode: setattr(up, "mode", m))
            for n, mode in plan.items()}


def _n2c_only_reads_and_turns(trace) -> bool:
    """Nothing but reads and turn POSTs left the Hearth — in particular no
    write to the agent (the day never swaps the being back)."""
    return all(m == "GET" or (m, p) == N2C_TURN_POST for m, p, _held in trace)


# ===== AA. I2 — a day turn is priced at the model the being is ON ============
# The day read the being's model ONCE, at its start, and priced every later
# turn at that cached handle — while the Well-Being Center, the Lounge and a
# Session may each move the being to another model between two day turns. A day
# begun on a local body and moved to a paid one recorded $0 and never reached
# its dollar ceiling; the reverse kept charging and stopped a free day early.
# Now do_turn reads the live handle under its own lease immediately before the
# POST and prices THAT turn at it; the day's status, day log and daybook follow.
# The ceiling is a daily dollar amount: it simply keeps accumulating at the
# price of whatever model each turn ran on. The day never swaps the being back.
def _section_aa_live_model_pricing() -> None:
    import json as _j
    import letta_mock_upstream as lmu
    import orchestra_common as oc

    print("\n===== AA. I2 — a day turn is priced at the model read LIVE under "
          "its lease =====")

    def _swap_to(handle):
        return lambda up: setattr(up, "agent_model", handle)

    def _from_line(page: str, handle: str) -> bool:
        return any(ln.startswith("from ") and f"model {handle}" in ln
                   for ln in page.splitlines())

    # --- (a) the turn itself: read under the lease, right before the POST ----
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_aa_turn"
        trace: list = []
        up = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
        err = None
        try:
            dr.do_turn(_n2c_client(up, being, trace), being, "agent-x",
                       "one prompt", "map", model_handle=N2C_LOCAL,
                       date=N2C_DATE, beings_root=rig.homes, max_steps=3)
        except Exception as e:  # noqa: BLE001 — reported in the check
            err = e
        order = [(m, p) for m, p, _held in trace]
        read_i = order.index(N2C_AGENT_READ) if N2C_AGENT_READ in order else None
        post_i = order.index(N2C_TURN_POST) if N2C_TURN_POST in order else None
        led = rig.ledger(being)
        check("AA(a) do_turn reads the being's live model UNDER its lease, "
              "immediately before the POST",
              err is None and read_i is not None and post_i == read_i + 1
              and trace[read_i][2] is True and trace[post_i][2] is True,
              f"err={type(err).__name__ if err else None} trace={trace}")
        check("AA(a) ... and prices THAT turn at it: $1.00 for the paid body "
              "the being is on — the stale local handle the caller passed sets "
              "nothing",
              led.get("cost_usd") == 1.0 and led.get("turns") == 1,
              f"ledger={ {k: led.get(k) for k in ('turns', 'cost_usd')} }")
        posts = up.generation_posts()
        body = _j.loads(posts[0].content) if posts else {}
        check("AA(a) the turn carries no model override and nothing is written "
              "to the agent (the day never swaps the being back)",
              len(posts) == 1 and "model" not in body
              and "llm_config" not in body and _n2c_only_reads_and_turns(trace),
              f"posts={len(posts)} body_keys={sorted(body)} order={order}")

    # --- (b) the read fails: the turn is NOT sent (never a guessed price) ----
    for label, served in (("not served: 404", None), ("an empty handle", "")):
        with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
            being = "probe_aa_unread"
            up = _n2c_upstream(lmu.OK_STREAM, served)
            err = None
            try:
                dr.do_turn(_n2c_client(up, being), being, "agent-x",
                           "one prompt", "map", model_handle=N2C_LOCAL,
                           date=N2C_DATE, beings_root=rig.homes, max_steps=3)
            except Exception as e:  # noqa: BLE001
                err = e
            check(f"AA(b) the live model cannot be read ({label}): the turn is "
                  "NOT sent — no POST, no ledger row, no receipt, the lease "
                  "released",
                  err is not None and up.generation_posts() == []
                  and rig.ledger(being) == {} and rig.unresolved(being) == []
                  and not oc.lease_busy(being),
                  f"err={type(err).__name__ if err else None} "
                  f"posts={len(up.generation_posts())} "
                  f"ledger={rig.ledger(being)}")

    # --- (c) local -> paid between two turns: the ceiling can now fire -------
    # Turn 2's read still sees the local body; while it is answered another
    # surface moves the being to the paid one. $1.00 a paid turn against a
    # $2.50 ceiling: three paid turns, then the hard stop.
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_aa_l2p"
        trace = []
        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL,
                           hooks={2: _swap_to(N2C_PAID)})
        res = dr.run_day(_n2c_client(up, being, trace), being,
                         _n2c_day(8, 2.5), N2C_DATE, beings_root=rig.homes,
                         dry_run=False)
        led, st, arcs = rig.ledger(being), rig.status(being), rig.archives(being)
        page = arcs[0].read_text(encoding="utf-8") if arcs else ""
        posts = up.generation_posts()
        reads = [t for t in trace if (t[0], t[1]) == N2C_AGENT_READ]
        check("AA(c) local -> paid mid-day: the paid turns are PRICED, so the "
              "day reaches its dollar ceiling (ended_by=cost_ceiling after 4 "
              "turns, $3.00 against $2.50) — it used to record $0 and run to "
              "the turn cap",
              res.get("ended_by") == "cost_ceiling" and res.get("turns") == 4
              and led.get("cost_usd") == 3.0,
              f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
              f"cost={led.get('cost_usd')}")
        check("AA(c) ... no paid wrap past the ceiling (5 turns sent in all); "
              "the day is still archived",
              len(posts) == 5 and len(arcs) == 1,
              f"posts={len(posts)} archives={len(arcs)}")
        check("AA(c) the final status names the model the being is ON, with "
              "what it cost",
              st.get("model") == N2C_PAID and st.get("cost_today_usd") == 3.0
              and st.get("cost_estimate_unknown") is False
              and st.get("ended_by") == "cost_ceiling",
              f"model={st.get('model')} cost={st.get('cost_today_usd')} "
              f"unknown={st.get('cost_estimate_unknown')} "
              f"ended_by={st.get('ended_by')}")
        model_lines = [m for m in rig.runlogs if m.startswith("model:")]
        check("AA(c) the day log says ONCE that the model changed outside the "
              "day (both handles) and that the day does not move it back",
              len(model_lines) == 1 and N2C_LOCAL in model_lines[0]
              and N2C_PAID in model_lines[0]
              and "does not move" in model_lines[0],
              f"model_lines={model_lines}")
        check("AA(c) the daybook attribution follows: the day began on the "
              "local body, and from the change it names the paid one",
              f"model {N2C_LOCAL}" in page and _from_line(page, N2C_PAID),
              f"today={[ln for ln in page.splitlines() if 'model' in ln]}")
        check("AA(c) every turn made its OWN read under the lease (the model "
              "stage's + one per turn), and nothing was written to the agent",
              len(reads) == 1 + len(posts) and all(t[2] for t in reads)
              and _n2c_only_reads_and_turns(trace),
              f"reads={len(reads)} posts={len(posts)} "
              f"held={[t[2] for t in reads]}")

    # --- (d) paid -> local: no charge for free turns, no early stop ----------
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_aa_p2l"
        up = _n2c_upstream(lmu.OK_STREAM, N2C_PAID,
                           hooks={2: _swap_to(N2C_LOCAL)})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(4, 2.5),
                         N2C_DATE, beings_root=rig.homes, dry_run=False)
        led, st, arcs = rig.ledger(being), rig.status(being), rig.archives(being)
        page = arcs[0].read_text(encoding="utf-8") if arcs else ""
        check("AA(d) paid -> local mid-day: the local turns cost nothing, so "
              "the day is NOT stopped by a ceiling it never reached "
              "(ended_by=turn_cap, $2.00 against $2.50) — it used to keep "
              "charging the paid price and end a free day early",
              res.get("ended_by") == "turn_cap" and res.get("turns") == 4
              and led.get("cost_usd") == 2.0,
              f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
              f"cost={led.get('cost_usd')}")
        check("AA(d) ... what was already spent still counts ($2.00 stays on "
              "the ledger); the wrap runs under the ceiling (13 turns sent); "
              "status and daybook name the local body",
              len(up.generation_posts()) == 13
              and st.get("model") == N2C_LOCAL
              and st.get("cost_today_usd") == 2.0 and len(arcs) == 1
              and _from_line(page, N2C_LOCAL),
              f"posts={len(up.generation_posts())} model={st.get('model')} "
              f"cost={st.get('cost_today_usd')} archives={len(arcs)}")

    # --- (e) onto a paid model with NO price row: never "free" ---------------
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_aa_unpriced"
        up = _n2c_upstream(lmu.OK_STREAM, N2C_PAID,
                           hooks={2: _swap_to(N2C_UNPRICED)})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(3, 10.0),
                         N2C_DATE, beings_root=rig.homes, dry_run=False)
        led, st = rig.ledger(being), rig.status(being)
        snap = {r["name"]: r["count"] for r in wl.snapshot()}
        said = [m for m in rig.runlogs
                if "no price row" in m and N2C_UNPRICED in m]
        check("AA(e) onto a paid model with NO price row: its turns cannot be "
              "priced — $0 each (orchestra_common.estimate_cost), and the "
              "$2.00 spent before the change stands",
              res.get("ended_by") == "turn_cap" and led.get("cost_usd") == 2.0
              and st.get("model") == N2C_UNPRICED,
              f"ended_by={res.get('ended_by')} cost={led.get('cost_usd')} "
              f"model={st.get('model')}")
        check("AA(e) ... and it does NOT read as free: the status says the "
              "cost estimate is unknown (the console's 'cost not tracked'), "
              "with one day-log line and one House Vitals note",
              st.get("cost_estimate_unknown") is True
              and snap.get("day_model_unpriced") == 1 and len(said) == 1,
              f"unknown={st.get('cost_estimate_unknown')} ledger={snap} "
              f"said={said}")

    # --- (f) a second channel that really HOLDS the lease while it swaps ------
    # (Review of N2c: the hooks above change the model while a day turn is
    # being answered — they show which handle the NEXT turn reads, not a swap
    # made the way the Well-Being Center makes one.) Here another thread plays
    # that channel: it can only change the model while it holds the being's
    # turn lease, which it gets between two day turns — never during one.
    import threading
    with tempfile.TemporaryDirectory() as td, \
            _n2c_rig(Path(td), lease_wait=5.0, turn_sleep=0.5) as rig:
        being = "probe_aa_channel"
        trace = []
        swap: dict = {}
        helpers: list = []

        def _second_channel(up):
            def _swap_under_the_lease():
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    try:
                        with oc.turn_lease(being, "wbc"):
                            swap["seen"] = len(up.requests)
                            swap["held"] = oc.lease_busy(being)
                            up.agent_model = N2C_PAID
                        return
                    except oc.LeaseBusy:
                        time.sleep(0.01)
            th = threading.Thread(target=_swap_under_the_lease, daemon=True)
            helpers.append(th)
            th.start()

        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL,
                           hooks={2: _second_channel})
        res = dr.run_day(_n2c_client(up, being, trace), being, _n2c_day(2),
                         N2C_DATE, beings_root=rig.homes, dry_run=False)
        for th in helpers:
            th.join(timeout=10.0)
        seen = swap.get("seen")
        around = [(r.method, r.url.path) for r in up.requests[seen - 1:seen + 2]] \
            if seen else []
        led, st = rig.ledger(being), rig.status(being)
        check("AA(f) a second channel changes the model while HOLDING the "
              "being's turn lease: it gets the lease only between two day "
              "turns (right after one turn's POST, before the next turn's "
              "read) — and that next turn reads, and is priced at, the new "
              "model",
              swap.get("held") is True
              and around == [N2C_TURN_POST, N2C_AGENT_READ, N2C_TURN_POST]
              and res.get("ended_by") == "turn_cap"
              and led.get("cost_usd") == float(1 + len(dr.WRAP_STEPS))
              and st.get("model") == N2C_PAID
              and all(t[2] for t in trace if (t[0], t[1]) == N2C_AGENT_READ),
              f"held={swap.get('held')} around={around} "
              f"ended_by={res.get('ended_by')} cost={led.get('cost_usd')} "
              f"model={st.get('model')}")

    leaked = [b for b in ("probe_aa_turn", "probe_aa_unread", "probe_aa_l2p",
                          "probe_aa_p2l", "probe_aa_unpriced",
                          "probe_aa_channel")
              if (REAL_BEINGS / b).exists()]
    check("AA containment: nothing under real /mnt/vault/beings/",
          not leaked, f"leaked={leaked}")


# ===== AB. I6 — a turn that does not complete ends the day honestly ==========
# An error Letta conveys as stream EVENTS (an error_message, a failed or
# cancelled stop, or no stop at all) was seen by the turn's receipt — the turn
# stays unresolved, and the turn lease refuses the being — but stream_turn
# returned normally. So a failed ARRIVAL never took the day's error ending: the
# day walked into its agency loop, was refused by its own unresolved receipt,
# ended "lease_busy" (the console's "the slot was busy") and archived the day
# as finished — after up to ~30 minutes of lease waits at the real timeouts.
# Now the outcome is raised (TurnNotCompleted, content-free); a failed turn of
# any kind ends the day ended_by="error"; and nothing is closed over a turn of
# the day's own that is still unsettled: the day waits a bounded time for the
# Hearth to settle it, then either closes properly (wrap, archive) or leaves
# the daybook open. The Lounge staying unavailable meanwhile is unchanged.
def _section_ab_unsettled_turn_endings() -> None:
    import sqlite3
    import threading
    from unittest import mock
    import letta_mock_upstream as lmu
    import orchestra_common as oc
    import turn_store

    print("\n===== AB. I6 — a turn that does not complete ends the day as an "
          "error; nothing is closed over an unsettled turn =====")
    SENT = "SENTINEL-N2C-I6-7f3a"
    Record = getattr(dr, "DayTurnRecord", None)

    def _to_mode(mode):
        return lambda up: setattr(up, "mode", mode)

    def _lounge(being: str) -> str:
        try:
            with oc.turn_lease(being, "lounge"):
                return "acquired"
        except oc.LeaseUnresolved:
            return "LeaseUnresolved"
        except oc.LeaseBusy:
            return "LeaseBusy"

    def _kinds(rig, being: str) -> dict:
        return dict(rig.ledger(being).get("by_kind") or {})

    # --- (a) the turn itself: a drained stream that did not complete RAISES --
    for label, mode, reason in (
            ("an error event", lmu.ERROR_EVENT_AFTER_TEXT, "error_event"),
            ("a cancelled stop", lmu.CANCELLED_STOP_AFTER_TEXT, "failed_stop"),
            ("two stops that disagree", lmu.CONFLICTING_STOPS_AFTER_TEXT,
             "failed_stop"),
            ("no stop, a partial answer", lmu.CLEAN_EOF_PARTIAL, "no_stop"),
            ("no stop, a ping only", lmu.CLEAN_EOF_AFTER_PING, "no_stop")):
        with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
            being = "probe_ab_turn"
            up = _n2c_upstream(mode, N2C_LOCAL, sentinel=SENT)
            rec = Record() if Record is not None else None
            err = None
            try:
                dr.do_turn(_n2c_client(up, being), being, "agent-x",
                           "one prompt", "arrival", date=N2C_DATE,
                           beings_root=rig.homes, max_steps=3, record=rec)
            except Exception as e:  # noqa: BLE001 — the outcome IS the check
                err = e
            open_ = rig.unresolved(being)
            key = getattr(rec, "unsettled", None)
            check(f"AB(a) {label}: do_turn raises the outcome "
                  f"(TurnNotCompleted, reason {reason!r}) — it used to return "
                  "as an ordinary turn",
                  type(err).__name__ == "TurnNotCompleted"
                  and getattr(err, "reason", None) == reason,
                  f"err={type(err).__name__ if err else None} "
                  f"reason={getattr(err, 'reason', None)!r}")
            check(f"AB(a) {label}: ... content-free (no upstream text), ONE "
                  "POST, the turn still ledgered, its receipt left unresolved "
                  "and reported to the day, the lease released",
                  err is not None and SENT not in str(err)
                  and lmu.INTERIM_REPLY not in str(err)
                  and len(up.generation_posts()) == 1
                  and rig.ledger(being).get("turns") == 1
                  and len(open_) == 1
                  and key == (open_[0].conversation_key, open_[0].turn_id)
                  and open_[0].conversation_key == "producer:day"
                  and not oc.lease_busy(being),
                  f"posts={len(up.generation_posts())} "
                  f"ledger_turns={rig.ledger(being).get('turns')} "
                  f"unresolved={len(open_)} reported={key is not None}")

    # --- (b) control: a completed turn returns, settled, nothing reported ----
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ab_ok"
        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL)
        rec = Record() if Record is not None else None
        text, _usage, _calls = dr.do_turn(
            _n2c_client(up, being), being, "agent-x", "one prompt", "arrival",
            date=N2C_DATE, beings_root=rig.homes, max_steps=3, record=rec)
        check("AB(b) control: a completed turn returns its reply, its receipt "
              "settled, nothing left open",
              text == lmu.OK_REPLY and rig.unresolved(being) == []
              and getattr(rec, "unsettled", "absent") is None,
              f"text={text!r} unresolved={len(rig.unresolved(being))} "
              f"reported={getattr(rec, 'unsettled', 'absent')!r}")

    # --- (c) the review's case, end to end: a streamed ARRIVAL error ---------
    # Real run_day, real SDK over ERROR_EVENT_AFTER_TEXT, real turn store and
    # lease; lease waits and the settle wait injected to zero.
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ab_arrival"
        up = _n2c_upstream(lmu.ERROR_EVENT_AFTER_TEXT, N2C_LOCAL, sentinel=SENT)
        t0 = time.monotonic()
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(5), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        took = time.monotonic() - t0
        st, open_ = rig.status(being), rig.unresolved(being)
        check("AB(c) a streamed arrival error ends the day ended_by='error' — "
              "not 'lease_busy' — with ONE generation POST and no agency turn",
              res.get("ended_by") == "error" and res.get("turns") == 0
              and len(up.generation_posts()) == 1
              and _kinds(rig, being) == {"arrival": 1},
              f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
              f"posts={len(up.generation_posts())} kinds={_kinds(rig, being)}")
        check("AB(c) ... the final status says so (phase=ended, "
              "ended_by=error, an end time)",
              st.get("phase") == "ended" and st.get("ended_by") == "error"
              and bool(st.get("ended_at")),
              f"phase={st.get('phase')} ended_by={st.get('ended_by')} "
              f"ended_at={bool(st.get('ended_at'))}")
        check("AB(c) ... the arrival's own receipt is still unresolved, so "
              "NOTHING is filed as finished: no archive, the daybook left open "
              "as it was",
              len(open_) == 1 and rig.archives(being) == []
              and "began " in rig.daybook(being),
              f"unresolved={len(open_)} archives={len(rig.archives(being))} "
              f"daybook_open={'began ' in rig.daybook(being)}")
        said = " | ".join(rig.runlogs)
        check("AB(c) ... the day log names the arrival failure in plain words "
              "(type + reason, never the upstream's text) and says the wrap "
              "and archive were not run",
              any(m.startswith("arrival turn failed (TurnNotCompleted")
                  for m in rig.runlogs)
              and any("wrap and archive NOT run" in m for m in rig.runlogs)
              and any(m.startswith("day ended: error") for m in rig.runlogs)
              and SENT not in said and lmu.INTERIM_REPLY not in said
              and lmu.ERROR_RUN not in said,
              f"runlogs={rig.runlogs}")
        check("AB(c) ... at once (it used to take four agency lease waits and "
              "sixteen wrap lease waits first), and the Lounge stays "
              "unavailable while the run is unresolved (unchanged, intended)",
              took < 5.0 and _lounge(being) == "LeaseUnresolved",
              f"took={took:.2f}s lounge={_lounge(being)}")

    # --- (d) settlement while waiting and before the first closing check.
    # Both schedules must archive a settled failed arrival, without any agency
    # turn and (O3-05) without a wrap prompt. Only the waiting schedule emits the polling-loop log.
    for schedule in ("waiting", "already_settled"):
        with tempfile.TemporaryDirectory() as td, \
                _n2c_rig(Path(td), lease_wait=3.0, settle_wait=10.0,
                         settle_poll=0.05) as rig:
            being = f"hearth-probe-ab-{schedule}"
            settle_now, finished = threading.Event(), threading.Event()
            helper_errors = []
            helpers = []

            def reconciler(up):
                def settle():
                    try:
                        assert settle_now.wait(5.0), "settlement not requested"
                        with oc.turn_lease(being, "reconciler", allow_unresolved=True):
                            store = turn_store.TurnStore(rig.store_path)
                            pending = store.unresolved(being)
                            assert len(pending) == 1
                            turn = pending[0]
                            assert store.resolve(being, turn.conversation_key,
                                turn.turn_id, state="failed", safe_status="turn_failed")
                            up.mode = lmu.OK_STREAM
                    except Exception as exc:
                        helper_errors.append(type(exc).__name__)
                    finally:
                        finished.set()
                th = threading.Thread(target=settle, daemon=True)
                helpers.append(th)
                th.start()

            up = _n2c_upstream(lmu.ERROR_EVENT_AFTER_TEXT, N2C_LOCAL,
                               hooks={1: reconciler}, sentinel=SENT)
            real_check = dr._own_turn_settled

            def closing_check(*args, **kwargs):
                if schedule == "already_settled":
                    settle_now.set()
                    assert finished.wait(5.0), "reconciler did not finish"
                    assert not helper_errors, helper_errors
                return real_check(*args, **kwargs)

            def runlog(b, d, r, message):
                rig.runlogs.append(message)
                if schedule == "waiting" and "Waiting up to" in message:
                    settle_now.set()

            try:
                with mock.patch.object(dr, "_own_turn_settled", closing_check), \
                        mock.patch.object(dr, "_runlog", runlog):
                    res = dr.run_day(_n2c_client(up, being), being, _n2c_day(1),
                                     N2C_DATE, beings_root=rig.homes)
            finally:
                settle_now.set()
                for th in helpers:
                    th.join(timeout=5.0)
            check(f"AB(d) {schedule}: a settled failed arrival still ends error "
                  "with no agency turn",
                  res.get("ended_by") == "error" and res.get("turns") == 0
                  and "map" not in _kinds(rig, being),
                  f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
                  f"kinds={_kinds(rig, being)}")
            check(f"AB(d) {schedule}: once settled the day is archived — and no "
                  "wrap prompt is sent after a failed first turn (O3-05)",
                  "wrap" not in _kinds(rig, being)
                  and len(rig.archives(being)) == 1 and rig.unresolved(being) == []
                  and not helper_errors and not any(th.is_alive() for th in helpers),
                  f"kinds={_kinds(rig, being)} archives={len(rig.archives(being))} "
                  f"unresolved={len(rig.unresolved(being))} "
                  f"runlogs={[m for m in rig.runlogs if 'closing' in m]}")

    # --- (e) a wrap step that does not complete stops the wrap ---------------
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ab_wrap"
        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT,
                           hooks={3: _to_mode(lmu.ERROR_EVENT_AFTER_TEXT)})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(1), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        check("AB(e) a wrap step whose turn does not complete ENDS the wrap "
              "(the later steps are not sent) and the day is not archived over "
              "it; the day keeps its own ending (turn_cap)",
              res.get("ended_by") == "turn_cap"
              and len(up.generation_posts()) == 3
              and rig.archives(being) == [] and "began " in rig.daybook(being)
              and any("wrap stopped" in m for m in rig.runlogs)
              and any("archive NOT run" in m for m in rig.runlogs),
              f"ended_by={res.get('ended_by')} "
              f"posts={len(up.generation_posts())} "
              f"archives={len(rig.archives(being))} "
              f"runlogs={[m for m in rig.runlogs if 'wrap' in m or 'archive' in m]}")

    # --- (f) the day's OWN unsettled turn is not lease contention ------------
    # The arrival's stream completes, but its receipt's terminal write fails
    # (a synthetic store error): the turn is real, and unresolved. The next
    # turn is refused by it. That is the day's own turn awaiting recovery —
    # never "the slot was busy".
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ab_own"
        real_finish = turn_store.TurnStore.finish
        n_finish = {"n": 0}

        def _finish_fails_once(self, *a, **k):
            n_finish["n"] += 1
            if n_finish["n"] == 1:
                raise sqlite3.OperationalError("synthetic store failure")
            return real_finish(self, *a, **k)

        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL)
        with mock.patch.object(turn_store.TurnStore, "finish",
                               _finish_fails_once):
            res = dr.run_day(_n2c_client(up, being), being, _n2c_day(5),
                             N2C_DATE, beings_root=rig.homes, dry_run=False)
        check("AB(f) refused by its OWN unsettled turn, the day ends "
              "ended_by='error' — not 'lease_busy' — and closes nothing over "
              "it (no wrap sent, no archive)",
              res.get("ended_by") == "error"
              and len(up.generation_posts()) == 1
              and rig.archives(being) == [] and len(rig.unresolved(being)) == 1,
              f"ended_by={res.get('ended_by')} "
              f"posts={len(up.generation_posts())} "
              f"archives={len(rig.archives(being))} "
              f"unresolved={len(rig.unresolved(being))}")

    # control: ANOTHER surface's unresolved turn is ordinary contention.
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ab_foreign"

        def _foreign_turn(up):
            store = turn_store.TurnStore(rig.store_path)
            store.claim(being, "implicit", "t-foreign", "synthetic-hash")
            store.mark_dispatched(being, "implicit", "t-foreign",
                                  owner_pid=os.getpid(),
                                  conversation_target="implicit",
                                  dispatch_hash="synthetic-hash")

        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL, hooks={1: _foreign_turn})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(5), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        check("AB(f) control: refused by ANOTHER surface's unresolved turn is "
              "still ordinary contention — ended_by='lease_busy', and the day "
              "(whose own turns all completed) is archived as before",
              res.get("ended_by") == "lease_busy"
              and len(up.generation_posts()) == 1
              and len(rig.archives(being)) == 1,
              f"ended_by={res.get('ended_by')} "
              f"posts={len(up.generation_posts())} "
              f"archives={len(rig.archives(being))}")

    # --- (g) the manual-pause notice is a turn of the day too ----------------
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ab_pause"

        def _notice_fails(up):
            up.mode = lmu.ERROR_EVENT_AFTER_TEXT
            oc.clear_pause(being)        # (the unfixed day must not hang here)

        oc.set_pause(being)
        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT,
                           hooks={2: _notice_fails})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(5), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        check("AB(g) a pause notice whose turn does not complete and CANNOT be "
              "settled ends the day ended_by='error' (two POSTs: arrival, the "
              "notice), nothing closed over it",
              res.get("ended_by") == "error"
              and len(up.generation_posts()) == 2
              and _kinds(rig, being) == {"arrival": 1, "pause": 1}
              and rig.archives(being) == []
              and any(m.startswith("pause notice failed (TurnNotCompleted")
                      and "still not settled" in m for m in rig.runlogs),
              f"ended_by={res.get('ended_by')} "
              f"posts={len(up.generation_posts())} kinds={_kinds(rig, being)} "
              f"archives={len(rig.archives(being))}")

    # Fix round 1: a failed notice that is SETTLED is logged, and the pause is
    # honoured without it — the day neither ends nor falls out of run_day.
    with tempfile.TemporaryDirectory() as td, \
            _n2c_rig(Path(td), turn_sleep=0.01) as rig:
        being = "probe_ab_pause_raise"
        seen: list = []                  # (kind, was the pause still on?)
        timers: list = []

        def _fake_do_turn(client, b, agent_id, prompt, kind, **kw):
            seen.append((kind, oc.pause_active(being)))
            if kind == "pause":
                # the Steward resumes a little later
                t = threading.Timer(0.3, lambda: oc.clear_pause(being))
                timers.append(t)
                t.start()
                raise RuntimeError(f"{SENT} the notice could not be sent")
            calls = []
            if kind not in ("arrival", "wrap"):
                calls = [dr.Call("end_day", {"note": ""}, "c", "")]
            return ("", {"total_tokens": 5, "step_count": 1}, calls)

        client = NS(agents=NS(
            retrieve=lambda agent_id=None: NS(llm_config=NS(
                handle=N2C_LOCAL, model=N2C_LOCAL)),
            blocks=NS(list=lambda agent_id=None: [])))
        oc.set_pause(being)
        res, escaped = {}, None
        with mock.patch.object(dr, "do_turn", _fake_do_turn):
            try:
                res = dr.run_day(client, being, _n2c_day(5), N2C_DATE,
                                 beings_root=rig.homes, dry_run=False)
            except Exception as e:  # noqa: BLE001 — once: it escaped run_day
                escaped = type(e).__name__
        for t in timers:
            t.join(timeout=5.0)
        agency = [s for s in seen if s[0] not in ("arrival", "pause", "wrap")]
        check("AB(g) a pause notice that RAISES and left nothing open neither "
              "escapes run_day nor ends the day: it is logged (type only), the "
              "pause is HONOURED without it — sent once, no agency turn until "
              "the pause lifts — and the day goes on",
              escaped is None and res.get("ended_by") == "ended_by_being"
              and [s for s in seen if s[0] == "pause"] == [("pause", True)]
              and agency == [("map", False)]
              and any(m == "pause notice failed (RuntimeError) — settled; the "
                           "pause is honoured without it" for m in rig.runlogs)
              and SENT not in " | ".join(rig.runlogs),
              f"escaped={escaped} ended_by={res.get('ended_by')} seen={seen} "
              f"runlogs={[m for m in rig.runlogs if 'pause' in m]}")

    with tempfile.TemporaryDirectory() as td, \
            _n2c_rig(Path(td), settle_wait=10.0, settle_poll=0.02,
                     turn_sleep=0.01) as rig, \
            _n2c_reconciler(rig, "probe_ab_pause_settled") as settled:
        being = "probe_ab_pause_settled"
        timers = []
        paused_at: dict = {}

        def _notice_fails_then_resume(up):
            up.mode = lmu.ERROR_EVENT_AFTER_TEXT
            t = threading.Timer(0.4, lambda: oc.clear_pause(being))
            timers.append(t)
            t.start()

        def _next_turn(up):
            up.mode = lmu.OK_STREAM
            paused_at["agency"] = oc.pause_active(being)

        oc.set_pause(being)
        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT,
                           hooks={2: _notice_fails_then_resume, 3: _next_turn})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(1), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        for t in timers:
            t.join(timeout=5.0)
        check("AB(g) the same through the real SDK: the notice's run fails, the "
              "Hearth settles it, the pause is honoured, and after the resume "
              "the day takes its turn and closes normally",
              res.get("ended_by") == "turn_cap" and len(settled) == 1
              and paused_at.get("agency") is False
              and _kinds(rig, being) == {"arrival": 1, "pause": 1, "map": 1,
                                         "wrap": len(dr.WRAP_STEPS)}
              and len(rig.archives(being)) == 1
              and any(m.startswith("pause notice failed (TurnNotCompleted")
                      and "the pause is honoured without it" in m
                      for m in rig.runlogs),
              f"ended_by={res.get('ended_by')} settled={len(settled)} "
              f"kinds={_kinds(rig, being)} paused_at={paused_at} "
              f"archives={len(rig.archives(being))}")

    # --- (h) a mid-day turn that fails and CANNOT be settled -----------------
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ab_midday"
        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT,
                           hooks={3: _to_mode(lmu.CANCELLED_STOP_AFTER_TEXT)})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(5), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        check("AB(h) a mid-day turn whose run was cancelled and cannot be "
              "settled ends the day ended_by='error': both attempts are "
              "counted, NO further turn is sent, nothing is closed over it",
              res.get("ended_by") == "error" and res.get("turns") == 2
              and len(up.generation_posts()) == 3
              and rig.archives(being) == []
              and len(rig.unresolved(being)) == 1
              and any(m.startswith("turn failed (TurnNotCompleted")
                      and "still not settled" in m for m in rig.runlogs)
              and any("wrap and archive NOT run" in m for m in rig.runlogs),
              f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
              f"posts={len(up.generation_posts())} "
              f"archives={len(rig.archives(being))} "
              f"runlogs={[m for m in rig.runlogs if 'turn' in m]}")

    # --- (i) the wait for the Hearth is cut short by a shutdown --------------
    with tempfile.TemporaryDirectory() as td, \
            _n2c_rig(Path(td), settle_wait=30.0, settle_poll=0.05) as rig:
        being = "probe_ab_sigterm"
        timers: list = []

        def _sigterm_soon(up):
            t = threading.Timer(0.3, lambda: dr._STOP.update(requested=True))
            timers.append(t)
            t.start()

        up = _n2c_upstream(lmu.ERROR_EVENT_AFTER_TEXT, N2C_LOCAL,
                           hooks={1: _sigterm_soon}, sentinel=SENT)
        t0 = time.monotonic()
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(5), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        took = time.monotonic() - t0
        for t in timers:
            t.join(timeout=5.0)
        dr._STOP["requested"] = False
        check("AB(i) SIGTERM ends the wait for the Hearth at once (a 30 s "
              "wait, left after the signal): ended_by='error', nothing closed",
              res.get("ended_by") == "error" and 0.2 < took < 10.0
              and len(up.generation_posts()) == 1
              and rig.archives(being) == [],
              f"ended_by={res.get('ended_by')} took={took:.2f}s "
              f"posts={len(up.generation_posts())} "
              f"archives={len(rig.archives(being))}")

    # --- (j) what the receipt says it recorded (turn_store) -------------------
    with tempfile.TemporaryDirectory() as td:
        store = turn_store.TurnStore(Path(td) / "turns.sqlite3")

        def _receipt():
            return turn_store.ProducerReceipt(
                store, "probe_ab_receipt", kind="day",
                conversation_target="implicit", dispatch_text="synthetic")

        def _boom(self, *a, **k):
            raise sqlite3.OperationalError("synthetic store failure")

        never_sent = _receipt()
        never_sent.finish()
        never_reached = _receipt()
        never_reached.dispatched()
        never_reached.finish(RuntimeError("synthetic"), never_reached=True)
        completed = _receipt()
        completed.dispatched()
        completed.saw(NS(message_type="stop_reason", stop_reason="end_turn"))
        completed.finish()
        no_stop = _receipt()
        no_stop.dispatched()
        no_stop.finish()
        unwritten = _receipt()
        unwritten.dispatched()
        with mock.patch.object(turn_store.TurnStore, "finish", _boom):
            unwritten.finish()                       # still never raises
        got = [getattr(r, "outcome", "absent") for r in (
            never_sent, never_reached, completed, no_stop, unwritten)]
        check("AB(j) ProducerReceipt.outcome names what finish() durably "
              "recorded — released / failed / completed / uncertain — and "
              "stays None when the record could not be written",
              got == ["released", "failed", "completed", "uncertain", None],
              f"outcomes={got}")

    # --- (k) a turn that RAISES: the day knows whether it left a run open ----
    for label, mode, want_open in (
            ("a refused connect (provably never reached Letta)",
             lmu.CONNECT_REFUSED, False),
            ("a 409 refusal (Letta declined it)", lmu.HTTP_409, False),
            ("a lost acknowledgement", lmu.LOST_ACK_RESET, True),
            ("a 500", lmu.SERVER_ERROR, True),
            ("a body that breaks after the first ping", lmu.BREAK_AFTER_PING,
             True)):
        with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
            being = "probe_ab_raised"
            up = _n2c_upstream(mode, N2C_LOCAL, sentinel=SENT)
            rec = Record() if Record is not None else None
            err = None
            try:
                dr.do_turn(_n2c_client(up, being), being, "agent-x",
                           "one prompt", "arrival", date=N2C_DATE,
                           beings_root=rig.homes, max_steps=3, record=rec)
            except Exception as e:  # noqa: BLE001
                err = e
            is_open = len(rig.unresolved(being)) == 1
            check(f"AB(k) {label}: the error still surfaces as itself, and the "
                  f"day is told its turn is "
                  f"{'left OPEN' if want_open else 'settled'}",
                  err is not None and type(err).__name__ != "TurnNotCompleted"
                  and is_open is want_open
                  and (getattr(rec, "unsettled", "absent") is not None)
                  is want_open,
                  f"err={type(err).__name__ if err else None} open={is_open} "
                  f"reported="
                  f"{getattr(rec, 'unsettled', 'absent') is not None}")

    # --- (l) a RAISED arrival failure: closed at once only when settled ------
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ab_refused"
        up = _n2c_upstream(lmu.CONNECT_REFUSED, N2C_LOCAL, sentinel=SENT)
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(5), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        check("AB(l) an arrival that provably never reached Letta leaves "
              "nothing open, so the error ending closes at once (the day "
              "archived) — with no wrap prompt after it (O3-05)",
              res.get("ended_by") == "error"
              and len(up.generation_posts()) == 1
              and len(rig.archives(being)) == 1
              and rig.unresolved(being) == [],
              f"ended_by={res.get('ended_by')} "
              f"posts={len(up.generation_posts())} "
              f"archives={len(rig.archives(being))}")

    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ab_500"
        up = _n2c_upstream(lmu.SERVER_ERROR, N2C_LOCAL, sentinel=SENT)
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(5), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        check("AB(l) an arrival answered 500 may have been taken by Letta: "
              "its receipt is open, so the error ending closes NOTHING over "
              "it (one POST, no archive) — it used to be archived after "
              "sixteen refused wrap attempts",
              res.get("ended_by") == "error"
              and len(up.generation_posts()) == 1
              and rig.archives(being) == []
              and len(rig.unresolved(being)) == 1
              and SENT not in " | ".join(rig.runlogs),
              f"ended_by={res.get('ended_by')} "
              f"posts={len(up.generation_posts())} "
              f"archives={len(rig.archives(being))} "
              f"unresolved={len(rig.unresolved(being))}")

    leaked = [b for b in ("probe_ab_turn", "probe_ab_ok", "probe_ab_arrival",
                          "probe_ab_settled", "probe_ab_wrap", "probe_ab_own",
                          "probe_ab_foreign", "probe_ab_pause",
                          "probe_ab_pause_raise", "probe_ab_midday",
                          "probe_ab_sigterm", "probe_ab_receipt",
                          "probe_ab_raised", "probe_ab_refused",
                          "probe_ab_500")
              if (REAL_BEINGS / b).exists()]
    check("AB containment: nothing under real /mnt/vault/beings/",
          not leaked, f"leaked={leaked}")


# ===== AC. fix round 1 — a SETTLED failed agency turn does not end the day ===
# (Review of N2c, finding 1.) After I6 any failed agency turn ended the day —
# including a failure the model itself causes (an answer cut off at its output
# cap, a malformed tool call), even once the Hearth had settled the run and the
# being was free. Then the day spent eight wrap turns closing a day it had
# refused one more agency turn. Now: a failed agency turn that is settled is
# logged, counted against the turn cap with what it spent, nothing from it is
# acted on, and the day goes on to its next ordinary turn. Three in a row end
# the day as an error; a completed turn resets the count. A failed turn that
# cannot be settled still ends the day at once, nothing closed (AB(h)); a
# failed arrival still means no agency turn (AB(c), AB(d)).
def _section_ac_settled_failures_go_on() -> None:
    from unittest import mock
    import letta_mock_upstream as lmu
    import orchestra_common as oc

    print("\n===== AC. fix round 1 — a settled failed agency turn does not end "
          "the day; three in a row do =====")
    SENT = "SENTINEL-N2C-F1-2c9e"
    limit = getattr(dr, "MAX_CONSECUTIVE_FAILED_TURNS", None)
    check("AC the limit is a named constant: three failed agency turns in a row",
          limit == 3, f"MAX_CONSECUTIVE_FAILED_TURNS={limit!r}")

    def _kinds(rig, being: str) -> dict:
        return dict(rig.ledger(being).get("by_kind") or {})

    def _rig(td):
        return _n2c_rig(Path(td), settle_wait=10.0, settle_poll=0.02)

    wrap_n = len(dr.WRAP_STEPS)

    # --- (a) / (b) one failure the model caused, then the day goes on --------
    for tag, mode, words in (
            ("a", lmu.MAX_TOKENS_STOP_AFTER_TEXT, "an answer cut off at its "
             "output cap (max_tokens_exceeded)"),
            ("b", lmu.INVALID_TOOL_CALL_STOP, "a malformed tool call "
             "(invalid_tool_call)")):
        being = f"probe_ac_{tag}"
        with tempfile.TemporaryDirectory() as td, _rig(td) as rig, \
                _n2c_reconciler(rig, being) as settled:
            up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT,
                               hooks=_n2c_modes({2: mode, 3: lmu.OK_STREAM}))
            res = dr.run_day(_n2c_client(up, being), being, _n2c_day(3),
                             N2C_DATE, beings_root=rig.homes, dry_run=False)
            arcs = rig.archives(being)
            page = (arcs[0].read_text(encoding="utf-8") if arcs else "") \
                + rig.daybook(being)
            check(f"AC({tag}) {words}, settled by the Hearth, does NOT end the "
                  "day: the next ordinary turns are sent and the day ends on "
                  "its turn cap, closed normally — it used to end 'error' "
                  "there and then",
                  res.get("ended_by") == "turn_cap" and res.get("turns") == 3
                  and len(up.generation_posts()) == 1 + 3 + wrap_n
                  and len(settled) == 1 and len(arcs) == 1
                  and rig.unresolved(being) == [],
                  f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
                  f"posts={len(up.generation_posts())} settled={len(settled)} "
                  f"archives={len(arcs)}")
            check(f"AC({tag}) ... the failed attempt is COUNTED (one of the "
                  "three turns of the cap; its usage on the ledger) and said "
                  "in the day log, content-free",
                  _kinds(rig, being) == {"arrival": 1, "map": 3,
                                         "wrap": wrap_n}
                  and rig.ledger(being).get("total_tokens") == 14 * 12
                  and sum(1 for m in rig.runlogs
                          if m.startswith("turn failed (TurnNotCompleted: the "
                                          "run stopped without completing) — "
                                          "settled; nothing from it is acted "
                                          "on. The day goes on (1 of 3")) == 1
                  and any(m == "day ended: turn_cap after 3 turns (1 of them "
                               "failed)" for m in rig.runlogs)
                  and SENT not in " | ".join(rig.runlogs),
                  f"kinds={_kinds(rig, being)} "
                  f"tokens={rig.ledger(being).get('total_tokens')} "
                  f"runlogs={[m for m in rig.runlogs if 'failed' in m]}")
            if tag == "b":
                check("AC(b) ... and the tool call that failed turn made (an "
                      "end_day with a note) is NOT applied: the day did not "
                      "end 'on its own', and the note is not in the daybook",
                      res.get("ended_by") != "ended_by_being"
                      and SENT not in page,
                      f"ended_by={res.get('ended_by')} "
                      f"note_in_daybook={SENT in page}")

    # --- (c) three settled failures in a row end the day ---------------------
    being = "probe_ac_three"
    with tempfile.TemporaryDirectory() as td, _rig(td) as rig, \
            _n2c_reconciler(rig, being) as settled:
        up = _n2c_upstream(
            lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT,
            hooks=_n2c_modes({2: lmu.MAX_TOKENS_STOP_AFTER_TEXT,
                              5: lmu.OK_STREAM}))
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(10), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        check("AC(c) three settled failures in a row end the day "
              "ended_by='error' — after exactly three attempts, each counted — "
              "and since nothing is left open the day still closes (wrap, "
              "archive)",
              res.get("ended_by") == "error" and res.get("turns") == 3
              and len(up.generation_posts()) == 1 + 3 + wrap_n
              and len(settled) == 3 and len(rig.archives(being)) == 1
              and any("3 failed turns in a row: the day takes the error ending"
                      in m for m in rig.runlogs),
              f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
              f"posts={len(up.generation_posts())} settled={len(settled)} "
              f"archives={len(rig.archives(being))}")

    # --- (d) a completed turn resets the count; failures consume the cap -----
    being = "probe_ac_reset"
    with tempfile.TemporaryDirectory() as td, _rig(td) as rig, \
            _n2c_reconciler(rig, being) as settled:
        # Metered failures isolate the streak reset. AF1 separately pins the
        # fail/fail/complete repetition when failures omit accounting.
        fail, ok = lmu.MAX_TOKENS_STOP_AFTER_TEXT, lmu.OK_STREAM
        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT,
                           hooks=_n2c_modes({2: fail, 4: ok, 5: fail, 7: ok}))
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(6), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        twos = sum(1 for m in rig.runlogs if "(2 of 3 failed turns in a row)" in m)
        check("AC(d) metered fail, fail, complete, fail, fail, complete: the completed "
              "turn RESETS the count (never three in a row), so the day goes "
              "on — and the four failed attempts CONSUME the turn cap (six "
              "attempts, ended_by=turn_cap)",
              res.get("ended_by") == "turn_cap" and res.get("turns") == 6
              and len(up.generation_posts()) == 1 + 6 + wrap_n
              and len(settled) == 4 and twos == 2
              and not any("failed turns in a row: the day takes" in m
                          for m in rig.runlogs)
              and any(m == "day ended: turn_cap after 6 turns (4 of them "
                           "failed)" for m in rig.runlogs),
              f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
              f"posts={len(up.generation_posts())} settled={len(settled)} "
              f"twos={twos}")

    # --- (e) what a failed turn spent still reaches the money brake ----------
    being = "probe_ac_budget"
    with tempfile.TemporaryDirectory() as td, _rig(td) as rig, \
            _n2c_reconciler(rig, being):
        up = _n2c_upstream(
            lmu.OK_STREAM, N2C_PAID, sentinel=SENT,
            hooks=_n2c_modes({2: lmu.MAX_TOKENS_STOP_AFTER_TEXT}))
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(10, 2.5),
                         N2C_DATE, beings_root=rig.homes, dry_run=False)
        check("AC(e) failed turns on a paid model are PRICED like any other "
              "($1.00 each, reported by the run): after two of them the day "
              "is at $3.00 against $2.50 and the dollar ceiling ends it "
              "(ended_by=cost_ceiling) — before the three-failure limit",
              res.get("ended_by") == "cost_ceiling" and res.get("turns") == 2
              and rig.ledger(being).get("cost_usd") == 3.0
              and len(up.generation_posts()) == 3,
              f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
              f"cost={rig.ledger(being).get('cost_usd')} "
              f"posts={len(up.generation_posts())}")

    # --- (f) the usage / step watchdogs see a failed turn's usage ------------
    def _fake_day(being: str, failed_usage: dict):
        seen: list = []

        def _fake_do_turn(client, b, agent_id, prompt, kind, **kw):
            seen.append(kind)
            if kind not in ("arrival", "pause", "wrap"):
                raise dr.TurnNotCompleted("failed_stop", failed_usage)
            return ("", {"total_tokens": 5, "step_count": 1}, [])

        client = NS(agents=NS(
            retrieve=lambda agent_id=None: NS(llm_config=NS(
                handle=N2C_LOCAL, model=N2C_LOCAL)),
            blocks=NS(list=lambda agent_id=None: [])))
        with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig, \
                mock.patch.object(dr, "do_turn", _fake_do_turn):
            res = dr.run_day(client, being, _n2c_day(10), N2C_DATE,
                             beings_root=rig.homes, dry_run=False)
            return res, seen, list(rig.runlogs)

    res, seen, logs = _fake_day("probe_ac_steps", {
        "prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14,
        "step_count": 99})
    check("AC(f) a failed turn that reports 99 inner steps against a cap of 6 "
          "is SEEN by the step watchdog: two in a row end the day hard "
          "(ended_by=step_cap_unenforced, no wrap) — failing does not hide it",
          res.get("ended_by") == "step_cap_unenforced"
          and seen.count("map") == 2 and "wrap" not in seen,
          f"ended_by={res.get('ended_by')} seen={seen}")

    # --- (g) a stop asked for during a failed turn is honoured next ----------
    being = "probe_ac_stop"
    with tempfile.TemporaryDirectory() as td, _rig(td) as rig, \
            _n2c_reconciler(rig, being):

        def _fails_and_stop_is_pressed(up):
            up.mode = lmu.MAX_TOKENS_STOP_AFTER_TEXT
            scp = rig.homes / being / "Memory" / "session_control.json"
            data = oc.read_json(scp)
            data.update(stop_requested=True,
                        stop_requested_at=oc.iso(oc.utc_now()))
            oc.atomic_write_json(scp, data)

        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT, hooks={
            2: _fails_and_stop_is_pressed,
            3: lambda up: setattr(up, "mode", lmu.OK_STREAM)})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(10), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        check("AC(g) going on after a settled failure does not skip the stop: "
              "a stop pressed during the failed turn ends the day 'stopped' "
              "before another agency turn (then the day closes)",
              res.get("ended_by") == "stopped" and res.get("turns") == 1
              # O3-13: a stopped day closes with ONE turn, not the full wrap
              and len(up.generation_posts()) == 2 + 1
              and len(rig.archives(being)) == 1,
              f"ended_by={res.get('ended_by')} turns={res.get('turns')} "
              f"posts={len(up.generation_posts())} "
              f"archives={len(rig.archives(being))}")

    # --- (h) a failed turn nobody settles: ONE bounded wait, then the end -----
    being = "probe_ac_unsettled"
    with tempfile.TemporaryDirectory() as td, \
            _n2c_rig(Path(td), settle_wait=0.3, settle_poll=0.02) as rig:
        up = _n2c_upstream(
            lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT,
            hooks=_n2c_modes({2: lmu.CANCELLED_STOP_AFTER_TEXT}))
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(5), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        waits = sum(1 for m in rig.runlogs if "Waiting up to" in m)
        check("AC(h) a failed agency turn the Hearth does NOT settle in time "
              "ends the day as an error after ONE bounded wait (the close "
              "does not wait for it a second time): no further turn, no wrap, "
              "no archive",
              res.get("ended_by") == "error" and waits == 1
              and len(up.generation_posts()) == 2
              and rig.archives(being) == []
              and len(rig.unresolved(being)) == 1,
              f"ended_by={res.get('ended_by')} waits={waits} "
              f"posts={len(up.generation_posts())} "
              f"archives={len(rig.archives(being))}")

    leaked = [b for b in ("probe_ac_a", "probe_ac_b", "probe_ac_three",
                          "probe_ac_reset", "probe_ac_budget",
                          "probe_ac_steps", "probe_ac_nousage",
                          "probe_ac_stop", "probe_ac_unsettled")
              if (REAL_BEINGS / b).exists()]
    check("AC containment: nothing under real /mnt/vault/beings/",
          not leaked, f"leaked={leaked}")


# ===== AD. fix round 1 — the wrap follows the model after EVERY attempt ======
# (Review of N2c, finding 2.) Arrival, pause and agency turns followed the
# model each one read; the wrap's eight turns followed it ONCE, after the last.
# A change in the middle of the wrap vanished from the day log and the daybook,
# and a wrap step on a paid model with no price row vanished from the
# unknown-cost flag as well — the day reported a known, free total it did not
# have. Now every wrap attempt reports back, the lease-retry attempt and an
# attempt that raises included.
def _section_ad_wrap_follows_every_turn() -> None:
    from unittest import mock
    import letta_mock_upstream as lmu
    import orchestra_common as oc

    print("\n===== AD. fix round 1 — the wrap follows the model after every "
          "attempt =====")
    SENT = "SENTINEL-N2C-F2-51bd"

    def _to(handle):
        return lambda up: setattr(up, "agent_model", handle)

    def _from_lines(page: str) -> list:
        return [ln.split(" · ", 1)[1] for ln in page.splitlines()
                if ln.startswith("from ") and " · model " in ln]

    def _report(rig, being: str) -> dict:
        arcs = rig.archives(being)
        page = arcs[0].read_text(encoding="utf-8") if arcs else ""
        return {
            "status": rig.status(being), "ledger": rig.ledger(being),
            "model_lines": [m for m in rig.runlogs if m.startswith("model:")],
            "from_lines": _from_lines(page),
            "unpriced_said": [m for m in rig.runlogs if "no price row" in m],
            "vitals": {r["name"]: r["count"] for r in wl.snapshot()},
        }

    def _there_and_back(r: dict, other: str) -> bool:
        return (len(r["model_lines"]) == 2
                and f"now on {other} (it was on {N2C_LOCAL})" in r["model_lines"][0]
                and f"now on {N2C_LOCAL} (it was on {other})" in r["model_lines"][1]
                and r["from_lines"] == [f"model {other} (was {N2C_LOCAL})",
                                        f"model {N2C_LOCAL} (was {other})"])

    # One agency turn (turn cap 1), then the wrap: POST 3 is its first step.
    # --- (a) local -> UNPRICED paid -> local, all inside the wrap ------------
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ad_unpriced"
        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL,
                           hooks={2: _to(N2C_UNPRICED), 3: _to(N2C_LOCAL)})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(1), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        r = _report(rig, being)
        check("AD(a) ONE wrap step on a paid model with no price row, the "
              "being back on its local body for the rest: the day's cost is "
              "NOT reported as known — the unknown-cost flag is latched, with "
              "the day-log line and the House Vitals note (it used to read "
              "$0.00, known)",
              res.get("ended_by") == "turn_cap"
              and len(up.generation_posts()) == 2 + len(dr.WRAP_STEPS)
              and r["status"].get("cost_estimate_unknown") is True
              and r["status"].get("model") == N2C_LOCAL
              and len(r["unpriced_said"]) == 1
              and r["vitals"].get("day_model_unpriced") == 1,
              f"ended_by={res.get('ended_by')} "
              f"unknown={r['status'].get('cost_estimate_unknown')} "
              f"model={r['status'].get('model')} said={len(r['unpriced_said'])} "
              f"vitals={r['vitals']}")
        check("AD(a) ... and BOTH changes are attributed, in the day log and "
              "under the daybook's Today (onto the paid model, and back)",
              _there_and_back(r, N2C_UNPRICED),
              f"model_lines={r['model_lines']} from_lines={r['from_lines']}")

    # --- (b) the same with a PRICED model: attribution without the warning ---
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ad_priced"
        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL,
                           hooks={2: _to(N2C_PAID), 3: _to(N2C_LOCAL)})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(1), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        r = _report(rig, being)
        check("AD(b) one wrap step on a PRICED paid model: it is charged "
              "($1.00), the cost stays known, and both changes are attributed "
              "(no unpriced warning: the attribution does not depend on it)",
              r["ledger"].get("cost_usd") == 1.0
              and r["status"].get("cost_today_usd") == 1.0
              and r["status"].get("cost_estimate_unknown") is False
              and r["unpriced_said"] == []
              and _there_and_back(r, N2C_PAID),
              f"cost={r['ledger'].get('cost_usd')} "
              f"unknown={r['status'].get('cost_estimate_unknown')} "
              f"model_lines={r['model_lines']} from_lines={r['from_lines']}")

    # --- (c) the wrap's lease-RETRY attempt reports back too -----------------
    # The first attempt of the first wrap step finds the lease busy (once);
    # the retry is the one that reads the unpriced model and runs on it.
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ad_retry"
        real_lease = oc.turn_lease
        n = {"taken": 0}

        def _busy_once(b, holder, **kw):
            n["taken"] += 1
            if n["taken"] == 4:      # model stage, arrival, agency turn, THIS
                raise oc.LeaseBusy("synthetic: busy for one attempt")
            return real_lease(b, holder, **kw)

        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL,
                           hooks={2: _to(N2C_UNPRICED), 3: _to(N2C_LOCAL)})
        with mock.patch.object(oc, "turn_lease", _busy_once):
            res = dr.run_day(_n2c_client(up, being), being, _n2c_day(1),
                             N2C_DATE, beings_root=rig.homes, dry_run=False)
        r = _report(rig, being)
        check("AD(c) a wrap step that only gets the lease on its RETRY: that "
              "attempt's model is followed like any other (flag latched, both "
              "changes attributed), and every wrap step still ran",
              len(up.generation_posts()) == 2 + len(dr.WRAP_STEPS)
              and r["status"].get("cost_estimate_unknown") is True
              and _there_and_back(r, N2C_UNPRICED),
              f"posts={len(up.generation_posts())} lease_calls={n['taken']} "
              f"unknown={r['status'].get('cost_estimate_unknown')} "
              f"model_lines={r['model_lines']}")

    # --- (d) a wrap attempt that RAISES reports back too ---------------------
    # The first wrap step reads the unpriced model, then Letta declines its
    # POST (a 409: settled, nothing left open); the rest run on the local body.
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ad_raise"

        def _declined(up):
            up.mode = lmu.HTTP_409
            up.agent_model = N2C_LOCAL

        up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL, sentinel=SENT, hooks={
            2: _to(N2C_UNPRICED), 3: _declined,
            4: lambda up: setattr(up, "mode", lmu.OK_STREAM)})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(1), N2C_DATE,
                         beings_root=rig.homes, dry_run=False)
        r = _report(rig, being)
        check("AD(d) a wrap step that reads the unpriced model and then FAILS "
              "is followed too (flag latched, both changes attributed); the "
              "wrap carries on and the day is archived",
              res.get("ended_by") == "turn_cap"
              and len(up.generation_posts()) == 2 + len(dr.WRAP_STEPS)
              and r["status"].get("cost_estimate_unknown") is True
              and _there_and_back(r, N2C_UNPRICED)
              and len(rig.archives(being)) == 1
              and SENT not in " | ".join(rig.runlogs),
              f"ended_by={res.get('ended_by')} "
              f"posts={len(up.generation_posts())} "
              f"unknown={r['status'].get('cost_estimate_unknown')} "
              f"model_lines={r['model_lines']}")

    leaked = [b for b in ("probe_ad_unpriced", "probe_ad_priced",
                          "probe_ad_retry", "probe_ad_raise")
              if (REAL_BEINGS / b).exists()]
    check("AD containment: nothing under real /mnt/vault/beings/",
          not leaked, f"leaked={leaked}")


# ===== AE. fix round 1 — an incomplete dollar total survives a restart =======
# (Review of N2c, finding 3.) "A turn of this day ran on a paid model with no
# price row" lived only in the running process. The ledger survives a restart
# on the same date; that fact did not. A second run on the same date, now on a
# priced model, reported the partial dollar figure as complete. Now the mark is
# written into the date's ledger with the unpriced turn's own row, sticky for
# that date, and the status reads it back.
def _section_ae_unknown_cost_survives_restart() -> None:
    import letta_mock_upstream as lmu
    import orchestra_common as oc

    print("\n===== AE. fix round 1 — an incomplete dollar total survives a "
          "same-date restart =====")
    OTHER_DATE = "2026-07-15"                 # another ordinary day
    wrap_n = len(dr.WRAP_STEPS)

    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ae_restart"

        # Run 1: the arrival runs on the unpriced paid model; another surface
        # then moves the being to the priced one for the rest of the run.
        up1 = _n2c_upstream(
            lmu.OK_STREAM, N2C_UNPRICED,
            hooks={1: lambda up: setattr(up, "agent_model", N2C_PAID)})
        dr.run_day(_n2c_client(up1, being), being, _n2c_day(1), N2C_DATE,
                   beings_root=rig.homes, dry_run=False)
        st1, led1 = rig.status(being), rig.ledger(being)
        check("AE run 1: an unpriced paid arrival, then priced turns — the "
              "status says the cost is unknown, and the date's LEDGER carries "
              "the mark beside its $9.00",
              st1.get("cost_estimate_unknown") is True
              and led1.get("cost_usd") == float(1 + wrap_n)
              and led1.get("cost_estimate_unknown") is True,
              f"status_unknown={st1.get('cost_estimate_unknown')} "
              f"cost={led1.get('cost_usd')} "
              f"ledger_mark={led1.get('cost_estimate_unknown')}")

        # Run 2: a fresh run on the SAME date and ledger — a restart — with the
        # being on the priced model throughout.
        up2 = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
        dr.run_day(_n2c_client(up2, being), being, _n2c_day(1), N2C_DATE,
                   beings_root=rig.homes, dry_run=False)
        st2, led2 = rig.status(being), rig.ledger(being)
        check("AE run 2, same date, priced throughout: the total has grown to "
              "$19.00 and is STILL reported as incomplete — the first run's "
              "unpriced arrival is not in it (it used to read as a known "
              "$19.00)",
              st2.get("cost_estimate_unknown") is True
              and st2.get("cost_today_usd") == float(2 * (1 + wrap_n) + 1)
              and st2.get("model") == N2C_PAID
              and led2.get("cost_estimate_unknown") is True,
              f"status_unknown={st2.get('cost_estimate_unknown')} "
              f"cost={st2.get('cost_today_usd')} model={st2.get('model')} "
              f"ledger_mark={led2.get('cost_estimate_unknown')}")

        # Control: another DATE starts a new ledger, without the old mark.
        up3 = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
        dr.run_day(_n2c_client(up3, being), being, _n2c_day(1), OTHER_DATE,
                   beings_root=rig.homes, dry_run=False)
        st3, led3 = rig.status(being), rig.ledger(being, OTHER_DATE)
        check("AE control: a day on ANOTHER date begins without the old mark — "
              "a known $10.00 (the mark belongs to its date, not to the being)",
              st3.get("cost_estimate_unknown") is False
              and st3.get("cost_today_usd") == float(2 + wrap_n)
              and "cost_estimate_unknown" not in led3
              and rig.ledger(being).get("cost_estimate_unknown") is True,
              f"status_unknown={st3.get('cost_estimate_unknown')} "
              f"cost={st3.get('cost_today_usd')} "
              f"new_ledger_mark={led3.get('cost_estimate_unknown')} "
              f"old_ledger_mark={rig.ledger(being).get('cost_estimate_unknown')}")

    # The ledger writer itself: the mark is set with a row, and never unset.
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        being = "probe_ae_ledger"
        use = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14}
        a = oc.append_ledger(being, N2C_DATE, model_handle=N2C_PAID, usage=use,
                             movement_kind="map")
        b = oc.append_ledger(being, N2C_DATE, model_handle=N2C_UNPRICED,
                             usage=use, movement_kind="map", cost_unknown=True)
        c = oc.append_ledger(being, N2C_DATE, model_handle=N2C_PAID, usage=use,
                             movement_kind="map")
        check("AE append_ledger: no mark until an unpriced paid turn is "
              "recorded; set with that turn's row; a later priced turn does "
              "not clear it (and the dollars are what was priced: $2.00)",
              "cost_estimate_unknown" not in a
              and b.get("cost_estimate_unknown") is True
              and c.get("cost_estimate_unknown") is True
              and c.get("cost_usd") == 2.0 and c.get("turns") == 3
              and oc.ledger_total(being, N2C_DATE)
              .get("cost_estimate_unknown") is True,
              f"a={a.get('cost_estimate_unknown')} "
              f"b={b.get('cost_estimate_unknown')} "
              f"c={c.get('cost_estimate_unknown')} cost={c.get('cost_usd')}")

    leaked = [b for b in ("probe_ae_restart", "probe_ae_ledger")
              if (REAL_BEINGS / b).exists()]
    check("AE containment: nothing under real /mnt/vault/beings/",
          not leaked, f"leaked={leaked}")


def _section_af_exceptional_accounting_and_watchdogs() -> None:
    """Fix round 2: actual SDK iteration, receipts, ledger and bounded waits.
    Only the HTTP response and the house's reconciler are scripted."""
    import httpx
    import json
    import letta_mock_upstream as lmu
    import orchestra_common as oc
    from unittest import mock

    print("\n===== AF. dispatched failures keep accounting and hard brakes =====")

    def failed_body(usage=None):
        body = lmu._failed_run_sse("synthetic-private-error", error_event=False,
                                   stops=("max_tokens_exceeded",), tool_call=True)
        if usage is not None:
            body = body.replace(b'data: [DONE]', b'data: ' + json.dumps({
                "message_type": "usage_statistics", **usage}).encode()
                + b'\n\ndata: [DONE]')
        return body

    full = {"prompt_tokens": 10, "completion_tokens": 4,
            "total_tokens": 14, "step_count": 99}

    def script(up, bodies, *, error=None, observe=None):
        original = up.handler

        def handler(request):
            response = original(request)
            if request.method == "POST" and request.url.path.endswith("/messages"):
                n = len(up.generation_posts())
                if observe is not None:
                    observe(n)
                if n in bodies:
                    body = bodies[n]
                    if error == "sse":
                        body = body.replace(b'data: [DONE]\n\n',
                            b'event: error\ndata: {"message":"synthetic-private-error"}\n\n')
                    if error == "body":
                        return httpx.Response(200, headers={
                            "content-type": "text/event-stream"},
                            stream=lmu._BreakingBody([
                                body.replace(b'data: [DONE]\n\n', b'')]))
                    return httpx.Response(200, headers={
                        "content-type": "text/event-stream"}, content=body)
            return response

        up.handler = handler

    # Finding 1: omitted and empty accounting are the same blindness. The
    # completed turns in the repetition must never be reached after fail/fail.
    for label, use, cap, attempts in (
            ("omitted", None, 10, (2, 3, 4)),
            ("empty", {"total_tokens": 0, "step_count": None}, 10, (2, 3, 4)),
            ("repeat", None, 6, (2, 3, 5, 6))):
        being = f"probe_af_{label}"
        with tempfile.TemporaryDirectory() as td, \
                _n2c_rig(Path(td), settle_wait=5.0) as rig, \
                _n2c_reconciler(rig, being):
            up = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
            script(up, {n: failed_body(use) for n in attempts})
            res = dr.run_day(_n2c_client(up, being), being, _n2c_day(cap),
                             N2C_DATE, beings_root=rig.homes)
            led, posts = rig.ledger(being), len(up.generation_posts())
            check(f"AF1 {label}: dispatched fail/fail ends usage_absent; "
                  "3 POSTs / 3 ledger turns, no wrap or archive",
                  res.get("ended_by") == "usage_absent" and posts == 3
                  and led.get("turns") == posts and rig.archives(being) == []
                  and "wrap" not in led.get("by_kind", {})
                  and any("HARD END:" in m for m in rig.runlogs),
                  f"end={res.get('ended_by')} posts={posts} ledger={led.get('turns')} "
                  f"archives={len(rig.archives(being))}")

    # Proven preflight failure has no generation usage to watchdog.
    being = "probe_af_preflight"
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        up = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
        live_model = dr._live_model
        reads = []

        def read_model(*args):
            reads.append(True)
            if 2 <= len(reads) <= 4:
                raise dr.LiveModelUnknown("synthetic preflight failure")
            return live_model(*args)

        with mock.patch.object(dr, "_live_model", read_model):
            res = dr.run_day(_n2c_client(up, being), being, _n2c_day(10),
                             N2C_DATE, beings_root=rig.homes)
        check("AF1 preflight: three failed model reads end error, exempt from "
              "usage_absent; only arrival and 8 wrap POSTs are ledgered",
              res.get("ended_by") == "error"
              and len(up.generation_posts()) == 9
              and rig.ledger(being).get("turns") == 9,
              f"end={res.get('ended_by')} posts={len(up.generation_posts())} "
              f"ledger={rig.ledger(being).get('turns')}")

    # Finding 2: the third failure's usage must reach the hard step brake.
    being = "probe_af_steps"
    with tempfile.TemporaryDirectory() as td, \
            _n2c_rig(Path(td), settle_wait=5.0) as rig, \
            _n2c_reconciler(rig, being):
        up = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
        script(up, {n: failed_body({**full, "step_count": steps})
                    for n, steps in enumerate((1, 99, 99), 2)})
        res = dr.run_day(_n2c_client(up, being), being, _n2c_day(10),
                         N2C_DATE, beings_root=rig.homes)
        led, posts = rig.ledger(being), len(up.generation_posts())
        check("AF2 [1,99,99]: third failure ends step_cap_unenforced, "
              "4 POSTs / 4 ledger turns / $4; no wrap or archive",
              res.get("ended_by") == "step_cap_unenforced" and posts == 4
              and led.get("turns") == posts and led.get("cost_usd") == 4.0
              and rig.archives(being) == [] and "wrap" not in led.get("by_kind", {}),
              f"end={res.get('ended_by')} posts={posts} ledger={led.get('turns')} "
              f"cost={led.get('cost_usd')} archives={len(rig.archives(being))}")

    # Finding 3: exceptions after numeric usage retain it exactly once. Failed
    # text/tool actions remain discarded, and receipts stay uncertain until
    # the test reconciler settles them.
    for error in ("sse", "body"):
        being = f"probe_af_usage_{error}"
        with tempfile.TemporaryDirectory() as td, \
                _n2c_rig(Path(td), settle_wait=5.0) as rig, \
                _n2c_reconciler(rig, being) as settled:
            up = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
            script(up, {2: failed_body(full), 3: failed_body(full)}, error=error)
            res = dr.run_day(_n2c_client(up, being), being, _n2c_day(2),
                             N2C_DATE, beings_root=rig.homes)
            led, posts = rig.ledger(being), len(up.generation_posts())
            check(f"AF3 usage then {error} exception: hard step brake, "
                  "3 POSTs / 3 ledger turns / $3 / 42 tokens; failed actions discarded",
                  res.get("ended_by") == "step_cap_unenforced" and posts == 3
                  and led.get("turns") == posts and led.get("cost_usd") == 3.0
                  and led.get("total_tokens") == 42 and len(settled) == 2
                  and rig.archives(being) == []
                  and "synthetic-private-error" not in rig.daybook(being)
                  and not any("synthetic-private-error" in m or lmu.INTERIM_REPLY in m
                              for m in rig.runlogs),
                  f"end={res.get('ended_by')} posts={posts} ledger={led.get('turns')} "
                  f"cost={led.get('cost_usd')} tokens={led.get('total_tokens')} "
                  f"settled={len(settled)}")

    # Failure to persist the dispatch mark must send nothing; a failed model
    # read also never marks an unpriced generation.
    for label in ("read", "mark"):
        being = f"probe_af_dispatch_{label}"
        with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
            up = _n2c_upstream(lmu.OK_STREAM, N2C_UNPRICED)
            append = oc.append_ledger

            def failing_mark(*args, **kwargs):
                if kwargs.get("count_turn") is False:
                    raise OSError("synthetic mark write failure")
                return append(*args, **kwargs)

            target = (mock.patch.object(dr, "_live_model", side_effect=
                       dr.LiveModelUnknown("synthetic model read failure"))
                      if label == "read" else
                      mock.patch.object(oc, "append_ledger", failing_mark))
            err = None
            with target:
                try:
                    dr.do_turn(_n2c_client(up, being), being, "agent-x", "one prompt",
                               "map", date=N2C_DATE, beings_root=rig.homes)
                except Exception as e:
                    err = e
            check(f"AF4 failed {label}: no POST, no cost mark, no ledger turn, "
                  "no unresolved receipt",
                  err is not None and len(up.generation_posts()) == 0
                  and not rig.ledger(being).get("cost_estimate_unknown")
                  and rig.ledger(being).get("turns", 0) == 0
                  and rig.unresolved(being) == [],
                  f"error={type(err).__name__} posts={len(up.generation_posts())} "
                  f"mark={rig.ledger(being).get('cost_estimate_unknown')} "
                  f"unresolved={len(rig.unresolved(being))}")

    # Finding 4: mark BEFORE the transport sees the POST, without incrementing
    # a turn; exceptional unwinding (with/without usage) cannot erase it.
    for label, use in (("usage", full), ("omitted", None)):
        being = f"probe_af_restart_{label}"
        with tempfile.TemporaryDirectory() as td, \
                _n2c_rig(Path(td), settle_wait=5.0) as rig, \
                _n2c_reconciler(rig, being):
            up1 = _n2c_upstream(lmu.OK_STREAM, N2C_UNPRICED,
                hooks={1: lambda up: setattr(up, "agent_model", N2C_PAID)})
            at_dispatch = []
            script(up1, {1: failed_body(use)}, error="sse",
                   observe=lambda n: at_dispatch.append(rig.ledger(being))
                   if n == 1 else None)
            res1 = dr.run_day(_n2c_client(up1, being), being, _n2c_day(1),
                              N2C_DATE, beings_root=rig.homes)
            led1 = rig.ledger(being)
            check(f"AF4 {label}: unpriced mark durable at POST boundary, "
                  "zero turns there; exceptional arrival ends error with no "
                  "wrap after it (O3-05), 1 POST / 1 ledger turn",
                  at_dispatch[0].get("cost_estimate_unknown") is True
                  and at_dispatch[0].get("turns", 0) == 0
                  and res1.get("ended_by") == "error"
                  and led1.get("turns") == len(up1.generation_posts()) == 1
                  and led1.get("cost_usd") == 0.0
                  and led1.get("cost_estimate_unknown") is True,
                  f"boundary_mark={at_dispatch[0].get('cost_estimate_unknown')} "
                  f"boundary_turns={at_dispatch[0].get('turns', 0)} "
                  f"end={res1.get('ended_by')} posts={len(up1.generation_posts())} "
                  f"ledger={led1.get('turns')} cost={led1.get('cost_usd')}")
            up2 = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
            dr.run_day(_n2c_client(up2, being), being, _n2c_day(1), N2C_DATE,
                       beings_root=rig.homes)
            check(f"AF4 {label}: same-date restart stays cost_estimate_unknown; "
                  "11 ledger turns / $10",
                  rig.status(being).get("cost_estimate_unknown") is True
                  and rig.ledger(being).get("turns") == 11
                  and rig.ledger(being).get("cost_usd") == 10.0,
                  f"unknown={rig.status(being).get('cost_estimate_unknown')} "
                  f"ledger={rig.ledger(being).get('turns')} "
                  f"cost={rig.ledger(being).get('cost_usd')}")
            up3 = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
            dr.run_day(_n2c_client(up3, being), being, _n2c_day(1), "2026-07-15",
                       beings_root=rig.homes)
            check(f"AF4 {label}: different-date control is known, "
                  "10 POSTs / 10 ledger turns / $10",
                  rig.status(being).get("cost_estimate_unknown") is False
                  and rig.ledger(being, "2026-07-15").get("turns") == 10
                  and rig.ledger(being, "2026-07-15").get("cost_usd") == 10.0,
                  f"unknown={rig.status(being).get('cost_estimate_unknown')} "
                  f"ledger={rig.ledger(being, '2026-07-15').get('turns')}")


def _section_ag_settlement_deadline_watchdogs() -> None:
    """A settlement between timeout and closure cannot reopen a hard ending."""
    import httpx
    import threading
    import letta_mock_upstream as lmu
    import orchestra_common as oc
    import turn_lease
    import turn_store
    from unittest import mock

    print("\n===== AG. hard brakes survive settlement at the deadline =====")
    for label, expected in (("blind", "usage_absent"),
                            ("steps", "step_cap_unenforced")):
        being = f"hearth-probe-ag-{label}"
        with tempfile.TemporaryDirectory() as td, \
                _n2c_rig(Path(td), settle_wait=0.12, settle_poll=0.01) as rig:
            requested = [threading.Event(), threading.Event()]
            finished = [threading.Event(), threading.Event()]
            errors, settled, releases = [], [], []

            def reconcile():
                try:
                    for index in range(2):
                        assert requested[index].wait(5.0), "settlement not requested"
                        with turn_lease.turn_lease(being, "reconciler",
                                                  allow_unresolved=True):
                            store = turn_store.TurnStore(rig.store_path)
                            pending = store.unresolved(being)
                            assert len(pending) == 1, "expected one failed receipt"
                            turn = pending[0]
                            assert store.resolve(being, turn.conversation_key,
                                turn.turn_id, state="failed", safe_status="turn_failed")
                            settled.append(index)
                        finished[index].set()
                except Exception as exc:
                    errors.append(type(exc).__name__)
                    for event in finished:
                        event.set()

            def release(index, reason):
                releases.append(reason)
                requested[index].set()
                assert finished[index].wait(5.0), "reconciler did not finish"
                assert not errors, errors

            def runlog(b, d, r, message):
                rig.runlogs.append(message)
                if "Waiting up to" in message and not finished[0].is_set():
                    release(0, "first wait")
                elif ("still not settled: the day takes the error ending" in message
                      or message.startswith("HARD END:")
                      or ("max_steps may not be enforced" in message
                          and "(2/2)" in message)):
                    # Deschedule the runner inside its ordinary log write:
                    # on old code, the timeout has fired but the tail has not
                    # checked settlement yet. On fixed code, the brake is latched.
                    release(1, "timeout" if "error ending" in message else "hard brake")

            body = lmu._failed_run_sse("synthetic-private-deadline", error_event=False,
                                       stops=("max_tokens_exceeded",), usage=label == "steps")
            body = body.replace(b'"step_count":1', b'"step_count":99')
            up = _n2c_upstream(lmu.OK_STREAM, N2C_PAID)
            original = up.handler

            def handler(request):
                response = original(request)
                if (request.method == "POST" and request.url.path.endswith("/messages")
                        and len(up.generation_posts()) in (2, 3)):
                    return httpx.Response(200, headers={
                        "content-type": "text/event-stream"}, content=body)
                return response

            up.handler = handler
            helper = threading.Thread(target=reconcile, daemon=True)
            helper.start()
            try:
                with mock.patch.object(dr, "_runlog", runlog):
                    res = dr.run_day(_n2c_client(up, being), being, _n2c_day(10),
                                     N2C_DATE, beings_root=rig.homes)
            finally:
                for event in requested:
                    event.set()
                helper.join(timeout=5.0)
            led, posts = rig.ledger(being), len(up.generation_posts())
            check(f"AG {label}: deadline settlement retains {expected}; "
                  "3 POSTs, no wrap or archive",
                  res.get("ended_by") == expected and res.get("turns") == 2
                  and posts == led.get("turns") == 3
                  and led.get("by_kind") == {"arrival": 1, "map": 2}
                  and rig.archives(being) == [] and rig.unresolved(being) == [],
                  f"end={res.get('ended_by')} posts={posts} kinds={led.get('by_kind')} "
                  f"archives={len(rig.archives(being))} releases={releases}")
            check(f"AG {label}: both receipts settled under the lease; helper joined",
                  settled == [0, 1] and not errors and not helper.is_alive(),
                  f"settled={len(settled)} errors={errors} joined={not helper.is_alive()}")


# Synthetic only. Never a real note, opening, or being name.
_AH_INTENTION = "R06-INTENTION-SENTINEL"
_AH_OPENING = "R06-OPENING-SENTINEL"
_AH_MAIL = "R06-MAIL-SENTINEL"


def _section_ah_plan_off_argv() -> None:
    """R06: the runner reads the Conductor's plan from an inherited descriptor,
    fully and bounded, before any lock or lease. A missing, short, or oversized
    payload ends the day without a turn and without echoing the payload. An
    older Conductor that still passes --day-json is still read (the restart
    window) and announced, and that announcement does not contain the plan."""
    import contextlib
    import json
    from unittest import mock

    print("\n===== AH. R06 — the day plan stays off the command line =====")
    opener = getattr(dr.oc, "open_day_plan_fd", None)
    reader = getattr(dr.oc, "read_day_plan_fd", None)
    check("AH the plan channel exists",
          opener is not None and reader is not None,
          f"open={opener is not None} read={reader is not None}")
    if opener is None or reader is None:
        for name in (
            "AH a spawned day receives the identical plan from the descriptor",
            "AH the plan is fully read before any lock",
            "AH a missing plan ends the day honestly",
            "AH a short plan ends the day honestly",
            "AH an oversized plan ends the day honestly",
            "AH a failed descriptor does not fall back to the command line",
        ):
            check(name, False, "plan channel missing")
    else:
        being = "probe_ah_day"
        day = {
            "enabled": True,
            "model": "ollama/synthetic-r06",
            "daily_turn_cap": 4,
            "intention": _AH_INTENTION,
            "opening_message": _AH_OPENING,
            "pause_message": "pause-r06",
            "intention_label": "label-r06",
            "places": ["Chamber"],
        }
        seen: dict = {}
        locks: list = []

        def _rec_run_day(client, b, got, date, **kw):
            seen["day"] = got
            seen["mail"] = kw.get("mail_note")
            seen["fd_closed"] = True
            fd = seen.get("fd")
            if isinstance(fd, int):
                try:
                    os.read(fd, 1)
                    seen["fd_closed"] = False
                except OSError:
                    seen["fd_closed"] = True
            return {"ended_by": "complete", "turns": 0, "day_run_id": "ah"}

        def _spy_lock(*a, **k):
            locks.append("lock")
            raise AssertionError("lock taken before the plan was read")

        fd = opener(day, _AH_MAIL)
        seen["fd"] = fd
        argv = ["day_runtime.py", "--being", being, "--date", "2026-10-10",
                "--spawned-at", "2026-10-10T12:00:00+00:00",
                "--plan-fd", str(fd)]
        err = io.StringIO()
        with mock.patch.object(dr, "run_day", _rec_run_day), \
                mock.patch.object(dr, "_make_client", lambda: None), \
                mock.patch.object(dr.file_lock, "locked_file", _spy_lock), \
                mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            dr.main()
        expected = dr._day_from_json(json.dumps(day))
        err_text = err.getvalue()
        check("AH a spawned day receives the identical plan from the descriptor",
              seen.get("day") == expected and seen.get("mail") == _AH_MAIL
              and _AH_INTENTION not in " ".join(argv)
              and _AH_OPENING not in " ".join(argv)
              and _AH_MAIL not in " ".join(argv)
              and _AH_INTENTION not in err_text,
              f"day_equal={seen.get('day') == expected} "
              f"mail_equal={seen.get('mail') == _AH_MAIL}")
        check("AH the plan is fully read before any lock",
              seen.get("fd_closed") is True and locks == [],
              f"fd_closed={seen.get('fd_closed')} locks={len(locks)}")

        def _ended(label, phrase, build_fd, sentinel=None):
            called = {"run": 0, "client": 0}

            def _no_run(*a, **k):
                called["run"] += 1
                return {"ended_by": "complete", "turns": 0, "day_run_id": "ah"}

            def _no_client():
                called["client"] += 1
                return None

            plan_fd = build_fd()
            bad_argv = ["day_runtime.py", "--being", being, "--date", "2026-10-10",
                        "--spawned-at", "2026-10-10T12:00:00+00:00",
                        "--plan-fd", str(plan_fd)]
            buf = io.StringIO()
            code = None
            try:
                with mock.patch.object(dr, "run_day", _no_run), \
                        mock.patch.object(dr, "_make_client", _no_client), \
                        mock.patch.object(dr.file_lock, "locked_file", _spy_lock), \
                        mock.patch.object(sys, "argv", bad_argv), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(buf):
                    dr.main()
            except SystemExit as e:
                code = e.code
            text = buf.getvalue()
            leaked = bool(sentinel) and sentinel in text
            check(label,
                  code == 2 and phrase in text and not leaked
                  and called["run"] == 0 and called["client"] == 0
                  and locks == [],
                  f"code={code} phrase={phrase in text} leaked={leaked} "
                  f"run={called['run']} client={called['client']} locks={len(locks)}")

        def _empty_fd():
            raw = os.memfd_create("hearth-day-plan", os.MFD_CLOEXEC)
            return raw

        def _short_fd():
            raw = os.memfd_create("hearth-day-plan", os.MFD_CLOEXEC)
            os.write(raw, (20).to_bytes(4, "big") + _AH_INTENTION.encode()[:4])
            os.lseek(raw, 0, os.SEEK_SET)
            return raw

        def _over_fd():
            raw = os.memfd_create("hearth-day-plan", os.MFD_CLOEXEC)
            os.write(raw, (dr.oc.DAY_PLAN_PAYLOAD_MAX_BYTES + 1).to_bytes(4, "big"))
            os.lseek(raw, 0, os.SEEK_SET)
            return raw

        locks.clear()
        _ended("AH a missing plan ends the day honestly",
               "did not arrive", _empty_fd)
        locks.clear()
        _ended("AH a short plan ends the day honestly",
               "arrived incomplete", _short_fd, sentinel=_AH_INTENTION)
        locks.clear()
        _ended("AH an oversized plan ends the day honestly",
               "too large", _over_fd)

        def _empty_with_argv_plan():
            return _empty_fd()

        called = {"run": 0}

        def _no_run(*a, **k):
            called["run"] += 1
            return {"ended_by": "complete", "turns": 0, "day_run_id": "ah"}

        mixed_fd = _empty_with_argv_plan()
        mixed_argv = ["day_runtime.py", "--being", being, "--date", "2026-10-10",
                      "--spawned-at", "2026-10-10T12:00:00+00:00",
                      "--plan-fd", str(mixed_fd),
                      "--day-json", json.dumps({"intention": _AH_INTENTION})]
        buf = io.StringIO()
        code = None
        try:
            with mock.patch.object(dr, "run_day", _no_run), \
                    mock.patch.object(dr, "_make_client", lambda: None), \
                    mock.patch.object(sys, "argv", mixed_argv), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(buf):
                dr.main()
        except SystemExit as e:
            code = e.code
        text = buf.getvalue()
        check("AH a failed descriptor does not fall back to the command line",
              code == 2 and called["run"] == 0 and _AH_INTENTION not in text,
              f"code={code} run={called['run']} leaked={_AH_INTENTION in text}")

    # Older Conductor: --day-json + --spawned-at, no descriptor. Keep reading
    # the plan, say so, and do not echo it.
    seen_old: dict = {}

    def _rec_old(client, b, got, date, **kw):
        seen_old["day"] = got
        seen_old["mail"] = kw.get("mail_note")
        return {"ended_by": "complete", "turns": 0, "day_run_id": "ah"}

    old_day = {"model": "ollama/synthetic-r06", "intention": _AH_INTENTION,
               "opening_message": _AH_OPENING}
    old_argv = ["day_runtime.py", "--being", "probe_ah_day", "--date", "2026-10-10",
                "--day-json", json.dumps(old_day),
                "--mail-note", _AH_MAIL,
                "--spawned-at", "2026-10-10T12:00:00+00:00"]
    old_err = io.StringIO()
    with mock.patch.object(dr, "run_day", _rec_old), \
            mock.patch.object(dr, "_make_client", lambda: None), \
            mock.patch.object(sys, "argv", old_argv), \
            contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(old_err):
        dr.main()
    old_text = old_err.getvalue()
    check("AH an older Conductor is still read, and the announcement does not "
          "echo the plan",
          seen_old.get("day") == dr._day_from_json(json.dumps(old_day))
          and seen_old.get("mail") == _AH_MAIL
          and "older Conductor" in old_text
          and "command line" in old_text
          and _AH_INTENTION not in old_text
          and _AH_OPENING not in old_text
          and _AH_MAIL not in old_text,
          f"day_equal={seen_old.get('day') == dr._day_from_json(json.dumps(old_day))} "
          f"announced={'older Conductor' in old_text} "
          f"leaked={_AH_INTENTION in old_text or _AH_MAIL in old_text}")


# ===== AI. O3-05 — a day whose model gives no answer does not strand the being
# (Final readiness review, 2026-10-11.) A day naming a local model that is not
# running moved the being onto it, the arrival failed, eight wrap prompts were
# still sent into the same dead model, and the being was left on it — so the
# next Lounge message failed too. Now: a day whose FIRST turn fails sends no
# wrap prompt, and a being the day had moved onto that model is put back on
# the model it had before the day, under its lease, with a plain day-log line.
def _section_ai_day_model_gave_no_answer() -> None:
    import contextlib
    from unittest import mock
    import being_config
    import model_swap
    import orchestra_common as oc
    import turn_lease
    import yaml

    print("\n===== AI. O3-05 — the day's model gives no answer: put back, no wrap =====")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        homes, manifests = root / "homes", root / "manifests"
        homes.mkdir()
        manifests.mkdir()
        _x_roster(root)
        being = "probe_ai_day"
        date = "2026-07-14"
        published: list[dict] = []
        runlogs: list[str] = []
        kinds: list[str] = []
        swaps_leased: list[tuple] = []
        box: dict = {"fx": None, "on_arrival": None}

        def _write_manifest():
            (manifests / f"{being}.yaml").write_text(yaml.safe_dump({
                "schema_version": 1, "status": "active", "name": being,
                "agent_id": "agent-ai-synthetic",
                "capabilities": {"autonomy": True}}), encoding="utf-8")

        def _manifest_runtime():
            doc = yaml.safe_load((manifests / f"{being}.yaml")
                                 .read_text(encoding="utf-8"))
            return doc.get("runtime") or {}

        def _fake_do_turn(client, b, agent_id, prompt, kind, **kw):
            kinds.append(kind)
            if kind == "arrival":
                if box["on_arrival"] is not None:
                    box["on_arrival"](box["fx"])
                if box.get("arrival_busy"):
                    raise oc.LeaseBusy("synthetic: another surface's turn")
                raise ConnectionError("SENTINEL-AI http://127.0.0.1:9 refused")
            if box.get("agency_fails"):
                raise ConnectionError("SENTINEL-AI http://127.0.0.1:9 refused")
            return ("", {"total_tokens": 5, "step_count": 1}, [])

        real_swap = model_swap.two_step_model_swap

        def _rec_swap(client, agent_id, target, **kw):
            swaps_leased.append((target, oc.lease_busy(being)))
            return real_swap(client, agent_id, target, **kw)

        patches = [
            mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", root / "mo.json"),
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                              root / "prof.json"),
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", root / "ov.json"),
            mock.patch.object(model_swap, "two_step_model_swap", _rec_swap),
            mock.patch.object(being_config, "BEINGS_ROOT", manifests),
            mock.patch.object(turn_lease, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "LEASES_DIR", root / "leases"),
            mock.patch.dict(os.environ, {
                "HEARTH_TURN_STORE": str(root / "turns.sqlite3"),
                "HEARTH_WARNINGS_DIR": str(root / "warnings")}),
            mock.patch.object(oc, "LEASE_WAIT_TIMEOUT_S", 0.0),
            mock.patch.object(oc, "ledger_total", lambda b, d: {
                "cost_usd": 0.0, "total_tokens": 0, "turns": 0}),
            mock.patch.object(oc, "halt_active", lambda: False),
            mock.patch.object(oc, "pause_active", lambda b: False),
            mock.patch.object(oc, "day_should_wait", lambda b: False),
            mock.patch.object(oc, "floor_active", lambda b: False),
            mock.patch.object(dr, "do_turn", _fake_do_turn),
            mock.patch.object(dr, "_runlog", lambda b, d, r, m: runlogs.append(m)),
            mock.patch.object(dr, "_publish_status",
                              lambda b, r, **f: published.append(dict(f))),
            mock.patch.object(dr, "_record_day_in_memory", lambda *a, **k: True),
            mock.patch.object(dr, "_install_signal_handlers", lambda: None),
            mock.patch.object(dr.warnings_ledger, "note", lambda kind, msg: None),
            mock.patch.object(dr.time, "sleep", lambda *a, **k: None),
        ]

        def _run(model, *, on_arrival=None, prepare=None, plan=None):
            published.clear(); runlogs.clear(); kinds.clear()
            swaps_leased.clear()
            _write_manifest()
            fx = _XLetta()
            if prepare is not None:
                prepare(fx)
            box["fx"], box["on_arrival"] = fx, on_arrival
            res = dr.run_day(fx, being, {"model": model, **(plan or {})}, date,
                             beings_root=homes, dry_run=False)
            return fx, res, (published[-1] if published else {})

        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            dr._STOP["requested"] = False

            # (a) the day moved the being onto its model; the first turn fails.
            fx, res, final = _run(X_LLAMA)
            check("AI(a) the being is put BACK on the model it had before the "
                  "day, and the manifest says so with nothing owed",
                  fx.cfg.handle == "ollama/current"
                  and fx.naked_swaps == [X_LLAMA, "ollama/current"]
                  and _manifest_runtime().get("model") == "ollama/current"
                  and (_manifest_runtime().get("model_pending") or {})
                  .get("handle") != X_LLAMA,
                  f"handle={fx.cfg.handle} swaps={fx.naked_swaps} "
                  f"runtime={_manifest_runtime()}")
            check("AI(a) the move back ran under the being's turn lease",
                  swaps_leased == [(X_LLAMA, True), ("ollama/current", True)],
                  f"swaps_leased={swaps_leased}")
            check("AI(a) NO wrap prompt and no agency turn went to the model "
                  "that did not answer",
                  kinds == ["arrival"], f"kinds={kinds}")
            check("AI(a) the day ends with its own plain reason and the model "
                  "the being is on now",
                  res.get("ended_by") == "model_no_answer"
                  and final.get("ended_by") == "model_no_answer"
                  and final.get("phase") == "ended"
                  and final.get("model") == "ollama/current",
                  f"res={res} final={final}")
            said = " | ".join(runlogs)
            check("AI(a) the day log says what happened in plain words, by "
                  "handle and TYPE only",
                  f"the day's model {X_LLAMA} did not answer any turn of this "
                  f"day" in said
                  and "was put back on ollama/current, the model it had before "
                  "the day" in said
                  and "wrap SKIPPED" in said
                  and "SENTINEL" not in said and "127.0.0.1" not in said
                  and "agent-" not in said, f"runlogs={runlogs}")

            # (b) another surface moved the being meanwhile: left as it is.
            def _moved_elsewhere(fx):
                fx.cfg = _XCfg(X_API, 180000, 4096, 0.7, 1024)

            fx, res, final = _run(X_LLAMA, on_arrival=_moved_elsewhere)
            check("AI(b) a being found on a model that is NOT the day's (moved "
                  "by another surface meanwhile) is left as it is",
                  fx.cfg.handle == X_API and fx.naked_swaps == [X_LLAMA]
                  and kinds == ["arrival"]
                  and any("left as it is" in m for m in runlogs),
                  f"handle={fx.cfg.handle} swaps={fx.naked_swaps} "
                  f"runlogs={runlogs}")

            # (c) the move back itself fails: said plainly, never raised.
            def _break_writes(fx):
                fx.fail_on, fx.fail_exc = fx.n_updates + 1, ConnectionError

            fx, res, final = _run(X_LLAMA, on_arrival=_break_writes)
            check("AI(c) a move back that fails is said plainly (where the "
                  "being may be, what to do) and the day still ends cleanly",
                  res.get("ended_by") == "model_no_answer"
                  and final.get("phase") == "ended"
                  and any("putting the being back on ollama/current failed "
                          "(ConnectionError)" in m and "Well-Being Center" in m
                          for m in runlogs),
                  f"res={res} runlogs={runlogs}")

            # (d) a day already on its model: nothing to put back, no write.
            def _already_there(fx):
                fx.cfg = _XCfg(X_LLAMA, 118000, 8192, 0.6, 1024)

            fx, res, final = _run(X_LLAMA, prepare=_already_there)
            check("AI(d) a day that did NOT move the being changes no model "
                  "when its first turn fails (error ending, no wrap)",
                  res.get("ended_by") == "error" and fx.n_updates == 0
                  and fx.cfg.handle == X_LLAMA and kinds == ["arrival"],
                  f"res={res} updates={fx.n_updates} kinds={kinds}")

            # (e) the model stage itself fails AFTER the handle moved.
            def _fail_second_write(fx):
                fx.fail_on, fx.fail_exc = 2, RuntimeError

            fx, res, final = _run(X_LLAMA, prepare=_fail_second_write)
            said = " | ".join(runlogs)
            check("AI(e) a move that fails partway puts the being back before "
                  "any turn is sent, and the day log says so",
                  res.get("ended_by") == "model_swap_error" and kinds == []
                  and fx.cfg.handle == "ollama/current"
                  and final.get("model") == "ollama/current"
                  and f"the move to {X_LLAMA} failed (RuntimeError)" in said
                  and "was put back on ollama/current" in said
                  and "No turn was sent" in said,
                  f"res={res} handle={fx.cfg.handle} final={final} "
                  f"runlogs={runlogs}")

            # (f) the arrival never ran (another surface held the being), and
            # then every agency turn failed: still no turn completed.
            box["arrival_busy"] = box["agency_fails"] = True
            try:
                fx, res, final = _run(X_LLAMA)
            finally:
                box["arrival_busy"] = box["agency_fails"] = False
            check("AI(f) no arrival and only failed agency turns: the same "
                  "ending — put back, no wrap prompt",
                  res.get("ended_by") == "model_no_answer"
                  and fx.cfg.handle == "ollama/current"
                  and "wrap" not in kinds
                  and kinds.count("map") == dr.MAX_CONSECUTIVE_FAILED_TURNS,
                  f"res={res} handle={fx.cfg.handle} kinds={kinds}")

            # (h) review (GLM W3a #1): the same dead model, but the day ends
            # HARD — Stop all (HALT) after the first failed turn. No wrap, no
            # archive, nothing changed; the day log names the model and what
            # to do. It used to say nothing at all.
            halt = {"on": False}

            def _fails_then_halt(client, b, agent_id, prompt, kind, **kw):
                kinds.append(kind)
                if kind == "arrival":
                    raise oc.LeaseBusy("synthetic: another surface's turn")
                halt["on"] = True            # Stop all is pressed meanwhile
                raise ConnectionError("SENTINEL-AI http://127.0.0.1:9 refused")

            with mock.patch.object(dr, "do_turn", _fails_then_halt), \
                    mock.patch.object(oc, "halt_active", lambda: halt["on"]):
                fx, res, final = _run(X_LLAMA)
            said = " | ".join(runlogs)
            check("AI(h) a dead model and Stop all (a hard end): nothing is "
                  "changed, and the day log names the model, where the being "
                  "may still be and the remedy — never silence",
                  res.get("ended_by") == "halted"
                  and fx.cfg.handle == X_LLAMA and fx.naked_swaps == [X_LLAMA]
                  and "wrap" not in kinds
                  and f"the day's model {X_LLAMA} did not answer any turn of "
                      f"this day, and the day ended hard (halted)" in said
                  and "was NOT put back on ollama/current" in said
                  and "apply ollama/current in the Well-Being Center" in said
                  and "SENTINEL" not in said and "agent-" not in said,
                  f"res={res} handle={fx.cfg.handle} kinds={kinds} "
                  f"runlogs={runlogs}")

            # (i) the same, ended hard by a watchdog (not Stop all): the
            # being IS put back, under its lease, with no wrap and no archive.
            real_loop_ends = dr.NO_WRAP_ENDS
            with mock.patch.object(dr, "NO_WRAP_ENDS",
                                   real_loop_ends | {"error"}):
                box["arrival_busy"] = box["agency_fails"] = True
                try:
                    fx, res, final = _run(X_LLAMA)
                finally:
                    box["arrival_busy"] = box["agency_fails"] = False
            said = " | ".join(runlogs)
            check("AI(i) a dead model and a hard end that is not Stop all: "
                  "the being is put back under its lease (no wrap sent), and "
                  "the day keeps its own hard ending",
                  res.get("ended_by") == "error"
                  and fx.cfg.handle == "ollama/current"
                  and swaps_leased[-1:] == [("ollama/current", True)]
                  and "wrap" not in kinds and "wrap SKIPPED" not in said
                  and "(the day ended hard: error)" in said
                  and "was put back on ollama/current" in said
                  and final.get("model") == "ollama/current",
                  f"res={res} handle={fx.cfg.handle} final={final} "
                  f"runlogs={runlogs}")

            # (k) review (GLM W3a #7): no turn completed AND the failed turn
            # still billed up to the hard $ stop, which ended the day. The
            # being is put back as in (f), but the day keeps the money stop's
            # own label — it used to be relabelled model_no_answer, and the
            # final status never said the ceiling had fired.
            box["arrival_busy"] = box["agency_fails"] = True
            try:
                with mock.patch.object(oc, "ledger_total", lambda b, d: {
                        "cost_usd": 3.0 if "map" in kinds else 0.0,
                        "total_tokens": 0, "turns": kinds.count("map")}):
                    fx, res, final = _run(X_LLAMA, plan={"cost_ceiling": 2.5})
            finally:
                box["arrival_busy"] = box["agency_fails"] = False
            said = " | ".join(runlogs)
            check("AI(k) no turn completed and the cost ceiling ended the "
                  "day: the day keeps 'cost_ceiling' (result and final "
                  "status); the being is still put back and the day log "
                  "still says the model did not answer; no wrap prompt",
                  res.get("ended_by") == "cost_ceiling"
                  and final.get("ended_by") == "cost_ceiling"
                  and fx.cfg.handle == "ollama/current"
                  and final.get("model") == "ollama/current"
                  and kinds.count("map") == 1 and "wrap" not in kinds
                  and f"the day's model {X_LLAMA} did not answer any turn "
                      f"of this day" in said
                  and "day ended: cost_ceiling" in said,
                  f"res={res} handle={fx.cfg.handle} kinds={kinds} "
                  f"final_end={final.get('ended_by')} runlogs={runlogs}")

            # (l) Stop after a move and no completed turn keeps that reason.
            # (m) A turn cap after a move and no completed turn is the model
            # not answering: the cap keeps its reason only when a turn completed.
            box["arrival_busy"] = box["agency_fails"] = True
            try:
                with mock.patch.object(dr, "_read_stop_requested",
                                       lambda *a, **k: kinds.count("map") >= 1):
                    fx, res, final = _run(X_LLAMA)
            finally:
                box["arrival_busy"] = box["agency_fails"] = False
            check("AI(l) Stop after a move and no completed turn keeps "
                  "'stopped' (result and final status); no wrap prompt",
                  res.get("ended_by") == "stopped"
                  and final.get("ended_by") == "stopped"
                  and "wrap" not in kinds,
                  f"res={res} kinds={kinds} final={final.get('ended_by')}")
            box["arrival_busy"] = box["agency_fails"] = True
            try:
                fx, res, final = _run(X_LLAMA, plan={"turn_cap": 1})
            finally:
                box["arrival_busy"] = box["agency_fails"] = False
            check("AI(m) a turn cap after a move and no completed turn is "
                  "'model_no_answer'; no wrap prompt",
                  res.get("ended_by") == "model_no_answer"
                  and final.get("ended_by") == "model_no_answer"
                  and "wrap" not in kinds,
                  f"res={res} kinds={kinds} final={final.get('ended_by')}")

            # (j) review (GLM W3a #2): the model DID answer one turn — the
            # pause notice — before every agency turn failed. That is not a
            # model that "did not answer any turn": no put-back, no such line.
            asked = {"n": 0}

            def _pause_once(b):
                asked["n"] += 1
                return asked["n"] == 1

            def _only_the_notice_answers(client, b, agent_id, prompt, kind, **kw):
                kinds.append(kind)
                if kind == "arrival":
                    raise oc.LeaseBusy("synthetic: another surface's turn")
                if kind == "pause":
                    return ("", {"total_tokens": 5, "step_count": 1}, [])
                raise ConnectionError("SENTINEL-AI http://127.0.0.1:9 refused")

            with mock.patch.object(dr, "do_turn", _only_the_notice_answers), \
                    mock.patch.object(oc, "pause_active", _pause_once):
                fx, res, final = _run(X_LLAMA)
            said = " | ".join(runlogs)
            check("AI(j) a completed pause-notice turn counts as an answer: "
                  "the day log does not say the model answered nothing, and "
                  "the being is not moved",
                  "pause" in kinds and res.get("ended_by") == "error"
                  and fx.cfg.handle == X_LLAMA and fx.naked_swaps == [X_LLAMA]
                  and "did not answer any turn" not in said,
                  f"res={res} kinds={kinds} handle={fx.cfg.handle} "
                  f"runlogs={runlogs}"[:900])

            # (g) one completed turn is enough for the day to close as before.
            def _fake_one_good(client, b, agent_id, prompt, kind, **kw):
                kinds.append(kind)
                if kind == "arrival":
                    return ("", {"total_tokens": 5, "step_count": 1}, [])
                if kind == "wrap":
                    return ("", {"total_tokens": 5, "step_count": 1}, [])
                raise ConnectionError("SENTINEL-AI later failure")

            with mock.patch.object(dr, "do_turn", _fake_one_good):
                fx, res, final = _run(X_LLAMA)
            check("AI(g) a day with a completed turn that later fails keeps "
                  "the being on the day's model and wraps as before",
                  res.get("ended_by") == "error" and fx.cfg.handle == X_LLAMA
                  and fx.naked_swaps == [X_LLAMA]
                  and kinds.count("wrap") == len(dr.WRAP_STEPS),
                  f"res={res} handle={fx.cfg.handle} kinds={kinds}")

    check("AI containment: nothing under real /mnt/vault/beings/",
          not (REAL_BEINGS / "probe_ai_day").exists())


# ===== AJ. O3-03 — the daybook's Today heading is the day's own date =========
# The daybook is created once; the end-of-day prune empties Today but keeps
# its heading. From the second day on the page read "Today — <day 1>" with no
# "began …" line and no almanac line, and each archived copy carried the first
# day's date inside it.
def _section_aj_today_heading_follows_the_day() -> None:
    print("\n===== AJ. O3-03 — the daybook's Today heading follows the day =====")
    d1, d2, d3 = "2026-07-14", "2026-07-15", "2026-07-16"

    def _open(being, homes, date, almanac=None):
        dr._open_today(being, date=date, time="09:05", model="ollama/aj",
                       budget_cap=7, ceiling="unknown", almanac_line=almanac,
                       beings_root=homes)

    with tempfile.TemporaryDirectory() as td:
        homes = Path(td) / "homes"
        being = "probe_aj_page"
        world.init_daybook(being, date=d1, time="08:00", model="ollama/aj",
                           budget_cap=7, ceiling="unknown", beings_root=homes)
        world.append(being, "Today", "- [map @ 08:10] a first-day line",
                     beings_root=homes)
        world.append(being, "For tomorrow-me", "keep this", beings_root=homes)
        world.append(being, "Open loops", "- an open loop", beings_root=homes)
        same = world.read_daybook(being, beings_root=homes)
        _open(being, homes, d1)
        check("AJ a page already headed for this date is left byte-for-byte "
              "(a restart on the same date)",
              world.read_daybook(being, beings_root=homes) == same)
        world.archive_then_prune(being, d1, "run1", beings_root=homes)
        stale = world.read_daybook(being, beings_root=homes)
        _open(being, homes, d2, almanac="Today is a synthetic almanac day.")
        page = world.read_daybook(being, beings_root=homes)
        _pre, secs = world._split_sections(page)
        today = world._find_section(secs, "Today")
        check("AJ the defect is real in this rig: after day 1 the pruned page "
              "still says day 1",
              f"## Today — {d1}" in stale and "began " not in stale,
              f"stale={stale!r}")
        check("AJ day 2 opens under its OWN date, with the began line and the "
              "almanac line, exactly as a fresh page does",
              today is not None and today[0] == f"Today — {d2}"
              and [ln for ln in today[1] if ln.strip()] == [
                  "began 09:05 · model ollama/aj · budget 7 turns / unknown",
                  "Today is a synthetic almanac day."]
              and d1 not in page, f"page={page!r}")
        check("AJ ... and nothing else on the page is touched (what was "
              "carried forward, the note for tomorrow, the section order)",
              "- an open loop" in page and "keep this" in page
              and [s_[0] for s_ in secs] == [
                  "Carried forward", f"Today — {d2}", "Open loops",
                  "Room notes (today)", "Notes for Grant", "For tomorrow-me"],
              f"sections={[s_[0] for s_ in secs]}")
        # a day that was never closed: its lines are kept, marked, under the
        # new day's opening — never passed off as today's.
        world.append(being, "Today", "- [map @ 10:00] a second-day line",
                     beings_root=homes)
        _open(being, homes, d3)
        _pre, secs = world._split_sections(
            world.read_daybook(being, beings_root=homes))
        today = world._find_section(secs, "Today")
        body = [ln for ln in today[1] if ln.strip()]
        check("AJ lines left under an older heading (a day never closed) are "
              "kept below the new opening and marked as carried over",
              today[0] == f"Today — {d3}" and body[0].startswith("began 09:05")
              and "carried over from the page headed" in body[1]
              and f"Today — {d2}" in body[1]
              and "- [map @ 10:00] a second-day line" in body, f"body={body}")

    # the whole day: two days through run_day; the second day's archived copy
    # carries the second day's date inside it.
    with tempfile.TemporaryDirectory() as td, _n2c_rig(Path(td)) as rig:
        import letta_mock_upstream as lmu
        being = "probe_aj_days"
        for date in (d1, d2):
            up = _n2c_upstream(lmu.OK_STREAM, N2C_LOCAL)
            dr.run_day(_n2c_client(up, being), being, _n2c_day(1), date,
                       beings_root=rig.homes, dry_run=False)
        arcs = rig.archives(being, d2)
        text = arcs[0].read_text(encoding="utf-8") if arcs else ""
        check("AJ run_day: the second day's archived page is headed with the "
              "second day's date and has its began line",
              len(arcs) == 1 and f"## Today — {d2}" in text
              and f"Today — {d1}" not in text and "began " in text
              and f"model {N2C_LOCAL}" in text, f"text={text[:300]!r}")

    check("AJ containment: nothing under real /mnt/vault/beings/",
          not any((REAL_BEINGS / b).exists()
                  for b in ("probe_aj_page", "probe_aj_days")))


# ===== AK. O3-04 — the time of day is local, like the date beside it =========
def _section_ak_local_time_of_day() -> None:
    import json as _j
    from datetime import datetime, timezone
    from unittest import mock
    import orchestra_common as oc

    print("\n===== AK. O3-04 — the day's time of day is in the program's zone =====")
    # 2026-10-12 13:07 UTC = 09:07 in New York (EDT) = 22:07 in Tokyo.
    fixed = datetime(2026, 10, 12, 13, 7, tzinfo=timezone.utc)
    with tempfile.TemporaryDirectory() as td:
        prog = Path(td) / "program.json"
        with mock.patch.object(oc, "PROGRAM_PATH", prog), \
                mock.patch.object(oc, "utc_now", lambda: fixed):
            saved_tz = dict(dr._DAY_TZ)
            saved_world_tz = dict(world._DISPLAY_TZ)
            STAMP = "2026-10-12T13:07:00Z"     # how room state stores a visit
            try:
                dr._DAY_TZ["tz"] = None
                world.set_display_timezone(None)
                unset = dr._hhmm()       # run_day called directly: the default
                when_unset = world._fmt_when(STAMP)
                prog.write_text(_j.dumps({"timezone": "Asia/Tokyo"}))
                dr._use_program_timezone()
                tokyo = dr._hhmm()
                when_tokyo = world._fmt_when(STAMP)
                room_tokyo = world.render_room_state_being(
                    {"place": "Garden", "visits": 2, "last_visited": STAMP})
                prog.unlink()
                dr._use_program_timezone()
                missing = dr._hhmm()
                prog.write_text("{not json")
                dr._use_program_timezone()
                broken = dr._hhmm()
                prog.write_text(_j.dumps({"timezone": "America/New_York"}))
                dr._use_program_timezone()
                ny = dr._hhmm()
                when_ny = world._fmt_when(STAMP)
                when_naive = world._fmt_when("2026-10-12T13:07:00")
                when_bad = (world._fmt_when("not a time"), world._fmt_when(None))
                card = world.render_arrival(
                    oc.now_local(oc.read_json(prog, {})).strftime("%Y-%m-%d"),
                    dr._hhmm(), None, None)
                # main() is what reads the program, once, for a live day.
                seen = {}

                def _rec_run_day(client, being, day, date, **kw):
                    seen["hhmm"] = dr._hhmm()
                    return {"ended_by": "complete", "turns": 0,
                            "day_run_id": "ak"}

                prog.write_text(_j.dumps({"timezone": "Asia/Tokyo"}))
                dr._DAY_TZ["tz"] = None
                import contextlib
                import io
                with mock.patch.object(dr, "run_day", _rec_run_day), \
                        mock.patch.object(dr, "_make_client", lambda: None), \
                        mock.patch.object(sys, "argv", [
                            "day_runtime.py", "--being", "probe_ak_day",
                            "--date", "2026-10-12"]), \
                        contextlib.redirect_stdout(io.StringIO()):
                    dr.main()
            finally:
                dr._DAY_TZ.clear()
                dr._DAY_TZ.update(saved_tz)
                world._DISPLAY_TZ.clear()
                world._DISPLAY_TZ.update(saved_world_tz)
    check("AK a room card's 'last visited' stamp is local too, with its zone "
          "named (13:07 UTC reads '09:07 EDT' in New York, '22:07 JST' in "
          "Tokyo) — never an unlabelled UTC time beside a local date",
          when_ny == "2026-10-12 09:07 EDT"
          and when_tokyo == "2026-10-12 22:07 JST"
          and "last visited 2026-10-12 22:07 JST" in room_tokyo
          and "13:07" not in room_tokyo,
          f"ny={when_ny!r} tokyo={when_tokyo!r} room={room_tokyo!r}")
    check("AK the stamp falls back to the Hearth's default zone before the "
          "program is read; a stored stamp with no zone is read as UTC; an "
          "unreadable one is shown as it is and 'never' stays 'never'",
          when_unset == "2026-10-12 09:07 EDT"
          and when_naive == "2026-10-12 09:07 EDT"
          and when_bad == ("not a time", "never"),
          f"unset={when_unset!r} naive={when_naive!r} bad={when_bad!r}")
    check("AK the time the being is shown follows the program's timezone "
          "(13:07 UTC reads 09:07 in New York, 22:07 in Tokyo) — not UTC",
          ny == "09:07" and tokyo == "22:07", f"ny={ny} tokyo={tokyo}")
    check("AK a missing or unreadable program — and a run_day called without "
          "main() — falls back to the Hearth's default zone, never raising",
          missing == "09:07" and broken == "09:07" and unset == "09:07",
          f"missing={missing} broken={broken} unset={unset}")
    check("AK a live day launched through main() takes the program's zone "
          "before its first turn",
          seen.get("hhmm") == "22:07", f"seen={seen}")
    check("AK the arrival card's date and time now agree (one zone)",
          "2026-10-12" in card and "09:07" in card and "13:07" not in card,
          f"card={card[:200]!r}")


def _section_al_stop_is_one_closing_turn() -> None:
    import json as _j
    from unittest import mock
    import orchestra_common as oc

    print("\n===== AL. O3-13 — on Stop the day closes with at most one turn =====")
    being = "probe_al_stop"

    def _wrap(stop_at_start: bool, stop_after: int | None = None,
              sigterm: bool = False):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "beings"
            scp = root / being / "Memory" / "session_control.json"
            scp.parent.mkdir(parents=True)
            scp.write_text(_j.dumps({"stop_requested": stop_at_start}))
            sent, logs = [], []

            def _fake_do_turn(client, b, agent_id, prompt, kind, **kw):
                sent.append(prompt)
                if stop_after is not None and len(sent) == stop_after:
                    scp.write_text(_j.dumps({"stop_requested": True}))

            with mock.patch.object(dr, "do_turn", _fake_do_turn), \
                    mock.patch.object(dr, "_runlog",
                                      lambda b, d, r, line: logs.append(line)), \
                    mock.patch.object(dr, "_own_turn_unresolved",
                                      lambda b, rec: False), \
                    mock.patch.object(oc, "halt_active", lambda: False), \
                    mock.patch.dict(dr._STOP, {"requested": sigterm}):
                dr.run_wrap(None, being, "agent-al", "2026-10-11",
                            beings_root=root, day_run_id="al")
            return sent, logs

    sent, logs = _wrap(True)
    check("AL(a) a day the Steward stopped closes with ONE turn — the plain "
          "closing prompt — not the eight wrap steps, and the day log says so",
          sent == [dr.STOP_CLOSING_STEP[1]]
          and any("wrap shortened: Stop" in x for x in logs),
          f"sent={len(sent)} logs={logs}")
    sent, logs = _wrap(False, stop_after=2)
    check("AL(b) a Stop pressed while the wrap is running: the step in flight "
          "finishes and NO further turn is sent",
          sent == [p for _t, p in dr.WRAP_STEPS[:2]]
          and any("wrap shortened: Stop" in x for x in logs),
          f"sent={len(sent)} logs={logs}")
    sent, logs = _wrap(False)
    check("AL(c) with no Stop the wrap is unchanged (all its steps, in order)",
          sent == [p for _t, p in dr.WRAP_STEPS]
          and not any("shortened" in x for x in logs),
          f"sent={len(sent)} logs={logs}")
    sent, logs = _wrap(True, sigterm=True)
    check("AL(d) a service shutdown (SIGTERM) still sends nothing at all",
          sent == [] and any("SIGTERM" in x for x in logs),
          f"sent={len(sent)} logs={logs}")
    words = dr.STOP_CLOSING_STEP[1]
    check("AL(e) the closing prompt is the Hearth's own plain line and asks "
          "for nothing",
          words.startswith("[Hearth] ") and "one closing turn" in words
          and "?" not in words and len(words) < 400, words)
    check("AL(f) the closing prompt does not promise the daybook is filed "
          "whatever happens: an unsettled closing turn is not archived, so "
          "the filing is promised only for a turn that finishes cleanly "
          "(Kimi L9)",
          "filed after this turn" not in words
          and "finished cleanly, your daybook is filed" in words, words)


def _section_am_almanac_latch_after_arrival() -> None:
    """C2: the day's almanac latch is written only after the arrival turn
    completes. A skipped, stopped, or failed arrival leaves it so the Lounge
    can still say the line."""
    from unittest import mock
    import being_config
    import orchestra_common as oc
    import turn_lease

    print("\n===== AM. the almanac latch waits for a completed arrival =====")
    import contextlib
    being = "probe-alm-latch"
    date = "2026-09-22"   # first day of autumn — the line fires

    def _latch(root: Path) -> bool:
        return (root / being / "Steward" / "almanac_state.json").is_file()

    def _run(root: Path, *, fail: bool = False, stop: bool = False,
             skip: bool = False):
        kinds: list = []

        def _fake_do_turn(client, b, agent_id, prompt, kind, **kw):
            kinds.append(kind)
            if fail and kind == "arrival":
                raise RuntimeError("arrival did not complete")
            if kind not in ("arrival", "pause", "wrap"):
                return ("", {"total_tokens": 1, "step_count": 1},
                        [dr.Call("end_day", {"note": ""}, "c", "")])
            return ("", {"total_tokens": 1, "step_count": 1}, [])

        patches = [
            mock.patch.object(being_config, "load", lambda b: {
                "schema_version": 1, "agent_id": "agent-am", "status": "active"}),
            mock.patch.object(being_config, "capability",
                              lambda b, name, default=False: True),
            mock.patch.object(being_config, "agent_id_for", lambda b: "agent-am"),
            mock.patch.object(turn_lease, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "LEASES_DIR", root / "leases"),
            mock.patch.object(oc, "ledger_total", lambda b, d: {
                "cost_usd": 0.0, "total_tokens": 0, "turns": 0}),
            mock.patch.object(oc, "halt_active", lambda: False),
            mock.patch.object(oc, "pause_active", lambda b: False),
            mock.patch.object(oc, "day_should_wait", lambda b: False),
            mock.patch.object(oc, "floor_active", lambda b: False),
            mock.patch.object(dr, "do_turn", _fake_do_turn),
            mock.patch.object(dr, "_runlog", lambda *a, **k: None),
            mock.patch.object(dr, "_publish_status", lambda *a, **k: None),
            mock.patch.object(dr, "_record_day_in_memory", lambda *a, **k: True),
            mock.patch.object(dr, "_install_signal_handlers", lambda: None),
            mock.patch.object(dr, "_read_stop_requested", lambda *a, **k: stop),
            mock.patch.object(dr, "_cost_ceiling_reached", lambda *a, **k: skip),
            mock.patch.object(dr.time, "sleep", lambda *a, **k: None),
            mock.patch.dict(dr._STOP, {"requested": False}),
        ]
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            res = dr.run_day(NS(agents=NS(retrieve=lambda agent_id=None: NS(
                llm_config=NS(handle="ollama/current", model="ollama/current")),
                blocks=NS(list=lambda agent_id=None: []))),
                being, {"model": None}, date, beings_root=root, dry_run=False)
        return res, kinds, _latch(root)

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        failed = _run(root / "fail", fail=True)
        stopped = _run(root / "stop", stop=True)
        skipped = _run(root / "skip", skip=True)
        done = _run(root / "done")
    check("AM a failed, stopped, or skipped arrival does not spend the "
          "almanac latch",
          failed[2] is False and stopped[2] is False and skipped[2] is False,
          f"fail={failed[2]} stop={stopped[2]} skip={skipped[2]} "
          f"kinds={failed[1]} {stopped[1]} {skipped[1]}")
    check("AM a completed arrival writes the latch, so a later Lounge turn "
          "stays quiet",
          done[2] is True and done[0].get("ended_by") != "error",
          f"latch={done[2]} ended={done[0].get('ended_by')} kinds={done[1]}")


def _main_without_the_live_orchestra_tree() -> int:
    """Run main() with the Orchestra root pointed at a tempdir. The day
    runner's runlog is built from oc.ORCHESTRA_ROOT at CALL time, so no section
    of this file can write the live /mnt/vault/orchestra tree — whether or not
    it remembered to patch _runlog. (2026-10-08: the post-swap and day-ending
    lines added under P2 made section U's unpatched run reach it.)"""
    import orchestra_common as oc
    saved, saved_prog = oc.ORCHESTRA_ROOT, oc.PROGRAM_PATH
    with tempfile.TemporaryDirectory(prefix="hearth-test-orchestra-") as td:
        oc.ORCHESTRA_ROOT = Path(td)
        # O3-04: the day's time of day reads the program's timezone, so the
        # program path is private too (no read of the live program.json).
        oc.PROGRAM_PATH = Path(td) / "program.json"
        try:
            return main()
        finally:
            oc.ORCHESTRA_ROOT, oc.PROGRAM_PATH = saved, saved_prog


if __name__ == "__main__":
    raise SystemExit(_main_without_the_live_orchestra_tree())
