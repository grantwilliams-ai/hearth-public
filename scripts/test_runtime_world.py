#!/usr/bin/env python3
"""Offline unit test for scripts/runtime_world.py — NO Letta, NO real beings/.

Every write goes under a tempfile dir passed as beings_root. The real
/mnt/vault/beings/ tree is never touched. Run:

    .venv/bin/python test_runtime_world.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent  # scripts/ — beside runtime_world.py
sys.path.insert(0, str(HERE))

import runtime_world as rw  # noqa: E402

REAL_BEINGS_ROOT = Path("/mnt/vault/beings")
BEING = "probe"  # clearly-fake sample slug (substrate is empty by design)

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def section_body(text: str, target: str) -> list[str]:
    _, secs = rw._split_sections(text)
    sec = rw._find_section(secs, target)
    return [ln for ln in (sec[1] if sec else []) if ln.strip()]


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # ── 1. room-state round-trip ────────────────────────────────────────
        s = rw.empty_room_state("Chamber")
        s.update({
            "last_visited": "2026-06-13T14:05:00Z",
            "visits": 2,
            "last_files_touched": ["notes.md"],
            "last_tools_used": ["chamber_write"],
            "pending_count": 0,
            "last_note": "tidied my notes on the runtime",
            "last_note_at": "2026-06-13T14:06:00Z",
        })
        rw.write_room_state(BEING, "Chamber", s, beings_root=root)
        back = rw.read_room_state(BEING, "Chamber", beings_root=root)
        same = all(back.get(k) == s.get(k) for k in (
            "place", "last_visited", "visits", "last_files_touched",
            "last_tools_used", "pending_count", "last_note", "last_note_at"))
        check("1 room-state round-trips", same,
              "all fields match after write→read")

        # ── 2. daybook append + read ────────────────────────────────────────
        rw.init_daybook(BEING, date="2026-06-13", time="09:14",
                        model="anthropic/claude-haiku-4-5",
                        budget_cap=12, ceiling=None, beings_root=root)
        rw.append(BEING, "Room notes (today)",
                  "- Chamber: tidied my notes", beings_root=root)
        db = rw.read_daybook(BEING, beings_root=root)
        check("2 daybook append + read",
              "- Chamber: tidied my notes" in db
              and "- Chamber: tidied my notes" in section_body(db, "Room notes"),
              "appended line read back under Room notes (today)")

        # ── 3. archive-then-prune happy path ────────────────────────────────
        rw.append(BEING, "Carried forward",
                  "- prior: revisit the lattice render", beings_root=root)
        rw.append(BEING, "Open loops",
                  "- finish the day-runtime sketch", beings_root=root)
        rw.append(BEING, "Open loops",
                  "- decide streak threshold", beings_root=root)
        rw.append(BEING, "Notes for Grant",
                  "- nothing urgent today", beings_root=root)
        rw.append(BEING, "For tomorrow-me",
                  "- start in Chamber, finish the sketch", beings_root=root)

        pre = rw.read_daybook(BEING, beings_root=root)
        arc_path, _ = rw.archive_then_prune(
            BEING, date="2026-06-13", run_id="abc123", beings_root=root)
        active = rw.read_daybook(BEING, beings_root=root)

        archive_ok = arc_path.is_file() and arc_path.read_text() == pre
        today_cleared = section_body(active, "Today") == []
        roomnotes_cleared = section_body(active, "Room notes") == []
        grant_cleared = section_body(active, "Notes for Grant") == []
        loops_cleared = section_body(active, "Open loops") == []
        carried = section_body(active, "Carried forward")
        loops_carried = ("- finish the day-runtime sketch" in carried
                         and "- decide streak threshold" in carried
                         and "- prior: revisit the lattice render" in carried)
        tomorrow_kept = ("- start in Chamber, finish the sketch"
                         in section_body(active, "For tomorrow-me"))
        began_gone = "began " not in active
        check("3 archive-then-prune happy path",
              archive_ok and today_cleared and roomnotes_cleared
              and grant_cleared and loops_cleared and loops_carried
              and tomorrow_kept and began_gone,
              f"archive==pre:{archive_ok} today_cleared:{today_cleared} "
              f"roomnotes_cleared:{roomnotes_cleared} grant_cleared:{grant_cleared} "
              f"loops→carried:{loops_carried} tomorrow_kept:{tomorrow_kept} "
              f"began_gone:{began_gone}")

        # ── 4. archive-then-prune FAILURE-SAFE ──────────────────────────────
        rw.init_daybook("probe2", date="2026-06-13", time="10:00",
                        model="ollama/qwen3:32b", budget_cap=8, ceiling=20000,
                        beings_root=root)
        rw.append("probe2", "Open loops", "- must survive the failed archive",
                  beings_root=root)
        pre_fs = rw.read_daybook("probe2", beings_root=root)

        orig = rw._write_archive

        def boom(path, text):  # noqa: ANN001
            raise OSError("simulated archive write failure")

        rw._write_archive = boom
        raised = False
        try:
            rw.archive_then_prune("probe2", date="2026-06-13", run_id="zzz",
                                  beings_root=root)
        except OSError:
            raised = True
        finally:
            rw._write_archive = orig

        unchanged = rw.read_daybook("probe2", beings_root=root) == pre_fs
        check("4 archive-then-prune failure-safe",
              raised and unchanged,
              f"archive raised:{raised} active daybook unchanged:{unchanged} "
              f"(prune did NOT run)")

        # ── 5. cards render without error ───────────────────────────────────
        states = {
            "Chamber": rw.read_room_state(BEING, "Chamber", beings_root=root),
            # Memory / Images / Mailbox / Neighborhood deliberately absent
        }
        try:
            map_card = rw.render_map(
                date="2026-06-13", time="09:14", states=states,
                threads_active_short="runtime build; preservation drill",
                mailbox_unread=1, neighborhood_new=2)
            room_with = rw.render_room_card(
                "Chamber", state=states["Chamber"],
                threads_here_line="On this thread: the runtime build.")
            room_without = rw.render_room_card("Memory")  # no state yet
            rendered_ok = all("[Hearth]" in c for c in
                              (map_card, room_with, room_without))
        except Exception as exc:  # noqa: BLE001
            rendered_ok = False
            map_card = room_with = room_without = f"ERROR: {exc}"
        check("5 cards render without error", rendered_ok,
              "map + room(with state) + room(no state) all rendered")

        # ── 6. arrival intention: present only when set ─────────────────────
        with_int = rw.render_arrival("2026-06-14", "09:00", "finish the guide",
                                     None, intention="GARDEN")
        without_int = rw.render_arrival("2026-06-14", "09:00", "finish the guide",
                                        None)
        check("6 arrival intention renders Grant note when set",
              "GARDEN" in with_int and "note from Grant" in with_int,
              "intention text + Grant-note label both present")
        check("6 arrival omits Grant note when no intention",
              "note from Grant" not in without_int,
              "no Grant-note label when intention is absent")

        # ── 7. pause notice renders the pause + reassurance ─────────────────
        pn = rw.render_pause_notice()
        check("7 pause notice mentions pause + reassurance",
              bool(pn) and "pause" in pn.lower() and "nothing is lost" in pn,
              "non-empty card naming the pause and 'nothing is lost'")

        # ── 8. custom opening_message fills placeholders; blank → default ────
        op = rw.render_arrival("2026-06-14", "09:00", "HANDOFF", "THREADS",
                               opening_message="Hi {date} {time} | {handoff} | {threads}")
        check("8 custom opening fills {date}/{time}/{handoff}/{threads}",
              op == "Hi 2026-06-14 09:00 | HANDOFF | THREADS",
              "all four placeholders substituted; default template replaced")
        op_blank = rw.render_arrival("2026-06-14", "09:00", "HANDOFF", "THREADS",
                                     opening_message="   ")
        check("8 blank opening_message → default template",
              op_blank.startswith("[Hearth] Good — you're home."),
              "blank falls back to the default arrival")

        # ── 9. custom intention_label vs default label ──────────────────────
        il = rw.render_arrival("d", "t", "h", "th",
                               intention="water", intention_label="For today:")
        check("9 custom intention_label used when intention present",
              "For today: water" in il and "note from Grant" not in il,
              "custom label replaces the default Grant-note label")
        il_blank = rw.render_arrival("d", "t", "h", "th",
                                     intention="water", intention_label="")
        check("9 blank intention_label → default label",
              "A note from Grant for today" in il_blank,
              "blank label falls back to the default")

        # ── 10. custom pause_message vs default ─────────────────────────────
        check("10 custom pause_message used",
              rw.render_pause_notice("Pause, please.") == "Pause, please.",
              "custom message replaces the default")
        check("10 blank/null pause_message → default",
              "nothing is lost" in rw.render_pause_notice("")
              and "nothing is lost" in rw.render_pause_notice(None),
              "blank and null both fall back to the default gentle message")

        # ── 11. O3: the "also awake" line (the Conductor's note) ────────────
        line = "Also awake in the Hearth right now: cedar."
        base = rw.render_arrival("2026-10-08", "09:00", "H", "T",
                                 hours_since_last=14.0)
        try:
            with_line = rw.render_arrival("2026-10-08", "09:00", "H", "T",
                                          hours_since_last=14.0, also_awake=line)
            custom = rw.render_arrival("2026-10-08", "09:00", "H", "T",
                                       opening_message="Hi {date}",
                                       also_awake=line)
            none_blank = (rw.render_arrival("2026-10-08", "09:00", "H", "T",
                                            hours_since_last=14.0,
                                            also_awake=None) == base
                          and rw.render_arrival("2026-10-08", "09:00", "H", "T",
                                                hours_since_last=14.0,
                                                also_awake="   ") == base)
            err = None
        except TypeError as e:          # the pre-O3 renderer has no also_awake
            with_line = custom = ""
            none_blank, err = False, f"TypeError: {e}"
        lines = with_line.split("\n")
        check("11 the also-awake line rides as its own line right after the "
              "greeting (default card)",
              len(lines) == len(base.split("\n")) + 1 and lines[1] == line
              and lines[0] == base.split("\n")[0], f"card={with_line!r} err={err}")
        check("11 a custom opening keeps the line; absent/blank renders the card "
              "byte-identically",
              custom == "Hi 2026-10-08\n" + line and none_blank,
              f"custom={custom!r} none_blank={none_blank} err={err}")

        # ── containment confirmation ────────────────────────────────────────
        # A bare stat of a non-existent path under the real root — reads no
        # being data — just to confirm the test wrote nothing there.
        real_probe = REAL_BEINGS_ROOT / BEING / ".runtime"
        real_probe2 = REAL_BEINGS_ROOT / "probe2" / ".runtime"
        no_real = not real_probe.exists() and not real_probe2.exists()
        check("containment: nothing under real /mnt/vault/beings/", no_real,
              f"{real_probe} absent: {not real_probe.exists()}; "
              f"{real_probe2} absent: {not real_probe2.exists()}")

        # ── sample renders for eyeballing ───────────────────────────────────
        print("\n" + "=" * 72)
        print("SAMPLE RENDERS (being='probe')")
        print("=" * 72)
        print("\n--- MAP CARD ---")
        print(map_card)
        print("\n--- ROOM CARD (Chamber, with state) ---")
        print(room_with)
        print("\n--- ROOM CARD (Memory, never visited) ---")
        print(room_without)

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 72)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 72)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
