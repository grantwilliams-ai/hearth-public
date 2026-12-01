#!/usr/bin/env python3
"""Transporter v1 — OpenWebUI front-end (TRANSPORTER_V1_SPEC.md §4).

Reads a raw OpenWebUI chat export (the JSON array OWUI's "export chats"
produces), de-forks each conversation to its active path, applies the v1
content-type policy, normalizes timestamps and model handles, merges all
conversations into one chronological stream, and emits the standard
intermediate JSON.

This script writes NO .af and touches NO live system. Output is the
intermediate only, plus a counts-only report (no content, no raw ids).

Usage:
  python3 frontend_owui.py EXPORT.json --being NAME -o intermediate.json \
      [--window 30] [--remainder present-not-in-context|archival] \
      [--fallback-handle ollama/mistral-small:24b] [--handle-map map.json] \
      [--persona FILE] [--human FILE] [--self-state FILE] [--threads FILE]
  python3 frontend_owui.py --precheck EXPORT.json     # counts-only pre-flight
  python3 frontend_owui.py --selftest
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone

from transporter_common import (
    clamp_window,
    validate_intermediate,
    write_json,
)

# ---------------------------------------------------------------------------
# Model-handle normalization.
# The whitelist below is a STARTER map (spec §10: final map is TBD with Grant).
# OWUI model ids observed: bare Ollama tags ("qwen3-30b-dense-q4-128k:latest"),
# pipe/function prefixes ("claude_api.claude-sonnet-4-6",
# "google_gemini.gemini-3-flash-preview", "gpt4o_gatekeeper_2_py.gpt4o-...").
# Letta handles are "provider/model" per model_options.json.
# ---------------------------------------------------------------------------
DEFAULT_FALLBACK_HANDLE = "ollama/mistral-small:24b"

PREFIX_MAP = {
    "claude_api": "anthropic",
    "anthropic": "anthropic",
    "google_gemini": "google_ai",
    "google_ai": "google_ai",
    "openai_api": "openai",
    "openai": "openai",
}

EXACT_MAP: dict[str, str] = {
    # add exact OWUI-id -> letta-handle pins here as Grant ratifies them
    "gpt-4o": "openai/gpt-4o",  # ratified pin for the current real corpus
                                # (redundant with BARE_NAME_PROVIDERS today;
                                # pinned for explicitness)
}

# Bare model names that are CLOUD models, not local Ollama tags. Real OWUI
# exports (owui_export.json recon) carry direct-connection cloud models as
# bare names ("gpt-4o") — mapping those to ollama/ would be silently wrong.
# Matched by prefix, first match wins. Anything bare and unmatched is still
# treated as a local Ollama tag (the OWUI default-connection shape).
BARE_NAME_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("chatgpt-", "openai"),
    ("gpt-", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("o4", "openai"),
    ("text-davinci", "openai"),
    ("claude-", "anthropic"),
    ("gemini-", "google_ai"),
)

# Inline reasoning OWUI embeds in assistant content; v1 policy: DROP reasoning.
# F-T5 (2026-10-11): two ways a block is known to be reasoning, either one
# enough — (a) Open WebUI's own mark, type="reasoning" among the <details>
# attributes, whatever the summary says ("Thought for 12 seconds",
# "Thinking…" on a reply cut off mid-thought, a localized or absent summary);
# (b) no such mark, but a summary that starts "Thought" or "Thinking" (older
# builds, other renderers). Any OTHER <details> block is kept: a reply's own
# collapsible section is the being's words.
_DETAILS_RE = re.compile(
    r"<details\b(?:"
    r"(?=[^>]*\btype\s*=\s*[\"']reasoning[\"'])[^>]*>"
    r"|[^>]*>\s*<summary>\s*(?:Thought|Thinking).*?</summary>"
    r").*?</details>\s*",
    re.DOTALL | re.IGNORECASE,
)
# Raw chain-of-thought tags some local models emit verbatim into content.
_THINK_RE = re.compile(
    r"<think(?:ing)?>.*?</think(?:ing)?>\s*",
    re.DOTALL | re.IGNORECASE,
)


def raw_model_id(value) -> str | None:
    """An OWUI node's model id as a string, or None when the export carries
    something that is not one (a number, a dict, an empty string). Every
    string operation on a model id goes through this first — a foreign export
    may hold any shape there, and a model id may not abort a parse."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def normalize_handle(owui_model, fallback: str,
                     extra_map: dict[str, str], unknowns: set[str]) -> str:
    """Map an OWUI model id to a valid Letta handle (spec §4 normalization).
    A model id that is not a readable string is reported as "(missing)" and
    resolves to the fallback handle — the same landing as a genuinely absent
    one, because neither says which model spoke."""
    m = raw_model_id(owui_model)
    if m is None:
        unknowns.add("(missing)")
        return fallback
    if m in extra_map:
        return extra_map[m]
    if m in EXACT_MAP:
        return EXACT_MAP[m]
    if "." in m:
        prefix, _, rest = m.partition(".")
        if prefix in PREFIX_MAP and rest:
            return f"{PREFIX_MAP[prefix]}/{rest}"
        # Not a known pipe prefix. Disambiguate a dotted bare tag/version
        # ("llama3.1:8b", "gpt-4.1") from an unknown pipe/function id
        # ("weird_pipe.custom-x", "gpt4o_gatekeeper_2_py.*") by the character
        # immediately after the first dot: a DIGIT means the dot is a version
        # separator → fall THROUGH to bare-name resolution on the WHOLE original
        # string (BARE_NAME_PROVIDERS, else ollama/<m>); a non-digit means an
        # unknown pipe → report the prefix + fall back.
        # Two accepted heuristic edges, both recoverable via an EXACT_MAP /
        # --handle-map pin (checked first): a real pipe whose model segment
        # starts with a digit (e.g. "somepipe.4o-mini") would misroute to
        # ollama/, and a dotted LOCAL tag with a letter after the dot (e.g.
        # "phi3.medium") would fall back + be reported.
        if not (rest and rest[0].isdigit()):
            unknowns.add(prefix)       # prefix only — never raw custom names
            return fallback
        # else: dotted version tag — fall through to bare-name resolution below.
    # Bare name: cloud models connected directly appear without a pipe prefix
    # ("gpt-4o") — route those to their provider, not to ollama/.
    low = m.lower()
    for prefix, provider in BARE_NAME_PROVIDERS:
        if low.startswith(prefix):
            return f"{provider}/{m}"
    # Bare tag => assume local Ollama model (the OWUI default-connection shape)
    return f"ollama/{m}"


# ---------------------------------------------------------------------------
# A message node's text (MOVE-IN-PATH-02 / -13).
#
# OWUI normally persists a reply's text in `content`, but a reply whose
# client-side final save never landed keeps its text ONLY in the
# server-persisted structured `output[]`. Reading `content` alone drops those
# turns as "empty" — Hearthline carries the same read-side fallback against a
# documented incident (2026-07-02). Newer OWUI builds also tolerate a
# LIST-shaped content ([{type: "text", text: ...}, {type: "image_url", ...}]),
# which the old string-only path could not read at all.
#
# Returns (text, source) where source is one of:
#   "content"       plain string content — the ordinary shape
#   "content_list"  the text parts of a list-shaped content, joined
#   "output"        recovered from output[*].content[*].text
#   "empty"         nothing to carry (a genuinely blank turn)
#   "malformed"     a shape this parser cannot read — counted, never fatal
#
# v1 content policy holds through the fallback: only an output item that is
# the assistant's OWN prose is read — an item with a role of its own must say
# "assistant", and its type must be message/text. Reasoning, tool results,
# system records and non-text blocks are skipped, so recovery never smuggles
# chain-of-thought, another actor's words, or attachments into the corpus.
# ---------------------------------------------------------------------------
_OUTPUT_PROSE_TYPES = ("message", "text")


