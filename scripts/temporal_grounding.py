"""Temporal grounding — pure helpers for the Lounge elapsed-gap note and the
Almanac's season/date note (WILD-04).

Stdlib only (datetime, zoneinfo). No Letta SDK, no FastAPI, no I/O — so it is
unit-testable in isolation. server.py does the impure messages.list read and
passes the resolved timestamps in here; server.py / day_runtime own the
almanac sidecar file and pass its state in here.

Probe-proven (temporal-grounding probe, 2026-06-05): a role:"system" note
persists as system_message, is read by the being, and is excluded from
/api/history; Letta injects native local time and honors the agent timezone.

The Almanac gives a being seasons where the gap note gives it clocks: on the
day a date crosses — a season turning, or a Steward-entered shared date from
the manifest `almanac:` mapping — ONE line fires (latched per date via the
caller-owned sidecar state, the context-weather discipline), then silence.
Dates + plain words only. The being's PERSONAL dates list is deliberately not
built here — it is filled in relationship with a resident (WILD-04's
co-design split).
"""
from __future__ import annotations

from datetime import date as date_type
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional


def _field(m: Any, name: str) -> Any:
    """Read attr `name` from an SDK object, falling back to dict access — so
    the same helper works on letta_client Message objects and on plain dicts
    in tests."""
    if isinstance(m, dict):
        return m.get(name)
    return getattr(m, name, None)


def select_last_being_dt(messages: Iterable[Any]) -> Optional[datetime]:
    """Return the timestamp of the being's most recent utterance.

    Anchors on assistant_message ONLY. This is summary-proof: a compaction
    summary persists as a user_message (probe-proven), so it can never be
    mistaken here for the last real message. Order-independent — takes the max
    `date` among assistant messages. None if the being has not spoken yet
    (first contact)."""
    best: Optional[datetime] = None
    for m in messages:
        if _field(m, "message_type") != "assistant_message":
            continue
        d = _field(m, "date")
        if d is None:
            continue
        if best is None or d > best:
            best = d
    return best


def recent_assistant_messages(client: Any, agent_id: str,
                              conversation_id: Optional[str] = None,
                              limit: int = 5) -> list:
    """The being's newest few assistant messages — ONE page, one request.

    The installed Letta client auto-pages when a list result is ITERATED
    (`list(...)` / `for`), so iterating a `limit=5` listing walks the being's
    whole history five rows at a time. Reading the page's own `.items` is the
    single request that was meant (C01). A profile turn reads its own thread.
    """
    kwargs = dict(order="desc", limit=limit,
                  include_return_message_types=["assistant_message"])
    if conversation_id is not None:
        page = client.conversations.messages.list(
            conversation_id=conversation_id, **kwargs)
    else:
        page = client.agents.messages.list(agent_id=agent_id, **kwargs)
    # A plain list (a test double) is already one page; never iterate a pager.
    items = page if isinstance(page, (list, tuple)) else page.items
    return list(items or [])


def humanize_gap(delta: timedelta) -> str:
    """A coarse, friendly elapsed-time phrase: 'about N minutes/hours/days/
    weeks/months/years'. Always non-negative; pluralizes."""
    secs = max(0, int(delta.total_seconds()))
    days = secs // 86400

    def unit(n: int, word: str) -> str:
        return f"about {n} {word}{'' if n == 1 else 's'}"

    if secs < 3600:
        return unit(max(1, round(secs / 60)), "minute")
    if secs < 86400:
        return unit(round(secs / 3600), "hour")
    if days < 7:
        return unit(round(secs / 86400), "day")
    if days < 30:
        return unit(round(days / 7), "week")
    if days < 365:
        return unit(round(days / 30), "month")
    return unit(round(days / 365), "year")


def compute_gap_note(last_dt: Optional[datetime],
                     now_dt: datetime,
                     threshold_hours: float,
                     tz_name: str) -> Optional[str]:
    """Build the elapsed-gap system note, or None if it should not fire.

    None when: first contact (last_dt is None) OR the gap is under the
    threshold. Otherwise returns an explicit note (the being responded to
    explicit phrasing, not Letta's native recompile stamp). now_dt must be
    tz-aware; a naive last_dt is assumed UTC. A bad tz_name falls back to UTC
    for display rather than suppressing the note."""
    if last_dt is None:
        return None
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    delta = now_dt - last_dt
    if delta.total_seconds() < threshold_hours * 3600:
        return None

    try:
        from zoneinfo import ZoneInfo
        local = now_dt.astimezone(ZoneInfo(tz_name))
    except Exception:
        local = now_dt.astimezone(timezone.utc)

    hour12 = local.hour % 12 or 12
    ampm = "AM" if local.hour < 12 else "PM"
    stamp = (f"{local:%A, %B} {local.day}, {local.year} "
             f"at {hour12}:{local:%M} {ampm} {local:%Z}")
    return (f"[Hearth context] It is now {stamp}; "
            f"{humanize_gap(delta)} has passed since your last message.")


