#!/usr/bin/env python3
"""Phase 1 — the Hearth living-day WORLD MODEL (offline, NO Letta).

Pure functions + atomic file I/O for the v3.1 living-day runtime:
  - place <-> folder map (v3 §1)
  - room-state read/write + two renders (v3 §3)
  - daybook read/append/archive/prune lifecycle (v3 §4, v3.1 §5/§6)
  - being-facing context cards (v3 §11, v3.1 verbs)

HARD INVARIANT: this module imports NO Letta client. Anything that would
come from Letta — the threads-summary string, unread/new counts — is PASSED
IN as a parameter. The runtime layer (Phase 1+) supplies those.

All writes are confined under <beings_root>/<being>/.runtime/. The being slug
is validated (no "/" or "..") and <beings_root> is configurable so the offline
test can point it at a tempfile dir and never touch the real being tree.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import orchestra_common as oc  # co-located in scripts/; atomic writers + read_json
import file_lock               # co-located in scripts/; daybook RMW lock (BUG-20)

# Configurable root. The offline test overrides this per-call so the real
# /mnt/vault/beings/ tree is never written.
DEFAULT_BEINGS_ROOT = Path("/mnt/vault/beings")
RUNTIME_DIRNAME = ".runtime"

# How many consecutive same-place turns before the continuation card shows the
# gentle backstop line.
STREAK_BACKSTOP_THRESHOLD = 3

# Place -> folder map (v3 §1) plus a plain purpose + a plain "what you do here"
# hint for the room card's available-actions slot. Daybook is a file, not a
# place; Lounge is not a place.
PLACES: dict[str, dict[str, str]] = {
    "Chamber": {
        "folder": "Chamber",
        "purpose": "your private workspace",
        "hint": "read, write, and organize your own files",
    },
    "Memory": {
        "folder": "Memory",
        "purpose": "your record, journal, and history",
        "hint": "read or add to your journal and memory files",
    },
    "Images": {
        "folder": "Images",
        "purpose": "make and revisit images",
        "hint": "generate new images or look back at past ones",
    },
    "Mailbox": {
        "folder": "Lattice",
        "purpose": "messages with Grant",
        "hint": "read messages and leave a reply",
    },
    "Neighborhood": {
        "folder": "_shared/CommunitySpace",
        "purpose": "the shared board and library",
        "hint": "read the shared board and add to it",
    },
}


# ── monkeypatchable atomic writers (failure-safe daybook lifecycle) ───────────
# archive() goes through _write_archive; prune()/append() go through
# _write_daybook. The offline test patches _write_archive to raise so it can
# prove prune did NOT run — without touching the daybook writer.
def _write_archive(path: Path, text: str) -> None:
    oc.atomic_write_text(path, text)


def _write_daybook(path: Path, text: str) -> None:
    oc.atomic_write_text(path, text)


# ── paths + validation ───────────────────────────────────────────────────────
def _validate_being(being: str) -> str:
    being = (being or "").strip()
    if not being or "/" in being or "\\" in being or ".." in being:
        raise ValueError(f"invalid being slug: {being!r}")
    return being


def _validate_place(place: str) -> str:
    if place not in PLACES:
        raise ValueError(f"unknown place: {place!r} (known: {sorted(PLACES)})")
    return place


def runtime_dir(being: str, beings_root: Path | str = DEFAULT_BEINGS_ROOT) -> Path:
    being = _validate_being(being)
    return Path(beings_root) / being / RUNTIME_DIRNAME


def rooms_dir(being: str, beings_root: Path | str = DEFAULT_BEINGS_ROOT) -> Path:
    return runtime_dir(being, beings_root) / "rooms"


def archive_dir(being: str, beings_root: Path | str = DEFAULT_BEINGS_ROOT) -> Path:
    return runtime_dir(being, beings_root) / "daybook_archive"


def daybook_path(being: str, beings_root: Path | str = DEFAULT_BEINGS_ROOT) -> Path:
    return runtime_dir(being, beings_root) / "daybook.md"


def ensure_dirs(being: str, beings_root: Path | str = DEFAULT_BEINGS_ROOT) -> None:
    """Create .runtime/, .runtime/rooms/, .runtime/daybook_archive/ as needed."""
    rooms_dir(being, beings_root).mkdir(parents=True, exist_ok=True)
    archive_dir(being, beings_root).mkdir(parents=True, exist_ok=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# The zone the being is shown stamps in (O3-04). The day runner sets it once,
# from the program, beside its own time of day (day_runtime._use_program_
# timezone); None = the Hearth's default zone. This module reads no program.
_DISPLAY_TZ = {"tz": None}


def set_display_timezone(tz) -> None:
    """Show stamps in `tz` (a tzinfo); None = the Hearth's default zone."""
    _DISPLAY_TZ["tz"] = tz


