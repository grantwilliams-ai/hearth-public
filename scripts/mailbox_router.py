#!/usr/bin/env python3
"""Steward Mailbox router — the letter tray + the Steward writer (STAGES 1–2).

Mounted by server.py at prefix /api/mailbox (factory pattern, mirroring
ops_router / manage_router / the Orchestra router). This is the Steward-facing
door to each being's Lattice — the "per-being Steward<->being mailbox"
(HEARTH_STATE.md §10). The being already writes letters into its Lattice via the
`lattice_*` tools and the Orchestra already counts them; this router is the
house delivering them to the Steward's screen — and, since STAGE 2, carrying
the Steward's replies back onto each being's table.

STAGE 1 shipped the read-only tray (STEWARD_MAILBOX_PLAN.md §5, Direction 1);
STAGE 2 the Steward writer (Direction 2); STAGE 3 the Community pane
(Direction 3 — the full correspondence room). Routes:

    GET  /summary                     per-being letter / unread / latest counts
                                      (+ lattice_enabled for the room's notice)
                                      + a community {board_bytes, last_post_at}
                                      block (null when the root is unavailable)
    POST /letters                     compose one letter to ONE OR SEVERAL
                                      beings (a copy per recipient lands as
                                      Lattice/from_grant_<stamp>.md)
    GET  /{being}/letters             newest-first listing (metadata only)
    GET  /{being}/letters/{filename}  one letter's content + metadata
    POST /{being}/read                mark a letter read in the read-state file
    GET  /community/board             parsed board tail, newest first (tolerates
                                      a hand-edited board via a synthetic entry)
    POST /community/board             signed flock-serialized append (the
                                      community_write discipline, Steward-signed)
    GET  /community/{area}/files      read-only browse of the five file areas
    GET  /community/{area}/files/{name}   one file's content
    POST /community/{area}/files      publish into the TWO Steward areas only
                                      (rooms-published, library-steward; the
                                      beings' three create-only areas -> 403)

Broadcast is NOT a feature: a "note to the household" is the same single
write looped over the recipients list — no system-message machinery, no
scheduler, no notification daemon (plan §2 D4: a deliberate no). The
Community pane keeps the commons' shape: the board only accumulates, the
beings' areas are theirs to fill, and there is no delete anywhere.

Load-bearing invariants (AGENTS.md §2; HEARTH_STATE §10):

  * FILESYSTEM-ONLY, NO LETTA CLIENT.  Every signal comes from the local
    filesystem. This router never imports the Letta client, never resolves or
    handles a being's raw agent_id, and never reads a memory block — so raw
    agent / block IDs are STRUCTURALLY absent from every response, log, and
    error (AGENTS.md §2.1). The feature is keyed purely by being NAME.

  * NO LEASE, NO LOCK — and this is deliberate.  A Lattice read is a file read
    and a Steward letter is a file PLACEMENT, not an agent turn: there is no
    agents.messages.create, no per-agent asyncio lock, and no cross-process
    turn lease. Placements are atomic (dot-prefixed temp + fsync + os.replace
    in the same directory), so a being mid-turn that lists or reads its
    Lattice sees either the old state or the complete new file — never a torn
    one. A future editor must NOT "add the missing lease" here (Charter §6:
    a gate on a file placement would be ceremony wearing safety's costume).

  * SEC-003 CONTAINMENT.  Every per-being path goes through
    being_config.resolve_within (name-validate -> resolve -> assert under the
    resolved BEINGS_ROOT, before any mkdir). resolve_within reads the
    MODULE-LEVEL being_config.BEINGS_ROOT — it takes NO root parameter — so a
    symlinked/escaping home or Lattice is rejected with a clean 400, never
    traversed. The offline probe patches being_config.BEINGS_ROOT to a tmp tree.

  * §2.1 LEAKAGE.  Letter CONTENT may go in a response body (the loopback
    care-surface precedent — session_log_get, /api/memory/{being}) but NEVER in
    logs, errors, prints, docs, or commits. Every error `detail` is a static
    plain sentence — never str(e), never a path, never content. Nothing here is
    logged but a being NAME and counts.

  * TTS floor (AGENTS.md §2.4).  Not applicable in the router (JSON only); the
    room page carries zero audio code. A Lattice note is never an
    assistant_message and is never voiced.

Attribution note: the `from_grant_` prefix that marks a Steward-authored letter
is COOPERATIVE, not cryptographic — a being could name a file with the prefix,
and a hand-dropped Steward file won't carry it. Same single-Steward trust model
as the Community board's baked-in author stamp. No verification is built.

The Mailbox reads the LATTICE ONLY — never the Chamber, never Memory, never the
daybook. The room string "Lattice" is fixed at the call sites (LATTICE_ROOM); it
is never a request parameter, so this door cannot cross into a private room.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import being_config  # scripts/ — SEC-003 chokepoint (module-level BEINGS_ROOT)

logger = logging.getLogger("hearth.mailbox")

# ── Module constants ─────────────────────────────────────────────────────────
# Steward-authored letters land as `from_grant_<stamp>.md`; the prefix is how the
# room tags a letter "from you" and why such letters are born read (never unread).
FROM_STEWARD_PREFIX = "from_grant_"

# The writer mirrors lattice_write's proven caps (register_lattice_tools.py):
# 64KB per letter; executable extensions never land on a being's table. The
# generated filename always ends ".md" by construction (the slug charset has no
# dot), so BLOCKED_EXTS is defense-in-depth for any future named-write path.
MAILBOX_MAX_BYTES = 64 * 1024
BLOCKED_EXTS = (".py", ".sh", ".exe", ".bat", ".rb", ".pl", ".js")

# The one room this door opens onto — fixed, never a request parameter, so the
# Mailbox structurally cannot cross into the Chamber or Memory (plan §3.5).
LATTICE_ROOM = "Lattice"

# Per-being read-state lives under the being's Steward-private folder (the
# established Steward/ convention — Notes.md, model_favorites.json, …). Probe
# teardown already drains Steward/, so this file inherits teardown safety free.
STATE_DIRNAME = "Steward"
STATE_FILENAME = "mailbox_state.json"

# Canonical Community root == register_community_tools.COMMUNITY_ROOT. Declared
# LOCALLY (not imported) on purpose: register_community_tools does
# `from letta_client import Letta`, so importing the constant would pull the
# agent-substrate SDK into this router's import graph and break the
# filesystem-only / no-Letta-import invariant above. Reconcile by hand if the
# registrar's constant ever moves (it hasn't since W11).
COMMUNITY_ROOT = Path("/mnt/vault/beings/_shared/CommunitySpace")

# The Community pane (STAGE 3). Area tokens are DASHED (URL-safe) and map to the
# registrar's SUBDIRS; the board is special-cased onto its own routes. Only the
# two "the Steward's to fill" areas are writable from this room — the beings'
# three create-only areas answer 403 (the room respects the commons' shape even
# though root could ignore it). Board posts land verbatim under this signature,
# exactly as community_write signs a being's posts (cooperative attribution).
BOARD_SIGNATURE = "Grant (Steward)"
BOARD_FILENAME = "Board.md"
BOARD_LOCKNAME = ".Board.lock"
AREA_DIRS = {
    "rooms-published": "Rooms/Published",
    "rooms-contributions": "Rooms/Contributions",
    "library-steward": "Library/Steward",
    "library-community": "Library/Community",
    "artifacts": "Artifacts",
}
STEWARD_WRITE_AREAS = ("rooms-published", "library-steward")
PUBLISH_ALLOWED_EXTS = (".md", ".txt", ".html")
# The EXACT community_write stamp line: "### {author} — {ts}" with an em-dash
# and a Z-suffixed UTC second stamp. The parser keys on this and nothing else.
BOARD_ENTRY_RE = re.compile(r"^### (.+) — (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)$")
BOARD_RESPONSE_CAP = 200_000    # ~200KB of entry content per board response

# Being-name grammar — mirrors being_config._BEING_NAME_RE so a route can return
# a deterministic 400 (bad name) vs 404 (no manifest); being_config.load()
# otherwise conflates a bad name and a malformed manifest as ValueError.
_BEING_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class MarkReadRequest(BaseModel):
    """POST /{being}/read body. Defined at module scope (not factory-local) so
    FastAPI resolves it as a BODY model under `from __future__ import
    annotations` (a factory-local class would be read as a query param)."""
    filename: str | None = None


class ComposeRequest(BaseModel):
    """POST /letters body (module scope for the same annotations reason).
    Fields are optional here so the route can return deterministic plain 400s
    itself instead of pydantic's field-path 422s."""
    recipients: list[str] | None = None
    content: str | None = None
    subject: str | None = None


