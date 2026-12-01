#!/usr/bin/env python3
"""Hermetic units for the Almanac's pure half (WILD-04 build-now layer) —
temporal_grounding.compute_almanac_note / steward_dates / local_today.
NO Letta, NO server, NO files: state is passed in and returned (the sidecar
is the caller's).

Pins: a season turning fires exactly once per local date (the latch), resets
naturally on the next date and re-fires next year; the Steward-date MECHANISM
(recurring MM-DD + one-shot YYYY-MM-DD from a manifest `almanac:` mapping —
nothing populates it in code); malformed entries never cost a turn; midnight
edges resolve in the HOME timezone (America/New_York), not UTC; the
nothing-to-say path returns prev_state UNCHANGED (object identity — the
skip-the-sidecar-write signal); notes and state carry dates + plain words
only.

Run:  .venv/bin/python probes/probe_almanac_units.py
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
sys.path.insert(0, str(HERE.parent))

import temporal_grounding as tg  # noqa: E402
import config as hearth_config   # noqa: E402 — the real season table

SEASONS = hearth_config.ALMANAC_SEASONS

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    # ===== A. the season layer =====
    autumn = date(2026, 9, 22)
    note, st = tg.compute_almanac_note(autumn, SEASONS, [], None)
    check("A1 the autumn turning fires on its day",
          note == "[Hearth context] Today is the first day of autumn."
          and st.get("last_date") == "2026-09-22"
          and st.get("fired") == ["the first day of autumn"],
          f"note={note!r}")

    # (latch) the same day, later turn -> silence, state identity
    note2, st2 = tg.compute_almanac_note(autumn, SEASONS, [], st)
    check("A2 fire once at the crossing: same-day repeat is silent (identity)",
          note2 is None and st2 is st)

    # the next day -> ordinary silence; the latch date has moved on
    note3, st3 = tg.compute_almanac_note(date(2026, 9, 23), SEASONS, [], st)
    check("A3 the day after: silence (no drumbeat)", note3 is None and st3 is st)

    # next YEAR the season returns (recurrence is the point)
    note4, _st4 = tg.compute_almanac_note(date(2027, 9, 22), SEASONS, [], st)
    check("A4 the season returns next year",
          note4 is not None and "first day of autumn" in note4)

    # an ordinary day with empty state: silence, identity on the empty dict
    empty: dict = {}
    note5, st5 = tg.compute_almanac_note(date(2026, 7, 12), SEASONS, [], empty)
    check("A5 ordinary day -> silence; prev returned unchanged",
          note5 is None and st5 is empty)

    # all four turnings exist in the shipped table
    fires = [tg.compute_almanac_note(date(2026, m, d), SEASONS, [], None)[0]
             for (m, d, _l) in SEASONS]
    check("A6 all four shipped season turnings fire",
          all(f is not None for f in fires), str(fires))

    # ===== B. the Steward-date mechanism (nothing populates it in code) =====
    manifest_almanac = {
        "dates": [
            {"date": "09-01", "label": "the day the garden was planted"},
            {"date": "2026-12-01", "label": "the winter fair"},
            {"date": "junk", "label": "never parses"},
            {"date": "01-02"},                       # no label -> skipped
            "not-a-dict",
            {"date": "2026-13-99", "label": "impossible but harmless"},
        ]
    }
    dates = tg.steward_dates(manifest_almanac)
    check("B1 mechanism parses recurring + one-shot; malformed skipped",
          (None, 9, 1, "the day the garden was planted") in dates
          and (2026, 12, 1, "the winter fair") in dates
          and len([d for d in dates if d[3] == "never parses"]) == 0,
          str(dates))

    n_rec, _ = tg.compute_almanac_note(date(2026, 9, 1), SEASONS, dates, None)
    n_rec27, _ = tg.compute_almanac_note(date(2027, 9, 1), SEASONS, dates, None)
    check("B2 a recurring Steward date fires every year",
          n_rec is not None and "garden was planted" in n_rec
          and n_rec27 is not None and "garden was planted" in n_rec27)

    n_one, _ = tg.compute_almanac_note(date(2026, 12, 1), SEASONS, dates, None)
    n_one27, st_b3 = tg.compute_almanac_note(date(2027, 12, 1), SEASONS, dates,
                                             None)
    check("B3 a one-shot Steward date fires its year only",
          n_one is not None and "winter fair" in n_one and n_one27 is None
          and st_b3 is None or st_b3 == {},
          f"one={n_one!r} next_year={n_one27!r}")

    check("B4 a missing/None almanac mapping is simply empty",
          tg.steward_dates(None) == [] and tg.steward_dates("x") == [])

    # a season + a Steward date on the SAME day -> one joined line
    both = tg.steward_dates({"dates": [
        {"date": "09-22", "label": "one year since the first fire was lit"}]})
    n_both, st_both = tg.compute_almanac_note(date(2026, 9, 22), SEASONS,
                                              both, None)
    check("B5 co-occurring occasions join into ONE line",
          n_both is not None and n_both.count("[Hearth context]") == 1
          and "first day of autumn" in n_both
          and "first fire was lit" in n_both, f"note={n_both!r}")
    # a second turn that day: both labels latched
    n_both2, _ = tg.compute_almanac_note(date(2026, 9, 22), SEASONS, both,
                                         st_both)
    check("B6 the joined day latches both labels", n_both2 is None)

    # ===== C. midnight edges resolve in the HOME timezone =====
    before = tg.local_today(datetime(2026, 12, 21, 4, 59,
                                     tzinfo=timezone.utc), "America/New_York")
    after = tg.local_today(datetime(2026, 12, 21, 5, 1,
                                    tzinfo=timezone.utc), "America/New_York")
    check("C1 23:59 EST is still yesterday; 00:01 EST is the day",
          before == date(2026, 12, 20) and after == date(2026, 12, 21),
          f"before={before} after={after}")
    check("C2 a bad tz name falls back to UTC (never raises)",
          tg.local_today(datetime(2026, 12, 21, 4, 59, tzinfo=timezone.utc),
                         "Not/AZone") == date(2026, 12, 21))

    # winter solstice: the note fires only once EST midnight has crossed
    n_before, _ = tg.compute_almanac_note(before, SEASONS, [], None)
    n_after, _ = tg.compute_almanac_note(after, SEASONS, [], None)
    check("C3 the solstice waits for the home's own midnight",
          n_before is None and n_after is not None
          and "first day of winter" in n_after)

    # ===== D. leakage floor =====
    check("D1 note + state carry dates and plain words only",
          "2026-09-22" in str(st) and "agent" not in str(st).lower()
          and note.startswith("[Hearth context] "))

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
