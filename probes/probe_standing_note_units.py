#!/usr/bin/env python3
"""Units for the standing note (`ops/standing_note.py` + its wiring in `ops/warm_proxy.py`).

The need (HEARTH_STATE §21, measured 2026-10-03 on one being's history): on the Qwen3-235B-2507 and
the Qwen3-30B-A3B-2507 the being answers in its own voice but almost never asks the Steward anything
back; nothing in the system prompt or the blocks changes that. ONE short Steward-written instruction
delivered as a mid-conversation `system` turn RIGHT BEFORE the Steward's message does. The warm proxy
adds it on the way to the model: per being (the manifest's agent id, hashed like every other proxy
key) and per proxy alias, only on a template known to keep a later system turn in place, on EVERY
request, and never stored — Letta never sees it, and the proxy's own `<key>.json` keeps the body
without it.

What these units pin:
  - the Steward's settings file: shape (`heading` optional and one line; `text` free text — several
    paragraphs, inline heading lines — sent verbatim; the note as sent bounded at 4,000 characters),
    `_` comments, every malformed shape refused with a short reason code that carries no file
    content; the shipped example parses, is neutral and shows two paragraphs; the live file's SHAPE
    (never its text) when it exists
  - per-note targets (2026-10-04): a being's notes each list warm-proxy `aliases` and/or Letta
    `handles`; a target gets every note listing it composed in file order (byte-identical to the
    one-note shape it replaces, which still reads); the proxy never sends a handle-only note; a body
    listed both ways, a note without targets and every other malformed shape are refused
  - being name -> key through a manifest (`agent_id`), equal to memory_freeze.key_for and
    warm_proxy.being_key_for; odd manifests resolve to nothing
  - insertion: immediately before the FINAL user message (after a `[Hearth context]` user note,
    directly before the Steward's message), the same place on every step of a tool loop, the
    forwarded body otherwise byte-identical (canonical and pretty-printed input alike)
  - no note for another being, another alias, an unapproved or unknown template, a request with no
    user message, an anon or non-JSON request, or a placeholder name without a manifest
  - hot reload without a restart (file created, edited, broken, fixed; a manifest that appears
    later); a malformed file = off + ONE bounded log line
  - composition with --memory-freeze: the note goes last (after the anchored memory note), the
    persisted prompt and the freeze state never contain it, a restarted proxy keeps its freeze state
    and its warm replay carries no note
  - /warm/status gains standing_note {enabled, beings, injected}; logs carry the alias and counts,
    never the text, the heading, the being name, the agent id or its key
  - the Qwen3-30B's served template is byte-identical to the 235B's approved fixture (by hash)
  - (2026-10-09, Stream N1 — a hand-edit mistake is never silent)
    * a file that had loaded and then disappeared is `off:disappeared`, a WARNING at both callers;
      a file never there since the process started stays the quiet `off:missing`
    * the converse path's status(): its state, the entry count and the NAMES with a note by handle
      (what /api/health shows; scripts/test_health_timeout.py H09 drives the endpoint itself)
    * the check, `ops/standing_note.py --check`: built from the two delivery classes; per being and
      body the headings, kinds and the length each delivery would send, never a word of a note; one test
      per row of the 2026-10-09 review's mistakes table; exit 0 clean / 1 WARN / 2 OFF, and 64 / 70
      for a usage mistake and a failure of the check itself; it opens its three inputs and nothing else
    * the menu's `standing_note` marks against the file, over EVERY entry (`marks_report`), in
      both directions: the live-file test asserts it on the Steward's file, and the same
      assertions run on temp copies of the layouts that file passes through at move-in. The one
      exemption is an entry that says it is a rehearsal (the entry-level comment key
      `_rehearsal`), and the check warns for as long as one is in the file

HERMETIC + SAFE: temp settings files and fake manifests; a socket-free proxy harness plus one
in-process fake llama-server on 127.0.0.1; agent ids are uuids minted per run; the only read under
/mnt/vault is the live settings file's shape (skipped when absent). No Letta, no models, no GPU.

Runner: .venv/bin/python3 probes/probe_standing_note_units.py
"""
from __future__ import annotations

import ast
import builtins
import contextlib
import hashlib
import http.client
import http.server
import io
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops"))
import memory_freeze as mf  # noqa: E402
import warm_proxy as wp  # noqa: E402

ALIAS = "synthetic-235b"
OTHER_ALIAS = "synthetic-other"
NAME = "synthetic-being"
HEADING = "SYNTHETIC HEADING"
TEXT = "Synthetic standing-note sentinel paragraph, one line."
CONTENT = HEADING + "\n\n" + TEXT
NOTE = {"role": "system", "content": CONTENT}
NOTE_BYTES = mf.encode(NOTE)
AGENT_ID = "agent-" + str(uuid.uuid4())      # synthetic, minted per run
AGENT_ID_2 = "agent-" + str(uuid.uuid4())
KEY = wp.being_key_for(AGENT_ID)
APPROVED_SHA256 = "40c21f34cf67d8c760ef72f8ad3ae5afad514299d4b06e91dd9a8d705af7b541"
TEMPLATE_235 = ROOT / "probes" / "fixtures" / "qwen235-q3.jinja"
TEMPLATE_30 = ROOT / "probes" / "fixtures" / "qwen30-q8.jinja"
TEMPLATE = TEMPLATE_235.read_text(encoding="utf-8")
LIVE_SETTINGS = Path("/mnt/vault/hearth_settings/standing_notes.json")
# The hermetic guard refuses every read in the live house; the two "if present" tests below pin
# this one file's shape on purpose (the docstring's disclosed read) and name it — reading only.
hermetic_guard.allow_live_read(LIVE_SETTINGS)
CONTEXT_NOTE = {"role": "user", "content": "[Hearth context] synthetic gap note"}
STEWARD = {"role": "user", "content": "synthetic steward message"}
# Review finding 2's reproduction: 20,011 bytes (far under the size bound) whose nesting makes the
# stdlib JSON decoder raise RecursionError rather than a ValueError.
NESTING_BOMB = b'{"_note":' + b"[" * 10000 + b"0" + b"]" * 10000 + b"}"


def sn():
    """The module under test, imported per test so a missing module fails each test plainly."""
    try:
        import standing_note
    except ImportError as e:
        raise AssertionError(f"ops/standing_note.py is missing or broken ({type(e).__name__})") from None
    return standing_note


def system_for(agent_id: str | None, value: str = "alpha beta") -> str:
    """A system message shaped like Letta 0.16.8's renderer (memory_freeze parses it)."""
    if agent_id is None:
        return "Synthetic instructions with no metadata section."
    metadata = (f"<memory_metadata>\n- AGENT_ID: {agent_id}\n- CONVERSATION_ID: default\n"
                "- System prompt last recompiled: 2026-10-03 00:00:00 UTC\n"
                "- 0 previous messages between you and the user are stored in recall memory\n</memory_metadata>")
    return mf.Parsed("Synthetic instructions.", (mf.Block("persona", "Synthetic block.", False, 2000, value),),
                     "", metadata, agent_id, "default").render()


def body_for(agent_id: str | None = AGENT_ID, history=None, value: str = "alpha beta", **fields) -> dict:
    body = {"model": "synthetic-model",
            "messages": [{"role": "system", "content": system_for(agent_id, value)}]
            + (list(history) if history is not None else [dict(STEWARD)]),
            "stream": True, "tool_choice": "auto"}
    body.update(fields)
    return body


def spliced(raw: bytes, last_user: dict) -> bytes:
    """The expected forward, computed independently of the module: `raw` with the note element
    inserted right before the final user element's own bytes (canonical input)."""
    anchor = mf.encode(last_user)
    i = raw.rindex(anchor)
    return raw[:i] + NOTE_BYTES + b"," + raw[i:]


def entry(aliases=(ALIAS,), heading=HEADING, text=TEXT, **extra) -> dict:
    """The first shape (2026-10-03): one note on the entry itself."""
    out = {"aliases": list(aliases), "heading": heading, "text": text}
    out.update(extra)
    return out


def note(text=TEXT, heading=None, aliases=None, handles=None, **extra) -> dict:
    """One note of the per-note-targets shape (2026-10-04)."""
    out = {"text": text}
    if heading is not None:
        out["heading"] = heading
    if aliases is not None:
        out["aliases"] = list(aliases)
    if handles is not None:
        out["handles"] = list(handles)
    out.update(extra)
    return out


def spliced_with(raw: bytes, last_user: dict, content: str) -> bytes:
    """`spliced` for any note content."""
    anchor = mf.encode(last_user)
    i = raw.rindex(anchor)
    return raw[:i] + mf.encode({"role": "system", "content": content}) + b"," + raw[i:]


class Files:
    """Temp settings file + beings dir; every write moves the mtime forward explicitly, so a
    same-size rewrite inside one clock tick is still a change."""

    def __init__(self, root: Path):
        self.root = root
        self.settings = root / "hearth_settings" / "standing_notes.json"
        self.beings = root / "beings"
        self.settings.parent.mkdir(parents=True)
        self.beings.mkdir()
        self._t = 1_700_000_000

    def _stamp(self, path: Path) -> None:
        self._t += 10
        os.utime(path, ns=(self._t * 10**9, self._t * 10**9))

    def write_settings(self, doc=None, raw: bytes | None = None) -> None:
        if raw is None:
            raw = json.dumps({NAME: entry()} if doc is None else doc).encode("utf-8")
        self.settings.write_bytes(raw)
        self._stamp(self.settings)

    def write_manifest(self, name: str = NAME, agent_id: str = AGENT_ID, text: str | None = None) -> Path:
        path = self.beings / f"{name}.yaml"
        if text is None:
            # the shape yaml.safe_dump(sort_keys=False) writes for a prepared home
            text = (f"schema_version: 1\npurpose_profile: prepared_home\nagent_id: {agent_id}\nstatus: active\n"
                    "capabilities:\n  tools: []\nsleeptime:\n  profile: 'off'\n")
        path.write_text(text, encoding="utf-8")
        self._stamp(path)
        return path


class Harness:
    """Drives Handler._chat without sockets (the pattern memory_freeze_proxy_checks uses)."""

    def __init__(self, proxy):
        self.proxy = proxy
        self.forwarded: list[bytes] = []
        self.reply = (True, 200)

    def _forward(self, raw):
        self.forwarded.append(raw)
        return self.reply

    def chat(self, body) -> bytes:
        raw = body if isinstance(body, bytes) else mf.encode(body)
        wp.Handler._chat(self, raw)
        return self.forwarded[-1]


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="standing-note-units-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.files = Files(self.root)

    def make_proxy(self, *, freeze=False, notes=True, template=TEMPLATE, alias=ALIAS, state="state"):
        cfg = wp.Config(0, 0, alias, self.root / state, target_host="127.0.0.1", memory_freeze=freeze,
                        save=False, standing_notes_path=(self.files.settings if notes else None),
                        beings_dir=self.files.beings)
        p = wp.WarmProxy(cfg)
        if template is not None:
            with patch.object(p, "_target_json", return_value=(200, {"chat_template": template}, 0)):
                p._check_target_props()
        return p


# ---------------------------------------------------------------------------
# The Steward's settings file
# ---------------------------------------------------------------------------

class SettingsTests(unittest.TestCase):
    def test_valid_entry_comments_and_content(self):
        data = json.dumps({"_note": "file comment", NAME: entry((ALIAS, OTHER_ALIAS), _note="entry comment")}).encode()
        entries = sn().parse_settings(data)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e.name, NAME)
        self.assertEqual(e.aliases, (ALIAS, OTHER_ALIAS))
        self.assertEqual(e.for_alias(ALIAS), CONTENT)

    def test_empty_heading_sends_the_text_alone(self):
        e = sn().parse_settings(json.dumps({NAME: entry(heading="")}).encode())[0]
        self.assertEqual(e.for_alias(ALIAS), TEXT)
        e = sn().parse_settings(json.dumps({NAME: entry(heading="  ")}).encode())[0]
        self.assertEqual(e.for_alias(ALIAS), TEXT)

    def test_heading_is_optional_and_one_line(self):
        e = sn().parse_settings(json.dumps({NAME: {"aliases": [ALIAS], "text": TEXT}}).encode())[0]
        self.assertEqual(e.for_alias(ALIAS), TEXT)
        for bad in ("TWO\nLINES", "TWO\r\nLINES"):
            with self.subTest(heading=bad), self.assertRaises(sn().SettingsError) as caught:
                sn().parse_settings(json.dumps({NAME: entry(heading=bad)}).encode())
            self.assertEqual(caught.exception.reason, "bad-heading")

    def test_text_is_free_text_carried_verbatim(self):
        text = ("A first synthetic paragraph.\n\nSECOND SYNTHETIC HEADING\nA second paragraph under its own heading."
                "\n\n  A third, indented, with a trailing newline.\n")
        e = sn().parse_settings(json.dumps({NAME: entry(text=text)}).encode())[0]
        self.assertEqual(e.for_alias(ALIAS), HEADING + "\n\n" + text)

    def test_the_note_as_sent_is_bounded(self):
        limit = sn().MAX_NOTE_CHARS
        self.assertEqual(limit, 4000)
        fits = "x" * (limit - len(HEADING) - 2)            # heading + blank line + text == the limit
        self.assertEqual(len(sn().parse_settings(json.dumps({NAME: entry(text=fits)}).encode())[0]
                             .for_alias(ALIAS)), limit)
        self.assertEqual(len(sn().parse_settings(json.dumps({NAME: entry(heading="", text="y" * limit)}).encode())[0]
                             .for_alias(ALIAS)), limit)
        for label, doc in (("text one over", {NAME: entry(text=fits + "x")}),
                           ("no heading, one over", {NAME: entry(heading="", text="y" * (limit + 1))})):
            with self.subTest(case=label), self.assertRaises(sn().SettingsError) as caught:
                sn().parse_settings(json.dumps(doc).encode())
            self.assertEqual(caught.exception.reason, "note-too-long")

    def test_malformed_shapes_are_refused_with_a_content_free_reason(self):
        sentinel = "PRIVATE-SENTINEL-TEXT"
        good = entry(text=sentinel)
        cases = {
            "not json": b"{" + sentinel.encode(),
            "not an object": json.dumps([good]).encode(),
            "name with a space": json.dumps({"Synthetic Being": good}).encode(),
            "dotted path name": json.dumps({"../" + NAME: good}).encode(),
            "hidden name": json.dumps({"." + NAME: good}).encode(),
            "entry not an object": json.dumps({NAME: sentinel}).encode(),
            "missing text": json.dumps({NAME: {"aliases": [ALIAS], "heading": HEADING}}).encode(),
            "unknown key": json.dumps({NAME: entry(text=sentinel, extra=1)}).encode(),
            "empty aliases": json.dumps({NAME: entry(aliases=(), text=sentinel)}).encode(),
            "aliases not a list": json.dumps({NAME: dict(good, aliases=ALIAS)}).encode(),
            "alias not a string": json.dumps({NAME: dict(good, aliases=[1])}).encode(),
            "padded alias": json.dumps({NAME: dict(good, aliases=[" " + ALIAS])}).encode(),
            "heading not a string": json.dumps({NAME: dict(good, heading=5)}).encode(),
            "multi-line heading": json.dumps({NAME: dict(good, heading="A\nB")}).encode(),
            "blank text": json.dumps({NAME: entry(text="   ")}).encode(),
            "note too long": json.dumps({NAME: entry(text=sentinel + "x" * 4000)}).encode(),
            "duplicate name": ('{"%s": %s, "%s": %s}' % (NAME, json.dumps(good), NAME, json.dumps(good))).encode(),
            "invalid utf-8": b'{"' + NAME.encode() + b'": "\xff\xfe"}',
        }
        reasons = set()
        for label, data in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(sn().SettingsError) as caught:
                    sn().parse_settings(data)
                reason = caught.exception.reason
                self.assertIsInstance(reason, str)
                self.assertTrue(0 < len(reason) <= 40, reason)
                self.assertNotIn(sentinel, reason + str(caught.exception))
                reasons.add(reason)
        self.assertGreater(len(reasons), 5, "reasons should say which part was wrong")

    def test_a_note_that_cannot_be_encoded_is_refused_as_malformed(self):
        # json.dumps escapes the lone surrogate (\ud800 as six ASCII characters): valid JSON whose
        # decoded string can never be encoded as UTF-8, so it could never be sent.
        for label, doc in (("text", {NAME: entry(text=TEXT + "\ud800")}),
                           ("heading", {NAME: entry(heading=HEADING + "\udfff")})):
            with self.subTest(field=label):
                with self.assertRaises(sn().SettingsError) as caught:
                    sn().parse_settings(json.dumps(doc).encode())
                self.assertEqual(caught.exception.reason, "unencodable-text")

    def test_excessive_nesting_is_refused_as_malformed(self):
        self.assertEqual(len(NESTING_BOMB), 20011)
        with self.assertRaises(sn().SettingsError) as caught:
            sn().parse_settings(NESTING_BOMB)
        self.assertEqual(caught.exception.reason, "too-deep")

    def test_shipped_example_parses_and_is_neutral(self):
        raw = (ROOT / "ops" / "standing_notes.example.json").read_bytes()
        entries = sn().parse_settings(raw)
        self.assertGreaterEqual(len(entries), 1)
        for e in entries:
            sent = [e.for_alias(a) for a in e.aliases] + [e.for_handle(h) for h in e.handles]
            for content in sent:
                self.assertNotIn("Grant", content)             # placeholder text, not the Steward's paragraphs
                self.assertNotIn("friend, not your user", content)
            self.assertNotIn("qwen3-235b-2507", e.aliases)      # the example turns nothing on
            self.assertFalse(set(e.handles) & {"openai/gpt-4o", "openai/gpt-4o-2024-11-20", "openai/gpt-4o-aug"})
        self.assertTrue(any(len(e.notes) >= 2 and any(n.handles for n in e.notes) for e in entries),
                        "the example shows the per-note shape: two notes, one with handles")

    def test_live_settings_file_shape_if_present(self):
        """The live file's SHAPE only — its text is the Steward's and is never printed or compared."""
        if not LIVE_SETTINGS.exists():
            self.skipTest("no live settings file on this host (a missing file = the feature is off)")
        try:
            entries = sn().parse_settings(LIVE_SETTINGS.read_bytes())
        except sn().SettingsError as e:
            self.fail(f"live settings file is malformed: {e.reason}")
        self.assertGreaterEqual(len(entries), 1, "live file has no entry")
        for e in entries:
            self.assertTrue(all(isinstance(a, str) and a for a in e.aliases + e.handles))
            self.assertTrue(all(e.for_alias(a) for a in e.aliases) and all(e.for_handle(h) for h in e.handles),
                            "a target composes to no text")

    def test_live_notes_agree_with_the_menu_if_present(self):
        """The Steward's live file against the menu — structure only, never a word of a note, and
        read-only. Over EVERY entry: no body is listed both ways (alias X and handle openai-proxy/X —
        its warm proxy and the Hearth would both send), and model_options.json's `standing_note`
        marks agree with what the file sends, in BOTH directions (`live_layout_problems`, below,
        which is also run on temp copies of the layouts the file passes through at move-in).

        Rewritten 2026-10-09 (Stream N1). Until then this test read ONE entry — the placeholder's,
        else the first — and required of it the first resident's reviewed wording: an 861-character
        proxy message, GPT-4o's note equal to its MEMORY part, and no warm-proxy body among the
        handles. The decided move-in edits break all three (the Qwen3.5-27B and DeepSeek V4 Flash
        take their note BY HANDLE; a second being's entry has neither the 2507 aliases nor GPT-4o).
        The lengths are gone on purpose: they pinned one being's words, which are the Steward's to
        change, and with two beings in the file there is no "the" note to measure.

        Strict again since fix round 1 (the independent review's finding 2): a note on a row the
        menu does not mark, and a kind the mark does not name, are failures here as they were
        before the rewrite — a note on the wrong body is exactly what the marks exist to catch.
        The one exemption is explicit and narrow: an entry that carries the entry-level comment key
        `"_rehearsal"` (a disposable home in a live rehearsal) is left out of the comparison, and
        `ops/standing_note.py --check` warns for as long as such an entry is in the file."""
        if not LIVE_SETTINGS.exists():
            self.skipTest("no live settings file on this host")
        opts = json.loads((ROOT / "model_options.json").read_text(encoding="utf-8"))
        self.assertEqual(live_layout_problems(LIVE_SETTINGS.read_bytes(), opts), [])

def layout_problems(entries, menu: dict) -> list[str]:
    """What must hold between a notes file's entries and the menu's rows, as plain lines (empty =
    it holds). Names, menu values and note KINDS (explicit kind or the first word of a heading) only.
      - every target composes to text;
      - no entry lists a body both ways — re-stated here from the two lists, independently of the
        parser's own guard, so a regression in that guard shows on the live file;
      - the menu's marks and the file agree, over every entry that is not a rehearsal entry
        (`marks_report`, the ONE definition `ops/standing_note.py --check` prints from), in both
        directions: a marked row is noted, a noted row is marked, and the kinds sent there, taken
        together, are exactly the kinds the mark names. EVERY problem it reports is a failure —
        a marked row that receives a note without a kind or heading included: its mark cannot be checked,
        and that is surfaced, never dropped."""
    m, problems = sn(), []
    if not entries:
        problems.append("the file has no entry")
    for e in entries:
        if not (all(e.for_alias(a) for a in e.aliases) and all(e.for_handle(h) for h in e.handles)):
            problems.append(f"{e.name}: a target composes to no text")
        both = sorted(set(e.aliases) & {h[len("openai-proxy/"):] for h in e.handles if h.startswith("openai-proxy/")})
        if both:
            problems.append(f"{e.name}: listed both ways, by alias and by handle: {', '.join(both)}")
    for p in m.marks_report(entries, menu):
        if p.code == "unmarked":
            problems.append(f"unmarked: {p.value} — the file sends {list(p.kinds)} there for {list(p.names)}, "
                            "and that menu row carries no mark")
        elif p.code == "mark-uncovered":
            problems.append(f"mark-uncovered: {p.value} — the mark is {p.mark!r}, and no entry notes that row")
        elif p.code == "mark-unverified":
            problems.append(f"mark-unverified: {p.value} — the mark is {p.mark!r}, and a note without a kind or heading "
                            f"from {list(p.headless)} is sent there, so the mark cannot be checked. Named by the "
                            f"mark and not supplied by a named note: {list(p.missing)}")
        else:
            problems.append(f"{p.code}: {p.value} — the mark is {p.mark!r}, the file sends {list(p.kinds)} there "
                            f"for {list(p.names)}: missing {list(p.missing)}, extra {list(p.extra)}")
    return problems

