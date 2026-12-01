#!/usr/bin/env python3
"""Hermetic probe — the context-weather note is latched only when it was given.

Closes GPT 6.1 Sol finding 12 (2026-10-10). The converse path used to write the
crossing into Steward/context_weather_state.json and queue the Steward's
"context weather" notice BEFORE the turn was dispatched. A dispatch that then
failed left the crossing recorded as announced, the being never told, and the
Steward's mirror saying it was.

What this pins, through the REAL /api/converse route with a fake Letta:

  A  a dispatch that fails (the POST cannot be made / the receipt cannot be
     written) leaves the sidecar unlatched and the Steward's stream without a
     weather notice; the NEXT successful turn carries the note exactly once,
     and the turn after it is silent
  B  a dispatch that succeeds latches once, the mirror notice rides once
  C  a restart between the failed turn and the next one keeps the pending note
  D  the first-eviction note, in the case that has no fill signal to re-derive
     it from (the in-memory count dropped, nothing saved): a failed dispatch
     leaves a durable one-shot "check again" marker, so the note is not lost
     across a restart; and W2's saved post-compaction flag is not consumed by a
     turn that never went out
  E  the dark Tier-3 card is not refreshed for a note that was not given
  F  delivery unknown (the run reports only a failed stop): note stays pending

Every fake is bounded: each scenario runs at most four turns, each turn one
fake create call.
"""
from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE))
sys.path.append(str(HERE / "fixtures"))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import test_converse_spine as spine  # noqa: E402 — imports server under the synthetic env

server = spine.server
NS = types.SimpleNamespace

_results: list[tuple[str, bool, str]] = []
ZONE_WORDS = "roughly 70%"
EVICTION_WORDS = "moved out of your live window"


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


def _main_thread(n_pairs: int) -> tuple[list, list]:
    """(listed items, in-context ids) for a never-compacted main thread."""
    listed = [NS(id="sys", message_type="system_message")]
    ids = ["sys"]
    for i in range(n_pairs):
        listed.append(NS(id=f"u{i}", message_type="user_message"))
        listed.append(NS(id=f"a{i}", message_type="assistant_message"))
        ids += [f"u{i}", f"a{i}"]
    listed.append(NS(id="u-last", message_type="user_message"))
    ids.append("u-last")
    return listed, ids


class _RefusingReceipt(spine.FakeTurnStore):
    """A store whose dispatch receipt cannot be written."""

    def mark_dispatched(self, *args, **kwargs):
        raise OSError("synthetic: receipt could not be written")