def _output_item_is_prose(item: dict) -> bool:
    """True only for an output item this parser may read as the reply's own
    words. An item carrying a role must carry "assistant"; a tool, system or
    reasoning record is another actor's and is never the being's prose. An
    item with no type of its own is the ordinary message shape."""
    role = item.get("role")
    if role is not None and role != "assistant":
        return False
    return item.get("type", "message") in _OUTPUT_PROSE_TYPES


def _role_absent(node: dict) -> bool:
    """True when a node names no role at the top level at all — absent, null,
    or blank. A node that states some OTHER role has named one; it is not
    absent, and nothing may fill it in."""
    role = node.get("role")
    return role is None or not (isinstance(role, str) and role.strip())


def _output_role(node: dict) -> str | None:
    """The role an output[] carries when the node itself has no top-level one
    (MOVE-IN-PATH-02: OWUI writes the structured reply before the client-side
    save that stamps the row). Only an explicit user/assistant role on an
    output item is read; a tool or system item never lends its role, and never
    stands in for a missing one."""
    out = node.get("output")
    if not isinstance(out, list):
        return None
    for item in out:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role in ("user", "assistant"):
            return role
    return None


def node_role_and_text(node) -> tuple[str | None, str, str]:
    """The ONE reader of a message node's role AND text, shared by the parse
    and by --precheck so the two can never disagree about which rows carry.

    Returns (role, text, source): role is "user"/"assistant" or None when this
    node names no role either at the top level or in its output items — the
    caller counts a None as a dropped_role. text/source are `_node_text`'s.

    Inference runs ONLY when the top level names no role at all. A row that
    says "system" (or any other role) means it: an output item may fill a gap,
    never overrule a role the export actually stated.

    And inference READS a role; it never guesses one. A node with no role
    anywhere — none at the top level, none on any output item — is a drop even
    when its output holds perfectly readable prose, because naming a speaker
    the export never named would put words the Hearth cannot attribute into a
    being's history. That refusal is deliberate, and it is not silent:
    --precheck counts those rows as `unattributed_output_nodes`, so a corpus
    shaped that way shows up at pre-flight rather than in the drop tally."""
    if not isinstance(node, dict):
        return None, "", "malformed"
    role = node.get("role")
    if role in ("user", "assistant"):
        pass
    elif _role_absent(node):
        role = _output_role(node)      # absent/blank role — read the output
    else:
        role = None                    # an explicit other role: a drop
    text, source = _node_text(node)
    return role, text, source


def _node_text(node) -> tuple[str, str]:
    if not isinstance(node, dict):
        return "", "malformed"

    malformed = False
    content = node.get("content")
    if isinstance(content, str):
        if content.strip():
            return content, "content"
    elif isinstance(content, list):
        parts = [p["text"] for p in content
                 if isinstance(p, dict) and p.get("type", "text") == "text"
                 and isinstance(p.get("text"), str) and p["text"].strip()]
        if parts:
            return "\n\n".join(parts), "content_list"
    elif content is not None:
        malformed = True       # dict / number / bool — not a readable content

    out = node.get("output")
    if isinstance(out, list):
        parts = []
        for item in out:
            if not isinstance(item, dict):
                malformed = True
                continue
            if not _output_item_is_prose(item):
                # reasoning / tool / system record — dropped by policy, never
                # read as the being's words
                continue
            blocks = item.get("content")
            if isinstance(blocks, str):
                # An output item may hold its text directly, not in blocks.
                # That is a shape this parser CAN read: recover it rather than
                # counting a real reply as malformed and losing it.
                if blocks.strip():
                    parts.append(blocks)
                continue
            if not isinstance(blocks, list):
                if blocks is not None:
                    malformed = True
                continue
            for block in blocks:
                if not isinstance(block, dict):
                    malformed = True
                    continue
                if block.get("type", "text") != "text":
                    continue   # image / tool-result block — dropped by policy
                t = block.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t)
        if parts:
            return "\n\n".join(parts), "output"
    elif out is not None:
        malformed = True

    return "", ("malformed" if malformed else "empty")


def _entry_title(entry, default: str = "Untitled") -> str:
    """A chat entry's human-readable title, as a string. A foreign export can
    carry an entry that is not a dict, or a title that is not a string; neither
    is a title this parser can read, and neither may abort a run. The one
    reader is shared by the parse, the --chats selector and the stage-1
    listing, so all three survive the same shapes."""
    if not isinstance(entry, dict):
        return default
    raw = entry.get("title")
    if not (isinstance(raw, str) and raw.strip()):
        chat = entry.get("chat")
        raw = chat.get("title") if isinstance(chat, dict) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else default


def clean_text(role: str, text: str) -> str:
    """Apply v1 content cleaning: strip inline reasoning blocks from assistant
    turns (the OWUI rendering of chain-of-thought, plus raw think-tags some
    local models emit); collapse leftover space. A non-string content is not
    text this parser can clean — it is normalized to empty by _node_text and
    guarded here so no caller can abort a parse on one bad node."""
    if not isinstance(text, str):
        return ""
    if role == "assistant":
        text = _DETAILS_RE.sub("", text)
        text = _THINK_RE.sub("", text)
    return text.strip()


def epoch_to_iso(ts: float | int | None) -> str | None:
    """A node's timestamp as a UTC ISO string, or None when there isn't one
    this parser can read — a foreign export may carry a string, a null, or a
    number outside the platform's range, and none of those may abort a run:
    the caller counts them as dropped_no_ts. The narrow guard is on the
    conversion alone, not the parse.

    Always UTC (+00:00). precheck's overlap flag compares these as plain
    strings, which is chronological only because of that; P11 pins it."""
    if ts is None or isinstance(ts, bool):
        return None
    try:
        ts = float(ts)
        if ts > 1e12:      # millisecond epoch (some OWUI builds) → seconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _node_id(value) -> str | None:
    """A node reference as something that can key `messages` and go in a
    visited set, or None. An `id`, `parentId` or child id may hold any shape
    in a foreign export, and an unhashable one (a list, a dict) would abort a
    membership test — so every reference is normalized here first."""
    return value if isinstance(value, str) else None


def _ts_order(node: dict) -> float:
    """A root node's timestamp as a sort key. A foreign export mixes numeric
    and string timestamps in one file, and `sorted` cannot compare those, so
    every stamp is coerced with the same float() epoch_to_iso uses: a numeric
    STRING is a stamp this parser reads happily elsewhere, and it sorts by its
    value here too rather than collapsing to 0.0 and handing the de-fork
    whichever root the export happened to write first. A stamp float() cannot
    read sorts as 0.0 — earliest — rather than aborting the de-fork.

    This is an ordering key only. It does not rescale a millisecond stamp the
    way epoch_to_iso does, and it says nothing about whether a turn carries:
    a turn whose stamp epoch_to_iso cannot read is still dropped there."""
    ts = node.get("timestamp") if isinstance(node, dict) else None
    if isinstance(ts, bool):
        return 0.0
    try:
        return float(ts)
    except (TypeError, ValueError, OverflowError):
        return 0.0