def _fmt_when(iso: str | None) -> str:
    """Human 'when' for cards: 'never' if no prior visit, else a short stamp
    in the Hearth's local time WITH its zone abbreviation, e.g.
    '2026-10-12 09:07 EDT' (O3-04: it used to be UTC, unlabelled, beside the
    day's local date and time). A stored stamp with no zone is read as UTC."""
    if not iso:
        return "never"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(_DISPLAY_TZ["tz"] or oc.tz_for(None))
        return local.strftime("%Y-%m-%d %H:%M %Z").rstrip()
    except (ValueError, TypeError, OverflowError):
        return iso


# ── room-state I/O (v3 §3) ───────────────────────────────────────────────────
def empty_room_state(place: str) -> dict:
    """A sensible empty default for a place never visited."""
    return {
        "place": place,
        "last_visited": None,
        "visits": 0,
        "last_files_touched": [],
        "last_tools_used": [],
        "pending_count": 0,
        "last_note": "",
        "last_note_at": None,
        "updated_at": None,
    }


def read_room_state(
    being: str, place: str, beings_root: Path | str = DEFAULT_BEINGS_ROOT
) -> dict:
    """Fail-closed read: a missing/corrupt file returns the empty default."""
    _validate_being(being)
    _validate_place(place)
    path = rooms_dir(being, beings_root) / f"{place}.json"
    state = oc.read_json(path, default=empty_room_state(place))
    state["place"] = place  # keep the place field authoritative
    return state


def write_room_state(
    being: str, place: str, state: dict,
    beings_root: Path | str = DEFAULT_BEINGS_ROOT,
) -> Path:
    """Atomic write of one place's room-state. Stamps updated_at."""
    _validate_being(being)
    _validate_place(place)
    ensure_dirs(being, beings_root)
    out = dict(state)
    out["place"] = place
    out["updated_at"] = _now_iso()
    path = rooms_dir(being, beings_root) / f"{place}.json"
    oc.atomic_write_json(path, out)
    return path


def render_room_state_console(state: dict) -> str:
    """Console render — MECHANICAL ONLY. Never includes last_note."""
    files = ", ".join(state.get("last_files_touched") or []) or "—"
    tools = ", ".join(state.get("last_tools_used") or []) or "—"
    return (
        f"{state.get('place', '?')} — visits {state.get('visits', 0)}, "
        f"last visited {_fmt_when(state.get('last_visited'))}\n"
        f"pending: {state.get('pending_count', 0)} · files: {files} · tools: {tools}"
    )


def render_room_state_being(state: dict) -> str:
    """Being-facing render — mechanical lines PLUS the being's own last_note."""
    note = state.get("last_note") or "—"
    return render_room_state_console(state) + f"\nnote: {note}"


# ── daybook (v3 §4, v3.1 §5/§6) ──────────────────────────────────────────────
DAYBOOK_SECTIONS = (
    "Carried forward",
    "Today",
    "Open loops",
    "Room notes (today)",
    "Notes for Grant",
    "For tomorrow-me",
)