def session(tag: str, *, in_context, listing, plan, prior_state=None,
            window: int = 32768, card_enabled: bool = False,
            seed_count: int | None = None, restart_before=(),
            seed_tokens: int | None = None, usage_tokens: int | None = None,
            save_lost_turns=()):
    """Run len(plan) Lounge turns. plan[i] is "ok", "connect" (the POST cannot
    be made), "stoperr" (Letta answers, then the run's only event is a failed
    stop: delivery unknown), "echoerr" (Letta echoes the user message, then the
    run's stop is a failure: the same unknown delivery, after a non-error event) or "receipt" (the dispatch receipt cannot be written). Returns,
    per turn, the Hearth notes sent to the being and the weather notices the
    Steward's stream carried, plus the sidecar after each turn."""
    assert len(plan) <= 4
    being, agent = f"weather-latch-{tag}", f"agent-SYNTHETIC-WEATHER-LATCH-{tag}"
    def _stop(reason):
        return [spine.ev(message_type="stop_reason", stop_reason=reason, id=None)]

    def _usage():
        return [spine.ev(message_type="usage_statistics", prompt_tokens=usage_tokens,
                         completion_tokens=2, total_tokens=usage_tokens + 2,
                         cached_input_tokens=None, cache_write_tokens=None,
                         reasoning_tokens=None, context_tokens=usage_tokens,
                         step_count=1, id=None)] if usage_tokens else []

    def _pre(how):
        if how == "stoperr":
            return []
        if how == "echoerr":
            return [spine.ev(message_type="user_message", content="echo", id="u-echo")]
        return [spine.assistant()]

    runs = [spine.FakeStream(_pre(how),
                             post=_stop("error" if how in ("stoperr", "echoerr")
                                        else "end_turn") + _usage())
            for how in plan]
    fake, lease = spine.FakeLetta(runs), spine.CountingLease()
    reads: list[dict] = []

    def _list(**kw):
        if kw.get("include_return_message_types"):
            return []
        reads.append(kw)
        rows = listing(kw)
        if kw.get("order") == "asc" and rows:
            return [m for m in rows if m.id == rows[0].id]
        return rows

    fake.agents.messages.list = _list
    fake.agents.retrieve = lambda **kw: NS(
        message_ids=list(in_context), llm_config=NS(context_window=window))
    real_create = fake.agents.messages.create
    turn = {"i": 0}
    sent: list[int] = []

    def create(**kw):
        if plan[turn["i"]] == "connect":
            raise httpx.ConnectError("synthetic: connection refused")
        sent.append(turn["i"])
        return real_create(**kw)

    fake.agents.messages.create = create

    server._LAST_CONTEXT_TOKENS.pop(agent, None)
    server._LAST_CONTEXT_COUNTS.pop(agent, None)
    if seed_count is not None:
        server._LAST_CONTEXT_COUNTS[agent] = seed_count
    if seed_tokens is not None:
        server._LAST_CONTEXT_TOKENS[agent] = seed_tokens
    cards: list[str] = []
    notes, notices, states, statuses = [], [], [], []
    with tempfile.TemporaryDirectory() as td:
        home = Path(td) / being
        (home / "Steward").mkdir(parents=True)
        sidecar = home / "Steward" / "context_weather_state.json"
        if prior_state is not None:
            sidecar.write_text(json.dumps(prior_state), encoding="utf-8")

        def fake_resolve(name, *parts):
            return home.joinpath(*parts)

        def read_state():
            return (json.loads(sidecar.read_text(encoding="utf-8"))
                    if sidecar.is_file() else None)

        with contextlib.ExitStack() as st:
            for p in spine.make_patches({being: agent}, fake, lease):
                st.enter_context(p)
            st.enter_context(mock.patch.object(
                server, "_turn_store",
                lambda: (_RefusingReceipt() if plan[turn["i"]] == "receipt"
                         else spine.FakeTurnStore())))
            st.enter_context(mock.patch.object(
                server.being_config, "resolve_within", fake_resolve))
            st.enter_context(mock.patch.object(
                server.being_config, "BEINGS_ROOT", Path(td)))
            st.enter_context(mock.patch.object(
                server.config, "CONTEXT_WEATHER_FILE_ENABLED", card_enabled))
            st.enter_context(mock.patch.object(
                server, "_weather_file_write",
                lambda name, body: cards.append(body)))
            real_save = server._weather_state_save

            def save(name, state):
                if turn["i"] in save_lost_turns:    # the disk write does not land
                    return None
                return real_save(name, state)

            st.enter_context(mock.patch.object(server, "_weather_state_save", save))
            c = TestClient(server.app)
            for i in range(len(plan)):
                turn["i"] = i
                if i in restart_before:      # a restart: process memory is gone
                    server._LAST_CONTEXT_TOKENS.pop(agent, None)
                    server._LAST_CONTEXT_COUNTS.pop(agent, None)
                before = len(fake.create_kwargs)
                r = c.post("/api/converse",
                           content=spine.body(being, skip_gap_note=False),
                           headers={"content-type": "application/json"})
                statuses.append(r.status_code)
                notes.append(spine._note_texts(fake.create_kwargs[before])
                             if len(fake.create_kwargs) > before else [])
                notices.append([e for e in spine.sse_events_from_text(r.text)
                                if e.get("event_type") == "system_notice"
                                and e.get("notice") == "context_weather"])
                states.append(read_state())
    return NS(notes=notes, notices=notices, states=states, cards=cards,
              reads=reads, sent=sent, statuses=statuses)


def _zone_told(texts) -> int:
    return sum(1 for t in texts if ZONE_WORDS in t)


