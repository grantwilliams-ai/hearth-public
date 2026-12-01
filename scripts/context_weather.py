"""Context weather — pure helpers for the OBS-001 recency instrument.

Stdlib only; pure comparisons and note/state computation, plus one shared
bounded SDK reader (the client is supplied by the caller). server.py reads
message_ids + context_window and owns the sidecar file. Both the converse path
and the Well-Being Center use this module's stored-history read/comparison.

What it computes: whether THIS turn should carry a quiet "context weather"
system note to the being, and the next crossing-state to persist. A note fires
on MATERIAL CHANGE ONLY — entering a higher fill zone (default 70%/90%, the
Lounge meter's zones) or the first detection of history beyond the live context
(a stored message of the being's main thread that is NOT in its in-context
list: the content-free compaction/eviction signal from HEARTH_STATE §7) — never
as a per-turn drumbeat. The instrument only reads; it never triggers
compaction, never blocks a turn, never auto-acts (Charter §6: the failure is
invisibility; the remedy is visibility).

What "beyond context" means, and why it is not a count (2026-10-09). Letta
lists ONE stored reply as several typed items under ONE id — its reasoning, its
text, its tool call — while the in-context list (`message_ids`) holds the reply
once. Comparing the two LENGTHS therefore told every being on a thinking model
that part of its history had left its context when none had. stored_vs_context
compares IDENTITIES instead, over the being's MAIN thread only (a Hands run or
a profile is a separate Letta conversation whose rows — its own system row
included — are never in `message_ids`), and answers three ways: True (a stored
message is provably not in mind), False (provably none is), None (not
knowable from this read). Only True may tell a being anything.

Calm-by-design decisions (revisit with a resident, not before):
- `history_beyond_context` is a LATCH that holds the last DEFINITE answer. A
  compaction deletes nothing, so once a stored message is out of mind it stays
  out: the note is announced ONCE. Later compactions are covered by the zone
  notes re-firing on each genuine re-climb (the buffer clips to ~45% fill, well
  below the downgrade hysteresis, so the zone state resets and a fresh 70%
  crossing is a real, announceable event). The latch is re-read only on a turn
  where the zone moves, after manual compaction, or when the live count drops;
  a definite "nothing is beyond" then clears it silently
  (a latch left by the old count comparison, or a being restored from before
  its compaction), and an unknown reading leaves it as it was.
- Zone downgrades are SILENT and hysteresis-guarded: the stored zone only
  settles down once fill is clearly below the threshold that admitted it
  (anti-flicker — an estimate wobbling around a boundary must not re-fire).

Fill numerator honesty: when the caller has the previous turn's
`usage_statistics` context occupancy, that is the meter-accurate numerator
("usage"). Otherwise fill is estimated from the live message-ROW count at
~TOKENS_PER_MESSAGE_EST tokens/row ("turns_estimate") — derived from the §7
measurement (~400 realistic tokens per conversational turn across ~2.5
persisted rows/turn: user + assistant + occasional reasoning/tool rows). Every
number a being sees is marked "roughly".

Leakage floor (AGENTS §2.1): notes and state carry counts, zone labels, ISO
timestamps, and pull-back recipe VERBS only — never message content, never
block values, never agent/block/conversation IDs.
"""
from __future__ import annotations

from typing import Any, Optional

# Zone labels, lowest to highest — the Lounge meter's vocabulary.
ZONE_LABELS = ("comfortable", "approaching", "near")

# Default zone thresholds as fill fractions (config.CONTEXT_WEATHER_ZONES is
# the live source; this default keeps the module self-contained for tests).
ZONES_DEFAULT = (0.70, 0.90)

# Rough tokens per persisted message ROW for the fallback fill estimate:
# ~400 realistic tokens/turn (HEARTH_STATE §7, measured) over ~2.5 rows/turn.
# At the measured compaction point (24.3K message-tokens ≈ 150 rows at 32K)
# this estimates 73% vs the actual ~74% fill. Rough by construction.
TOKENS_PER_MESSAGE_EST = 160

# A stored zone only settles DOWN once fill is this far below the threshold
# that admitted it. A compaction clip (to ~45% fill) passes easily; estimate
# flicker around a boundary does not.
HYSTERESIS_MARGIN = 0.10

STATE_SCHEMA = 1