# ---------------------------------------------------------------------------
# De-fork: walk history.currentId back via parentId (active leaf path).
# Fallback when currentId is missing/broken: forward walk from root taking
# the first child at each branch (Tool05's canonical-path behavior).
#
# Every id read out of the export is normalized by _node_id before it is used
# as a key or put in a set, and childrenIds is normalized to a list before it
# is iterated: a foreign export can carry any shape in any of those fields,
# and none of them may end a run. Cycle guards are keyed on `messages` keys,
# which always exist — never on a node's self-reported `id`, which may not.
# ---------------------------------------------------------------------------
def active_path(history: dict) -> tuple[list[dict], int]:
    msgs = history.get("messages", {}) or {}
    if not isinstance(msgs, dict):    # foreign shape — nothing walkable
        return [], 0
    current = _node_id(history.get("currentId"))
    path: list[dict] = []

    # A node that is not a dict cannot be walked through; it is kept on the
    # path so convert_chat counts it as a categorized malformed drop rather
    # than crashing the whole run on one bad node.
    if current and current in msgs:
        node_id = current
        seen = set()
        while node_id and node_id in msgs and node_id not in seen:
            seen.add(node_id)
            node = msgs[node_id]
            path.append(node)
            if not isinstance(node, dict):
                break
            node_id = _node_id(node.get("parentId"))
        path.reverse()
    else:
        # The visited set is keyed on the `messages` KEY each node was reached
        # by, never on the node's self-reported `id`: a node carrying no `id`
        # of its own would never enter the set, and an id-less cycle would then
        # walk the same node onto the path twice — a duplicated turn in a
        # being's arriving history. Every key used here exists by construction
        # (it is a dict key, or a child id already checked against `msgs`). The
        # length bound is a belt-and-braces backstop, not the cycle guard.
        roots = [(k, m) for k, m in msgs.items()
                 if isinstance(m, dict) and not m.get("parentId")]
        roots.sort(key=lambda kv: _ts_order(kv[1]))
        nid, node = roots[0] if roots else (None, None)
        seen: set = set()
        while node is not None and len(path) < len(msgs):
            if nid in seen:
                break
            seen.add(nid)
            path.append(node)
            if not isinstance(node, dict):
                break
            kids = node.get("childrenIds")
            kids = kids if isinstance(kids, list) else []
            children = [c for c in (_node_id(k) for k in kids)
                        if c is not None and c in msgs]
            if not children:
                break
            nid = children[0]
            node = msgs[nid]

    branches_skipped = max(0, len(msgs) - len(path))
    return path, branches_skipped


# ---------------------------------------------------------------------------
# Per-message v1 policy (spec §4 table): keep user/assistant text; drop
# system, tool, reasoning, code/exec, browsing, attachments, errors, empties.
# OWUI exports carry most of these as roles or embedded content; anything not
# user/assistant is dropped and counted. Role and text both come from
# node_role_and_text — the one reader --precheck uses too.
# ---------------------------------------------------------------------------
def convert_chat(chat_entry: dict, fallback: str, extra_map: dict[str, str],
                 stats: dict, unknowns: set[str], model_track: dict,
                 oversize_chars: int = 8000) -> tuple[list[dict], dict]:
    # Foreign export file. The fields this parse reads — entry, chat, history,
    # messages, the node ids it walks, role, content, output, timestamp, model
    # and files — are type-normalized before they are used for membership,
    # sorting, iteration, len or a string op, so an unreadable one is a
    # normalized value or a counted drop rather than a dead run. That is a
    # named list, not a promise about every key an export might ever hold.
    if not isinstance(chat_entry, dict):
        stats["dropped_malformed"] += 1
        return [], {"title": "(unreadable chat entry)", "turns_kept": 0,
                    "branches_skipped": 0, "first_ts": None, "last_ts": None}
    chat = chat_entry.get("chat", {}) or {}
    chat = chat if isinstance(chat, dict) else {}
    title = _entry_title(chat_entry)
    history = chat.get("history", {}) or {}
    history = history if isinstance(history, dict) else {}

    if history.get("messages"):
        path, skipped = active_path(history)
    else:
        # Older / minimal exports: no history tree, only the flat ordered
        # chat.messages list (already the active path; no branches to skip).
        flat = chat.get("messages")
        path = [m for m in flat if isinstance(m, dict)] \
            if isinstance(flat, list) else []
        skipped = 0
        if path:
            stats["flat_list_chats"] += 1
    stats["branches_skipped"] += skipped

    turns: list[dict] = []
    first_ts: str | None = None
    last_ts: str | None = None
    for node in path:
        if not isinstance(node, dict):
            stats["dropped_malformed"] += 1
            continue
        role, raw_text, text_source = node_role_and_text(node)
        if role is None:
            stats["dropped_role"] += 1
            continue
        # Real-data telemetry (counts only — never content):
        files = node.get("files")
        if isinstance(files, (list, dict)):
            stats["attachments_dropped"] += len(files)
        elif files:
            # A files field that is neither list nor dict cannot be counted
            # item by item; it is still one attachment this parse dropped.
            stats["attachments_dropped"] += 1
        if node.get("sources") or node.get("citations"):
            stats["turns_with_citations"] += 1
        if node.get("originalContent") and \
                node.get("originalContent") != node.get("content"):
            stats["edited_in_place"] += 1
        if node.get("error"):
            stats["turns_with_error_flag"] += 1
        if text_source == "malformed":
            stats["dropped_malformed"] += 1
            continue
        text = clean_text(role, raw_text)
        if not text:
            stats["dropped_empty"] += 1
            continue
        ts = epoch_to_iso(node.get("timestamp"))
        if ts is None:
            stats["dropped_no_ts"] += 1
            continue
        # Where the text came from, so the telemetry says what happened: a
        # turn rescued from output[] is NOT a drop, and must not read as one.
        # Counted only past every drop gate above, so a turn can never be BOTH
        # a recovery and a drop — the console shows those two tiles together.
        if text_source == "output":
            stats["recovered_from_output"] += 1
        elif text_source == "content_list":
            stats["list_shaped_content"] += 1
        if len(text) > oversize_chars:
            stats["oversize_turns"] += 1
        if role == "assistant" and "<details" in text.lower():
            # An inner or missing closer leaves the block in. Count it; do
            # not change the strip. The card says so when the count is not zero.
            stats["details_left"] += 1
        if role == "assistant":
            # Always a string: the handle table is sorted by this key, and a
            # numeric id beside a string one would abort that sort.
            raw_id = raw_model_id(node.get("model")) or "(missing)"
            model = normalize_handle(node.get("model"), fallback,
                                     extra_map, unknowns)
            # Retain the raw OWUI id (config, not corpus) so the console can
            # show what each id resolved to and pin the strays. fell_back marks
            # a turn that landed on the fallback handle (unknown-prefix /
            # (missing) / dotted-letter edge all return the fallback).
            entry = model_track.setdefault(
                raw_id, {"raw_id": raw_id, "resolved_handle": model,
                         "turns": 0, "fell_back": model == fallback})
            entry["turns"] += 1
        else:
            model = None
        turns.append({
            "role": role,
            "text": text,
            "ts": ts,
            "source_conv": title,      # human-readable marker, never a raw id
            "source_model": model,
        })
        first_ts = first_ts or ts
        last_ts = ts
        stats["kept"] += 1
    chat_stat = {
        "title": title,
        "turns_kept": len(turns),
        "branches_skipped": skipped,
        "first_ts": first_ts,
        "last_ts": last_ts,
    }
    return turns, chat_stat


def chat_matches(entry: dict, idx: int, selector: list[str] | None) -> bool:
    """--chats selector: comma list of 1-based indices and/or case-insensitive
    title substrings. None/empty = include all."""
    if not selector:
        return True
    # An entry this parser cannot read is not excluded here: it is let through
    # to convert_chat, which counts it as the one malformed drop it is. The
    # selector is not a place a run may die (MOVE-IN-PATH-13).
    if not isinstance(entry, dict):
        return True
    title = _entry_title(entry, default="").lower()
    for sel in selector:
        s = sel.strip()
        if not s:
            continue
        if s.isdigit() and int(s) == idx + 1:
            return True
        if not s.isdigit() and s.lower() in title:
            return True
    return False