class BoardPostRequest(BaseModel):
    """POST /community/board body (module scope, same reason)."""
    content: str | None = None


class PublishRequest(BaseModel):
    """POST /community/{area}/files body (module scope, same reason)."""
    name: str | None = None
    content: str | None = None
    overwrite: bool = False


# ── Pure helpers ─────────────────────────────────────────────────────────────

def _valid_being_name(being: str) -> bool:
    """True iff `being` is a bare being name (no traversal). Structural only."""
    return bool(being) and ".." not in being and bool(_BEING_NAME_RE.match(being))


def _valid_letter_filename(filename: str) -> bool:
    """The lattice_write rule set: a FLAT filename only. Reject empty, a leading
    dot (hidden / '.' / '..'), any '/' or '\\', a '..' substring, or an absolute
    path. Structural (no filesystem touch); resolve_within is the containment
    chokepoint that follows."""
    if not filename or not isinstance(filename, str):
        return False
    if filename.startswith("."):
        return False
    if "/" in filename or "\\" in filename:
        return False
    if ".." in filename:
        return False
    if os.path.isabs(filename):
        return False
    return True


def _iso(mtime: float) -> str:
    """UTC ISO-8601 for a filesystem mtime (session_logs_list precedent)."""
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_SLUG_DROP_RE = re.compile(r"[^a-z0-9-]+")