def _evicted_told(texts) -> int:
    return sum(1 for t in texts if EVICTION_WORDS in t)


def _latched(state) -> bool:
    return bool(state) and state.get("zone") == "approaching"


def part_a() -> None:
    print("A — a failed dispatch is not a delivery")
    listed, ids = _main_thread(75)             # 152 rows at 32768: the 70% zone
    for tag, how in (("a-connect", "connect"), ("a-receipt", "receipt")):
        r = session(tag, in_context=ids, listing=lambda kw: list(listed),
                    plan=[how, "ok", "ok"])
        check(f"A1 {how}: the failed turn told the being nothing and sent nothing"
              if how == "connect" else
              f"A1 {how}: the turn whose receipt failed sent nothing",
              r.sent == [1, 2] and _zone_told(r.notes[0]) == 0, f"sent={r.sent}")
        check(f"A2 {how}: the failed turn did NOT latch the crossing",
              not _latched(r.states[0]), f"{r.states[0]}")
        check(f"A3 {how}: the Steward's stream carries no weather notice for it",
              r.notices[0] == [], f"{r.notices[0]}")
        check(f"A4 {how}: the next successful turn carries the note exactly once",
              _zone_told(r.notes[1]) == 1 and len(r.notices[1]) == 1
              and r.notices[1][0].get("kind") == "zone", f"{r.notes[1]} {r.notices[1]}")
        check(f"A5 {how}: it is latched now, and the turn after is silent",
              _latched(r.states[1]) and _zone_told(r.notes[2]) == 0
              and r.notices[2] == [], f"{r.states[1]} {r.notes[2]}")


def part_f() -> None:
    print("F — delivery unknown: the note stays pending")
    listed, ids = _main_thread(75)
    r = session("f", in_context=ids, listing=lambda kw: list(listed),
                plan=["stoperr", "ok", "ok"])
    check("F1 a run that only reported a failed stop latched nothing and showed no notice",
          not _latched(r.states[0]) and r.notices[0] == [], f"{r.states[0]}")
    check("F2 the next successful turn carries the note once, then silence",
          _zone_told(r.notes[1]) == 1 and len(r.notices[1]) == 1
          and _latched(r.states[1]) and _zone_told(r.notes[2]) == 0,
          f"{r.notes[1]}")


    listed2, ids2 = _main_thread(75)
    r = session("f-echo", in_context=ids2, listing=lambda kw: list(listed2),
                plan=["echoerr", "ok", "ok"])
    check("F3 an echoed user message and THEN a failed stop latched nothing",
          not _latched(r.states[0]), f"{r.states[0]}")
    check("F4 and the Steward was not told the note was given",
          r.notices[0] == [], f"{r.notices[0]}")
    check("F5 the next successful turn carries the note once, then silence",
          _zone_told(r.notes[1]) == 1 and len(r.notices[1]) == 1
          and _latched(r.states[1]) and _zone_told(r.notes[2]) == 0,
          f"{r.notes[1]} {r.states[1]}")


