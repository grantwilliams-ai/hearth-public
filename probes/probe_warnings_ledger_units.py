#!/usr/bin/env python3
"""Probe — warnings-ledger units (INN-01 item 3, Wave V).

Hermetic: exercises warnings_ledger.py in-process against a TMP dir (via
$HEARTH_WARNINGS_DIR) — no live vault, no /mnt/vault write. The module is
stdlib-only (name -> count + last message), fail-open by contract.

Run:
    python probes/probe_warnings_ledger_units.py

Cases:
  W00 empty/missing dir -> snapshot() == []
  W01 note() creates a counter: count 1 + name + last_message + last_at (ISO)
  W02 repeated note() increments the SAME kind's count (last-writer stamps message)
  W03 distinct kinds -> distinct counters, snapshot sorted by name
  W04 message truncated to the module bound (§2.1 defensive)
  W05 unsafe name (path traversal) is slugified — nothing escapes the ledger dir
  W06 corrupt counter file -> snapshot skips it; note() on that kind starts fresh
  W07 fail-open: an unwritable dir (path is a FILE) makes note() a silent no-op,
      never a raise; snapshot() on that same bad dir returns []
  W08 env override is honored — writes land in the tmp dir, not the default
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))

import warnings_ledger as wl  # noqa: E402  (sys.path adjusted above)

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}" + (f"  — {detail}" if detail else ""))


def _use(dirpath: Path) -> None:
    os.environ["HEARTH_WARNINGS_DIR"] = str(dirpath)


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="hearth-warnings-test-"))
    orig_env = os.environ.get("HEARTH_WARNINGS_DIR")
    try:
        # ── W00 — missing dir reads as empty, never raises ───────────────────
        _use(root / "does-not-exist-yet")
        check("W00 snapshot() on a missing dir is [] (no raise)", wl.snapshot() == [])

        # ── W01 — first note creates a well-formed counter ───────────────────
        d1 = root / "w01"
        _use(d1)
        wl.note("mailbox_count_unreadable", "room-state unreadable")
        snap = wl.snapshot()
        one = snap[0] if snap else {}
        check("W01 one counter after one note", len(snap) == 1, f"snap={snap}")
        check("W01 name is the kind slug", one.get("name") == "mailbox_count_unreadable")
        check("W01 count is 1", one.get("count") == 1)
        check("W01 last_message recorded", one.get("last_message") == "room-state unreadable")
        check("W01 last_at is an ISO-ish timestamp",
              isinstance(one.get("last_at"), str) and "T" in (one.get("last_at") or ""),
              str(one.get("last_at")))

        # ── W02 — repeated notes increment the same kind ─────────────────────
        wl.note("mailbox_count_unreadable", "second failure")
        wl.note("mailbox_count_unreadable", "third failure")
        snap = wl.snapshot()
        check("W02 still one counter (same kind)", len(snap) == 1)
        check("W02 count reflects three notes", snap and snap[0].get("count") == 3,
              str(snap))
        check("W02 last_message is the most recent", snap and snap[0].get("last_message") == "third failure")

        # ── W03 — distinct kinds -> distinct counters, sorted by name ────────
        d3 = root / "w03"
        _use(d3)
        wl.note("comfy_request_failed", "boom")
        wl.note("apple_kind", "a")
        wl.note("apple_kind", "a2")
        snap = wl.snapshot()
        names = [r.get("name") for r in snap]
        check("W03 two distinct counters", len(snap) == 2, f"names={names}")
        check("W03 sorted by name", names == sorted(names), f"names={names}")
        counts = {r["name"]: r["count"] for r in snap}
        check("W03 per-kind counts independent",
              counts.get("apple_kind") == 2 and counts.get("comfy_request_failed") == 1,
              str(counts))

        # ── W04 — message truncation (§2.1 defensive) ────────────────────────
        d4 = root / "w04"
        _use(d4)
        wl.note("long_msg", "x" * 5000)
        snap = wl.snapshot()
        check("W04 message truncated to the module bound",
              snap and len(snap[0].get("last_message", "")) == wl._MESSAGE_LIMIT,
              f"len={len(snap[0].get('last_message','')) if snap else 'n/a'}")

        # ── W05 — unsafe name is slugified, nothing escapes the dir ──────────
        d5 = root / "w05"
        _use(d5)
        wl.note("../../etc/passwd", "nope")
        # Every persisted file must live directly under d5 (no traversal).
        files = list(d5.glob("*.json"))
        escaped = (root / "etc").exists() or (Path("/etc") / "passwd.json").exists()
        check("W05 note() did not raise and wrote inside the dir", len(files) == 1, f"files={files}")
        check("W05 nothing escaped via traversal", not escaped)
        snap = wl.snapshot()
        check("W05 slug is safe [a-z0-9._-]",
              snap and all(c.isalnum() or c in "._-" for c in snap[0]["name"]),
              str(snap[0]["name"]) if snap else "n/a")

        # ── W06 — corrupt counter file is skipped; note() recovers ───────────
        d6 = root / "w06"
        d6.mkdir(parents=True, exist_ok=True)
        _use(d6)
        (d6 / "broken.json").write_text("{not json", encoding="utf-8")
        snap = wl.snapshot()
        check("W06 snapshot skips a corrupt file (no raise)", snap == [], f"snap={snap}")
        wl.note("broken", "recovered")   # same kind name as the corrupt file
        snap = wl.snapshot()
        check("W06 note() over a corrupt file starts fresh at 1",
              snap and snap[0].get("count") == 1, str(snap))

        # ── W07 — fail-open when the dir cannot be created (path is a FILE) ───
        blocker = root / "w07-blocker"
        blocker.write_text("i am a file, not a dir", encoding="utf-8")
        _use(blocker)                    # mkdir(parents) under a file path -> error
        try:
            wl.note("should_be_noop", "swallowed")
            noop_ok = True
        except Exception as e:  # noqa: BLE001
            noop_ok = False
            print(f"    (unexpected raise: {e!r})")
        check("W07 note() is a silent no-op on an unwritable dir", noop_ok)
        check("W07 snapshot() on a bad dir returns [] (no raise)", wl.snapshot() == [])

        # ── W08 — env override actually redirects writes ─────────────────────
        d8 = root / "w08-override"
        _use(d8)
        wl.note("scoped", "here")
        check("W08 write landed under the overridden dir", (d8).is_dir() and any(d8.glob("*.json")))
        check("W08 default dir untouched", not (wl._DEFAULT_DIR / "scoped.json").exists())

    finally:
        if orig_env is None:
            os.environ.pop("HEARTH_WARNINGS_DIR", None)
        else:
            os.environ["HEARTH_WARNINGS_DIR"] = orig_env
        shutil.rmtree(root, ignore_errors=True)

    print()
    if _fails:
        print(f"FAIL — {_fails} warnings-ledger check(s) failed")
        return 1
    print("PASS — all warnings-ledger checks green")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