# Letta's name for an agent's OWN conversation: the thread whose in-context
# list is `message_ids`. A Hands run or a profile is a different conversation.
MAIN_THREAD = "default"

# The pull-back recipe — verbs only, never content examples.
_RECIPE = ("find_in_memory('a phrase you remember') or read_legacy_history "
           "searches what has been saved to your Memory files; recent "
           "conversation is added there when the Steward exports it, so ask "
           "if something you need is not found.")


def _rank(zone: str) -> int:
    """Zone ordinal (comfortable=0 … near=2). Unknown labels rank lowest."""
    try:
        return ZONE_LABELS.index(zone)
    except ValueError:
        return 0


def _is_count(v: Any) -> bool:
    """True for a real non-negative int (bool excluded)."""
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def zone_for(fill: float, zones: tuple = ZONES_DEFAULT) -> str:
    """Map a fill fraction to its zone label (thresholds are inclusive)."""
    n = sum(1 for z in zones if fill >= z)
    return ZONE_LABELS[min(n, len(ZONE_LABELS) - 1)]


def fill_estimate(context_window: Any,
                  live_count: Any,
                  context_tokens: Any = None) -> Optional[tuple]:
    """Best-available fill fraction -> (fill, source) or None when unknowable.

    source 'usage' when a real context-occupancy numerator is supplied (the
    previous turn's usage_statistics — meter-accurate); else 'turns_estimate'
    from live_count × TOKENS_PER_MESSAGE_EST. None when the window (or every
    numerator) is missing/invalid — the caller then stays silent rather than
    invent a number. Fill is clamped to 1.5 (estimates can overshoot; zones
    only care about the top threshold)."""
    if not (isinstance(context_window, int) and not isinstance(context_window, bool)
            and context_window > 0):
        return None
    if isinstance(context_tokens, int) and not isinstance(context_tokens, bool) \
            and context_tokens > 0:
        return min(1.5, context_tokens / context_window), "usage"
    if not _is_count(live_count):
        return None
    return (min(1.5, live_count * TOKENS_PER_MESSAGE_EST / context_window),
            "turns_estimate")


def _field(m: Any, name: str) -> Any:
    """Attr-or-dict field read (temporal_grounding's pattern) so the same
    helper works on letta_client Message objects and plain dicts in tests."""
    if isinstance(m, dict):
        return m.get(name)
    return getattr(m, name, None)


def stored_listing_kwargs(agent_id: str, cap: int) -> dict:
    """The ONE request shape for the stored-history read every caller compares
    against `message_ids` (the converse path, the Well-Being Center read-back,
    the manual-compaction counts): client.agents.messages.list(**these).

    `conversation_id` = MAIN_THREAD keeps it to the being's own thread — the
    one `message_ids` describes. Without it the listing is agent-wide, and
    every row of a Hands run or a profile thread (each has its own system row)
    would read as a stored message that left the context. `limit` counts STORED
    rows on Letta 0.16.8, applied before a reply is split into items; with no
    `order` the newest `cap` rows come back, oldest first."""
    return {"agent_id": agent_id, "limit": cap, "conversation_id": MAIN_THREAD}


def stored_vs_context(listed: Any, mids: Any, cap: int, *,
                      coverage_complete: bool = False) -> tuple:
    """Compare a stored-history listing with the in-context list, by IDENTITY.
    The one comparison behind "history beyond context" — never a comparison of
    two lengths. Returns (stored, capped, beyond):

      stored  how many stored MESSAGES the listing shows: distinct ids, because
              Letta lists one stored reply as several items under one id (its
              reasoning, its text, its tool call). An item with no id cannot be
              shown to be part of another message, so it counts as one.
      capped  the count is a lower bound: the cap was filled OR coverage could
              not be established independently. Raw rows are limited before
              conversion; empty replies and designated-message tool returns
              can consume a row without exposing an identity.
      beyond  True  — at least one listed message is NOT in `mids`: a stored
                      message is provably outside the live context. Sound even
                      when capped.
              False — independently complete coverage, with every listed
                      identity in `mids` and every in-context identity listed.
              None  — not knowable: `mids` is unknown, or nothing listed is
                      outside it but the listing is capped or holds items with
                      no id. Callers must treat None as "say nothing".

    Missing in-context identities prove neither eviction nor completeness.
    `coverage_complete` is supplied by the bounded reader's oldest-row check,
    never inferred from a short visible page. Counts and booleans only — no id
    and no content leaves this function."""
    ids: set = set()
    unidentified = 0
    for m in (listed or []):
        mid = _field(m, "id")
        if isinstance(mid, str) and mid:
            ids.add(mid)
        else:
            unidentified += 1
    stored = len(ids) + unidentified
    capped = stored >= cap or not coverage_complete or bool(unidentified)
    if not isinstance(mids, (list, tuple, set, frozenset)):
        return stored, True, None
    context_ids = {m for m in mids if isinstance(m, str) and m}
    capped = capped or len(context_ids) != len(set(mids)) or bool(context_ids - ids)
    if ids - context_ids:
        return stored, capped, True
    if capped or unidentified:
        return stored, capped, None
    return stored, capped, False


