"""Standing notes: short Steward-written instructions delivered to a being right
before the Steward's message, on the bodies that need them.

Why (HEARTH_STATE §21, measured 2026-10-03/04): on some bodies a being answers
in its own voice but rarely asks the Steward anything back, or goes along with a
false memory, and no wording in the system prompt or the memory blocks changes
that; the same short words sent right before the Steward's message do. Every
turn carries them (sent once per sitting they fade after one more message).

Two deliveries read this one file through this one parser:
  * a note's `aliases` name warm-proxy aliases: the proxy (ops/warm_proxy.py)
    sends every note matching its alias as ONE mid-conversation `system` turn,
    stored nowhere (the measured shape on the Qwen3-2507 bodies);
  * a note's `handles` name Letta model handles: the Hearth's converse path
    (server.py) sends every note matching the being's CURRENT handle at the end
    of its `[Hearth context]` user message, which Letta stores with the house's
    other notes, hidden from every visible view (the measured shape on GPT-4o,
    an API body no warm proxy stands in front of).
The proxy owns WHEN its delivery applies (key, alias, approved template); the
converse path owns its own. This module owns the Steward's settings file, the
being-name -> key resolution through the being's manifest, the composition and
the byte-exact insertion. No transport and no logging: callers get short outcome
codes made of fixed words, counts and exception type names — never file
content, names, ids or note text.

The check (`python3 ops/standing_note.py --check`, 2026-10-09) is the one part
that speaks to a person: the file is edited by hand, and most hand-edit mistakes
used to deliver NO note while every log and status looked normal. It reads the
file through the two delivery classes below — so it cannot say anything the
deliveries would not do — and tells whoever runs it, on their own terminal, what
each being would receive on each body (headings, kinds and lengths; never a word of a
note) and what looks like a mistake. It calls nothing and writes nothing.

Settings file (Steward-owned, outside the repo; a missing file = off):
    {"<being name>": {"notes": [
        {"kind": "<optional menu label: [a-z][a-z0-9-]*; never sent>",
         "heading": "<optional, one line>",
         "text": "<free text: one or more paragraphs, each may open with its own heading line>",
         "aliases": ["<warm-proxy alias>", ...],      # one or both target lists,
         "handles": ["<Letta model handle>", ...]},   # each non-empty when present
        ...]},
     "_note": "keys starting with '_' are comments, at any level"}
One comment key is remembered: "_rehearsal" on an ENTRY (any string value) says the entry
is a disposable home's, in a live rehearsal. Delivery is unchanged; the entry is
left out of the comparison with the menu's marks, and the check warns while it is
in the file.
A note's optional "kind" names it for the menu check, overriding the heading's
first word in lower case. It is never sent; a headless note needs it for a menu
mark. With both fields, the heading is still sent unchanged.
The first shape (2026-10-03) — "aliases", "text", optional "heading" and "kind" on
the entry itself — still reads, as one note. A target receives every note that
lists it, composed in file order: the heading and a blank line when present,
then the text; a blank line separates notes. Each composed message is at most MAX_NOTE_CHARS
characters; anything malformed turns the whole file off. So does anything at the
path that is not an ordinary file (a link to one is fine): a folder, a pipe or a
device is refused unread, because opening one can wait forever and this read is
on the way to a being's turn.

stdlib only.
"""
from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import json
import os
import re
import stat
import sys
import threading
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Optional

# The Steward's file, read by both deliveries (warm_proxy's --standing-notes default is the same path).
DEFAULT_PATH = Path("/mnt/vault/hearth_settings/standing_notes.json")
# The manifests a being name resolves through (warm_proxy's --beings-dir default is the same path)
# and the menu whose rows are the handles a being can live on: the check's other two inputs.
DEFAULT_BEINGS_DIR = Path("/mnt/vault/beings")
DEFAULT_MENU = Path(__file__).resolve().parent.parent / "model_options.json"
# Any key starting with this prefix waits until move-in puts the real home name there.
PLACEHOLDER_NAME = "SET-AT-MOVE-IN"
# The entry-level comment key by which a disposable home's entry says it is a live rehearsal.
REHEARSAL_KEY = "_rehearsal"
# A settings file or manifest larger than this is refused, never read whole. The
# real ones are a few hundred bytes to a few kilobytes.
MAX_FILE_BYTES = 256 * 1024
# Every composed message (headings + blank lines + texts) rides EVERY turn of the
# being on that body, so each is bounded: the live ones are under 900 characters,
# so the bound leaves ample room. A longer one makes the file malformed (off).
MAX_NOTE_CHARS = 4000
# The Hearth's being-name grammar (being_config._BEING_NAME_RE); the provisioner's
# own names are stricter (lowercase, alnum first), so a placeholder written in
# capitals, like SET-AT-MOVE-IN, can never be a real home's name.
_NAME = re.compile(r"[A-Za-z0-9._-]+\Z")
_NOTE_REQUIRED = frozenset({"text"})
_NOTE_OPTIONAL = frozenset({"heading", "aliases", "handles", "kind"})
_KIND = re.compile(r"[a-z][a-z0-9-]*\Z")
_FIRST_SHAPE_REQUIRED = frozenset({"aliases", "text"})
_FIRST_SHAPE_OPTIONAL = frozenset({"heading", "kind"})
# The Letta handle of a body behind a warm proxy is "openai-proxy/<alias>".
_PROXY_HANDLE_PREFIX = "openai-proxy/"
# The blank line between a heading and its text, and between one note and the next.
_SEPARATOR = "\n\n"
# A top-level `agent_id:` line of a manifest (yaml.safe_dump writes it unindented).
_AGENT_ID_LINE = re.compile(r"^agent_id:(.*)$", re.MULTILINE)
_AGENT_ID = re.compile(r"[A-Za-z0-9._:-]+\Z")
_YAML_NON_IDS = frozenset({"null", "true", "false", "~"})
_WS = re.compile(r"[ \t\n\r]*")
_DECODER = json.JSONDecoder()


def key_for(agent_id: str) -> str:
    """sha256(agent id)[:16]: the same key as warm_proxy.being_key_for and
    memory_freeze.key_for (the units pin all three equal)."""
    return hashlib.sha256(agent_id.encode("utf-8")).hexdigest()[:16]