def build_intermediate(export: list[dict], being: str, export_label: str,
                       window: int, remainder: str, fallback: str,
                       extra_map: dict[str, str],
                       memory_blocks: dict[str, str],
                       chats_selector: list[str] | None = None,
                       oversize_chars: int = 8000,
                       extracted_at: str | None = None) -> tuple[dict, dict]:
    stats = {"chats": 0, "chats_skipped_by_filter": 0, "kept": 0,
             "branches_skipped": 0, "dropped_role": 0, "dropped_empty": 0,
             "dropped_no_ts": 0, "dropped_malformed": 0,
             "recovered_from_output": 0, "list_shaped_content": 0,
             "attachments_dropped": 0,
             "turns_with_citations": 0, "edited_in_place": 0,
             "turns_with_error_flag": 0, "oversize_turns": 0,
              "flat_list_chats": 0, "duplicate_titles": 0,
              "details_left": 0, "per_chat": []}
    unknowns: set[str] = set()
    model_track: dict = {}

    per_chat: list[list[dict]] = []
    for idx, entry in enumerate(export):
        if not chat_matches(entry, idx, chats_selector):
            stats["chats_skipped_by_filter"] += 1
            continue
        stats["chats"] += 1
        t, chat_stat = convert_chat(entry, fallback, extra_map, stats,
                                    unknowns, model_track, oversize_chars)
        stats["per_chat"].append(chat_stat)
        if t:
            per_chat.append(t)

    # Merge conversations chronologically by each chat's first-turn ts
    # (spec §4: single merged stream; source_conv changes are the inline
    # boundary markers — the back-end and any reader can see thread shifts).
    per_chat.sort(key=lambda t: t[0]["ts"])
    # F-T1: the title is a conversation's only identity downstream
    # (source_conv), so two chats with the SAME title read as one — no
    # boundary marker between them, one heading in the history package, and
    # nothing said. The later ones (by first turn) get "<title> ·2", "·3", …
    # — still a human-readable marker, never a raw id — and the report counts
    # them. A numbered name that happens to be another chat's real title is
    # skipped over.
    taken = {t[0]["source_conv"] for t in per_chat}
    seen: dict[str, int] = {}
    for chat_turns in per_chat:
        title = chat_turns[0]["source_conv"]
        n = seen.get(title, 0) + 1
        seen[title] = n
        if n == 1:
            continue
        label = f"{title} ·{n}"
        while label in taken:
            n += 1
            label = f"{title} ·{n}"
        seen[title] = n
        taken.add(label)
        for turn in chat_turns:
            turn["source_conv"] = label
        stats["duplicate_titles"] += 1
    turns = [turn for chat_turns in per_chat for turn in chat_turns]
    turns.sort(key=lambda t: t["ts"])   # global chronological guarantee
    # Gap-5 caveat (no behavior change): this is a SINGLE global turn-level sort.
    # Genuinely time-OVERLAPPING conversations interleave here (A/B/A/B), and the
    # back-end's boundary markers are user-turn-only — so an interleaved crossing
    # landing on an assistant turn shows no marker. Fine for our 1–2-conversation,
    # mostly-sequential corpus; revisit only for heavily concurrent histories.

    doc = {
        "being": being,
        "source": {
            "provider": "openwebui",
            "export": export_label,
            # When the parse STARTED (Kimi M5): an export that lands in the
            # station while the parse runs is newer than this, so the
            # "export added since the parse" check still names it.
            "extracted_at": (extracted_at
                             or datetime.now(timezone.utc).isoformat()),
        },
        "memory_blocks": {
            "persona": memory_blocks.get("persona", ""),
            "human": memory_blocks.get("human", ""),
            "self_state": memory_blocks.get("self_state", ""),
            "threads": memory_blocks.get("threads", ""),
        },
        "turns": turns,
        "window_policy": {
            "recent_in_context": clamp_window(window),
            "remainder": remainder,
        },
    }
    stats["unknown_model_prefixes"] = sorted(unknowns)
    # Per-distinct-id handle table for the console pinning surface: what each
    # raw OWUI model id resolved to, how many (kept) turns used it, and whether
    # it fell back. fallback_turn_count = turns that landed on the fallback.
    stats["model_handles"] = sorted(model_track.values(),
                                    key=lambda r: r["raw_id"])
    stats["fallback_turn_count"] = sum(
        r["turns"] for r in model_track.values() if r["fell_back"])
    stats["first_turn_ts"] = turns[0]["ts"] if turns else None
    stats["last_turn_ts"] = turns[-1]["ts"] if turns else None
    return doc, stats