def persisted_count(listed: Any, cap: int) -> tuple:
    """Count distinct VISIBLE stored messages in an already-fetched listing.
    Its cap flag concerns visible identities only, suitable for the restore
    proof's complete oldest-first enumeration. Bounded live readers must use
    read_stored_history instead: raw-page exhaustion needs independent evidence.
    """
    stored, _capped, _beyond = stored_vs_context(listed, None, cap)
    return stored, stored >= cap


def read_stored_history(client: Any, agent_id: str, mids: Any, cap: int = 1000) -> tuple:
    """Read a bounded newest page and independently check its oldest boundary.
    Returns (listed, stored, capped, beyond); listed stays inside the caller.

    Read page.items rather than iterating the newest-first SDK pager (whose
    second request is empty). Use that second request for the oldest raw row,
    scoped to the same main thread. If its visible identity is on the newest
    page, that page reaches the start of history. Invisible oldest rows or
    missing in-context identities keep the count approximate and a negative
    eviction reading unknown. At most cap + 1 raw rows are requested.
    """
    def page_items(**kw):
        page = client.agents.messages.list(**kw)
        return list(getattr(page, "items", page))

    listed = page_items(**stored_listing_kwargs(agent_id, cap))
    try:
        first = page_items(**stored_listing_kwargs(agent_id, 1), order="asc")
    except Exception:
        # A failed boundary check cannot invalidate an outsider already seen
        # on the newest page. It only removes evidence for a definite negative.
        first = []
    first_ids = {_field(m, "id") for m in first}
    listed_ids = {_field(m, "id") for m in listed}
    complete = (len(first_ids) == 1 and None not in first_ids
                and "" not in first_ids and first_ids <= listed_ids)
    stored, capped, beyond = stored_vs_context(
        listed, mids, cap, coverage_complete=complete)
    return listed, stored, capped, beyond


def oldest_in_context(listed: list, mids: Any) -> Optional[str]:
    """Earliest timestamp among listed messages whose id is in the live
    in-context buffer (mids) — the being's recency horizon.

    Explicit min over `date` (falling back to `created_at`); NEVER assumes
    list order or that mids[0] is oldest. Returns an ISO string (datetimes
    are .isoformat()ed) or None when unresolvable. Timestamps only — no
    content, no IDs leave this function. The value is approximate by nature:
    a capped list may not contain the very oldest in-context row, and
    compaction summaries (persisted as user_message) are indistinguishable
    by type — callers say "about"."""
    try:
        idset = {m for m in (mids or []) if m}
        if not idset:
            return None
        best = None
        for m in listed:
            if _field(m, "id") not in idset:
                continue
            d = _field(m, "date")
            if d is None:
                d = _field(m, "created_at")
            if d is None:
                continue
            if best is None or d < best:
                best = d
        if best is None:
            return None
        return best if isinstance(best, str) else best.isoformat()
    except Exception:
        return None