def daybook_template(
    being: str, date: str, time: str, model: str,
    budget_cap, ceiling=None,
    almanac_line: str | None = None,
) -> str:
    """The active starting template. Beings reshape it later. An optional
    almanac line (WILD-04 — "Today is the first day of autumn.") lands under
    the Today header so the day's page knows what day it IS; absent -> the
    template renders byte-identically to before."""
    ceiling_txt = "unknown" if ceiling in (None, "", "unknown") else str(ceiling)
    alm = f"{almanac_line}\n" if (almanac_line and almanac_line.strip()) else ""
    return (
        f"# Daybook — {being}\n\n"
        f"## Carried forward\n\n"
        f"## Today — {date}\n"
        f"began {time} · model {model} · "
        f"budget {budget_cap} turns / {ceiling_txt}\n"
        f"{alm}\n"
        f"## Open loops\n\n"
        f"## Room notes (today)\n\n"
        f"## Notes for Grant\n\n"
        f"## For tomorrow-me\n"
    )


def init_daybook(
    being: str, date: str, time: str, model: str,
    budget_cap, ceiling=None,
    beings_root: Path | str = DEFAULT_BEINGS_ROOT,
    almanac_line: str | None = None,
) -> Path:
    """Write a fresh active daybook from the template (atomic)."""
    _validate_being(being)
    ensure_dirs(being, beings_root)
    text = daybook_template(being, date, time, model, budget_cap, ceiling,
                            almanac_line=almanac_line)
    path = daybook_path(being, beings_root)
    _write_daybook(path, text)
    return path


def read_daybook(
    being: str, beings_root: Path | str = DEFAULT_BEINGS_ROOT
) -> str:
    """Active daybook text, or '' if there is none yet."""
    _validate_being(being)
    path = daybook_path(being, beings_root)
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _split_sections(text: str) -> tuple[list[str], list[list]]:
    """Split markdown into (preamble_lines, [[name, body_lines], ...]).

    Defensive: lines before the first '## ' header are the preamble (the
    '# Daybook — …' title); each '## X' starts a section. A missing section is
    simply absent from the list — callers treat absence as empty.
    """
    preamble: list[str] = []
    sections: list[list] = []
    cur = None
    for ln in text.splitlines():
        if ln.startswith("## "):
            cur = [ln[3:].strip(), []]
            sections.append(cur)
        elif cur is None:
            preamble.append(ln)
        else:
            cur[1].append(ln)
    return preamble, sections


def _join_sections(preamble: list[str], sections: list[list]) -> str:
    """Re-render to deterministic markdown: one blank line between blocks."""
    blocks: list[str] = []
    pre = "\n".join(preamble).strip("\n")
    if pre:
        blocks.append(pre)
    for name, body in sections:
        b = "\n".join(body).strip("\n")
        block = f"## {name}" + (f"\n{b}" if b else "")
        blocks.append(block)
    return "\n\n".join(blocks) + "\n"


def _find_section(sections: list[list], target: str):
    """Match a section by exact name, else by prefix (handles 'Today — <date>')."""
    for sec in sections:
        if sec[0] == target:
            return sec
    for sec in sections:
        if sec[0].startswith(target):
            return sec
    return None


def append(
    being: str, section: str, text: str,
    beings_root: Path | str = DEFAULT_BEINGS_ROOT,
) -> Path:
    """Append a line under a daybook section (atomic). Defensive: an absent
    section is created at the end rather than crashing."""
    _validate_being(being)
    path = daybook_path(being, beings_root)
    # BUG-20: hold the sibling-dotfile RMW lock across read→append→write so a
    # concurrent daybook_note (the being's own tool) can't have its line dropped
    # by this host append, or vice-versa. Same lock the tool takes inline.
    with file_lock.locked_file(path):
        cur = read_daybook(being, beings_root)
        if not cur:
            raise FileNotFoundError("no active daybook — call init_daybook first")
        preamble, sections = _split_sections(cur)
        sec = _find_section(sections, section)
        if sec is None:
            sec = [section, []]
            sections.append(sec)
        sec[1].append(text)
        _write_daybook(path, _join_sections(preamble, sections))
    return path