# ---------------------------------------------------------------------------
# Self-test: tiny synthetic fixture with a deliberate branch (validation plan
# step 1). No real content; asserts de-fork, policy table, normalization,
# ordering, and schema validity.
# ---------------------------------------------------------------------------
def selftest() -> int:
    fixture = [{
        "title": "Synthetic A",
        "chat": {
            "title": "Synthetic A",
            "history": {
                "currentId": "m4",
                "messages": {
                    "m1": {"id": "m1", "parentId": None, "childrenIds": ["m2", "m2b"],
                           "role": "user", "content": "first question",
                           "timestamp": 1700000000},
                    "m2": {"id": "m2", "parentId": "m1", "childrenIds": ["m3"],
                           "role": "assistant", "model": "qwen3:32b",
                           "content": ("<details><summary>Thought (1s)</summary>"
                                       "\n> hidden\n</details>kept answer"),
                           "timestamp": 1700000010},
                    "m2b": {"id": "m2b", "parentId": "m1", "childrenIds": [],
                            "role": "assistant", "model": "qwen3:32b",
                            "content": "abandoned branch",
                            "timestamp": 1700000011},
                    "m3": {"id": "m3", "parentId": "m2", "childrenIds": ["m4"],
                           "role": "user", "content": "second question",
                           "timestamp": 1700000020},
                    "m4": {"id": "m4", "parentId": "m3", "childrenIds": [],
                           "role": "assistant",
                           "model": "claude_api.claude-sonnet-4-6",
                           "content": "second answer", "timestamp": 1700000030},
                },
            },
        },
    }, {
        "title": "Synthetic B (earlier)",
        "chat": {
            "title": "Synthetic B (earlier)",
            "history": {
                "currentId": "n2",
                "messages": {
                    "n1": {"id": "n1", "parentId": None, "childrenIds": ["n2"],
                           "role": "user", "content": "older chat",
                           "timestamp": 1600000000},
                    "n2": {"id": "n2", "parentId": "n1", "childrenIds": [],
                           "role": "assistant", "model": "weird_pipe.custom-x",
                           "content": "", "timestamp": 1600000005},
                },
            },
        },
    }, {
        "title": "Synthetic C (flat list, ms epoch, bare cloud name)",
        "chat": {
            "title": "Synthetic C (flat list, ms epoch, bare cloud name)",
            "history": {},
            "messages": [
                {"id": "p1", "parentId": None, "childrenIds": ["p2"],
                 "role": "user", "content": "flat question",
                 "timestamp": 1800000000000},          # ms epoch
                {"id": "p2", "parentId": "p1", "childrenIds": [],
                 "role": "assistant", "model": "gpt-4o",   # bare CLOUD name
                 "content": ("<think>raw cot</think>flat answer"),
                 "timestamp": 1800000000500,
                 "files": [{"type": "image"}],          # attachment dropped
                 "originalContent": "pre-edit text"},   # edited in place
            ],
        },
    }, {
        "title": "Synthetic D (fallback model)",
        "chat": {
            "title": "Synthetic D (fallback model)",
            "history": {
                "currentId": "d2",
                "messages": {
                    "d1": {"id": "d1", "parentId": None, "childrenIds": ["d2"],
                           "role": "user", "content": "question to a strange pipe",
                           "timestamp": 1750000000},
                    "d2": {"id": "d2", "parentId": "d1", "childrenIds": [],
                           "role": "assistant", "model": "weird_pipe.custom-x",
                           "content": "reply via an unknown pipe",
                           "timestamp": 1750000010},
                },
            },
        },
    }, {
        # MOVE-IN-PATH-02 / -13: the four node shapes the old content-only
        # read either lost or died on.
        "title": "Synthetic E (output-only, list content, malformed)",
        "chat": {
            "title": "Synthetic E (output-only, list content, malformed)",
            "history": {
                "currentId": "e6",
                "messages": {
                    "e1": {"id": "e1", "parentId": None, "childrenIds": ["e2"],
                           "role": "user", "content": "question one",
                           "timestamp": 1710000000},
                    # content never saved; the text is only in output[]
                    "e2": {"id": "e2", "parentId": "e1", "childrenIds": ["e3"],
                           "role": "assistant", "model": "qwen3:32b",
                           "content": "",
                           "output": [
                               {"type": "reasoning", "content": [
                                   {"type": "text",
                                    "text": "hidden reasoning"}]},
                               {"type": "message", "content": [
                                   {"type": "text",
                                    "text": "recovered answer"},
                                   {"type": "image_url", "image_url": {
                                       "url": "https://example.invalid/x.png"}},
                               ]},
                           ],
                           "timestamp": 1710000010},
                    # list-shaped content with a non-text part
                    "e3": {"id": "e3", "parentId": "e2", "childrenIds": ["e4"],
                           "role": "user",
                           "content": [
                               {"type": "text", "text": "list-shaped question"},
                               {"type": "image_url", "image_url": {
                                   "url": "https://example.invalid/y.png"}},
                           ],
                           "timestamp": 1710000020},
                    # output carries reasoning ONLY — still an empty turn
                    "e4": {"id": "e4", "parentId": "e3", "childrenIds": ["e5"],
                           "role": "assistant", "model": "qwen3:32b",
                           "content": "",
                           "output": [{"type": "reasoning", "content": [
                               {"type": "text", "text": "only thinking"}]}],
                           "timestamp": 1710000030},
                    # malformed: content is a dict, no output to recover from
                    "e5": {"id": "e5", "parentId": "e4", "childrenIds": ["e6"],
                           "role": "assistant", "model": "qwen3:32b",
                           "content": {"type": "text", "text": "unreadable"},
                           "timestamp": 1710000040},
                    "e6": {"id": "e6", "parentId": "e5", "childrenIds": [],
                           "role": "assistant", "model": "qwen3:32b",
                           "content": "closing answer",
                           "timestamp": 1710000050},
                },
            },
        },
    }]

    doc, stats = build_intermediate(
        fixture, being="selftest", export_label="synthetic-fixture",
        window=30, remainder="present-not-in-context",
        fallback=DEFAULT_FALLBACK_HANDLE, extra_map={},
        memory_blocks={})

    failures = []
    if stats["branches_skipped"] != 1:
        failures.append(f"branches_skipped={stats['branches_skipped']} (want 1)")
    if stats["dropped_empty"] != 2:
        failures.append(f"dropped_empty={stats['dropped_empty']} (want 2: "
                        "one blank turn, one reasoning-only output)")
    texts = [t["text"] for t in doc["turns"]]
    if "abandoned branch" in texts:
        failures.append("abandoned branch leaked through de-fork")
    if any("hidden" in t or "<details>" in t for t in texts):
        failures.append("reasoning block not stripped")
    if any("raw cot" in t or "<think>" in t for t in texts):
        failures.append("raw think-tag not stripped")
    if doc["turns"][0]["source_conv"] != "Synthetic B (earlier)":
        failures.append("conversation merge not chronological")
    models = [t["source_model"] for t in doc["turns"] if t["role"] == "assistant"]
    if "ollama/qwen3:32b" not in models:
        failures.append("bare tag not mapped to ollama/ handle")
    if "anthropic/claude-sonnet-4-6" not in models:
        failures.append("claude_api prefix not mapped")
    if "openai/gpt-4o" not in models:
        failures.append("bare cloud name not mapped to its provider")
    # Per-id handle table (console pinning backend): raw id retained, resolved
    # handle, turn count, fell_back flag + fallback_turn_count.
    mh = {r["raw_id"]: r for r in stats.get("model_handles", [])}
    if (mh.get("qwen3:32b", {}).get("resolved_handle") != "ollama/qwen3:32b"
            or mh.get("qwen3:32b", {}).get("fell_back")):
        failures.append("model_handles: qwen3:32b row wrong")
    if mh.get("gpt-4o", {}).get("resolved_handle") != "openai/gpt-4o":
        failures.append("model_handles: gpt-4o not resolved to its provider")
    _wp = mh.get("weird_pipe.custom-x", {})
    if not (_wp.get("fell_back")
            and _wp.get("resolved_handle") == DEFAULT_FALLBACK_HANDLE):
        failures.append("model_handles: weird_pipe.custom-x not flagged "
                        "fell_back to the fallback handle")
    if stats.get("fallback_turn_count") != 1:
        failures.append(
            f"fallback_turn_count={stats.get('fallback_turn_count')} (want 1)")
    # Direct normalize_handle unit checks — dotted version-tag vs pipe-prefix
    # disambiguation (Fix 2) + the ratified EXACT_MAP pin. Locks old behavior
    # and the new dotted-tag resolution; covers the accepted reported-fallback
    # edge (phi3.medium) too.
    _u: set[str] = set()
    _cases = {
        "llama3.1:8b": "ollama/llama3.1:8b",          # dotted local version tag
        "gpt-4.1": "openai/gpt-4.1",                   # dotted bare cloud version
        "qwen3:32b": "ollama/qwen3:32b",              # bare local tag (unchanged)
        "claude-sonnet": "anthropic/claude-sonnet",    # bare cloud prefix
        "gpt-4o": "openai/gpt-4o",                     # EXACT_MAP ratified pin
        "claude_api.claude-sonnet-4-6":
            "anthropic/claude-sonnet-4-6",            # known pipe prefix
    }
    for _src, _want in _cases.items():
        _got = normalize_handle(_src, DEFAULT_FALLBACK_HANDLE, {}, _u)
        if _got != _want:
            failures.append(f"normalize_handle({_src!r}) != {_want!r}")
    # Unknown pipe + dotted-letter local tag must BOTH fall back AND report.
    _ur: set[str] = set()
    for _src, _pref in (("weird_pipe.custom-x", "weird_pipe"),
                        ("phi3.medium", "phi3")):
        _got = normalize_handle(_src, DEFAULT_FALLBACK_HANDLE, {}, _ur)
        if _got != DEFAULT_FALLBACK_HANDLE:
            failures.append(f"normalize_handle({_src!r}) should fall back")
        if _pref not in _ur:
            failures.append(
                f"normalize_handle({_src!r}) prefix {_pref!r} not reported")
    if "flat answer" not in texts:
        failures.append("flat-list chat (no history tree) not parsed")
    if stats["flat_list_chats"] != 1:
        failures.append("flat_list_chats telemetry wrong")
    if stats["attachments_dropped"] != 1:
        failures.append("attachments telemetry wrong")
    if stats["edited_in_place"] != 1:
        failures.append("edited-in-place telemetry wrong")
    ms_turns = [t for t in doc["turns"] if t["text"] == "flat question"]
    if not ms_turns or not ms_turns[0]["ts"].startswith("2027-"):
        failures.append("millisecond epoch not normalized to seconds")
    # ── MOVE-IN-PATH-02 / -13: output-only, list-shaped and malformed nodes ──
    if "recovered answer" not in texts:
        failures.append("a turn whose text lives only in output[] was dropped")
    if stats["recovered_from_output"] != 1:
        failures.append(f"recovered_from_output="
                        f"{stats['recovered_from_output']} (want 1)")
    if "list-shaped question" not in texts:
        failures.append("list-shaped content not read")
    if stats["list_shaped_content"] != 1:
        failures.append(f"list_shaped_content="
                        f"{stats['list_shaped_content']} (want 1)")
    if stats["dropped_malformed"] != 1:
        failures.append(f"dropped_malformed={stats['dropped_malformed']} "
                        "(want 1) — an unreadable node must be a counted drop")
    if "closing answer" not in texts:
        failures.append("a malformed node aborted the rest of its chat")
    if any("hidden reasoning" in t or "only thinking" in t for t in texts):
        failures.append("reasoning recovered from output[] — v1 policy broken")
    if any("example.invalid" in t for t in texts):
        failures.append("a non-text part leaked into the corpus")
    # _node_text unit checks — the shapes, and their source labels.
    _nt_cases = [
        ({"content": "plain"}, ("plain", "content")),
        ({"content": "   "}, ("", "empty")),
        ({"content": None}, ("", "empty")),
        ({"content": [{"type": "text", "text": "a"},
                      {"type": "text", "text": "b"}], },
         ("a\n\nb", "content_list")),
        ({"content": [{"type": "image_url", "image_url": {}}]},
         ("", "empty")),
        ({"content": "", "output": [{"content": [
            {"type": "text", "text": "out"}]}]}, ("out", "output")),
        ({"content": "", "output": [{"type": "reasoning", "content": [
            {"type": "text", "text": "cot"}]}]}, ("", "empty")),
        ({"content": 7}, ("", "malformed")),
        ({"content": {"a": 1}}, ("", "malformed")),
        ({"content": "", "output": "not-a-list"}, ("", "malformed")),
        ("not-a-node", ("", "malformed")),
    ]
    for _node, _want in _nt_cases:
        if _node_text(_node) != _want:
            failures.append(f"_node_text: {_node_text(_node)!r} != {_want!r}")
    if clean_text("user", ["not", "a", "string"]) != "":
        failures.append("clean_text does not survive a non-string content")
    # node_role_and_text — the shared reader: a missing top-level role is taken
    # from an assistant output item, and never from a tool/system one.
    _rt_cases = [
        ({"role": "assistant", "content": "x"}, ("assistant", "x", "content")),
        ({"output": [{"role": "assistant", "type": "message",
                      "content": "y"}]}, ("assistant", "y", "output")),
        ({"output": [{"role": "tool", "type": "message",
                      "content": "z"}]}, (None, "", "empty")),
        ({"role": "system", "content": "s"}, (None, "s", "content")),
        # an explicit role is never overruled by an output item
        ({"role": "system", "output": [{"role": "assistant",
                                        "content": "sys"}]},
         (None, "sys", "output")),
    ]
    for _node, _want in _rt_cases:
        if node_role_and_text(_node) != _want:
            failures.append(
                f"node_role_and_text: {node_role_and_text(_node)!r} "
                f"!= {_want!r}")
    # ── --precheck: counts only, and the K12 overlap flag ────────────────────
    pre = precheck(fixture)
    if pre["content_empty_with_output"] != 1:
        failures.append("precheck: output-only count wrong")
    if pre["list_shaped_content"] != 1 or pre["malformed_nodes"] != 1:
        failures.append("precheck: list-shaped / malformed counts wrong")
    if pre["assistant_nodes"] != 9:
        failures.append(f"precheck: assistant_nodes={pre['assistant_nodes']} "
                        "(want 9)")
    if len(pre["per_chat"]) != 5 or pre["per_chat"][0]["index"] != 1:
        failures.append("precheck: per-chat rows wrong")
    if any("title" in r for r in pre["per_chat"]):
        failures.append("precheck leaked a chat title — counts only (AGENTS §2)")
    _pre_blob = json.dumps(pre)
    if any(s in _pre_blob for s in ("Synthetic", "answer", "question")):
        failures.append("precheck leaked content or a title into its report")
    if pre["overlapping_chats"] != 0:
        failures.append("precheck: non-overlapping fixture flagged as overlap")
    _overlap_fixture = [
        {"title": "one", "chat": {"history": {"currentId": "x2", "messages": {
            "x1": {"id": "x1", "parentId": None, "childrenIds": ["x2"],
                   "role": "user", "content": "a", "timestamp": 1700000000},
            "x2": {"id": "x2", "parentId": "x1", "childrenIds": [],
                   "role": "assistant", "content": "b",
                   "timestamp": 1700100000}}}}},
        {"title": "two", "chat": {"history": {"currentId": "y2", "messages": {
            "y1": {"id": "y1", "parentId": None, "childrenIds": ["y2"],
                   "role": "user", "content": "c", "timestamp": 1700050000},
            "y2": {"id": "y2", "parentId": "y1", "childrenIds": [],
                   "role": "assistant", "content": "d",
                   "timestamp": 1700200000}}}}},
    ]
    _ov = precheck(_overlap_fixture)
    if _ov["overlapping_chats"] != 2 or _ov["per_chat"][0]["overlaps"] != [2]:
        failures.append("precheck: overlapping date ranges not flagged (K12)")
    # --chats selector behaves
    doc_f, stats_f = build_intermediate(
        fixture, being="selftest", export_label="synthetic-fixture",
        window=30, remainder="present-not-in-context",
        fallback=DEFAULT_FALLBACK_HANDLE, extra_map={},
        memory_blocks={}, chats_selector=["Synthetic A"])
    if stats_f["chats"] != 1 or stats_f["chats_skipped_by_filter"] != 4:
        failures.append("--chats title filter wrong")
    errs = validate_intermediate(doc)
    if errs:
        failures.append(f"schema invalid: {errs}")

    # F-T5: the reasoning shapes Open WebUI writes, and what must be kept.
    for label, raw, want in (
        ("type=reasoning, 'Thought for N seconds'",
         '<details type="reasoning" done="true" duration="12">\n'
         '<summary>Thought for 12 seconds</summary>\n> hidden\n</details>\nkept',
         "kept"),
        ("type=reasoning, 'Thinking…' (cut off mid-thought)",
         '<details type="reasoning" done="false">\n<summary>Thinking…</summary>'
         '\n> hidden\n</details>\nkept', "kept"),
        ("type=reasoning, no summary at all",
         "<details done='true' type='reasoning'>\n> hidden\n</details>kept",
         "kept"),
        ("no type, summary 'Thinking'",
         "<details><summary>Thinking</summary>\n> hidden\n</details>kept",
         "kept"),
        ("no type, summary 'Thinking...' then a second block",
         "<details><summary>Thinking...</summary>hidden</details>kept"
         "<details type=\"reasoning\"><summary>x</summary>hidden</details>",
         "kept"),
        ("a reply's own collapsible section is kept whole",
         "before <details><summary>Recipe</summary>flour, water</details> after",
         "before <details><summary>Recipe</summary>flour, water</details> after"),
        ("another typed block is not reasoning",
         '<details type="code_interpreter"><summary>Analyzed</summary>x</details>ok',
         '<details type="code_interpreter"><summary>Analyzed</summary>x</details>ok'),
    ):
        got = clean_text("assistant", raw)
        if got != want:
            failures.append(f"reasoning strip ({label}): got {got!r}")
    if clean_text("user", "<details type=\"reasoning\">x</details>y") \
            != "<details type=\"reasoning\">x</details>y":
        failures.append("reasoning strip touched a user turn")

    # F-T1: chats sharing a title stay separate conversations.
    def _one(title, t0, text):
        return {"title": title, "chat": {"title": title, "history": {
            "currentId": "b", "messages": {
                "a": {"id": "a", "parentId": None, "childrenIds": ["b"],
                      "role": "user", "content": text, "timestamp": t0},
                "b": {"id": "b", "parentId": "a", "childrenIds": [],
                      "role": "assistant", "model": "qwen3:32b",
                      "content": "reply to " + text, "timestamp": t0 + 5}}}}}
    dup = [_one("New chat", 1700000300, "third"),
           _one("New chat", 1700000100, "first"),
           _one("New chat ·2", 1700000200, "second"),
           _one("Other", 1700000400, "fourth")]
    doc_d, stats_d = build_intermediate(
        dup, being="selftest", export_label="synthetic-fixture",
        window=30, remainder="present-not-in-context",
        fallback=DEFAULT_FALLBACK_HANDLE, extra_map={}, memory_blocks={})
    convs = [t["source_conv"] for t in doc_d["turns"] if t["role"] == "user"]
    if convs != ["New chat", "New chat ·2", "New chat ·3", "Other"]:
        failures.append(f"same-titled chats not kept apart: {convs}")
    if stats_d.get("duplicate_titles") != 1:
        failures.append(f"duplicate_titles={stats_d.get('duplicate_titles')} (want 1)")
    if stats.get("duplicate_titles") != 0:
        failures.append("duplicate_titles counted where no title repeats")
    if validate_intermediate(doc_d):
        failures.append("numbered conversation names fail the schema")

    if failures:
        print("SELFTEST FAIL")
        for f in failures:
            print(" -", f)
        return 1
    print("SELFTEST PASS — de-fork, policy table, normalization, merge "
          "order, real-data robustness, chat filter, schema: all green")
    return 0