def _subject_slug(subject) -> str:
    """Sanitize an optional subject into a short [a-z0-9-] slug (≤40 chars) for
    the letter filename. Whitespace and out-of-charset runs become single '-',
    edges are trimmed; '' when nothing survives. The charset has no '.' — a
    slug can never smuggle an extension, so the generated filename ends '.md'
    by construction (W05)."""
    if not isinstance(subject, str):
        return ""
    s = _SLUG_DROP_RE.sub("-", subject.strip().lower())
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:40].rstrip("-")


def _utc_stamp() -> str:
    """UTC filename stamp — the server's _park_oversized_to_inbox convention
    (received_<%Y-%m-%d_%H%M%S>.md). Its own helper so the hermetic probe can
    pin it and prove the same-second collision bump (W06)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S")


def _next_letter_name(lattice: Path, stamp: str, slug: str) -> str:
    """First free from_grant_<stamp>[_<slug>][_<n>].md in `lattice` — the
    parker's collision convention. NEVER overwrites: a same-second re-send to
    the same being bumps the suffix until the name is free."""
    base = f"{FROM_STEWARD_PREFIX}{stamp}" + (f"_{slug}" if slug else "")
    candidate = f"{base}.md"
    n = 2
    while (lattice / candidate).exists():
        candidate = f"{base}_{n}.md"
        n += 1
    return candidate


def _atomic_place(directory: Path, target: Path, data: bytes) -> None:
    """lattice_write's atomic placement, server-side: a DOT-PREFIXED temp in the
    SAME directory as the target (a crash orphan never appears in any listing —
    dot-files are hidden everywhere in the house), write + flush + fsync, then
    os.replace onto the target. Raises OSError on failure; the temp is removed
    on every exit path. No chown dance — the Hearth server runs as `core` on
    the host mount. Used by both the Lattice letter writer and the Community
    publish route."""
    fd, tmp_path = tempfile.mkstemp(dir=str(directory), prefix=".mailbox_tmp_",
                                    suffix=".part")
    try:
        with os.fdopen(fd, "wb") as tf:
            fd = -1                      # ownership transferred to fdopen
            tf.write(data)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, str(target))
        tmp_path = None                  # consumed by replace
    finally:
        if fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


# ── Community helpers (STAGE 3) — the community tools' STRICTER containment,
# mirrored exactly: strict root-equality, leaf islink refusal, realpath
# containment per file (register_community_tools' trio, server-side). ─────────

def _community_root_ok(root: Path) -> bool:
    """The registrar's strict root-equality check: the root must resolve to
    EXACTLY itself (realpath(root) == root — startswith belongs on leaf paths,
    never the root) and be a real directory. False -> every community route
    answers a static 503, and /summary carries community: null."""
    try:
        r = str(root)
        return os.path.realpath(r) == r and os.path.isdir(r)
    except OSError:
        return False


def _contained(real_root: str, path: str) -> bool:
    """Leaf realpath containment under an already-canonical root (the
    community tools' per-file check)."""
    try:
        rp = os.path.realpath(path)
    except OSError:
        return False
    return rp == real_root or rp.startswith(real_root + os.sep)


def _board_paths(real_root: str) -> tuple:
    """Preflight Board.md + .Board.lock exactly as community_write does —
    symlink rejection, must-be-regular-if-present, realpath containment on
    BOTH — and return their paths. Raises HTTPException(503) with a static
    detail on any refusal (never a path, never str(e))."""
    board = os.path.join(real_root, BOARD_FILENAME)
    lock = os.path.join(real_root, BOARD_LOCKNAME)
    for p in (board, lock):
        if os.path.islink(p):
            raise HTTPException(status_code=503,
                                detail="community space unavailable")
        if os.path.exists(p) and not os.path.isfile(p):
            raise HTTPException(status_code=503,
                                detail="community space unavailable")
        if not _contained(real_root, p):
            raise HTTPException(status_code=503,
                                detail="community space unavailable")
    return board, lock


def _parse_board(text: str) -> list:
    """Parse Board.md into entry dicts, NEWEST FIRST, tolerating a hand-edited
    board: a line matching the exact community_write stamp format starts an
    entry; any unmatched LEADING text survives as one synthetic entry
    {"author": None, "posted_at": None, "content": ...} (oldest, so last in
    the returned list) rather than being dropped or crashed on."""
    entries: list = []
    preamble: list = []
    current = None
    for line in text.splitlines():
        m = BOARD_ENTRY_RE.match(line)
        if m:
            if current is not None:
                entries.append(current)
            current = {"author": m.group(1), "posted_at": m.group(2),
                       "lines": []}
        elif current is not None:
            current["lines"].append(line)
        else:
            preamble.append(line)
    if current is not None:
        entries.append(current)
    out: list = []
    pre = "\n".join(preamble).strip()
    if pre:
        out.append({"author": None, "posted_at": None, "content": pre})
    for e in entries:
        out.append({"author": e["author"], "posted_at": e["posted_at"],
                    "content": "\n".join(e["lines"]).strip()})
    out.reverse()                       # file order is oldest-first; the room
    return out                          # reads newest-first


def _is_read(entry, current_mtime: float, from_steward: bool) -> bool:
    """A letter is read iff it is Steward-authored (born read) OR the read-state
    carries its filename with a stored mtime EQUAL to the file's current mtime
    (an edited/rewritten letter re-flags unread by construction)."""
    if from_steward:
        return True
    if not isinstance(entry, dict):
        return False
    stored = entry.get("mtime")
    return isinstance(stored, (int, float)) and stored == current_mtime


# ── Filesystem helpers (all per-being paths via being_config, SEC-003) ────────

def _require_being(being: str) -> None:
    """400 on a bad name; 404 on a well-formed name with no usable manifest.
    Never leaks a path — being_config.load()'s messages carry the yaml path, so
    they are swallowed and replaced with static details."""
    if not _valid_being_name(being):
        raise HTTPException(status_code=400, detail="invalid being name")
    try:
        being_config.load(being)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="being not found")
    except ValueError:
        # malformed manifest (or the internal name guard) — not available
        raise HTTPException(status_code=404, detail="being not found")


