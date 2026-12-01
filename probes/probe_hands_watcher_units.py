#!/usr/bin/env python3
"""Probe — BUG-38: the Hands watcher tells the being when it sweeps a crashed run.

Hermetic (no live Letta, no network): drive server._hands_watch_being over a
temp Hands/.queue holding one STALE *.processing.json (a claimed run that
crashed before finishing or writing its own completion note). The sweep must
both DROP the stale claim AND leave a metadata-only "did not complete cleanly"
note in the being's Memory/inbox/ (via the existing _write_hands_inbox_note) —
the A-7 "silent sweep" the watcher used to do. A non-stale *.request.json (never
launched) is left in place and gets NO note.

Run:  .venv/bin/python probes/probe_hands_watcher_units.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import server  # noqa: E402 — lazy Letta client; never called on this path
import being_config  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


def _make_stale(path: Path, ttl: float) -> None:
    old = time.time() - (ttl + 120)
    os.utime(path, (old, old))


def main() -> int:
    being = "wave-f-hands"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        queue = root / being / "Hands" / ".queue"
        queue.mkdir(parents=True, exist_ok=True)
        (root / being / "Memory").mkdir(parents=True, exist_ok=True)

        run_id = "20260713T101010Z-abcd1234"
        proc = queue / f"{run_id}.processing.json"
        proc.write_text(json.dumps({
            "requested_at": "2026-07-13T10:00:00+00:00",
            "requested_by": being, "source": "being",
            "label": "tidy the chamber",
            "direction": "SECRETDIRECTIONTEXT"}), encoding="utf-8")
        _make_stale(proc, server.HANDS_PROCESSING_TTL)

        # A non-stale request that was never launched: left alone, NO note.
        fresh_req = queue / "20260713T101500Z-eeee5555.request.json"
        fresh_req.write_text(json.dumps(
            {"requested_at": "now", "label": "later", "direction": "y"}),
            encoding="utf-8")

        inbox = root / being / "Memory" / "inbox"
        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
                mock.patch.object(server.oc, "lease_busy", lambda b: True):
            # lease_busy True -> the watcher returns after the sweep, before it
            # would claim/launch the fresh request (no live launch in a unit).
            asyncio.run(server._hands_watch_being(being, queue))

        note = inbox / f"hands_{run_id}.md"
        note_txt = note.read_text(encoding="utf-8") if note.exists() else ""
        note_for_req = inbox / "hands_20260713T101500Z-eeee5555.md"

        check("BUG-38 the stale processing claim is swept (unlinked)",
              not proc.exists(), f"still present={proc.exists()}")
        check("BUG-38 the being gets an inbox note for the swept run",
              note.exists() and "did not complete cleanly" in note_txt
              and "tidy the chamber" in note_txt,
              f"exists={note.exists()} txt={note_txt[:80]!r}")
        check("BUG-38 the note is metadata only (no direction text / return code)",
              "SECRETDIRECTIONTEXT" not in note_txt
              and "return_code" not in note_txt,
              "note must carry no direction text or rc number")
        check("BUG-38 a non-stale request is left in place with no note",
              fresh_req.exists() and not note_for_req.exists(),
              f"req={fresh_req.exists()} note={note_for_req.exists()}")

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