def live_layout_problems(data: bytes, opts: dict) -> list[str]:
    """layout_problems() of a notes file's bytes against a model_options.json document."""
    m = sn()
    try:
        entries = m.parse_settings(data)
    except m.SettingsError as e:
        return [f"the file is malformed: {e.reason}"]
    return layout_problems(entries, m.menu_rows(opts))


# ---------------------------------------------------------------------------
# The live file's layout against the menu, on temp copies (Stream N1, 2026-10-09)
# ---------------------------------------------------------------------------
# The bodies the decided move-in edits name (cheat sheet §2). Menu values and proxy aliases are
# public identifiers; every being name and every word of every note below is synthetic.

Q235, Q30 = "qwen3-235b-2507", "qwen3-30b-a3b-2507"          # warm-proxy aliases; the 30B has no menu row
GPT4O = ("openai/gpt-4o", "openai/gpt-4o-2024-11-20", "openai/gpt-4o-aug")
Q27, Q122 = "openai-proxy/qwen3.5-27b", "openai-proxy/qwen3.5-122b"
DSV4 = "openai-proxy/deepseek-v4-flash"
TODAY_MARKS = {**{h: "memory" for h in GPT4O}, "openai-proxy/" + Q235: "relational+memory"}
ONE_BEING_MARKS = {**TODAY_MARKS, Q27: "memory", DSV4: "memory"}
TWO_BEINGS_MARKS = {**TODAY_MARKS, Q27: "relational+memory", Q122: "relational+memory", DSV4: "memory"}
# Lengths chosen so the OLD test's two magic numbers held on these synthetic words too (861 for the
# proxy's message, 349 for GPT-4o's): what the old assertions failed on was the layout, not the
# wording (the red run is in the Stream N1 report).
SYN_MEMORY = "Synthetic memory paragraph. " + "m" * (341 - 28)
SYN_RELATIONAL = "Synthetic relational paragraph. " + "r" * (492 - 32)


def layout_menu(marks: dict) -> dict:
    """A menu shaped like model_options.json, holding the rows these layouts name and one that needs no note."""
    def rows(*values):
        return [dict({"label": "Synthetic label", "value": v}, **({"standing_note": marks[v]} if v in marks else {}))
                for v in values]
    return {"api_models": rows(*GPT4O, "anthropic/claude-sonnet-4-6"),
            "local_models": rows("openai-proxy/" + Q235, Q27, Q122, DSV4, DSV4 + "-2box")}


def first_being_notes(*more_memory_handles: str) -> dict:
    """The live entry's layout (WARM_PROXY.md, "The Steward's file"): both paragraphs on the two
    Qwen3-2507 aliases, MEMORY also on the GPT-4o handles — plus the handles move-in adds to MEMORY."""
    return {"notes": [note(SYN_RELATIONAL, heading="RELATIONAL STYLE", aliases=[Q235, Q30]),
                      note(SYN_MEMORY, heading="MEMORY", aliases=[Q235, Q30],
                           handles=[*GPT4O, *more_memory_handles])]}


def second_being_notes() -> dict:
    """The second being's entry as the cheat sheet describes it: MEMORY and RELATIONAL STYLE, each on
    the 27B and the 122B, both by handle; nothing by alias, nothing on an API model."""
    return {"notes": [note("Synthetic memory paragraph, second being.", heading="MEMORY", handles=[Q27, Q122]),
                      note("Synthetic relational paragraph, second being.", heading="RELATIONAL STYLE",
                           handles=[Q27, Q122])]}


class LiveLayoutTests(unittest.TestCase):
    """What the suite's live-file test asserts, run on temp copies of the layouts the live file
    passes through: (a) today's, under the placeholder key; (b) one being after the decided move-in
    edits; (c) two beings; (d) a live rehearsal, whose entries say so. Then the disagreements it
    must fail on, in both directions."""

    def problems(self, doc: dict, marks: dict) -> list[str]:
        return live_layout_problems(json.dumps(doc).encode(), layout_menu(marks))

    def test_a_todays_file_under_the_placeholder_key(self):
        self.assertEqual(self.problems({"_note": "synthetic comment", "SET-AT-MOVE-IN": first_being_notes()},
                                       TODAY_MARKS), [])

    def test_b_one_being_with_the_27b_and_deepseek_by_handle(self):
        self.assertEqual(self.problems({NAME: first_being_notes(Q27, DSV4)}, ONE_BEING_MARKS), [])

    def test_c_two_beings_the_second_on_the_27b_and_the_122b_by_handle(self):
        first, second = first_being_notes(Q27, DSV4), second_being_notes()
        self.assertEqual(self.problems({NAME: first, SECOND: second}, TWO_BEINGS_MARKS), [])
        self.assertEqual(self.problems({SECOND: second, NAME: first}, TWO_BEINGS_MARKS), [])   # either order

    def test_d_a_rehearsal_entry_says_so_and_is_left_out_of_the_comparison(self):
        """The layout the live file was in on 2026-10-09: the placeholder entry, plus two disposable
        homes rehearsing the move-in — one with a marker note under its own heading on a GPT-4o
        handle, the 27B and DeepSeek V4 Flash; one with both paragraphs on the 27B and the 122B —
        and the menu's marks not yet moved. Fix round 1, finding 2: such an entry now SAYS it is a
        rehearsal, with the entry-level comment key "_rehearsal", and only then is it left out."""
        rehearsal_one = {"_rehearsal": "dress rehearsal, remove after",
                         "notes": [note("Synthetic marker paragraph.", heading="REHEARSAL NOTE",
                                        handles=[GPT4O[1], DSV4, Q27])]}
        rehearsal_two = dict(second_being_notes(), _rehearsal="dress rehearsal, remove after")
        doc = {"SET-AT-MOVE-IN": first_being_notes(), "synthetic-rehearsal-a": rehearsal_one,
               "synthetic-rehearsal-b": rehearsal_two}
        self.assertEqual(self.problems(doc, TODAY_MARKS), [])
        # the SAME file without the key: every one of those notes is a disagreement, and fails
        del rehearsal_one["_rehearsal"], rehearsal_two["_rehearsal"]
        got = self.problems(doc, TODAY_MARKS)
        self.assertEqual(sorted(p.split(":")[0] for p in got),
                         ["mark-differs", "unmarked", "unmarked", "unmarked"], got)
        self.assertIn("extra ['rehearsal']", next(p for p in got if p.startswith("mark-differs: " + GPT4O[1])))
        # one entry's key exempts that entry and no other
        rehearsal_one["_rehearsal"] = "dress rehearsal"
        got = self.problems(doc, TODAY_MARKS)
        self.assertEqual(sorted(p.split(":")[0] for p in got), ["unmarked", "unmarked"], got)   # the 27B, the 122B
        self.assertTrue(all("synthetic-rehearsal-b" in p and "synthetic-rehearsal-a" not in p for p in got), got)

    def test_a_rehearsal_entry_cannot_stand_in_for_a_resident(self):
        """Left out means left out both ways: a rehearsal entry's notes break no mark, and keep none."""
        doc = {"synthetic-rehearsal-a": dict(first_being_notes(), _rehearsal="dress rehearsal")}
        got = self.problems(doc, TODAY_MARKS)
        self.assertEqual([p.split(":")[0] for p in got], ["mark-uncovered"] * 4, got)

    def test_the_rehearsal_key_counts_on_the_entry_only(self):
        # on a NOTE it is the comment it always was, and exempts nothing
        doc = {NAME: {"notes": [note(SYN_RELATIONAL, heading="RELATIONAL STYLE", aliases=[Q235, Q30],
                                     handles=[GPT4O[0]], _rehearsal="not an entry-level key"),
                                note(SYN_MEMORY, heading="MEMORY", aliases=[Q235, Q30], handles=list(GPT4O))]}}
        got = self.problems(doc, TODAY_MARKS)
        self.assertEqual(len(got), 1, got)
        self.assertTrue(got[0].startswith("mark-differs: " + GPT4O[0]), got)
        # at the top of the file it is a file comment, and exempts nothing either
        doc = {"_rehearsal": "a file-level comment", NAME: first_being_notes(Q27, DSV4)}
        self.assertEqual([p.split(":")[0] for p in self.problems(doc, TODAY_MARKS)], ["unmarked", "unmarked"])

    def test_a_note_without_its_mark_and_a_mark_without_its_note_both_fail(self):
        # the handles landed and the menu's marks were forgotten: two noted rows without a mark
        got = self.problems({NAME: first_being_notes(Q27, DSV4)}, TODAY_MARKS)
        self.assertEqual([p.split(":")[0] for p in got], ["unmarked", "unmarked"], got)
        self.assertTrue(Q27 in got[0] and DSV4 in got[1], got)
        # the marks landed, and the handles were forgotten: two marked rows no entry notes
        got = self.problems({NAME: first_being_notes()}, ONE_BEING_MARKS)
        self.assertEqual([p.split(":")[0] for p in got], ["mark-uncovered", "mark-uncovered"], got)
        self.assertTrue(Q27 in got[0] and DSV4 in got[1], got)
        # a typed-wrong handle leaves its real row marked and bare
        got = self.problems({NAME: first_being_notes(Q27.upper(), DSV4)}, ONE_BEING_MARKS)
        self.assertEqual([p.split(":")[0] for p in got], ["mark-uncovered"], got)
        self.assertIn(Q27, got[0])
        # a handle that is ANOTHER body's: that body is noted without a mark
        got = self.problems({"SET-AT-MOVE-IN": first_being_notes("anthropic/claude-sonnet-4-6")}, TODAY_MARKS)
        self.assertEqual(len(got), 1, got)
        self.assertTrue(got[0].startswith("unmarked: anthropic/claude-sonnet-4-6"), got)

    def test_a_kind_on_a_body_whose_mark_does_not_name_it_fails(self):
        """The independent review's reproduction (fix round 1, finding 2): today's layout and today's
        marks, with `openai/gpt-4o` added to the RELATIONAL STYLE note's handles. GPT-4o then
        receives RELATIONAL STYLE + MEMORY while its mark promises MEMORY. The first rewrite of the
        live-file test returned no problem for this; the test it replaced failed on it."""
        doc = {"SET-AT-MOVE-IN": first_being_notes()}
        doc["SET-AT-MOVE-IN"]["notes"][0]["handles"] = [GPT4O[0]]
        got = self.problems(doc, TODAY_MARKS)
        self.assertEqual(len(got), 1, got)
        self.assertTrue(got[0].startswith("mark-differs: " + GPT4O[0]), got)
        self.assertIn("extra ['relational']", got[0])
        self.assertIn("missing []", got[0])
        self.assertNotIn("Synthetic", got[0])                    # kinds, never words

    def test_a_kind_the_mark_names_that_no_being_receives_fails(self):
        first, second = first_being_notes(Q27, DSV4), second_being_notes()
        second["notes"][1]["handles"] = [Q27]                    # RELATIONAL STYLE lost the 122B
        got = self.problems({NAME: first, SECOND: second}, TWO_BEINGS_MARKS)
        self.assertEqual(len(got), 1, got)
        self.assertTrue(got[0].startswith("mark-differs: " + Q122), got)
        self.assertIn("missing ['relational']", got[0])          # the kind that is missing — never words
        self.assertNotIn("Synthetic", got[0])
        # ...and the first being alone, on a body marked for both paragraphs, is short of one
        got = self.problems({NAME: first_being_notes(Q27, DSV4)}, TWO_BEINGS_MARKS)
        self.assertEqual(sorted(p.split(":")[0] for p in got), ["mark-differs", "mark-uncovered"], got)
        # the 235B's RELATIONAL STYLE note loses its alias: the mark says both, one arrives
        doc = {NAME: {"notes": [note(SYN_RELATIONAL, heading="RELATIONAL STYLE", aliases=[Q30]),
                                note(SYN_MEMORY, heading="MEMORY", aliases=[Q235, Q30], handles=list(GPT4O))]}}
        got = self.problems(doc, TODAY_MARKS)
        self.assertEqual(len(got), 1, got)
        self.assertTrue(got[0].startswith("mark-differs: openai-proxy/" + Q235), got)

    def test_a_note_without_a_heading_cannot_hide_a_missing_kind(self):
        """Fix round 1, finding 3 of the independent review. One note without a heading used to
        switch off the comparison for the whole menu row — for every other note and every other
        being on it — and the row simply dropped out of this test. A note without a kind or heading
        stays legal; it cannot vouch for a mark, so the row is surfaced as unverified."""
        row = "openai-proxy/" + Q235
        both_kinds = {row: "relational+memory"}
        # the reviewer's two-being case: one being's MEMORY note, ANOTHER being's marker note with
        # no heading on the same body. No RELATIONAL STYLE heading anywhere.
        doc = {NAME: {"notes": [note(SYN_MEMORY, heading="MEMORY", aliases=[Q235])]},
               SECOND: {"notes": [note("Synthetic marker, no heading.", aliases=[Q235])]}}
        got = self.problems(doc, both_kinds)
        self.assertEqual(len(got), 1, got)
        self.assertTrue(got[0].startswith("mark-unverified: " + row), got)
        self.assertIn("not supplied by a named note: ['relational']", got[0])
        self.assertIn(f"without a kind or heading from ['{SECOND}']", got[0])
        self.assertNotIn("Synthetic", got[0])
        # the same inside one being's entry
        doc = {NAME: {"notes": [note(SYN_MEMORY, heading="MEMORY", aliases=[Q235]),
                                note("Synthetic marker, no heading.", aliases=[Q235])]}}
        got = self.problems(doc, both_kinds)
        self.assertEqual([p.split(":")[0] for p in got], ["mark-unverified"], got)
        # headed kinds are still compared: a headed kind the mark does not name is a provable extra
        doc = {NAME: {"notes": [note(SYN_RELATIONAL, heading="RELATIONAL STYLE", aliases=[Q235]),
                                note("Synthetic marker, no heading.", aliases=[Q235])]}}
        got = self.problems(doc, {row: "memory"})
        self.assertEqual([p.split(":")[0] for p in got], ["mark-differs", "mark-unverified"], got)
        self.assertIn("extra ['relational']", got[0])
        self.assertIn("not supplied by a named note: ['memory']", got[1])
        # every named kind arrives under its heading, plus one note without: still not verifiable
        doc = {NAME: {"notes": [note(SYN_MEMORY, heading="MEMORY", aliases=[Q235]),
                                note("Synthetic extra, no heading.", aliases=[Q235])]}}
        got = self.problems(doc, {row: "memory"})
        self.assertEqual([p.split(":")[0] for p in got], ["mark-unverified"], got)
        self.assertIn("not supplied by a named note: []", got[0])
        # on a row the menu does not mark, it is an unmarked note like any other
        doc = {"SET-AT-MOVE-IN": first_being_notes(),
               NAME: {"notes": [note("Synthetic marker, no heading.", handles=[Q27])]}}
        got = self.problems(doc, TODAY_MARKS)
        self.assertEqual(len(got), 1, got)
        self.assertTrue(got[0].startswith("unmarked: " + Q27), got)
        # a rehearsal entry's note without a heading is left out, as all its notes are
        doc = {"SET-AT-MOVE-IN": first_being_notes(),
               SECOND: {"_rehearsal": "dress rehearsal",
                        "notes": [note("Synthetic marker, no heading.", aliases=[Q235], handles=[GPT4O[0], Q27])]}}
        self.assertEqual(self.problems(doc, TODAY_MARKS), [])

    def test_a_body_listed_both_ways_is_caught_without_the_parsers_help(self):
        m = sn()
        doc = {NAME: {"notes": [note("Synthetic.", heading="MEMORY", aliases=[Q235],
                                     handles=["openai-proxy/" + Q235])]}}
        with self.assertRaises(m.SettingsError) as caught:       # the parser's own guard
            m.parse_settings(json.dumps(doc).encode())
        self.assertEqual(caught.exception.reason, "double-delivery")
        self.assertEqual(live_layout_problems(json.dumps(doc).encode(), layout_menu(TODAY_MARKS)),
                         ["the file is malformed: double-delivery"])
        # the same entry, built past the parser: the test's own statement of the rule still holds
        entry = m.Entry(NAME, (m.Note("MEMORY", "Synthetic.", (Q235,), ("openai-proxy/" + Q235,)),))
        got = layout_problems([entry], m.menu_rows(layout_menu({"openai-proxy/" + Q235: "memory"})))
        self.assertEqual(got, [f"{NAME}: listed both ways, by alias and by handle: {Q235}"])
        # a warm-proxy body by handle WITHOUT its alias is the decided 27B layout, and is fine
        entry = m.Entry(NAME, (m.Note("MEMORY", "Synthetic.", (), (Q27,)),))
        self.assertEqual(layout_problems([entry], m.menu_rows(layout_menu({Q27: "memory"}))), [])

    def test_the_problems_never_carry_a_word_of_a_note(self):
        doc = {NAME: {"notes": [note("PRIVATE-SENTINEL words.", heading="MEMORY PRIVATE-SENTINEL-HEADING-TAIL",
                                     handles=[Q27, "anthropic/claude-sonnet-4-6"])]}}
        got = "\n".join(self.problems(doc, {Q27: "relational+memory", Q122: "memory"}))
        self.assertIn("mark-differs", got)                       # the 27B: marked for two kinds, one arrives
        self.assertIn("mark-uncovered", got)                     # the 122B: marked, no note
        self.assertIn("unmarked: anthropic/claude-sonnet-4-6", got)   # a noted row the menu does not mark
        self.assertNotIn("PRIVATE-SENTINEL", got)                # not the text, and not a heading past its first word
        broken = json.dumps(doc).encode()[:-1]
        self.assertEqual(live_layout_problems(broken, layout_menu(TODAY_MARKS)), ["the file is malformed: not-json"])


# ---------------------------------------------------------------------------
# Per-note targets (Stream I, 2026-10-04): aliases for the warm proxy, handles for the Hearth
# ---------------------------------------------------------------------------

API_HANDLE = "openai/gpt-4o-2024-11-20"