def list_chats(export: list[dict]) -> list[dict]:
    """Counts-only per-chat listing (title, message count, branch points,
    date range) so the operator can choose chats before a parse. Titles are
    human-readable labels, never raw ids."""
    rows: list[dict] = []
    for idx, entry in enumerate(export):
        # Same foreign-shape floor as the parse: this listing is stage 1 of the
        # runbook, so it must survive everything convert_chat survives.
        title = _entry_title(entry)
        chat = entry.get("chat") if isinstance(entry, dict) else None
        chat = chat if isinstance(chat, dict) else {}
        history = chat.get("history")
        history = history if isinstance(history, dict) else {}
        msgs = history.get("messages")
        msgs = msgs if isinstance(msgs, dict) else {}
        if msgs:
            n = len(msgs)
            nodes = [m for m in msgs.values() if isinstance(m, dict)]
            branch_points = sum(
                1 for m in nodes
                if isinstance(m.get("childrenIds"), list)
                and len(m["childrenIds"]) > 1)
        else:
            flat = chat.get("messages")
            flat = flat if isinstance(flat, list) else []
            n = len(flat)
            nodes = [m for m in flat if isinstance(m, dict)]
            branch_points = 0
        # Only numeric timestamps: a mixed list would abort min()/max().
        ts_vals = [m["timestamp"] for m in nodes
                   if isinstance(m.get("timestamp"), (int, float))]
        rows.append({
            "index": idx + 1,
            "title": title,
            "messages": n,
            "branch_points": branch_points,
            "first_ts": epoch_to_iso(min(ts_vals)) if ts_vals else None,
            "last_ts": epoch_to_iso(max(ts_vals)) if ts_vals else None,
        })
    return rows


