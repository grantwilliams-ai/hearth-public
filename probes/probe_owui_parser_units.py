#!/usr/bin/env python3
"""Probe — OWUI front-end parser units (MOVE-IN-PATH-02 / -13 / -09).

Hermetic: pure in-process calls against synthetic chat fixtures. No Letta, no
network, no station tree, no temp files, no real export ever read.

Background. `frontend_owui.convert_chat` used to read a node's text from
`content` alone. Open WebUI persists an assistant reply's text in `content`
normally, but a reply whose client-side final save never landed keeps its text
only in the server-persisted structured `output[]` — Hearthline carries the
same read-side fallback against a documented incident (2026-07-02). Those turns
were counted as `dropped_empty` and vanished from the warm start. The same call
site handed `clean_text` whatever `content` held, so one list-shaped content
aborted the entire parse with a TypeError instead of dropping one node.

Cases:
  P01 an assistant turn whose text lives only in output[] carries, and is
      counted as recovered_from_output — NOT as a drop
  P02 output items of type "reasoning" are never recovered (v1 drop-reasoning
      policy), and a reasoning-only node stays an honest empty drop
  P03 a list-shaped content reads its text parts; non-text parts never leak;
      counted under list_shaped_content
  P04 a malformed node (dict content, non-list output, a non-dict node) is a
      categorized drop — the parse does not raise and the rest of the chat
      still carries
  P05 the drop counters stay honest: recovered turns are not in dropped_empty,
      and the old counters keep their meaning
  P06 --precheck reports counts only — no chat title and no message text
      appears anywhere in its report
  P07 --precheck flags time-overlapping chats (K12) and leaves disjoint ones
      unflagged
  P08 the file's own --selftest still passes
  P09 the --chats selector survives the same unreadable shapes the parse does:
      a non-dict entry and a non-string title are counted drops, not a crash,
      on both the selector and the stage-1 listing
  P10 recovered_from_output / list_shaped_content count only turns that were
      actually carried — a recovered turn with no timestamp is one drop, not a
      recovery AND a drop
  P11 an unreadable timestamp is a counted no-timestamp drop, not a crash; and
      epoch_to_iso still emits UTC (precheck's overlap flag compares ISO
      strings and is chronological only because of that)
  P12 an output item whose content is a plain string is recovered, not lost
  P13 a node with NO top-level role but an assistant output item is read as
      that assistant turn — role and text come from ONE shared reader, so the
      parse and --precheck agree
  P14 the output fallback never speaks for another actor: a tool or system
      output item is not the being's prose, and cannot lend its role either
  P15 every foreign field is type-normalized before it is used for membership,
      sorting, iteration, len or a string op: a numeric `model`, a list/dict
      `currentId`, a non-string `parentId`, mixed string/numeric root
      timestamps, a numeric/dict `childrenIds`, an unhashable `id` and a
      numeric `files` each become a normalized value or a counted drop —
      never a traceback. Two of these are about the RESULT, not the crash: a
      numeric-string root timestamp sorts by its value (so the de-fork picks
      the same branch it always did), and an id-less `childrenIds` cycle
      carries each node at most once (never a duplicated turn)

Run:
    python probes/probe_owui_parser_units.py
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "transporter"))

import frontend_owui as F  # noqa: E402  (sys.path adjusted above)

_fails = 0


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail else ""))


def _chat(title: str, nodes: list[dict]) -> dict:
    """A single-branch chat entry from an ordered list of partial nodes."""
    msgs = {}
    for i, n in enumerate(nodes):
        nid = f"n{i}"
        node = dict(n)
        node["id"] = nid
        node["parentId"] = f"n{i - 1}" if i else None
        node["childrenIds"] = [f"n{i + 1}"] if i + 1 < len(nodes) else []
        node.setdefault("timestamp", 1700000000 + i * 10)
        msgs[nid] = node
    return {"title": title,
            "chat": {"title": title,
                     "history": {"currentId": f"n{len(nodes) - 1}",
                                 "messages": msgs}}}


def _parse(export: list[dict],
           selector: list[str] | None = None) -> tuple[dict, dict]:
    return F.build_intermediate(
        export, being="probe", export_label="synthetic",
        window=30, remainder="present-not-in-context",
        fallback=F.DEFAULT_FALLBACK_HANDLE, extra_map={}, memory_blocks={},
        chats_selector=selector)


OUTPUT_ONLY = {
    "role": "assistant", "model": "qwen3:32b", "content": "",
    "output": [
        {"type": "reasoning",
         "content": [{"type": "text", "text": "PRIVATE-REASONING"}]},
        {"type": "message",
         "content": [{"type": "text", "text": "the reply itself"},
                     {"type": "image_url",
                      "image_url": {"url": "https://example.invalid/a.png"}}]},
    ],
}


def main() -> int:
    # ── P01/P02: output[] recovery, reasoning never recovered ───────────────
    print("P01/P02 — text that lives only in output[]")
    doc, stats = _parse([_chat("A", [
        {"role": "user", "content": "a question"},
        OUTPUT_ONLY,
        {"role": "assistant", "model": "qwen3:32b", "content": "",
         "output": [{"type": "reasoning", "content": [
             {"type": "text", "text": "ONLY-THINKING"}]}]},
    ])])
    texts = [t["text"] for t in doc["turns"]]
    check("P01 the output-only reply carries", "the reply itself" in texts,
          f"turns={len(texts)}")
    check("P01 counted as recovered_from_output, not a drop",
          stats.get("recovered_from_output") == 1,
          f"recovered={stats.get('recovered_from_output')} "
          f"dropped_empty={stats.get('dropped_empty')}")
    check("P02 reasoning output is never recovered",
          not any("PRIVATE-REASONING" in t or "ONLY-THINKING" in t
                  for t in texts))
    check("P02 a reasoning-only node is still an honest empty drop",
          stats.get("dropped_empty") == 1, f"={stats.get('dropped_empty')}")
    check("P02 an image block in output never leaks",
          not any("example.invalid" in t for t in texts))

    # ── P03: list-shaped content ────────────────────────────────────────────
    print("P03 — list-shaped content")
    raised = None
    texts, stats = [], {}
    try:
        doc, stats = _parse([_chat("B", [
            {"role": "user", "content": [
                {"type": "text", "text": "part one"},
                {"type": "image_url",
                 "image_url": {"url": "https://example.invalid/b.png"}},
                {"type": "text", "text": "part two"}]},
            {"role": "assistant", "model": "qwen3:32b",
             "content": "an answer"},
        ])])
        texts = [t["text"] for t in doc["turns"]]
    except Exception as exc:                      # a test asserting no-raise
        raised = exc
    check("P03 a list-shaped content does not abort the parse", raised is None,
          f"raised {type(raised).__name__}: {raised}" if raised else "")
    check("P03 text parts are read", "part one\n\npart two" in texts,
          f"texts={len(texts)}")
    check("P03 non-text parts never leak",
          not any("example.invalid" in t for t in texts))
    check("P03 counted under list_shaped_content",
          stats.get("list_shaped_content") == 1,
          f"={stats.get('list_shaped_content')}")

    # ── P04: malformed nodes are a categorized drop, never a crash ──────────
    print("P04 — malformed nodes")
    malformed_export = [_chat("C", [
        {"role": "user", "content": "still fine"},
        {"role": "assistant", "model": "qwen3:32b",
         "content": {"type": "text", "text": "unreadable"}},
        {"role": "assistant", "model": "qwen3:32b", "content": "",
         "output": "not-a-list"},
        {"role": "assistant", "model": "qwen3:32b", "content": "carried on"},
    ])]
    raised = None
    try:
        doc, stats = _parse(malformed_export)
    except Exception as exc:                      # a test asserting no-raise
        raised = exc
    check("P04 a malformed content does not abort the parse", raised is None,
          f"raised {type(raised).__name__}: {raised}" if raised else "")
    if raised is None:
        texts = [t["text"] for t in doc["turns"]]
        check("P04 both malformed nodes are counted drops",
              stats.get("dropped_malformed") == 2,
              f"={stats.get('dropped_malformed')}")
        check("P04 the rest of the chat still carries",
              "still fine" in texts and "carried on" in texts)
    # a node that is not a dict at all
    raised = None
    try:
        bad = _chat("D", [{"role": "user", "content": "one"},
                          {"role": "assistant", "content": "two"}])
        bad["chat"]["history"]["messages"]["n0"] = "not-a-node"
        doc2, stats2 = _parse([bad])
    except Exception as exc:
        raised = exc
    check("P04 a non-dict node is a counted drop, not a crash",
          raised is None and stats2.get("dropped_malformed") == 1,
          f"raised {type(raised).__name__}" if raised else
          f"dropped_malformed={stats2.get('dropped_malformed')}")
    _node_text = getattr(F, "_node_text", None)
    check("P04 _node_text labels every unreadable shape 'malformed'",
          callable(_node_text) and all(
              _node_text(n) == ("", "malformed") for n in (
                  {"content": 7}, {"content": {"a": 1}},
                  {"content": "", "output": 3}, "not-a-node")),
          "" if callable(_node_text) else "no _node_text in the parser")

    # ── P05: the counters keep their meanings ───────────────────────────────
    print("P05 — counter honesty")
    doc, stats = _parse([_chat("E", [
        {"role": "user", "content": "q"},
        OUTPUT_ONLY,
        {"role": "assistant", "model": "qwen3:32b", "content": "   "},
        {"role": "system", "content": "ignored"},
    ])])
    check("P05 recovered turns are not counted as empty drops",
          (stats.get("recovered_from_output") == 1
           and stats.get("dropped_empty") == 1),
          f"recovered={stats.get('recovered_from_output')} "
          f"empty={stats.get('dropped_empty')}")
    check("P05 kept counts the recovered turn",
          stats.get("kept") == 2, f"kept={stats.get('kept')}")
    check("P05 non-user/assistant roles still drop by role",
          stats.get("dropped_role") == 1, f"={stats.get('dropped_role')}")

    # ── P06/P07: --precheck ─────────────────────────────────────────────────
    print("P06/P07 — precheck is counts-only, and flags overlap (K12)")
    export = [
        _chat("A SECRET TITLE", [
            {"role": "user", "content": "PRIVATE-TEXT-ONE",
             "timestamp": 1700000000},
            dict(OUTPUT_ONLY, timestamp=1700100000),
        ]),
        _chat("ANOTHER SECRET TITLE", [
            {"role": "user", "content": [
                {"type": "text", "text": "PRIVATE-TEXT-TWO"}],
             "timestamp": 1700050000},
            {"role": "assistant", "model": "qwen3:32b",
             "content": {"bad": 1}, "timestamp": 1700200000},
        ]),
    ]
    if not callable(getattr(F, "precheck", None)):
        check("P06 the parser has a --precheck mode", False,
              "no precheck() in the parser — P06/P07 cannot run")
        print(f"\n{'ALL PASS' if not _fails else str(_fails) + ' FAILED'}")
        return 1
    pre = F.precheck(export)
    blob = json.dumps(pre)
    check("P06 no chat title in the precheck report",
          "SECRET" not in blob, blob[:120])
    check("P06 no message text in the precheck report",
          "PRIVATE-TEXT" not in blob and "reply itself" not in blob)
    check("P06 the counts are right",
          (pre["assistant_nodes"] == 2
           and pre["content_empty_with_output"] == 1
           and pre["list_shaped_content"] == 1
           and pre["malformed_nodes"] == 1),
          json.dumps({k: v for k, v in pre.items() if k != "per_chat"}))
    check("P06 per-chat rows are index-keyed only",
          [sorted(r) for r in pre["per_chat"]]
          == [["first_ts", "index", "last_ts", "overlaps", "turns"]] * 2)
    check("P07 overlapping chats are flagged",
          pre["overlapping_chats"] == 2
          and pre["per_chat"][0]["overlaps"] == [2])
    disjoint = F.precheck([
        _chat("one", [{"role": "user", "content": "a", "timestamp": 1600000000},
                      {"role": "assistant", "content": "b",
                       "timestamp": 1600000100}]),
        _chat("two", [{"role": "user", "content": "c", "timestamp": 1700000000},
                      {"role": "assistant", "content": "d",
                       "timestamp": 1700000100}]),
    ])
    check("P07 disjoint chats are not flagged",
          disjoint["overlapping_chats"] == 0
          and all(not r["overlaps"] for r in disjoint["per_chat"]))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        F.print_precheck(pre)
    printed = buf.getvalue()
    check("P06 the printed pre-flight is counts-only too",
          "SECRET" not in printed and "PRIVATE-TEXT" not in printed
          and "OVERLAPS" in printed)

    # ── P09: the chat selector reads the same foreign shapes ────────────────
    print("P09 — the --chats selector on an unreadable export")
    raised = None
    try:
        doc, stats = _parse(malformed_export, selector=["1"])
    except Exception as exc:                      # a test asserting no-raise
        raised = exc
    check("P09 the P04 malformed export parses under a --chats selector",
          raised is None,
          f"raised {type(raised).__name__}: {raised}" if raised else "")
    if raised is None:
        texts = [t["text"] for t in doc["turns"]]
        check("P09 the selected chat still carries under the selector",
              "still fine" in texts and "carried on" in texts
              and stats.get("dropped_malformed") == 2,
              f"kept={stats.get('kept')} "
              f"malformed={stats.get('dropped_malformed')}")
    # a whole export entry that is not a dict, with a selector in play
    raised = None
    stats3 = {}
    try:
        doc3, stats3 = _parse(
            ["not-a-chat", _chat("F", [
                {"role": "user", "content": "one"},
                {"role": "assistant", "model": "qwen3:32b",
                 "content": "two"}])],
            selector=["2"])
    except Exception as exc:
        raised = exc
    check("P09 a non-dict export entry is a counted drop under a selector",
          raised is None and stats3.get("kept") == 2,
          f"raised {type(raised).__name__}: {raised}" if raised
          else f"kept={stats3.get('kept')}")
    # a title that is not a string
    raised = None
    odd = None
    try:
        odd = _chat("G", [{"role": "user", "content": "one"},
                          {"role": "assistant", "content": "two"}])
        odd["title"] = 7
        odd["chat"]["title"] = 7
        _parse([odd], selector=["nothing-matches-this"])
        _parse([odd], selector=["1"])
    except Exception as exc:
        raised = exc
    check("P09 a non-string title does not abort the selector",
          raised is None,
          f"raised {type(raised).__name__}: {raised}" if raised else "")
    # stage 1 of the runbook: the listing the Steward runs before choosing
    raised = None
    rows = []
    try:
        rows = F.list_chats(["not-a-chat", odd, malformed_export[0]])
    except Exception as exc:
        raised = exc
    check("P09 the stage-1 chat listing reads the same export",
          raised is None and len(rows) == 3,
          f"raised {type(raised).__name__}: {raised}" if raised
          else f"rows={len(rows)}")

    # ── P10: a recovery is counted only when the turn is carried ────────────
    print("P10 — recovered counters count carried turns only")
    doc, stats = _parse([_chat("H", [
        {"role": "user", "content": "q"},
        dict(OUTPUT_ONLY, timestamp=None),
        {"role": "user", "content": [{"type": "text", "text": "listed"}],
         "timestamp": None},
    ])])
    check("P10 a recovered turn with no timestamp is a drop, not a recovery",
          stats.get("recovered_from_output") == 0
          and stats.get("dropped_no_ts") == 2,
          f"recovered={stats.get('recovered_from_output')} "
          f"no_ts={stats.get('dropped_no_ts')}")
    check("P10 a list-shaped turn with no timestamp is likewise not counted",
          stats.get("list_shaped_content") == 0,
          f"={stats.get('list_shaped_content')}")
    check("P10 the counters still fire for turns that are carried",
          _parse([_chat("I", [{"role": "user", "content": "q"},
                              OUTPUT_ONLY])])[1]["recovered_from_output"] == 1)

    # ── P11: an unreadable timestamp ────────────────────────────────────────
    print("P11 — an unreadable timestamp is a drop, not a crash")
    raised = None
    stats4 = {}
    try:
        doc4, stats4 = _parse([_chat("J", [
            {"role": "user", "content": "one", "timestamp": "2026-09-06"},
            {"role": "assistant", "model": "qwen3:32b", "content": "two"},
        ])])
    except Exception as exc:                      # a test asserting no-raise
        raised = exc
    check("P11 a string timestamp does not abort the parse", raised is None,
          f"raised {type(raised).__name__}: {raised}" if raised else "")
    if raised is None:
        check("P11 it is a counted no-timestamp drop",
              stats4.get("dropped_no_ts") == 1 and stats4.get("kept") == 1,
              f"no_ts={stats4.get('dropped_no_ts')} "
              f"kept={stats4.get('kept')}")
    check("P11 an out-of-range timestamp is likewise a drop, not a crash",
          F.epoch_to_iso(1e300) is None, str(F.epoch_to_iso(1e300)))
    check("P11 epoch_to_iso still emits UTC (precheck's overlap flag "
          "compares ISO strings)",
          (F.epoch_to_iso(1700000000) or "").endswith("+00:00"),
          str(F.epoch_to_iso(1700000000)))

    # ── P12: an output item whose content is a plain string ─────────────────
    print("P12 — a string-shaped output content")
    doc, stats = _parse([_chat("K", [
        {"role": "user", "content": "q"},
        {"role": "assistant", "model": "qwen3:32b", "content": "",
         "output": [{"type": "reasoning", "content": "NEVER-RECOVER-THIS"},
                    {"type": "message", "content": "a plain string reply"}]},
    ])])
    texts = [t["text"] for t in doc["turns"]]
    check("P12 a string-shaped output content is recovered",
          "a plain string reply" in texts
          and stats.get("recovered_from_output") == 1,
          f"recovered={stats.get('recovered_from_output')} "
          f"malformed={stats.get('dropped_malformed')}")
    check("P12 a string-shaped reasoning output is still never recovered",
          not any("NEVER-RECOVER-THIS" in t for t in texts))
    check("P12 an empty string-shaped output is an empty drop, not malformed",
          _parse([_chat("L", [
              {"role": "user", "content": "q"},
              {"role": "assistant", "model": "qwen3:32b", "content": "",
               "output": [{"type": "message", "content": "   "}]},
          ])])[1]["dropped_empty"] == 1)

    # ── P13: a node whose role lives only in its output items ───────────────
    print("P13 — a reply with no top-level role")
    roleless = _chat("M", [
        {"role": "user", "content": "a question"},
        {"model": "qwen3:32b", "content": "",
         "output": [{"role": "assistant", "type": "message",
                     "content": [{"type": "text",
                                  "text": "the role-less reply"}]}]},
    ])
    doc, stats = _parse([roleless])
    texts = [t["text"] for t in doc["turns"]]
    check("P13 a reply with no top-level role still carries",
          "the role-less reply" in texts,
          f"texts={texts} dropped_role={stats.get('dropped_role')}")
    check("P13 it carries as an assistant turn, not a drop",
          [t["role"] for t in doc["turns"]] == ["user", "assistant"]
          and stats.get("dropped_role") == 0,
          f"roles={[t['role'] for t in doc['turns']]} "
          f"dropped_role={stats.get('dropped_role')}")
    check("P13 it is counted as recovered_from_output",
          stats.get("recovered_from_output") == 1,
          f"={stats.get('recovered_from_output')}")
    check("P13 the recovered turn keeps its model handle",
          [t["source_model"] for t in doc["turns"] if t["role"] == "assistant"]
          == ["ollama/qwen3:32b"],
          f"={[t['source_model'] for t in doc['turns']]}")
    pre13 = F.precheck([roleless])
    check("P13 --precheck reads the same role from the same reader",
          pre13["assistant_nodes"] == 1
          and pre13["content_empty_with_output"] == 1,
          f"assistant_nodes={pre13['assistant_nodes']} "
          f"recovered={pre13['content_empty_with_output']}")

    # A node that names no role ANYWHERE — not at the top level, not on its
    # output item — is not guessed into the corpus; the parser refuses to name
    # a speaker the export never named. That refusal has to be visible at
    # pre-flight, not only as a drop after the parse has already run.
    unattributed = _chat("U", [
        {"role": "user", "content": "a question"},
        {"model": "qwen3:32b", "content": "",
         "output": [{"type": "message", "content": "UNATTRIBUTED-PROSE"}]},
    ])
    doc, stats = _parse([unattributed])
    texts = [t["text"] for t in doc["turns"]]
    check("P13 an unattributed output item is refused, not guessed",
          stats.get("dropped_role") == 1
          and not any("UNATTRIBUTED-PROSE" in t for t in texts),
          f"dropped_role={stats.get('dropped_role')} texts={texts}")
    pre_u = F.precheck([unattributed])
    check("P13 --precheck counts the refusal at pre-flight",
          pre_u.get("unattributed_output_nodes") == 1,
          f"unattributed={pre_u.get('unattributed_output_nodes')}")

    # ── P14: a tool/system output item is not the being's prose ─────────────
    print("P14 — tool and system output items are never recovered")
    doc, stats = _parse([_chat("N", [
        {"role": "user", "content": "a question"},
        {"role": "assistant", "model": "qwen3:32b", "content": "",
         "output": [{"role": "tool", "type": "tool_result",
                     "content": "TOOL-ONLY-OUTPUT"},
                    {"role": "system", "type": "message",
                     "content": "SYSTEM-ONLY-OUTPUT"}]},
    ])])
    texts = [t["text"] for t in doc["turns"]]
    check("P14 a tool/system output item never becomes assistant prose",
          not any("TOOL-ONLY-OUTPUT" in t or "SYSTEM-ONLY-OUTPUT" in t
                  for t in texts), f"texts={texts}")
    check("P14 such a turn is an honest empty drop",
          stats.get("dropped_empty") == 1 and stats.get("kept") == 1,
          f"empty={stats.get('dropped_empty')} kept={stats.get('kept')}")
    # Each fixture below is captured into its OWN names and checked before the
    # next one is parsed: a negative control that asserts on a later fixture's
    # results is not a control at all.
    doc_o, stats_o = _parse([_chat("O", [
        {"role": "user", "content": "a question"},
        {"model": "qwen3:32b", "content": "",
         "output": [{"role": "tool", "type": "tool_result",
                     "content": "TOOL-LENT-ITS-ROLE"}]},
    ])])
    texts_o = [t["text"] for t in doc_o["turns"]]
    check("P14 a tool output item cannot lend a missing top-level role",
          stats_o.get("dropped_role") == 1
          and not any("TOOL-LENT-ITS-ROLE" in t for t in texts_o),
          f"dropped_role={stats_o.get('dropped_role')} texts={texts_o}")
    doc_o2, stats_o2 = _parse([_chat("O2", [
        {"role": "user", "content": "a question"},
        {"role": "system", "model": "qwen3:32b", "content": "",
         "output": [{"role": "assistant", "type": "message",
                     "content": "SYSTEM-ROW-OVERRULED"}]},
    ])])
    texts_o2 = [t["text"] for t in doc_o2["turns"]]
    check("P14 an output item never overrules a role the export stated",
          stats_o2.get("dropped_role") == 1
          and not any("SYSTEM-ROW-OVERRULED" in t for t in texts_o2),
          f"dropped_role={stats_o2.get('dropped_role')} texts={texts_o2}")

    # ── P15: every foreign field is type-normalized before it is used ───────
    print("P15 — a foreign field of the wrong type never kills the parse")

    def _raw(messages: dict, current="AUTO") -> dict:
        """A chat entry built from raw nodes, so a field can hold any shape."""
        hist: dict = {"messages": messages}
        if current != "AUTO":
            hist["currentId"] = current
        return {"title": "raw", "chat": {"title": "raw", "history": hist}}

    def _survives(label: str, export: list, want_text: str | None = None,
                  extra=None) -> None:
        """A shape must produce a parse, not a traceback."""
        try:
            d, s = _parse(export)
        except Exception as exc:              # a test asserting no-raise
            check(label, False, f"raised {type(exc).__name__}: {exc}")
            return
        t = [x["text"] for x in d["turns"]]
        ok = want_text is None or want_text in t
        detail = f"texts={t} kept={s.get('kept')}"
        if extra is not None:
            ok = ok and extra(d, s)
        check(label, ok, detail)

    # a model id that is not a string — .strip(), and the handle table's sort
    _survives("P15 a numeric model id is normalized, not a crash",
              [_chat("P", [
                  {"role": "user", "content": "q"},
                  {"role": "assistant", "model": 7, "content": "numeric model"},
                  {"role": "assistant", "model": "qwen3:32b",
                   "content": "string model"},
              ])],
              want_text="numeric model",
              extra=lambda d, s: all(isinstance(r["raw_id"], str)
                                     for r in s["model_handles"]))

    # currentId that cannot be a dict key — the membership test
    for _label, _cur in (("a list", ["n0"]), ("a dict", {"id": "n0"})):
        _survives(f"P15 {_label} currentId falls back to the forward walk",
                  [_raw({"n0": {"id": "n0", "parentId": None,
                                "childrenIds": ["n1"], "role": "user",
                                "content": "walked anyway",
                                "timestamp": 1700000000},
                         "n1": {"id": "n1", "parentId": "n0",
                                "childrenIds": [], "role": "assistant",
                                "content": "reply", "timestamp": 1700000010}},
                        current=_cur)],
                  want_text="walked anyway")

    # parentId that cannot be a dict key — the backward walk's membership test
    _survives("P15 a non-string parentId stops the walk, it does not crash it",
              [_raw({"n0": {"id": "n0", "parentId": None,
                            "childrenIds": ["n1"], "role": "user",
                            "content": "root", "timestamp": 1700000000},
                     "n1": {"id": "n1", "parentId": ["n0"], "childrenIds": [],
                            "role": "assistant", "content": "leaf reply",
                            "timestamp": 1700000010}}, current="n1")],
              want_text="leaf reply")

    # mixed string / numeric root timestamps — the roots sort
    _survives("P15 mixed root timestamps sort instead of raising TypeError",
              [_raw({"r1": {"id": "r1", "parentId": None, "childrenIds": [],
                            "role": "user", "content": "string-stamped root",
                            "timestamp": "2026-09-06"},
                     "r2": {"id": "r2", "parentId": None, "childrenIds": [],
                            "role": "user", "content": "numeric root",
                            "timestamp": 1700000000}})])

    # roots whose stamps are numeric STRINGS — the shape epoch_to_iso reads
    # happily. Sorting them all as 0.0 would hand the de-fork whichever root
    # the export happened to write first, so a different branch of the being's
    # history would import, silently, with the turns still kept.
    _survives("P15 numeric-string root timestamps sort by their value",
              [_raw({"late": {"id": "late", "parentId": None,
                              "childrenIds": [], "role": "user",
                              "content": "the later root",
                              "timestamp": "1700009999"},
                     "early": {"id": "early", "parentId": None,
                               "childrenIds": [], "role": "user",
                               "content": "the earlier root",
                               "timestamp": "1700000001"}})],
              want_text="the earlier root")

    # childrenIds that cannot be iterated as a list of ids
    for _label, _kids in (("numeric", 3), ("dict-valued", {"a": "n1"}),
                          ("holding a dict", [{"id": "n1"}])):
        _survives(f"P15 a {_label} childrenIds ends the walk cleanly",
                  [_raw({"n0": {"id": "n0", "parentId": None,
                                "childrenIds": _kids, "role": "user",
                                "content": "root still carries",
                                "timestamp": 1700000000},
                         "n1": {"id": "n1", "parentId": "n0",
                                "childrenIds": [], "role": "assistant",
                                "content": "child", "timestamp": 1700000010}})],
                  want_text="root still carries")

    # an id-less cycle: the visited set cannot be keyed on a self-reported id
    # that is not there, and a bound that merely STOPS the walk still lets the
    # same node onto the path twice — a duplicated turn in a being's arriving
    # history is a content fault, not a tidy-up.
    _survives("P15 an id-less childrenIds cycle carries each node once",
              [_raw({"a": {"childrenIds": ["b"], "role": "user",
                           "content": "AAA", "timestamp": 1700000000},
                     "b": {"childrenIds": ["a"], "role": "assistant",
                           "model": "qwen3:32b",
                           "content": "BBB", "timestamp": 1700000010},
                     "c": {"childrenIds": [], "role": "user",
                           "content": "CCC", "timestamp": 1700000020}})],
              want_text="AAA",
              extra=lambda d, s: (
                  [t["text"] for t in d["turns"]].count("AAA") == 1
                  and len(d["turns"]) == len({t["text"]
                                              for t in d["turns"]})))

    # an id that cannot go in the visited set
    _survives("P15 an unhashable id does not crash the forward walk",
              [_raw({"n0": {"id": ["n0"], "parentId": None,
                            "childrenIds": [], "role": "user",
                            "content": "odd id", "timestamp": 1700000000}})],
              want_text="odd id")

    # files that is not a list — len()
    _survives("P15 a numeric files field is counted, not len()'d",
              [_chat("Q", [
                  {"role": "user", "content": "attached", "files": 3},
                  {"role": "assistant", "model": "qwen3:32b",
                   "content": "reply"}])],
              want_text="attached",
              extra=lambda d, s: s["attachments_dropped"] >= 1)

    # the same shapes through --precheck and the stage-1 listing
    _weird = [_raw({"n0": {"id": ["n0"], "parentId": ["x"],
                           "childrenIds": 3, "role": "user",
                           "content": "odd", "timestamp": "2026-09-06",
                           "files": 3}}, current={"id": "n0"}),
              _chat("R", [{"role": "user", "content": "q"},
                          {"role": "assistant", "model": 7,
                           "content": "a"}])]
    raised = None
    try:
        F.precheck(_weird)
        F.list_chats(_weird)
    except Exception as exc:                      # a test asserting no-raise
        raised = exc
    check("P15 --precheck and the stage-1 listing survive the same shapes",
          raised is None,
          f"raised {type(raised).__name__}: {raised}" if raised else "")

    # ── P16: the parse report carries the existing overlap count ────────────
    print("P16 — parse report overlapping_chats")
    span = [_chat("A", [
        {"role": "user", "content": "early", "timestamp": 1700000000},
        {"role": "assistant", "model": "qwen3:32b", "content": "later",
         "timestamp": 1700086400},
    ]), _chat("B", [
        {"role": "user", "content": "mid", "timestamp": 1700040000},
        {"role": "assistant", "model": "qwen3:32b", "content": "mid reply",
         "timestamp": 1700040010},
    ])]
    apart = [_chat("A", [
        {"role": "user", "content": "one", "timestamp": 1700000000},
        {"role": "assistant", "model": "qwen3:32b", "content": "one reply",
         "timestamp": 1700000010},
    ]), _chat("B", [
        {"role": "user", "content": "two", "timestamp": 1700200000},
        {"role": "assistant", "model": "qwen3:32b", "content": "two reply",
         "timestamp": 1700200010},
    ])]
    check("P16 precheck counts two chats that overlap in time",
          F.overlap_count(span) == 2 and F.precheck(span)["overlapping_chats"] == 2,
          f"={F.overlap_count(span)}")
    check("P16 disjoint date ranges are not an overlap",
          F.overlap_count(apart) == 0, f"={F.overlap_count(apart)}")

    def _report_overlap(export: list[dict]) -> int | None:
        import tempfile
        with tempfile.TemporaryDirectory(prefix="owui-overlap-") as td:
            src = Path(td) / "export.json"
            out = Path(td) / "intermediate.json"
            rep = Path(td) / "report.json"
            src.write_text(json.dumps(export), encoding="utf-8")
            old = sys.argv
            sys.argv = ["frontend_owui.py", str(src), "--being", "probe",
                        "-o", str(out), "--report-json", str(rep)]
            try:
                rc = F.main()
            finally:
                sys.argv = old
            if rc != 0 or not rep.is_file():
                return None
            return json.loads(rep.read_text(encoding="utf-8")).get(
                "overlapping_chats")

    reported = _report_overlap(span)
    check("P16 the parse report the card reads carries that count",
          reported == 2, f"={reported}")
    reported0 = _report_overlap(apart)
    check("P16 a parse of disjoint chats reports zero",
          reported0 == 0, f"={reported0}")

    # ── P17: probe-level pins, so gutting selftest() cannot stay green ──────
    print("P17 — build_intermediate numbering and reasoning strip")
    def _titled(title, t0, text):
        return _chat(title, [
            {"role": "user", "content": text, "timestamp": t0},
            {"role": "assistant", "model": "qwen3:32b", "content": "reply",
             "timestamp": t0 + 5},
        ])
    dup = [_titled("New chat", 1700000300, "third"),
           _titled("New chat", 1700000100, "first"),
           _titled("New chat ·2", 1700000200, "second"),
           _titled("Other", 1700000400, "fourth")]
    doc_d, stats_d = F.build_intermediate(
        dup, being="probe", export_label="synthetic", window=30,
        remainder="present-not-in-context", fallback="ollama/x",
        extra_map={}, memory_blocks={})
    convs = [t["source_conv"] for t in doc_d["turns"] if t["role"] == "user"]
    check("P17 duplicate titles are numbered on build_intermediate itself",
          convs == ["New chat", "New chat ·2", "New chat ·3", "Other"]
          and stats_d.get("duplicate_titles") == 1,
          f"convs={convs} duplicate_titles={stats_d.get('duplicate_titles')}")
    unclosed = [_chat("U", [
        {"role": "user", "content": "q", "timestamp": 1700000000},
        {"role": "assistant", "model": "qwen3:32b",
         "content": "<details type=\"reasoning\">draft with no closer",
         "timestamp": 1700000010},
    ])]
    _, stats_u = F.build_intermediate(
        unclosed, being="probe", export_label="synthetic", window=30,
        remainder="present-not-in-context", fallback="ollama/x",
        extra_map={}, memory_blocks={})
    check("P17b an unclosed reasoning block is counted, not dropped by a new rule",
          stats_u.get("details_left") == 1 and stats_u.get("kept") == 2,
          f"details_left={stats_u.get('details_left')} kept={stats_u.get('kept')}")
    check("P17 a reasoning details block is stripped",
          F.clean_text("assistant", '<details type="reasoning">x</details>y') == "y",
          repr(F.clean_text("assistant", '<details type="reasoning">x</details>y')))

    # ── P08: the file's own selftest ────────────────────────────────────────
    print("P08 — frontend_owui --selftest")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = F.selftest()
    check("P08 selftest passes", rc == 0, buf.getvalue().strip()[:400])

    print(f"\n{'ALL PASS' if not _fails else str(_fails) + ' FAILED'}")
    return 1 if _fails else 0


if __name__ == "__main__":
    sys.exit(main())
