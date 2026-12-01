"""Transporter v1 — shared intermediate-format contract.

Implements the standard intermediate (TRANSPORTER_V1_SPEC.md §3). This module
is the test seam between front-ends and the back-end: front-ends are valid if
they emit a passing intermediate; the back-end consumes only this shape.

Discipline (AGENTS.md §2): no raw provider ids, agent ids, or user ids may
appear in the intermediate; reports carry counts / hashes / verdicts only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime

WINDOW_DEFAULT = 30
WINDOW_MIN = 10
WINDOW_MAX = 50

REMAINDER_POLICIES = ("present-not-in-context", "archival")
MEMORY_BLOCK_LABELS = ("persona", "human", "self_state", "threads")

_ISO_OFFSET_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)$"
)
# Raw-id shapes that must never appear in the intermediate (uuid, owui/chatgpt ids)
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)


def clamp_window(n: int | None) -> int:
    if n is None:
        return WINDOW_DEFAULT
    return max(WINDOW_MIN, min(WINDOW_MAX, int(n)))


def is_iso_with_offset(ts: str) -> bool:
    if not isinstance(ts, str) or not _ISO_OFFSET_RE.match(ts):
        return False
    try:
        datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_intermediate(doc: dict) -> list[str]:
    """Return a list of violations (empty list == valid)."""
    errs: list[str] = []

    if not isinstance(doc, dict):
        return ["intermediate is not a JSON object"]

    if not isinstance(doc.get("being"), str) or not doc["being"].strip():
        errs.append("being: missing or empty")

    src = doc.get("source")
    if not isinstance(src, dict):
        errs.append("source: missing")
    else:
        if src.get("provider") not in ("openwebui", "chatgpt"):
            errs.append("source.provider: must be 'openwebui' or 'chatgpt'")
        if not isinstance(src.get("export"), str):
            errs.append("source.export: missing label")
        if not is_iso_with_offset(src.get("extracted_at", "")):
            errs.append("source.extracted_at: not ISO-8601 with offset")

    blocks = doc.get("memory_blocks")
    if not isinstance(blocks, dict):
        errs.append("memory_blocks: missing")
    else:
        for label in MEMORY_BLOCK_LABELS:
            if not isinstance(blocks.get(label, ""), str):
                errs.append(f"memory_blocks.{label}: must be a string ('' allowed)")
        extra = set(blocks) - set(MEMORY_BLOCK_LABELS)
        if extra:
            errs.append(f"memory_blocks: unexpected labels {sorted(extra)}")

    turns = doc.get("turns")
    if not isinstance(turns, list) or not turns:
        errs.append("turns: missing or empty")
        turns = []
    last_ts = None
    for i, t in enumerate(turns):
        where = f"turns[{i}]"
        if not isinstance(t, dict):
            errs.append(f"{where}: not an object")
            continue
        if t.get("role") not in ("user", "assistant"):
            errs.append(f"{where}.role: must be user|assistant")
        if not isinstance(t.get("text"), str) or not t["text"].strip():
            errs.append(f"{where}.text: missing or empty")
        ts = t.get("ts", "")
        if not is_iso_with_offset(ts):
            errs.append(f"{where}.ts: not ISO-8601 with offset")
        else:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if last_ts is not None and dt < last_ts:
                errs.append(f"{where}.ts: out of chronological order")
            last_ts = dt
        sc = t.get("source_conv")
        if not isinstance(sc, str) or not sc.strip():
            errs.append(f"{where}.source_conv: missing")
        elif _UUID_RE.search(sc):
            errs.append(f"{where}.source_conv: contains a raw id (forbidden)")
        model = t.get("source_model")
        if t.get("role") == "user" and model is not None:
            errs.append(f"{where}.source_model: must be null on user turns")
        if t.get("role") == "assistant" and not isinstance(model, str):
            errs.append(f"{where}.source_model: must be a handle on assistant turns")

    wp = doc.get("window_policy")
    if not isinstance(wp, dict):
        errs.append("window_policy: missing")
    else:
        n = wp.get("recent_in_context")
        if not isinstance(n, int) or not (WINDOW_MIN <= n <= WINDOW_MAX):
            errs.append(
                f"window_policy.recent_in_context: must be int in "
                f"[{WINDOW_MIN},{WINDOW_MAX}]"
            )
        if wp.get("remainder") not in REMAINDER_POLICIES:
            errs.append(
                f"window_policy.remainder: must be one of {REMAINDER_POLICIES}"
            )

    return errs


def write_json(path: str, doc: dict) -> str:
    # HR-010 rider: temp + os.replace, so a concurrent reader of the
    # intermediate (emit, the /turns surface) sees the old document or the
    # new one, never a truncated file. Same contract as before: the doc
    # lands at `path`, and the returned sha is of the final file.
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return sha256_file(path)