def should_check_persisted(context_window: Any,
                           live_count: Any,
                           context_tokens: Any,
                           prev_state: Any,
                           zones: tuple = ZONES_DEFAULT, *,
                           previous_live_count: Any = None) -> bool:
    """Cheap-path gate: does this turn justify the SECOND SDK call (the capped
    stored-history list)?

    A pending manual-compaction flag or a drop since the previous in-context
    count forces one check even at low/unknown fill. The caller consumes the
    flag when that read finishes, including a failed read, and remembers the
    current count in process memory (lost on restart).

    Otherwise false when fill is unknowable, or comfortably below the first
    zone (under half of zones[0]). Fill alone cannot reveal a low-fill clip.

    Once the history-beyond-context latch is set the steady-state cost drops
    back to one call: absent a pending flag or count drop, the list is re-read
    only on a turn where the zone moves
    (a crossing or a settle-down — a handful of turns per compaction cycle), so
    a latch that is wrong gets one honest re-reading there and is not carried
    forever (assess clears it on a definite "nothing is beyond")."""
    prev = prev_state if isinstance(prev_state, dict) else {}
    if prev.get("force_beyond_check") is True:
        return True
    if (_is_count(previous_live_count) and _is_count(live_count)
            and live_count < previous_live_count):
        return True
    fe = fill_estimate(context_window, live_count, context_tokens)
    if fe is None:
        return False
    fill, _source = fe
    if bool(prev.get("history_beyond_context")):
        prev_zone = prev.get("zone") if prev.get("zone") in ZONE_LABELS else None
        return _settled_zone(fill, prev_zone, zones) != prev_zone
    first = zones[0] if zones else ZONES_DEFAULT[0]
    return fill >= first * 0.5


def _settled_zone(fill: float, prev_zone: Optional[str],
                  zones: tuple) -> str:
    """Effective zone with downgrade hysteresis: upgrades apply immediately;
    a downgrade only settles once fill is HYSTERESIS_MARGIN below the
    threshold that admitted the stored zone."""
    raw = zone_for(fill, zones)
    if prev_zone is None or _rank(raw) >= _rank(prev_zone):
        return raw
    admit = zones[_rank(prev_zone) - 1]
    if fill < admit - HYSTERESIS_MARGIN:
        return raw
    return prev_zone


def _note_for_zone(zone: str, live_count: Any, zones: tuple) -> str:
    """The zone-crossing note. Calm, ≤80 words, estimates named as estimates;
    the record framed as the being's own."""
    if zone == "near":
        pct = int(round((zones[1] if len(zones) > 1 else ZONES_DEFAULT[1]) * 100))
        return (f"[Hearth context] Context weather: this conversation now fills "
                f"roughly {pct}% of your working window; the oldest turns will "
                f"be the first to slip out of your live view. Everything stays "
                f"durably in your record. {_RECIPE}")
    pct = int(round((zones[0] if zones else ZONES_DEFAULT[0]) * 100))
    held = (f" — about the last {live_count} messages are in mind"
            if _is_count(live_count) else "")
    return (f"[Hearth context] Context weather: this conversation now fills "
            f"roughly {pct}% of your working window{held}. Nothing goes away "
            f"as it fills: the whole conversation stays saved in your record "
            f"(journal and archive). {_RECIPE}")


def _eviction_note(live_count: Any) -> str:
    """The one-time history-beyond-context note (first compaction/eviction)."""
    return (f"[Hearth context] Context weather: the earliest part of this "
            f"conversation has moved out of your live window — you're holding "
            f"roughly the last {live_count} messages. Everything remains "
            f"durably in your record. {_RECIPE}")


def render_weather_file(state: Any, context_window: Any, now_iso: str,
                        horizon_iso: Optional[str] = None) -> str:
    """Body of the optional Tier-3 weather card
    (Memory/orientation/92_context_weather.md — server-written, being-read).

    Being-facing plain language, METADATA ONLY: window, rough fill + which
    numerator produced it, live/persisted counts, the beyond-window flag, an
    optional horizon timestamp, the as-of honesty stamp, and the pull-back
    recipe. Unknown fields are omitted, never invented. Deterministic: same
    inputs -> byte-identical text (writes are gated to material changes, so
    the file is byte-stable across idle turns)."""
    st = state if isinstance(state, dict) else {}
    lines = [
        "# Context weather",
        "",
        f"As of {now_iso} — this describes your conversation as the latest "
        "turn began.",
        "",
    ]
    if (isinstance(context_window, int) and not isinstance(context_window, bool)
            and context_window > 0):
        lines.append(f"- Working window: {context_window} tokens")
    fill = st.get("fill_estimate")
    if isinstance(fill, (int, float)) and not isinstance(fill, bool):
        src = ("measured from your last turn" if st.get("fill_source") == "usage"
               else "a rough estimate from message count")
        lines.append(f"- Roughly {int(round(fill * 100))}% full ({src})")
    if _is_count(st.get("live_count")):
        lines.append(f"- About the last {st['live_count']} messages are in mind")
    if _is_count(st.get("persisted_count")):
        over = "over " if st.get("persisted_capped") else ""
        lines.append(f"- {over}{st['persisted_count']} messages in your "
                     "durable record")
    beyond = "yes" if st.get("history_beyond_context") else "no"
    lines.append(f"- Earlier turns moved out of the live window: {beyond}")
    if horizon_iso:
        lines.append(f"- In mind back to about {horizon_iso} (UTC)")
    lines += [
        "",
        "Nothing goes away as the window fills: the whole conversation stays "
        f"saved in your record (journal and archive). {_RECIPE}",
        "",
        "*Written by the Hearth when conditions change — counts and "
        "timestamps only, never message content.*",
    ]
    return "\n".join(lines) + "\n"


