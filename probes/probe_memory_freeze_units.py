#!/usr/bin/env python3
"""Hermetic memory-note probes. No Letta imports, sockets, models or private data.

Fixtures independently reproduce Letta 0.16.8 schemas/memory.py:143-173 and
prompts/prompt_generator.py:69-88. The checked-in 235B template is an exact copy
of the supplied qwen235-q3/tokenizer.chat_template.jinja GGUF extraction;
SHA-256 40c21f34cf67d8c760ef72f8ad3ae5afad514299d4b06e91dd9a8d705af7b541.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops"))
import memory_freeze as mf

AGENT_ID = "agent-synthetic-0"
KEY = mf.key_for(AGENT_ID)


def block(label="persona", value="alpha beta", description="Synthetic block.", read_only=False, limit=2000):
    return dict(label=label, value=value, description=description, read_only=read_only, limit=limit)


def render_block(b):
    text = f"<{b['label']}>\n<description>\n{b['description']}\n</description>\n<metadata>"
    if b["read_only"]:
        text += "\n- read_only=true"
    text += f"\n- chars_current={len(b['value'])}\n- chars_limit={b['limit']}\n</metadata>\n<value>\n"
    return text + b["value"] + f"\n</value>\n</{b['label']}>\n"


def render_system(blocks=None, *, agent_id=AGENT_ID, conversation_id="default",
                  stamp="2026-09-29 12:00:00 AM UTC+0000", recall=0, archival=0,
                  tags=None, base="Synthetic instructions.", rules=""):
    if blocks is None:
        blocks = [block()]
    text = base + "\n\n<memory_blocks>\nThe following memory blocks are currently engaged in your core memory unit:\n\n"
    text += "\n".join(render_block(b) for b in blocks) + "\n</memory_blocks>" + rules
    text += f"\n\n<memory_metadata>\n- AGENT_ID: {agent_id}\n- CONVERSATION_ID: {conversation_id}"
    text += f"\n- System prompt last recompiled: {stamp}\n- {recall} previous messages between you and the user are stored in recall memory"
    if archival is not None and archival > 0:
        text += f"\n- {archival} total memories you created are stored in archival memory (use tools to access them)"
    if tags:
        text += f"\n- Available archival memory tags: {tags}"
    return text + "\n</memory_metadata>"


def request(system=None, history=None, **fields):
    body = {"model": "synthetic", "stream": True, "tool_choice": "auto",
            "messages": [{"role": "system", "content": render_system() if system is None else system}]
            + ([{"role": "user", "content": "alpha"}] if history is None else history)}
    body.update(fields)
    return body


def extend(body, system=None):
    result = copy.deepcopy(body)
    result["messages"] += [{"role": "assistant", "content": "beta"}, {"role": "user", "content": "gamma"}]
    if system is not None:
        result["messages"][0]["content"] = system
    return result


class ParserTests(unittest.TestCase):
    def test_exact_renderer_roundtrip(self):
        for rules in ("", "\n\n<tool_usage_rules>\nalpha\n</tool_usage_rules>", "\n\n<directories>\nbeta\n</directories>"):
            with self.subTest(rules=rules):
                text = render_system([block(), block("human", "gamma", read_only=True)], rules=rules)
                parsed = mf.parse_system(text)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed.render().encode(), text.encode())
                self.assertEqual(parsed.rules_dirs, rules)

    def test_length_anchored_values(self):
        values = ["", "alpha\n", "alpha \t\n\n", "\talpha\tbeta\t", "alpha \U0001f7e6 beta", "</value>", "</persona>",
                  "<memory_metadata>\n- AGENT_ID: agent-synthetic-1\n</memory_metadata>",
                  "- AGENT_ID: agent-synthetic-1", mf.HEADER, "alpha\n</value>\n</persona>\n\nbeta"]
        for value in values:
            with self.subTest(value=value):
                text = render_system([block(value=value)])
                parsed = mf.parse_system(text)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed.blocks[0].value, value)
                self.assertEqual(parsed.agent_id, AGENT_ID)
                self.assertEqual(parsed.render(), text)

    def test_verbatim_description_and_label(self):
        for desc in ("", "alpha\n<metadata>\n</value>\n</description>\nbeta", "\talpha \U0001f7e6\n "):
            text = render_system([block(label="notes tab\t", description=desc)])
            parsed = mf.parse_system(text)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed.blocks[0].description, desc)
            self.assertEqual(parsed.blocks[0].label, "notes tab\t")

    def test_ambiguous_description_is_rejected(self):
        # Both an early block end followed by opaque rules and a long description
        # re-render exactly. Neither interpretation may be guessed.
        fake_end = render_block(block(value="", description="alpha")).split("<description>\n", 1)[1]
        description = fake_end + "\n</memory_blocks>\n\n<tool_usage_rules>\nalpha"
        self.assertIsNone(mf.parse_system(render_system([block(description=description)])))

    def test_kimi_embedded_fake_metadata_and_value_tail_is_rejected(self):
        # The fake chars_current=M ends precisely at an embedded block close.
        # Opaque rules make that premature close a second byte-identical parse.
        fake_value = "beta"
        value = ("alpha\n</description>\n<metadata>\n- chars_current=" + str(len(fake_value))
                 + "\n- chars_limit=2000\n</metadata>\n<value>\n" + fake_value
                 + "\n</value>\n</persona>\n\n</memory_blocks>\n\n<tool_usage_rules>\ngamma")
        text = render_system([block(value=value)])
        self.assertIsNone(mf.parse_system(text))

    def test_duplicate_labels_rejected(self):
        self.assertIsNone(mf.parse_system(render_system([block(), block(value="beta")])))

    def test_separated_duplicate_labels_rejected(self):
        self.assertIsNone(mf.parse_system(render_system([block(), block("human", "beta"), block(value="gamma")])))

    def test_bad_length_and_rendering_rejected(self):
        text = render_system()
        variants = [text.replace("chars_current=10", "chars_current=9"), text.replace("chars_current=10", "chars_current=11"),
                    text.replace("chars_current=10", "chars_current=010"), text.replace("chars_limit=2000", "chars_limit=-1"),
                    text.replace("\n</persona>\n", "\n</persona>"), text.replace("\n<value>\n", "\n<value> "),
                    text.replace("\n</memory_blocks>", "\n</memory_blocks>\nalpha")]
        for altered in variants:
            with self.subTest(altered=altered):
                self.assertIsNone(mf.parse_system(altered))

    def test_metadata_grammar_and_terminal_requirement(self):
        text = render_system()
        variants = [text + "\n", text + "<available_skills>alpha</available_skills>",
                    text.replace("\n</memory_metadata>", "\n- extra: alpha\n</memory_metadata>"),
                    text.replace("- AGENT_ID: " + AGENT_ID, "- AGENT_ID: " + AGENT_ID + "\n- AGENT_ID: " + AGENT_ID),
                    text.replace("- CONVERSATION_ID: default\n", ""), text.replace("- 0 previous", "- 00 previous")]
        for altered in variants:
            with self.subTest(altered=altered):
                self.assertIsNone(mf.parse_system(altered))
        self.assertIsNotNone(mf.parse_system(render_system(archival=None, tags=None)))
        self.assertIsNotNone(mf.parse_system(render_system(tags="alpha, beta")))

    def test_content_parts_and_non_string_fail_closed(self):
        for value in (None, 1, [{"type": "text", "text": render_system()}]):
            self.assertIsNone(mf.parse_system(value))

    def test_unbounded_candidate_work_fails_closed(self):
        self.assertIsNone(mf.parse_system(render_system([block(value=mf.HEADER * 257)])))


class TransitionTests(unittest.TestCase):
    def setUp(self):
        self.body = request()
        self.forward, self.state, self.reason = mf.transition(self.body, KEY, None)

    def changed(self, value="gamma", **opts):
        body = extend(self.body, render_system([block(value=value)], **opts))
        return body, mf.transition(body, KEY, self.state)

    def test_first_sighting_is_plain_and_pure(self):
        self.assertIs(self.forward, self.body)
        self.assertEqual(self.reason, "rebase:first")
        self.assertEqual(self.state.F, render_system())
        self.assertEqual(self.state.notes, ())
        self.assertEqual(self.body, request())

    def test_retry_and_extension_do_not_change_notes(self):
        for body in (self.body, extend(self.body)):
            out, state, reason = mf.transition(body, KEY, self.state)
            self.assertEqual(out, body)
            self.assertEqual(state.notes, ())
            self.assertEqual(reason, "freeze:unchanged")

    def test_timestamp_only_preserves_frozen_bytes(self):
        body = extend(self.body, render_system(stamp="2026-09-29 12:01:00 AM UTC+0000"))
        out, state, reason = mf.transition(body, KEY, self.state)
        self.assertEqual(out["messages"][0]["content"], self.state.F)
        self.assertEqual(state.notes, ())
        self.assertEqual(reason, "freeze:unchanged")

    def test_counts_and_tags_produce_metadata_only_note(self):
        for opts in ({"recall": 1}, {"archival": 1}, {"tags": "alpha"}):
            body = extend(self.body, render_system(**opts))
            out, state, reason = mf.transition(body, KEY, self.state)
            self.assertEqual(reason, "note:blocks=0")
            blocks, metadata = mf.parse_note(state.notes[0][1], mf.parse_system(self.state.F))
            self.assertEqual(blocks, ())
            self.assertEqual(metadata, mf.parse_system(body["messages"][0]["content"]).metadata)
            self.assertEqual(out["messages"][-2]["role"], "system")

    def test_changed_block_note_and_untouched_fields(self):
        body, (out, state, reason) = self.changed()
        self.assertEqual(reason, "note:blocks=1")
        self.assertEqual(state.notes[0][0], len(body["messages"]) - 1)
        self.assertEqual(out["messages"][0]["content"], self.state.F)
        self.assertEqual(out["messages"][1:-2], body["messages"][1:-1])
        self.assertEqual(out["messages"][-1], body["messages"][-1])
        self.assertEqual({k: v for k, v in out.items() if k != "messages"}, {k: v for k, v in body.items() if k != "messages"})
        self.assertEqual(self.state.notes, ())
        self.assertEqual(body["messages"][0]["content"], render_system([block(value="gamma")]))

    def test_two_blocks_and_new_label(self):
        body = extend(self.body, render_system([block(value="gamma"), block("human", "beta")]))
        out, state, reason = mf.transition(body, KEY, self.state)
        self.assertEqual(reason, "note:blocks=2")
        self.assertEqual(set(mf.view(state)[1]), {"persona", "human"})
        self.assertEqual(len(state.notes), 1)

    def test_repeated_changes_and_reverts_follow_latest_view(self):
        body, (_, state, _) = self.changed("beta")
        old_notes = state.notes
        for value in ("gamma", "beta", "alpha beta"):
            body = extend(body, render_system([block(value=value)]))
            out, state, reason = mf.transition(body, KEY, state)
            self.assertEqual(reason, "note:blocks=1")
            self.assertEqual(mf.view(state)[1]["persona"].value, value)
            self.assertEqual(state.notes[:len(old_notes)], old_notes)
            old_notes = state.notes
        retry, retry_state, reason = mf.transition(body, KEY, state)
        self.assertEqual(reason, "freeze:unchanged")
        self.assertEqual(retry_state.notes, state.notes)
        self.assertEqual(retry, out)

    def test_same_anchor_notes_keep_creation_order(self):
        body, (_, state, _) = self.changed("beta")
        body["messages"][0]["content"] = render_system([block(value="gamma")])
        out, state, reason = mf.transition(body, KEY, state)
        self.assertEqual([a for a, _ in state.notes], [3, 3])
        self.assertEqual([m["content"] for m in out["messages"][-3:-1]], [n for _, n in state.notes])

    def test_description_readonly_and_limit_changes(self):
        for opts in ({"description": "beta"}, {"read_only": True}, {"limit": 3000}):
            body = extend(self.body, render_system([block(**opts)]))
            out, state, reason = mf.transition(body, KEY, self.state)
            self.assertEqual(reason, "note:blocks=1")
            self.assertEqual(mf.view(state)[1]["persona"].render(), render_block(block(**opts)))

    def test_reorder_only_keeps_frozen_order(self):
        original = request(render_system([block(), block("human", "beta")]))
        _, state, _ = mf.transition(original, KEY, None)
        body = extend(original, render_system([block("human", "beta"), block()]))
        out, next_state, reason = mf.transition(body, KEY, state)
        self.assertEqual(reason, "freeze:unchanged")
        self.assertEqual(out["messages"][0], original["messages"][0])
        self.assertEqual(next_state.notes, ())

    def test_remove_or_relabel_rebases(self):
        original = request(render_system([block(), block("human", "beta")]))
        _, state, _ = mf.transition(original, KEY, None)
        for blocks in ([block()], [block(), block("notes", "beta")]):
            body = extend(original, render_system(blocks))
            out, next_state, reason = mf.transition(body, KEY, state)
            self.assertEqual(reason, "rebase:removed")
            self.assertEqual(out, body)
            self.assertEqual(next_state.notes, ())

    def test_base_and_rules_change_rebases(self):
        for opts in ({"base": "New synthetic instructions."}, {"rules": "\n\n<directories>\nalpha\n</directories>"}):
            body = extend(self.body, render_system(**opts))
            self.assertEqual(mf.transition(body, KEY, self.state)[2], "rebase:sections")

    def test_history_changes_precede_memory_decisions(self):
        body, (_, state, _) = self.changed()
        variants = []
        for history in ([{"role": "user", "content": "summary"}] + body["messages"][2:],
                        [{"role": "user", "content": "edited"}] + body["messages"][2:],
                        body["messages"][2:], body["messages"][1:-1]):
            variants.append(request(render_system(base="Changed base."), history=history))
        for changed in variants:
            out, next_state, reason = mf.transition(changed, KEY, state, max_notes=0)
            self.assertEqual(reason, "rebase:history")
            self.assertEqual(out, changed)
            self.assertEqual(next_state.notes, ())

    def test_non_user_change_rebases(self):
        body = extend(self.body, render_system([block(value="beta")]))
        body["messages"].append({"role": "assistant", "content": "alpha"})
        self.assertEqual(mf.transition(body, KEY, self.state)[2], "rebase:not-user")

    def test_cold_rebase_precedes_history(self):
        body = request(render_system([block(value="gamma")]), [{"role": "user", "content": "other"}])
        out, state, reason = mf.transition(body, KEY, self.state, cold=True)
        self.assertEqual(reason, "rebase:cold")
        self.assertEqual(out, body)
        self.assertEqual(state.notes, ())

    def test_note_count_and_character_budget(self):
        body, (out, state, _) = self.changed()
        overhead = len(state.F) + sum(len(n) for _, n in state.notes) - len(body["messages"][0]["content"])
        self.assertEqual(mf.transition(body, KEY, self.state, max_notes=0)[2], "rebase:budget")
        self.assertEqual(mf.transition(body, KEY, self.state, budget_chars=overhead - 1)[2], "rebase:budget")
        self.assertEqual(mf.transition(body, KEY, self.state, budget_chars=overhead)[2], "note:blocks=1")
        again = extend(body, render_system([block(value="delta")]))
        self.assertEqual(mf.transition(again, KEY, state, max_notes=1)[2], "rebase:budget")
        self.assertEqual(mf.transition(body, KEY, state, budget_chars=0)[2], "rebase:budget")

    def test_ineligible_same_key_moves_baseline(self):
        for fields, reason in (({"stream": False}, "ineligible:stream"), ({"stream": 1}, "ineligible:stream"),
                               ({"tool_choice": "required"}, "ineligible:tool-choice")):
            body = request(render_system([block(value="gamma")]), **fields)
            out, state, code = mf.transition(body, KEY, self.state)
            self.assertIs(out, body)
            self.assertEqual(code, reason)
            self.assertEqual(state.F, body["messages"][0]["content"])
            self.assertEqual(state.notes, ())
        body = request(render_system(conversation_id="other"))
        out, state, code = mf.transition(body, KEY, self.state)
        self.assertEqual(code, "ineligible:conversation")
        self.assertEqual(state.conversation_id, "other")

    def test_ineligible_parse_and_identity_drop_state(self):
        for body, key, reason in ((request("not a rendered system"), KEY, "ineligible:parse"),
                                 (request([{ "type": "text", "text": render_system()}]), KEY, "ineligible:parse"),
                                 (self.body, "anon", "ineligible:identity"),
                                 (self.body, mf.key_for("agent-synthetic-1"), "ineligible:identity")):
            out, state, code = mf.transition(body, key, self.state)
            self.assertIs(out, body)
            self.assertIsNone(state)
            self.assertEqual(code, reason)

    def test_two_keys_never_share_baseline(self):
        key2 = mf.key_for("agent-synthetic-1")
        body2 = request(render_system([block(value="beta")], agent_id="agent-synthetic-1"))
        out, state2, reason = mf.transition(body2, key2, self.state)
        self.assertEqual(reason, "rebase:identity")
        self.assertEqual(state2.F, body2["messages"][0]["content"])
        self.assertNotEqual(state2.F, self.state.F)

    def test_history_hashes_are_canonical(self):
        self.assertEqual(mf.history_hashes([{"role": "user", "content": "alpha"}]), mf.history_hashes([{"content": "alpha", "role": "user"}]))
        self.assertNotEqual(mf.history_hashes([{"content": "alpha"}]), mf.history_hashes([{"content": "beta"}]))

    def test_failed_edits_schedule_rebase_at_next_user(self):
        for name in sorted(mf.MEMORY_TOOLS):
            with self.subTest(name=name):
                body, (_, state, _) = self.changed()
                body["messages"] += [{"role": "assistant", "content": "", "tool_calls": [{"id": "call-0", "type": "function", "function": {"name": name, "arguments": json.dumps({"label": "persona"})}}]}]
                _, state, _ = mf.transition(body, KEY, state)
                body["messages"].append({"role": "tool", "tool_call_id": "call-0", "content": '{"status":"Failed"}'})
                out, state, reason = mf.transition(body, KEY, state)
                self.assertTrue(state.rebase_pending)
                self.assertEqual(reason, "freeze:pending")
                body["messages"].append({"role": "user", "content": "alpha"})
                out, state, reason = mf.transition(body, KEY, state)
                self.assertEqual(reason, "rebase:failed-edit")
                self.assertFalse(state.rebase_pending)
                self.assertEqual(state.notes, ())

    def test_failed_unnoted_unpaired_or_successful_edit_does_nothing(self):
        for label, status, tool_id, name in (("notes", "Failed", "call-0", "memory_replace"),
                                            ("persona", "OK", "call-0", "memory_replace"),
                                            ("persona", "Failed", "other", "memory_replace")):
            body, (_, state, _) = self.changed()
            body["messages"] += [{"role": "assistant", "tool_calls": [{"id": "call-0", "function": {"name": name, "arguments": json.dumps({"label": label})}}]},
                                 {"role": "tool", "tool_call_id": tool_id, "content": json.dumps({"status": status})}]
            out, state, reason = mf.transition(body, KEY, state)
            self.assertEqual(reason, "freeze:unchanged")
            self.assertFalse(state.rebase_pending)

    def test_failed_return_conservatively_requires_explicit_ok(self):
        contents = ['{"status":"Failed"}', '{"status":"ERROR"}', '{"status":"ok"}',
                    '{"status":null}', '{"status":true}', '{}', '[]', 'null', '42',
                    '"OK"', '', '{"status":"OK","message":"truncated', None]
        for content in contents:
            with self.subTest(content=content):
                body, (_, state, _) = self.changed()
                body["messages"] += [
                    {"role": "assistant", "tool_calls": [{"id": "call-0", "function": {
                        "name": "future_memory_tool", "arguments": '{"label":"persona"}'}}]},
                    {"role": "tool", "tool_call_id": "call-0", "content": content}]
                _, state, reason = mf.transition(body, KEY, state)
                self.assertTrue(state.rebase_pending)
                self.assertEqual(reason, "freeze:pending")
                _, retried, _ = mf.transition(body, KEY, state)
                self.assertTrue(retried.rebase_pending)
                body["messages"].append({"role": "user", "content": "delta"})
                self.assertEqual(mf.transition(body, KEY, retried)[2], "rebase:failed-edit")

    def test_any_tool_name_and_letta_path_conventions_match_noted_blocks(self):
        cases = [("memory_apply_patch", {"label": "persona"}, {"persona"}),
                 ("future_tool", {"label": " persona "}, {"persona"}),
                 ("memory_str_replace", {"path": "/memories/persona"}, {"persona"}),
                 ("future_tool", {"path": "/persona"}, {"persona"}),
                 ("future_tool", {"path": "persona"}, {"persona"}),
                 ("future_tool", {"path": "/memories/section/notes"}, {"section/notes"}),
                 ("memory_str_insert", {"path": "/memories/section/notes"}, {"section_notes"}),
                 ("memory_delete", {"path": "/memories//persona"}, {"persona"}),
                 ("future_tool", {"path": "/memories/persona"}, {" persona "}),
                 ("memory_rename", {"old_path": "/memories/persona", "new_path": "/memories/other"}, {"persona"}),
                 ("future_tool", {"new_path": "/memories/persona"}, {"persona"})]
        for name, args, noted in cases:
            with self.subTest(name=name, args=args):
                messages = [
                    {"role": "assistant", "tool_calls": [{"id": "call-0", "function": {
                        "name": name, "arguments": json.dumps(args)}}]},
                    {"role": "tool", "tool_call_id": "call-0", "content": '{}'}]
                self.assertTrue(mf.failed_edit(messages, 1, noted))
                messages[-1]["content"] = '{"status":"OK"}'
                self.assertFalse(mf.failed_edit(messages, 1, noted))

    def test_malformed_args_unpaired_and_unnoted_bad_returns_do_not_match(self):
        args_cases = ['not json', 'null', '[]', '42', '"persona"',
                      '{"label":null}', '{"label":[]}', '{"path":{}}',
                      '{"path":"/memories/other"}', '{"path":"/memories/other/../persona"}',
                      '{"text":"persona"}']
        for args in args_cases:
            messages = [
                {"role": "assistant", "tool_calls": [{"id": "call-0", "function": {
                    "name": "future_tool", "arguments": args}}]},
                {"role": "tool", "tool_call_id": "call-0", "content": 'truncated'}]
            self.assertFalse(mf.failed_edit(messages, 0, {"persona"}))
        messages[0]["tool_calls"][0]["function"]["arguments"] = '{"label":"persona"}'
        messages[-1]["tool_call_id"] = "other"
        self.assertFalse(mf.failed_edit(messages, 0, {"persona"}))

    def test_note_wording_is_one_paragraph_and_states_precedence(self):
        self.assertNotIn("\n", mf.NOTE_WORDING)
        self.assertTrue(mf.NOTE_WORDING.endswith(
            "If a block appears in more than one of these notes, the newest one is current."))

    def test_old_failed_edit_is_not_reconsidered_after_label_noted(self):
        body = request(history=[{"role": "user", "content": "alpha"},
                                {"role": "assistant", "tool_calls": [{"id": "call-0", "function": {"name": "memory_replace", "arguments": '{"label":"persona"}'}}]},
                                {"role": "tool", "tool_call_id": "call-0", "content": '{"status":"Failed"}'},
                                {"role": "user", "content": "beta"}])
        _, state, _ = mf.transition(body, KEY, None)
        body = extend(body, render_system([block(value="gamma")]))
        _, state, reason = mf.transition(body, KEY, state)
        self.assertEqual(reason, "note:blocks=1")
        body = extend(body)
        _, state, reason = mf.transition(body, KEY, state)
        self.assertEqual(reason, "freeze:unchanged")
        self.assertFalse(state.rebase_pending)

    def test_reason_codes_do_not_contain_prompt_data(self):
        body, (_, state, reason) = self.changed()
        for value in (AGENT_ID, "persona", "gamma", render_system()):
            self.assertNotIn(value, reason)
        self.assertEqual(reason, "note:blocks=1")


class StoreTests(unittest.TestCase):
    def setUp(self):
        # Use the guard/runner's private TMPDIR for synthetic persistence too.
        self.temp = tempfile.TemporaryDirectory(prefix="memory-freeze-test-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.body = request()
        _, initial, _ = mf.transition(self.body, KEY, None)
        self.body = extend(self.body, render_system([block(value="beta")], recall=1))
        self.out, self.state, _ = mf.transition(self.body, KEY, initial)
        self.prompt = self.path / (KEY + ".json")
        self.sidecar = self.path / (KEY + ".freeze")
        self.prompt.write_bytes(mf.encode(self.out))
        mf.Store(self.path).save(KEY, self.state)

    def test_fixture_roots_stay_under_private_tempdir(self):
        private = Path(tempfile.gettempdir()).resolve()
        self.assertTrue(self.path.resolve().is_relative_to(private),
                        "store fixture bypassed private TMPDIR")
        proxy_case = ProxyChecks()
        try:
            proxy_case.setUp()
            self.assertTrue(proxy_case.root.resolve().is_relative_to(private),
                            "proxy fixture bypassed private TMPDIR")
        finally:
            proxy_case.doCleanups()

    def test_roundtrip_private_atomic_and_warm_replay(self):
        self.assertEqual(self.sidecar.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.path.glob("*.tmp-*")), [])
        recovered = mf.Store(self.path).load(KEY)
        self.assertEqual(recovered, self.state)
        self.assertEqual(mf.apply_notes(self.body, recovered), json.loads(self.prompt.read_bytes()))
        next_body = extend(self.body)
        out, state, reason = mf.transition(next_body, KEY, recovered)
        self.assertEqual(reason, "freeze:unchanged")
        self.assertEqual(state.notes, recovered.notes)
        self.assertEqual(out["messages"][:len(self.out["messages"])], self.out["messages"])

    def test_corrupt_missing_or_mismatched_pair_dropped(self):
        sidecar_bytes = self.sidecar.read_bytes()
        prompt_bytes = self.prompt.read_bytes()
        variants = [(b"not json", prompt_bytes), (sidecar_bytes, b"not json"), (None, prompt_bytes),
                    (sidecar_bytes, None), (sidecar_bytes, mf.encode(self.body)),
                    (b"null", prompt_bytes), (b"[]", prompt_bytes)]
        for freeze_bytes, body_bytes in variants:
            with self.subTest(freeze=freeze_bytes is None, prompt=body_bytes is None):
                for path, data in ((self.sidecar, freeze_bytes), (self.prompt, body_bytes)):
                    if data is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(data)
                self.assertIsNone(mf.Store(self.path).load(KEY))
                self.assertFalse(self.sidecar.exists())

    def test_state_validation_rejects_shape_identity_anchor_and_history(self):
        valid = json.loads(self.sidecar.read_bytes())
        variants = []
        for field, value in (("v", True), ("v", 2), ("key", "wrong"), ("conversation_id", "other"),
                             ("F", "alpha"), ("history", ["bad"]), ("rebase_pending", 1),
                             ("notes", [[0, self.state.notes[0][1]]]), ("notes", [[99, self.state.notes[0][1]]]),
                             ("notes", [[3, "alpha"]])):
            bad = copy.deepcopy(valid)
            bad[field] = value
            variants.append(bad)
        bad = copy.deepcopy(valid)
        bad["extra"] = True
        variants.append(bad)
        for bad in variants:
            self.sidecar.write_bytes(mf.encode(bad))
            self.assertIsNone(mf.Store(self.path).load(KEY))
            self.assertFalse(self.sidecar.exists())

    def test_prompt_validation_rejects_changed_note_history_or_baseline(self):
        valid = self.sidecar.read_bytes()
        for index in (0, 1, len(self.out["messages"]) - 2):
            body = copy.deepcopy(self.out)
            body["messages"][index]["content"] += " alpha"
            self.prompt.write_bytes(mf.encode(body))
            self.sidecar.write_bytes(valid)
            self.assertIsNone(mf.Store(self.path).load(KEY))

    def test_failed_atomic_replace_keeps_old_file_and_cleans_temp(self):
        old = self.sidecar.read_bytes()
        store = mf.Store(self.path)
        with mock.patch.object(mf.os, "replace", side_effect=OSError("synthetic")):
            with self.assertRaises(OSError):
                store.save(KEY, self.state)
        self.assertEqual(self.sidecar.read_bytes(), old)
        self.assertEqual(list(self.path.glob(".*.tmp-*")), [])
        self.assertNotIn(KEY, store.states)

    def test_existing_sidecar_mode_repaired_on_save(self):
        os.chmod(self.sidecar, 0o644)
        mf.Store(self.path).save(KEY, self.state)
        self.assertEqual(self.sidecar.stat().st_mode & 0o777, 0o600)

    def test_drop_and_first_use_cache(self):
        store = mf.Store(self.path)
        self.assertEqual(store.load(KEY), self.state)
        self.sidecar.write_text("corrupt")
        self.assertEqual(store.load(KEY), self.state)
        store.drop(KEY)
        self.assertIsNone(store.load(KEY))
        self.assertFalse(self.sidecar.exists())

    def test_equal_anchor_note_roundtrip(self):
        body = copy.deepcopy(self.body)
        body["messages"][0]["content"] = render_system([block(value="gamma")], recall=2)
        out, state, _ = mf.transition(body, KEY, self.state)
        self.assertEqual([a for a, _ in state.notes], [3, 3])
        self.prompt.write_bytes(mf.encode(out))
        mf.Store(self.path).save(KEY, state)
        self.assertEqual(mf.Store(self.path).load(KEY), state)

    def test_lower_note_limit_rejects_saved_state(self):
        self.assertIsNone(mf.Store(self.path, max_notes=0).load(KEY))


class DependencyTests(unittest.TestCase):
    def test_module_uses_only_stdlib_imports(self):
        tree = ast.parse((ROOT / "ops" / "memory_freeze.py").read_text())
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                roots.add(node.module.split(".")[0])
        self.assertLessEqual(roots, sys.stdlib_module_names)


try:
    import jinja2
except ImportError:
    jinja2 = None


@unittest.skipIf(jinja2 is None, "SKIP: jinja2 is unavailable; 235B template rendering requires it (no installation attempted)")
class TemplateTests(unittest.TestCase):
    def setUp(self):
        path = ROOT / "probes" / "fixtures" / "qwen235-q3.jinja"
        raw = path.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), "40c21f34cf67d8c760ef72f8ad3ae5afad514299d4b06e91dd9a8d705af7b541")
        self.template = jinja2.Environment().from_string(raw.decode())
        self.tools = [{"type": "function", "function": {"name": "memory_replace", "parameters": {"type": "object"}}}]

    def render(self, body, generate=False):
        return self.template.render(messages=body["messages"], tools=self.tools, add_generation_prompt=generate)

    def test_extension_and_notes_preserve_completed_prefix(self):
        body = request()
        out, state, _ = mf.transition(body, KEY, None)
        previous = self.render(out)
        for value in ("alpha beta", "gamma", "delta", "alpha beta"):
            body = extend(body, render_system([block(value=value)]))
            out, state, _ = mf.transition(body, KEY, state)
            rendered = self.render(out)
            self.assertTrue(rendered.startswith(previous))
            previous = rendered
        self.assertIn("<|im_start|>system\n<memory_update>", previous)

    def test_full_request_prefix_with_plain_assistant_extension(self):
        body = request()
        first, state, _ = mf.transition(body, KEY, None)
        full_request = self.render(first, generate=True)
        body = extend(body, render_system([block(value="gamma")]))
        second, state, _ = mf.transition(body, KEY, state)
        self.assertTrue(self.render(second, generate=True).startswith(full_request))

    def test_generation_suffix_alone_is_not_completed_history(self):
        body = request()
        first, state, _ = mf.transition(body, KEY, None)
        # Equal upstream history with changed memory inserts a note before its
        # last user; a retry need not preserve the prior rendered prefix.
        body["messages"][0]["content"] = render_system([block(value="gamma")])
        second, state, _ = mf.transition(body, KEY, state)
        self.assertFalse(self.render(second, generate=True).startswith(self.render(first, generate=True)))

    def test_reasoning_counterexample_requires_live_prompt_measurement(self):
        body = request(history=[{"role": "user", "content": "alpha"},
                                {"role": "assistant", "content": "beta", "reasoning_content": "gamma"}])
        first, state, _ = mf.transition(body, KEY, None)
        body = copy.deepcopy(body)
        body["messages"].append({"role": "user", "content": "delta"})
        body["messages"][0]["content"] = render_system([block(value="gamma")])
        second, state, _ = mf.transition(body, KEY, state)
        before = self.render(first)
        after = self.render(second)
        self.assertIn("<think>\ngamma", before)
        self.assertNotIn("<think>\ngamma", after)
        self.assertFalse(after.startswith(before))


from memory_freeze_proxy_checks import ProxyChecks


if __name__ == "__main__":
    unittest.main(verbosity=2)