def part_g() -> None:
    print("G — a proven eviction waiting on delivery is not forgotten")
    full, all_ids = _main_thread(70)
    full.append(NS(id="summary", message_type="user_message"))
    kept = ["sys", "summary"] + all_ids[-78:]
    big = 200000            # row estimate stays far under the 35% cheap-path gate

    def one_good_read_then_fail():
        calls = {"n": 0}

        def listing(kw):
            calls["n"] += 1
            if calls["n"] > 2:                 # the first turn's two reads only
                raise RuntimeError("synthetic history read failure")
            return list(full)
        return listing

    r = session("g-readfail", in_context=kept, listing=one_good_read_then_fail(),
                plan=["connect", "ok", "ok"], seed_count=152, window=big)
    check("G1 the failed dispatch left a durable pending eviction note",
          (r.states[0] or {}).get("eviction_note_pending") is True
          and not (r.states[0] or {}).get("history_beyond_context"),
          f"{r.states[0]}")
    check("G2 the retry turn's history read fails, yet the note is carried once",
          _evicted_told(r.notes[1]) == 1 and len(r.notices[1]) == 1
          and r.notices[1][0].get("kind") == "eviction", f"{r.notes[1]}")
    check("G3 then it is latched, the pending marker is gone, and the next turn is silent",
          (r.states[1] or {}).get("history_beyond_context") is True
          and not (r.states[1] or {}).get("eviction_note_pending")
          and _evicted_told(r.notes[2]) == 0, f"{r.states[1]}")

    r = session("g-restart", in_context=kept, listing=one_good_read_then_fail(),
                plan=["connect", "ok", "ok"], seed_count=152, window=big,
                restart_before=(1,))
    check("G4 a restart in between, with the read failing: the note still comes once",
          _evicted_told(r.notes[1]) == 1 and _evicted_told(r.notes[2]) == 0,
          f"{r.notes[1]}")

    # The pending marker itself cannot be written: the drop must stay detectable.
    r = session("g-nowrite", in_context=kept, listing=lambda kw: list(full),
                plan=["connect", "ok", "ok"], seed_count=152, window=big,
                save_lost_turns=(0,))
    check("G5 the marker write did not land: the next turn still sees the drop and carries the note",
          _evicted_told(r.notes[1]) == 1 and len(r.notices[1]) == 1
          and _evicted_told(r.notes[2]) == 0, f"{r.notes[1]} {r.states}")


def part_h() -> None:
    print("H — a usage-only crossing is kept, in this process and across a restart")
    small, ids = _main_thread(5)        # the rows alone say ~6%: only usage says 70%
    tokens = int(32768 * 0.72)
    r = session("h-same", in_context=ids, listing=lambda kw: list(small),
                plan=["connect", "ok", "ok"], seed_tokens=tokens)
    check("H1 a failed dispatch on a usage-only crossing latched nothing; the next turn carries it once",
          not _latched(r.states[0]) and _zone_told(r.notes[1]) == 1
          and len(r.notices[1]) == 1 and _zone_told(r.notes[2]) == 0,
          f"{r.states[0]} {r.notes[1]}")
    r = session("h-restart", in_context=ids, listing=lambda kw: list(small),
                plan=["connect", "ok", "ok", "ok"], seed_tokens=tokens,
                usage_tokens=tokens, restart_before=(1,))
    check("H2 after a restart the usage reading is gone: the next turn is silent (rows alone are low)",
          _zone_told(r.notes[1]) == 0 and not _latched(r.states[1]), f"{r.notes[1]}")
    check("H3 the turn after it records usage again and carries the note once, then silence",
          _zone_told(r.notes[2]) == 1 and len(r.notices[2]) == 1
          and _zone_told(r.notes[3]) == 0, f"{r.notes[2]} {r.notes[3]}")


def part_b() -> None:
    print("B — a dispatch that went out latches once")
    listed, ids = _main_thread(75)
    r = session("b", in_context=ids, listing=lambda kw: list(listed),
                plan=["ok", "ok"])
    check("B1 the first turn carries the note once and the mirror once",
          _zone_told(r.notes[0]) == 1 and len(r.notices[0]) == 1
          and r.notices[0][0].get("zone") == "approaching",
          f"{r.notes[0]} {r.notices[0]}")
    check("B2 the sidecar is latched by that turn",
          _latched(r.states[0]), f"{r.states[0]}")
    check("B3 the next turn is silent",
          _zone_told(r.notes[1]) == 0 and r.notices[1] == [], f"{r.notes[1]}")


def part_c() -> None:
    print("C — a restart between the failed turn and the next keeps the note")
    listed, ids = _main_thread(75)
    r = session("c", in_context=ids, listing=lambda kw: list(listed),
                plan=["connect", "ok", "ok"], restart_before=(1,))
    check("C1 the failed turn left nothing latched on disk",
          not _latched(r.states[0]), f"{r.states[0]}")
    check("C2 after the restart the next turn carries the note once",
          _zone_told(r.notes[1]) == 1 and len(r.notices[1]) == 1, f"{r.notes[1]}")
    check("C3 and then it is latched and silent",
          _latched(r.states[1]) and _zone_told(r.notes[2]) == 0, f"{r.states[1]}")