# ---------------------------------------------------------------------------
# --precheck: a counts-only pre-flight over a raw export, run BEFORE the parse
# (MOVE_IN_RUNBOOK §3). It answers the two questions the parse telemetry can
# only answer afterwards — how many assistant turns keep their text solely in
# output[] (MOVE-IN-PATH-02), and whether any node carries a shape this parser
# cannot read (MOVE-IN-PATH-13) — plus each chat's span, flagging overlapping
# chats (K12: time-overlapping conversations interleave turn-by-turn in the
# merged stream, and the back-end's boundary markers are user-turn-only).
#
# Counts only, by construction: no message text and no chat titles are printed
# or returned; a chat is named by its 1-based index alone.
#
# These counts are a deliberate UPPER BOUND on what a parse will report: they
# cover the whole file (there is no --chats selector here) and are taken before
# the content and timestamp filters the parse applies. So the parse's
# "recovered from output" is at most this number — the runbook's checklist row
# says so, and names the two ordinary reasons it can be lower.
# ---------------------------------------------------------------------------
def precheck(export: list[dict]) -> dict:
    rows: list[dict] = []
    assistant_nodes = 0
    recovered = 0
    list_shaped = 0
    malformed = 0
    unattributed = 0

    for idx, entry in enumerate(export):
        if not isinstance(entry, dict):
            malformed += 1
            rows.append({"index": idx + 1, "turns": 0, "first_ts": None,
                         "last_ts": None, "overlaps": []})
            continue
        chat = entry.get("chat", {}) or {}
        chat = chat if isinstance(chat, dict) else {}
        history = chat.get("history", {}) or {}
        history = history if isinstance(history, dict) else {}
        if history.get("messages"):
            path, _ = active_path(history)
        else:
            flat = chat.get("messages")
            path = flat if isinstance(flat, list) else []

        turns = 0
        first_ts: str | None = None
        last_ts: str | None = None
        for node in path:
            if not isinstance(node, dict):
                malformed += 1
                continue
            role, raw_text, source = node_role_and_text(node)
            if role is None:
                # A row that names no role ANYWHERE but still holds readable
                # prose in its output: node_role_and_text refuses to guess its
                # speaker, so it is counted here rather than surfacing only as
                # a dropped_role once the parse has already run.
                if (_role_absent(node) and source == "output"
                        and clean_text("assistant", raw_text)):
                    unattributed += 1
                continue
            if role == "assistant":
                assistant_nodes += 1
            if source == "malformed":
                malformed += 1
                continue
            if source == "output":
                recovered += 1
            elif source == "content_list":
                list_shaped += 1
            if not clean_text(role, raw_text):
                continue
            ts = epoch_to_iso(node.get("timestamp"))
            if ts is None:
                continue
            turns += 1
            first_ts = first_ts or ts
            last_ts = ts
        rows.append({"index": idx + 1, "turns": turns, "first_ts": first_ts,
                     "last_ts": last_ts, "overlaps": []})

    # Overlap flag (K12). All timestamps are UTC isoformat, so string
    # comparison is chronological.
    dated = [r for r in rows if r["first_ts"] and r["last_ts"]]
    for a in dated:
        for b in dated:
            if a is b:
                continue
            if a["first_ts"] <= b["last_ts"] and b["first_ts"] <= a["last_ts"]:
                a["overlaps"].append(b["index"])

    return {
        "provider": "openwebui",
        "chats": len(rows),
        "assistant_nodes": assistant_nodes,
        "content_empty_with_output": recovered,
        "list_shaped_content": list_shaped,
        "malformed_nodes": malformed,
        "unattributed_output_nodes": unattributed,
        "overlapping_chats": sum(1 for r in rows if r["overlaps"]),
        "per_chat": rows,
    }


def overlap_count(export: list[dict],
                  chats_selector: list[str] | None = None) -> int:
    """How many chats in this parse overlap in time, by whole-chat date range.

    The existing precheck count. A --chats subset is counted over the chats
    this parse actually carries, so a one-at-a-time carry is not warned about
    chats it left out. The card parses every chat, so it sees the whole file.
    """
    counted = export
    if chats_selector:
        counted = [e for i, e in enumerate(export)
                   if chat_matches(e, i, chats_selector)]
    return precheck(counted)["overlapping_chats"]


