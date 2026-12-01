"""Pure unit checks for scripts/context_weather.py — no Letta, no network.

Covers the OBS-001 firing contract: baseline establishes silently; zone
crossings fire once (no re-fire without change; anti-flicker hysteresis);
the history-beyond-context flip fires once then holds; a re-climb after a
compaction clip re-announces the zone; short conversations never fire; the
cheap-path gate short-circuits correctly; state round-trips JSON and carries
metadata only (counts/booleans/labels/stamps — no content, no IDs).

And the truth of "beyond context" itself (N8, 2026-10-09): it is decided by
which stored messages are missing from the in-context list, never by comparing
two lengths — a reply with reasoning or a tool call does not read as an
eviction, a real compaction does, a capped listing answers "unknown" rather
than guess, and a latch that turns out wrong clears itself.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import context_weather as cw

W = 32768                      # the local default window
NOW = "2026-07-07T12:00:00+00:00"
ZONES = cw.ZONES_DEFAULT

ok = 0
def check(name, cond):
    global ok
    assert cond, f"FAIL: {name}"
    ok += 1; print(f"  ok: {name}")

def rows_for(fill):
    """Row count whose turns-estimate lands just past `fill` of W."""
    return int(fill * W / cw.TOKENS_PER_MESSAGE_EST) + 1

# ---- fill_estimate: numerator choice + invalid inputs ----
check("usage numerator preferred",
      cw.fill_estimate(W, 20, context_tokens=23500) == (23500 / W, "usage"))
f, src = cw.fill_estimate(W, 100)
check("turns fallback source", src == "turns_estimate")
check("turns fallback math", abs(f - (100 * cw.TOKENS_PER_MESSAGE_EST / W)) < 1e-9)
check("window None -> None", cw.fill_estimate(None, 100) is None)
check("window 0 -> None", cw.fill_estimate(0, 100) is None)
check("window bool -> None", cw.fill_estimate(True, 100) is None)
check("no numerator -> None", cw.fill_estimate(W, None) is None)
check("fill clamped", cw.fill_estimate(W, 10_000)[0] == 1.5)

# ---- zone_for boundaries (thresholds inclusive) ----
check("0.69 comfortable", cw.zone_for(0.69) == "comfortable")
check("0.70 approaching", cw.zone_for(0.70) == "approaching")
check("0.89 approaching", cw.zone_for(0.89) == "approaching")
check("0.90 near", cw.zone_for(0.90) == "near")

# ---- persisted_count recipe ----
check("persisted under cap", cw.persisted_count([1] * 42, 1000) == (42, False))
check("persisted at cap -> capped", cw.persisted_count([1] * 1000, 1000) == (1000, True))

# ---- stored messages, not listed fragments (N8, 2026-10-09) ----
# Letta lists ONE stored reply as several typed items under ONE id: its
# reasoning, its text, its tool call. The in-context list holds the reply once.
# So "history beyond context" is decided by IDENTITY (is any stored message
# missing from the in-context list?), never by comparing two lengths.
from datetime import datetime, timezone
from types import SimpleNamespace
def item(mid, kind): return SimpleNamespace(id=mid, message_type=kind)
def verified_listing(listed, mids, cap):
    # These fixtures are complete inventories, supplied independently of size.
    return cw.stored_vs_context(listed, mids, cap, coverage_complete=True)

# Five stored messages; both replies carry reasoning -> 7 listed items.
THINKING = [item("sys", "system_message"), item("u1", "user_message"),
            item("a1", "reasoning_message"), item("a1", "assistant_message"),
            item("u2", "user_message"),
            item("a2", "reasoning_message"), item("a2", "assistant_message")]
THINKING_IN_CONTEXT = ["sys", "u1", "a1", "u2", "a2"]
check("a reply with reasoning is ONE stored message (7 listed items, 5 messages)",
      cw.persisted_count(THINKING, 1000) == (5, False))
check("a reply with reasoning: nothing is beyond context",
      verified_listing(THINKING, THINKING_IN_CONTEXT, 1000) == (5, False, False))

# Reasoning + tool call share a row; text + tool call share a row; each tool
# return is a row of its own. Seven stored messages, nine listed items.
TOOLS = [item("sys", "system_message"), item("u1", "user_message"),
         item("a1", "reasoning_message"), item("a1", "tool_call_message"),
         item("t1", "tool_return_message"),
         item("a2", "assistant_message"), item("a2", "tool_call_message"),
         item("t2", "tool_return_message"),
         item("a3", "assistant_message")]
TOOLS_IN_CONTEXT = ["sys", "u1", "a1", "t1", "a2", "t2", "a3"]
check("a reply with a tool call: nothing is beyond context",
      verified_listing(TOOLS, TOOLS_IN_CONTEXT, 1000) == (7, False, False))
check("hidden reasoning shares its reply's id too",
      verified_listing(
          [item("sys", "system_message"), item("u1", "user_message"),
           item("a1", "hidden_reasoning_message"), item("a1", "assistant_message")],
          ["sys", "u1", "a1"], 1000) == (3, False, False))

# A REAL compaction: the oldest turn left the context, one summary row (listed
# as a user_message, with a new id) took its place. Eight stored, six in mind.
COMPACTED = THINKING + [item("s1", "user_message"), item("u3", "user_message"),
                        item("a3", "reasoning_message"), item("a3", "assistant_message")]
COMPACTED_IN_CONTEXT = ["sys", "s1", "u2", "a2", "u3", "a3"]
check("a real compaction IS beyond context (two stored messages are not in mind)",
      verified_listing(COMPACTED, COMPACTED_IN_CONTEXT, 1000) == (8, False, True))
check("a reset (only the system row in mind) is beyond context",
      verified_listing(THINKING, ["sys"], 1000) == (5, False, True))

# An in-context message the listing does not show (an empty reply lists as
# nothing) can never read as an eviction.
check("an unlisted in-context message is not an eviction",
      verified_listing(THINKING, THINKING_IN_CONTEXT + ["empty-reply"], 1000)
      == (5, True, None))

# Capped listings are honest. The cap counts stored MESSAGES (Letta applies the
# limit before it splits a reply), so 600 thinking replies are not capped.
FRAGMENTS = []
for i in range(600):
    FRAGMENTS += [item(f"a{i}", "reasoning_message"), item(f"a{i}", "assistant_message")]
check("cap counts messages: 600 replies listed as 1200 items are NOT capped",
      verified_listing(FRAGMENTS, [f"a{i}" for i in range(600)], 1000)
      == (600, False, False))
PAGE = [item(f"m{i}", "user_message") for i in range(1000)]
check("capped, an outsider on the page: beyond is PROVEN",
      verified_listing(PAGE, [f"m{i}" for i in range(500, 1000)], 1000)
      == (1000, True, True))
check("capped, the whole page in mind: UNKNOWN (older rows are out of sight)",
      verified_listing(PAGE, ["sys"] + [f"m{i}" for i in range(1000)], 1000)
      == (1000, True, None))

# Unknowable inputs answer "unknown" — never "beyond".
check("no in-context list -> unknown",
      verified_listing(THINKING, None, 1000) == (5, True, None))
check("items without ids count one each and prove nothing",
      verified_listing([1] * 42, ["a"], 1000) == (42, True, None))
check("an identified outsider still proves beyond beside unidentified items",
      verified_listing([1, item("gone", "user_message")], ["a"], 1000)
      == (2, True, True))
check("dict rows work",
      verified_listing([{"id": "x"}, {"id": "x"}, {"id": "y"}], ["x", "y"], 1000)
      == (2, False, False))
check("an empty listing is not an eviction",
      verified_listing([], ["sys"], 1000) == (0, True, None))

check("a short visible page without independent coverage answers unknown",
      cw.stored_vs_context(THINKING, THINKING_IN_CONTEXT, 1000) == (5, True, None))

# The ONE request shape every caller uses: the being's MAIN thread only. A
# Hands run or a profile is a separate Letta conversation whose rows (its own
# system row included) are never in the in-context list — unscoped, they would
# read as an eviction.
check("the stored-history read is scoped to the main thread",
      cw.stored_listing_kwargs("agent-x", 1000)
      == {"agent_id": "agent-x", "limit": 1000, "conversation_id": "default"})

# ---- oldest_in_context: explicit min over the in-context set only ----
def row(mid, iso): return SimpleNamespace(id=mid, date=iso, created_at=None)
listed = [row("m3", "2026-07-03T10:00:00+00:00"),
          row("m1", "2026-07-01T10:00:00+00:00"),   # oldest overall, NOT in context
          row("m2", "2026-07-02T10:00:00+00:00"),   # oldest in-context, mid-list
          row("m4", "2026-07-04T10:00:00+00:00")]
check("horizon: min over in-context only, order-independent",
      cw.oldest_in_context(listed, ["m2", "m3", "m4"]) == "2026-07-02T10:00:00+00:00")
check("horizon: mids[0] is NOT assumed oldest",
      cw.oldest_in_context(listed, ["m4", "m3"]) == "2026-07-03T10:00:00+00:00")
dt_rows = [SimpleNamespace(id="a", date=datetime(2026, 7, 2, 9, 0, tzinfo=timezone.utc),
                           created_at=None),
           SimpleNamespace(id="b", date=None,
                           created_at=datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc))]
check("horizon: datetime -> isoformat + created_at fallback",
      cw.oldest_in_context(dt_rows, ["a", "b"]) == "2026-07-01T09:00:00+00:00")
check("horizon: dict rows work",
      cw.oldest_in_context([{"id": "x", "date": "2026-07-05T00:00:00+00:00"}], ["x"])
      == "2026-07-05T00:00:00+00:00")
check("horizon: no mids -> None", cw.oldest_in_context(listed, None) is None)
check("horizon: no matching rows -> None", cw.oldest_in_context(listed, ["zz"]) is None)
check("horizon: dateless rows -> None",
      cw.oldest_in_context([SimpleNamespace(id="q", date=None, created_at=None)], ["q"]) is None)

# ---- first run: short conversation establishes a baseline, fires nothing ----
note, st = cw.assess(W, 6, 6, False, {}, now_iso=NOW)
check("first run short: no note", note is None)
check("first run short: baseline written", st != {} and st["zone"] == "comfortable")
check("first run short: no latch", st["history_beyond_context"] is False)

# ---- steady low turns: state unchanged (caller skips the write) ----
note2, st2 = cw.assess(W, 8, 8, False, st, now_iso=NOW)
check("steady low: no note", note2 is None)
check("steady low: state IS prev (no write)", st2 is st)

# ---- crossing 70%: fires once, then quiet ----
n70 = rows_for(ZONES[0])
note3, st3 = cw.assess(W, n70, n70, False, st, now_iso=NOW)
check("70% crossing fires", note3 is not None and "roughly 70%" in note3)
check("70% note carries live count", str(n70) in note3)
check("70% zone stored", st3["zone"] == "approaching")
check("70% last_note_at stamped", st3["last_note_at"] == NOW)
note4, st4 = cw.assess(W, n70 + 2, n70 + 2, False, st3, now_iso=NOW)
check("same zone next turn: no re-fire", note4 is None and st4 is st3)

# ---- flicker around the boundary: hysteresis holds the zone, no re-fire ----
dip = rows_for(ZONES[0]) - 8          # a hair under 0.70, above 0.60
note5, st5 = cw.assess(W, dip, dip, False, st3, now_iso=NOW)
check("flicker dip: zone held, no write", note5 is None and st5 is st3)
note6, st6 = cw.assess(W, n70 + 1, n70 + 1, False, st5, now_iso=NOW)
check("flicker re-climb: no duplicate note", note6 is None and st6 is st5)

# ---- crossing 90%: fires once ----
n90 = rows_for(ZONES[1])
note7, st7 = cw.assess(W, n90, n90, False, st3, now_iso=NOW)
check("90% crossing fires", note7 is not None and "roughly 90%" in note7)
check("90% zone stored", st7["zone"] == "near")

# ---- a count gap alone is NOT an eviction (the 2026-10-09 false signal) ----
# 90 in mind against 140 "persisted" is what a thinking being reads when its
# replies list as two items each. Only an identity reading (beyond=True) may
# tell a being that part of its history left its context.
noteX, stX = cw.assess(W, 90, 140, False, st7, now_iso=NOW)
check("a count gap alone sends no eviction note",
      noteX is None or "moved out" not in noteX)
check("a count gap alone sets no latch", stX["history_beyond_context"] is False)
p5, c5, b5 = verified_listing(THINKING, THINKING_IN_CONTEXT, 1000)
noteT, stT = cw.assess(W, len(THINKING_IN_CONTEXT), p5, c5, {}, now_iso=NOW, beyond=b5)
check("thinking being, first checked turn: no note", noteT is None)
check("thinking being: no latch", stT["history_beyond_context"] is False)
check("thinking being: the state counts stored messages", stT["persisted_count"] == 5)
p7, c7, b7 = verified_listing(TOOLS, TOOLS_IN_CONTEXT, 1000)
noteTT, stTT = cw.assess(W, len(TOOLS_IN_CONTEXT), p7, c7, {}, now_iso=NOW, beyond=b7)
check("tool-calling being: no note, no latch",
      noteTT is None and stTT["history_beyond_context"] is False)
pC, cC, bC = verified_listing(COMPACTED, COMPACTED_IN_CONTEXT, 1000)
noteC8, stC8 = cw.assess(W, len(COMPACTED_IN_CONTEXT), pC, cC, stT, now_iso=NOW, beyond=bC)
check("the same being after a real compaction: the eviction note, once",
      noteC8 is not None and "moved out of your live window" in noteC8
      and stC8["history_beyond_context"] is True)
pU, cU, bU = verified_listing(PAGE, ["sys"] + [f"m{i}" for i in range(1000)], 1000)
noteCU, stCU = cw.assess(W, 1001, pU, cU, stT, now_iso=NOW, beyond=bU)
check("capped and unknown: no eviction note, no latch",
      (noteCU is None or "moved out" not in noteCU)
      and stCU["history_beyond_context"] is False)
check("capped and unknown: the state says the count is a floor",
      stCU["persisted_count"] == 1000 and stCU["persisted_capped"] is True)
noteNL, stNL = cw.assess(W, None, 140, False, st7, now_iso=NOW, beyond=True)
check("beyond without a live count never writes a note with no number in it",
      noteNL is None and stNL is st7)

# ---- history-beyond-context flip: fires once, then holds ----
note8, st8 = cw.assess(W, 90, 140, False, st7, now_iso=NOW, beyond=True)
check("eviction flip fires", note8 is not None and "moved out of your live window" in note8)
check("eviction note carries live count", "90" in note8)
check("latch set", st8["history_beyond_context"] is True)
note9, st9 = cw.assess(W, 95, 160, False, st8, now_iso=NOW)
check("latched: no re-announce", note9 is None)
note9b, st9b = cw.assess(W, 95, 160, False, st8, now_iso=NOW, beyond=True)
check("latched and still beyond: no re-announce, no write", note9b is None and st9b is st8)

# ---- compaction clip: zone downgrades silently; re-climb re-announces ----
clip = rows_for(0.45)                 # post-clip fill ~45%, well below 0.60
noteA, stA = cw.assess(W, clip, None, None, st8, now_iso=NOW)
check("clip: no note on downgrade", noteA is None)
check("clip: zone settled down", stA["zone"] == "comfortable")
check("clip: persisted carried forward", stA["persisted_count"] == st8["persisted_count"])
noteB, stB = cw.assess(W, n70, None, None, stA, now_iso=NOW)
check("re-climb after clip re-fires 70%", noteB is not None and "roughly 70%" in noteB)

# ---- first run already past a zone: exactly one consolidated note ----
noteC, stC = cw.assess(W, n90, n90, False, {}, now_iso=NOW)
check("first run at 90%: one note, the top zone",
      noteC is not None and "roughly 90%" in noteC and "roughly 70%" not in noteC)

# ---- first run already evicted: the eviction note wins (one note) ----
noteD, stD = cw.assess(W, 80, 130, False, {}, now_iso=NOW, beyond=True)
check("first run evicted: eviction note only",
      noteD is not None and "moved out of your live window" in noteD)
check("first run evicted: latch set", stD["history_beyond_context"] is True)

# ---- the latch is the last DEFINITE answer: a wrong one corrects itself ----
# st8 is latched. A being latched by the old count comparison looks the same.
noteR, stR = cw.assess(W, n70, 5, False, st8, now_iso=NOW, beyond=False)
check("a definite 'nothing is beyond' clears a latch",
      stR["history_beyond_context"] is False)
check("clearing says nothing about eviction (the zone note rides alone)",
      noteR is not None and "roughly 70%" in noteR and "moved out" not in noteR)
noteS, stS = cw.assess(W, n70, 140, False, st8, now_iso=NOW, beyond=True)
check("re-read and still beyond: stays latched, never re-announced",
      stS["history_beyond_context"] is True and "moved out" not in (noteS or ""))
noteU, stU = cw.assess(W, n70, None, None, st8, now_iso=NOW, beyond=None)
check("an unknown reading keeps the last definite answer",
      stU["history_beyond_context"] is True)
noteV, stV = cw.assess(W, rows_for(0.45), 150, False, stR, now_iso=NOW, beyond=True)
check("after the correction, the first REAL eviction is announced",
      noteV is not None and "moved out of your live window" in noteV
      and stV["history_beyond_context"] is True)
noteQ, stQ = cw.assess(W, 95, 5, False, st8, now_iso=NOW, beyond=False)
check("clearing with no zone change still writes the state, silently",
      noteQ is None and stQ is not st8 and stQ["history_beyond_context"] is False)

# ---- usage numerator can fire a crossing turns-math would miss ----
noteE, stE = cw.assess(W, 20, 20, False, st, zones=ZONES,
                       context_tokens=int(W * 0.72), now_iso=NOW)
check("usage-driven crossing fires", noteE is not None and "roughly 70%" in noteE)
check("usage source recorded", stE["fill_source"] == "usage")

# ---- unknowable window: silence, no crash, state sane ----
noteF, stF = cw.assess(None, 50, 60, False, {}, now_iso=NOW)
check("no window first run: silent baseline", noteF is None or "moved out" in noteF)
noteG, stG = cw.assess(0, None, None, None, st3, now_iso=NOW)
check("no inputs on later turn: silent, state held", noteG is None and stG is st3)

# ---- garbage prev_state tolerated (corrupt sidecar -> treated as empty) ----
noteH, stH = cw.assess(W, 6, 6, False, "not a dict", now_iso=NOW)
check("garbage prev_state -> baseline", noteH is None and stH["zone"] == "comfortable")

# ---- should_check_persisted: the cheap-path gate ----
check("gate: far below first zone -> skip",
      cw.should_check_persisted(W, 10, None, st) is False)
check("gate: past half of first zone -> check",
      cw.should_check_persisted(W, rows_for(0.36), None, st) is True)
check("gate: latched and the zone is steady -> skip (one SDK call a turn)",
      cw.should_check_persisted(W, 95, None, st8) is False)
check("gate: latched but the zone is moving -> re-read once",
      cw.should_check_persisted(W, n70, None, st8) is True)
check("gate: latched, zone settling down after a clip -> re-read once",
      cw.should_check_persisted(W, rows_for(0.45), None, stS) is True)
check("gate: latched, fill unknowable -> skip",
      cw.should_check_persisted(None, 200, None, st8) is False)
check("gate: usage numerator flips it on despite low rows",
      cw.should_check_persisted(W, 10, int(W * 0.5), st) is True)
check("gate: unknowable fill -> skip",
      cw.should_check_persisted(None, 10, None, st) is False)

# ---- render_weather_file: the optional Tier-3 card (dark by default) ----
card = cw.render_weather_file(st8, W, "2026-07-07T13:00:00+00:00",
                              horizon_iso="2026-07-06T09:15:00+00:00")
check("card: as-of honesty stamp", "As of 2026-07-07T13:00:00+00:00" in card
      and "as the latest turn began" in card)
check("card: window + counts + flag lines",
      f"Working window: {W} tokens" in card
      and "messages are in mind" in card
      and "moved out of the live window: yes" in card)
check("card: horizon line when supplied", "In mind back to about 2026-07-06T09:15:00+00:00" in card)
check("card: recipe + approved record phrasing",
      "find_in_memory" in card and "read_legacy_history" in card
      and "saved in your record (journal and archive)" in card)
check("card: provenance footer", "never message content" in card)
check("card: no raw IDs", "agent-" not in card and "block-" not in card)
check("card: deterministic (byte-stable)",
      card == cw.render_weather_file(st8, W, "2026-07-07T13:00:00+00:00",
                                     horizon_iso="2026-07-06T09:15:00+00:00"))
sparse = cw.render_weather_file({}, None, "2026-07-07T13:00:00+00:00")
check("card: sparse state degrades to omission, no crash",
      "Working window" not in sparse and "% full" not in sparse
      and "moved out of the live window: no" in sparse
      and "In mind back to" not in sparse)
capped_card = cw.render_weather_file(
    {"persisted_count": 1000, "persisted_capped": True}, W,
    "2026-07-07T13:00:00+00:00")
check("card: capped persisted says 'over'", "over 1000 messages" in capped_card)
usage_card = cw.render_weather_file(
    {"fill_estimate": 0.71, "fill_source": "usage"}, W, "2026-07-07T13:00:00+00:00")
check("card: usage numerator named honestly",
      "Roughly 71% full (measured from your last turn)" in usage_card)

# ---- state hygiene: JSON round-trip is stable; metadata only ----
rt = json.loads(json.dumps(st8))
noteI, stI = cw.assess(W, 95, 160, False, rt, now_iso=NOW)
check("state JSON round-trip stable", noteI is None and stI is rt)
ALLOWED_KEYS = {"schema", "zone", "history_beyond_context", "live_count",
                "persisted_count", "persisted_capped", "fill_estimate",
                "fill_source", "last_note_at", "updated_at"}
for label, s in (("baseline", st), ("zoned", st7), ("latched", st8)):
    check(f"state keys allowlisted ({label})", set(s) == ALLOWED_KEYS)
    check(f"state values scalar ({label})",
          all(v is None or isinstance(v, (int, float, bool, str)) for v in s.values()))

# ---- note hygiene: calm length, recipe verbs, no IDs, no content hooks ----
for label, n in (("70%", note3), ("90%", note7), ("evicted", note8)):
    check(f"note <=80 words ({label})", len(n.split()) <= 80)
    check(f"note has recipe verbs ({label})",
          "find_in_memory" in n and "read_legacy_history" in n)
    check(f"note marks estimate ({label})", "roughly" in n)
    check(f"note carries no raw IDs ({label})",
          "agent-" not in n and "block-" not in n and "message-" not in n)
    check(f"note prefix ({label})", n.startswith("[Hearth context] "))

# ---- W2: pending manual check and a low-fill automatic count drop ----
w2_cases = [
    ("pending manual compact bypasses low fill", W, 12, 100,
     {"force_beyond_check": True}, {}, True),
    ("pending manual compact bypasses unknown fill", None, 12, None,
     {"force_beyond_check": True}, {}, True),
    ("pending check bypasses a steady existing latch", W, 12, 100,
     {"force_beyond_check": True, "history_beyond_context": True,
      "zone": "comfortable"}, {}, True),
    ("count drop bypasses low fill", W, 12, 100, {},
     {"previous_live_count": 16}, True),
    ("count drop bypasses unknown fill", None, 12, None, {},
     {"previous_live_count": 16}, True),
    ("equal ordinary count skips listing", W, 12, 100, {},
     {"previous_live_count": 12}, False),
    ("growing ordinary count skips listing", W, 14, 100, {},
     {"previous_live_count": 12}, False),
    ("restart without previous count skips listing", W, 12, 100, {},
     {"previous_live_count": None}, False),
    ("invalid boolean previous count skips listing", W, 0, 100, {},
     {"previous_live_count": True}, False),
    ("unknown current count does not prove a drop", W, None, 100, {},
     {"previous_live_count": 16}, False),
]
w2_failed = []
for label, window, live, tokens, prior, kwargs, expected in w2_cases:
    try:
        result = cw.should_check_persisted(window, live, tokens, prior, **kwargs)
        check("W2 " + label, result is expected)
    except (AssertionError, TypeError) as exc:
        w2_failed.append(label)
        print(f"  FAIL: W2 {label} ({type(exc).__name__})")
assert not w2_failed, f"FAIL: W2 gate cases: {w2_failed}"

print(f"\nALL {ok} CHECKS PASSED")