class NotesShapeTests(unittest.TestCase):
    def test_notes_compose_per_target_in_file_order(self):
        doc = {NAME: {"_note": "comment", "notes": [
            note("first text", heading="FIRST", aliases=[ALIAS]),
            note("second text", heading="SECOND", aliases=[ALIAS, OTHER_ALIAS], handles=[API_HANDLE]),
            note("third text, no heading", aliases=[OTHER_ALIAS], _note="comment"),
        ]}}
        e = sn().parse_settings(json.dumps(doc).encode())[0]
        self.assertEqual(len(e.notes), 3)
        self.assertEqual(e.for_alias(ALIAS), "FIRST\n\nfirst text\n\nSECOND\n\nsecond text")
        self.assertEqual(e.for_alias(OTHER_ALIAS), "SECOND\n\nsecond text\n\nthird text, no heading")
        self.assertEqual(e.for_handle(API_HANDLE), "SECOND\n\nsecond text")
        self.assertIsNone(e.for_alias("synthetic-unlisted"))
        self.assertIsNone(e.for_handle("openai/synthetic-unlisted"))
        self.assertEqual((e.aliases, e.handles), ((ALIAS, OTHER_ALIAS), (API_HANDLE,)))

    def test_the_first_shape_reads_as_one_note_without_handles(self):
        e = sn().parse_settings(json.dumps({NAME: entry()}).encode())[0]
        self.assertEqual(len(e.notes), 1)
        self.assertEqual((e.aliases, e.handles), ((ALIAS,), ()))
        self.assertEqual(e.for_alias(ALIAS), CONTENT)

    def test_two_notes_compose_byte_identically_to_the_one_note_they_replace(self):
        # The live note's layout: heading, blank line, text, blank line, heading, blank line, text.
        one = {NAME: entry(heading="RELATIONAL STYLE", text="Relational text.\n\nMEMORY\n\nMemory text.")}
        two = {NAME: {"notes": [note("Relational text.", heading="RELATIONAL STYLE", aliases=[ALIAS]),
                                note("Memory text.", heading="MEMORY", aliases=[ALIAS], handles=[API_HANDLE])]}}
        old, new = (sn().parse_settings(json.dumps(d).encode())[0] for d in (one, two))
        self.assertEqual(new.for_alias(ALIAS).encode(), old.for_alias(ALIAS).encode())
        self.assertEqual(new.for_handle(API_HANDLE), "MEMORY\n\nMemory text.")

    def test_malformed_per_note_shapes_are_refused(self):
        sentinel = "PRIVATE-SENTINEL-TEXT"
        good = note(sentinel, heading="H", aliases=[ALIAS])
        cases = {
            "notes not a list": {NAME: {"notes": good}},
            "notes empty": {NAME: {"notes": []}},
            "note not an object": {NAME: {"notes": [sentinel]}},
            "unknown note key": {NAME: {"notes": [dict(good, extra=1)]}},
            "note without text": {NAME: {"notes": [{"aliases": [ALIAS]}]}},
            "note without targets": {NAME: {"notes": [note(sentinel)]}},
            "empty aliases": {NAME: {"notes": [note(sentinel, aliases=[])]}},
            "handles not a list": {NAME: {"notes": [dict(note(sentinel, aliases=[ALIAS]), handles=API_HANDLE)]}},
            "padded handle": {NAME: {"notes": [note(sentinel, handles=[" " + API_HANDLE])]}},
            "both shapes at once": {NAME: dict(entry(text=sentinel), notes=[good])},
            "a handle on the first shape": {NAME: dict(entry(text=sentinel), handles=[API_HANDLE])},
            "multi-line heading": {NAME: {"notes": [note(sentinel, heading="A\nB", aliases=[ALIAS])]}},
            "blank text": {NAME: {"notes": [note("  ", aliases=[ALIAS])]}},
            "unencodable text": {NAME: {"notes": [note(sentinel + "\ud800", aliases=[ALIAS])]}},
            # the same body twice: its warm proxy and the Hearth would both send the note
            "double delivery": {NAME: {"notes": [note(sentinel, aliases=[ALIAS]),
                                                 note("y", handles=["openai-proxy/" + ALIAS])]}},
            "one target over the bound": {NAME: {"notes": [note("x" * 2000, aliases=[ALIAS]),
                                                           note("y" * 2000, aliases=[ALIAS])]}},
        }
        for label, doc in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(sn().SettingsError) as caught:
                    sn().parse_settings(json.dumps(doc).encode())
                self.assertTrue(0 < len(caught.exception.reason) <= 40)
                self.assertNotIn(sentinel, str(caught.exception))

    def test_the_bound_is_per_message_sent(self):
        # 2,000 + 2,000 characters on two DIFFERENT targets: each message stays under the bound.
        doc = {NAME: {"notes": [note("x" * 2000, aliases=[ALIAS]), note("y" * 2000, handles=[API_HANDLE])]}}
        e = sn().parse_settings(json.dumps(doc).encode())[0]
        self.assertEqual((len(e.for_alias(ALIAS)), len(e.for_handle(API_HANDLE))), (2000, 2000))

    def test_the_bound_is_exact_across_notes_with_headings(self):
        """The parser measures each target's composed message by arithmetic (it builds nothing);
        this pins that arithmetic to compose() at the edge: two headed notes on one alias are
        accepted at exactly MAX_NOTE_CHARS and refused one character over."""
        m = sn()
        x = "x" * 1000
        fixed = len("A\n\n") + len("\n\n") + len("B\n\n")          # heading A, note gap, heading B
        y = "y" * (m.MAX_NOTE_CHARS - fixed - len(x))
        doc = {NAME: {"notes": [note(x, heading="A", aliases=[ALIAS]),
                                note(y, heading="B", aliases=[ALIAS], handles=[API_HANDLE])]}}
        e = m.parse_settings(json.dumps(doc).encode())[0]
        self.assertEqual(len(e.for_alias(ALIAS)), m.MAX_NOTE_CHARS)
        self.assertEqual(e.for_alias(ALIAS), "A\n\n" + x + "\n\nB\n\n" + y)
        self.assertEqual(len(e.for_handle(API_HANDLE)), len("B\n\n") + len(y))     # the handle sees one note
        doc[NAME]["notes"][1]["text"] = y + "y"
        with self.assertRaises(m.SettingsError) as caught:
            m.parse_settings(json.dumps(doc).encode())
        self.assertEqual(caught.exception.reason, "note-too-long")

    def test_a_target_repeated_in_one_note_counts_once(self):
        """Confirming-pass finding (Codex, 2026-10-04): a target repeated in a note's OWN list was always
        legal and composes the note once; the first length arithmetic counted it per occurrence and
        refused a legal file (which turns the whole file off, unrelated entries included). Pinned for
        the old shape, per-note aliases and per-note handles at exactly the bound; the same target on
        two DISTINCT notes still adds a block and a separator."""
        m = sn()
        text = "x" * m.MAX_NOTE_CHARS                              # exactly the bound, no heading
        docs = {
            "old shape": {NAME: {"text": text, "aliases": [ALIAS, ALIAS]}},
            "per-note aliases": {NAME: {"notes": [note(text, aliases=[ALIAS, ALIAS, ALIAS])]}},
            "per-note handles": {NAME: {"notes": [note(text, handles=[API_HANDLE, API_HANDLE])]}},
        }
        for label, doc in docs.items():
            with self.subTest(case=label):
                e = m.parse_settings(json.dumps(doc).encode())[0]
                got = e.for_handle(API_HANDLE) if "handles" in label else e.for_alias(ALIAS)
                self.assertEqual(got, text)
                self.assertEqual(e.aliases.count(ALIAS) + e.handles.count(API_HANDLE), 1)   # listed once
        two = [note("x" * 2000, aliases=[ALIAS, ALIAS]), note("y" * 1998, aliases=[ALIAS])]
        e = m.parse_settings(json.dumps({NAME: {"notes": two}}).encode())[0]
        self.assertEqual(len(e.for_alias(ALIAS)), m.MAX_NOTE_CHARS)        # 2000 + 2 + 1998
        two[1]["text"] += "y"
        with self.assertRaises(m.SettingsError) as caught:
            m.parse_settings(json.dumps({NAME: {"notes": two}}).encode())
        self.assertEqual(caught.exception.reason, "note-too-long")

    def test_an_oversized_file_is_refused_without_building_any_message(self):
        """Review finding (Codex, 2026-10-04): the eager check composed one message per target
        before measuring any, so a malformed file under MAX_FILE_BYTES — a 120,000-character text
        on 5,000 aliases, about 164 KB — demanded ~600 MB before it was refused (MemoryError in a
        128 MiB process; main refused it in a millisecond). Now both shapes are refused by length
        arithmetic: compose() is never called while parsing, and the peak allocation stays a
        small multiple of the file."""
        m = sn()
        many = ["x" + str(i) for i in range(5000)]
        docs = {
            "first shape, one huge note": {NAME: {"heading": "H", "text": "x" * 120000, "aliases": many}},
            "per-note shape, two notes that only overflow together": {NAME: {"notes": [
                note("x" * 3000, heading="H", aliases=many), note("y" * 3000, heading="H2", aliases=many)]}},
        }
        for label, doc in docs.items():
            data = json.dumps(doc).encode()
            self.assertLess(len(data), m.MAX_FILE_BYTES)
            with self.subTest(case=label):
                with patch.object(m, "compose", wraps=m.compose) as composed:
                    tracemalloc.start()
                    try:
                        with self.assertRaises(m.SettingsError) as caught:
                            m.parse_settings(data)
                        _current, peak = tracemalloc.get_traced_memory()
                    finally:
                        tracemalloc.stop()
                self.assertEqual(caught.exception.reason, "note-too-long")
                self.assertEqual(composed.call_count, 0, "a message was composed while validating")
                # Linear in the file (Python objects per alias: ~2 MB for 10,000 small strings), never
                # targets x text: the eager form needed ~30 MB here and ~600 MB for the first shape.
                self.assertLess(peak, 8 * 1024 * 1024, f"peak {peak:,} bytes while parsing {len(data):,}")

    def test_model_options_mark_the_bodies_that_need_a_note(self):
        """model_options.json carries a machine-readable `standing_note` on the bodies the measurements
        named (labels untouched): the 235B gets both paragraphs through its warm proxy, the three
        GPT-4o handles get the memory paragraph through the Hearth. Those four are pinned by value.

        Since 2026-10-09 (Stream N1) a mark on ANOTHER row is no longer a failure here: the decided
        move-in edits add the Qwen3.5-27B's mark with its note, and an exact list would have turned
        the suite red on that planned change. A further mark must be well formed (lower-case kinds
        joined by "+", none twice); what it must AGREE with is the live file:
        `test_live_notes_agree_with_the_menu_if_present` asserts that every mark is kept, and
        `--check` reports every difference in either direction."""
        opts = json.loads((ROOT / "model_options.json").read_text(encoding="utf-8"))
        marked = {m["value"]: m["standing_note"] for group in opts.values() for m in group
                  if isinstance(m, dict) and "standing_note" in m}
        measured = {"openai/gpt-4o": "memory", "openai/gpt-4o-2024-11-20": "memory",
                    "openai/gpt-4o-aug": "memory", "openai-proxy/qwen3-235b-2507": "relational+memory"}
        self.assertEqual({value: marked.get(value) for value in measured}, measured)
        for value, mark in marked.items():
            kinds = mark.split("+") if isinstance(mark, str) else []
            self.assertTrue(kinds and all(re.fullmatch(r"[a-z][a-z0-9]*", k) for k in kinds)
                            and len(set(kinds)) == len(kinds), f"{value}: a malformed mark {mark!r}")
        for group in opts.values():
            for m in group:
                self.assertLessEqual(set(m), {"label", "value", "standing_note"}, m.get("value"))
        # the check reads exactly these rows and marks
        self.assertEqual(sn().menu_rows(opts), {m["value"]: m.get("standing_note")
                                                for group in opts.values() for m in group})

    def test_an_entry_level_rehearsal_key_is_a_legal_comment_and_is_remembered(self):
        """Fix round 1, finding 2. Keys starting with `_` were always legal comments, at any level;
        that stays true. A string entry-level `_rehearsal` is additionally REMEMBERED,
        so a disposable home's entry in a live rehearsal can say what it is. It changes
        nothing about what is delivered."""
        m = sn()

        def parsed(value):
            return m.parse_settings(json.dumps({NAME: value}).encode())[0]

        plain = {"notes": [note(aliases=[ALIAS], handles=[API_HANDLE])]}
        self.assertIs(parsed(plain).rehearsal, False)
        self.assertIs(parsed(dict(plain, _note="any other comment")).rehearsal, False)
        for value in ("dress rehearsal, remove after", "", True, None, 1):
            with self.subTest(value=value):
                e = parsed(dict(plain, _rehearsal=value))
                self.assertIs(e.rehearsal, isinstance(value, str))
                self.assertEqual((e.for_alias(ALIAS), e.for_handle(API_HANDLE)), (TEXT, TEXT))   # delivery unchanged
        self.assertIs(parsed(entry(_rehearsal="the first shape too")).rehearsal, True)
        # on a note, and at the top of the file, it is only a comment
        self.assertIs(parsed({"notes": [note(aliases=[ALIAS], _rehearsal="a note-level comment")]}).rehearsal, False)
        top = m.parse_settings(json.dumps({"_rehearsal": "a file-level comment", NAME: plain}).encode())
        self.assertEqual([(e.name, e.rehearsal) for e in top], [(NAME, False)])
        self.assertIs(m.Entry(NAME, ()).rehearsal, False)                 # the default, for hand-built entries

    def test_a_warm_proxy_handle_without_its_alias_is_allowed(self):
        e = sn().parse_settings(json.dumps({NAME: {"notes": [note(handles=["openai-proxy/" + OTHER_ALIAS]),
                                                             note(aliases=[ALIAS])]}}).encode())[0]
        self.assertEqual(e.handles, ("openai-proxy/" + OTHER_ALIAS,))


# ---------------------------------------------------------------------------
# The Hearth's converse-path reader (Stream I): notes by being NAME and model HANDLE
# ---------------------------------------------------------------------------

class ConverseNotesTests(TempCase):
    def notes(self):
        return sn().ConverseNotes(self.files.settings)

    def live_like(self, memory_text="Memory text."):
        return {NAME: {"notes": [
            note("Relational text.", heading="RELATIONAL STYLE", aliases=[ALIAS]),
            note(memory_text, heading="MEMORY", aliases=[ALIAS], handles=[API_HANDLE, "openai/gpt-4o"])]}}

    def test_content_by_being_name_and_current_handle(self):
        self.files.write_settings(self.live_like())
        c = self.notes()
        self.assertTrue(c.refresh().startswith("loaded"))
        self.assertEqual(c.content_for(NAME, API_HANDLE), "MEMORY\n\nMemory text.")
        self.assertEqual(c.content_for(NAME, "openai/gpt-4o"), "MEMORY\n\nMemory text.")
        self.assertIsNone(c.content_for(NAME, "openai-proxy/" + ALIAS))     # alias notes are the proxy's
        self.assertIsNone(c.content_for(NAME, "anthropic/claude-sonnet-4-6"))
        self.assertIsNone(c.content_for("synthetic-other", API_HANDLE))
        self.assertTrue(c.has_handles(NAME))
        self.assertFalse(c.has_handles("synthetic-other"))
        self.assertEqual(c.status(), {"state": "loaded", "entries": 1, "with_handles": 1, "beings": [NAME]})

    def test_status_says_what_was_loaded_by_name_and_never_the_words(self):
        """Stream N1 (2026-10-09), review HIGH-1 / LOW-6: status() had no caller and said only
        {enabled, beings: <count>}. It now carries what the Hearth's /api/health shows — the last
        outcome's state, the entry count, and the NAMES of the entries with a handle note (names are
        public identifiers) — and never a heading, a handle or a word of any note."""
        c = self.notes()
        self.assertEqual(c.status(), {"state": "unread", "entries": 0, "with_handles": 0, "beings": []})
        self.assertEqual(c.refresh(), "off:missing")
        self.assertEqual(c.status(), {"state": "off:missing", "entries": 0, "with_handles": 0, "beings": []})
        doc = self.live_like("PRIVATE-SENTINEL memory text.")
        doc["synthetic-alias-only"] = {"notes": [note("PRIVATE-SENTINEL other.", heading="ELSEWHERE", aliases=[ALIAS])]}
        self.files.write_settings(doc)
        self.assertEqual(c.refresh(), "loaded entries=2 with_handles=1")
        status = c.status()
        self.assertEqual(status, {"state": "loaded", "entries": 2, "with_handles": 1, "beings": [NAME]})
        for private in ("PRIVATE-SENTINEL", "MEMORY", "RELATIONAL", API_HANDLE, "openai/gpt-4o", ALIAS):
            self.assertNotIn(private, json.dumps(status))
        self.assertEqual([e.name for e in c.entries()], [NAME, "synthetic-alias-only"])     # file order
        self.files.write_settings(raw=b'{"' + NAME.encode() + b'": PRIVATE-SENTINEL')
        self.assertEqual(c.refresh(), "off:malformed:not-json")
        self.assertEqual(c.status(), {"state": "off:malformed:not-json", "entries": 0, "with_handles": 0,
                                      "beings": []})
        self.assertEqual(c.entries(), ())

    def test_a_file_that_disappears_after_a_load_is_reported_as_gone_not_as_off_by_design(self):
        """Stream N1, review MEDIUM-2: a file that had loaded and then vanished (saved under another
        name, moved to another folder) read `off:missing` — the quietest outcome there is, logged at
        INFO on the most realistic accident. Both readers now remember that a load once succeeded and
        answer `off:disappeared`, which both callers log as a WARNING. A file never seen since the
        process started stays `off:missing`: off by design."""
        m = sn()
        c = self.notes()
        self.assertEqual(c.refresh(), "off:missing")                         # never seen: off by design
        self.files.write_settings(self.live_like())
        self.assertTrue(c.refresh().startswith("loaded"))
        self.files.settings.unlink()
        outcome = c.refresh()
        self.assertEqual(outcome, "off:disappeared")
        self.assertTrue(m.outcome_is_bad(outcome))
        self.assertFalse(m.outcome_is_bad("off:missing"))
        self.assertIsNone(c.refresh())                                       # one outcome per change
        self.assertIsNone(c.content_for(NAME, API_HANDLE))                   # off: never the previous note
        self.assertEqual(c.status()["state"], "off:disappeared")
        self.files.write_settings(self.live_like())                          # it comes back: on again
        self.assertTrue(c.refresh().startswith("loaded"))
        self.files.write_settings(raw=b"{")                                  # broken, then removed:
        self.assertEqual(c.refresh(), "off:malformed:not-json")
        self.files.settings.unlink()
        self.assertEqual(c.refresh(), "off:disappeared")                     # a load once succeeded
        # every outcome the two callers classify
        for outcome, bad in (("loaded entries=1 with_handles=1", False), ("off:missing", False),
                             ("loaded entries=1 for_alias=1 beings=0 unresolved=1 conflicts=0", False),
                             ("off:disappeared", True), ("off:malformed:not-json", True),
                             ("off:malformed:RuntimeError", True), ("off:unreadable:PermissionError", True)):
            with self.subTest(outcome=outcome):
                self.assertEqual(m.outcome_is_bad(outcome), bad)

    def test_a_file_that_was_never_loaded_and_goes_away_stays_off_by_design(self):
        c = self.notes()
        self.files.write_settings(raw=b"{")                                  # present, never loadable
        self.assertEqual(c.refresh(), "off:malformed:not-json")
        self.files.settings.unlink()
        self.assertEqual(c.refresh(), "off:missing")

    def test_hot_reload_one_outcome_per_change_and_off_when_malformed(self):
        c = self.notes()
        self.assertEqual(c.refresh(), "off:missing")
        self.assertIsNone(c.refresh())                                       # unchanged: nothing re-read
        self.files.write_settings(self.live_like())
        self.assertTrue(c.refresh().startswith("loaded"))
        self.files.write_settings(self.live_like("Edited memory text."))
        self.assertTrue(c.refresh().startswith("loaded"))
        self.assertEqual(c.content_for(NAME, API_HANDLE), "MEMORY\n\nEdited memory text.")
        self.files.write_settings(raw=b'{"' + NAME.encode() + b'": PRIVATE-SENTINEL')
        outcome = c.refresh()
        self.assertEqual(outcome, "off:malformed:not-json")
        self.assertIsNone(c.refresh())
        self.assertIsNone(c.content_for(NAME, API_HANDLE))                   # off: never the previous note
        self.assertFalse(c.has_handles(NAME))
        self.files.write_settings(raw=NESTING_BOMB)
        self.assertEqual(c.refresh(), "off:malformed:too-deep")
        self.files.write_settings(self.live_like())
        with patch.object(sn(), "parse_settings", side_effect=RuntimeError("PRIVATE-SENTINEL")):
            self.assertEqual(c.refresh(), "off:malformed:RuntimeError")
        self.files.write_settings(self.live_like())
        self.assertTrue(c.refresh().startswith("loaded"))
        self.assertEqual(c.content_for(NAME, API_HANDLE), "MEMORY\n\nMemory text.")

    def test_outcomes_carry_counts_never_content(self):
        self.files.write_settings(self.live_like("PRIVATE-SENTINEL"))
        outcome = self.notes().refresh()
        self.assertEqual(outcome, "loaded entries=1 with_handles=1")
        self.assertNotIn(NAME, outcome)


# ---------------------------------------------------------------------------
# A read that cannot finish (fix round 1, finding 4 of the independent review)
# ---------------------------------------------------------------------------

class StuckReadTests(TempCase):
    """The notes file is read on the way to a being's turn and for /api/health. Neither may wait on
    it forever. Two things could hold a reader: a path that is not an ordinary file (a plain open()
    of a FIFO with no writer never returns), and another thread stuck inside the read while it
    holds the reader's lock. Every worker started here is released in a `finally`, so a regression
    fails these tests instead of hanging the suite."""

    def in_a_worker(self, call, release):
        """Run `call` in a thread; (finished within 5 s, its result or exception). `release` is run
        in a finally, to let a worker that did block go."""
        box: dict = {}

        def run():
            try:
                box["result"] = call()
            except BaseException as e:      # noqa: BLE001 — reported to the test, never swallowed
                box["error"] = e

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            worker.join(5)
            finished = not worker.is_alive()
        finally:
            release()
            worker.join(5)
        return finished, box

    def give_the_fifo_a_writer(self, path):
        """What unblocks a plain open() of a FIFO: a writer appears, then goes (the reader sees EOF)."""
        def release():
            try:
                os.close(os.open(path, os.O_RDWR | os.O_NONBLOCK))
            except OSError:
                pass
        return release

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs POSIX FIFOs")
    def test_a_fifo_where_the_file_should_be_is_refused_without_waiting(self):
        m = sn()
        fifo = self.files.settings
        os.mkfifo(fifo)
        release = self.give_the_fifo_a_writer(fifo)
        readers = {
            "read_bounded": lambda: m.read_bounded(fifo),
            "the Hearth's reader": lambda: m.ConverseNotes(fifo).refresh(),
            "a proxy's reader": lambda: m.StandingNotes(fifo, self.files.beings, ALIAS).refresh(),
        }
        for label, call in readers.items():
            with self.subTest(reader=label):
                finished, box = self.in_a_worker(call, release)
                self.assertTrue(finished, f"{label} blocked on a FIFO with no writer")
                if label == "read_bounded":
                    self.assertIsInstance(box.get("error"), m.SettingsError)
                    self.assertEqual(box["error"].reason, "not-a-file")
                else:
                    self.assertEqual(box.get("result"), "off:malformed:not-a-file", box)
        self.assertTrue(m.outcome_is_bad("off:malformed:not-a-file"))       # a WARNING at both callers
        # the check says it in plain words, at once, and is OFF
        out = io.StringIO()
        finished, box = self.in_a_worker(
            lambda: m.main(["--check", "--file", str(fifo), "--menu", str(ROOT / "model_options.json"),
                            "--beings-dir", str(self.files.beings)], out=out), release)
        self.assertTrue(finished, "the check blocked on a FIFO with no writer")
        self.assertEqual(box.get("result"), 2, box)
        self.assertIn("FILE: OFF: malformed:not-a-file", out.getvalue())
        self.assertIn("not an ordinary file", out.getvalue())
        # a manifest that is a FIFO resolves to nothing, at once
        os.mkfifo(self.files.beings / f"{NAME}.yaml")
        finished, box = self.in_a_worker(lambda: m.resolve_key(self.files.beings, NAME),
                                         self.give_the_fifo_a_writer(self.files.beings / f"{NAME}.yaml"))
        self.assertTrue(finished, "resolve_key blocked on a FIFO manifest")
        self.assertIsNone(box.get("result", "unset"))

    def test_a_folder_is_refused_and_a_link_to_an_ordinary_file_still_reads(self):
        m = sn()
        self.files.settings.mkdir()
        self.assertEqual(m.ConverseNotes(self.files.settings).refresh(), "off:malformed:not-a-file")
        self.files.settings.rmdir()
        # an ordinary file, and a symlink to one, read as they always did
        real = self.root / "the-real-notes.json"
        real.write_bytes(json.dumps({NAME: {"notes": [note(handles=[API_HANDLE])]}}).encode())
        os.symlink(real, self.files.settings)
        c = m.ConverseNotes(self.files.settings)
        self.assertEqual(c.refresh(), "loaded entries=1 with_handles=1")
        self.assertEqual(c.content_for(NAME, API_HANDLE), TEXT)
        self.assertEqual(m.read_bounded(real), real.read_bytes())
        # the size bound is unchanged
        real.write_bytes(b" " * (m.MAX_FILE_BYTES + 1))
        with self.assertRaises(m.SettingsError) as caught:
            m.read_bounded(self.files.settings)
        self.assertEqual(caught.exception.reason, "too-large")

    def test_a_reader_stuck_on_the_file_cannot_hold_the_other_callers(self):
        """The Hearth's reader holds its lock while it reads. If that read is stuck, every other
        caller — a turn asking for its note, /api/health asking for the status — used to wait on
        the lock with it, forever. They now give up after a bounded wait with NotesBusy; the caller
        (server.py) turns that into "no note, one WARNING" for a turn and `null` for health."""
        m = sn()
        self.files.write_settings({NAME: {"notes": [note("First words.", heading="MEMORY", handles=[API_HANDLE])]}})
        c = m.ConverseNotes(self.files.settings)
        c.lock_wait = 0.2                                # the shipped wait is 1 s; the test does not need it
        self.assertEqual(m.ConverseNotes.lock_wait, 1.0)
        self.assertTrue(c.refresh().startswith("loaded"))
        self.files.write_settings({NAME: {"notes": [note("Edited words.", heading="MEMORY", handles=[API_HANDLE])]}})
        entered, release = threading.Event(), threading.Event()
        real_read = m.read_bounded

        def stuck(path):
            entered.set()
            release.wait(10)                             # a safety cap far above every wait asserted below
            return real_read(path)

        worker = threading.Thread(target=c.refresh, daemon=True)     # sees the change, starts to read, sticks
        with patch.object(m, "read_bounded", side_effect=stuck):
            worker.start()
            try:
                self.assertTrue(entered.wait(5), "the stuck read never started")
                started = time.monotonic()
                for label, call in (("has_handles", lambda: c.has_handles(NAME)),
                                    ("content_for", lambda: c.content_for(NAME, API_HANDLE)),
                                    ("status", c.status), ("entries", c.entries), ("refresh", c.refresh)):
                    with self.subTest(call=label), self.assertRaises(m.NotesBusy):
                        call()
                self.assertLess(time.monotonic() - started, 5, "a caller waited on the stuck read")
                self.assertTrue(worker.is_alive(), "the stuck read ended by itself; nothing was tested")
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertTrue(issubclass(m.NotesBusy, TimeoutError))
        # released: the reader answers again, with the edited file
        self.assertEqual(c.content_for(NAME, API_HANDLE), "MEMORY\n\nEdited words.")
        self.assertEqual(c.status()["state"], "loaded")