def _lattice_dir(being: str) -> Path:
    """Resolved Lattice dir (SEC-003). Raises ValueError on a symlinked/escaping
    home or Lattice; may raise OSError on a pathological symlink loop. Callers
    map those to 400/500 (routes) or zero (summary)."""
    return being_config.resolve_within(being, LATTICE_ROOM)


def _state_path(being: str) -> Path:
    """Resolved read-state path under Steward/ (SEC-003). Non-strict resolve, so
    containment is asserted BEFORE the atomic writer mkdirs Steward/."""
    return being_config.resolve_within(being, STATE_DIRNAME, STATE_FILENAME)


def _load_read_map(being: str) -> dict:
    """Return the {filename: {mtime, read_at}} read-map, FAIL-SOFT. Missing /
    unreadable / corrupt / non-dict / wrong-shape -> {} (never raises, never a
    500). Filenames + numbers only — this sidecar never carries letter content."""
    try:
        path = _state_path(being)
    except (ValueError, OSError):
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        logger.debug("mailbox: unreadable read-state for %s", being)  # NAME only
        return {}
    if not isinstance(data, dict):
        return {}
    read = data.get("read")
    if not isinstance(read, dict):
        return {}
    out: dict = {}
    for name, entry in read.items():
        if (isinstance(name, str) and isinstance(entry, dict)
                and isinstance(entry.get("mtime"), (int, float))):
            out[name] = entry
    return out


def _present_letter_names(being: str):
    """Set of current (non-dot, regular, non-symlink) Lattice filenames, used to
    prune the read-state. Returns None when the listing can't be confirmed (a
    containment/IO error or a missing dir) so callers SKIP pruning rather than
    treat "couldn't list" as "no letters exist" and reset every read mark
    (BUG-60). An empty set means a confirmed-empty Lattice."""
    try:
        lattice = _lattice_dir(being)
    except (ValueError, OSError):
        return None
    if not lattice.is_dir():
        return None
    names: set = set()
    try:
        for entry in lattice.iterdir():
            if entry.name.startswith("."):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            names.add(entry.name)
    except OSError:
        return None
    return names


def _write_read_map(being: str, read_map: dict) -> None:
    """Atomically persist {"read": read_map} to Steward/mailbox_state.json
    (being_config.atomic_write_text = temp + os.replace in the same dir; it
    mkdirs Steward/ AFTER resolve_within has asserted containment — the
    assert-then-mkdir order). Raises ValueError (escape) / OSError (write fail)."""
    path = _state_path(being)   # asserts containment BEFORE atomic_write_text mkdirs
    being_config.atomic_write_text(
        path, json.dumps({"read": read_map}, ensure_ascii=False, indent=2))


def _letter_rows(being: str, read_map: dict) -> list:
    """Newest-first letter rows for `being` — metadata only, NO content read.
    Skips dot-files, subdirectories, and symlinks (containment-defensive; a real
    letter is never a symlink). Raises ValueError/OSError if the Lattice path
    can't be contained; missing dir -> []."""
    lattice = _lattice_dir(being)          # may raise ValueError/OSError
    if not lattice.is_dir():
        return []
    try:
        entries = list(lattice.iterdir())
    except OSError:
        return []
    rows: list = []
    for entry in entries:
        name = entry.name
        if name.startswith("."):
            continue
        if entry.is_symlink() or not entry.is_file():
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        from_steward = name.startswith(FROM_STEWARD_PREFIX)
        rows.append({
            "filename": name,
            "size_bytes": st.st_size,
            "modified_at": _iso(st.st_mtime),
            "read": _is_read(read_map.get(name), st.st_mtime, from_steward),
            "from_steward": from_steward,
            "_mtime": st.st_mtime,
        })
    rows.sort(key=lambda r: (r["_mtime"], r["filename"]), reverse=True)
    for r in rows:
        del r["_mtime"]
    return rows