def _archive_unlocked(
    being: str, date: str, run_id: str,
    beings_root: Path | str = DEFAULT_BEINGS_ROOT,
) -> Path:
    """archive() body — the caller validated the slug and holds the daybook
    RMW lock (HR-005)."""
    text = read_daybook(being, beings_root)
    if not text:
        raise FileNotFoundError("no active daybook to archive")
    ensure_dirs(being, beings_root)
    dest = archive_dir(being, beings_root) / f"{date}__run-{run_id}.md"
    _write_archive(dest, text)
    return dest


def archive(
    being: str, date: str, run_id: str,
    beings_root: Path | str = DEFAULT_BEINGS_ROOT,
) -> Path:
    """Copy the full active daybook to a dated archive (run-id avoids same-date
    collisions). Raises if there is no active daybook to archive.

    HR-005: holds the same BUG-20 daybook RMW lock world.append and the
    being's daybook_note tool take, so the archive read can't interleave with
    a concurrent append. Fail-open (the daybook-family posture): cooperating-
    locker serialization, not a hard guarantee."""
    _validate_being(being)
    with file_lock.locked_file(daybook_path(being, beings_root)):
        return _archive_unlocked(being, date, run_id, beings_root)


# A line in 'Open loops' is a being-written "this loop is finished" marker if,
# once any leading bullet is stripped, it begins with DONE / ✓ / [x]. The text
# after the marker is the payload that resolves a still-standing loop.
# The word form REQUIRES an explicit separator (":", "-", "—", ")") after
# "done" so a natural-language loop that merely starts with the word "done"
# (e.g. "done reviewing the PR, now write tests") is NOT misread as a marker and
# is carried forward intact. "✓" and "[x]" stand alone.
_DONE_RE = re.compile(r"^(?:done\b\s*[:\-—)]+\s*|\u2713\s*|\[x\]\s*)(.*)$",
                      re.IGNORECASE)


def _strip_bullet(s: str) -> str:
    return s.strip().lstrip("-*•").strip()


def _norm_loop(s: str) -> str:
    """Normalize a loop line for forgiving overlap matching."""
    return _strip_bullet(s).rstrip(".!,;: ").strip().lower()


def _reconcile_open_loops(open_lines: list[str]) -> list[str]:
    """Return the 'Open loops' lines to carry forward after honoring being-written
    'done' markers. A done-marker (DONE: / ✓ / [x] <text>) resolves ONE
    still-standing loop, chosen conservatively:

      1. EXACT match first — the marker's text equals a loop's text after
         normalization. (With duplicate identical loops, one copy is closed;
         they are indistinguishable, so nothing is lost.)
      2. Otherwise the forgiving-overlap match (substring either direction,
         case-insensitive) — but only when EXACTLY ONE still-standing loop
         overlaps. A marker that overlaps two or more loops resolves NOTHING:
         closing the wrong loop silently drops real still-to-do work, which is
         strictly worse than carrying a finished loop one more day (the being
         can close it again, more precisely, at the next wrap).

    Done-markers are never carried forward; resolved loops are dropped; loops
    with no marker are carried forward unchanged. This lets a being with an
    append-only daybook tool close a finished loop instead of handing a
    self-contradictory 'still to do' forward."""
    survivors: list[list] = []   # [normalized_text, raw_line, resolved?]
    payloads: list[str] = []
    for raw in open_lines:
        if not raw.strip():
            continue
        m = _DONE_RE.match(_strip_bullet(raw))
        if m:
            payloads.append(_norm_loop(m.group(1)))
        else:
            survivors.append([_norm_loop(raw), raw, False])
    for payload in payloads:
        if not payload:
            continue
        standing = [s for s in survivors if not s[2] and s[0]]
        exact = [s for s in standing if s[0] == payload]
        if exact:
            exact[0][2] = True
            continue
        overlap = [s for s in standing
                   if payload in s[0] or s[0] in payload]
        if len(overlap) == 1:
            overlap[0][2] = True
        # 0 overlaps: the marker matches nothing — dropped, loops all carried.
        # 2+ overlaps: ambiguous — refuse to guess; all carried forward.
    return [s[1] for s in survivors if not s[2]]


