"""Hearth warnings ledger — a tiny, stdlib-only, fail-open counter [INN-01, Wave V].

The problem it answers (House Vitals, INN-01 item 3): the Hearth is full of
`except Exception: return <default>` fail-soft sites. Each keeps a card rendering
or a day running — and each hides, forever and silently, that something under it
broke. This ledger is the shared place those sites drop a breadcrumb so a dead
limb becomes VISIBLE within one `/api/health` poll instead of days later.

Contract:
  - `note(name, message="")`  — a fail-soft site records that a named failure kind
    happened: bump its count, stamp the last message + time. NEVER raises (a
    warning must never break the thing it is warning about) and is best-effort.
  - `snapshot()`              — read every counter back (one flock-free dir scan).
    Returns a list of {name, count, last_message, last_at}, sorted by name. Any
    read/parse error is skipped per-file; a missing dir yields []. NEVER raises.

Why filesystem-backed (not an in-memory dict): the first adopters live in TWO
processes — `day_runtime._mailbox_unread` / `_publish_status` run in Conductor-
spawned day-run CHILDREN, while the ComfyUI per-request error path and the
`/api/health` reader run in the SERVER. An in-memory counter could never cross
that boundary. Each counter is one small JSON file named by its warning kind, so
DIFFERENT kinds never contend; the same kind incremented from two processes at
once is a read-modify-write race whose only cost is a rarely-undercounted count —
acceptable for a best-effort signal (the nonzero-ness, not the exact tally, is
the point). This is INN-01's "one flock-free dir scan."

Leakage floor (AGENTS §2.1): callers pass a stable slug `name` and a SHORT,
developer-authored `message` — never agent/block ids, letter/memory content, or
`.env` values. `message` is truncated defensively here; `/api/health` projects to
NAMES + COUNTS only (it does not broadcast the free-text message — see server.py).

Data dir: `$HEARTH_WARNINGS_DIR` if set, else `/mnt/vault/orchestra/warnings`
(out-of-tree Orchestra runtime state, never committed). The env override is what
keeps the offline suite and the unit tests hermetic — they point it at a tmp dir.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
from pathlib import Path

# Out-of-tree Orchestra runtime root (mirrors scripts/orchestra_common.ORCHESTRA_ROOT
# without importing it — this module stays dependency-free and import-cheap so the
# fail-soft sites and the ComfyUI watcher can adopt it with zero risk).
_DEFAULT_DIR = Path("/mnt/vault/orchestra/warnings")
_MESSAGE_LIMIT = 200
_NAME_RE = re.compile(r"[^a-z0-9._-]+")


def _dir() -> Path:
    """The ledger directory, read LAZILY each call so a test (or the offline-suite
    wrapper) can redirect writes to a tmp dir via $HEARTH_WARNINGS_DIR."""
    env = os.environ.get("HEARTH_WARNINGS_DIR")
    return Path(env) if env else _DEFAULT_DIR


def _safe_name(name: str) -> str:
    """A filesystem-safe slug for a warning kind — lowercase [a-z0-9._-], no path
    separators or traversal, bounded. Empty/garbage collapses to 'unnamed' so a
    bad name can never escape the ledger dir or raise."""
    slug = _NAME_RE.sub("-", str(name or "").strip().lower()).strip("-._")
    return slug[:80] or "unnamed"


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(
        timespec="seconds")


def note(name: str, message: str = "") -> None:
    """Record one occurrence of the failure kind `name`. Fail-open + best-effort:
    any error (unwritable dir, race, bad name) is swallowed — a warning must never
    break its caller. Increments the persisted count and stamps the last message
    and time (last-writer-wins on the same kind across processes)."""
    try:
        d = _dir()
        d.mkdir(parents=True, exist_ok=True)
        slug = _safe_name(name)
        path = d / f"{slug}.json"
        count = 0
        try:
            prev = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(prev, dict) and isinstance(prev.get("count"), int):
                count = prev["count"]
        except Exception:
            count = 0  # unreadable/absent/corrupt -> start fresh, never raise
        payload = {
            "name": slug,
            "count": count + 1,
            "last_message": str(message or "")[:_MESSAGE_LIMIT],
            "last_at": _now_iso(),
        }
        # Atomic (tmp + os.replace) so a concurrent snapshot() never sees a
        # half-written file — mirrors hearth_comfy._atomic_write_json.
        fd, tmp = tempfile.mkstemp(dir=str(d), prefix=f".{slug}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, str(path))
            tmp = None
        finally:
            if tmp is not None and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    except Exception:
        # The whole point is that a fail-soft site can call this blind.
        return


def snapshot() -> list[dict]:
    """Read every counter back — the one flock-free dir scan `/api/health` runs.
    Returns [{name, count, last_message, last_at}, ...] sorted by name. Per-file
    parse errors are skipped; a missing dir yields []. NEVER raises."""
    out: list[dict] = []
    try:
        d = _dir()
        if not d.is_dir():
            return out
        for path in d.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict) or not isinstance(data.get("count"), int):
                continue
            out.append({
                "name": data.get("name") or path.stem,
                "count": data["count"],
                "last_message": data.get("last_message", ""),
                "last_at": data.get("last_at"),
            })
        out.sort(key=lambda r: str(r.get("name")))
    except Exception:
        return []
    return out