# ---------------------------------------------------------------------------
# Being name -> key through the manifest
# ---------------------------------------------------------------------------

class ManifestTests(TempCase):
    def test_key_is_the_proxy_key(self):
        self.assertEqual(sn().key_for(AGENT_ID), mf.key_for(AGENT_ID))
        self.assertEqual(sn().key_for(AGENT_ID), wp.being_key_for(AGENT_ID))

    def test_manifest_agent_id_forms(self):
        f = sn().manifest_agent_id
        self.assertEqual(f(f"name: x\nagent_id: {AGENT_ID}\nstatus: active\n"), AGENT_ID)
        self.assertEqual(f(f"agent_id: '{AGENT_ID}'\n"), AGENT_ID)
        self.assertEqual(f(f'agent_id: "{AGENT_ID}"\n'), AGENT_ID)
        self.assertEqual(f(f"agent_id: {AGENT_ID}  # a comment\n"), AGENT_ID)
        self.assertEqual(f(f"agent_id: {AGENT_ID}\r\n"), AGENT_ID)
        for bad in (f"other:\n  agent_id: {AGENT_ID}\n",                       # nested, not top level
                    f"agent_id: {AGENT_ID}\nagent_id: {AGENT_ID_2}\n",          # two candidates
                    "status: active\n", "agent_id:\n", "agent_id: null\n", "agent_id: ~\n",
                    "agent_id: two words\n", f"agent_id: '{AGENT_ID}\n", "agent_id: |\n  agent-x\n"):
            with self.subTest(text=bad):
                self.assertIsNone(f(bad))

    def test_resolve_key_reads_name_yaml_under_the_beings_dir(self):
        self.files.write_manifest()
        self.assertEqual(sn().resolve_key(self.files.beings, NAME), KEY)
        self.assertIsNone(sn().resolve_key(self.files.beings, "SET-AT-MOVE-IN"))
        if os.geteuid() != 0:
            path = self.files.beings / f"{NAME}.yaml"
            os.chmod(path, 0)
            try:
                self.assertIsNone(sn().resolve_key(self.files.beings, NAME))
            finally:
                os.chmod(path, 0o600)


# ---------------------------------------------------------------------------
# Insertion: position and byte identity
# ---------------------------------------------------------------------------

class InsertTests(unittest.TestCase):
    def test_before_the_final_user_message_otherwise_byte_identical(self):
        body = body_for(history=[{"role": "user", "content": "alpha"}, {"role": "assistant", "content": "beta"},
                                 dict(STEWARD)], tools=[{"type": "function", "function": {"name": "a"}}])
        raw = mf.encode(body)
        out = sn().insert_before_last_user(raw, CONTENT)
        self.assertEqual(out, spliced(raw, STEWARD))
        parsed = json.loads(out)
        self.assertEqual(parsed["messages"][-2], NOTE)
        del parsed["messages"][-2]
        self.assertEqual(parsed, body)

    def test_after_the_hearth_context_note_directly_before_the_steward(self):
        body = body_for(history=[{"role": "user", "content": "alpha"}, {"role": "assistant", "content": "beta"},
                                 dict(CONTEXT_NOTE), dict(STEWARD)])
        msgs = json.loads(sn().insert_before_last_user(mf.encode(body), CONTENT))["messages"]
        self.assertEqual(msgs[-3:], [CONTEXT_NOTE, NOTE, STEWARD])

    def test_tool_loop_steps_keep_the_note_before_the_steward_and_the_prefix_stable(self):
        step1 = body_for(history=[dict(CONTEXT_NOTE), dict(STEWARD)])
        step2 = body_for(history=[dict(CONTEXT_NOTE), dict(STEWARD),
                                  {"role": "assistant", "content": None, "tool_calls": [
                                      {"id": "synthetic-call", "type": "function",
                                       "function": {"name": "memory_replace", "arguments": "{}"}}]},
                                  {"role": "tool", "tool_call_id": "synthetic-call", "content": '{"status":"OK"}'}])
        out1 = sn().insert_before_last_user(mf.encode(step1), CONTENT)
        out2 = sn().insert_before_last_user(mf.encode(step2), CONTENT)
        self.assertEqual(out2, spliced(mf.encode(step2), STEWARD))
        steward = mf.encode(STEWARD)
        prefix = out1[:out1.rindex(steward) + len(steward)]
        self.assertTrue(out2.startswith(prefix), "step 2 must reuse step 1's prompt through the Steward's message")

    def test_pretty_printed_input_is_otherwise_byte_identical(self):
        body = body_for(history=[dict(CONTEXT_NOTE), dict(STEWARD)], temperature=0.7)
        raw = json.dumps(body, indent=2).encode()
        out = sn().insert_before_last_user(raw, CONTENT)
        self.assertEqual(out.replace(NOTE_BYTES + b",", b"", 1), raw)
        self.assertEqual(json.loads(out)["messages"][-2], NOTE)

    def test_unicode_and_content_parts_survive_byte_for_byte(self):
        body = body_for(history=[{"role": "user", "content": [{"type": "text", "text": "café ❤"}]}])
        raw = mf.encode(body)
        note = "RÉSUMÉ\n\nUn petit mot — déjà."
        out = sn().insert_before_last_user(raw, note)
        element = mf.encode({"role": "system", "content": note})
        self.assertIn(element, out)
        self.assertEqual(out.replace(element + b",", b"", 1), raw)

    def test_no_user_message_or_unusable_body_returns_none(self):
        f = sn().insert_before_last_user
        only_system = body_for(history=[])
        assistant_only = body_for(history=[{"role": "assistant", "content": "beta"}])
        for label, raw in {
            "no user message": mf.encode(only_system),
            "assistant only": mf.encode(assistant_only),
            "not json": b"not json",
            "messages not a list": b'{"messages":"x"}',
            "empty messages": b'{"messages":[]}',
            "no messages key": b'{"model":"m"}',
            "duplicate messages key": b'{"messages":[{"role":"user","content":"a"}],"messages":[]}',
            "top-level array": b'[{"role":"user","content":"a"}]',
            "trailing garbage": mf.encode(body_for()) + b"x",
            "invalid utf-8": b'{"messages":[{"role":"user","content":"\xff"}]}',
        }.items():
            with self.subTest(case=label):
                self.assertIsNone(f(raw, CONTENT))


# ---------------------------------------------------------------------------
# The proxy: when the note is sent, and when it is not
# ---------------------------------------------------------------------------

class ProxyTests(TempCase):
    def configured(self, **kw):
        self.files.write_settings()
        self.files.write_manifest()
        return self.make_proxy(**kw)

    def test_note_reaches_the_model_before_the_steward_message(self):
        p = self.configured()
        body = body_for(history=[{"role": "user", "content": "alpha"}, {"role": "assistant", "content": "beta"},
                                 dict(CONTEXT_NOTE), dict(STEWARD)])
        out = Harness(p).chat(body)
        self.assertEqual(out, spliced(mf.encode(body), STEWARD))
        self.assertEqual(p.status()["standing_note"], {"enabled": True, "beings": 1, "injected": 1})

    def test_every_request_carries_exactly_one_note_and_it_is_never_stored(self):
        p = self.configured()
        h = Harness(p)
        first = body_for()
        second = body_for(history=[dict(STEWARD), {"role": "assistant", "content": "beta"},
                                   {"role": "user", "content": "gamma"}])
        for body, last in ((first, STEWARD), (second, {"role": "user", "content": "gamma"})):
            out = h.chat(body)
            self.assertEqual(out, spliced(mf.encode(body), last))
            self.assertEqual(json.loads(out)["messages"].count(NOTE), 1)
            plain = mf.encode(body)
            self.assertEqual((p.cfg.alias_dir / f"{KEY}.json").read_bytes(), plain)   # persisted without it
            self.assertEqual(p.last_prompt(KEY), plain)                                 # warm replay without it
        for path in self.root.rglob("*"):
            if path.is_file() and path != self.files.settings:
                self.assertNotIn(TEXT.encode(), path.read_bytes(), str(path.name))
        self.assertEqual(p.status()["standing_note"]["injected"], 2)

    def test_no_note_for_another_being_alias_template_or_shape(self):
        self.files.write_settings({NAME: entry(), "SET-AT-MOVE-IN": entry(text="placeholder text")})
        self.files.write_manifest()
        cases = []
        p = self.make_proxy()
        cases.append(("another being", p, body_for(AGENT_ID_2)))
        cases.append(("anon request", p, body_for(None)))
        cases.append(("no user message", p, body_for(history=[{"role": "assistant", "content": "beta"}])))
        cases.append(("not json", p, b"not json"))
        cases.append(("another alias", self.make_proxy(alias=OTHER_ALIAS, state="other"), body_for()))
        cases.append(("unapproved template", self.make_proxy(template="unknown synthetic template", state="t1"),
                      body_for()))
        for label, proxy, body in cases:
            with self.subTest(case=label):
                raw = body if isinstance(body, bytes) else mf.encode(body)
                self.assertEqual(Harness(proxy).chat(raw), raw)
        self.assertEqual(p.status()["standing_note"], {"enabled": True, "beings": 1, "injected": 0})
        # a failed template check, and an unanswered one, both send no note
        for label, kwargs in (("props raises", {"side_effect": OSError("synthetic")}),
                              ("props without template", {"return_value": (200, {}, 0)})):
            with self.subTest(case=label):
                q = self.make_proxy(template=None, state=label.replace(" ", "-"))
                raw = mf.encode(body_for())
                with patch.object(q, "_target_json", **kwargs):
                    self.assertEqual(Harness(q).chat(raw), raw)

    def test_placeholder_name_without_a_manifest_sends_nothing(self):
        self.files.write_settings({"SET-AT-MOVE-IN": entry(_note="set at move-in")})
        p = self.make_proxy()
        raw = mf.encode(body_for())
        self.assertEqual(Harness(p).chat(raw), raw)
        self.assertEqual(p.status()["standing_note"], {"enabled": True, "beings": 0, "injected": 0})

    def test_missing_file_is_off(self):
        self.files.write_manifest()
        with self.assertLogs("warm_proxy", "INFO") as logs:
            p = self.make_proxy()
            raw = mf.encode(body_for())
            self.assertEqual(Harness(p).chat(raw), raw)
            self.assertEqual(p.status()["standing_note"], {"enabled": False, "beings": 0, "injected": 0})
        standing = [line for line in logs.output if "standing notes" in line]
        self.assertEqual(len(standing), 1, logs.output)                     # one line, and it is quiet:
        self.assertTrue(standing[0].startswith("INFO") and standing[0].endswith("off:missing"), standing)

    def test_a_file_that_disappears_after_a_load_is_one_warning(self):
        """Stream N1, review MEDIUM-2: the file was sending notes and is gone (renamed, moved, deleted).
        That used to be the same quiet INFO as a file that was never there."""
        p = self.configured()
        h = Harness(p)
        raw = mf.encode(body_for())
        self.assertEqual(h.chat(raw), spliced(raw, STEWARD))                # loaded: the note goes
        self.files.settings.unlink()
        with self.assertLogs("warm_proxy", "INFO") as logs:
            plain = [h.chat(raw) == raw, h.chat(raw) == raw]
            status = p.status()["standing_note"]
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual({"plain": plain, "status": status, "warnings": len(warnings)},
                         {"plain": [True, True], "status": {"enabled": False, "beings": 0, "injected": 1},
                          "warnings": 1}, logs.output)
        self.assertTrue(warnings[0].endswith(f"standing notes alias={ALIAS} off:disappeared"), warnings[0])
        self.files.write_settings()                                         # it comes back: on, no restart
        self.assertEqual(h.chat(raw), spliced(raw, STEWARD))

    def test_unchecked_template_asks_props_once_then_sends(self):
        p = self.configured(template=None)
        h = Harness(p)
        body = body_for()
        with patch.object(p, "_target_json", return_value=(200, {"chat_template": TEMPLATE}, 0)) as target:
            self.assertEqual(h.chat(body), spliced(mf.encode(body), STEWARD))
            self.assertEqual(h.chat(body), spliced(mf.encode(body), STEWARD))
        target.assert_called_once_with("GET", "/props", None, 10)

    def test_after_an_observed_target_down_the_turn_rechecks_the_template(self):
        p = self.configured()
        h = Harness(p)
        body = body_for()
        h.chat(body)
        # what the watcher does at target-down; a restart onto another template refuses the note
        p.freeze_template_ok, p.freeze_template_sha256 = None, None
        with patch.object(p, "_target_json", return_value=(200, {"chat_template": "unknown synthetic"}, 0)) as t:
            self.assertEqual(h.chat(body), mf.encode(body))
        t.assert_called_once_with("GET", "/props", None, 10)
        # ...and the same template again sends it again
        p.freeze_template_ok, p.freeze_template_sha256 = None, None
        with patch.object(p, "_target_json", return_value=(200, {"chat_template": TEMPLATE}, 0)):
            self.assertEqual(h.chat(body), spliced(mf.encode(body), STEWARD))

    def test_the_allowlist_extension_flag_approves_the_note_without_memory_freeze(self):
        template = "Synthetic operator-verified template."
        digest = hashlib.sha256(template.encode()).hexdigest()
        self.files.write_settings()
        self.files.write_manifest()
        cfg = wp.Config(0, 0, ALIAS, self.root / "ext", target_host="127.0.0.1", save=False,
                        memory_freeze_template_sha256=(digest,), standing_notes_path=self.files.settings,
                        beings_dir=self.files.beings)
        p = wp.WarmProxy(cfg)
        with patch.object(p, "_target_json", return_value=(200, {"chat_template": template}, 0)):
            p._check_target_props()
        raw = mf.encode(body_for())
        self.assertEqual(Harness(p).chat(raw), spliced(raw, STEWARD))
        q = self.make_proxy(template=template, state="no-extension")      # the same template, not extended
        self.assertEqual(Harness(q).chat(raw), raw)

    def test_configured_but_unmatched_proxy_behaves_exactly_like_notes_off(self):
        self.files.write_settings({NAME: entry(aliases=(OTHER_ALIAS,))})
        self.files.write_manifest()
        on, off = self.make_proxy(state="on"), self.make_proxy(notes=False, state="off")
        bodies = [json.dumps(body_for(), indent=2).encode(),
                  mf.encode(body_for(tools=[{"function": {"name": "z"}}, {"function": {"name": "a"}}])),
                  b"not json"]
        outs = []
        for p in (on, off):
            h = Harness(p)
            for raw in bodies:
                h.chat(raw)
            outs.append((h.forwarded, {f.name: f.read_bytes() for f in p.cfg.alias_dir.glob("*.json")}))
        self.assertEqual(outs[0], outs[1])

    def test_hot_reload_without_a_restart(self):
        self.files.write_manifest()
        p = self.make_proxy()
        h = Harness(p)
        body = body_for()
        raw = mf.encode(body)
        self.assertEqual(h.chat(raw), raw)                                  # no file yet: off
        self.files.write_settings()
        self.assertEqual(h.chat(raw), spliced(raw, STEWARD))                # created: on, no restart
        self.files.write_settings({NAME: entry(text=TEXT + " Edited.")})
        out = json.loads(h.chat(raw))["messages"]
        self.assertEqual(out[-2]["content"], CONTENT + " Edited.")          # edited: the new words
        with self.assertLogs("warm_proxy", "INFO") as logs:
            self.files.write_settings(raw=b'{"' + NAME.encode() + b'": PRIVATE-SENTINEL')
            self.assertEqual(h.chat(raw), raw)                              # broken: off
            self.assertEqual(h.chat(raw), raw)
            self.assertFalse(p.status()["standing_note"]["enabled"])
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1, logs.output)                     # ONE bounded line, not one per turn
        self.assertNotIn("PRIVATE-SENTINEL", "\n".join(logs.output))
        self.assertLess(len(warnings[0]), 200)
        self.files.write_settings()
        self.assertEqual(h.chat(raw), spliced(raw, STEWARD))                # fixed: on again

    def test_every_matching_note_reaches_the_model_as_one_system_turn(self):
        self.files.write_settings({NAME: {"notes": [
            note("Relational text.", heading="RELATIONAL STYLE", aliases=[ALIAS]),
            note("Another body's text.", heading="ELSEWHERE", aliases=[OTHER_ALIAS]),
            note("Memory text.", heading="MEMORY", aliases=[ALIAS], handles=[API_HANDLE])]}})
        self.files.write_manifest()
        p = self.make_proxy()
        raw = mf.encode(body_for(history=[dict(CONTEXT_NOTE), dict(STEWARD)]))
        composed = "RELATIONAL STYLE\n\nRelational text.\n\nMEMORY\n\nMemory text."
        out = Harness(p).chat(raw)
        self.assertEqual(out, spliced_with(raw, STEWARD, composed))
        self.assertEqual([m for m in json.loads(out)["messages"] if m["role"] == "system"][1:],
                         [{"role": "system", "content": composed}])      # ONE turn, not one per note
        self.assertEqual(p.status()["standing_note"], {"enabled": True, "beings": 1, "injected": 1})

    def test_handle_only_notes_are_never_sent_by_the_proxy(self):
        self.files.write_settings({NAME: {"notes": [note("Memory text.", heading="MEMORY",
                                                         handles=[API_HANDLE, "openai/gpt-4o"])]}})
        self.files.write_manifest()
        p = self.make_proxy()
        raw = mf.encode(body_for())
        self.assertEqual(Harness(p).chat(raw), raw)
        self.assertEqual(p.status()["standing_note"], {"enabled": True, "beings": 0, "injected": 0})

    def test_free_text_reaches_the_model_verbatim_with_or_without_a_heading(self):
        text = "A first synthetic paragraph.\n\nSECOND SYNTHETIC HEADING\nA second paragraph under its own heading."
        self.files.write_manifest()
        p = self.make_proxy()
        h = Harness(p)
        raw = mf.encode(body_for(history=[dict(CONTEXT_NOTE), dict(STEWARD)]))
        for doc, sent in (({NAME: entry(text=text)}, HEADING + "\n\n" + text),
                          ({NAME: {"aliases": [ALIAS], "text": text}}, text)):
            with self.subTest(heading="heading" in doc[NAME]):
                self.files.write_settings(doc)
                msgs = json.loads(h.chat(raw))["messages"]
                self.assertEqual(msgs[-3:], [CONTEXT_NOTE, {"role": "system", "content": sent}, STEWARD])

    def test_a_note_over_the_bound_turns_the_file_off_with_one_line(self):
        self.files.write_manifest()
        self.files.write_settings({NAME: entry(text="PRIVATE-SENTINEL " + "x" * sn().MAX_NOTE_CHARS)})
        p = self.make_proxy()
        h = Harness(p)
        raw = mf.encode(body_for())
        with self.assertLogs("warm_proxy", "INFO") as logs:
            self.assertEqual(h.chat(raw), raw)
            self.assertEqual(h.chat(raw), raw)
            self.assertEqual(p.status()["standing_note"], {"enabled": False, "beings": 0, "injected": 0})
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1, logs.output)
        self.assertIn("note-too-long", warnings[0])
        self.assertLess(len(warnings[0]), 200)
        self.assertNotIn("PRIVATE-SENTINEL", "\n".join(logs.output))

    def test_a_nesting_bomb_turns_the_note_off_with_one_line_and_a_repair_recovers(self):
        p = self.configured()
        h = Harness(p)
        raw = mf.encode(body_for())
        self.assertEqual(h.chat(raw), spliced(raw, STEWARD))                # valid: the note goes
        self.files.write_settings(raw=NESTING_BOMB)
        with self.assertLogs("warm_proxy", "INFO") as logs:
            plain = [h.chat(raw) == raw, h.chat(raw) == raw]
            status = p.status()["standing_note"]
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual({"plain": plain, "status": status, "warnings": len(warnings)},
                         {"plain": [True, True], "status": {"enabled": False, "beings": 0, "injected": 1},
                          "warnings": 1})
        self.assertIn("too-deep", warnings[0])
        self.assertLess(len(warnings[0]), 200)
        self.files.write_settings()                                         # repaired: on again, no restart
        self.assertEqual(h.chat(raw), spliced(raw, STEWARD))

    def test_a_note_that_cannot_be_encoded_turns_the_file_off_with_one_line(self):
        self.files.write_manifest()
        for label, doc in (("text", {NAME: entry(text=TEXT + "\ud800")}),
                           ("heading", {NAME: entry(heading=HEADING + "\udfff")})):
            with self.subTest(field=label):
                self.files.write_settings(doc)
                p = self.make_proxy(state=f"surrogate-{label}")
                h = Harness(p)
                raw = mf.encode(body_for())
                with self.assertLogs("warm_proxy", "INFO") as logs:
                    plain = [h.chat(raw) == raw, h.chat(raw) == raw]
                    status = p.status()["standing_note"]
                warnings = [line for line in logs.output if line.startswith("WARNING")]
                self.assertEqual({"plain": plain, "status": status, "warnings": len(warnings)},
                                 {"plain": [True, True], "status": {"enabled": False, "beings": 0, "injected": 0},
                                  "warnings": 1})
                self.assertIn("unencodable-text", warnings[0])

    def test_any_unforeseen_parse_failure_is_off_never_the_previous_note(self):
        p = self.configured()
        h = Harness(p)
        raw = mf.encode(body_for())
        self.assertEqual(h.chat(raw), spliced(raw, STEWARD))
        self.files.write_settings({NAME: entry(text=TEXT + " Edited.")})    # a change, so the file is re-read
        with patch.object(sn(), "parse_settings", side_effect=RuntimeError("PRIVATE-SENTINEL")), \
             self.assertLogs("warm_proxy", "INFO") as logs:
            plain = [h.chat(raw) == raw, h.chat(raw) == raw]
            status = p.status()["standing_note"]
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual({"plain": plain, "status": status, "warnings": len(warnings)},
                         {"plain": [True, True], "status": {"enabled": False, "beings": 0, "injected": 1},
                          "warnings": 1})
        self.assertNotIn("PRIVATE-SENTINEL", "\n".join(logs.output))

    def test_a_manifest_that_appears_or_changes_later_is_picked_up(self):
        self.files.write_settings()
        p = self.make_proxy()
        h = Harness(p)
        raw = mf.encode(body_for())
        self.assertEqual(h.chat(raw), raw)                                  # name set before the home exists
        self.files.write_manifest()
        self.assertEqual(h.chat(raw), spliced(raw, STEWARD))                # the home arrives: picked up
        self.files.write_manifest(agent_id=AGENT_ID_2)                      # the name now means another agent
        self.assertEqual(h.chat(raw), raw)
        raw2 = mf.encode(body_for(AGENT_ID_2))
        self.assertEqual(h.chat(raw2), spliced(raw2, STEWARD))

    def test_two_entries_that_resolve_to_one_agent_send_nothing(self):
        self.files.write_settings({NAME: entry(), "synthetic-twin": entry(text="other words")})
        self.files.write_manifest()
        self.files.write_manifest("synthetic-twin")
        p = self.make_proxy()
        raw = mf.encode(body_for())
        self.assertEqual(Harness(p).chat(raw), raw)
        self.assertEqual(p.status()["standing_note"]["beings"], 0)

    def test_oversized_settings_file_is_refused_unread(self):
        self.files.write_manifest()
        self.files.write_settings(raw=b" " * (sn().MAX_FILE_BYTES + 1) + json.dumps({NAME: entry()}).encode())
        p = self.make_proxy()
        raw = mf.encode(body_for())
        self.assertEqual(Harness(p).chat(raw), raw)
        self.assertFalse(p.status()["standing_note"]["enabled"])

    def test_logs_and_status_carry_alias_and_counts_only(self):
        with self.assertLogs("warm_proxy", "INFO") as logs:
            p = self.configured()
            h = Harness(p)
            h.chat(body_for())
            h.chat(body_for(AGENT_ID_2))
            q = self.make_proxy(template="unknown synthetic template", state="unapproved")
            Harness(q).chat(body_for())
            status = json.dumps(p.status()) + json.dumps(q.status())
        text = "\n".join(logs.output) + status
        for private in (HEADING, TEXT, NAME, AGENT_ID, AGENT_ID_2, str(self.files.settings)):
            self.assertNotIn(private, text)
        standing = [line for line in logs.output if "standing" in line]
        self.assertTrue(standing, "the note's decisions should be visible in the log")
        self.assertTrue(all(KEY not in line for line in standing), "standing-note lines carry no key")
        self.assertTrue(any(f"alias={ALIAS}" in line and "injected" in line for line in standing))

    def test_status_shape(self):
        off = self.make_proxy(notes=False)
        self.assertEqual(off.status()["standing_note"], {"enabled": False, "beings": 0, "injected": 0})
        st = self.configured().status()["standing_note"]
        self.assertEqual(set(st), {"enabled", "beings", "injected"})
        self.assertIsInstance(st["enabled"], bool)
        self.assertIsInstance(st["beings"], int)
        self.assertIsInstance(st["injected"], int)

    def test_module_is_imported_only_when_configured_and_a_failed_import_falls_back(self):
        real_import = builtins.__import__
        calls = []

        def importing(name, *args, **kwargs):
            if name == "standing_note":
                calls.append(name)
                raise ImportError("synthetic-private-text")
            return real_import(name, *args, **kwargs)

        self.files.write_settings()
        self.files.write_manifest()
        raw = mf.encode(body_for())
        with patch("builtins.__import__", side_effect=importing):
            p = self.make_proxy(notes=False)
            self.assertEqual(Harness(p).chat(raw), raw)
            self.assertEqual(calls, [])
            with self.assertLogs("warm_proxy", "WARNING") as logs:
                p = self.make_proxy(state="failed")
                self.assertEqual(Harness(p).chat(raw), raw)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("ImportError", logs.output[0])
        self.assertNotIn("synthetic-private-text", logs.output[0])
        self.assertEqual(p.status()["standing_note"], {"enabled": False, "beings": 0, "injected": 0})