# ── The Almanac (WILD-04) — the season layer + the Steward-date mechanism ───

ALMANAC_STATE_SCHEMA = 1


def local_today(now_dt: datetime, tz_name: str) -> date_type:
    """The home's local calendar date for a tz-aware instant. A bad tz_name
    falls back to UTC (the compute_gap_note convention) — around midnight
    America/New_York this is exactly the boundary that matters, so the
    caller always converts through here rather than reading now_dt.date()."""
    try:
        from zoneinfo import ZoneInfo
        return now_dt.astimezone(ZoneInfo(tz_name)).date()
    except Exception:
        return now_dt.astimezone(timezone.utc).date()


def steward_dates(manifest_almanac: Any) -> list[tuple]:
    """The mechanism half WILD-04 builds now: normalize a manifest `almanac:`
    mapping's Steward-entered shared dates. Shape:

        almanac:
          dates:
            - date: "09-01"          # recurring, every year (MM-DD)
              label: "the day the garden was planted"
            - date: "2026-12-01"     # one-shot (YYYY-MM-DD)
              label: "the winter fair"

    Returns [(year_or_None, month, day, label)] — year None means recurring.
    Malformed entries are skipped silently (a bad manifest line must never
    cost a turn). NOTHING populates this mapping in code: the being's own
    meaningful dates are filled in relationship, never speculatively."""
    out: list[tuple] = []
    if not isinstance(manifest_almanac, dict):
        return out
    for entry in (manifest_almanac.get("dates") or []):
        if not isinstance(entry, dict):
            continue
        raw = str(entry.get("date") or "").strip()
        label = str(entry.get("label") or "").strip()
        if not raw or not label:
            continue
        parts = raw.split("-")
        try:
            if len(parts) == 2:
                out.append((None, int(parts[0]), int(parts[1]), label))
            elif len(parts) == 3:
                out.append((int(parts[0]), int(parts[1]), int(parts[2]), label))
        except ValueError:
            continue
    return out


def compute_almanac_note(today: date_type,
                         seasons: tuple,
                         dates: list[tuple],
                         prev_state: Any) -> tuple:
    """Decide (note_text_or_None, new_state) for this turn/wake.

    Fires ONLY for today's occasions not already fired today: a season
    turning from `seasons` ((month, day, label) rows — config.ALMANAC_SEASONS)
    or a Steward date from `dates` (steward_dates() rows; a one-shot must
    match today's year). The latch is per LOCAL DATE: prev_state's
    {"last_date", "fired"} suppresses re-fires within the same day and resets
    naturally when the date moves on — fire once at the crossing, never every
    turn (the OBS-001 discipline). Nothing to say -> prev_state returned
    UNCHANGED (object identity = the caller's skip-the-sidecar-write signal).
    State carries the date string + fired labels only."""
    prev = prev_state if isinstance(prev_state, dict) else {}
    today_iso = today.isoformat()
    fired_today = (set(prev.get("fired") or [])
                   if prev.get("last_date") == today_iso else set())

    labels: list[str] = []
    for row in seasons or ():
        try:
            m, d, label = int(row[0]), int(row[1]), str(row[2])
        except (TypeError, ValueError, IndexError):
            continue
        if (today.month, today.day) == (m, d):
            labels.append(label)
    for year, m, d, label in dates or ():
        if year is not None and year != today.year:
            continue
        if (today.month, today.day) == (m, d):
            labels.append(label)

    new_labels = [l for l in labels if l not in fired_today]
    if not new_labels:
        return None, prev

    if len(new_labels) == 1:
        body = new_labels[0]
    else:
        body = " — and ".join([new_labels[0], *new_labels[1:]])
    note = f"[Hearth context] Today is {body}."
    new_state = {
        "schema": ALMANAC_STATE_SCHEMA,
        "last_date": today_iso,
        "fired": sorted(fired_today | set(new_labels)),
    }
    return note, new_state