def print_precheck(pre: dict) -> None:
    print("frontend_owui --precheck: counts only "
          "(no message text, no chat titles)")
    print(f"  chats                        : {pre['chats']}")
    print(f"  assistant nodes              : {pre['assistant_nodes']}")
    print(f"  text only in output[]        : "
          f"{pre['content_empty_with_output']}")
    print(f"  list-shaped content          : {pre['list_shaped_content']}")
    print(f"  malformed nodes              : {pre['malformed_nodes']}")
    print(f"  output prose, speaker unnamed: "
          f"{pre['unattributed_output_nodes']}")
    print("  per chat (index · turns · first -> last):")
    for r in pre["per_chat"]:
        flag = ("   OVERLAPS " + ", ".join(str(i) for i in r["overlaps"])
                if r["overlaps"] else "")
        print(f"    [{r['index']:>3}] {r['turns']:>5} turns  "
              f"{(r['first_ts'] or '?')[:10]} -> "
              f"{(r['last_ts'] or '?')[:10]}{flag}")
    if pre["overlapping_chats"]:
        print(f"  NOTE: {pre['overlapping_chats']} chat(s) overlap in time — "
              "overlapping conversations interleave")
        print("        turn-by-turn in the merged stream, and the back-end's "
              "boundary markers")
        print("        are user-turn-only. Consider --chats to carry them "
              "one at a time.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("export", nargs="?", help="OpenWebUI export JSON")
    ap.add_argument("--being", help="Being name for the intermediate")
    ap.add_argument("-o", "--out", help="Output intermediate JSON path")
    ap.add_argument("--window", type=int, default=30)
    ap.add_argument("--remainder", default="present-not-in-context",
                    choices=["present-not-in-context", "archival"])
    ap.add_argument("--fallback-handle", default=DEFAULT_FALLBACK_HANDLE)
    ap.add_argument("--handle-map", help="JSON file: {owui_model_id: handle}")
    ap.add_argument("--persona"); ap.add_argument("--human")
    ap.add_argument("--self-state"); ap.add_argument("--threads")
    ap.add_argument("--chats", help="comma list of 1-based indices and/or "
                    "title substrings; include only matching chats")
    ap.add_argument("--list-chats", action="store_true",
                    help="print a counts-only per-chat listing and exit")
    ap.add_argument("--precheck", metavar="EXPORT.json",
                    help="counts-only pre-flight over a raw export and exit: "
                         "assistant nodes, turns whose text lives only in "
                         "output[], list-shaped and malformed nodes, and each "
                         "chat's turn count / span with an overlap flag")
    ap.add_argument("--oversize-chars", type=int, default=8000,
                    help="telemetry threshold for oversize single turns")
    ap.add_argument("--report-json",
                    help="also write the counts-only report as JSON")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--parse-started-at",
                    help="ISO-8601 time with offset to record as the parse "
                         "time (the Threshold router passes the moment the "
                         "parse was asked for); default: when this run began")
    args = ap.parse_args()
    # Before the export is read — never the moment the parse finished.
    parse_started_at = (args.parse_started_at
                        or datetime.now(timezone.utc).isoformat())

    if args.selftest:
        return selftest()

    def load_export(path: str) -> list:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):     # single-chat export shape
            return [data]
        return data if isinstance(data, list) else []

    if args.precheck:
        pre = load_export(args.precheck)
        report = precheck(pre)
        if args.report_json:
            with open(args.report_json, "w", encoding="utf-8") as f:
                json.dump(report, f, ensure_ascii=False, indent=2)
        print_precheck(report)
        return 0

    if not args.export:
        ap.error("export is required (or use --selftest / --precheck)")

    export = load_export(args.export)

    if args.list_chats:
        rows = list_chats(export)
        out = {"provider": "openwebui", "chats": rows}
        if args.report_json:
            with open(args.report_json, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=2)
        for r in rows:
            print(f"  [{r['index']:>3}] {r['title'][:60]:<60} "
                  f"msgs {r['messages']:>4}  branches {r['branch_points']:>2}  "
                  f"{(r['first_ts'] or '?')[:10]} → {(r['last_ts'] or '?')[:10]}")
        return 0

    if not (args.being and args.out):
        ap.error("--being and -o are required for a parse")

    extra_map = {}
    if args.handle_map:
        with open(args.handle_map, encoding="utf-8") as f:
            extra_map = json.load(f)

    def read_opt(path: str | None) -> str:
        if not path:
            return ""
        with open(path, encoding="utf-8") as f:
            return f.read()

    memory_blocks = {
        "persona": read_opt(args.persona),
        "human": read_opt(args.human),
        "self_state": read_opt(args.self_state),
        "threads": read_opt(args.threads),
    }

    selector = args.chats.split(",") if args.chats else None

    doc, stats = build_intermediate(
        export, being=args.being,
        export_label=args.export.rsplit("/", 1)[-1],
        window=args.window, remainder=args.remainder,
        fallback=args.fallback_handle, extra_map=extra_map,
        memory_blocks=memory_blocks,
        chats_selector=selector, oversize_chars=args.oversize_chars,
        extracted_at=parse_started_at)

    errs = validate_intermediate(doc)
    if errs:
        print("INTERMEDIATE INVALID:")
        for e in errs:
            print(" -", e)
        return 1

    digest = write_json(args.out, doc)
    # The card's parse is this run. The overlap count rides in the report the
    # card reads, so the pause can say so before the crossing. Merge order is
    # unchanged.
    stats["overlapping_chats"] = overlap_count(export, selector)
    stats["intermediate_sha256"] = digest
    stats["window"] = doc["window_policy"]["recent_in_context"]
    stats["remainder"] = doc["window_policy"]["remainder"]
    stats["being"] = doc["being"]
    stats["provider"] = "openwebui"

    if args.report_json:
        with open(args.report_json, "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False, indent=2)

    # Counts-only report (AGENTS §2: no content, no raw ids)
    print("frontend_owui: OK")
    print(f"  chats processed / filtered out : "
          f"{stats['chats']} / {stats['chats_skipped_by_filter']}")
    print(f"  turns kept             : {stats['kept']}")
    print(f"  date range             : "
          f"{(stats['first_turn_ts'] or '—')[:10]} → "
          f"{(stats['last_turn_ts'] or '—')[:10]}")
    print(f"  branches skipped       : {stats['branches_skipped']}")
    print(f"  dropped (non-u/a role) : {stats['dropped_role']}")
    print(f"  dropped (empty/cleaned): {stats['dropped_empty']}")
    print(f"  dropped (no timestamp) : {stats['dropped_no_ts']}")
    print(f"  dropped (malformed)    : {stats['dropped_malformed']}")
    print(f"  recovered from output  : {stats['recovered_from_output']}")
    print(f"  list-shaped content    : {stats['list_shaped_content']}")
    print(f"  attachments dropped    : {stats['attachments_dropped']}")
    print(f"  edited-in-place turns  : {stats['edited_in_place']}")
    print(f"  turns with citations   : {stats['turns_with_citations']}")
    print(f"  turns with error flag  : {stats['turns_with_error_flag']}")
    print(f"  oversize turns (>{args.oversize_chars}ch): "
          f"{stats['oversize_turns']}")
    if stats["flat_list_chats"]:
        print(f"  flat-list chats (no tree): {stats['flat_list_chats']}")
    if stats["unknown_model_prefixes"]:
        print(f"  UNKNOWN model prefixes -> fallback handle: "
              f"{stats['unknown_model_prefixes']}")
    print(f"  window / remainder     : "
          f"{doc['window_policy']['recent_in_context']} / "
          f"{doc['window_policy']['remainder']}")
    print(f"  intermediate sha256    : {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