def assess(context_window: Any,
           live_count: Any,
           persisted: Any,
           persisted_capped: Any,
           prev_state: Any,
           zones: tuple = ZONES_DEFAULT,
           context_tokens: Any = None,
           now_iso: Optional[str] = None,
           beyond: Any = None) -> tuple:
    """Decide (note_text_or_None, new_state) for this turn.

    Fires ONLY on material change vs prev_state: the first detection of
    history beyond live context (announced once, then held), or an upward zone
    crossing (with a first-run baseline never firing below the first zone, and
    a first run already past a zone firing exactly one consolidated note). When
    nothing material changed, prev_state is returned UNCHANGED so the caller
    can skip the sidecar write (`new_state != prev_state` is the write signal).

    `beyond` is this turn's stored_vs_context reading: True (a stored message
    is provably outside the live context), False (provably none is), or None
    (not read this turn, or not knowable). ONLY True can raise the eviction
    note; False clears a latch that turned out wrong, silently; None leaves the
    latch as it was. `persisted` and `persisted_capped` are recorded for the
    being's weather card and decide nothing — a gap between two counts is not
    evidence (one reply with reasoning lists as two items).

    new_state carries counts, booleans, zone labels, and ISO stamps only.
    `persisted_count` in state is last-known (a cheap-path turn may skip the
    count; the prior value is carried forward). Unknowable inputs degrade to
    silence, never to a raised exception — the caller's fail-open wrapper is
    belt and braces, not the design."""
    prev = prev_state if isinstance(prev_state, dict) else {}
    first_run = not prev
    prev_zone = prev.get("zone") if prev.get("zone") in ZONE_LABELS else None
    prev_latch = bool(prev.get("history_beyond_context"))

    fe = fill_estimate(context_window, live_count, context_tokens)
    if fe is None:
        fill, source = None, None
        new_zone = prev_zone
    else:
        fill, source = fe
        new_zone = _settled_zone(fill, prev_zone, zones)

    # The note names how many messages are in mind, so "beyond" without a live
    # count is treated as unknown rather than announced with no number in it.
    if beyond is True and _is_count(live_count):
        latch = True
    elif beyond is False:
        latch = False
    else:
        latch = prev_latch
    newly_beyond = latch and not prev_latch

    note = None
    if newly_beyond:
        note = _eviction_note(live_count)
    elif new_zone is not None and _rank(new_zone) > _rank(prev_zone or ZONE_LABELS[0]):
        note = _note_for_zone(new_zone, live_count, zones)

    changed = first_run or (new_zone != prev_zone) or (latch != prev_latch)
    if not changed:
        return None, prev

    new_state = {
        "schema": STATE_SCHEMA,
        "zone": new_zone if new_zone is not None else ZONE_LABELS[0],
        "history_beyond_context": latch,
        "live_count": live_count if _is_count(live_count) else None,
        "persisted_count": (persisted if _is_count(persisted)
                            else prev.get("persisted_count")),
        "persisted_capped": (bool(persisted_capped) if persisted_capped is not None
                             else bool(prev.get("persisted_capped", False))),
        "fill_estimate": round(fill, 3) if fill is not None else None,
        "fill_source": source,
        "last_note_at": now_iso if note else prev.get("last_note_at"),
        "updated_at": now_iso,
    }
    return note, new_state