# ---------------------------------------------------------------------------
# Composition with the memory update notes (--memory-freeze)
# ---------------------------------------------------------------------------

class FreezeCompositionTests(TempCase):
    def setUp(self):
        super().setUp()
        self.files.write_settings()
        self.files.write_manifest()

    def test_note_goes_last_is_never_persisted_and_survives_a_restart(self):
        p = self.make_proxy(freeze=True)
        h = Harness(p)
        json_path = p.cfg.alias_dir / f"{KEY}.json"
        first = body_for()
        out1 = h.chat(first)
        self.assertEqual(out1, spliced(mf.encode(first), STEWARD))
        self.assertEqual(json_path.read_bytes(), mf.encode(first))
        # a memory change: the freeze anchors a note before the newest user message
        gamma = {"role": "user", "content": "gamma"}
        second = body_for(value="beta gamma",
                          history=[dict(STEWARD), {"role": "assistant", "content": "beta"}, dict(gamma)])
        out2 = h.chat(second)
        frozen = json_path.read_bytes()                       # the freeze's own forward, as persisted
        self.assertNotIn(TEXT.encode(), frozen)
        self.assertEqual(out2, spliced(frozen, gamma))
        msgs = json.loads(out2)["messages"]
        self.assertTrue(msgs[-3]["content"].startswith("<memory_update>"))
        self.assertEqual(msgs[-2:], [NOTE, gamma])
        self.assertEqual(p.freeze_counts.get("note:blocks=1"), 1)
        freeze_state = (p.cfg.alias_dir / f"{KEY}.freeze").read_bytes()
        self.assertNotIn(TEXT.encode(), freeze_state)
        # restart: the pair still validates (the note was never in it) and the warm replay has no note
        p2 = self.make_proxy(freeze=True)
        state = p2.freeze_store.load(KEY)
        self.assertIsNotNone(state, "freeze state must survive a restart untouched by the standing note")
        self.assertEqual(len(state.notes), 1)
        replays = []
        p2._target_json = lambda method, path, body, timeout: (replays.append(body) or (200, {}, 0))
        p2.warm()
        self.assertEqual(len(replays), 1)
        self.assertNotIn(TEXT.encode(), replays[0])
        self.assertEqual(json.loads(replays[0])["messages"], json.loads(frozen)["messages"])
        # the next turn: the memory note keeps its anchor byte for byte, the standing note moves
        del p2._target_json
        epsilon = {"role": "user", "content": "epsilon"}
        third = body_for(value="beta gamma", history=second["messages"][1:] + [
            {"role": "assistant", "content": "delta"}, dict(epsilon)])
        out3 = Harness(p2).chat(third)
        m3 = json.loads(out3)["messages"]
        self.assertEqual(m3[-2:], [NOTE, epsilon])
        self.assertEqual(m3.count(NOTE), 1)
        g = m3.index(gamma)
        self.assertEqual(m3[g - 1], msgs[-3])                 # the memory note, unchanged, still before gamma
        self.assertFalse([k for k in p2.freeze_counts if k.startswith("rebase")], dict(p2.freeze_counts))
        self.assertEqual(out3, spliced(json_path.read_bytes(), epsilon))

    def test_unapproved_template_sends_neither_note(self):
        p = self.make_proxy(freeze=True, template="unknown synthetic template")
        body = body_for()
        self.assertEqual(Harness(p).chat(body), mf.encode(body))
        self.assertEqual(p.freeze_counts.get("disabled:template"), 1)


# ---------------------------------------------------------------------------
# The template gate is serialized with the turns that read it (review finding 1)
# ---------------------------------------------------------------------------

class GateSerializationTests(TempCase):
    """With memory freeze OFF, the watcher's template check and its target-down invalidation used to
    run outside the slot lock, so they could overlap a turn's own /props check and publish out of
    order: an old approval overwrote a fresh rejection after a restart onto an unapproved template,
    and every later turn kept the note. Event-controlled and socket-free: a turn's /props answer is
    held while the watcher runs one real iteration of its loop."""

    def setUp(self):
        super().setUp()
        self.files.write_settings()
        self.files.write_manifest()
        self.p = self.make_proxy()                     # memory freeze off; approved by its first check
        self.h = Harness(self.p)
        self.raw = mf.encode(body_for())
        # as after an observed target-down: the next note-bearing turn asks /props itself
        self.p.freeze_template_ok, self.p.freeze_template_sha256 = None, None

    def hold_turn_in_props(self, health: bool, prev: bool, answers: list):
        """Start a turn whose /props answer (the old, approved server) is held, run the watcher once
        against a target whose health reads `health` after `prev`, then let the turn finish. Returns
        whether the watcher finished while the turn still held the slot lock."""
        p = self.p
        in_props, release = threading.Event(), threading.Event()
        turn = threading.Thread(target=self.h.chat, args=(self.raw,))

        def props(method, path, body, timeout):
            if threading.current_thread() is turn:
                answers.append("turn:asked")
                in_props.set()
                release.wait(5)
                answers.append("turn:answered")
                return (200, {"chat_template": TEMPLATE}, 0)
            answers.append("other")                    # the restarted server: not approved
            return (200, {"chat_template": "unknown synthetic template"}, 0)

        self._patches = [patch.object(p, "_target_json", side_effect=props),
                         patch.object(p, "check_health", return_value=health),
                         patch.object(p._stop, "wait", return_value=True)]   # one loop iteration, then stop
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        p.target_up = prev
        watcher = threading.Thread(target=p._watch)
        turn.start()
        self.assertTrue(in_props.wait(5))
        watcher.start()
        watcher.join(0.3)
        overlapped = not watcher.is_alive()
        release.set()
        turn.join(5)
        watcher.join(5)
        self.assertFalse(turn.is_alive() or watcher.is_alive())
        return overlapped

    def test_the_watchers_rejection_after_a_restart_stays_authoritative(self):
        answers = []
        overlapped = self.hold_turn_in_props(health=True, prev=False, answers=answers)
        self.assertFalse(overlapped, "the watcher's template check ran while a turn held the slot lock")
        self.assertEqual(answers, ["turn:asked", "turn:answered", "other"])
        self.assertFalse(self.p.freeze_template_ok)
        self.assertEqual(self.h.chat(self.raw), self.raw)          # the next turn: no note
        self.assertEqual(answers, ["turn:asked", "turn:answered", "other"])

    def test_a_target_down_seen_during_a_turns_check_is_not_overwritten(self):
        answers = []
        overlapped = self.hold_turn_in_props(health=False, prev=True, answers=answers)
        self.assertFalse(overlapped, "the target-down invalidation ran while a turn held the slot lock")
        self.assertIsNone(self.p.freeze_template_sha256)           # the down came last, and stands
        self.assertEqual(self.h.chat(self.raw), self.raw)          # the next turn asks again: no note
        self.assertEqual(answers, ["turn:asked", "turn:answered", "other"])

    def test_without_any_template_dependent_transform_the_watcher_takes_no_lock(self):
        q = self.make_proxy(notes=False, template=None, state="plain")
        held = []
        with patch.object(q, "_target_json", side_effect=lambda *a: (held.append(q.slot_lock.locked())
                                                                     or (200, {}, 0))):
            q._check_target_props()
        self.assertEqual(held, [False])                            # the original behaviour, unchanged


# ---------------------------------------------------------------------------
# The template gate's fixture: the Qwen3-30B serves the 235B's template
# ---------------------------------------------------------------------------

class TemplateFixtureTests(unittest.TestCase):
    def test_qwen30_template_is_byte_identical_and_allow_listed(self):
        q30, q235 = TEMPLATE_30.read_bytes(), TEMPLATE_235.read_bytes()
        self.assertEqual(hashlib.sha256(q30).hexdigest(), APPROVED_SHA256)
        self.assertEqual(q30, q235)
        self.assertEqual(len(q30), 4040)
        self.assertIn(APPROVED_SHA256, wp.MEMORY_FREEZE_TEMPLATE_SHA256)

    def test_template_renders_a_later_system_turn_in_place(self):
        src = TEMPLATE_30.read_text(encoding="utf-8")
        # the clause that keeps a mid-conversation system message where it was sent (string content)
        self.assertIn('(message.role == "user") or (message.role == "system" and not loop.first)', src)
        self.assertIn("'<|im_start|>' + message.role + '\\n' + content + '<|im_end|>' + '\\n'", src)

    def test_rendered_prompt_when_jinja2_is_available(self):
        try:
            import jinja2
        except ImportError:
            self.skipTest("jinja2 is not installed here; the structural check above stands in")
        body = body_for(history=[dict(CONTEXT_NOTE), dict(STEWARD)])
        noted = json.loads(sn().insert_before_last_user(mf.encode(body), CONTENT))
        out = jinja2.Environment().from_string(TEMPLATE_30.read_text(encoding="utf-8")).render(
            messages=noted["messages"], tools=None, add_generation_prompt=True)
        self.assertIn("<|im_start|>user\n" + CONTEXT_NOTE["content"] + "<|im_end|>\n"
                      "<|im_start|>system\n" + CONTENT + "<|im_end|>\n"
                      "<|im_start|>user\n" + STEWARD["content"] + "<|im_end|>\n<|im_start|>assistant\n", out)


# ---------------------------------------------------------------------------
# CLI and configuration defaults
# ---------------------------------------------------------------------------

class CliTests(unittest.TestCase):
    def test_config_default_is_off(self):
        cfg = wp.Config(0, 0, "synthetic", Path("/nonexistent-state"))
        self.assertIsNone(cfg.standing_notes_path)

    def test_cli_defaults_point_at_the_steward_file(self):
        with patch.object(logging, "basicConfig"):
            cfg = wp.parse_args(["--listen", "1", "--target", "2", "--alias", "synthetic"])
        self.assertEqual(cfg.standing_notes_path, Path("/mnt/vault/hearth_settings/standing_notes.json"))
        self.assertEqual(cfg.standing_notes_path, sn().DEFAULT_PATH)     # one file for both deliveries
        self.assertEqual(cfg.beings_dir, Path("/mnt/vault/beings"))
        with patch.object(logging, "basicConfig"):
            cfg = wp.parse_args(["--listen", "1", "--target", "2", "--alias", "synthetic",
                                 "--standing-notes", "/tmp/synthetic-notes.json", "--beings-dir", "/tmp/synthetic"])
        self.assertEqual(cfg.standing_notes_path, Path("/tmp/synthetic-notes.json"))
        self.assertEqual(cfg.beings_dir, Path("/tmp/synthetic"))


# ---------------------------------------------------------------------------
# The check (Stream N1, 2026-10-09): `ops/standing_note.py --check`
# ---------------------------------------------------------------------------
# The Steward's helper edits the notes file by hand on move-in day. The review of 2026-10-09
# (FINDINGS_vibe.md, section C) listed the realistic mistakes; most of them delivered NO note while
# every log line and status looked normal. The check reads the file through the two delivery
# classes themselves and says, per being and per body, what would be sent — headings, kinds and lengths,
# never a word of a note — plus one WARN line per likely mistake. Every test below drives the real
# `main()` on temp files: a synthetic menu, synthetic manifests, synthetic notes.

MENU_A = "synthetic-api/model-a"
MENU_A_DATED = "synthetic-api/model-a-2026"        # the same family as MENU_A (a dated snapshot row)
MENU_B = "synthetic-api/model-b"
PROXY_235 = "openai-proxy/" + ALIAS
PROXY_OTHER = "openai-proxy/" + OTHER_ALIAS
PROXY_FLASH = "openai-proxy/synthetic-flash"
PROXY_FLASH_2BOX = "openai-proxy/synthetic-flash-2box"
SECOND = "synthetic-second"
RELATIONAL_TEXT = "PRIVATE-SENTINEL relational paragraph."
MEMORY_TEXT = "PRIVATE-SENTINEL memory paragraph."
PROXY_NOTE = "RELATIONAL STYLE\n\n" + RELATIONAL_TEXT + "\n\nMEMORY\n\n" + MEMORY_TEXT
HANDLE_NOTE = "MEMORY\n\n" + MEMORY_TEXT


def menu_doc(marks=None) -> dict:
    """A menu shaped like model_options.json. Default marks: the two model-a rows and the 235B."""
    marks = {MENU_A: "memory", MENU_A_DATED: "memory", PROXY_235: "relational+memory"} if marks is None else marks

    def rows(*values):
        return [dict({"label": "Synthetic " + v, "value": v}, **({"standing_note": marks[v]} if v in marks else {}))
                for v in values]
    return {"api_models": rows(MENU_A, MENU_A_DATED, MENU_B),
            "local_models": rows(PROXY_235, PROXY_FLASH, PROXY_FLASH_2BOX, PROXY_OTHER)}


def clean_notes(memory_handles=(MENU_A, MENU_A_DATED), memory_heading="MEMORY") -> dict:
    """One being's notes as the live file lays them out: both paragraphs by alias, MEMORY by handle too."""
    return {"notes": [note(RELATIONAL_TEXT, heading="RELATIONAL STYLE", aliases=[ALIAS]),
                      note(MEMORY_TEXT, heading=memory_heading, aliases=[ALIAS], handles=list(memory_handles))]}


class CheckCase(TempCase):
    def setUp(self):
        super().setUp()
        self.menu = self.root / "model_options.json"
        self.write_menu()
        self.files.write_manifest()                    # NAME is a registered being

    def write_menu(self, doc=None, raw: bytes | None = None) -> None:
        self.menu.write_bytes(json.dumps(menu_doc() if doc is None else doc).encode() if raw is None else raw)

    def check(self, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        code = sn().main(["--check", "--file", str(self.files.settings), "--menu", str(self.menu),
                          "--beings-dir", str(self.files.beings), *extra], out=out)
        return code, out.getvalue()

    def check_doc(self, doc, *extra: str) -> tuple[int, str]:
        self.files.write_settings(doc)
        return self.check(*extra)

    @contextlib.contextmanager
    def recording_opens(self):
        """Every path opened while the block runs — through the builtin open() or through os.open(),
        which is how the module reads since it refuses anything but an ordinary file."""
        opened: list[Path] = []
        real_open, real_os_open = builtins.open, os.open

        def recording_open(file, *args, **kwargs):
            if not isinstance(file, int):
                opened.append(Path(os.fspath(file)).resolve())
            return real_open(file, *args, **kwargs)

        def recording_os_open(path, *args, **kwargs):
            opened.append(Path(os.fspath(path)).resolve())
            return real_os_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=recording_open), patch.object(os, "open", side_effect=recording_os_open):
            yield opened

    @staticmethod
    def warns(text: str) -> list[str]:
        """The codes of the WARN lines, in order."""
        return [line.split()[1].rstrip(":") for line in text.splitlines() if line.startswith("WARN ")]

    @staticmethod
    def line_with(text: str, *needles: str) -> str:
        found = [line for line in text.splitlines() if all(n in line for n in needles)]
        return found[0] if found else ""

    def assertOff(self, result, code: str):
        status, text = result
        self.assertEqual(status, 2, text)
        self.assertIn(f"FILE: OFF: {code}", text)
        self.assertIn("no being receives any note", text)
        self.assertNotIn("PRIVATE-SENTINEL", text)
        self.assertTrue(text.rstrip().splitlines()[-1].startswith("RESULT: OFF"), text)
        self.assertEqual(self.warns(text), [])         # an OFF file has one thing to say


