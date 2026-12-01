"""Opt-in memory update notes for Letta 0.16.8's standard renderer.

No transport or proxy imports: parsing and transitions are pure; Store handles
only private sidecar files. Callers serialize transitions with the slot lock.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass, replace
from pathlib import Path

HEADER = "\n\n<memory_blocks>\nThe following memory blocks are currently engaged in your core memory unit:\n\n"
META_START = "\n\n<memory_metadata>\n"
META_END = "\n</memory_metadata>"
# The note a being reads after each memory change. APPROVED by Grant on 2026-09-29 ("Yes, I approve your wording on the
# notes"). To change it: edit this constant (one paragraph, no newline; the units check that and the last sentence), run
# probes/probe_memory_freeze_units.py, then restart the model's server (its start script restarts this proxy). Saved
# <key>.freeze state that carries the old wording no longer validates and is dropped, so the next turn folds back to one
# fresh copy of memory (one full re-read). Where this is logged for Grant: the model's SPEC_CARD.md
# (models/gguf/Qwen3-235B-A22B-Instruct-2507/) and docs/design/WARM_PROXY.md.
NOTE_WORDING = ("Your core memory changed after the copy in your system instructions was written. "
                "The blocks below are the current versions and replace the ones shown there; "
                "use this text when you edit your memory. "
                "If a block appears in more than one of these notes, the newest one is current.")
NOTE_START = "<memory_update>\n" + NOTE_WORDING + "\n\n"
NOTE_END = "\n</memory_update>"
# Examples only, not a detection allowlist: future tools can edit memory too.
MEMORY_TOOLS = {"core_memory_replace", "memory_replace", "memory_insert", "core_memory_append", "memory_rethink"}
_NUMBER = r"(?:0|[1-9][0-9]*)"
_BLOCK_META = re.compile(r"\n</description>\n<metadata>(\n- read_only=true)?\n- chars_current=(" + _NUMBER +
                         r")\n- chars_limit=(" + _NUMBER + r")\n</metadata>\n<value>\n")
_METADATA = re.compile(r"- AGENT_ID: (\S+)\n- CONVERSATION_ID: (\S+)\n"
                       r"- System prompt last recompiled: ([^\n]+)\n"
                       r"- " + _NUMBER + r" previous messages between you and the user are stored in recall memory"
                       r"(?:\n- " + _NUMBER + r" total memories you created are stored in archival memory \(use tools to access them\))?"
                       r"(?:\n- Available archival memory tags: [^\n]+)?")


def encode(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def key_for(agent_id: str) -> str:
    return hashlib.sha256(agent_id.encode("utf-8")).hexdigest()[:16]


def history_hashes(messages: list) -> list[str]:
    return [hashlib.sha256(json.dumps(m, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
            for m in messages]


@dataclass(frozen=True)
class Block:
    label: str
    description: str
    read_only: bool
    limit: int
    value: str

    def render(self) -> str:
        ro = "\n- read_only=true" if self.read_only else ""
        return (f"<{self.label}>\n<description>\n{self.description}\n</description>\n<metadata>{ro}"
                f"\n- chars_current={len(self.value)}\n- chars_limit={self.limit}\n</metadata>\n<value>\n"
                f"{self.value}\n</value>\n</{self.label}>\n")


@dataclass(frozen=True)
class Parsed:
    base: str
    blocks: tuple[Block, ...]
    rules_dirs: str
    metadata: str
    agent_id: str
    conversation_id: str

    def render(self) -> str:
        return self.base + HEADER + "\n".join(b.render() for b in self.blocks) + "\n</memory_blocks>" + self.rules_dirs + "\n\n" + self.metadata

    def meaningful_metadata(self) -> tuple[str, ...]:
        return tuple(line for line in self.metadata.split("\n") if not line.startswith("- System prompt last recompiled: "))


def parse_metadata(text: str):
    if not text.startswith("<memory_metadata>\n") or not text.endswith(META_END):
        return None
    return _METADATA.fullmatch(text[len("<memory_metadata>\n"):-len(META_END)])


def _block_paths(text: str, start: int):
    """Explore description delimiters too: descriptions have no length field.
    Work is capped rather than guessing on adversarially ambiguous markup.
    """
    stack = [(start, ())]
    work = 0
    while stack:
        pos, blocks = stack.pop()
        if text.startswith("\n</memory_blocks>", pos) and blocks:
            yield blocks, pos + len("\n</memory_blocks>")
            continue
        if blocks:
            if not text.startswith("\n", pos):
                continue
            pos += 1
        label_match = re.match(r"<([^<>\n]+)>\n<description>\n", text[pos:])
        if label_match is None:
            continue
        label = label_match[1]
        desc_start = pos + label_match.end()
        for meta in _BLOCK_META.finditer(text, desc_start):
            work += 1
            if work > 4096:
                raise ValueError("parse complexity")
            n, limit = int(meta[2]), int(meta[3])
            end = meta.end() + n
            closing = f"\n</value>\n</{label}>\n"
            if not text.startswith(closing, end):
                continue
            block = Block(label, text[desc_start:meta.start()], bool(meta[1]), limit, text[meta.end():end])
            stack.append((end + len(closing), blocks + (block,)))


def parse_system(text) -> Parsed | None:
    if not isinstance(text, str):
        return None
    meta_pos = text.rfind(META_START)
    if meta_pos < 0:
        return None
    metadata = text[meta_pos + 2:]
    match = parse_metadata(metadata)
    if match is None:
        return None
    candidates = []
    try:
        starts = [m.end() for m in re.finditer(re.escape(HEADER), text)]
        if len(starts) > 256:
            return None
        for start in starts:
            for blocks, end in _block_paths(text[:meta_pos], start):
                rules = text[end:meta_pos]
                if rules and not rules.startswith(("\n\n<tool_usage_rules>", "\n\n<directories>")):
                    continue
                parsed = Parsed(text[:start - len(HEADER)], blocks, rules, metadata, match[1], match[2])
                if parsed.render().encode("utf-8") == text.encode("utf-8"):
                    # Do not prune duplicate-label paths early: another parse
                    # could swallow the duplicate block into a description.
                    if len({b.label for b in blocks}) != len(blocks):
                        return None
                    candidates.append(parsed)
                    if len(candidates) > 1:
                        return None
    except (ValueError, UnicodeError):
        return None
    return candidates[0] if len(candidates) == 1 else None


def build_note(blocks, metadata: str | None) -> str:
    payload = "\n".join(b.render() for b in blocks)
    if metadata is not None:
        payload += ("\n" if payload else "") + metadata
    return NOTE_START + payload + NOTE_END


def parse_note(text: str, baseline: Parsed):
    if not isinstance(text, str) or not text.startswith(NOTE_START) or not text.endswith(NOTE_END):
        raise ValueError("note shape")
    payload = text[len(NOTE_START):-len(NOTE_END)]
    candidates = []
    if parse_metadata(payload):
        candidates.append(((), payload))
    # Try both forms: a literal metadata section may itself be block data.
    forms = [(payload, None)]
    split = payload.rfind("\n<memory_metadata>\n")
    if split >= 0 and parse_metadata(payload[split + 1:]):
        forms.append((payload[:split], payload[split + 1:]))
    for rendered, metadata in forms:
        parsed = parse_system("note" + HEADER + rendered + "\n</memory_blocks>\n\n" + (metadata or baseline.metadata))
        if parsed and build_note(parsed.blocks, metadata) == text:
            candidates.append((parsed.blocks, metadata))
    if len(candidates) != 1:
        raise ValueError("ambiguous note")
    blocks, metadata = candidates[0]
    if metadata:
        m = parse_metadata(metadata)
        if m[1] != baseline.agent_id or m[2] != baseline.conversation_id:
            raise ValueError("note identity")
    return blocks, metadata


@dataclass(frozen=True)
class State:
    key: str
    conversation_id: str
    F: str
    notes: tuple[tuple[int, str], ...]
    history: list[str]
    rebase_pending: bool = False

    def record(self) -> dict:
        return {"v": 1, "key": self.key, "conversation_id": self.conversation_id, "F": self.F,
                "notes": self.notes, "history": self.history, "rebase_pending": self.rebase_pending}


def view(state: State):
    baseline = parse_system(state.F)
    if baseline is None:
        raise ValueError("baseline parse")
    blocks = {b.label: b for b in baseline.blocks}
    metadata = baseline
    noted = set()
    for _, text in state.notes:
        updates, meta = parse_note(text, baseline)
        for block in updates:
            blocks[block.label] = block
            noted.add(block.label)
        if meta:
            metadata = replace(baseline, metadata=meta)
    return baseline, blocks, metadata, noted


def apply_notes(body: dict, state: State) -> dict:
    upstream = body["messages"]
    messages = [dict(upstream[0], content=state.F)]
    index = 0
    for anchor, msg in enumerate(upstream[1:], 1):
        while index < len(state.notes) and state.notes[index][0] == anchor:
            messages.append({"role": "system", "content": state.notes[index][1]})
            index += 1
        messages.append(msg)
    if index != len(state.notes):
        raise ValueError("note anchor")
    return dict(body, messages=messages)


def names_noted_block(args: dict, noted: set) -> bool:
    """Conservative union of Letta core_tool_executor's path conventions.

    normalize_label_to_path strips labels and prefixes /memories/. Path tools
    remove that prefix then one leading slash; some also map slashes to '_'.
    Do not use filesystem normalization (e.g. resolving '..') for block labels.
    """
    label = args.get("label")
    if isinstance(label, str) and (label in noted or label.strip() in noted):
        return True
    for field in ("path", "old_path", "new_path"):
        path = args.get(field)
        if not isinstance(path, str):
            continue
        if path in {f"/memories/{label.strip()}" for label in noted}:
            return True
        label = path.removeprefix("/memories/").removeprefix("/")
        if label in noted or label.replace("/", "_") in noted:
            return True
    return False


def failed_edit(messages: list, since: int, noted: set) -> bool:
    calls = {}
    for i, msg in enumerate(messages):
        if msg.get("role") == "assistant":
            for call in msg.get("tool_calls") or []:
                try:
                    fn = call["function"]
                    args = json.loads(fn["arguments"])
                    if isinstance(args, dict) and names_noted_block(args, noted):
                        calls[call["id"]] = True
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
        elif i >= since and msg.get("role") == "tool" and msg.get("tool_call_id") in calls:
            try:
                if json.loads(msg.get("content")).get("status") != "OK":
                    return True
            except (TypeError, ValueError, AttributeError):
                return True
    return False


def transition(body: dict, key: str, state: State | None, cold: bool = False,
               max_notes: int = 12, budget_chars: int = 16000, template_ok: bool = True):
    """Return (body, next state, reason). No mutation, I/O or success assumption."""
    messages = body.get("messages")
    first = messages[0] if isinstance(messages, list) and messages and isinstance(messages[0], dict) else {}
    parsed = parse_system(first.get("content")) if first.get("role") == "system" else None
    reason = None
    if template_ok is not True:
        reason = "disabled:template"
    elif parsed is None:
        reason = "ineligible:parse"
    elif key_for(parsed.agent_id) != key or key == "anon":
        reason = "ineligible:identity"
    elif parsed.conversation_id != "default":
        reason = "ineligible:conversation"
    elif body.get("stream") is not True:
        reason = "ineligible:stream"
    elif body.get("tool_choice") != "auto":
        reason = "ineligible:tool-choice"
    if reason:
        baseline = None
        if parsed and key != "anon" and key_for(parsed.agent_id) == key:
            baseline = State(key, parsed.conversation_id, first["content"], (), history_hashes(messages[1:]))
        return body, baseline, reason
    hashes = history_hashes(messages[1:])

    def rebase(why):
        return body, State(key, parsed.conversation_id, first["content"], (), hashes), why

    if state is None:
        return rebase("rebase:first")
    if state.key != key or state.conversation_id != parsed.conversation_id:
        return rebase("rebase:identity")
    if cold:
        return rebase("rebase:cold")
    if hashes[:len(state.history)] != state.history:
        return rebase("rebase:history")
    baseline, blocks, metadata, noted = view(state)
    if baseline.agent_id != parsed.agent_id:
        return rebase("rebase:identity")
    if baseline.base != parsed.base or baseline.rules_dirs != parsed.rules_dirs:
        return rebase("rebase:sections")
    current = {b.label: b for b in parsed.blocks}
    if blocks.keys() - current.keys():
        return rebase("rebase:removed")
    pending = state.rebase_pending or failed_edit(messages[1:], len(state.history), noted)
    last_user = messages[-1].get("role") == "user"
    if pending and last_user:
        return rebase("rebase:failed-edit")
    changed = [b for b in parsed.blocks if b.label not in blocks or b.render() != blocks[b.label].render()]
    meta = parsed.metadata if parsed.meaningful_metadata() != metadata.meaningful_metadata() else None
    notes = state.notes
    reason = "freeze:pending" if pending else "freeze:unchanged"
    if changed or meta:
        if not last_user:
            return rebase("rebase:not-user")
        note = build_note(changed, meta)
        notes += ((len(messages) - 1, note),)
        reason = f"note:blocks={len(changed)}"
    # Check every request: shrinking S or lowering a budget must not hide overhead.
    if len(notes) > max_notes or len(state.F) + sum(len(n) for _, n in notes) - len(first["content"]) > budget_chars:
        return rebase("rebase:budget")
    next_state = replace(state, notes=notes, history=hashes, rebase_pending=pending)
    return apply_notes(body, next_state), next_state, reason


def validate_state(record: dict, key: str, prompt: bytes, max_notes: int = 12) -> State:
    if not isinstance(record, dict) or set(record) != {"v", "key", "conversation_id", "F", "notes", "history", "rebase_pending"}:
        raise ValueError("state shape")
    if type(record["v"]) is not int or record["v"] != 1 or record["key"] != key or type(record["rebase_pending"]) is not bool:
        raise ValueError("state version or identity")
    parsed = parse_system(record["F"])
    if parsed is None or key_for(parsed.agent_id) != key or parsed.conversation_id != record["conversation_id"]:
        raise ValueError("state baseline")
    history = record["history"]
    if not isinstance(history, list) or any(not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{64}", h) for h in history):
        raise ValueError("state history")
    notes = record["notes"]
    if not isinstance(notes, list) or len(notes) > max_notes:
        raise ValueError("state notes")
    previous = 1
    for note in notes:
        if not isinstance(note, list) or len(note) != 2 or type(note[0]) is not int or not previous <= note[0] <= len(history):
            raise ValueError("state anchor")
        previous = note[0]
        parse_note(note[1], parsed)
    state = State(key, record["conversation_id"], record["F"], tuple(tuple(n) for n in notes), history, record["rebase_pending"])
    body = json.loads(prompt)
    messages = body["messages"]
    if len(messages) != len(history) + len(notes) + 1 or messages[0].get("role") != "system" or messages[0].get("content") != state.F:
        raise ValueError("replay baseline")
    upstream = [messages[0]]
    at, ni = 1, 0
    for anchor in range(1, len(history) + 1):
        while ni < len(notes) and notes[ni][0] == anchor:
            if messages[at] != {"role": "system", "content": notes[ni][1]}:
                raise ValueError("replay note")
            at += 1
            ni += 1
            if messages[at].get("role") != "user" and (ni == len(notes) or notes[ni][0] != anchor):
                raise ValueError("replay anchor role")
        upstream.append(messages[at])
        at += 1
    if history_hashes(upstream[1:]) != history or apply_notes(dict(body, messages=upstream), state) != body:
        raise ValueError("replay history")
    return state


class Store:
    """Lazy, per-key state recovery. A failed pair write is never trusted later."""
    def __init__(self, directory: Path, max_notes: int = 12):
        self.directory = directory
        self.max_notes = max_notes
        self.states = {}

    def drop(self, key: str) -> None:
        self.states[key] = None
        try:
            (self.directory / f"{key}.freeze").unlink()
        except FileNotFoundError:
            pass

    def load(self, key: str) -> State | None:
        if key not in self.states:
            try:
                record = json.loads((self.directory / f"{key}.freeze").read_bytes())
                self.states[key] = validate_state(record, key, (self.directory / f"{key}.json").read_bytes(), self.max_notes)
            except Exception:
                self.drop(key)
        return self.states[key]

    def save(self, key: str, state: State | None) -> None:
        if state is None:
            self.drop(key)
            return
        data = encode(state.record())
        final = self.directory / f"{key}.freeze"
        tmp = self.directory / f".{key}.freeze.tmp-{os.getpid()}-{threading.get_ident()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                os.fchmod(fh.fileno(), 0o600)
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, final)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        self.states[key] = state