def part_d() -> None:
    print("D — the first-eviction note survives a failed dispatch")
    full, all_ids = _main_thread(70)
    full.append(NS(id="summary", message_type="user_message"))
    kept = ["sys", "summary"] + all_ids[-78:]
    # D1: W2's saved one-shot flag (a manual compaction), then a failed turn.
    pending = {"schema": 1, "zone": "comfortable", "history_beyond_context": False,
               "live_count": 152, "force_beyond_check": True,
               "updated_at": "2026-10-10T09:00:00+00:00"}
    r = session("d-flag", in_context=kept, listing=lambda kw: list(full),
                plan=["connect", "ok", "ok"], prior_state=pending,
                restart_before=(1,))
    check("D1 a turn that never went out does not spend W2's saved check: the proven eviction stays pending",
          (r.states[0] or {}).get("eviction_note_pending") is True
          and not (r.states[0] or {}).get("history_beyond_context"),
          f"{r.states[0]}")
    check("D2 the next successful turn carries the eviction note once",
          _evicted_told(r.notes[1]) == 1 and len(r.notices[1]) == 1
          and r.notices[1][0].get("kind") == "eviction", f"{r.notes[1]}")
    check("D3 then it is latched, the flag is gone, and the next turn is silent",
          (r.states[1] or {}).get("history_beyond_context") is True
          and not (r.states[1] or {}).get("force_beyond_check")
          and not (r.states[1] or {}).get("eviction_note_pending")
          and _evicted_told(r.notes[2]) == 0, f"{r.states[1]}")

    # D4: no saved flag — the in-memory count dropped (W2's automatic check).
    r = session("d-drop", in_context=kept, listing=lambda kw: list(full),
                plan=["connect", "ok", "ok"], seed_count=152,
                restart_before=(1,))
    check("D4 a count-drop check whose turn failed leaves a durable pending eviction note",
          (r.states[0] or {}).get("eviction_note_pending") is True
          and not (r.states[0] or {}).get("history_beyond_context"),
          f"{r.states[0]}")
    check("D5 the restart lost the count, yet the next turn carries the note once",
          _evicted_told(r.notes[1]) == 1 and len(r.notices[1]) == 1
          and _evicted_told(r.notes[2]) == 0, f"{r.notes[1]}")

    # D6: the same check, dispatch succeeds: latched once, nothing left pending.
    r = session("d-ok", in_context=kept, listing=lambda kw: list(full),
                plan=["ok", "ok"], seed_count=152)
    check("D6 a count-drop check whose turn went out latches once, no pending flag",
          _evicted_told(r.notes[0]) == 1 and len(r.notices[0]) == 1
          and (r.states[0] or {}).get("history_beyond_context") is True
          and not (r.states[0] or {}).get("force_beyond_check")
          and not (r.states[0] or {}).get("eviction_note_pending")
          and _evicted_told(r.notes[1]) == 0, f"{r.states[0]}")


def part_e() -> None:
    print("E — the dark weather card follows the same rule")
    listed, ids = _main_thread(75)
    r = session("e1", in_context=ids, listing=lambda kw: list(listed),
                plan=["connect"], card_enabled=True)
    check("E1 the card is not refreshed for a note that was not given",
          r.cards == [], f"cards={len(r.cards)}")
    r = session("e2", in_context=ids, listing=lambda kw: list(listed),
                plan=["connect", "ok", "ok"], card_enabled=True)
    check("E2 it is refreshed once, by the turn that gave the note",
          len(r.cards) == 1, f"cards={len(r.cards)}")


def main() -> int:
    print("Probe — the weather note is latched only once the turn went out")
    for part in (part_a, part_b, part_c, part_d, part_e, part_f, part_g, part_h):
        part()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{total} checks passed" if passed == total
          else f"{passed}/{total} passed — {total - passed} FAILED")
    for name, ok, _ in _results:
        if not ok:
            print(f"  FAILED: {name}")
    print("=" * 60)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
