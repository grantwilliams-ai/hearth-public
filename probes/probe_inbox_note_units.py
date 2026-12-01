#!/usr/bin/env python3
"""Hermetic units for scripts/inbox_note.py — the INN-04 Inbox Doorbell's pure
half. NO Letta, NO server, NO real beings/: every path is a tempdir.

Pins: the scan's file rules (regular files only; symlinks/subdirs/missing dir
excluded), the assess contract (fires only on NEW names; state unchanged —
object identity — when nothing is new; seen-set becomes the current listing so
removed files prune on the next material write), the note's leakage floor
(relative filenames + counts only — file CONTENT never appears), the MAX_NAMED
fold, and the day-side pending_since anchor semantics (cutoff 0.0 = every file
counts; only newer-than-cutoff counts).

Run:  .venv/bin/python probes/probe_inbox_note_units.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))

import inbox_note as ib  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    SECRET = "the-private-body-text-never-quoted"

    # ===== S. scan_inbox — the file rules =====
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        inbox = root / "inbox"
        inbox.mkdir()
        (inbox / "hands_run1.md").write_text(SECRET, encoding="utf-8")
        (inbox / "received_2026-07-12.md").write_text(SECRET, encoding="utf-8")
        (inbox / "subdir").mkdir()
        (inbox / "subdir" / "nested.md").write_text("x", encoding="utf-8")
        outside = root / "outside.md"
        outside.write_text("x", encoding="utf-8")
        os.symlink(outside, inbox / "link.md")

        entries = ib.scan_inbox(inbox)
        names = [n for n, _m in entries]
        check("S1 scan lists regular files only (symlink + subdir excluded)",
              names == ["hands_run1.md", "received_2026-07-12.md"],
              f"names={names}")
        check("S2 scan of a missing dir -> [] (doorbell stays silent)",
              ib.scan_inbox(root / "absent") == [])
        check("S3 scan of a file-not-dir -> []",
              ib.scan_inbox(outside) == [])

        # ===== A. assess — fires on NEW only; identity contract =====
        # (i) first run, items present -> note names them, seen = listing
        note, st = ib.assess(names, None, now_iso="2026-07-12T12:00:00+00:00")
        check("A1 first run with items fires one note naming both",
              note is not None and "inbox/hands_run1.md" in note
              and "inbox/received_2026-07-12.md" in note
              and "2 new items" in note, f"note={note!r}")
        check("A2 new state's seen-set is exactly the current listing",
              st.get("seen") == names and st.get("schema") == ib.STATE_SCHEMA,
              f"seen={st.get('seen')}")
        check("A3 leakage floor: file CONTENT never appears in note or state",
              SECRET not in (note or "") and SECRET not in str(st))

        # (ii) nothing new -> None + the SAME state object (skip-write signal)
        note2, st2 = ib.assess(names, st)
        check("A4 nothing new -> None and prev_state returned UNCHANGED (identity)",
              note2 is None and st2 is st)

        # (iii) one new file -> note names ONLY the new one; seen grows
        (inbox / "hands_run2.md").write_text(SECRET, encoding="utf-8")
        names3 = [n for n, _m in ib.scan_inbox(inbox)]
        note3, st3 = ib.assess(names3, st, now_iso="2026-07-12T13:00:00+00:00")
        check("A5 later arrival: note names ONLY the new file",
              note3 is not None and "inbox/hands_run2.md" in note3
              and "hands_run1.md" not in note3
              and "Something new" in note3, f"note={note3!r}")
        check("A6 seen-set grows to the full current listing",
              st3.get("seen") == names3)

        # (iv) removed files prune from seen on the next material write
        (inbox / "hands_run1.md").unlink()
        (inbox / "hands_run3.md").write_text("x", encoding="utf-8")
        names4 = [n for n, _m in ib.scan_inbox(inbox)]
        note4, st4 = ib.assess(names4, st3, now_iso="2026-07-12T14:00:00+00:00")
        check("A7 a removed file is pruned from seen when the next note fires",
              note4 is not None and "hands_run1.md" not in st4.get("seen", [])
              and st4.get("seen") == names4, f"seen={st4.get('seen')}")

        # (v) empty inbox + empty state -> silent, nothing written
        note5, st5 = ib.assess([], {}, now_iso="x")
        empty_prev = {}
        note6, st6 = ib.assess([], empty_prev)
        check("A8 empty inbox stays silent; empty prev returned unchanged",
              note5 is None and note6 is None and st6 is empty_prev)

        # (vi) malformed prev state -> treated as first run, never a raise
        note7, _st7 = ib.assess(names4, "not-a-dict")
        check("A9 malformed prev state degrades to first-run, no raise",
              note7 is not None)

        # ===== F. the MAX_NAMED fold =====
        many = [f"received_{i:02d}.md" for i in range(6)]
        noteF, _stF = ib.assess(many, {})
        check("F1 six new items: 3 named + 'and 3 more' + true count",
              noteF is not None and "and 3 more" in noteF
              and "6 new items" in noteF
              and noteF.count(".md") == 3, f"note={noteF!r}")

        # ===== P. pending_since — the day-side anchor =====
        entries_p = [("a.md", 100.0), ("b.md", 200.0), ("c.md", 300.0)]
        check("P1 cutoff 0.0 (never visited) -> every file counts",
              ib.pending_since(entries_p, 0.0) == 3)
        check("P2 only files newer than the visit count",
              ib.pending_since(entries_p, 200.0) == 1)
        check("P3 empty listing -> 0", ib.pending_since([], 0.0) == 0)
        check("P4 a bad mtime entry is skipped, never a raise",
              ib.pending_since([("a.md", "junk"), ("b.md", 500.0)], 100.0) == 1)

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