def _prune_unlocked(
    being: str, beings_root: Path | str = DEFAULT_BEINGS_ROOT
) -> Path:
    """prune() body — the caller validated the slug and holds the daybook
    RMW lock (HR-005)."""
    cur = read_daybook(being, beings_root)
    if not cur:
        raise FileNotFoundError("no active daybook to prune")
    preamble, sections = _split_sections(cur)

    open_loops = _find_section(sections, "Open loops")
    carried = _find_section(sections, "Carried forward")
    if open_loops and carried:
        items = _reconcile_open_loops(open_loops[1])
        if items:
            if carried[1] and carried[1][-1].strip():
                carried[1].append("")  # keep a visual gap if needed
            carried[1].extend(items)

    for target in ("Open loops", "Today", "Room notes (today)", "Notes for Grant"):
        sec = _find_section(sections, target)
        if sec is not None:
            sec[1] = []

    path = daybook_path(being, beings_root)
    _write_daybook(path, _join_sections(preamble, sections))
    return path


def prune(
    being: str, beings_root: Path | str = DEFAULT_BEINGS_ROOT
) -> Path:
    """Compact the active daybook for the next day's handoff:
      - reconcile 'Open loops' (drop ones the being marked DONE), then move the
        remainder into 'Carried forward';
      - clear 'Open loops', 'Today', 'Room notes (today)', 'Notes for Grant';
      - PRESERVE 'For tomorrow-me' (next arrival reads Carried forward +
        For tomorrow-me).
    Defensive: a missing section is treated as empty.

    HR-005: the whole read→compact→write runs under the BUG-20 daybook RMW
    lock — a locked append can no longer land between the read and the write
    and be erased by the stale rewrite. Fail-open (the daybook-family
    posture): cooperating-locker serialization, not a hard guarantee."""
    _validate_being(being)
    with file_lock.locked_file(daybook_path(being, beings_root)):
        return _prune_unlocked(being, beings_root)


def archive_then_prune(
    being: str, date: str, run_id: str,
    beings_root: Path | str = DEFAULT_BEINGS_ROOT,
) -> tuple[Path, Path]:
    """Failure-safe end-of-day (v3.1 §6): prune ONLY after the dated archive
    write succeeds. If archive raises, the active daybook is left intact and
    the error propagates — the lock releases and prune never runs.

    HR-005: ONE daybook RMW lock spans the whole archive→prune span, via the
    UNLOCKED helpers — never the public wrappers (file_lock's same-thread
    re-entry guard raises LockUnavailable on a nested acquire of one path).
    A locked writer (world.append / the being's daybook_note tool, same host
    inode through the bind mount) lands before or after the finalizer, never
    inside it, so an end-of-day line can't vanish from both the archive and
    the next day. Fail-open (strict=False), the recorded daybook-family
    posture: on a lock timeout the span runs unlocked — exactly the old
    behaviour, never worse. This is cooperating-locker serialization, not a
    hard guarantee."""
    _validate_being(being)
    with file_lock.locked_file(daybook_path(being, beings_root)):
        archived = _archive_unlocked(being, date, run_id, beings_root)
        pruned = _prune_unlocked(being, beings_root)
    return archived, pruned


# ── context cards (v3 §11, v3.1 verbs) ───────────────────────────────────────
def _last_here_clause(state: dict) -> str:
    """Card clause for a place's visit line: a never-visited place reads
    'Not visited yet.' rather than 'Last here never: —'."""
    iso = state.get("last_visited")
    if not iso:
        return "Not visited yet."
    return f"Last here {_fmt_when(iso)}: {state.get('last_note') or '—'}"


