#!/usr/bin/env python3
"""Transporter v1 — ChatGPT front-end (TRANSPORTER_V1_SPEC.md §4).

Reads a raw ChatGPT data-export `conversations.json` (the list of conversation
objects, each with a `mapping` node graph and a `current_node` pointer),
de-forks each conversation to its active path, applies the v1 content-type
policy table, normalizes timestamps and model slugs to Letta handles, merges
the selected conversations into one chronological stream, and emits the
standard intermediate JSON.

Adaptation basis (re-implemented clean, per spec §4): the proven
`current_node → parent` active-path walk from `convert_to_letta.py`
(ChatMigrationProject prior art). Destination is ONLY the neutral
intermediate — the old OWUI-DB / Memory-Text destinations are out of scope.

This script writes NO .af and touches NO live system. Output is the
intermediate only, plus a counts-only report (no content, no raw ids).

Usage:
  python3 frontend_chatgpt.py conversations.json --being NAME -o intermediate.json \
      [--window 30] [--remainder present-not-in-context|archival] \
      [--fallback-handle ollama/mistral-small:24b] [--handle-map map.json] \
      [--chats "1,3,title substring"] [--list-chats] [--report-json r.json] \
      [--persona FILE] [--human FILE] [--self-state FILE] [--threads FILE]
  python3 frontend_chatgpt.py --selftest
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

from transporter_common import (
    clamp_window,
    validate_intermediate,
    write_json,
)

DEFAULT_FALLBACK_HANDLE = "ollama/mistral-small:24b"

# ChatGPT model slugs → Letta handle provider. Slugs are OpenAI product names
# (assistant turns carry metadata.model_slug). Default: openai/<slug>. Pins
# for slugs whose Letta handle differs go in SLUG_MAP (TBD with Grant, spec
# §10); anything unmapped and non-OpenAI-looking falls back.
SLUG_MAP: dict[str, str] = {
    # "gpt-4o": "openai/gpt-4o-2024-11-20",   # example pin shape
}
_OPENAI_SLUG_PREFIXES = ("gpt-", "chatgpt-", "o1", "o3", "o4", "text-davinci")

# v1 content-type policy (spec §4 table). KEEP only plain text; everything
# else drops with a per-type count. Unknown future types drop too (counted
# under their own name) — tolerant, never silently kept.
_KEEP_CONTENT_TYPES = {"text"}
_PARTIAL_CONTENT_TYPES = {"multimodal_text"}   # keep string parts, count rest


def normalize_slug(slug: str | None, fallback: str,
                   extra_map: dict[str, str], unknowns: set[str]) -> str:
    if not slug:
        unknowns.add("(missing)")
        return fallback
    s = slug.strip()
    if s in extra_map:
        return extra_map[s]
    if s in SLUG_MAP:
        return SLUG_MAP[s]
    low = s.lower()
    if any(low.startswith(p) for p in _OPENAI_SLUG_PREFIXES):
        return f"openai/{s}"
    unknowns.add(s)        # slugs are product names, never raw ids
    return fallback


def epoch_to_iso(ts: float | int | None) -> str | None:
    """A message's create_time as a UTC ISO string, or None when it is not a
    time this parser can read (F-T3, as frontend_owui does): a string, a
    bool, a null, a number outside the platform's range. The caller counts
    those as dropped_no_ts; none may abort a run."""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return None
    try:
        ts = float(ts)
        if ts > 1e12:          # millisecond epoch → seconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def active_path(mapping: dict, current_node: str | None) -> tuple[list[dict], int]:
    """Walk current_node → parent to the root, reverse → the active path
    (the proven convert_to_letta.py walk). Fallback when current_node is
    missing/broken: forward walk from the root taking the first child at
    each branch. Returns (node list, branches_skipped count)."""
    path: list[dict] = []
    if current_node and current_node in mapping:
        node_id: str | None = current_node
        seen: set[str] = set()
        while node_id and node_id in mapping and node_id not in seen:
            seen.add(node_id)
            node = mapping[node_id]
            path.append(node)
            parent = node.get("parent")
            node_id = parent if isinstance(parent, str) else None
        path.reverse()
    else:
        roots = [n for n in mapping.values() if not n.get("parent")]
        node = roots[0] if roots else None
        seen = set()
        while node and id(node) not in seen:
            seen.add(id(node))
            path.append(node)
            kids = node.get("children")
            children = [c for c in (kids if isinstance(kids, list) else [])
                        if isinstance(c, str) and c in mapping]
            node = mapping[children[0]] if children else None

    # Branch telemetry: count mapping nodes that carry a real message but sit
    # off the active path (edits/regenerations discarded as sibling branches).
    on_path = {id(n) for n in path}
    skipped = sum(1 for n in mapping.values()
                  if n.get("message") and id(n) not in on_path)
    return path, skipped


def extract_text(message: dict, stats: dict) -> str | None:
    """Apply the v1 content-type policy table to one message. Returns kept
    text or None (dropped). Per-type drop counts land in stats."""
    content = message.get("content")
    if not isinstance(content, dict):
        content = {}
    ctype = content.get("content_type") or "text"
    if not isinstance(ctype, str):
        ctype = "(unreadable)"
    if not isinstance(content.get("parts") or [], list):
        content = dict(content, parts=[])

    if ctype in _KEEP_CONTENT_TYPES:
        parts = content.get("parts") or []
        text = "".join(p for p in parts if isinstance(p, str)).strip()
        return text or None

    if ctype in _PARTIAL_CONTENT_TYPES:
        parts = content.get("parts") or []
        non_text = sum(1 for p in parts if not isinstance(p, str))
        if non_text:
            stats["multimodal_parts_dropped"] += non_text
        text = "".join(p for p in parts if isinstance(p, str)).strip()
        return text or None

    # Everything else drops, counted by type (spec §4 table: system prompts,
    # tool turns, thoughts/reasoning_recap, code/execution_output, browsing
    # tethers, system_error, user_editable_context, and any future type).
    key = f"dropped_ctype:{ctype}"
    stats.setdefault("dropped_by_content_type", {})
    stats["dropped_by_content_type"][ctype] = \
        stats["dropped_by_content_type"].get(ctype, 0) + 1
    return None


def convert_conversation(conv: dict, fallback: str, extra_map: dict[str, str],
                         stats: dict, unknowns: set[str],
                         oversize_chars: int) -> tuple[list[dict], dict]:
    # F-T3: a foreign export may hold any shape anywhere. Nothing unreadable
    # may abort the run — it is counted (dropped_malformed) and left out, as
    # the Open WebUI front end does.
    if not isinstance(conv, dict):
        stats["dropped_malformed"] += 1
        conv = {}
    raw_title = conv.get("title")
    title = (raw_title.strip() if isinstance(raw_title, str) else "") or "Untitled"
    raw_mapping = conv.get("mapping")
    if not isinstance(raw_mapping, dict):
        if raw_mapping:
            stats["dropped_malformed"] += 1
        raw_mapping = {}
    mapping = {k: v for k, v in raw_mapping.items() if isinstance(v, dict)}
    stats["dropped_malformed"] += len(raw_mapping) - len(mapping)
    current = conv.get("current_node")
    path, skipped = active_path(
        mapping, current if isinstance(current, str) else None)
    stats["branches_skipped"] += skipped

    turns: list[dict] = []
    first_ts: str | None = None
    last_ts: str | None = None
    for node in path:
        message = node.get("message")
        if not message:
            continue                      # synthetic root / empty node
        if not isinstance(message, dict):
            stats["dropped_malformed"] += 1
            continue
        meta = message.get("metadata")
        if not isinstance(meta, dict):
            meta = {}
        if meta.get("is_visually_hidden_from_conversation"):
            stats["dropped_hidden"] += 1
            continue
        author = message.get("author")
        role = author.get("role") if isinstance(author, dict) else None
        if role not in ("user", "assistant"):
            stats["dropped_role"] += 1
            continue
        # F-T4: a reasoning model's draft thinking is exported as ordinary
        # assistant text on the "analysis" channel. It is not something the
        # being said: dropped and counted, like every other reasoning shape.
        # Any other named channel that is not "final" is KEPT (it can hold
        # words the person did see) and counted by name, so a hand run shows
        # it and the Steward can look.
        channel = message.get("channel") or meta.get("channel")
        if role == "assistant" and isinstance(channel, str) and channel \
                and channel != "final":
            if channel == "analysis":
                stats["dropped_reasoning_channel"] += 1
                continue
            stats["kept_other_channel"][channel] = \
                stats["kept_other_channel"].get(channel, 0) + 1
        if isinstance(meta.get("attachments"), list):
            stats["attachments_dropped"] += len(meta["attachments"])
        text = extract_text(message, stats)
        if not text:
            stats["dropped_empty"] += 1
            continue
        ts = epoch_to_iso(message.get("create_time"))
        if ts is None:
            stats["dropped_no_ts"] += 1
            continue
        if len(text) > oversize_chars:
            stats["oversize_turns"] += 1
        if role == "assistant":
            model = normalize_slug(meta.get("model_slug"), fallback,
                                   extra_map, unknowns)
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


def chat_matches(conv: dict, idx: int, selector: list[str] | None) -> bool:
    if not selector:
        return True
    # An entry this parser cannot read is let through to
    # convert_conversation, which counts it; the selector is not a place a
    # run may die (F-T3).
    if not isinstance(conv, dict):
        return True
    title = conv.get("title")
    title = title.lower() if isinstance(title, str) else ""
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
             "dropped_no_ts": 0, "dropped_hidden": 0, "dropped_malformed": 0,
             "dropped_reasoning_channel": 0, "kept_other_channel": {},
             "attachments_dropped": 0, "multimodal_parts_dropped": 0,
              "oversize_turns": 0, "dropped_by_content_type": {},
              "duplicate_titles": 0, "per_chat": []}
    unknowns: set[str] = set()

    per_chat: list[list[dict]] = []
    for idx, conv in enumerate(export):
        if not chat_matches(conv, idx, chats_selector):
            stats["chats_skipped_by_filter"] += 1
            continue
        stats["chats"] += 1
        t, chat_stat = convert_conversation(conv, fallback, extra_map, stats,
                                            unknowns, oversize_chars)
        stats["per_chat"].append(chat_stat)
        if t:
            per_chat.append(t)

    # Merge conversations chronologically (spec §4: single merged stream;
    # source_conv changes are the inline boundary markers). Same Gap-5 caveat
    # as the OWUI front-end: a single global turn-level sort interleaves
    # genuinely time-overlapping conversations; fine for our mostly-sequential
    # corpus.
    per_chat.sort(key=lambda t: t[0]["ts"])
    # The title is a conversation's only identity downstream (source_conv),
    # so two chats with the SAME title — including the ordinary "New chat"
    # and a blank title, which this parser reads as "Untitled" — read as one.
    # Number the later ones the way the Open WebUI parser does.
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
    turns.sort(key=lambda t: t["ts"])

    doc = {
        "being": being,
        "source": {
            "provider": "chatgpt",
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
    stats["unknown_model_slugs"] = sorted(unknowns)
    stats["first_turn_ts"] = turns[0]["ts"] if turns else None
    stats["last_turn_ts"] = turns[-1]["ts"] if turns else None
    return doc, stats


def list_chats(export: list[dict]) -> list[dict]:
    """Counts-only per-conversation listing for operator selection."""
    rows: list[dict] = []
    for idx, conv in enumerate(export):
        # F-T3: the listing reads the same foreign shapes the parse does.
        if not isinstance(conv, dict):
            conv = {}
        mapping = conv.get("mapping")
        nodes = [n for n in (mapping.values() if isinstance(mapping, dict)
                             else []) if isinstance(n, dict)]
        real = [n for n in nodes if isinstance(n.get("message"), dict)]
        branch_points = sum(1 for n in nodes
                            if isinstance(n.get("children"), list)
                            and len(n["children"]) > 1)
        ts_vals = [n["message"].get("create_time") for n in real
                   if isinstance(n["message"].get("create_time"), (int, float))
                   and not isinstance(n["message"].get("create_time"), bool)
                   and n["message"].get("create_time")]
        raw_title = conv.get("title")
        rows.append({
            "index": idx + 1,
            "title": (raw_title.strip() if isinstance(raw_title, str)
                      else "") or "Untitled",
            "messages": len(real),
            "branch_points": branch_points,
            "first_ts": epoch_to_iso(min(ts_vals)) if ts_vals else None,
            "last_ts": epoch_to_iso(max(ts_vals)) if ts_vals else None,
        })
    return rows


# ---------------------------------------------------------------------------
# Self-test: tiny synthetic fixture — a branch (regeneration) resolved by
# current_node, a system message, a code message, a multimodal message with a
# dropped image part, a hidden message, and a model slug. No real content.
# ---------------------------------------------------------------------------
def _msg(role: str, ctype: str, parts: list, t: float, slug: str | None = None,
         hidden: bool = False) -> dict:
    meta: dict = {}
    if slug:
        meta["model_slug"] = slug
    if hidden:
        meta["is_visually_hidden_from_conversation"] = True
    return {"author": {"role": role}, "create_time": t,
            "content": {"content_type": ctype, "parts": parts},
            "metadata": meta}


def selftest() -> int:
    mapping = {
        "root": {"id": "root", "parent": None, "children": ["s1"],
                 "message": None},
        "s1": {"id": "s1", "parent": "root", "children": ["u1"],
               "message": _msg("system", "text", ["system prompt"], 1700000000)},
        "u1": {"id": "u1", "parent": "s1", "children": ["a1bad", "a1"],
               "message": _msg("user", "text", ["first question"], 1700000010)},
        "a1bad": {"id": "a1bad", "parent": "u1", "children": [],
                  "message": _msg("assistant", "text", ["regenerated away"],
                                  1700000015, slug="gpt-4o")},
        "a1": {"id": "a1", "parent": "u1", "children": ["u2"],
               "message": _msg("assistant", "text", ["first answer"],
                               1700000020, slug="gpt-4o")},
        "u2": {"id": "u2", "parent": "a1", "children": ["c1"],
               "message": _msg("user", "multimodal_text",
                               ["look at this", {"asset_pointer": "x"}],
                               1700000030)},
        "c1": {"id": "c1", "parent": "u2", "children": ["h1"],
               "message": _msg("assistant", "code", ["print('hi')"],
                               1700000040, slug="gpt-4o")},
        "h1": {"id": "h1", "parent": "c1", "children": ["a2"],
               "message": _msg("assistant", "text", ["hidden bridge"],
                               1700000045, slug="gpt-4o", hidden=True)},
        "a2": {"id": "a2", "parent": "h1", "children": [],
               "message": _msg("assistant", "text", ["second answer"],
                               1700000050, slug="weird-lab-model")},
    }
    fixture = [{"title": "Synthetic ChatGPT", "mapping": mapping,
                "current_node": "a2"}]

    doc, stats = build_intermediate(
        fixture, being="selftest", export_label="synthetic-fixture",
        window=30, remainder="present-not-in-context",
        fallback=DEFAULT_FALLBACK_HANDLE, extra_map={}, memory_blocks={})

    failures = []
    texts = [t["text"] for t in doc["turns"]]
    if "regenerated away" in texts:
        failures.append("abandoned regeneration leaked through de-fork")
    if stats["branches_skipped"] != 1:
        failures.append(f"branches_skipped={stats['branches_skipped']} (want 1)")
    if "system prompt" in texts:
        failures.append("system message not dropped")
    if stats["dropped_role"] != 1:
        failures.append(f"dropped_role={stats['dropped_role']} (want 1)")
    if "print('hi')" in texts:
        failures.append("code content-type not dropped")
    if stats["dropped_by_content_type"].get("code") != 1:
        failures.append("code drop not counted by type")
    if "hidden bridge" in texts:
        failures.append("visually-hidden message not dropped")
    if "look at this" not in texts:
        failures.append("multimodal string part not kept")
    if stats["multimodal_parts_dropped"] != 1:
        failures.append("multimodal non-text part not counted")
    models = [t["source_model"] for t in doc["turns"] if t["role"] == "assistant"]
    if "openai/gpt-4o" not in models:
        failures.append("gpt-4o slug not mapped to openai/")
    if DEFAULT_FALLBACK_HANDLE not in models:
        failures.append("unknown slug did not fall back")
    if "weird-lab-model" not in stats["unknown_model_slugs"]:
        failures.append("unknown slug not reported")
    roles = [t["role"] for t in doc["turns"]]
    if roles != ["user", "assistant", "user", "assistant"]:
        failures.append(f"role sequence wrong: {roles}")
    ts_list = [t["ts"] for t in doc["turns"]]
    if ts_list != sorted(ts_list):
        failures.append("turns not chronological")
    errs = validate_intermediate(doc)
    if errs:
        failures.append(f"schema invalid: {errs}")

    # F-T3 / F-T4: foreign shapes are counted, never fatal; the analysis
    # channel is not the being's words.
    def _n(nid, parent, children, message):
        return {"id": nid, "parent": parent, "children": children,
                "message": message}
    thinking = _msg("assistant", "text", ["private draft thinking"], 1700000120,
                    slug="o3")
    thinking["metadata"]["channel"] = "analysis"
    aside = _msg("assistant", "text", ["a note before the tool"], 1700000125,
                 slug="o3")
    aside["channel"] = "commentary"
    final = _msg("assistant", "text", ["the answer"], 1700000130, slug="o3")
    final["metadata"]["channel"] = "final"
    bad_time = _msg("user", "text", ["string time"], 1700000140)
    bad_time["create_time"] = "yesterday"
    bool_time = _msg("user", "text", ["bool time"], 1700000150)
    bool_time["create_time"] = True
    str_content = _msg("user", "text", ["x"], 1700000160)
    str_content["content"] = "just a string"
    foreign = [
        "not a conversation",
        {"title": 7, "mapping": "not a mapping", "current_node": 3},
        {"title": "Foreign", "current_node": "f7", "mapping": {
            "r": _n("r", None, ["f1"], None),
            "f1": _n("f1", "r", ["f2"], _msg("user", "text", ["question"], 1700000110)),
            "f2": _n("f2", "f1", ["f3"], thinking),
            "f3": _n("f3", "f2", ["f4"], aside),
            "f4": _n("f4", "f3", ["f5"], final),
            "f5": _n("f5", "f4", ["f6"], bad_time),
            "f6": _n("f6", "f5", ["f7"], bool_time),
            "f7": _n("f7", "f6", [], str_content),
            "junk": "a string where a node should be",
            "junk2": _n("junk2", "nowhere", [], "a string where a message should be"),
        }},
    ]
    try:
        doc_x, stats_x = build_intermediate(
            foreign, being="selftest", export_label="synthetic-foreign",
            window=30, remainder="present-not-in-context",
            fallback=DEFAULT_FALLBACK_HANDLE, extra_map={}, memory_blocks={},
            chats_selector=None)
        build_intermediate(
            foreign, being="selftest", export_label="synthetic-foreign",
            window=30, remainder="present-not-in-context",
            fallback=DEFAULT_FALLBACK_HANDLE, extra_map={}, memory_blocks={},
            chats_selector=["foreign"])
        list_chats(foreign)
    except Exception as e:  # noqa: BLE001 — the point of the case
        failures.append(f"a foreign export shape aborted the run: {type(e).__name__}")
    else:
        texts_x = [t["text"] for t in doc_x["turns"]]
        if texts_x != ["question", "a note before the tool", "the answer"]:
            failures.append(f"foreign shapes: kept turns wrong: {texts_x}")
        if stats_x["dropped_reasoning_channel"] != 1:
            failures.append("analysis-channel text not dropped and counted")
        if stats_x["kept_other_channel"] != {"commentary": 1}:
            failures.append("a kept non-final channel was not counted by name")
        if stats_x["dropped_no_ts"] != 2:
            failures.append(f"dropped_no_ts={stats_x['dropped_no_ts']} (want 2: "
                            "a string time and a bool time)")
        if stats_x["dropped_malformed"] < 3:
            failures.append(f"dropped_malformed={stats_x['dropped_malformed']} "
                            "(want at least 3)")
        if validate_intermediate(doc_x):
            failures.append("foreign-shape result fails the schema")
    if stats.get("dropped_reasoning_channel") or stats.get("kept_other_channel") \
            or stats.get("dropped_malformed"):
        failures.append("the ordinary fixture counted a foreign shape")

    if failures:
        print("SELFTEST FAIL")
        for f in failures:
            print(" -", f)
        return 1
    print("SELFTEST PASS — de-fork via current_node, content-type policy, "
          "hidden/system/code drops, multimodal salvage, slug mapping, "
          "ordering, schema: all green")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("export", nargs="?", help="ChatGPT conversations.json")
    ap.add_argument("--being", help="Being name for the intermediate")
    ap.add_argument("-o", "--out", help="Output intermediate JSON path")
    ap.add_argument("--window", type=int, default=30)
    ap.add_argument("--remainder", default="present-not-in-context",
                    choices=["present-not-in-context", "archival"])
    ap.add_argument("--fallback-handle", default=DEFAULT_FALLBACK_HANDLE)
    ap.add_argument("--handle-map", help="JSON file: {model_slug: handle}")
    ap.add_argument("--persona"); ap.add_argument("--human")
    ap.add_argument("--self-state"); ap.add_argument("--threads")
    ap.add_argument("--chats", help="comma list of 1-based indices and/or "
                    "title substrings; include only matching conversations")
    ap.add_argument("--list-chats", action="store_true",
                    help="print a counts-only per-conversation listing and exit")
    ap.add_argument("--oversize-chars", type=int, default=8000)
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
    if not args.export:
        ap.error("export is required (or use --selftest)")

    with open(args.export, encoding="utf-8") as f:
        export = json.load(f)
    if isinstance(export, dict):
        export = [export]

    if args.list_chats:
        rows = list_chats(export)
        if args.report_json:
            with open(args.report_json, "w", encoding="utf-8") as f:
                json.dump({"provider": "chatgpt", "chats": rows}, f,
                          ensure_ascii=False, indent=2)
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
    stats["intermediate_sha256"] = digest
    stats["window"] = doc["window_policy"]["recent_in_context"]
    stats["remainder"] = doc["window_policy"]["remainder"]
    stats["being"] = doc["being"]
    stats["provider"] = "chatgpt"

    if args.report_json:
        with open(args.report_json, "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False, indent=2)

    # Counts-only report (AGENTS §2: no content, no raw ids)
    print("frontend_chatgpt: OK")
    print(f"  conversations / filtered out : "
          f"{stats['chats']} / {stats['chats_skipped_by_filter']}")
    print(f"  turns kept             : {stats['kept']}")
    print(f"  date range             : "
          f"{(stats['first_turn_ts'] or '—')[:10]} → "
          f"{(stats['last_turn_ts'] or '—')[:10]}")
    print(f"  branches skipped       : {stats['branches_skipped']}")
    print(f"  dropped (non-u/a role) : {stats['dropped_role']}")
    print(f"  dropped (hidden)       : {stats['dropped_hidden']}")
    print(f"  dropped (empty/cleaned): {stats['dropped_empty']}")
    print(f"  dropped (no timestamp) : {stats['dropped_no_ts']}")
    if stats["dropped_by_content_type"]:
        print(f"  dropped by content type: {stats['dropped_by_content_type']}")
    print(f"  attachments dropped    : {stats['attachments_dropped']}")
    if stats.get("duplicate_titles"):
        print(f"  duplicate titles       : {stats['duplicate_titles']}")
    print(f"  multimodal parts dropped: {stats['multimodal_parts_dropped']}")
    print(f"  oversize turns (>{args.oversize_chars}ch): "
          f"{stats['oversize_turns']}")
    if stats["unknown_model_slugs"]:
        print(f"  UNKNOWN model slugs -> fallback handle: "
              f"{stats['unknown_model_slugs']}")
    print(f"  window / remainder     : "
          f"{doc['window_policy']['recent_in_context']} / "
          f"{doc['window_policy']['remainder']}")
    print(f"  intermediate sha256    : {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