class KindTests(CheckCase):
    def test_kind_is_accepted_and_never_changes_composed_bytes(self):
        for heading in (None, "", "  ", "SYNTHETIC HEADING"):
            for kind in ("m", "memory", "note-2"):
                with self.subTest(heading=heading, kind=kind):
                    plain = note("Synthetic text.\n\nSecond paragraph.\n", aliases=[ALIAS], handles=[MENU_A])
                    if heading is not None:
                        plain["heading"] = heading
                    tail = note("Synthetic tail.", aliases=[ALIAS], handles=[MENU_A])
                    before, after = (sn().parse_settings(json.dumps({NAME: {"notes": [n, tail]}}).encode())[0]
                                     for n in (plain, dict(plain, kind=kind)))
                    self.assertEqual(after.notes[0].kind, kind)
                    self.assertEqual(after.for_alias(ALIAS).encode(), before.for_alias(ALIAS).encode())
                    self.assertEqual(after.for_handle(MENU_A).encode(), before.for_handle(MENU_A).encode())
                    self.assertEqual(sn().insert_before_last_user(mf.encode(body_for()), after.for_alias(ALIAS)),
                                     sn().insert_before_last_user(mf.encode(body_for()), before.for_alias(ALIAS)))

    def test_kind_names_the_note_but_heading_is_still_sent(self):
        parsed = sn().parse_settings(json.dumps({NAME: {"notes": [
            note("Synthetic text.", heading="OTHER HEADING", kind="memory", handles=[MENU_A]),
            note("Synthetic text.", heading="RELATIONAL STYLE", handles=[MENU_A]),
            note("Synthetic text.", handles=[MENU_A]),
        ]}}).encode())[0]
        self.assertEqual([sn().note_kind(n) for n in parsed.notes], ["memory", "relational", ""])
        self.assertEqual(parsed.notes[0].block, "OTHER HEADING\n\nSynthetic text.")
        self.assertEqual(sn().marks_report([sn().Entry(NAME, parsed.notes[:1])], {MENU_A: "memory"}), [])
        self.assertEqual(sn()._headings(parsed.notes[:1]), "OTHER HEADING [kind: memory]")

    def test_bad_kinds_are_refused_with_a_plain_hint_in_both_shapes(self):
        for kind in ("", "Memory", "two words", " leading", "trailing ", "a\n", "1note", "-note",
                     "under_score", "a.b", "mémory", None, False, 2, [], {}):
            for legacy in (False, True):
                with self.subTest(kind=kind, legacy=legacy):
                    n = note("Synthetic text.", kind=kind, aliases=[ALIAS])
                    doc = {NAME: n if legacy else {"notes": [n]}}
                    with self.assertRaises(sn().SettingsError) as caught:
                        sn().parse_settings(json.dumps(doc).encode())
                    self.assertEqual(caught.exception.reason, "bad-kind")
                    result = self.check_doc(doc)
                    self.assertOff(result, "malformed:bad-kind")
                    self.assertIn(sn().OFF_HINTS["bad-kind"], result[1])
                    self.assertNotIn("\n", sn().OFF_HINTS["bad-kind"])

    def test_headless_kind_checks_clean_and_is_printed_without_text(self):
        self.write_menu({"api_models": [{"value": MENU_A, "standing_note": "memory"}]})
        doc = {NAME: {"notes": [note("Synthetic private text.", kind="memory", handles=[MENU_A])]}}
        status, text = self.check_doc(doc, "--being", NAME, "--handle", MENU_A)
        self.assertEqual((status, self.warns(text)), (0, []), text)
        self.assertIn("(no heading) [kind: memory]", text)
        self.assertNotIn("Synthetic private text.", text)
        self.assertEqual(layout_problems(sn().parse_settings(json.dumps(doc).encode()), {MENU_A: "memory"}), [])

    def test_headless_kind_with_wrong_mark_warns(self):
        self.write_menu({"api_models": [{"value": MENU_A, "standing_note": "relational"}]})
        doc = {NAME: {"notes": [note("Synthetic text.", kind="memory", handles=[MENU_A])]}}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["mark-differs"]), text)
        problems = sn().marks_report(sn().parse_settings(json.dumps(doc).encode()), {MENU_A: "relational"})
        self.assertEqual((problems[0].missing, problems[0].extra), (("relational",), ("memory",)))

    def test_old_shapes_keep_their_bytes_and_heading_names_with_kind_omitted(self):
        # No kind anywhere in this file: both original shapes still load and deliver as before.
        doc = {NAME: entry(), "synthetic-second": {"notes": [
            note("Synthetic headless text.", handles=[MENU_A]),
            note("Synthetic headed text.", heading="MEMORY", handles=[MENU_A]),
        ]}}
        first, second = sn().parse_settings(json.dumps(doc).encode())
        self.assertEqual(first.for_alias(ALIAS).encode(), CONTENT.encode())
        self.assertEqual((first.aliases, first.handles), ((ALIAS,), ()))
        self.assertEqual(second.for_handle(MENU_A).encode(),
                         b"Synthetic headless text.\n\nMEMORY\n\nSynthetic headed text.")
        self.assertEqual([sn().note_kind(n) for n in (*first.notes, *second.notes)], ["synthetic", "", "memory"])
        self.assertTrue(all(n.kind == "" for n in (*first.notes, *second.notes)))
        # The optional label also works on the older one-note entry, without changing its bytes.
        tagged = sn().parse_settings(json.dumps({NAME: dict(entry(), kind="memory")}).encode())[0]
        self.assertEqual(tagged.for_alias(ALIAS).encode(), first.for_alias(ALIAS).encode())
        self.assertEqual(sn().note_kind(tagged.notes[0]), "memory")

    def test_every_placeholder_prefix_warns_and_cannot_match_a_home(self):
        # Read only the name grammar from source: no lifecycle imports or live homes.
        tree = ast.parse((ROOT / "scripts" / "being_lifecycle.py").read_text())
        grammar = next(n.value.args[0].value for n in tree.body if isinstance(n, ast.Assign)
                       and any(isinstance(t, ast.Name) and t.id == "BEING_NAME_RE" for t in n.targets))
        for name in ("SET-AT-MOVE-IN", "SET-AT-MOVE-IN-GEMINI", "SET-AT-MOVE-IN2"):
            with self.subTest(name=name):
                self.assertIsNone(re.fullmatch(grammar, name))
                home = name.lower()
                self.assertIsNotNone(re.fullmatch(grammar, home))
                self.files.write_manifest(name=home)
                status, text = self.check_doc({name: clean_notes()}, "--being", home, "--handle", MENU_A)
                self.assertEqual((status, self.warns(text)), (1, ["placeholder"]), text)
                self.assertIn(name, self.line_with(text, "WARN placeholder"))
                self.assertIn("the placeholder key", self.line_with(text, "BEING " + name))
                self.assertEqual(text.rstrip().splitlines()[-1], "NO NOTE")
                converse = sn().ConverseNotes(self.files.settings)
                converse.refresh()
                self.assertFalse(converse.has_handles(home))
                self.assertIsNone(converse.content_for(home, MENU_A))
                proxy = sn().StandingNotes(self.files.settings, self.files.beings, ALIAS)
                proxy.refresh()
                self.assertIsNone(proxy.content_for(KEY))
                self.assertEqual(proxy.beings, 0)