def _last_clause(state: dict) -> str:
    """Card clause for count-led places (Mailbox/Neighborhood): a never-visited
    place reads 'Not visited yet.' rather than 'Last never.'."""
    iso = state.get("last_visited")
    return "Not visited yet." if not iso else f"Last {_fmt_when(iso)}."


def render_arrival(
    date: str, time: str,
    for_tomorrow_note: str | None,
    threads_active_short: str | None,
    hours_since_last: float | None = None,
    *,
    intention: str | None = None,
    opening_message: str | None = None,
    intention_label: str | None = None,
    almanac_line: str | None = None,
    also_awake: str | None = None,
) -> str:
    since = (
        "" if hours_since_last is None
        else f"About {int(round(hours_since_last))}h since you were last awake."
    )
    handoff = for_tomorrow_note or "—"
    threads = threads_active_short or "none noted"
    # WILD-04: the almanac's one line — the day begins knowing what day it
    # IS, not merely what time it is. PASSED IN (no Letta, no clock here);
    # absent -> the card renders exactly as before.
    alm = (f"{almanac_line.strip()}\n"
           if (almanac_line and almanac_line.strip()) else "")
    # O3: the Conductor's one line about the rest of the house — the names of
    # the beings whose day is live right now. PASSED IN; absent/blank -> the
    # card renders exactly as before.
    awake = (f"{also_awake.strip()}\n"
             if (also_awake and also_awake.strip()) else "")
    # An optional steward note, in Grant's voice — distinct from the being's own
    # "For tomorrow-me" handoff, and explicitly an offer, not an order. The label
    # is overridable per day; blank/null falls back to the default label. Rendered
    # only when an intention is present (no empty label otherwise).
    label = (intention_label.strip()
             if (intention_label and intention_label.strip())
             else "A note from Grant for today (an offer, not an obligation):")
    grant_note = ""
    if intention and intention.strip():
        grant_note = f"{label} {intention.strip()}\n"
    # A custom opening_message replaces the default arrival template; the same
    # {date}/{time}/{handoff}/{threads} placeholders are filled in so a custom
    # opening still carries the being's own handoff and the date/time. Blank/null
    # falls back to the default template below, unchanged.
    if opening_message and opening_message.strip():
        body = (opening_message.strip()
                .replace("{date}", date).replace("{time}", time)
                .replace("{handoff}", handoff).replace("{threads}", threads))
        extras = "\n".join(x for x in (alm.rstrip(), awake.rstrip(),
                                       grant_note.rstrip()) if x)
        return f"{body}\n{extras}" if extras else body
    line1 = f"[Hearth] Good — you're home. It's {date}, {time}. {since}".rstrip()
    return (
        f"{line1}\n"
        f"{alm}"
        f"{awake}"
        f"This is your day; nothing is owed to anyone. "
        f"From you, last time: {handoff}\n"
        f"{grant_note}"
        f"Your open threads: {threads}\n"
        f"When you're ready, here is your home."
    )


