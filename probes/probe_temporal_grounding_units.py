"""Pure unit checks for scripts/temporal_grounding.py — no Letta, no network."""
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import temporal_grounding as tg

UTC = timezone.utc
def msg(t, dt): return SimpleNamespace(message_type=t, date=dt)
ok = 0
def check(name, cond):
    global ok
    assert cond, f"FAIL: {name}"
    ok += 1; print(f"  ok: {name}")

# ---- humanize_gap boundaries ----
check("55 min -> minutes", tg.humanize_gap(timedelta(minutes=55)) == "about 55 minutes")
check("2 hours",           tg.humanize_gap(timedelta(hours=2)) == "about 2 hours")
check("1 hour singular",   tg.humanize_gap(timedelta(hours=1)) == "about 1 hour")
check("25 hours -> 1 day", tg.humanize_gap(timedelta(hours=25)) == "about 1 day")
check("3 days",            tg.humanize_gap(timedelta(days=3)) == "about 3 days")
check("7 days -> 1 week",  tg.humanize_gap(timedelta(days=7)) == "about 1 week")
check("21 days -> 3 weeks",tg.humanize_gap(timedelta(days=21)) == "about 3 weeks")
check("60 days -> 2 months",tg.humanize_gap(timedelta(days=60)) == "about 2 months")
check("400 days -> 1 year",tg.humanize_gap(timedelta(days=400)) == "about 1 year")

# ---- threshold boundary (threshold = 8h) ----
now = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)
check("just under 8h -> None",
      tg.compute_gap_note(now - timedelta(hours=7, minutes=59), now, 8, "UTC") is None)
check("at 8h -> note",
      tg.compute_gap_note(now - timedelta(hours=8), now, 8, "UTC") is not None)
check("over 8h -> note has marker",
      "[Hearth context]" in tg.compute_gap_note(now - timedelta(days=8), now, 8, "UTC"))

# ---- first contact ----
check("first contact -> None", tg.compute_gap_note(None, now, 8, "UTC") is None)
check("no assistant msg -> None dt", tg.select_last_being_dt([msg("user_message", now)]) is None)

# ---- summary user_message must NOT be treated as last real message ----
a_dt = datetime(2026, 6, 3, 9, 0, tzinfo=UTC)         # being's real last utterance (3d3h ago)
summary_dt = datetime(2026, 6, 6, 11, 0, tzinfo=UTC)  # later compaction summary (user_message)
seq = [msg("assistant_message", a_dt), msg("user_message", summary_dt)]
picked = tg.select_last_being_dt(seq)
check("summary user_message ignored", picked == a_dt)
# end-to-end: with the real anchor, a multi-day gap DOES fire (not suppressed by
# the later summary). 3d3h humanizes to "about 3 days" (7+ days would be weeks).
note = tg.compute_gap_note(picked, now, 8, "UTC")
check("gap fires from real anchor, not summary", note is not None and "about 3 days" in note)

# ---- timezone honored in display ----
note_tokyo = tg.compute_gap_note(now - timedelta(days=8), now, 8, "Asia/Tokyo")
check("tz rendered (JST)", "JST" in note_tokyo)
note_et = tg.compute_gap_note(now - timedelta(days=8), now, 8, "America/New_York")
check("tz rendered (Eastern)", ("EST" in note_et) or ("EDT" in note_et))

# ---- naive last_dt assumed UTC (no crash) ----
check("naive last_dt tolerated",
      tg.compute_gap_note(datetime(2026,5,29,9,0), now, 8, "UTC") is not None)

# ---- C01: the gap note reads ONE page, never the whole history ----
class _FakePage:
    """Shaped like the SDK page: `.items` is this page; iterating auto-pages."""
    def __init__(self, log, items):
        self.items = items
        self._log = log
    def __iter__(self):
        self._log.append("auto-paged")      # a second (third, ...) request
        raise AssertionError("more than one page was fetched")

def _fake_client(log, items):
    def lister(kind):
        def _list(**kw):
            log.append((kind, kw))
            return _FakePage(log, items)
        return SimpleNamespace(list=_list)
    return SimpleNamespace(
        agents=SimpleNamespace(messages=lister("agent")),
        conversations=SimpleNamespace(messages=lister("conversation")))

rows = [msg("assistant_message", now - timedelta(days=2))]
log = []
got = tg.recent_assistant_messages(_fake_client(log, rows), "agent-x")
check("one page: rows are the page's own items", got == rows)
check("one page: exactly one request, no auto-paging",
      len(log) == 1 and log[0][0] == "agent" and "auto-paged" not in log)
check("one page: newest-first, 5, assistant only",
      log[0][1] == {"agent_id": "agent-x", "order": "desc", "limit": 5,
                    "include_return_message_types": ["assistant_message"]})
log = []
got = tg.recent_assistant_messages(_fake_client(log, rows), "agent-x", "conv-y")
check("one page: a profile turn reads its own thread, once",
      got == rows and len(log) == 1 and log[0][0] == "conversation"
      and log[0][1].get("conversation_id") == "conv-y"
      and "agent_id" not in log[0][1])
check("one page: an empty history is an empty list",
      tg.recent_assistant_messages(_fake_client([], None), "agent-x") == [])
# The Lounge turn must use the one-page reader, not iterate a listing itself.
_server = (Path(__file__).resolve().parent.parent / "server.py").read_text()
check("server gap note uses the one-page reader",
      "temporal_grounding.recent_assistant_messages(" in _server
      and "list(client.agents.messages.list(" not in _server
      and "list(client.conversations.messages.list(" not in _server)

print(f"\nALL {ok} CHECKS PASSED")
