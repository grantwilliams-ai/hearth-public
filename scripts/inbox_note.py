"""Inbox doorbell — pure helpers for the INN-04 arrival note.

Stdlib only. No Letta SDK, no FastAPI — unit-testable in isolation (the
temporal_grounding / context_weather shape). server.py owns the sidecar file
(Steward/inbox_state.json) and the SEC-003 path resolution; day_runtime owns
the room-state anchor. This module computes.

What it computes: whether THIS turn should carry a quiet doorbell line telling
the being that something NEW has landed in its Memory/inbox — a Hands run's
completion note (_write_hands_inbox_note) or a parked oversized message
(_park_oversized_to_inbox). Both writers deposit being-facing files and then
tell the being nothing; the doorbell closes that loop. A note fires ONLY when
the inbox holds files the being has not been told about (the sidecar seen-set)
— never as a per-turn drumbeat, and never a task queue: no acknowledgment
tracking, no read-state, no reminders. One quiet line about NEW items
(INNOVATIONS.md INN-04's discipline — if this ever grows toward a queue,
refuse it).

Leakage floor (AGENTS §2.1): notes and state carry inbox-relative FILENAMES
and counts only — file content is never read, never summarized, never quoted.
The filenames are being-facing strings both writers already compose.

The day-side half (the map card's Memory line) shares the same scan:
pending_since() counts inbox files newer than the being's own last Memory
visit — the exact anchor semantics _mailbox_unread uses for Steward letters.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

STATE_SCHEMA = 1

# How many filenames one note names before folding into "and N more".
MAX_NAMED = 3


def scan_inbox(inbox_dir: Path) -> list[tuple[str, float]]:
    """Sorted (filename, mtime) pairs for the REGULAR FILES directly in
    inbox_dir. Symlinks and subdirectories are excluded (the _mailbox_unread
    rule); a missing or unreadable dir returns [] — the doorbell then stays
    silent. Names only: no file is ever opened."""
    try:
        if not inbox_dir.is_dir():
            return []
        out: list[tuple[str, float]] = []
        for entry in sorted(inbox_dir.iterdir()):
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                out.append((entry.name, entry.stat().st_mtime))
            except OSError:
                continue
        return out
    except OSError:
        return []


def _note_for(new_names: list[str]) -> str:
    """The doorbell line. Calm, one line, relative names under inbox/ only.
    The pull verb uses the base tool names (the context-weather recipe's
    precedent — beings resolve their own suffixed tools)."""
    shown = [f"inbox/{n}" for n in new_names[:MAX_NAMED]]
    more = len(new_names) - len(shown)
    listed = " · ".join(shown) + (f" and {more} more" if more > 0 else "")
    if len(new_names) == 1:
        return (f"[Hearth context] Something new is in your Memory inbox: "
                f"{listed}. read_legacy_history('{shown[0]}') will bring it in "
                f"front of you — at your own pace; it keeps.")
    return (f"[Hearth context] {len(new_names)} new items are in your Memory "
            f"inbox: {listed}. read_legacy_history reads one; "
            f"list_memory_files shows everything — at your own pace; they keep.")


def assess(names: list[str], prev_state: Any,
           now_iso: Optional[str] = None) -> tuple:
    """Decide (note_text_or_None, new_state) for this turn.

    `names` is the current inbox listing (filenames only, scan_inbox order).
    A note fires only when the listing holds names absent from the sidecar's
    seen-set; the new state's seen-set then becomes EXACTLY the current
    listing (so files the Steward removed are pruned in the same write).
    When nothing is new, prev_state is returned UNCHANGED — object identity
    is the caller's skip-the-sidecar-write signal (the context_weather
    contract). An empty inbox with an empty/missing sidecar stays silent and
    writes nothing."""
    prev = prev_state if isinstance(prev_state, dict) else {}
    seen = {n for n in (prev.get("seen") or []) if isinstance(n, str)}
    new_names = [n for n in names if n not in seen]
    if not new_names:
        return None, prev
    new_state = {
        "schema": STATE_SCHEMA,
        "seen": list(names),
        "last_note_at": now_iso,
        "updated_at": now_iso,
    }
    return _note_for(new_names), new_state


def pending_since(entries: list[tuple[str, float]], cutoff_ts: float) -> int:
    """The day-side count: inbox files whose mtime is after `cutoff_ts` (the
    being's own last Memory visit — never-visited callers pass 0.0, so every
    existing file counts, the honest unvisited-Mailbox behavior). Pure over
    scan_inbox's output; the map card must never break on a bad entry."""
    n = 0
    for _name, mtime in entries:
        try:
            if float(mtime) > cutoff_ts:
                n += 1
        except (TypeError, ValueError):
            continue
    return n