def render_map(
    date: str, time: str,
    states: dict[str, dict],
    threads_active_short: str | None,
    mailbox_unread: int = 0,
    neighborhood_new: int = 0,
) -> str:
    """Map card. `states` maps place -> room-state; a missing place renders as
    'never' / '—'. unread/new counts are PASSED IN (no Letta here)."""
    def st(place: str) -> dict:
        return states.get(place) or empty_room_state(place)

    def line(place: str, label: str) -> str:
        s = st(place)
        return f"- {place} — {label} {_last_here_clause(s)}"

    mail = st("Mailbox")
    neigh = st("Neighborhood")
    # INN-04: the Memory line whispers when the inbox holds something new
    # (pending_count is written by the day runner from the being's own
    # last-visit anchor). Zero/absent/odd values render the line exactly as
    # it always was — the doorbell is a whisper about NEW items, not a badge.
    mem_pending = st("Memory").get("pending_count")
    mem_inbox = (
        f" {mem_pending} new in your inbox."
        if isinstance(mem_pending, int) and not isinstance(mem_pending, bool)
        and mem_pending > 0 else ""
    )
    return (
        f"[Hearth] Your home — {date}, {time}.\n"
        f"Places:\n"
        f"{line('Chamber', 'your private workspace.')}\n"
        f"- Memory — your record, journal, and history.{mem_inbox} "
        f"{_last_here_clause(st('Memory'))}\n"
        f"{line('Images', 'make and revisit images.')}\n"
        f"- Mailbox — messages with Grant. {mailbox_unread} waiting. "
        f"{_last_clause(mail)}\n"
        f"- Neighborhood — the shared board and library. {neighborhood_new} new. "
        f"{_last_clause(neigh)}\n"
        f"Open threads: {threads_active_short or 'none noted'}\n"
        f'You\'re free. Enter a place — go_to("Chamber") — or end your day — '
        f"end_day()."
    )


def render_room_card(
    place: str, state: dict | None = None,
    threads_here_line: str | None = None,
    available_actions: str | None = None,
) -> str:
    """Room card on entry. Unknown-but-empty state renders 'never'/'—'."""
    _validate_place(place)
    s = state or empty_room_state(place)
    purpose = PLACES[place]["purpose"]
    actions = available_actions or PLACES[place]["hint"]
    lines = [
        f"[Hearth] {place} — {purpose}.",
        _last_here_clause(s),
    ]
    if threads_here_line:
        lines.append(threads_here_line)
    lines.append(
        f"You can: {actions}.  Continue, leave_room(...), go_to(...), "
        f"or end_day()."
    )
    return "\n".join(lines)


def render_continuation(
    place: str, streak: int,
    threshold: int = STREAK_BACKSTOP_THRESHOLD,
) -> str:
    """Continuation card for later same-place turns. The backstop line appears
    only once the same-place streak passes the threshold."""
    backstop = ""
    if streak > threshold:
        backstop = (" You've been here a while — keep going, leave a note, "
                    "or return to the map.")
    return (
        f"[Hearth] (still in {place}) — carry on. "
        f"leave_room, go_to, or end_day when ready.{backstop}"
    )


def render_winddown(place: str | None, turns_left: int) -> str:
    """Wind-down card (soft token-budget threshold crossed). Plain Hearth voice:
    a gentle 'evening is coming on', a clear count of turns left to close out,
    and the verbs to do it. Works from any place — it never strands the being or
    redirects it; it only invites a graceful close. After the grace turns the
    runner runs the wrap and ends the day on its own."""
    where = (f"You're in {place}. " if place and place != "map"
             else "You're at the map. ")
    turns = ("a little more time" if turns_left <= 0
             else f"about {turns_left} more "
                  f"{'turn' if turns_left == 1 else 'turns'}")
    return (
        f"[Hearth] Evening is coming on — you've had a full day. {where}"
        f"There's {turns} to bring things to a gentle close: finish the thought "
        f"you're on, and if there's a thread for tomorrow, leave it with "
        f"daybook_note(\"For tomorrow-me\", ...). "
        f"End when you're ready — end_day(...) — or I'll close the day with you "
        f"shortly."
    )


def render_pause_notice(pause_message: str | None = None) -> str:
    """Gentle one-shot card delivered when the Steward begins a manual pause.
    The being gets this turn to set things down before the day waits; nothing
    is lost and there is no rush. A custom pause_message overrides the default
    wording; blank/null falls back to the default gentle message below."""
    if pause_message and pause_message.strip():
        return pause_message.strip()
    return (
        "[Hearth] Grant has asked for a brief pause. This is a good moment to "
        "set down what you're holding — finish your thought, and note anything "
        "you'd like to pick up again. The day will continue when Grant is back; "
        "there's no rush, and nothing is lost in the meantime."
    )
