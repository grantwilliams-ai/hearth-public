#!/usr/bin/env python3
"""Active-turn registry (PLAN_03 Stage A) — metadata only, stdlib only.

Records which NAMED beings have a turn in flight on the converse path and for
how long, so the house can say "mid-turn for Ns" instead of looking dark.
Names + holder labels + seconds ONLY — never agent IDs, never message text
(AGENTS §2.1). This is a legibility instrument, NOT a control surface:
nothing here touches the per-agent asyncio lock or the cross-process turn
lease (§2.5 / HEARTH_STATE §18 — the converse turn-owner task's finally owns
every release [FIXW1]; a future editor must NOT bolt an interrupt onto
this module without the PLAN_03 Stage-B probes passing on pinned 0.16.8).

In-process view only: it sees turns on THIS server process (Lounge/Telegram/
Hearthline converse + the in-process façade). Orchestra day turns run in a
separate process and are already legible through the Orchestra's own surfaces.
"""

from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_active: dict = {}   # name -> {"started_at": time.monotonic(), "holder": str}


def begin(name: str, holder: str) -> None:
    """Record a turn start for a being NAME. Blank/None name is a no-op
    (unnamed/orphan agents are not registered). Last-writer-wins on a
    duplicate — it cannot happen behind the per-agent lock, and would be
    harmless if it somehow did."""
    if not name:
        return
    with _lock:
        _active[name] = {"started_at": time.monotonic(),
                         "holder": str(holder)}


def end(name: str) -> None:
    """Remove a turn record. Idempotent; blank/unknown name tolerated."""
    if not name:
        return
    with _lock:
        _active.pop(name, None)


def snapshot() -> dict:
    """{name: {"holder": str, "running_seconds": float}} — a fresh copy,
    safe to serialize straight into /api/health. Empty when idle."""
    now = time.monotonic()
    with _lock:
        return {
            name: {
                "holder": rec["holder"],
                "running_seconds": round(now - rec["started_at"], 1),
            }
            for name, rec in _active.items()
        }
