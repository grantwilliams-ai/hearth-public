#!/usr/bin/env python3
"""Probe — BUG-49: the atomic text writers fsync BEFORE the rename.

run_session.atomic_write_text and export_chat_history's archive writer did
tempfile + os.replace with no flush()+fsync(), so a crash between the write and
the rename could publish a zero-length / partial file as the "atomic" result.
Both now flush + fsync the fd before os.replace.

  - atomic_write_text: behavioural — os.fsync is invoked on the temp fd, and the
    file lands with the exact content.
  - export_chat_history: the archive-write region flushes + fsyncs before
    os.replace (a source contract — the full export needs a live Letta agent).

B3 extends this with the transporter router's own writers, which BUG-49/OBS-e
did NOT cover: transporter_router._atomic_write (text) and its new
_atomic_write_bytes (raw-upload) sibling now fsync before the rename, mirroring
backend_af._atomic_write_text.

Run:  .venv/bin/python probes/probe_atomic_write_fsync_units.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "transporter"))
sys.path.insert(0, str(REPO))

import run_session  # noqa: E402
import transporter_router  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


def main() -> int:
    # (1) atomic_write_text fsyncs the temp fd, and the content lands intact.
    real_fsync = os.fsync
    fsync_calls: list[int] = []

    def _rec_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "sub" / "note.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(os, "fsync", _rec_fsync):
            run_session.atomic_write_text(p, "hello durable\n")
        check("BUG-49 atomic_write_text invokes os.fsync before the rename",
              len(fsync_calls) >= 1, f"fsync_calls={len(fsync_calls)}")
        check("BUG-49 atomic_write_text lands the exact content",
              p.read_text(encoding="utf-8") == "hello durable\n",
              f"content={p.read_text(encoding='utf-8')!r}")

    # (2) export_chat_history's archive writer fsyncs before os.replace (source
    #     contract — the whole export needs a live Letta agent + client).
    src = (REPO / "scripts" / "export_chat_history.py").read_text(encoding="utf-8")
    marker = "[3] atomic write"
    region = src[src.index(marker): src.index(marker) + 700]
    has_fsync = "os.fsync(" in region
    ordered = has_fsync and "os.replace(" in region and \
        region.index("os.fsync(") < region.index("os.replace(")
    check("BUG-49 export_chat_history flushes+fsyncs before os.replace",
          ordered, f"has_fsync={has_fsync}")

    # (3) B3 — transporter_router's own atomic writers fsync before the rename.
    def _missing(*_a, **_k):
        raise AttributeError("transporter_router._atomic_write_bytes is not defined")

    cases = [
        ("_atomic_write (text)",
         lambda p: transporter_router._atomic_write(p, "durable text\n"),
         "durable text\n", lambda p: p.read_text(encoding="utf-8")),
        ("_atomic_write_bytes",
         lambda p: getattr(transporter_router, "_atomic_write_bytes", _missing)(
             p, b"durable bytes"),
         b"durable bytes", lambda p: p.read_bytes()),
    ]
    for label, writer, payload, reader in cases:
        calls: list[int] = []

        def _rec(fd, _c=calls):
            _c.append(fd)
            return real_fsync(fd)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sub" / "intermediate.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            try:
                with mock.patch.object(os, "fsync", _rec):
                    writer(p)
                landed = reader(p) == payload
                residue = sorted(x.name for x in p.parent.glob("*") if x != p)
                check(f"B3 transporter_router.{label} fsyncs before the rename",
                      len(calls) >= 1, f"fsync_calls={len(calls)}")
                check(f"B3 transporter_router.{label} lands the exact content",
                      landed, "content mismatch")
                check(f"B3 transporter_router.{label} leaves no temp residue",
                      residue == [], f"residue={residue}")
            except Exception as e:  # noqa: BLE001 — a missing writer is a RED result
                check(f"B3 transporter_router.{label} fsyncs before the rename",
                      False, f"raised {type(e).__name__}: {e}")

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