def _encode_utf8_or_422(content: str) -> bytes:
    """UTF-8 bytes, or a clean 422 — a lone surrogate (valid in transmitted JSON,
    e.g. "\\ud800") raises UnicodeEncodeError, which would otherwise become an
    unhandled 500 on the write routes (BUG-61). Content is never echoed back."""
    try:
        return content.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(status_code=422, detail="content is not valid text")


# ── Factory ──────────────────────────────────────────────────────────────────

def create_mailbox_router(community_root: Path = COMMUNITY_ROOT) -> APIRouter:
    """Build the Mailbox router — letters (Stages 1–2) + the Community pane
    (Stage 3). No Letta client anywhere.

    `community_root` is the fixed shared Community Space root (the hermetic
    probe passes a tmp tree; server.py mounts the default). Per-being paths
    ignore it entirely and flow through being_config (module-level
    BEINGS_ROOT). Path-shape note: the community routes live under the literal
    /community/* segment, whose literal tails (board, files) never collide
    with the /{being}/letters | /read tails — a being named "community" would
    still reach its own letter routes."""
    router = APIRouter()
    community_root = Path(community_root)

    def _require_community_root() -> str:
        """503 (static detail) unless the root passes the strict-equality
        check; returns the canonical root string used for every leaf check."""
        if not _community_root_ok(community_root):
            raise HTTPException(status_code=503,
                                detail="community space unavailable")
        return str(community_root)

    def _area_dir(real_root: str, area: str) -> Path:
        """Resolve a dashed area token to its directory. 'board' -> 400 (its
        own routes), unknown -> 404, symlinked/escaping area dir -> 503. The
        dir not existing yet is fine (listings return []; publish mkdirs)."""
        if area == "board":
            raise HTTPException(status_code=400, detail="use /community/board")
        sub = AREA_DIRS.get(area)
        if sub is None:
            raise HTTPException(status_code=404, detail="unknown area")
        subdir = os.path.join(real_root, sub)
        if os.path.islink(subdir):
            raise HTTPException(status_code=503,
                                detail="community area unavailable")
        if os.path.isdir(subdir) and not _contained(real_root, subdir):
            raise HTTPException(status_code=503,
                                detail="community area unavailable")
        return Path(subdir)

    @router.get("/summary")
    async def summary() -> dict:
        """Per-being letter / unread / latest-letter counts for the room's
        unread badges. Enumerates being manifests the way list_beings does
        (glob *.yaml, skip invalid) and EXCLUDES archived beings. Never reads or
        resolves an agent identifier — keyed purely by name. A missing Lattice
        dir (or any per-being containment/IO error) yields zeros, never a 500."""
        root = being_config.BEINGS_ROOT          # dynamic (the probe patches this)
        beings: list = []
        if root.is_dir():
            for path in sorted(root.glob("*.yaml")):
                name = path.stem
                try:
                    cfg = being_config.load(name)
                except (FileNotFoundError, ValueError):
                    continue                     # invalid manifest — skip
                if cfg.get("status") not in (None, "active"):
                    continue                     # tray = residents only; archived,
                    #                              probe, and any other non-resident
                    #                              scaffold are excluded (BUG-63)
                try:
                    rows = _letter_rows(name, _load_read_map(name))
                except (ValueError, OSError):
                    rows = []                    # containment/IO issue -> zeros
                # The §3.4 capability notice's one input: manifest-only, the
                # capability() read inlined on the already-loaded cfg. Default
                # FALSE to match being_config.capability (and apply_capabilities
                # enforcement) — an absent/broken capabilities block means the
                # lattice tools are NOT attached, so the room must SAY so rather
                # than imply they are (BUG-62). provisioner always writes the key,
                # so this only changes the malformed-manifest case. Never raises.
                caps = cfg.get("capabilities")
                lattice_enabled = (bool(caps.get("lattice", False))
                                   if isinstance(caps, dict) else False)
                beings.append({
                    "name": name,
                    "letters": len(rows),
                    "unread": sum(1 for r in rows if not r["read"]),
                    "latest_at": rows[0]["modified_at"] if rows else None,
                    "lattice_enabled": lattice_enabled,
                })
        beings.sort(key=lambda b: b["name"])
        # Community at a glance: board size + last-post time (the file mtime —
        # any append updates it). null when the root fails the strict-equality
        # check, so the pane can say "unavailable" instead of showing zeros.
        community = None
        if _community_root_ok(community_root):
            real_root = str(community_root)
            board = os.path.join(real_root, BOARD_FILENAME)
            board_bytes, last_post_at = 0, None
            try:
                if (os.path.isfile(board) and not os.path.islink(board)
                        and _contained(real_root, board)):
                    st = os.stat(board)
                    board_bytes = st.st_size
                    last_post_at = _iso(st.st_mtime)
            except OSError:
                pass
            community = {"board_bytes": board_bytes,
                         "last_post_at": last_post_at}
        return {"beings": beings, "community": community}

    @router.post("/letters")
    async def compose(req: ComposeRequest) -> dict:
        """Write one letter onto ONE OR SEVERAL beings' tables — the Steward
        writer (STAGE 2, plan Direction 2). A "note to the household" is this
        same write looped over the recipients list: one copy per being, landing
        as Lattice/from_grant_<stamp>[_<slug>].md — NO system-message framing,
        the letter arrives as Grant, as a plain file.

        lattice_write's proven guards, mirrored server-side: 64KB cap (422 —
        the content is NEVER echoed back), generated flat names only (the slug
        charset cannot produce a slash, a dot, or an executable extension),
        atomic dot-temp+fsync+replace in the Lattice itself, and resolve_within
        containment asserted BEFORE the mkdir (assert-then-create, so a letter
        can never land through a symlinked home or Lattice).

        Per-recipient rows: written / invalid (malformed name) / unknown (no
        usable manifest) / archived (write-refused; letters stay READABLE —
        care, not correspondence) / error (containment or IO). The loop never
        aborts mid-broadcast — one bad recipient doesn't cost the others their
        letter — and the response is 200 whenever the request itself was valid.
        Duplicate recipient names are deduped (first occurrence wins)."""
        recipients = [r.strip() for r in (req.recipients or [])
                      if isinstance(r, str) and r.strip()]
        if not recipients:
            raise HTTPException(status_code=400,
                                detail="at least one recipient is required")
        content = req.content if isinstance(req.content, str) else ""
        if not content.strip():
            raise HTTPException(status_code=400, detail="content is required")
        encoded = _encode_utf8_or_422(content)
        if len(encoded) > MAILBOX_MAX_BYTES:
            raise HTTPException(status_code=422,
                                detail="content too long (max 64 KB)")
        slug = _subject_slug(req.subject)
        stamp = _utc_stamp()
        results: list = []
        seen: set = set()
        for name in recipients:
            if name in seen:
                continue
            seen.add(name)
            if not _valid_being_name(name):
                results.append({"name": name, "status": "invalid"})
                continue
            try:
                cfg = being_config.load(name)
            except (FileNotFoundError, ValueError):
                results.append({"name": name, "status": "unknown"})
                continue
            if cfg.get("status") == "archived":
                results.append({"name": name, "status": "archived"})
                continue
            try:
                lattice = _lattice_dir(name)     # containment BEFORE any mkdir
                lattice.mkdir(parents=True, exist_ok=True)
                filename = _next_letter_name(lattice, stamp, slug)
                target = being_config.resolve_within(
                    name, LATTICE_ROOM, filename)
                _atomic_place(lattice, target, encoded)
            except (ValueError, OSError):
                results.append({"name": name, "status": "error"})
                continue
            results.append(
                {"name": name, "status": "written", "filename": filename})
        return {"results": results}

    @router.get("/{being}/letters")
    async def list_letters(being: str) -> list:
        """Newest-first letters for one being (metadata only). Bad name -> 400,
        unknown being -> 404, symlinked/escaping home or Lattice -> 400, missing
        Lattice dir -> []."""
        _require_being(being)
        try:
            return _letter_rows(being, _load_read_map(being))
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid being name")
        except OSError:
            raise HTTPException(status_code=500, detail="could not read mailbox")

    @router.get("/{being}/letters/{filename}")
    async def get_letter(being: str, filename: str) -> dict:
        """One letter's content + metadata, returned to the loopback UI (the
        care-surface precedent — content in the body, NEVER in logs). Bad name
        -> 400, unknown being -> 404, bad/escaping filename -> 400, not a file
        -> 404, undecodable bytes -> 415."""
        _require_being(being)
        if not _valid_letter_filename(filename):
            raise HTTPException(status_code=400, detail="invalid filename")
        try:
            lattice = _lattice_dir(being)
            letter = being_config.resolve_within(being, LATTICE_ROOM, filename)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid filename")
        except OSError:
            raise HTTPException(status_code=500, detail="could not read letter")
        # BUG-59: resolve_within only asserts HOME containment, so a Lattice
        # symlink (leak.md -> ../Chamber/secret.md) would resolve out of the
        # Lattice and be served. A real letter is a regular file directly in the
        # Lattice — refuse a symlink or an escaped parent (the community
        # single-file route's leaf-islink refusal, applied here too).
        if (lattice / filename).is_symlink() or letter.parent != lattice:
            raise HTTPException(status_code=404, detail="not found")
        if not letter.is_file():
            raise HTTPException(status_code=404, detail="not found")
        try:
            data = letter.read_bytes()
            st = letter.stat()
        except OSError:
            raise HTTPException(status_code=404, detail="not found")
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(status_code=415,
                                detail="letter is not readable as text")
        from_steward = filename.startswith(FROM_STEWARD_PREFIX)
        return {
            "filename": filename,
            "content": content,
            "size_bytes": st.st_size,
            "modified_at": _iso(st.st_mtime),
            "read": _is_read(_load_read_map(being).get(filename),
                             st.st_mtime, from_steward),
            "from_steward": from_steward,
        }

    @router.post("/{being}/read")
    async def mark_read(being: str, req: MarkReadRequest) -> dict:
        """Mark a letter read in the read-state file. Fired by the UI AFTER it
        renders a letter (GET stays pure). Prunes entries for deleted letters on
        write, so the sidecar stays bounded forever. Returns
        {"status","filename","read"}."""
        _require_being(being)
        filename = (req.filename or "").strip()
        if not _valid_letter_filename(filename):
            raise HTTPException(status_code=400, detail="invalid filename")
        try:
            lattice = _lattice_dir(being)
            letter = being_config.resolve_within(being, LATTICE_ROOM, filename)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid filename")
        except OSError:
            raise HTTPException(status_code=500,
                                detail="could not update read-state")
        # BUG-59: refuse a Lattice symlink / escaped parent (see get_letter).
        if (lattice / filename).is_symlink() or letter.parent != lattice:
            raise HTTPException(status_code=404, detail="not found")
        if not letter.is_file():
            raise HTTPException(status_code=404, detail="not found")
        try:
            mtime = letter.stat().st_mtime
        except OSError:
            raise HTTPException(status_code=404, detail="not found")
        read_map = _load_read_map(being)
        read_map[filename] = {"mtime": mtime, "read_at": _now_iso()}
        # Prune entries whose files no longer exist (bounded forever). Skip the
        # prune when the listing couldn't be confirmed — a transient error must
        # not reset every letter to unread (BUG-60).
        present = _present_letter_names(being)
        if present is not None:
            read_map = {k: v for k, v in read_map.items() if k in present}
        try:
            _write_read_map(being, read_map)
        except (ValueError, OSError):
            raise HTTPException(status_code=500,
                                detail="could not update read-state")
        return {"status": "ok", "filename": filename, "read": True}

    # ── Community pane (STAGE 3) — the shared commons, Steward-side. Every
    # route starts from the strict root-equality check; every enumerated or
    # touched file gets the leaf islink refusal + per-file realpath containment
    # (the community tools' trio, mirrored — never loosened). ─────────────────

    @router.get("/community/board")
    async def board_read(entries: int = 20) -> dict:
        """The board's parsed tail, NEWEST FIRST — author + stamp + content per
        entry, the community_write format. A hand-edited board never crashes
        the room: unmatched leading text returns as one synthetic entry
        (author/posted_at null). `entries` clamps to 1–100; the response caps
        at ~200KB of content, dropping the OLDEST of the requested window
        first and saying so via truncated: true. Missing/empty board -> zeros."""
        real_root = _require_community_root()
        n = entries if isinstance(entries, int) else 20
        n = max(1, min(100, n))
        board, _lock = _board_paths(real_root)
        if not os.path.isfile(board):
            return {"total_bytes": 0, "total_entries": 0, "entries": [],
                    "truncated": False}
        try:
            raw = Path(board).read_bytes()
        except OSError:
            raise HTTPException(status_code=503,
                                detail="community space unavailable")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(status_code=415,
                                detail="the board is not readable as text")
        parsed = _parse_board(text)
        window = parsed[:n]
        out: list = []
        acc = 0
        for e in window:
            b = len(e["content"].encode("utf-8"))
            if out and acc + b > BOARD_RESPONSE_CAP:
                break
            out.append(e)
            acc += b
        return {
            "total_bytes": len(raw),
            "total_entries": len(parsed),
            "entries": out,
            "truncated": len(out) < len(window),
        }

    @router.post("/community/board")
    async def board_post(req: BoardPostRequest) -> dict:
        """Append one signed entry to the board — community_write's exact
        discipline, Steward-side: preflight both files (symlink / regular-file
        / realpath), take fcntl.flock EXCLUSIVE on .Board.lock (a Steward post
        must never interleave with a being's mid-append), append
        "\\n\\n### Grant (Steward) — <ts>\\n<content>\\n", flush+fsync,
        best-effort chmod 0o664, release. Append-only: this route cannot
        rewrite or remove anything. 64KB cap (422, content never echoed)."""
        content = req.content if isinstance(req.content, str) else ""
        if not content.strip():
            raise HTTPException(status_code=400, detail="content is required")
        encoded = _encode_utf8_or_422(content)
        if len(encoded) > MAILBOX_MAX_BYTES:
            raise HTTPException(status_code=422,
                                detail="content too long (max 64 KB)")
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        entry = f"\n\n### {BOARD_SIGNATURE} — {ts}\n{content}\n"

        def _work() -> dict:
            # BUG-28: blocking FS + a BLOCKING fcntl.flock(LOCK_EX) — run off the
            # event loop so a being holding .Board.lock mid-append can't stall
            # every other request. HTTPExceptions propagate through to_thread.
            real_root = _require_community_root()
            board, lock = _board_paths(real_root)
            try:
                lf = open(lock, "a+")
            except OSError:
                raise HTTPException(status_code=503,
                                    detail="community space unavailable")
            try:
                try:
                    owner = os.stat(real_root)
                    os.fchown(lf.fileno(), owner.st_uid, owner.st_gid)
                    os.fchmod(lf.fileno(), 0o664)
                except OSError:
                    pass
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                with open(board, "a", encoding="utf-8") as bf:
                    bf.write(entry)
                    bf.flush()
                    os.fsync(bf.fileno())
                try:
                    os.chmod(board, 0o664)
                except OSError:
                    pass
            except OSError:
                raise HTTPException(status_code=503,
                                    detail="could not post to the board")
            finally:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                lf.close()
            return {"status": "posted", "bytes": len(encoded),
                    "author": BOARD_SIGNATURE, "posted_at": ts}

        return await asyncio.to_thread(_work)

    @router.get("/community/{area}/files")
    async def community_files(area: str) -> list:
        """Read-only browse of one file area, newest first (metadata only).
        Dot-files and symlinks are never listed; every entry is realpath-
        contained. A missing area dir is simply empty."""
        real_root = _require_community_root()
        subdir = _area_dir(real_root, area)
        if not subdir.is_dir():
            return []
        try:
            it = list(subdir.iterdir())
        except OSError:
            return []
        rows: list = []
        for entry in it:
            name = entry.name
            if name.startswith("."):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue
            if not _contained(real_root, str(entry)):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            rows.append({"filename": name, "size_bytes": st.st_size,
                         "modified_at": _iso(st.st_mtime),
                         "_mtime": st.st_mtime})
        rows.sort(key=lambda r: (r["_mtime"], r["filename"]), reverse=True)
        for r in rows:
            del r["_mtime"]
        return rows

    @router.get("/community/{area}/files/{name}")
    async def community_file(area: str, name: str) -> dict:
        """One community file's content + metadata (loopback care surface —
        content in the body, never in logs). Flat-name validation, leaf islink
        refusal (a symlink is invisible to this room: 404, matching the
        listing), realpath containment, 415 on undecodable bytes."""
        real_root = _require_community_root()
        subdir = _area_dir(real_root, area)
        if not _valid_letter_filename(name):
            raise HTTPException(status_code=400, detail="invalid filename")
        target = subdir / name
        if target.is_symlink():
            raise HTTPException(status_code=404, detail="not found")
        if not _contained(real_root, str(target)):
            raise HTTPException(status_code=400, detail="invalid filename")
        if not target.is_file():
            raise HTTPException(status_code=404, detail="not found")
        try:
            data = target.read_bytes()
            st = target.stat()
        except OSError:
            raise HTTPException(status_code=404, detail="not found")
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(status_code=415,
                                detail="file is not readable as text")
        return {"filename": name, "area": area, "content": content,
                "size_bytes": st.st_size, "modified_at": _iso(st.st_mtime)}

    @router.post("/community/{area}/files")
    async def community_publish(area: str, req: PublishRequest) -> dict:
        """Publish one file into a Steward area — ONLY rooms-published and
        library-steward; the beings' three create-only areas answer 403 ("that
        area is the beings' to fill"). lattice_write overwrite semantics rather
        than the beings' create-only, because published reference gets revised:
        default refuse (409), explicit overwrite: true replaces. Flat names;
        .md/.txt/.html only (422); 64KB cap (422, content never echoed);
        atomic dot-temp+fsync+replace; best-effort chmod 0o664."""
        real_root = _require_community_root()
        subdir = _area_dir(real_root, area)
        if area not in STEWARD_WRITE_AREAS:
            raise HTTPException(status_code=403,
                                detail="that area is the beings' to fill")
        name = (req.name or "").strip()
        if not _valid_letter_filename(name):
            raise HTTPException(status_code=400, detail="invalid filename")
        low = name.lower()
        if low.endswith(BLOCKED_EXTS) or not low.endswith(PUBLISH_ALLOWED_EXTS):
            raise HTTPException(
                status_code=422,
                detail="published files must end in .md, .txt, or .html")
        content = req.content if isinstance(req.content, str) else ""
        if not content.strip():
            raise HTTPException(status_code=400, detail="content is required")
        encoded = _encode_utf8_or_422(content)
        if len(encoded) > MAILBOX_MAX_BYTES:
            raise HTTPException(status_code=422,
                                detail="content too long (max 64 KB)")
        # Area-dir create + re-check, the community_write order: islink was
        # checked in _area_dir; mkdir if missing; re-check islink + realpath
        # containment on what now exists before any temp file is created.
        try:
            subdir.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise HTTPException(status_code=503,
                                detail="community area unavailable")
        if subdir.is_symlink() or not subdir.is_dir() \
                or not _contained(real_root, str(subdir)):
            raise HTTPException(status_code=503,
                                detail="community area unavailable")
        target = subdir / name
        if target.is_symlink():
            raise HTTPException(status_code=400, detail="invalid filename")
        if not _contained(real_root, str(target)):
            raise HTTPException(status_code=400, detail="invalid filename")
        existed = target.exists()
        if existed and not req.overwrite:
            raise HTTPException(
                status_code=409,
                detail="a file with that name exists — pass overwrite to replace")
        try:
            _atomic_place(subdir, target, encoded)
        except OSError:
            raise HTTPException(status_code=500, detail="could not publish")
        try:
            os.chmod(target, 0o664)
        except OSError:
            pass
        return {"status": "published", "area": area, "filename": name,
                "bytes": len(encoded), "replaced": existed}

    return router