class SettingsError(ValueError):
    """The settings file is malformed. `reason` is a short fixed code — never
    any of the file's content."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Note:
    heading: str
    text: str
    aliases: tuple[str, ...]
    handles: tuple[str, ...]
    kind: str = ""  # tools-only label; never part of block or compose

    @cached_property
    def block(self) -> str:
        """The note as read: heading, a blank line, the text; the text alone without a heading.
        Built once per note (a frozen dataclass keeps a __dict__, so the cache holds)."""
        return f"{self.heading}{_SEPARATOR}{self.text}" if self.heading.strip() else self.text


def compose(notes) -> Optional[str]:
    """One message from notes, in file order, a blank line between them; None for none."""
    blocks = [n.block for n in notes]
    return _SEPARATOR.join(blocks) if blocks else None


def _ordered_union(lists) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for items in lists:
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
    return tuple(out)


@dataclass(frozen=True)
class Entry:
    name: str
    notes: tuple[Note, ...]
    # The entry carries the entry-level comment key "_rehearsal": a disposable home's entry in a
    # live rehearsal. It changes nothing about delivery. It is left out of the comparison with the
    # menu's marks (marks_report), and the check warns for as long as it is in the file.
    rehearsal: bool = False

    def notes_for_alias(self, alias: str) -> tuple[Note, ...]:
        """The notes listing this warm-proxy alias, in file order (the ONE selection: what is
        sent and what the check reports are both built from it)."""
        return tuple(n for n in self.notes if alias in n.aliases)

    def notes_for_handle(self, handle: str) -> tuple[Note, ...]:
        """The notes listing this model handle, in file order (the ONE selection, as above)."""
        return tuple(n for n in self.notes if handle in n.handles)

    def for_alias(self, alias: str) -> Optional[str]:
        """What the warm proxy with this alias sends: every note listing it, composed."""
        return compose(self.notes_for_alias(alias))

    def for_handle(self, handle: str) -> Optional[str]:
        """What the Hearth sends on a body with this handle: every note listing it, composed."""
        return compose(self.notes_for_handle(handle))

    @property
    def aliases(self) -> tuple[str, ...]:
        return _ordered_union(n.aliases for n in self.notes)

    @property
    def handles(self) -> tuple[str, ...]:
        return _ordered_union(n.handles for n in self.notes)


def _no_duplicates(pairs):
    seen = {}
    for k, v in pairs:
        if k in seen:
            raise SettingsError("duplicate-key")
        seen[k] = v
    return seen


def read_bounded(path) -> bytes:
    """At most MAX_FILE_BYTES of an ORDINARY file (a symlink to one reads as it always did).
    Anything else at the path — a folder, a FIFO, a device — is refused as "not-a-file", and the
    open can never wait for it: a plain open() of a FIFO nobody writes to does not return, and
    this read is on the way to a being's turn and to /api/health. So the open is non-blocking,
    and what was opened is checked on the descriptor (no window between the check and the read).
    What this does NOT bound is a read of an ordinary file on storage that has stopped
    answering; the callers bound their wait for that (ConverseNotes.lock_wait here, and the
    Hearth's own deadlines)."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SettingsError("not-a-file")
        chunks, room = [], MAX_FILE_BYTES + 1
        while room > 0:
            chunk = os.read(fd, room)
            if not chunk:
                break
            chunks.append(chunk)
            room -= len(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > MAX_FILE_BYTES:
        raise SettingsError("too-large")
    return data


def _targets(value: dict, key: str, reason: str) -> tuple[str, ...]:
    """An optional target list: absent is (), present must be non-empty stripped strings."""
    if key not in value:
        return ()
    items = value[key]
    if (not isinstance(items, list) or not items
            or not all(isinstance(a, str) and a and a == a.strip() for a in items)):
        raise SettingsError(reason)
    return tuple(items)


def _parse_note(value) -> Note:
    if not isinstance(value, dict):
        raise SettingsError("note-not-an-object")
    keys = {k for k in value if not k.startswith("_")}
    if not _NOTE_REQUIRED <= keys or keys - _NOTE_REQUIRED - _NOTE_OPTIONAL:
        raise SettingsError("note-keys")
    aliases = _targets(value, "aliases", "bad-aliases")
    handles = _targets(value, "handles", "bad-handles")
    if not aliases and not handles:
        raise SettingsError("note-without-targets")
    heading, text = value.get("heading", ""), value["text"]
    if not isinstance(heading, str) or "\n" in heading or "\r" in heading:
        raise SettingsError("bad-heading")
    # The text is free text — paragraphs, inline heading lines — and is sent as written.
    if not isinstance(text, str) or not text.strip():
        raise SettingsError("bad-text")
    kind = value.get("kind", "")
    if "kind" in value and (not isinstance(kind, str) or not _KIND.fullmatch(kind)):
        raise SettingsError("bad-kind")
    parsed = Note(heading, text, aliases, handles, kind)
    # One note over the bound can be part of no legal message: refused here, before any
    # entry-level work, so a huge note costs one check and nothing else.
    if len(parsed.block) > MAX_NOTE_CHARS:
        raise SettingsError("note-too-long")
    try:
        parsed.block.encode("utf-8")
    except UnicodeEncodeError:  # e.g. an escaped lone surrogate: valid JSON that could never be sent
        raise SettingsError("unencodable-text") from None
    return parsed


def _parse_entry(name: str, value) -> Entry:
    if not isinstance(value, dict):
        raise SettingsError("entry-not-an-object")
    keys = {k for k in value if not k.startswith("_")}
    if "notes" in keys:
        if keys != {"notes"}:
            raise SettingsError("entry-keys")
        raw = value["notes"]
        if not isinstance(raw, list) or not raw:
            raise SettingsError("bad-notes")
        notes = tuple(_parse_note(n) for n in raw)
    else:
        # the first shape: one note on the entry itself, warm-proxy aliases only
        if not _FIRST_SHAPE_REQUIRED <= keys or keys - _FIRST_SHAPE_REQUIRED - _FIRST_SHAPE_OPTIONAL:
            raise SettingsError("entry-keys")
        notes = (_parse_note(value),)
    # Every comment value stays legal. Only a string rehearsal comment grants the
    # explicit marks-comparison exemption approved by the PM.
    entry = Entry(name, notes, isinstance(value.get(REHEARSAL_KEY), str))
    # One body, two deliveries: its warm proxy and the Hearth would both send the note.
    aliases = set(entry.aliases)
    if any(h.startswith(_PROXY_HANDLE_PREFIX) and h[len(_PROXY_HANDLE_PREFIX):] in aliases
           for h in entry.handles):
        raise SettingsError("double-delivery")
    # Every target's composed message stays within the bound. Lengths only, one pass over the
    # notes, refused at the first target that overflows: no message is built while validating.
    # (The eager form composed one message per target first; a malformed file under
    # MAX_FILE_BYTES could then demand hundreds of megabytes before it was refused — review
    # finding, 2026-10-04.) The arithmetic is compose()'s: blocks joined by _SEPARATOR.
    composed: dict[tuple[str, str], int] = {}
    for n in entry.notes:
        size = len(n.block)
        # Each DISTINCT target of this note once: for_alias()/for_handle() include a matching note
        # once however often its own list repeats the target (duplicates there are legal, as they
        # always were); the same target on ANOTHER note really adds a block and a separator.
        for target in ([("alias", a) for a in dict.fromkeys(n.aliases)]
                       + [("handle", h) for h in dict.fromkeys(n.handles)]):
            so_far = composed.get(target)
            total = size if so_far is None else so_far + len(_SEPARATOR) + size
            if total > MAX_NOTE_CHARS:
                raise SettingsError("note-too-long")
            composed[target] = total
    return entry


def _name_ok(name: str) -> bool:
    """Is this a being name the file may use as a key? (The Hearth's grammar, no leading dot, no '..'.)"""
    return bool(_NAME.match(name)) and not name.startswith(".") and ".." not in name


def parse_settings(data: bytes) -> list[Entry]:
    """Validate the whole file; any problem raises SettingsError (the caller turns
    the feature off). Keys starting with '_' are comments."""
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise SettingsError("not-utf8") from None
    try:
        doc = json.loads(text, object_pairs_hook=_no_duplicates)
    except SettingsError:
        raise
    except RecursionError:      # deep nesting: the stdlib decoder raises this, not a ValueError
        raise SettingsError("too-deep") from None
    except ValueError:
        raise SettingsError("not-json") from None
    if not isinstance(doc, dict):
        raise SettingsError("not-an-object")
    entries = []
    for name, value in doc.items():
        if name.startswith("_"):
            continue
        if not _name_ok(name):
            raise SettingsError("bad-name")
        entries.append(_parse_entry(name, value))
    return entries


def manifest_agent_id(text: str) -> Optional[str]:
    """The `agent_id` of a manifest's text: exactly one top-level line, a plain or
    quoted single token. Anything else (nested, repeated, empty, null, a block
    scalar, spaces) resolves to nothing."""
    found = _AGENT_ID_LINE.findall(text)
    if len(found) != 1:
        return None
    value = found[0].strip()
    if value[:1] in ("'", '"'):
        if len(value) < 2 or value[-1] != value[0]:
            return None
        value = value[1:-1]
    else:
        value = value.split(" #", 1)[0].strip()
    if not _AGENT_ID.match(value) or value.lower() in _YAML_NON_IDS:
        return None
    return value


def resolve_key(beings_dir, name: str) -> Optional[str]:
    """The proxy key of the being NAME, read from <beings_dir>/<name>.yaml; None
    when the manifest is missing, unreadable or has no usable agent_id."""
    try:
        text = read_bounded(Path(beings_dir) / f"{name}.yaml").decode("utf-8")
    except (OSError, UnicodeError, SettingsError):
        return None
    agent_id = manifest_agent_id(text)
    return key_for(agent_id) if agent_id else None


def _ws(text: str, i: int) -> int:
    return _WS.match(text, i).end()


def message_spans(text: str) -> Optional[list[tuple[int, object]]]:
    """(start offset, decoded value) of every element of the top-level "messages"
    array of a JSON object text — offsets found with the stdlib decoder itself,
    so nothing is re-serialised. None unless the text is exactly one JSON object
    with exactly one "messages" key holding an array."""
    i = _ws(text, 0)
    if not text.startswith("{", i):
        return None
    i = _ws(text, i + 1)
    spans = None
    if text.startswith("}", i):
        i += 1
    else:
        while True:
            if not text.startswith('"', i):
                return None
            key, i = _DECODER.raw_decode(text, i)
            i = _ws(text, i)
            if not text.startswith(":", i):
                return None
            i = _ws(text, i + 1)
            if key == "messages":
                if spans is not None or not text.startswith("[", i):
                    return None
                spans = []
                i = _ws(text, i + 1)
                if text.startswith("]", i):
                    i += 1
                else:
                    while True:
                        value, end = _DECODER.raw_decode(text, i)
                        spans.append((i, value))
                        i = _ws(text, end)
                        if text.startswith(",", i):
                            i = _ws(text, i + 1)
                            continue
                        if text.startswith("]", i):
                            i += 1
                            break
                        return None
            else:
                _, i = _DECODER.raw_decode(text, i)
            i = _ws(text, i)
            if text.startswith(",", i):
                i = _ws(text, i + 1)
                continue
            if text.startswith("}", i):
                i += 1
                break
            return None
    return spans if _ws(text, i) == len(text) else None


def insert_before_last_user(raw: bytes, content: str) -> Optional[bytes]:
    """`raw` with {"role":"system","content":content} inserted immediately before
    the LAST user message — the Steward's (after any `[Hearth context]` user note;
    on every step of a tool loop the same place). Every other byte is unchanged.
    None when there is no user message or the body is not a usable JSON object."""
    try:
        text = raw.decode("utf-8")
        spans = message_spans(text)
    except (UnicodeError, ValueError):     # json.JSONDecodeError is a ValueError
        return None
    for start, value in reversed(spans or ()):
        if isinstance(value, dict) and value.get("role") == "user":
            note = json.dumps({"role": "system", "content": content}, ensure_ascii=False, separators=(",", ":"))
            return (text[:start] + note + "," + text[start:]).encode("utf-8")
    return None


def _fingerprint(path: Path):
    """What makes a re-read necessary: (mtime_ns, size, inode); None when absent;
    a stable error marker when stat itself fails (no reload loop)."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        return ("error", type(e).__name__)
    return (st.st_mtime_ns, st.st_size, st.st_ino)


# A file that had loaded and is now gone. Not "off:missing": that one is off by design (a file that
# was never there since the process started), and callers log it quietly.
OFF_DISAPPEARED = "off:disappeared"


def outcome_is_bad(outcome: str) -> bool:
    """Does this refresh outcome deserve a WARNING? Every `off:` state but `off:missing` — a
    malformed or unreadable file, and a file that was sending notes and has disappeared. The ONE
    classification both callers use (the warm proxy and the Hearth's converse path)."""
    return outcome.startswith("off:") and outcome != "off:missing"


class StandingNotes:
    """The Steward's notes for ONE proxy alias. Re-read when the settings file or
    a manifest it names changes (checked on every call to refresh: one stat per
    input, no restart). Thread-safe; the counters are status, not state."""

    def __init__(self, path, beings_dir, alias: str):
        self.path = Path(path)
        self.beings_dir = Path(beings_dir)
        self.alias = alias
        self._lock = threading.Lock()
        self._inputs: Optional[dict] = None     # path -> fingerprint at the last load; None = never loaded
        self._was_loaded = False                # a load once succeeded: a missing file is then a disappearance
        self._by_key: dict[str, str] = {}
        self.enabled = False
        self.beings = 0
        self.injected = 0

    def refresh(self) -> Optional[str]:
        """Reload when an input changed. Returns one outcome code when a (re)load
        happened — for exactly one log line — else None."""
        with self._lock:
            if self._inputs is not None and all(_fingerprint(p) == fp for p, fp in self._inputs.items()):
                return None
            return self._load()

    def _off(self, inputs: dict, outcome: str) -> str:
        self._inputs = inputs
        self._by_key = {}
        self.enabled = False
        self.beings = 0
        return outcome

    def _load(self) -> str:
        # Fingerprints are taken BEFORE each read: a change that lands during the
        # read leaves a stale fingerprint, so the next refresh reads again.
        settings_fp = _fingerprint(self.path)
        inputs = {self.path: settings_fp}
        if settings_fp is None:
            return self._off(inputs, OFF_DISAPPEARED if self._was_loaded else "off:missing")
        try:
            entries = parse_settings(read_bounded(self.path))
        except SettingsError as e:
            return self._off(inputs, f"off:malformed:{e.reason}")
        except OSError as e:
            return self._off(inputs, f"off:unreadable:{type(e).__name__}")
        except Exception as e:  # noqa: BLE001 — anything unforeseen is off too, never "keep the previous note"
            return self._off(inputs, f"off:malformed:{type(e).__name__}")
        self._was_loaded = True
        # Every note listing this alias, composed; a note's handles are the Hearth's business, not ours.
        mine = [(e, e.for_alias(self.alias)) for e in entries if self.alias in e.aliases]
        by_key: dict[str, str] = {}
        conflicts: set[str] = set()
        unresolved = 0
        for e, content in mine:
            manifest = self.beings_dir / f"{e.name}.yaml"
            inputs[manifest] = _fingerprint(manifest)
            key = resolve_key(self.beings_dir, e.name)
            if key is None:
                unresolved += 1
            elif key in by_key:
                conflicts.add(key)      # two entries mean one being: send neither rather than guess
            else:
                by_key[key] = content
        for key in conflicts:
            by_key.pop(key, None)
        self._inputs = inputs
        self._by_key = by_key
        self.enabled = True
        self.beings = len(by_key)
        return (f"loaded entries={len(entries)} for_alias={len(mine)} beings={len(by_key)} "
                f"unresolved={unresolved} conflicts={len(conflicts)}")

    def content_for(self, key: str) -> Optional[str]:
        with self._lock:
            return self._by_key.get(key)

    def count_injected(self) -> int:
        with self._lock:
            self.injected += 1
            return self.injected

    def status(self) -> dict:
        with self._lock:
            return {"enabled": self.enabled, "beings": self.beings, "injected": self.injected}


class NotesBusy(TimeoutError):
    """The Hearth's reader is held by another caller whose read of the file has not come back
    (storage that has stopped answering). Raised after ConverseNotes.lock_wait instead of
    waiting with it; what a turn or a status does without the notes is the caller's decision.
    The message is fixed words — nothing from the file."""


class ConverseNotes:
    """The Steward's notes for the Hearth's converse path, keyed by being NAME (the
    turn knows its being; no manifest scan) and read by model HANDLE. The same file
    and parser as the warm proxy's StandingNotes; re-read when the file changes
    (one stat per call to refresh). Anything malformed is off — never the
    previous notes — with one outcome code per change. Thread-safe, and no caller
    waits on another's read for longer than `lock_wait` (then: NotesBusy)."""

    # The lock is held across the read of the file, so no caller ever sees half a load — and that
    # read is the one thing here that can fail to come back. Every caller therefore waits at most
    # this long for the reader, in seconds, before it gives up with NotesBusy. Every other hold is
    # a dictionary lookup, so on healthy storage nobody waits at all.
    lock_wait = 1.0

    def __init__(self, path=DEFAULT_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._loaded = False
        self._was_loaded = False                # a load once succeeded: a missing file is then a disappearance
        self._fingerprint = None
        self._entries: dict[str, Entry] = {}
        self._state = "unread"                  # "loaded", or the last outcome's off: code
        self.enabled = False

    @contextlib.contextmanager
    def _held(self):
        """The reader's lock, waited for at most `lock_wait` seconds; NotesBusy when it is not free by then."""
        if not self._lock.acquire(timeout=self.lock_wait):
            raise NotesBusy("standing notes reader is busy")
        try:
            yield
        finally:
            self._lock.release()

    def refresh(self) -> Optional[str]:
        """Reload when the file changed. Returns one outcome code when a (re)load
        happened — for exactly one log line — else None."""
        with self._held():
            fp = _fingerprint(self.path)       # taken BEFORE the read, as in StandingNotes
            if self._loaded and fp == self._fingerprint:
                return None
            self._loaded, self._fingerprint = True, fp
            self._entries, self.enabled = {}, False
            outcome = self._load(fp)
            self._state = "loaded" if self.enabled else outcome
            return outcome

    def _load(self, fp) -> str:
        """One read of the file (the caller holds the lock and has cleared the previous notes)."""
        if fp is None:
            return OFF_DISAPPEARED if self._was_loaded else "off:missing"
        try:
            entries = parse_settings(read_bounded(self.path))
        except SettingsError as e:
            return f"off:malformed:{e.reason}"
        except OSError as e:
            return f"off:unreadable:{type(e).__name__}"
        except Exception as e:  # noqa: BLE001 — anything unforeseen is off too, never the previous notes
            return f"off:malformed:{type(e).__name__}"
        self._entries = {e.name: e for e in entries}
        self.enabled = self._was_loaded = True
        return f"loaded entries={len(entries)} with_handles={sum(1 for e in entries if e.handles)}"

    def has_handles(self, name: str) -> bool:
        """Does this being have any note for the converse path? (Saves the model read when not.)"""
        with self._held():
            entry = self._entries.get(name)
            return bool(entry and entry.handles)

    def content_for(self, name: str, handle: str) -> Optional[str]:
        """Every note of this being that lists this handle, composed; None for none."""
        with self._held():
            entry = self._entries.get(name)
            return entry.for_handle(handle) if entry is not None and handle else None

    def entries(self) -> tuple[Entry, ...]:
        """The loaded entries, in file order; empty while the file is off. (For the check.)"""
        with self._held():
            return tuple(self._entries.values())

    def status(self) -> dict:
        """What this path last loaded, for the Hearth's /api/health: the state ("unread" before
        the first read, "loaded", or the last outcome's `off:` code), the entry count, and the
        NAMES of the entries with a note by handle. Names are public identifiers; never a
        heading, a handle or a word of a note."""
        with self._held():
            noted = [e.name for e in self._entries.values() if e.handles]
            return {"state": self._state, "entries": len(self._entries), "with_handles": len(noted),
                    "beings": noted}


# ---------------------------------------------------------------------------
# The menu's marks against the file
# ---------------------------------------------------------------------------
# model_options.json marks the bodies that carry a note ("standing_note": "memory",
# "relational+memory"): a second, independent statement of which bodies are meant. The file and
# the marks are edited by hand in the same change, so where they disagree a note has probably
# landed on the wrong body or been left off the right one. The check prints these; the suite's
# live-file test asserts there are none. One definition, here, for both.

def menu_rows(doc) -> dict[str, Optional[str]]:
    """value -> its `standing_note` mark (None without one) for every row of a model_options.json
    document, in menu order. ValueError when the document is not the menu's shape or has no row."""
    if not isinstance(doc, dict):
        raise ValueError("the menu is not an object")
    rows: dict[str, Optional[str]] = {}
    for group in doc.values():
        for row in group if isinstance(group, list) else ():
            if isinstance(row, dict) and isinstance(row.get("value"), str) and row["value"]:
                mark = row.get("standing_note")
                rows.setdefault(row["value"], mark if isinstance(mark, str) and mark.strip() else None)
    if not rows:
        raise ValueError("the menu has no rows")
    return rows


def read_menu(path) -> dict[str, Optional[str]]:
    """menu_rows() of the menu file at `path`, read bounded like every other file here."""
    return menu_rows(json.loads(read_bounded(path).decode("utf-8")))


def menu_families(values) -> dict[str, str]:
    """value -> the root of its family. A family is a menu row together with every row whose value
    extends it by "-…" or ":…" — a dated snapshot, a second rig, a tag. Found from the values
    alone: no model is named here. A row nothing extends is a family of one."""
    roots: dict[str, str] = {}
    for value in sorted(dict.fromkeys(values), key=len):     # shorter first, so a base precedes what extends it
        base = next((r for r in roots if value.startswith(r) and value[len(r):len(r) + 1] in ("-", ":")), None)
        roots[value] = roots[base] if base is not None else value
    return roots


def menu_twins(values) -> dict[str, tuple[str, ...]]:
    """value -> the other rows that look like the SAME model on a DIFFERENT provider: the part after
    the last "/" is the same, or one extends the other with "-…" / ":…" (an API row such as
    "openrouter/<maker>/<model>-a10b" beside the local "openai-proxy/<model>"). menu_families() above
    compares whole values, so a twin on another provider is never its sibling; this finds those from
    the values alone, no model named here. Advisory: a near name is not proof of the same model."""
    rows = list(dict.fromkeys(values))

    def split(v: str) -> tuple[str, str]:
        head, _, tail = v.rpartition("/")
        return head, tail

    def same_model(a: str, b: str) -> bool:
        if a == b:
            return True
        short, long_ = (a, b) if len(a) < len(b) else (b, a)
        return long_.startswith(short) and long_[len(short):len(short) + 1] in ("-", ":")

    twins: dict[str, tuple[str, ...]] = {}
    for v in rows:
        hv, nv = split(v)
        twins[v] = tuple(w for w in rows if w != v and split(w)[0] != hv and same_model(nv, split(w)[1]))
    return twins


def notes_on_row(entry: Entry, value: str) -> tuple[Note, ...]:
    """The notes of this entry that reach the body behind menu row `value`: the ones listing the
    row's handle or, for a warm-proxy row, its alias (the parser refuses an entry that does both)."""
    by_handle = entry.notes_for_handle(value)
    if by_handle or not value.startswith(_PROXY_HANDLE_PREFIX):
        return by_handle
    return entry.notes_for_alias(value[len(_PROXY_HANDLE_PREFIX):])


def note_kind(note: Note) -> str:
    """The explicit kind, else the heading's first word in lower case ("MEMORY" ->
    "memory"); "" without either. A kind never changes the heading or text sent."""
    if note.kind:
        return note.kind
    words = note.heading.split()
    return words[0].lower() if words else ""


@dataclass(frozen=True)
class MarkProblem:
    code: str                   # "unmarked" | "mark-uncovered" | "mark-differs" | "mark-unverified"
    value: str                  # the menu row
    mark: Optional[str]         # the row's mark as written; None when it has none
    kinds: tuple[str, ...]      # the kinds of the named notes the file sends there, sorted
    names: tuple[str, ...]      # the entries that note this row, in file order
    missing: tuple[str, ...] = ()   # kinds the mark names that no named note supplies there
    extra: tuple[str, ...] = ()     # named kinds sent there that the mark does not name
    headless: tuple[str, ...] = ()  # the entries that send a note WITHOUT a kind or heading there


def marks_report(entries, menu: dict) -> list[MarkProblem]:
    """Where the menu's marks and the file disagree. For every menu row, over every entry that
    is not a rehearsal entry (Entry.rehearsal — those are left out entirely: their notes break no
    mark and keep none):
      unmarked         some entry notes the row, and the row carries no mark
      mark-uncovered   the row is marked, and no entry notes it
      mark-differs     the row is marked, and the kinds of note the entries send there, taken
                       together, are not the mark's: `missing` (named by the mark, sent by no
                       one) and `extra` (sent, not named). Two beings may receive different
                       notes on one body, so a mark names every kind any of them gets there.
      mark-unverified  the row is marked, and a note WITHOUT a kind or heading is sent there. Such a
                       note is legal — a heading is part of what the being reads, so none is
                       demanded — but it has no kind, so the mark cannot vouch for the row.
                       What can still be known is still said: a known kind the mark does not
                       name is a `mark-differs` beside it; `missing` here lists the named kinds
                       no named note supplies (the unnamed one may be one of them, or not).
    Every one of these is a problem, in either direction: the check warns for each (exit 1), and
    the suite's live-file test fails on each. Nothing is passed over for want of a heading."""
    problems: list[MarkProblem] = []
    compared = [e for e in entries if not e.rehearsal]
    for value, mark in menu.items():
        noted = [(e.name, notes_on_row(e, value)) for e in compared]
        names = tuple(name for name, notes in noted if notes)
        headed = {note_kind(n) for _, notes in noted for n in notes} - {""}
        headless = tuple(name for name, notes in noted if any(not note_kind(n) for n in notes))
        kinds = tuple(sorted(headed))
        if mark is None:
            if names:
                problems.append(MarkProblem("unmarked", value, None, kinds, names, headless=headless))
            continue
        if not names:
            problems.append(MarkProblem("mark-uncovered", value, mark, (), ()))
            continue
        named = {k.strip().lower() for k in mark.split("+") if k.strip()}
        missing, extra = tuple(sorted(named - headed)), tuple(sorted(headed - named))
        if headless:
            if extra:
                problems.append(MarkProblem("mark-differs", value, mark, kinds, names, extra=extra))
            problems.append(MarkProblem("mark-unverified", value, mark, kinds, names, missing=missing,
                                        headless=headless))
        elif missing or extra:
            problems.append(MarkProblem("mark-differs", value, mark, kinds, names, missing=missing, extra=extra))
    return problems


# ---------------------------------------------------------------------------
# The check: what would each being receive, and what looks like a mistake
# ---------------------------------------------------------------------------

# 0 loaded and nothing looks wrong, 1 loaded with a WARN, 2 the file is OFF. The other two are kept
# clear of those: 64 a usage mistake, 70 the check itself failed (nothing can be concluded).
EXIT_OK, EXIT_WARN, EXIT_OFF, EXIT_USAGE, EXIT_FAILED = 0, 1, 2, 64, 70

# One plain sentence for every reason a file can be off for (a unit pins that each reason the
# parser can raise has one). Fixed words only — nothing here comes from the file.
OFF_HINTS = {
    "missing": "there is no file at that path. A missing file is off by design; if notes were expected, look "
               "for a wrong name (standing_notes.json.txt) or a wrong folder.",
    "unreadable": "the file is there but this check could not open it. If you ran the check as another user than "
                  "the one the Hearth runs as, run it again as that user: only then does this say what the "
                  "Hearth and the proxies see. If that user cannot open it either, fix its owner and permissions.",
    "not-utf8": "the file is not UTF-8 text.",
    "not-json": "the file is not valid JSON: look for a trailing comma, a missing quote or bracket, or a curly "
                "“smart quote” where a plain \" belongs around a key or a value.",
    "too-deep": "the file's brackets are nested too deeply to read.",
    "too-large": f"the file is larger than {MAX_FILE_BYTES // 1024} KiB.",
    "not-a-file": "what is at that path is not an ordinary file (it is a folder, a pipe or a device), so it is "
                  "refused without being read. Put the notes there as a plain file; a link to one is fine.",
    "not-an-object": "the top level must be one { … } object whose keys are being names.",
    "duplicate-key": "the same key appears twice inside one { … } — most often a being's name pasted twice.",
    "bad-name": "a top-level key is not a valid being name (letters, digits, dot, dash, underscore) — most "
                "often a space before or after the name.",
    "entry-not-an-object": "a being's entry must be a { … } object.",
    "entry-keys": "a being's entry has an unknown or missing field: it is either {\"notes\": [ … ]} or the older "
                  "one-note form (aliases, text, optional heading and kind), never both, and nothing else (comments "
                  "start with _).",
    "bad-notes": "\"notes\" must be a list holding at least one note.",
    "note-not-an-object": "every note must be a { … } object.",
    "note-keys": "a note has an unknown or missing field: a note has text, optional heading and kind, and aliases "
                 "and/or handles — look for alias in place of aliases, or handle in place of handles.",
    "note-without-targets": "a note names no body: it needs aliases and/or handles.",
    "bad-aliases": "an aliases list is empty, is not a list of plain strings, or holds a value that is empty or "
                   "has a space before or after it. Remove the key rather than leaving [].",
    "bad-handles": "a handles list is empty, is not a list of plain strings, or holds a value that is empty or "
                   "has a space before or after it. Remove the key rather than leaving [].",
    "bad-heading": "a heading must be one line of text.",
    "bad-text": "a note's text is missing, blank, or not text.",
    "bad-kind": "a note's kind must start with a lower-case letter and contain only lower-case letters, digits "
                "or dashes; leave it out if no label is needed.",
    "note-too-long": f"what one body would receive is over {MAX_NOTE_CHARS:,} characters (all of its notes, "
                     "with their headings).",
    "unencodable-text": "a note holds a character that cannot be sent (an unpaired surrogate escape).",
    "double-delivery": "one being's entry lists the same body twice — as a warm-proxy alias X and as the handle "
                       "openai-proxy/X — so both deliveries would send the note. Keep one. (A body noted by "
                       "handle shows \"beings\": 0 on its proxy's /warm/status: that is expected, and not a "
                       "reason to add its alias.)",
}


def _show(text: str, limit: int = 60) -> str:
    """A heading, kind, alias, handle or argument made safe to print: unprintable characters become
    '?', and it is cut at `limit` characters with a mark."""
    clean = "".join(c if c.isprintable() else "?" for c in text)
    return clean if len(clean) <= limit else clean[:limit - 1] + "…"


def _headings(notes) -> str:
    """Headings and explicit kinds, in order — NEVER a word of the note text."""
    return " + ".join((_show(n.heading.strip()) if n.heading.strip() else "(no heading)")
                      + (f" [kind: {_show(n.kind)}]" if n.kind else "") for n in notes)


def _closest(value: str, pool, cutoff: float = 0.6) -> Optional[str]:
    """The member of `pool` that `value` most likely means: the nearest spelling at or above
    `cutoff` (difflib's ratio), letter case set aside; None when nothing is that near."""
    others = {p.casefold(): p for p in pool if p != value}
    near = difflib.get_close_matches(value.casefold(), list(others), n=1, cutoff=cutoff)
    return others[near[0]] if near else None


def _off_hint(code: str) -> str:
    kind, _, detail = code.partition(":")
    if kind == "unreadable":
        return f"{OFF_HINTS['unreadable']} ({detail})"
    if kind == "malformed":
        return OFF_HINTS.get(detail, f"the file could not be read as notes (an unexpected {detail} while parsing it).")
    return OFF_HINTS.get(kind, "the file is off.")


def _manifest_names(beings_dir) -> list[str]:
    """The names that have a manifest in the beings folder (names only; nothing is opened)."""
    try:
        return sorted(p.stem for p in Path(beings_dir).iterdir() if p.name.endswith(".yaml"))
    except OSError:
        return []


def _bad_name_lines(path, beings_dir) -> list[str]:
    """For a file that is off as `bad-name`: which key is it? A padded name is named — stripped it
    is a legal name, so it is safe to show; any other bad key is counted, never echoed."""
    try:
        doc = json.loads(read_bounded(path).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    out = []
    for name in doc if isinstance(doc, dict) else ():
        if name.startswith("_") or _name_ok(name):
            continue
        bare = name.strip()
        if bare != name and _name_ok(bare):
            known = (f"{bare} is a registered being" if resolve_key(beings_dir, bare) is not None
                     else f"no registered being is named {bare} either")
            out.append(f"  which key: the one for {bare} has a space or a tab before or after it — remove it ({known}).")
        else:
            out.append(f"  which key: a key of {len(name)} characters is not a valid being name (it is not shown here).")
    return out


def _has_manifest(beings_dir, name: str) -> bool:
    """Is there a <name>.yaml in the beings folder? That is ALL this check claims to know about
    the conversation path's side: the Hearth takes a turn under a name only after loading that
    file (scripts/being_config.py), and it reads it as YAML, with its own rules. resolve_key()
    is the warm proxy's stricter rule and says nothing about what the Hearth can read."""
    try:
        return (Path(beings_dir) / f"{name}.yaml").is_file()
    except OSError:
        return False


def _unregistered(name: str, manifests) -> str:
    """Registration is separate from the conversation reader's name/handle match."""
    same = next((m for m in manifests if m != name and m.casefold() == name.casefold()), None)
    if same is not None:
        return (f"no being is named {name} (there is no {name}.yaml in the beings folder). It differs from the "
                f"being {same} only by letter case, and names must match exactly. "
                "Handle lines below show what the conversation reader would send on a turn under this exact name.")
    near = _closest(name, manifests)
    return (f"no being is named {name} (there is no {name}.yaml in the beings folder)"
            + (f"; the closest name there is {near}" if near else "")
            + ". Handle lines below show what the conversation reader would send on a turn under this exact name.")


def _target_line(target: str, notes, content: Optional[str], why: str, flag: Optional[str]) -> str:
    """One body's line: its headings, kinds and the length of what is sent — the length the delivery
    class itself returned — or NOT SENT (with `why`, when there is more to say than the entry's
    own header does) and what it would have been."""
    if content is not None:
        said = f"{_headings(notes)} ({len(content)} chars)"
    else:
        would = f"{_headings(notes)} ({len(compose(notes) or '')} chars)"
        said = f"NOT SENT{f' ({why})' if why else ''} — would be {would}"
    return f"    {_show(target, 100)}: {said}" + (f"   [{flag}: see the WARN below]" if flag else "")


def check(path=DEFAULT_PATH, menu_path=DEFAULT_MENU, beings_dir=DEFAULT_BEINGS_DIR,
          being: Optional[str] = None, handle: Optional[str] = None) -> tuple[list[str], int]:
    """The report, as lines, and the exit code: 0 the file is loaded and nothing looks wrong,
    1 loaded with at least one WARN, 2 the file is OFF (no being receives any note).

    Built from the delivery classes, each answering for itself: the file's state is
    ConverseNotes.refresh()'s own outcome; a handle's line is ConverseNotes.content_for() and
    nothing else; registration is reported separately. An alias's line is what a StandingNotes
    for that alias holds for the being's key, by the proxy's own, stricter manifest rule. The proxy's rule is never applied to the
    conversation path. Reads the notes file, the menu and the manifests the file names; opens
    nothing else, calls nothing, writes nothing. With `being` and `handle` the last line
    answers one question: NOTE: <headings and kinds> (<n> chars), or NO NOTE."""
    path, menu_path, beings_dir = Path(path), Path(menu_path), Path(beings_dir)
    asked = being is not None and handle is not None
    lines = ["Standing-notes check. It reads three things and sends nothing to any being:",
             f"  the notes file     {path}",
             f"  the model menu     {menu_path}",
             f"  the beings folder  {beings_dir}",
             ""]
    seen = _fingerprint(path)
    conv = ConverseNotes(path)
    outcome = conv.refresh() or ""
    if not conv.enabled:
        code = outcome[len("off:"):]
        lines += [f"FILE: OFF: {code}",
                  "  no being receives any note: both deliveries are off for as long as the file is like this.",
                  f"  what it means: {_off_hint(code)}"]
        if code == "malformed:bad-name":
            lines += _bad_name_lines(path, beings_dir)
        lines += ["", "RESULT: OFF — no being receives any note (exit 2)"]
        if asked:
            lines += [f"QUESTION: {_show(being, 100)} on {_show(handle, 100)} — nothing is sent while the file is off",
                      "NO NOTE"]
        return lines, EXIT_OFF

    entries = conv.entries()
    lines.append(f"FILE: LOADED — {len(entries)} {'entry' if len(entries) == 1 else 'entries'}")
    warns: list[tuple[str, str]] = []
    infos: list[tuple[str, str]] = []
    flags: dict[tuple[str, str, str], str] = {}         # (entry, "alias" | "handle", target) -> a word for its line

    try:
        folder = beings_dir.is_dir()
    except OSError:
        folder = False
    if not folder:
        warns.append(("beings-folder", f"{beings_dir} is not a folder, so every name below reads as unregistered. "
                                       "Pass --beings-dir with the folder that holds the <name>.yaml manifests. "
                                       "Handle lines still show the conversation reader's name/handle matches."))
    try:
        menu = read_menu(menu_path)
    except (OSError, ValueError, RecursionError) as e:
        menu = None
        warns.append(("menu-unreadable", f"the model menu could not be read ({type(e).__name__}), so handles, menu "
                                         "marks and sibling rows were NOT checked. Pass --menu with the path to "
                                         "model_options.json."))
    # Registration diagnostics and the proxy's resolve_key() rule are separate
    # from ConverseNotes' name/handle matches. A manifest the proxy cannot resolve
    # never suppresses the conversation reader's answer.
    manifest = {e.name: _has_manifest(beings_dir, e.name) for e in entries}
    keys = {e.name: resolve_key(beings_dir, e.name) if manifest[e.name] else None for e in entries}
    manifests = _manifest_names(beings_dir)
    proxy_aliases = [v[len(_PROXY_HANDLE_PREFIX):] for v in menu or () if v.startswith(_PROXY_HANDLE_PREFIX)]
    families = menu_families(menu) if menu is not None else {}
    twins = menu_twins(menu) if menu is not None else {}
    proxies: dict[str, StandingNotes] = {}

    def proxy_for(alias: str) -> StandingNotes:
        """What the warm proxy with this alias would hold: the delivery class itself, loaded once."""
        if alias not in proxies:
            proxies[alias] = StandingNotes(path, beings_dir, alias)
            proxies[alias].refresh()
        return proxies[alias]

    # --- what looks like a mistake, entry by entry -----------------------------------------------
    off_menu: dict[str, list[str]] = {}                 # an alias without a menu row -> the entries listing it
    for e in entries:
        if e.rehearsal:
            # Left out of the menu-mark comparison, and for that very reason never silent: a
            # rehearsal entry forgotten in the file would otherwise be a note nobody compares.
            warns.append(("rehearsal-entry", f"a rehearsal entry is in the live file: {e.name} carries \"{REHEARSAL_KEY}\", "
                                             "so its notes are left out of the comparison with the menu's marks. "
                                             "Remove the entry when the rehearsal is over."))
        if e.name.startswith(PLACEHOLDER_NAME):
            warns.append(("placeholder", f"the entry is still under the placeholder key {e.name}. Replace "
                                         "that key with the being's Hearth name (the <name> of its <name>.yaml in "
                                         "the beings folder); until then it does not match the being's turns."))
        elif not manifest[e.name]:
            warns.append(("unregistered", _unregistered(e.name, manifests)))
        elif keys[e.name] is None:
            # A manifest the proxy's rule rejects. It costs the notes listed by alias and nothing
            # else — so it is a WARN only where an alias is listed.
            (warns if e.aliases else infos).append((
                "proxy-unresolved",
                f"the warm proxy cannot resolve {e.name}'s manifest ({e.name}.yaml): it needs exactly one plain "
                "top-level \"agent_id: <id>\" line there. "
                + ("Notes listed BY ALIAS are NOT sent to this being. " if e.aliases
                   else "This entry lists no alias, so nothing is lost. ")
                + "Notes listed BY HANDLE do not depend on that: the conversation path reads the manifest its own "
                  "way and sends them on this being's turns."))
        for alias in e.aliases:
            shown = _show(alias, 100)
            if "/" in alias:
                flags[(e.name, "alias", alias)] = "wrong list"
                warns.append(("wrong-list", f"{e.name} lists {shown} under aliases, but it has a \"/\", so it looks "
                                            "like a model handle. An alias is the part after openai-proxy/ and "
                                            "never has a slash; no proxy will match this. If the body takes its "
                                            "note by handle, move the value to handles."))
            elif menu is not None and _PROXY_HANDLE_PREFIX + alias not in menu:
                near = _closest(alias, proxy_aliases, cutoff=0.9)
                if near is not None:
                    flags[(e.name, "alias", alias)] = "probably misspelt"
                    warns.append(("alias-near-menu", f"{e.name} lists the alias {shown}, which has no menu row but "
                                                     f"is nearly {_PROXY_HANDLE_PREFIX}{near} — probably a typing "
                                                     "slip. A proxy matches only its exact alias."))
                else:
                    off_menu.setdefault(alias, []).append(e.name)
        for h in e.handles:
            shown = _show(h, 100)
            if "/" not in h:
                flags[(e.name, "handle", h)] = "wrong list"
                row = _PROXY_HANDLE_PREFIX + h
                fix = (f"If it is the warm-proxy alias of {row}, move it to aliases — or write the full handle {row} "
                       "if that body takes its note by handle." if menu is not None and row in menu
                       else "If it is a warm-proxy alias, move it to aliases.")
                warns.append(("wrong-list", f"{e.name} lists {shown} under handles, but a model handle always has a "
                                            f"\"/\" (provider/model), so it matches no body. {fix}"))
            elif menu is not None and h not in menu:
                flags[(e.name, "handle", h)] = "not a menu row"
                near = _closest(h, menu)
                warns.append(("handle-not-on-menu", f"{e.name} lists the handle {shown}, which is not on the model "
                                                    "menu, so no body will ever match it. "
                                                    + (f"The closest menu row is {near}." if near
                                                       else "No menu row is close to it.")))
        for targets, select in ((e.aliases, e.notes_for_alias), (e.handles, e.notes_for_handle)):
            for target in targets:
                heads = [n.heading.strip() for n in select(target) if n.heading.strip()]
                twice = sorted({h for h in heads if heads.count(h) > 1})
                if twice:
                    warns.append(("repeated-heading", f"{e.name} gets the heading {' and '.join(map(_show, twice))} "
                                                      f"more than once on {_show(target, 100)}: two notes with "
                                                      "that heading both list it, and both are sent."))
        if menu is not None:
            covered = {v for v in menu if notes_on_row(e, v)}
            for root in dict.fromkeys(families[v] for v in menu):
                members = [v for v in menu if families[v] == root]
                have, lack = [v for v in members if v in covered], [v for v in members if v not in covered]
                if have and lack:
                    warns.append(("sibling-uncovered", f"{e.name} has a note on {', '.join(have)} but none on "
                                                       f"{', '.join(lack)}. The menu values share one name, so "
                                                       "these look like the same model. A being switched there "
                                                       "gets no note; if it is the same model and the being may "
                                                       "live there, add it to the same notes."))
            for v in menu:
                lack = [w for w in twins.get(v, ()) if v in covered and w not in covered]
                if lack:
                    warns.append(("twin-uncovered", f"{e.name} has a note on {v} but none on {', '.join(lack)}, "
                                                    "which looks like the same model on another provider (the "
                                                    "check compares names). A being switched there gets no note "
                                                    "and nothing says so; if it is the same model and the being "
                                                    "may live there, add that row to the same notes (delivery is "
                                                    "unchanged by this warning)."))

    # --- across entries ----------------------------------------------------------------------------
    for alias, names in off_menu.items():
        infos.append(("alias-off-menu", f"the alias {_show(alias, 100)} ({', '.join(names)}) has no menu row, so its "
                                        "spelling cannot be checked here. Confirm it on that model's proxy: its "
                                        "/warm/status must show \"beings\" at 1 or more."))
    by_key: dict[str, list[str]] = {}
    for e in entries:
        if keys[e.name] is not None:
            by_key.setdefault(keys[e.name], []).append(e.name)
    for names in by_key.values():
        if len(names) > 1:
            warns.append(("same-being-twice", f"the entries {' and '.join(names)} resolve to the same being (their "
                                              "manifests carry the same agent id). By alias the proxy sends "
                                              "neither; by handle the Hearth uses only the entry whose name the "
                                              "turn carries. Keep one."))
    if menu is not None:
        for p in marks_report(entries, menu):
            sent = ", ".join(map(_show, p.kinds)) or "no note with a kind or heading"
            who = ", ".join(p.names)
            if p.code == "unmarked":
                text = (f"{p.value} carries a note (for {who}), but its menu row has no \"standing_note\" mark. If "
                        "the note belongs on this body, add the mark to the menu in the same change; if it does "
                        "not, the note is on the wrong body.")
            elif p.code == "mark-uncovered":
                text = (f"the menu marks {p.value} as a body that needs a note (\"{_show(p.mark)}\"), but no entry "
                        "in the file names it.")
            elif p.code == "mark-unverified":
                text = (f"the menu marks {p.value} as \"{_show(p.mark)}\", but a note WITHOUT a kind or heading is sent there "
                        f"(by {', '.join(p.headless)}), so the mark cannot be checked against what arrives. "
                        "Give that note a kind. The note is still sent exactly as written; the kind is a label for this check and is never sent. "
                        + (f"The named notes sent there do not supply: {', '.join(map(_show, p.missing))}." if p.missing
                           else "Every kind the mark names arrives; the note without a kind or heading "
                                "is one more, of a kind this check cannot tell."))
            else:
                gaps = []
                if p.missing:
                    gaps.append(f"no entry sends a {' or a '.join(map(_show, p.missing))} note there (a note has "
                                "lost this body)")
                if p.extra:
                    gaps.append(f"the mark does not mention {', '.join(map(_show, p.extra))} (a note is on a body "
                                "it was not meant for)")
                text = (f"the menu marks {p.value} as \"{_show(p.mark)}\", and the file sends {sent} there (for "
                        f"{who}): {'; and '.join(gaps)} — or the mark is out of date.")
            warns.append((p.code, text))

    # --- what each being would receive ---------------------------------------------------------------
    body: list[str] = []
    for e in entries:
        key, known = keys[e.name], manifest[e.name]
        if e.name.startswith(PLACEHOLDER_NAME) and not known:
            who = "the placeholder key: no manifest; handle lines show matches only for a turn under this exact name"
        elif not known:
            who = (f"no manifest ({e.name}.yaml) in the beings folder: nothing is sent BY ALIAS; "
                   "handle lines show matches only for a turn under this exact name")
        elif key is None:
            who = ("has a manifest the warm proxy cannot resolve: nothing is sent BY ALIAS; BY HANDLE the lines below "
                   "still ride this being's turns")
        else:
            who = "a registered being"
        if e.rehearsal:
            who += f". A REHEARSAL entry (\"{REHEARSAL_KEY}\"): left out of the comparison with the menu's marks"
        body += ["", f"BEING {e.name} — {who}"]
        if e.aliases:
            body.append("  by alias, through the warm proxy (a system turn before each message; never stored):")
            for alias in e.aliases:
                # the proxy's own answer: what a StandingNotes for this alias holds for the being's key
                content = proxy_for(alias).content_for(key) if key is not None else None
                why = ("" if not known else "the proxy cannot resolve this being's manifest" if key is None
                       else "another entry resolves to the same being, so the proxy sends neither")
                body.append(_target_line(alias, e.notes_for_alias(alias), content, why,
                                         flags.get((e.name, "alias", alias))))
        if e.handles:
            body.append("  by handle, on the conversation path (in the hidden [Hearth context] row; stored):")
            for h in e.handles:
                # the conversation path's own answer: ConverseNotes alone, for any name the Hearth
                # could take a turn under. The proxy's key plays no part here.
                content = conv.content_for(e.name, h)
                body.append(_target_line(h, e.notes_for_handle(h), content, "",
                                         flags.get((e.name, "handle", h))))
        if menu is not None and not e.rehearsal:
            bare = [v for v, mark in menu.items() if mark is not None and not notes_on_row(e, v)]
            if bare:
                body.append(f"  marked on the menu, but no note for {e.name}: {', '.join(bare)}")
    remember = []
    if any(e.aliases for e in entries):
        remember.append("REMEMBER (by alias): the proxy adds the note only while that model's server is up on an "
                        "approved chat template. Once it is up, its /warm/status shows \"beings\" at 1 or more.")
    if any(e.handles for e in entries):
        remember.append("REMEMBER (by handle): the note rides only the turns that go through the Hearth's "
                        "conversation path. A warm-proxy body noted by handle shows \"beings\": 0 on its "
                        "/warm/status — that is expected; do not add its alias.")
    if remember:
        body += ["", *remember]

    # --- one question, when asked ----------------------------------------------------------------------
    answer: list[str] = []
    if asked:
        asked_being, asked_handle = _show(being, 100), _show(handle, 100)
        if menu is not None and handle not in menu:
            near = _closest(handle, menu)
            answer.append(f"HINT: {asked_handle} is not on the menu"
                          + (f"; the closest row is {near}." if near else "; no row is close to it."))
        entry = next((e for e in entries if e.name == being), None)
        known = _name_ok(being) and _has_manifest(beings_dir, being)             # a name, never a path
        key = resolve_key(beings_dir, being) if known else None
        # By handle: the conversation path's own answer, ConverseNotes alone — for any name the
        # Hearth could take a turn under. By alias: the proxy's own answer, by its own key.
        by_handle = conv.content_for(being, handle)
        by_alias = source = None
        alias = handle[len(_PROXY_HANDLE_PREFIX):] if handle.startswith(_PROXY_HANDLE_PREFIX) else None
        if key is not None and alias:
            by_alias = proxy_for(alias).content_for(key)
            source = next((e for e in entries if keys[e.name] == key and alias in e.aliases), None)
        parts, how = [], []
        if by_handle is not None and entry is not None:
            parts.append(f"{_headings(entry.notes_for_handle(handle))} ({len(by_handle)} chars)")
            how.append("by handle, on the conversation path")
        if by_alias is not None and source is not None:
            parts.append(f"{_headings(source.notes_for_alias(alias))} ({len(by_alias)} chars)")
            how.append("by alias, through the warm proxy")
        if parts:
            if len(parts) > 1:
                answer.append("HINT: BOTH deliveries would send a note on this body, so it would arrive twice. Keep one.")
            if not known:
                answer.append(f"HINT: no manifest for {asked_being}; this handle match applies only to a turn under that exact name.")
            answer += [f"QUESTION: {asked_being} on {asked_handle} — sent {' AND '.join(how)}",
                       "NOTE: " + " + ".join(parts)]
        else:
            if entry is None:
                twin = next((e.name for e in entries if e.name.casefold() == being.strip().casefold()), None)
                why = (f"the file has no entry named {asked_being}"
                       + (f"; there is one named {twin}, and names must match exactly" if twin else ""))
            elif not known:
                why = (f"no being is named {asked_being}: there is no {asked_being}.yaml in the beings folder, so "
                       "no turn is ever taken under that name")
            elif alias and alias in entry.aliases and key is None:
                why = (f"{asked_being}'s note for this body is listed by alias, and the proxy cannot resolve "
                       f"{asked_being}'s manifest")
            elif alias and alias in entry.aliases:
                why = (f"{asked_being}'s note for this body is listed by alias, and another entry resolves to the "
                       "same being, so the proxy sends neither")
            else:
                why = f"none of {asked_being}'s notes lists this body"
            answer += [f"QUESTION: {asked_being} on {asked_handle} — nothing is sent ({why})", "NO NOTE"]

    if _fingerprint(path) != seen or not all(p.enabled for p in proxies.values()):
        warns.append(("changed-meanwhile", "the notes file changed while it was being checked, so the lines above "
                                           "may mix two versions. Run the check again."))

    lines += body
    if infos or warns:
        lines.append("")
    lines += [f"INFO {code}: {text}" for code, text in infos]
    lines += [f"WARN {code}: {text}" for code, text in warns]
    count = len(warns)
    lines += ["", "RESULT: LOADED, nothing looks wrong (exit 0)" if not count else
              f"RESULT: LOADED with {count} warning{'' if count == 1 else 's'} — read the WARN lines above (exit 1)"]
    return lines + answer, EXIT_WARN if count else EXIT_OK


class _Parser(argparse.ArgumentParser):
    """A usage mistake exits 64, never 2: 2 means the notes file is OFF."""

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"{self.prog}: error: {message}\n")


def cli_args(argv=None) -> argparse.Namespace:
    ap = _Parser(prog="standing_note.py",
                 description="Check the Steward's standing-notes file without sending anything to a being: what "
                             "each being would receive on each body (headings, kinds and lengths, never the words), "
                             "and what looks like a hand-edit mistake. Optional kind labels name headless notes for menu "
                             "marks and are never sent; when both are present, kind names the note and the heading "
                             "is still sent. Exit 0 = loaded, nothing looks wrong; "
                             "1 = loaded, with WARN lines; 2 = the file is OFF and no being receives any note. "
                             "(64 = this command was typed wrong; 70 = the check itself failed.)")
    ap.add_argument("--check", action="store_true", required=True, help="run the check (the one thing this does)")
    ap.add_argument("--file", type=Path, default=DEFAULT_PATH,
                    help=f"the notes file; a copy works too, to rehearse an edit (default {DEFAULT_PATH})")
    ap.add_argument("--menu", type=Path, default=DEFAULT_MENU, help=f"the model menu (default {DEFAULT_MENU})")
    ap.add_argument("--beings-dir", type=Path, default=DEFAULT_BEINGS_DIR,
                    help=f"where the <name>.yaml manifests live (default {DEFAULT_BEINGS_DIR})")
    ap.add_argument("--being", help="with --handle: answer for this being, on the last line")
    ap.add_argument("--handle", help="with --being: the body, as its value on the model menu (a model handle)")
    args = ap.parse_args(argv)
    if (args.being is None) != (args.handle is None):
        ap.error("--being and --handle go together")
    return args


def main(argv=None, out=None) -> int:
    """The check from the command line. The ONE place in this module that writes to a stream:
    the report goes to `out` (stdout), on the terminal of whoever ran it. Never a traceback: if the
    check itself breaks, one line names the exception TYPE and the exit code is 70, so a failure
    of the tool can never read as "loaded, with warnings" (exit 1)."""
    args = cli_args(argv)
    try:
        lines, code = check(args.file, args.menu, args.beings_dir, being=args.being, handle=args.handle)
    except Exception as e:  # noqa: BLE001 — the type only: an exception's text may carry the file's words
        lines = [f"THE CHECK ITSELF FAILED ({type(e).__name__}): nothing can be concluded about the file. (exit 70)"]
        code = EXIT_FAILED
    stream = sys.stdout if out is None else out
    text = "\n".join(lines) + "\n"
    try:
        stream.write(text)
    except UnicodeEncodeError:      # a terminal that cannot show a dash still gets every line
        stream.write(text.encode("ascii", "replace").decode("ascii"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