class CheckReportTests(CheckCase):
    def test_a_clean_file_says_what_each_body_gets_and_exits_zero(self):
        status, text = self.check_doc({NAME: clean_notes()})
        self.assertEqual(status, 0, text)
        self.assertIn("FILE: LOADED", text)
        self.assertIn(f"BEING {NAME}", text)
        self.assertIn(f"{ALIAS}: RELATIONAL STYLE + MEMORY ({len(PROXY_NOTE)} chars)", text)
        self.assertIn(f"{MENU_A}: MEMORY ({len(HANDLE_NOTE)} chars)", text)
        self.assertIn(f"{MENU_A_DATED}: MEMORY ({len(HANDLE_NOTE)} chars)", text)
        self.assertEqual(self.warns(text), [])
        self.assertTrue(text.rstrip().splitlines()[-1].startswith("RESULT: LOADED"), text)
        # which delivery sends which: the alias line sits under the proxy's heading, the handles under the Hearth's
        lines = text.splitlines()
        by_alias = next(i for i, line in enumerate(lines) if "by alias" in line and "warm proxy" in line)
        by_handle = next(i for i, line in enumerate(lines) if "by handle" in line and "conversation path" in line)
        alias_at = next(i for i, line in enumerate(lines) if line.strip().startswith(ALIAS + ":"))
        handle_at = next(i for i, line in enumerate(lines) if line.strip().startswith(MENU_A + ":"))
        self.assertTrue(by_alias < alias_at < by_handle < handle_at, text)

    def test_the_report_never_prints_a_word_of_a_note(self):
        doc = {NAME: {"notes": [
            note("PRIVATE-SENTINEL first line.\n\nINLINE HEADING PRIVATE-SENTINEL\nsecond paragraph.",
                 aliases=[ALIAS], handles=[MENU_A, MENU_A_DATED]),                  # no heading of its own
            note(MEMORY_TEXT, heading="MEMORY", aliases=[ALIAS])]}}
        for extra in ((), ("--being", NAME, "--handle", MENU_A), ("--being", NAME, "--handle", PROXY_235)):
            with self.subTest(extra=extra):
                status, text = self.check_doc(doc, *extra)
                # a note without a heading on a marked body: its mark cannot be checked (finding 3)
                self.assertEqual((status, set(self.warns(text))), (1, {"mark-unverified"}), text)
                self.assertNotIn("PRIVATE-SENTINEL", text)
                self.assertNotIn("INLINE HEADING", text)       # a heading line inside the text is text
                self.assertIn(f"{MENU_A}: (no heading) (", text)
                self.assertIn(f"{ALIAS}: (no heading) + MEMORY (", text)

    def test_a_heading_is_shown_bounded_and_without_control_characters(self):
        doc = {NAME: clean_notes(memory_heading="MEMORY \x1b[31mRED\x07 " + "H" * 300)}
        status, text = self.check_doc(doc)
        self.assertEqual(status, 0, text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x07", text)
        shown = self.line_with(text, MENU_A + ":")
        self.assertIn("?[31mRED?", shown)
        self.assertLess(len(shown), 200, shown)                # 300 H's are cut, with a mark
        self.assertIn("…", shown)

    def test_the_reminders_say_what_the_check_cannot_see(self):
        """Two things a LOADED file does not prove, said in the report itself. By alias: the proxy
        must be up on an approved template. By handle: a warm-proxy body noted by handle shows
        `beings: 0` on /warm/status BY DESIGN — the runbook used to read that number as a broken
        name, and "fixing" it by adding the alias turns the whole file off (double-delivery)."""
        by_handle_only = {"notes": [note(MEMORY_TEXT, heading="MEMORY", handles=[PROXY_OTHER])]}
        self.write_menu(menu_doc({PROXY_OTHER: "memory"}))
        status, text = self.check_doc({NAME: by_handle_only})
        self.assertEqual((status, self.warns(text)), (0, []), text)
        reminder = self.line_with(text, "REMEMBER (by handle)")
        self.assertIn('"beings": 0', reminder)
        self.assertIn("do not add its alias", reminder)
        self.assertEqual(self.line_with(text, "REMEMBER (by alias)"), "")          # no alias in this file
        self.write_menu()
        status, text = self.check_doc({NAME: clean_notes()})
        self.assertIn("approved", self.line_with(text, "REMEMBER (by alias)"))
        self.assertTrue(self.line_with(text, "REMEMBER (by handle)"))
        # ...and doing what the reminder warns against is caught as the whole-file fault it is
        both_ways = {"notes": [note(MEMORY_TEXT, heading="MEMORY", aliases=[OTHER_ALIAS], handles=[PROXY_OTHER])]}
        self.assertOff(self.check_doc({NAME: both_ways}), "malformed:double-delivery")

    def test_the_numbers_are_what_each_delivery_really_sends(self):
        """The check is built from the delivery classes, so its lengths are theirs: the converse
        path's composed text for the handle, and the system turn the proxy really splices in."""
        self.files.write_settings({NAME: clean_notes()})
        status, text = self.check()
        conv = sn().ConverseNotes(self.files.settings)
        conv.refresh()
        sent_by_hearth = conv.content_for(NAME, MENU_A)
        raw = mf.encode(body_for())
        forwarded = json.loads(Harness(self.make_proxy()).chat(raw))["messages"]
        sent_by_proxy = forwarded[-2]["content"]
        self.assertEqual((sent_by_hearth, sent_by_proxy), (HANDLE_NOTE, PROXY_NOTE))
        self.assertIn(f"{MENU_A}: MEMORY ({len(sent_by_hearth)} chars)", text)
        self.assertIn(f"{ALIAS}: RELATIONAL STYLE + MEMORY ({len(sent_by_proxy)} chars)", text)

    def test_the_question_form_answers_on_the_last_line(self):
        self.files.write_settings({NAME: clean_notes()})
        cases = (
            (MENU_A, f"NOTE: MEMORY ({len(HANDLE_NOTE)} chars)", "by handle"),
            (PROXY_235, f"NOTE: RELATIONAL STYLE + MEMORY ({len(PROXY_NOTE)} chars)", "by alias"),
            (MENU_B, "NO NOTE", None),                  # a body no note lists
            (PROXY_OTHER, "NO NOTE", None),             # a warm-proxy body no note lists
        )
        for handle, last, delivery in cases:
            with self.subTest(handle=handle):
                status, text = self.check("--being", NAME, "--handle", handle)
                self.assertEqual(status, 0, text)
                self.assertEqual(text.rstrip().splitlines()[-1], last)
                if delivery:
                    self.assertIn(delivery, self.line_with(text, "QUESTION"))
        status, text = self.check("--being", "synthetic-nobody", "--handle", MENU_A)
        self.assertEqual((status, text.rstrip().splitlines()[-1]), (0, "NO NOTE"))
        self.assertIn("no entry", text)

    def test_the_question_says_when_its_handle_is_not_on_the_menu(self):
        self.files.write_settings({NAME: clean_notes()})
        status, text = self.check("--being", NAME, "--handle", MENU_A.upper())
        self.assertEqual((status, text.rstrip().splitlines()[-1]), (0, "NO NOTE"))    # the file is fine
        hint = self.line_with(text, "not on the menu", MENU_A.upper())
        self.assertIn(MENU_A, hint.replace(MENU_A.upper(), ""))          # ...and names the closest row

    def test_exit_codes_zero_clean_one_warned_two_off(self):
        self.assertEqual(self.check_doc({NAME: clean_notes()})[0], 0)
        self.assertEqual(self.check_doc({"SET-AT-MOVE-IN": clean_notes()})[0], 1)
        self.files.write_settings(raw=b"{")
        self.assertEqual(self.check()[0], 2)
        self.assertEqual(self.check("--being", NAME, "--handle", MENU_A)[0], 2)
        self.assertEqual(self.check("--being", NAME, "--handle", MENU_A)[1].rstrip().splitlines()[-1], "NO NOTE")

    def test_a_usage_mistake_never_looks_like_a_file_that_is_off(self):
        self.files.write_settings({NAME: clean_notes()})
        for argv in (["--check", "--being", NAME], ["--check", "--handle", MENU_A], [], ["--check", "--nonsense"]):
            with self.subTest(argv=argv):
                with patch("sys.stderr", new=io.StringIO()), self.assertRaises(SystemExit) as caught:
                    sn().main(argv + ["--file", str(self.files.settings)], out=io.StringIO())
                self.assertEqual(caught.exception.code, 64)

    def test_a_failure_of_the_check_itself_is_its_own_exit_code_and_never_a_traceback(self):
        """An uncaught exception would exit 1 — "loaded, with warnings" — and print a traceback whose
        message may carry the file's words. The check answers with one line and exit 70."""
        self.files.write_settings({NAME: clean_notes()})
        with patch.object(sn(), "check", side_effect=RuntimeError("PRIVATE-SENTINEL in the message")):
            status, text = self.check()
        self.assertEqual(status, 70)
        self.assertEqual(len(text.splitlines()), 1, text)
        self.assertIn("RuntimeError", text)
        self.assertIn("nothing can be concluded", text)
        self.assertNotIn("PRIVATE-SENTINEL", text)

    def test_a_terminal_that_cannot_show_a_dash_still_gets_every_line(self):
        self.files.write_settings({NAME: clean_notes()})
        raw = io.BytesIO()
        ascii_terminal = io.TextIOWrapper(raw, encoding="ascii", errors="strict", newline="\n")
        status = sn().main(["--check", "--file", str(self.files.settings), "--menu", str(self.menu),
                            "--beings-dir", str(self.files.beings)], out=ascii_terminal)
        ascii_terminal.flush()
        shown = raw.getvalue().decode("ascii")
        self.assertEqual(status, 0, shown)
        self.assertIn("FILE: LOADED", shown)
        self.assertIn(f"{MENU_A}: MEMORY ({len(HANDLE_NOTE)} chars)", shown)
        self.assertTrue(shown.rstrip().splitlines()[-1].startswith("RESULT: LOADED"), shown)

    def test_the_question_takes_a_name_never_a_path(self):
        self.files.write_settings({NAME: clean_notes()})
        outside = self.root / "outside.yaml"                             # a manifest OUTSIDE the beings folder
        outside.write_text(f"agent_id: {AGENT_ID}\n", encoding="utf-8")
        with self.recording_opens() as opened:
            status, text = self.check("--being", "../outside", "--handle", PROXY_235)
        self.assertEqual((status, text.rstrip().splitlines()[-1]), (0, "NO NOTE"))
        self.assertNotIn(outside.resolve(), opened)
        self.assertIn(self.files.settings.resolve(), opened)             # the recorder does see the reads

    def test_defaults_are_the_live_file_the_repo_menu_and_the_proxys_beings_folder(self):
        args = sn().cli_args(["--check"])
        self.assertEqual(args.file, sn().DEFAULT_PATH)
        self.assertEqual(args.file, wp.DEFAULT_STANDING_NOTES)
        self.assertEqual(args.beings_dir, wp.DEFAULT_BEINGS_DIR)        # "as the proxy's"
        self.assertEqual(sn().DEFAULT_BEINGS_DIR, wp.DEFAULT_BEINGS_DIR)
        self.assertEqual(args.menu, ROOT / "model_options.json")
        self.assertEqual((args.being, args.handle), (None, None))

    def test_it_reads_its_three_inputs_only_and_opens_no_socket(self):
        self.files.write_settings({NAME: clean_notes(), "SET-AT-MOVE-IN": clean_notes()})
        self.files.write_manifest(SECOND, AGENT_ID_2)

        def no_socket(*args, **kwargs):
            raise AssertionError("the check opened a socket")

        with self.recording_opens() as opened, patch.object(socket, "socket", side_effect=no_socket):
            status, text = self.check("--being", NAME, "--handle", MENU_A)
        self.assertEqual(status, 1, text)                       # the placeholder
        allowed = {self.files.settings.resolve(), self.menu.resolve()}
        beings = self.files.beings.resolve()
        strays = [p for p in opened if p not in allowed and beings not in p.parents]
        self.assertEqual(strays, [])
        self.assertIn(self.files.settings.resolve(), opened)
        self.assertIn(self.menu.resolve(), opened)

    def test_it_runs_as_a_script_with_the_documented_exit_codes(self):
        script = str(ROOT / "ops" / "standing_note.py")
        common = ["--menu", str(self.menu), "--beings-dir", str(self.files.beings)]
        self.files.write_settings({NAME: clean_notes()})
        done = subprocess.run([sys.executable, script, "--check", "--file", str(self.files.settings), *common],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""), done.stdout + done.stderr)
        self.assertIn("FILE: LOADED", done.stdout)
        self.assertNotIn("PRIVATE-SENTINEL", done.stdout)
        gone = subprocess.run([sys.executable, script, "--check", "--file", str(self.root / "absent.json"), *common],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(gone.returncode, 2, gone.stdout + gone.stderr)
        self.assertIn("FILE: OFF: missing", gone.stdout)

    def test_the_shipped_example_goes_through_the_check(self):
        """The example names an invented being and invented bodies, so the check on it is LOADED with
        warnings — and it must never read as clean, or as OFF."""
        out = io.StringIO()
        status = sn().main(["--check", "--file", str(ROOT / "ops" / "standing_notes.example.json"),
                            "--menu", str(ROOT / "model_options.json"), "--beings-dir", str(self.files.beings)],
                           out=out)
        text = out.getvalue()
        self.assertEqual(status, 1, text)
        self.assertIn("FILE: LOADED", text)
        self.assertIn("unregistered", self.warns(text))
        self.assertIn("handle-not-on-menu", self.warns(text))


class CheckMistakeTests(CheckCase):
    """One test per row of the review's mistakes table (section C, (a)-(l)): what the check says for
    each. `warns()` is compared as a whole list wherever the mistake has exactly one voice, so a WARN
    that fires on a correct file, or twice for one mistake, fails here too."""

    def test_handle_answer_is_the_readers_result_with_registration_reported_separately(self):
        self.files.write_settings({"synthetic-unregistered": clean_notes()})
        conv = sn().ConverseNotes(self.files.settings)
        conv.refresh()
        expected = conv.content_for("synthetic-unregistered", MENU_A)
        status, text = self.check("--being", "synthetic-unregistered", "--handle", MENU_A)
        self.assertEqual(text.rstrip().splitlines()[-1], f"NOTE: MEMORY ({len(expected)} chars)")
        self.assertEqual((status, self.warns(text)), (1, ["unregistered"]), text)
        self.assertIn("no manifest", self.line_with(text, "BEING synthetic-unregistered"))
        self.assertIn("NOT SENT", self.line_with(text, ALIAS + ":"))
        self.assertNotIn("NOT SENT", self.line_with(text, MENU_A + ":"))

    def test_only_a_string_rehearsal_comment_exempts_an_entry(self):
        for value in (True, None, 1, [], {}):
            with self.subTest(value=value):
                doc = {NAME: dict(clean_notes(), _rehearsal=value)}
                doc[NAME]["notes"][0]["handles"] = [MENU_A]
                status, text = self.check_doc(doc)
                self.assertEqual((status, self.warns(text)), (1, ["mark-differs"]), text)
                self.assertFalse(sn().parse_settings(json.dumps(doc).encode())[0].rehearsal)

    # (a) the placeholder key left in place
    def test_a_the_placeholder_key_left_in_place(self):
        status, text = self.check_doc({"SET-AT-MOVE-IN": clean_notes()}, "--being", NAME, "--handle", MENU_A)
        self.assertEqual(status, 1, text)
        self.assertEqual(self.warns(text), ["placeholder"])              # not "unregistered" as well
        self.assertIn("SET-AT-MOVE-IN", self.line_with(text, "WARN placeholder"))
        self.assertIn("NOT SENT", self.line_with(text, ALIAS + ":"))
        self.assertIn(f"MEMORY ({len(HANDLE_NOTE)} chars)", self.line_with(text, MENU_A + ":"))
        self.assertEqual(text.rstrip().splitlines()[-1], "NO NOTE")      # the real being gets nothing
        # A configured handle match is separate from registration; alias delivery still needs a manifest.
        status, text = self.check("--being", "SET-AT-MOVE-IN", "--handle", MENU_A)
        self.assertEqual(text.rstrip().splitlines()[-1], f"NOTE: MEMORY ({len(HANDLE_NOTE)} chars)")
        self.assertIn("no manifest", self.line_with(text, "HINT"))
        status, text = self.check("--being", "SET-AT-MOVE-IN", "--handle", PROXY_235)
        self.assertEqual(text.rstrip().splitlines()[-1], "NO NOTE", text)

    # (b) the being's name in another letter case
    def test_b_a_name_that_differs_only_by_letter_case(self):
        status, text = self.check_doc({NAME.title(): clean_notes()}, "--being", NAME, "--handle", MENU_A)
        self.assertEqual(status, 1, text)
        self.assertEqual(self.warns(text), ["unregistered"])
        warn = self.line_with(text, "WARN unregistered")
        self.assertIn(NAME.title(), warn)
        self.assertIn(NAME, warn.replace(NAME.title(), ""))              # names the registered being
        self.assertIn("letter case", warn)
        self.assertIn(f"MEMORY ({len(HANDLE_NOTE)} chars)", self.line_with(text, MENU_A + ":"))
        self.assertEqual(text.rstrip().splitlines()[-1], "NO NOTE")

    def test_b_a_name_no_being_has(self):
        status, text = self.check_doc({"synthetic-nobody": clean_notes()})
        self.assertEqual((status, self.warns(text)), (1, ["unregistered"]), text)
        self.assertNotIn("letter case", self.line_with(text, "WARN unregistered"))
        self.assertIn("exact name", self.line_with(text, "WARN unregistered"))
        self.assertIn(f"MEMORY ({len(HANDLE_NOTE)} chars)", self.line_with(text, MENU_A + ":"))

    def test_a_manifest_the_hearth_reads_and_the_proxy_cannot(self):
        """Fix round 1, finding 1 (independent review, 2026-10-09). The check held BOTH deliveries to
        the warm proxy's manifest rule — exactly one plain top-level `agent_id:` line. The
        conversation path has no such rule: it takes the turn's being name and reads the manifest as
        YAML. So for a valid manifest the proxy's rule rejects (here: a quoted id with a comment after
        it), the check printed NOT SENT, "not a registered being" and NO NOTE for a note the Hearth
        delivers. The report is pinned against each delivery's OWN result, not against one rule."""
        self.files.write_manifest(text='schema_version: 1\nagent_id: "synthetic-agent" # ordinary YAML comment\n')
        # the premise: the Hearth's manifest reader accepts this file; the proxy's line rule does not
        if str(ROOT / "scripts") not in sys.path:
            sys.path.append(str(ROOT / "scripts"))
        import being_config
        with patch.object(being_config, "BEINGS_ROOT", self.files.beings):
            self.assertEqual(being_config.agent_id_for(NAME), "synthetic-agent")
        self.assertIsNone(sn().resolve_key(self.files.beings, NAME))
        self.files.write_settings({NAME: clean_notes()})
        # each delivery's own answer
        conv = sn().ConverseNotes(self.files.settings)
        conv.refresh()
        by_hearth = conv.content_for(NAME, MENU_A)
        self.assertEqual(by_hearth, HANDLE_NOTE)                        # the Hearth sends it on this being's turns
        proxy = sn().StandingNotes(self.files.settings, self.files.beings, ALIAS)
        proxy.refresh()
        self.assertEqual(proxy.status()["beings"], 0)                   # the proxy resolves no one for its alias
        # ...and the check says exactly that, delivery by delivery
        status, text = self.check("--being", NAME, "--handle", MENU_A)
        self.assertEqual(text.rstrip().splitlines()[-1], f"NOTE: MEMORY ({len(by_hearth)} chars)")
        self.assertIn(f"{MENU_A}: MEMORY ({len(by_hearth)} chars)", text)
        self.assertIn(f"{MENU_A_DATED}: MEMORY ({len(by_hearth)} chars)", text)
        alias_line = self.line_with(text, ALIAS + ":")
        self.assertIn("NOT SENT", alias_line)
        self.assertIn("the proxy cannot resolve", alias_line)
        self.assertEqual((status, self.warns(text)), (1, ["proxy-unresolved"]), text)
        warn = self.line_with(text, "WARN proxy-unresolved")
        self.assertIn("BY ALIAS", warn)
        self.assertIn("BY HANDLE", warn)
        self.assertIn("agent_id", warn)
        self.assertNotIn("reach no one", text)                          # not "unregistered": the Hearth knows it
        self.assertNotIn("NOTHING below", text)
        # the same being, asked about the body it is noted on BY ALIAS: nothing there, and why
        status, text = self.check("--being", NAME, "--handle", PROXY_235)
        self.assertEqual(text.rstrip().splitlines()[-1], "NO NOTE")
        self.assertIn("the proxy cannot resolve", self.line_with(text, "QUESTION"))
        # an entry with no alias loses nothing to the proxy's rule: a clean result, and one INFO line
        self.write_menu(menu_doc({MENU_A: "memory", MENU_A_DATED: "memory"}))
        only_by_handle = {"notes": [note(MEMORY_TEXT, heading="MEMORY", handles=[MENU_A, MENU_A_DATED])]}
        status, text = self.check_doc({NAME: only_by_handle}, "--being", NAME, "--handle", MENU_A)
        self.assertEqual((status, self.warns(text)), (0, []), text)
        self.assertIn(NAME, self.line_with(text, "INFO proxy-unresolved"))
        self.assertEqual(text.rstrip().splitlines()[-1], f"NOTE: MEMORY ({len(HANDLE_NOTE)} chars)")

    def test_a_manifest_without_any_agent_id_is_the_proxys_miss_not_a_verdict_on_the_hearth(self):
        """The check cannot run the Hearth's YAML reader (standard library only), so about the
        conversation path it claims only what it can know: a manifest file exists. It no longer says
        such a being's notes "reach no one"."""
        self.files.write_manifest("synthetic-hollow", text="schema_version: 1\nstatus: active\n")   # no agent_id
        status, text = self.check_doc({"synthetic-hollow": clean_notes()})
        self.assertEqual((status, self.warns(text)), (1, ["proxy-unresolved"]), text)
        self.assertIn("agent_id", self.line_with(text, "WARN proxy-unresolved"))
        self.assertIn("NOT SENT", self.line_with(text, ALIAS + ":"))
        self.assertNotIn("NOT SENT", self.line_with(text, MENU_A + ":"))
        self.assertNotIn("reach no one", text)

    # (b') a space around the key: the whole file is off
    def test_b1_a_space_around_the_key_turns_the_file_off_and_the_check_names_the_being(self):
        for key in (NAME + " ", " " + NAME, NAME + "\t"):
            with self.subTest(key=key):
                self.files.write_settings({key: clean_notes()})
                result = self.check()
                self.assertOff(result, "malformed:bad-name")
                hint = self.line_with(result[1], NAME, "space")
                self.assertTrue(hint, result[1])
                self.assertIn("registered", hint)
        # a bad key that is not a padded name is counted, never echoed
        self.files.write_settings({"PRIVATE-SENTINEL pasted where a name goes": clean_notes()})
        result = self.check()
        self.assertOff(result, "malformed:bad-name")
        self.assertIn("characters", self.line_with(result[1], "a key of"))

    # (b'') a space around an alias or a handle value: the whole file is off
    def test_b2_a_padded_alias_or_handle_turns_the_file_off(self):
        self.assertOff(self.check_doc({NAME: {"notes": [note(MEMORY_TEXT, aliases=[ALIAS + " "])]}}),
                       "malformed:bad-aliases")
        self.assertOff(self.check_doc({NAME: {"notes": [note(MEMORY_TEXT, handles=[MENU_A + " "])]}}),
                       "malformed:bad-handles")

    # (c) a misspelt handle: parses, matches no body
    def test_c_a_misspelt_handle_names_the_closest_menu_row(self):
        for typo in (MENU_A.replace("model-a", "model-A"), MENU_A.replace("-api/", "_api/"), MENU_A + "x"):
            with self.subTest(typo=typo):
                status, text = self.check_doc({NAME: clean_notes(memory_handles=(typo, MENU_A_DATED))})
                self.assertEqual(status, 1, text)
                self.assertIn("handle-not-on-menu", self.warns(text))
                warn = self.line_with(text, "WARN handle-not-on-menu")
                self.assertIn(typo, warn)
                self.assertIn(MENU_A, warn.replace(typo, ""))            # the closest menu value, by name
                self.assertIn(NAME, warn)

    # (c') a handle that IS another body's: the note rides the wrong body
    def test_c1_a_handle_that_is_another_bodys_shows_as_a_body_the_menu_does_not_mark(self):
        doc = {NAME: clean_notes(memory_handles=(MENU_A, MENU_A_DATED, MENU_B))}
        status, text = self.check_doc(doc, "--being", NAME, "--handle", MENU_B)
        self.assertEqual((status, self.warns(text)), (1, ["unmarked"]), text)
        warn = self.line_with(text, "WARN unmarked")
        self.assertIn(MENU_B, warn)
        self.assertIn(NAME, warn)
        self.assertEqual(text.rstrip().splitlines()[-1], f"NOTE: MEMORY ({len(HANDLE_NOTE)} chars)")

    # (d) a handle under `aliases`, (d') an alias under `handles`
    def test_d_a_value_in_the_wrong_list(self):
        under_aliases = {NAME: {"notes": [note(RELATIONAL_TEXT, heading="RELATIONAL STYLE", aliases=[ALIAS]),
                                          note(MEMORY_TEXT, heading="MEMORY", aliases=[ALIAS, MENU_B],
                                               handles=[MENU_A, MENU_A_DATED])]}}
        status, text = self.check_doc(under_aliases)
        self.assertEqual((status, self.warns(text)), (1, ["wrong-list"]), text)
        self.assertIn(MENU_B, self.line_with(text, "WARN wrong-list"))
        self.assertIn("aliases", self.line_with(text, "WARN wrong-list"))
        under_handles = {NAME: clean_notes(memory_handles=(MENU_A, MENU_A_DATED, OTHER_ALIAS))}
        status, text = self.check_doc(under_handles)
        self.assertEqual((status, self.warns(text)), (1, ["wrong-list"]), text)      # one voice, not two
        warn = self.line_with(text, "WARN wrong-list")
        self.assertIn(OTHER_ALIAS, warn)
        self.assertIn("handles", warn)
        self.assertIn(PROXY_OTHER, warn)                                  # the menu row it probably means

    # (d'') one body listed both ways: the whole file is off
    def test_d2_a_body_listed_both_ways_turns_the_file_off(self):
        doc = {NAME: clean_notes(memory_handles=(MENU_A, MENU_A_DATED, PROXY_235))}
        result = self.check_doc(doc)
        self.assertOff(result, "malformed:double-delivery")
        self.assertIn("alias", self.line_with(result[1], "what it means"))

    # (e) invalid JSON
    def test_e_invalid_json_turns_the_file_off(self):
        good = json.dumps({NAME: clean_notes()})
        for label, raw in (("a trailing comma", good[:-1] + ",}"),
                           ("a smart quote as a delimiter", good.replace('"' + NAME + '"', "“" + NAME + "”", 1)),
                           ("a missing bracket", good[:-1])):
            with self.subTest(case=label):
                self.files.write_settings(raw=raw.encode("utf-8"))
                self.assertOff(self.check(), "malformed:not-json")
        # a smart quote INSIDE a text is legal, and is sent as written
        status, text = self.check_doc({NAME: {"notes": [
            note(RELATIONAL_TEXT, heading="RELATIONAL STYLE", aliases=[ALIAS]),
            note("“Quoted” text.", heading="MEMORY", aliases=[ALIAS], handles=[MENU_A, MENU_A_DATED])]}})
        self.assertEqual((status, self.warns(text)), (0, []), text)

    # (f) a duplicate being key
    def test_f_a_duplicate_being_key_turns_the_file_off(self):
        one = json.dumps(clean_notes())
        self.files.write_settings(raw=('{"%s": %s, "%s": %s}' % (NAME, one, NAME, one)).encode())
        self.assertOff(self.check(), "malformed:duplicate-key")

    # (f') a duplicate note heading: legal, both are sent
    def test_f1_a_heading_repeated_on_one_body_is_sent_twice_and_says_so(self):
        doc = {NAME: {"notes": [note(RELATIONAL_TEXT, heading="RELATIONAL STYLE", aliases=[ALIAS]),
                                note(MEMORY_TEXT, heading="MEMORY", aliases=[ALIAS], handles=[MENU_A, MENU_A_DATED]),
                                note("PRIVATE-SENTINEL pasted twice.", heading="MEMORY", handles=[MENU_A])]}}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["repeated-heading"]), text)
        self.assertIn(f"{MENU_A}: MEMORY + MEMORY (", text)
        warn = self.line_with(text, "WARN repeated-heading")
        self.assertIn(MENU_A, warn)
        self.assertNotIn(MENU_A_DATED, warn)                              # only the body that gets it twice
        # the same heading on two DIFFERENT bodies is the normal layout: nothing to say
        apart = {NAME: {"notes": [note(RELATIONAL_TEXT, heading="RELATIONAL STYLE", aliases=[ALIAS]),
                                  note(MEMORY_TEXT, heading="MEMORY", aliases=[ALIAS], handles=[MENU_A]),
                                  note(MEMORY_TEXT, heading="MEMORY", handles=[MENU_A_DATED])]}}
        self.assertEqual(self.warns(self.check_doc(apart)[1]), [])

    # (f'') two names that resolve to one being
    def test_f2_two_names_for_one_being(self):
        self.files.write_manifest("synthetic-twin")                       # the same agent id as NAME
        status, text = self.check_doc({NAME: clean_notes(), "synthetic-twin": clean_notes()})
        self.assertEqual(status, 1, text)
        self.assertEqual(self.warns(text), ["same-being-twice"])
        warn = self.line_with(text, "WARN same-being-twice")
        self.assertIn(NAME, warn)
        self.assertIn("synthetic-twin", warn)
        alias_lines = [line for line in text.splitlines() if line.strip().startswith(ALIAS + ":")]
        self.assertEqual(len(alias_lines), 2, text)
        self.assertTrue(all("NOT SENT" in line for line in alias_lines), alias_lines)     # the proxy sends neither
        self.assertIn(f"{MENU_A}: MEMORY ({len(HANDLE_NOTE)} chars)", text)              # the Hearth still does

    # (g) an unknown or misspelt field
    def test_g_an_unknown_field_turns_the_file_off(self):
        self.assertOff(self.check_doc({NAME: {"notes": [{"text": MEMORY_TEXT, "alias": [ALIAS]}]}}),
                       "malformed:note-keys")
        self.assertOff(self.check_doc({NAME: {"notes": [note(MEMORY_TEXT, aliases=[ALIAS])], "extra": 1}}),
                       "malformed:entry-keys")
        # a comment key is not a field
        status, text = self.check_doc({"_note": "a comment", NAME: dict(clean_notes(), _note="another")})
        self.assertEqual((status, self.warns(text)), (0, []), text)

    # (h) an empty target list, (h') an empty text
    def test_h_an_empty_list_or_an_empty_text_turns_the_file_off(self):
        self.assertOff(self.check_doc({NAME: {"notes": [note(MEMORY_TEXT, aliases=[ALIAS], handles=[])]}}),
                       "malformed:bad-handles")
        self.assertOff(self.check_doc({NAME: {"notes": [note(MEMORY_TEXT, aliases=[], handles=[MENU_A])]}}),
                       "malformed:bad-aliases")
        self.assertOff(self.check_doc({NAME: {"notes": [note("  ", aliases=[ALIAS])]}}), "malformed:bad-text")

    # (i) missing, (i') unreadable, (i'') too large
    def test_i_a_missing_unreadable_or_oversized_file_is_off(self):
        self.assertOff(self.check(), "missing")
        self.files.write_settings(raw=b" " * (sn().MAX_FILE_BYTES + 1) + json.dumps({NAME: clean_notes()}).encode())
        self.assertOff(self.check(), "malformed:too-large")
        if os.geteuid() != 0:
            self.files.write_settings({NAME: clean_notes()})
            os.chmod(self.files.settings, 0)
            try:
                self.assertOff(self.check(), "unreadable:PermissionError")
            finally:
                os.chmod(self.files.settings, 0o600)

    # (j) the file read while it is being written
    def test_j_a_half_written_file_is_off_and_the_finished_file_loads(self):
        whole = json.dumps({NAME: clean_notes()}, indent=2).encode()
        self.files.write_settings(raw=whole[:len(whole) // 2])
        self.assertOff(self.check(), "malformed:not-json")
        self.files.write_settings(raw=whole)
        status, text = self.check()
        self.assertEqual((status, self.warns(text)), (0, []), text)

    # (k) the menu's marks and the file's notes disagree
    def test_k_a_noted_body_the_menu_does_not_mark(self):
        doc = {NAME: {"notes": clean_notes()["notes"] + [note(MEMORY_TEXT, heading="MEMORY", handles=[PROXY_OTHER])]}}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["unmarked"]), text)
        self.assertIn(PROXY_OTHER, self.line_with(text, "WARN unmarked"))

    def test_k_a_marked_body_no_entry_names(self):
        self.write_menu(menu_doc({MENU_A: "memory", MENU_A_DATED: "memory", PROXY_235: "relational+memory",
                                  PROXY_OTHER: "memory"}))
        status, text = self.check_doc({NAME: clean_notes()})
        self.assertEqual((status, self.warns(text)), (1, ["mark-uncovered"]), text)
        self.assertIn(PROXY_OTHER, self.line_with(text, "WARN mark-uncovered"))
        # ...and under the being, the same row is listed as one he has no note on
        self.assertIn(PROXY_OTHER, self.line_with(text, "no note for " + NAME))

    def test_k_a_mark_that_says_more_or_less_than_the_file_sends(self):
        """The mark names the kinds of note a body gets (explicit kind or heading's first word). A body
        marked relational+memory that receives only MEMORY has lost a paragraph on the way."""
        only_memory = {"notes": [note(MEMORY_TEXT, heading="MEMORY", aliases=[ALIAS],
                                      handles=[MENU_A, MENU_A_DATED])]}
        status, text = self.check_doc({NAME: only_memory})
        self.assertEqual((status, self.warns(text)), (1, ["mark-differs"]), text)
        warn = self.line_with(text, "WARN mark-differs")
        self.assertIn(PROXY_235, warn)
        self.assertIn("relational+memory", warn)
        self.assertIn(NAME, warn)
        self.assertIn("no entry sends a relational note", warn)           # which kind is missing
        self.assertNotIn("does not mention", warn)
        self.assertNotIn("PRIVATE-SENTINEL", warn)
        # the other way round: the file sends more than the mark says
        self.write_menu(menu_doc({MENU_A: "memory", MENU_A_DATED: "memory", PROXY_235: "memory"}))
        status, text = self.check_doc({NAME: clean_notes()})
        self.assertEqual((status, self.warns(text)), (1, ["mark-differs"]), text)
        warn = self.line_with(text, "WARN mark-differs")
        self.assertIn("does not mention relational", warn)                # which kind is extra
        self.assertNotIn("no entry sends", warn)

    def test_k_two_beings_with_different_notes_on_one_body_share_its_mark(self):
        """The decided move-in layout: on one body the first being gets MEMORY, the second gets
        MEMORY and RELATIONAL STYLE. One mark cannot equal both, so it names every kind any being
        receives there — and still catches a kind that no one receives."""
        self.files.write_manifest(SECOND, AGENT_ID_2)
        marks = {MENU_A: "memory", MENU_A_DATED: "memory", PROXY_235: "relational+memory",
                 PROXY_OTHER: "relational+memory"}
        self.write_menu(menu_doc(marks))
        first = {"notes": clean_notes()["notes"] + [note(MEMORY_TEXT, heading="MEMORY", handles=[PROXY_OTHER])]}
        second = {"notes": [note("PRIVATE-SENTINEL second memory.", heading="MEMORY", handles=[PROXY_OTHER]),
                            note("PRIVATE-SENTINEL second relational.", heading="RELATIONAL STYLE",
                                 handles=[PROXY_OTHER])]}
        status, text = self.check_doc({NAME: first, SECOND: second})
        self.assertEqual((status, self.warns(text)), (0, []), text)
        self.assertIn(f"{PROXY_OTHER}: MEMORY (", text)                    # the first being's line
        self.assertIn(f"{PROXY_OTHER}: MEMORY + RELATIONAL STYLE (", text)   # the second being's
        # the second being's RELATIONAL note loses the body: now no one receives that kind there
        second["notes"][1]["handles"] = [MENU_B]
        status, text = self.check_doc({NAME: first, SECOND: second})
        self.assertIn("mark-differs", self.warns(text))
        self.assertIn(PROXY_OTHER, self.line_with(text, "WARN mark-differs"))

    def test_k_a_note_without_a_heading_makes_its_mark_unverifiable_and_that_is_a_warning(self):
        """Fix round 1, finding 3 of the independent review. A note without a heading is legal — the
        heading is part of what the being reads, so none is demanded — but it has no kind to compare.
        The first version said so in an INFO line, then reported "nothing looks wrong" and exited 0,
        for the WHOLE row: a required note could be removed behind a headingless one. Now the mark
        that cannot be checked is a WARN and exit 1, and the kinds that CAN be known still are."""
        doc = {NAME: {"notes": [note(RELATIONAL_TEXT, aliases=[ALIAS]),      # the relational paragraph, heading left off
                                note(MEMORY_TEXT, heading="MEMORY", aliases=[ALIAS], handles=[MENU_A, MENU_A_DATED])]}}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["mark-unverified"]), text)
        warn = self.line_with(text, "WARN mark-unverified")
        self.assertIn(PROXY_235, warn)
        self.assertIn("relational", warn)                                 # the kind no headed note supplies
        self.assertIn(NAME, warn)
        self.assertNotIn("PRIVATE-SENTINEL", warn)
        self.assertEqual(self.line_with(text, "mark-not-compared"), "")   # the old INFO line is gone
        # the reviewer's two-being case: ANOTHER being's marker note without a heading must not hide
        # that no one receives the kind the mark names
        self.files.write_manifest(SECOND, AGENT_ID_2)
        doc = {NAME: {"notes": [note(MEMORY_TEXT, heading="MEMORY", aliases=[ALIAS], handles=[MENU_A, MENU_A_DATED])]},
               SECOND: {"notes": [note("PRIVATE-SENTINEL marker, no heading.", aliases=[ALIAS])]}}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["mark-unverified"]), text)
        warn = self.line_with(text, "WARN mark-unverified")
        self.assertIn("relational", warn)
        self.assertIn(SECOND, warn)                                       # whose note has no heading
        self.assertNotIn("PRIVATE-SENTINEL", text)
        # a headed kind the mark does not name is still a provable extra, said beside it
        self.write_menu(menu_doc({MENU_A: "memory", MENU_A_DATED: "memory", PROXY_235: "memory"}))
        doc = {NAME: {"notes": [note(RELATIONAL_TEXT, heading="RELATIONAL STYLE", aliases=[ALIAS]),
                                note(MEMORY_TEXT, aliases=[ALIAS], handles=[MENU_A, MENU_A_DATED])]}}
        status, text = self.check_doc(doc)
        self.assertEqual(status, 1, text)
        # in menu order: the two API rows get only the headingless note; the 235B gets RELATIONAL
        # STYLE under its heading (not named by the mark: a provable extra) and the headingless one
        self.assertEqual(self.warns(text), ["mark-unverified", "mark-unverified", "mark-differs", "mark-unverified"])
        differs = self.line_with(text, "WARN mark-differs")
        self.assertIn(PROXY_235, differs)
        self.assertIn("does not mention relational", differs)
        self.assertNotIn("no entry sends", differs)                       # nothing is claimed missing here
        # every named kind arrives under its heading, plus one note without: still said, differently
        self.write_menu()
        doc = {NAME: {"notes": clean_notes()["notes"] + [note("PRIVATE-SENTINEL extra.", handles=[MENU_A])]}}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["mark-unverified"]), text)
        warn = self.line_with(text, "WARN mark-unverified")
        self.assertIn(MENU_A, warn)
        self.assertIn("Every kind the mark names arrives", warn)
        # a rehearsal entry's note without a heading is left out, as all its notes are
        doc = {NAME: clean_notes(), SECOND: {"_rehearsal": "x", "notes": [note("Synthetic marker.", aliases=[ALIAS])]}}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["rehearsal-entry"]), text)

    def test_a_file_edited_while_it_is_being_checked_says_run_it_again(self):
        self.files.write_settings({NAME: clean_notes()})
        real, calls = sn().resolve_key, []

        def editing(beings_dir, name):
            if not calls:
                self.files.write_settings({NAME: clean_notes()})         # saved again, mid-check
            calls.append(name)
            return real(beings_dir, name)

        with patch.object(sn(), "resolve_key", side_effect=editing):
            status, text = self.check()
        self.assertEqual((status, self.warns(text)), (1, ["changed-meanwhile"]), text)
        status, text = self.check()                                      # run again, as it says: clean
        self.assertEqual((status, self.warns(text)), (0, []), text)

    def test_a_rehearsal_entry_is_always_said_out_loud(self):
        """Fix round 1, finding 2. An entry that carries "_rehearsal" is left out of the comparison
        with the menu's marks — and the check says a rehearsal entry is in the file every time, with
        a WARN and exit 1, so one can never be left behind silently."""
        self.files.write_manifest(SECOND, AGENT_ID_2)
        marker = [note("PRIVATE-SENTINEL marker paragraph.", heading="REHEARSAL NOTE",
                       handles=[MENU_A, MENU_A_DATED, MENU_B])]
        doc = {NAME: clean_notes(), SECOND: {"_rehearsal": "PRIVATE-SENTINEL comment, remove after", "notes": marker}}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["rehearsal-entry"]), text)
        warn = self.line_with(text, "WARN rehearsal-entry")
        self.assertIn("a rehearsal entry is in the live file", warn)
        self.assertIn(SECOND, warn)
        self.assertNotIn(NAME, warn)
        self.assertIn("REHEARSAL entry", self.line_with(text, "BEING " + SECOND))
        self.assertNotIn("REHEARSAL entry", self.line_with(text, "BEING " + NAME))
        self.assertIn(f"{MENU_B}: REHEARSAL NOTE (", text)                # what it sends is still listed
        self.assertEqual(self.line_with(text, "no note for " + SECOND), "")   # ...but not held against the marks
        self.assertNotIn("PRIVATE-SENTINEL", text)                        # neither the note nor the comment's words
        # the same entry without the key: its notes are disagreements like anyone's
        doc[SECOND] = {"notes": marker}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["mark-differs", "mark-differs", "unmarked"]), text)
        # a rehearsal entry is the ONLY thing left out: its other slips are still said
        doc[SECOND] = {"_rehearsal": "x", "notes": [note("Synthetic.", heading="REHEARSAL NOTE", handles=[MENU_A + "x"])]}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (1, ["rehearsal-entry", "handle-not-on-menu"]), text)
        # and a file whose ONLY entry is a rehearsal keeps no mark: every marked row is bare
        status, text = self.check_doc({NAME: dict(clean_notes(), _rehearsal="x")})
        self.assertEqual((status, self.warns(text)),
                         (1, ["rehearsal-entry", "mark-uncovered", "mark-uncovered", "mark-uncovered"]), text)

    def test_k_a_marked_body_one_being_has_and_another_lacks_is_information_not_a_warning(self):
        self.files.write_manifest(SECOND, AGENT_ID_2)
        only_api = {"notes": [note(MEMORY_TEXT, heading="MEMORY", handles=[MENU_A, MENU_A_DATED])]}
        status, text = self.check_doc({NAME: clean_notes(), SECOND: only_api})
        self.assertEqual((status, self.warns(text)), (0, []), text)
        self.assertIn(PROXY_235, self.line_with(text, "no note for " + SECOND))
        self.assertEqual(self.line_with(text, "no note for " + NAME), "")

    # (l) two beings listing the same handle
    def test_l_two_beings_on_one_handle_each_get_their_own_note(self):
        self.files.write_manifest(SECOND, AGENT_ID_2)
        more = " More words, for the second being only."
        second = {"notes": [note(MEMORY_TEXT + more, heading="MEMORY", aliases=[ALIAS],
                                 handles=[MENU_A, MENU_A_DATED])]}
        doc = {NAME: clean_notes(), SECOND: second}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (0, []), text)
        one = self.check("--being", NAME, "--handle", MENU_A)[1].rstrip().splitlines()[-1]
        two = self.check("--being", SECOND, "--handle", MENU_A)[1].rstrip().splitlines()[-1]
        self.assertEqual(one, f"NOTE: MEMORY ({len(HANDLE_NOTE)} chars)")
        self.assertEqual(two, f"NOTE: MEMORY ({len(HANDLE_NOTE) + len(more)} chars)")   # each being's own note

    # MEDIUM-3: a second menu row of the same model family, without the note its sibling has
    def test_a_sibling_row_of_a_noted_body_without_a_note(self):
        marks = {MENU_A: "memory", MENU_A_DATED: "memory", PROXY_235: "relational+memory", PROXY_FLASH: "memory"}
        self.write_menu(menu_doc(marks))
        notes = clean_notes(memory_handles=(MENU_A, MENU_A_DATED, PROXY_FLASH))
        status, text = self.check_doc({NAME: notes})
        self.assertEqual((status, self.warns(text)), (1, ["sibling-uncovered"]), text)
        warn = self.line_with(text, "WARN sibling-uncovered")
        self.assertIn(PROXY_FLASH_2BOX, warn)
        self.assertIn(NAME, warn)
        self.assertIn(PROXY_FLASH, warn.replace(PROXY_FLASH_2BOX, ""))    # the sibling that HAS the note
        # both rows noted (and marked): nothing to say. PROXY_OTHER shares only "openai-proxy/synthetic-"
        # with them and is not their sibling.
        self.write_menu(menu_doc(dict(marks, **{PROXY_FLASH_2BOX: "memory"})))
        both = clean_notes(memory_handles=(MENU_A, MENU_A_DATED, PROXY_FLASH, PROXY_FLASH_2BOX))
        status, text = self.check_doc({NAME: both})
        self.assertEqual((status, self.warns(text)), (0, []), text)
        # a dated row beside its base row is the same family: the base alone is not enough
        self.write_menu()
        status, text = self.check_doc({NAME: clean_notes(memory_handles=(MENU_A,))})
        self.assertEqual(status, 1, text)
        self.assertIn("sibling-uncovered", self.warns(text))
        self.assertIn(MENU_A_DATED, self.line_with(text, "WARN sibling-uncovered"))

    # S5-03: the same model on another provider is not a prefix sibling; the check says so anyway
    def test_a_twin_on_another_provider_without_the_note_is_warned(self):
        twin_local = "openai-proxy/synthetic-twin"
        twin_api = "synthetic-api/vendor/synthetic-twin-a10b"

        def menu(api_marked: bool) -> dict:
            doc = menu_doc({MENU_A: "memory", MENU_A_DATED: "memory", PROXY_235: "relational+memory",
                            twin_local: "memory", **({twin_api: "memory"} if api_marked else {})})
            doc["local_models"].append({"label": "Twin local", "value": twin_local, "standing_note": "memory"})
            doc["api_models"].append(dict({"label": "Twin api", "value": twin_api},
                                          **({"standing_note": "memory"} if api_marked else {})))
            return doc

        self.write_menu(menu(False))
        status, text = self.check_doc({NAME: clean_notes(memory_handles=(MENU_A, MENU_A_DATED, twin_local))})
        self.assertEqual((status, self.warns(text)), (1, ["twin-uncovered"]), text)
        warn = self.line_with(text, "WARN twin-uncovered")
        self.assertIn(twin_api, warn)
        self.assertIn(twin_local, warn)
        self.assertIn(NAME, warn)
        self.assertNotIn("PRIVATE-SENTINEL", text)
        # the note on both rows: nothing to say
        self.write_menu(menu(True))
        both = clean_notes(memory_handles=(MENU_A, MENU_A_DATED, twin_local, twin_api))
        status, text = self.check_doc({NAME: both})
        self.assertEqual((status, self.warns(text)), (0, []), text)

    def test_twins_come_from_the_menu_values(self):
        twins = sn().menu_twins
        got = twins(["openai-proxy/m-122b", "openrouter/vendor/m-122b-a10b", "openrouter/vendor/other",
                     "openai-proxy/m-122b-2box", "ollama/glm:latest", "openai-proxy/glm", "x/y", "z/y"])
        self.assertEqual(set(got["openai-proxy/m-122b"]), {"openrouter/vendor/m-122b-a10b"})
        self.assertEqual(set(got["openrouter/vendor/m-122b-a10b"]), {"openai-proxy/m-122b"})
        self.assertEqual(got["openrouter/vendor/other"], ())
        self.assertEqual(set(got["openai-proxy/glm"]), {"ollama/glm:latest"})
        self.assertEqual(set(got["x/y"]), {"z/y"})                        # the same name under another provider
        # the same provider is a sibling (menu_families' business), not a twin
        self.assertNotIn("openai-proxy/m-122b-2box", got["openai-proxy/m-122b"])

    def test_families_come_from_the_menu_itself(self):
        """A family is a row plus the rows that extend its value with `-…` (or `:…`): derived from
        the menu, no model named in the code. Pinned on synthetic rows and, where the rows are still
        on it, on the real menu's two-box and dated-snapshot rows."""
        fam = sn().menu_families
        got = fam([MENU_A, MENU_A_DATED, MENU_B, PROXY_235, PROXY_FLASH, PROXY_FLASH_2BOX, PROXY_OTHER,
                   "x/base", "x/base-a", "x/base-a-b", "x/base.5", "x/based", "y/m:tag", "y/m"])
        self.assertEqual(got[MENU_A_DATED], got[MENU_A])
        self.assertEqual(got[PROXY_FLASH_2BOX], got[PROXY_FLASH])
        self.assertEqual(got["x/base-a-b"], got["x/base"])                # through x/base-a
        self.assertEqual(got["y/m:tag"], got["y/m"])
        for apart in (MENU_B, PROXY_235, PROXY_OTHER, "x/base.5", "x/based"):
            self.assertEqual(got[apart], apart)                           # its own family of one
        real = [m["value"] for group in json.loads((ROOT / "model_options.json").read_text()).values() for m in group]
        got = fam(real)
        for base, kin in (("openai-proxy/deepseek-v4-flash", "openai-proxy/deepseek-v4-flash-2box"),
                          ("openai/gpt-4o", "openai/gpt-4o-2024-11-20"), ("openai/gpt-4o", "openai/gpt-4o-aug")):
            if base in got and kin in got:
                self.assertEqual(got[kin], got[base])
        for a, b in (("openai-proxy/qwen3.5-27b", "openai-proxy/qwen3.5-122b"),
                     ("openai-proxy/deepseek-v4-flash", "openai-proxy/deepseek-v4.1-flash"),
                     ("openai-proxy/qwen3.6-27b", "openai-proxy/qwen3.8-27b")):
            if a in got and b in got:
                self.assertNotEqual(got[a], got[b])

    # an alias the menu does not list (the 30B's case): its spelling cannot be checked
    def test_an_alias_without_a_menu_row_is_information_unless_it_is_nearly_one(self):
        far = "synthetic-30b-a3b"                                         # no menu row, nothing like one
        doc = {NAME: {"notes": [note(RELATIONAL_TEXT, heading="RELATIONAL STYLE", aliases=[ALIAS, far]),
                                note(MEMORY_TEXT, heading="MEMORY", aliases=[ALIAS, far],
                                     handles=[MENU_A, MENU_A_DATED])]}}
        status, text = self.check_doc(doc)
        self.assertEqual((status, self.warns(text)), (0, []), text)
        self.assertIn(far, self.line_with(text, "INFO alias-off-menu"))
        near = ALIAS[:-2] + ALIAS[-1] + ALIAS[-2]                         # two letters swapped
        doc = {NAME: {"notes": [note(RELATIONAL_TEXT, heading="RELATIONAL STYLE", aliases=[near]),
                                note(MEMORY_TEXT, heading="MEMORY", aliases=[near],
                                     handles=[MENU_A, MENU_A_DATED])]}}
        status, text = self.check_doc(doc)
        self.assertEqual(status, 1, text)
        self.assertIn("alias-near-menu", self.warns(text))
        warn = self.line_with(text, "WARN alias-near-menu")
        self.assertIn(near, warn)
        self.assertIn(PROXY_235, warn)

    def test_a_menu_that_cannot_be_read_is_a_warning_and_the_menu_checks_are_skipped(self):
        self.files.write_settings({NAME: clean_notes(memory_handles=(MENU_A + "x",))})
        for label, raw in (("not json", b"{"), ("not the menu's shape", b"[]"),
                           ("a menu with no rows", b'{"api_models": [], "local_models": []}')):
            with self.subTest(case=label):
                self.write_menu(raw=raw)
                status, text = self.check()
                self.assertEqual((status, self.warns(text)), (1, ["menu-unreadable"]), text)
                self.assertIn(f"{MENU_A}x: MEMORY (", text)               # what would be sent is still said
        self.menu.unlink()
        self.assertEqual(self.warns(self.check()[1]), ["menu-unreadable"])

    def test_a_beings_folder_that_is_not_there_is_said_once(self):
        self.files.write_settings({NAME: clean_notes()})
        out = io.StringIO()
        status = sn().main(["--check", "--file", str(self.files.settings), "--menu", str(self.menu),
                            "--beings-dir", str(self.root / "absent-beings")], out=out)
        self.assertEqual(status, 1)
        self.assertEqual(self.warns(out.getvalue()), ["beings-folder", "unregistered"])

    def test_every_reason_a_file_can_be_off_for_has_a_plain_sentence(self):
        """The parser's reason codes and the check's explanations cannot drift apart: every literal
        `SettingsError("…")` in the module has a sentence, and so do the three non-parser states."""
        source = (ROOT / "ops" / "standing_note.py").read_text(encoding="utf-8")
        # SettingsError("reason"), and _targets(value, key, "reason") which raises the reason it is handed
        reasons = {node.args[-1].value for node in ast.walk(ast.parse(source))
                   if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("SettingsError", "_targets")
                   and node.args and isinstance(node.args[-1], ast.Constant)
                   and isinstance(node.args[-1].value, str)}
        self.assertGreaterEqual(len(reasons), 20, reasons)
        self.assertLessEqual({"bad-aliases", "bad-handles", "bad-name", "double-delivery", "not-json"}, reasons)
        hints = sn().OFF_HINTS
        self.assertEqual(sorted(reasons - set(hints)), [])
        for state in ("missing", "unreadable"):
            self.assertIn(state, hints)
        for code, sentence in hints.items():
            self.assertTrue(sentence.strip() and "\n" not in sentence, code)
        # and an unforeseen failure still explains itself
        self.files.write_settings({NAME: clean_notes()})
        with patch.object(sn(), "parse_settings", side_effect=RuntimeError("PRIVATE-SENTINEL")):
            result = self.check()
        self.assertOff(result, "malformed:RuntimeError")
        self.assertTrue(self.line_with(result[1], "what it means"), result[1])


# ---------------------------------------------------------------------------
# End to end through the real handler and sockets (fake llama-server on 127.0.0.1)
# ---------------------------------------------------------------------------

SSE_FRAMES = [
    b'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":""}}]}\n\n',
    b'data: {"choices":[{"index":0,"delta":{"content":"o"}}]}\n\n',
    b'data: {"choices":[{"index":0,"delta":{"content":"k"}}]}\n\n',
    b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n',
    b"data: [DONE]\n\n",
]
ERROR_BODY = json.dumps({"error": {"code": 400, "message": "synthetic upstream refusal",
                                   "type": "invalid_request_error"}}).encode()


class FakeTarget:
    def __init__(self, template: str):
        self.bodies: list[bytes] = []
        self.mode = "json"                  # json | sse | error
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/health":
                    self._json(200, {"status": "ok"})
                elif self.path == "/props":
                    self._json(200, {"chat_template": template, "total_slots": 1})
                else:
                    self._json(404, {"error": "not found"})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/v1/chat/completions":
                    fake.bodies.append(raw)
                    if fake.mode == "error":
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(ERROR_BODY)))
                        self.end_headers()
                        self.wfile.write(ERROR_BODY)
                    elif fake.mode == "sse":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        for frame in SSE_FRAMES:
                            self.wfile.write(f"{len(frame):X}\r\n".encode() + frame + b"\r\n")
                            self.wfile.flush()
                        self.wfile.write(b"0\r\n\r\n")
                    else:
                        self._json(200, {"id": "synthetic", "object": "chat.completion", "choices": [
                            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})
                else:
                    self._json(404, {"error": "not found"})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class HttpTests(TempCase):
    def start(self):
        """A fake llama-server and the real proxy in front of it, the note configured and approved."""
        self.files.write_settings()
        self.files.write_manifest()
        fake = FakeTarget(TEMPLATE)
        self.addCleanup(fake.stop)
        cfg = wp.Config(listen_port=0, target_port=fake.port, alias=ALIAS, state_dir=self.root / "state",
                        listen_host="127.0.0.1", target_host="127.0.0.1", save=False, health_interval=0.05,
                        standing_notes_path=self.files.settings, beings_dir=self.files.beings)
        server, proxy = wp.build_server(cfg)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        proxy.start()

        def stop():
            proxy.stop()
            server.shutdown()
            server.server_close()
        self.addCleanup(stop)
        deadline = time.monotonic() + 5
        while proxy.freeze_template_ok is not True and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(proxy.freeze_template_ok)
        return fake, server.server_address[1]

    @staticmethod
    def call(port: int, method: str, path: str, body: bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(method, path, body=body, headers={"Content-Type": "application/json"} if body else {})
        resp = conn.getresponse()
        out = (resp.status, resp.getheader("Content-Type"), resp.read())
        conn.close()
        return out

    def test_end_to_end_through_the_proxy(self):
        fake, port = self.start()
        raw = mf.encode(body_for(history=[dict(CONTEXT_NOTE), dict(STEWARD)]))
        status, _, reply = self.call(port, "POST", "/v1/chat/completions", raw)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(reply)["choices"][0]["message"]["content"], "ok")   # the answer untouched
        self.assertEqual(fake.bodies[-1], spliced(raw, STEWARD))
        warm = json.loads(self.call(port, "GET", "/warm/status")[2])
        self.assertEqual(warm["standing_note"], {"enabled": True, "beings": 1, "injected": 1})

    def test_streaming_and_error_responses_pass_through_untouched_with_the_note_on(self):
        fake, port = self.start()
        raw = mf.encode(body_for(history=[dict(CONTEXT_NOTE), dict(STEWARD)]))
        fake.mode = "sse"
        status, ctype, reply = self.call(port, "POST", "/v1/chat/completions", raw)
        self.assertEqual((status, ctype), (200, "text/event-stream"))
        self.assertEqual(reply, b"".join(SSE_FRAMES))                  # every frame, byte for byte
        self.assertEqual(fake.bodies[-1], spliced(raw, STEWARD))
        fake.mode = "error"
        status, ctype, reply = self.call(port, "POST", "/v1/chat/completions", raw)
        self.assertEqual((status, ctype, reply), (400, "application/json", ERROR_BODY))   # the target's error, as sent
        self.assertEqual(fake.bodies[-1], spliced(raw, STEWARD))
        warm = json.loads(self.call(port, "GET", "/warm/status")[2])
        self.assertEqual(warm["standing_note"], {"enabled": True, "beings": 1, "injected": 2})


# ---------------------------------------------------------------------------
# Source contract
# ---------------------------------------------------------------------------

class SourceTests(unittest.TestCase):
    def test_module_is_stdlib_only_and_never_logs(self):
        path = ROOT / "ops" / "standing_note.py"
        if not path.exists():
            self.fail("ops/standing_note.py is missing")
        roots, prints = set(), 0
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                roots.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                prints += 1
        self.assertLessEqual(roots, set(sys.stdlib_module_names))
        self.assertNotIn("logging", roots, "the module returns outcome codes; the proxy owns the log lines")
        self.assertEqual(prints, 0, "the module never prints")

    def test_the_check_is_the_only_voice_and_main_its_only_mouth(self):
        """The deliveries import this module, so nothing in it may write anywhere on their behalf.
        The check does speak — to whoever runs it — and it does so in ONE place: `main` writes the
        finished report to its stream. A usage mistake goes to stderr through argparse, in the
        parser's `error`. No other function touches `sys.stdout`/`sys.stderr` or calls `.write`."""
        tree = ast.parse((ROOT / "ops" / "standing_note.py").read_text(encoding="utf-8"))
        speaks: dict[str, set[str]] = {}

        def visit(node, owner):
            for child in ast.iter_child_nodes(node):
                inside = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else owner
                if isinstance(child, ast.Attribute):
                    if child.attr in ("stdout", "stderr") and getattr(child.value, "id", "") == "sys":
                        speaks.setdefault(owner, set()).add("sys." + child.attr)
                    if child.attr in ("write", "writelines"):
                        speaks.setdefault(owner, set()).add("." + child.attr)
                visit(child, inside)

        visit(tree, "<module>")
        self.assertEqual(speaks, {"main": {"sys.stdout", ".write"}, "error": {"sys.stderr"}})


if __name__ == "__main__":
    unittest.main(verbosity=2)
