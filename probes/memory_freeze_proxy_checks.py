"""Socket-free proxy integration checks, loaded by probe_memory_freeze_units.

The frozen legacy fixture preserves the pre-feature control flow, including
pre-lock persistence. Fixtures use only synthetic renderer-shaped content.
"""
from __future__ import annotations

import builtins
import copy
import hashlib
import json
import logging
import sys
import tempfile
import threading
import unittest
import types
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops"))
import memory_freeze as mf
import warm_proxy as wp
sys.path.insert(0, str(ROOT / "probes" / "fixtures"))
import warm_proxy_legacy_flow as legacy


def synthetic(value="alpha beta", identity="agent-synthetic-0"):
    metadata = (f"<memory_metadata>\n- AGENT_ID: {identity}\n- CONVERSATION_ID: default\n"
                "- System prompt last recompiled: 2026-09-29 00:00:00 UTC\n"
                "- 0 previous messages between you and the user are stored in recall memory\n</memory_metadata>")
    system = mf.Parsed("Synthetic instructions.", (mf.Block("persona", "Synthetic block.", False, 2000, value),),
                       "", metadata, identity, "default").render()
    return {"messages": [{"role": "system", "content": system}, {"role": "user", "content": "alpha"}],
            "stream": True, "tool_choice": "auto", "model": "synthetic-model"}


class Harness:
    def __init__(self, proxy):
        self.proxy = proxy
        self.forwarded = []
        self.reply = (True, 200)
        self.on_forward = None

    def _forward(self, raw):
        if self.on_forward:
            self.on_forward(raw)
        self.forwarded.append(raw)
        return self.reply

    def chat(self, body):
        raw = body if isinstance(body, bytes) else mf.encode(body)
        wp.Handler._chat(self, raw)
        return self.forwarded[-1]


class ProxyChecks(unittest.TestCase):
    def setUp(self):
        # Use the guard/runner's private TMPDIR, never a sibling of the checkout.
        self.tmp = tempfile.TemporaryDirectory(prefix="freeze-check-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.key = wp.being_key_for("agent-synthetic-0")

    def proxy(self, name="state", enabled=True, checked=True, **config):
        p = wp.WarmProxy(wp.Config(0, 0, "synthetic-alias", self.root / name,
                                  memory_freeze=enabled, save=False, **config))
        if enabled and checked:
            self.check_template(p)
        return p

    def check_template(self, p, template=None):
        if template is None:
            template = (ROOT / "probes/fixtures/qwen235-q3.jinja").read_text()
        with patch.object(p, "_target_json", return_value=(200, {"chat_template": template}, 0)):
            p._check_target_props()

    def note_pair(self, p):
        h = Harness(p)
        first = synthetic()
        h.chat(first)
        second = synthetic("beta gamma")
        second["messages"] += [{"role": "assistant", "content": "beta"}, {"role": "user", "content": "gamma"}]
        h.chat(second)
        return h, second

    def test_off_matches_legacy_sequence_bytes_files_and_timing(self):
        old, new = self.proxy("old", False), self.proxy("new", False)
        sequences = []
        a = synthetic()
        sequences.append(json.dumps(a, indent=2).encode())
        a["tools"] = [{"function": {"name": "z"}}, {"function": {"name": "a"}}]
        sequences.append(json.dumps(a, indent=1).encode())
        a["messages"][0]["content"] = synthetic("beta")["messages"][0]["content"]
        a["messages"].append({"role": "tool", "tool_call_id": "synthetic-call", "content": "alpha"})
        sequences.append(mf.encode(a))
        a["stream"] = False
        sequences.extend([mf.encode(a), b'{"messages":[{"role":"user","content":"alpha"}]}', b'not json'])
        a["messages"][1]["content"] = float("nan")
        sequences.append(json.dumps(a).encode())
        old.prepare_turn = types.MethodType(legacy.prepare_turn, old)
        outcomes = []
        real_persist = wp.persist_prompt
        for p, run in [(old, legacy._chat), (new, wp.Handler._chat)]:
            events = []
            h = Harness(p)
            enter = p.enter_turn
            def entering(key):
                events.append("enter")
                enter(key)
            def persisting(directory, key, raw):
                self.assertFalse(p.slot_lock.locked())
                events.append(("persist", key, raw))
                return real_persist(directory, key, raw)
            p.enter_turn = entering
            h.on_forward = lambda raw: events.append(("forward", raw))
            with patch.object(wp, "persist_prompt", side_effect=persisting), patch.object(legacy, "persist_prompt", side_effect=persisting):
                for raw in sequences:
                    run(h, raw)
            files = {f.name: f.read_bytes() for f in p.cfg.alias_dir.glob("*.json")}
            outcomes.append((events, h.forwarded, files, p.last_prompts))
            self.assertFalse(list(p.cfg.alias_dir.glob("*.freeze")))
        self.assertEqual(outcomes[0], outcomes[1])

    def test_lazy_import_and_failed_import_use_original_path(self):
        real_import = builtins.__import__
        calls = []
        def importing(name, *args, **kwargs):
            if name == "memory_freeze":
                calls.append(name)
                raise ImportError("synthetic-private-text")
            return real_import(name, *args, **kwargs)
        with patch("builtins.__import__", side_effect=importing):
            p = self.proxy(enabled=False)
            Harness(p).chat(synthetic())
            self.assertEqual(calls, [])
            with self.assertLogs("warm_proxy", "WARNING") as logs:
                p = self.proxy("missing", True)
                Harness(p).chat(synthetic())
                Harness(p).chat(synthetic("beta"))
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(logs.output), 1)
            self.assertIn("ImportError", logs.output[0])
            self.assertNotIn("synthetic-private-text", logs.output[0])
            self.assertIsNone(p.memory_freeze)

    def test_commit_lock_persisted_bytes_and_forward_fields(self):
        p = self.proxy()
        real_transition, real_persist = mf.transition, wp.persist_prompt
        def transition(*args):
            self.assertTrue(p.slot_lock.locked())
            return real_transition(*args)
        def persist(*args):
            self.assertTrue(p.slot_lock.locked())
            return real_persist(*args)
        with patch.object(mf, "transition", side_effect=transition), patch.object(wp, "persist_prompt", side_effect=persist):
            h, second = self.note_pair(p)
        raw = h.forwarded[-1]
        self.assertEqual(raw, (p.cfg.alias_dir / f"{self.key}.json").read_bytes())
        self.assertEqual(raw, p.last_prompt(self.key))
        result = json.loads(raw)
        self.assertEqual(len(result["messages"]), len(second["messages"]) + 1)
        self.assertEqual({k: v for k, v in result.items() if k != "messages"}, {k: v for k, v in second.items() if k != "messages"})
        self.assertEqual(result["messages"][1:-2] + result["messages"][-1:], second["messages"][1:])
        self.assertEqual((p.cfg.alias_dir / f"{self.key}.freeze").stat().st_mode & 0o777, 0o600)

    def test_same_key_concurrent_requests_commit_in_forward_order(self):
        p = self.proxy()
        h, first = self.note_pair(p)
        second = copy.deepcopy(first)
        second["messages"] += [{"role": "assistant", "content": "delta"}, {"role": "user", "content": "epsilon"}]
        entered = threading.Event()
        release = threading.Event()
        queued = threading.Event()
        original_queue = p.queue_prompt
        def queue(raw):
            result = original_queue(raw)
            queued.set()
            return result
        p.queue_prompt = queue
        committed = []
        real = mf.transition
        def transition(body, *args):
            committed.append(body["messages"][-1]["content"])
            return real(body, *args)
        one, two = Harness(p), Harness(p)
        one.on_forward = lambda raw: (entered.set(), release.wait(3))
        errors = []
        def run(harness, body):
            try:
                harness.chat(body)
            except BaseException as exc:
                errors.append(type(exc).__name__)
        with patch.object(mf, "transition", side_effect=transition):
            t1 = threading.Thread(target=run, args=(one, first))
            t2 = threading.Thread(target=run, args=(two, second))
            try:
                t1.start()
                self.assertTrue(entered.wait(3))
                queued.clear()
                t2.start()
                self.assertTrue(queued.wait(3))
                self.assertEqual(committed, ["gamma"])
                self.assertEqual(p.last_prompt(self.key), one.forwarded[-1] if one.forwarded else mf.encode(json.loads(h.forwarded[-1])) )
            finally:
                release.set()
                t1.join(3)
                if t2.ident is not None:
                    t2.join(3)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(committed, ["gamma", "epsilon"])
        self.assertEqual(p.last_prompt(self.key), two.forwarded[-1])

    def test_transform_and_pair_persistence_failures_fall_back(self):
        for failure in ("transform", "json", "freeze"):
            with self.subTest(failure=failure):
                p = self.proxy(failure)
                h, body = self.note_pair(p)
                body["messages"][0]["content"] = synthetic("gamma delta")["messages"][0]["content"]
                plain = mf.encode(body)
                target, attr = (mf, "transition") if failure == "transform" else ((wp, "persist_prompt") if failure == "json" else (p.freeze_store, "save"))
                original = getattr(target, attr)
                n = [0]
                def fail_once(*args, **kwargs):
                    n[0] += 1
                    if n[0] == 1:
                        raise OSError("synthetic-private-text")
                    return original(*args, **kwargs)
                with patch.object(target, attr, side_effect=fail_once), self.assertLogs("warm_proxy", "WARNING") as logs:
                    self.assertEqual(h.chat(plain), plain)
                self.assertNotIn("synthetic-private-text", "\n".join(logs.output))
                self.assertIsNone(p.freeze_store.states[self.key])
                self.assertFalse((p.cfg.alias_dir / f"{self.key}.freeze").exists())
                self.assertEqual((p.cfg.alias_dir / f"{self.key}.json").read_bytes(), plain)

    def test_restart_warm_replays_saved_note_body_without_reclassifying(self):
        p = self.proxy()
        h, second = self.note_pair(p)
        stored = h.forwarded[-1]
        p2 = self.proxy()
        calls = []
        p2._target_json = lambda method, path, body, timeout: (calls.append(body) or (200, {}, 0))
        p2.warm()
        self.assertEqual(calls, [wp.replay_body(stored)])
        self.assertEqual(json.loads(calls[0])["messages"], json.loads(stored)["messages"])
        self.assertEqual(Harness(p2).chat(second), stored)
        self.assertEqual(len(p2.freeze_store.states[self.key].notes), 1)

    def test_pending_failure_survives_restart_and_warm_replay(self):
        p = self.proxy()
        h, body = self.note_pair(p)
        body["messages"] += [
            {"role": "assistant", "tool_calls": [{"id": "synthetic-call", "function": {
                "name": "memory_replace", "arguments": '{"label":"persona"}'}}]},
            {"role": "tool", "tool_call_id": "synthetic-call", "content": '{"status":"Failed"}'}]
        h.chat(body)
        self.assertTrue(p.freeze_store.states[self.key].rebase_pending)
        p2 = self.proxy()
        p2._target_json = lambda *args: (200, {}, 0)
        p2.warm()
        body["messages"].append({"role": "user", "content": "delta"})
        self.assertEqual(Harness(p2).chat(body), mf.encode(body))
        self.assertEqual(p2.freeze_counts["rebase:failed-edit"], 1)
        self.assertFalse(p2.freeze_store.states[self.key].rebase_pending)

    def test_bad_forward_unknown_slot_preserves_notes_on_retry(self):
        for reply in ((False, 502), (False, 200), (True, 400)):
            p = self.proxy(str(reply))
            h, body = self.note_pair(p)
            h.reply = reply
            h.chat(body)
            self.assertEqual(len(p.freeze_store.states[self.key].notes), 1)
            self.assertIsNone(p.current_slot_key)
            h.reply = (True, 200)
            retry = h.chat(body)
            self.assertEqual(retry, h.forwarded[-2])
            self.assertEqual(len(p.freeze_store.states[self.key].notes), 1)
            self.assertEqual(p.freeze_counts["rebase:cold"], 0)

    def test_keys_cold_slot_bins_and_ineligible_transitions(self):
        p = self.proxy()
        h, body = self.note_pair(p)
        second_key = wp.being_key_for("agent-synthetic-1")
        h.chat(synthetic("delta", "agent-synthetic-1"))
        self.assertEqual(p.current_slot_key, second_key)
        h.chat(body)
        self.assertEqual(p.freeze_store.states[self.key].notes, ())
        self.assertNotEqual(p.freeze_store.states[self.key].F, p.freeze_store.states[second_key].F)
        h, body = self.note_pair(p)
        (p.cfg.alias_dir / f"{self.key}.bin").write_bytes(b"synthetic")
        p.current_slot_key = second_key
        p.slot_op = lambda *args: False
        h.chat(body)
        self.assertEqual(len(p.freeze_store.states[self.key].notes), 1)
        body["stream"] = False
        h.chat(body)
        self.assertEqual(p.freeze_store.states[self.key].F, body["messages"][0]["content"])
        self.assertEqual(p.freeze_store.states[self.key].notes, ())
        body["messages"][0]["content"] = [{"type": "text", "text": body["messages"][0]["content"]}]
        h.chat(body)
        self.assertIsNone(p.freeze_store.states[self.key])

    def test_status_and_log_privacy(self):
        p = self.proxy()
        with self.assertLogs("warm_proxy", "INFO") as logs:
            self.note_pair(p)
        text = json.dumps(p.status()) + "\n".join(logs.output)
        for private in ("agent-synthetic-0", "persona", "alpha beta", "beta gamma", "Synthetic instructions."):
            self.assertNotIn(private, text)
        self.assertEqual(p.status()["memory_freeze"], {"enabled": True, "template_ok": True, "counts": {"rebase:first": 1, "note:blocks=1": 1}})

    def test_flags(self):
        with patch.object(logging, "basicConfig"):
            cfg = wp.parse_args(["--listen", "1", "--target", "2", "--alias", "synthetic"])
        self.assertFalse(cfg.memory_freeze)
        self.assertEqual((cfg.memory_freeze_max_notes, cfg.memory_freeze_budget_chars), (12, 16000))
        with patch.object(logging, "basicConfig"):
            cfg = wp.parse_args(["--listen", "1", "--target", "2", "--alias", "synthetic", "--memory-freeze",
                                 "--memory-freeze-max-notes", "2", "--memory-freeze-budget-chars", "30"])
        self.assertTrue(cfg.memory_freeze)
        self.assertEqual((cfg.memory_freeze_max_notes, cfg.memory_freeze_budget_chars), (2, 30))

    def test_template_fixture_hash_and_never_checked_gate(self):
        raw = (ROOT / "probes/fixtures/qwen235-q3.jinja").read_bytes()
        self.assertEqual(wp.MEMORY_FREEZE_TEMPLATE_SHA256, {hashlib.sha256(raw).hexdigest()})
        p = self.proxy(checked=False)
        self.assertIsNone(p.status()["memory_freeze"]["template_ok"])
        h, body = self.note_pair(p)
        self.assertEqual(h.forwarded[-1], mf.encode(body))
        self.assertEqual(p.freeze_store.states[self.key].F, body["messages"][0]["content"])
        self.assertEqual(p.freeze_store.states[self.key].notes, ())
        self.assertEqual(p.freeze_counts["disabled:template"], 2)
        self.check_template(p)
        self.assertTrue(p.status()["memory_freeze"]["template_ok"])
        body["messages"][0]["content"] = synthetic("delta")["messages"][0]["content"]
        self.assertNotEqual(h.chat(body), mf.encode(body))

    def test_template_recheck_failures_clear_approval_and_notes(self):
        cases = [(503, {}, 0), (200, {}, 0), (200, {"chat_template": None}, 0),
                 (200, {"chat_template": "unknown synthetic template"}, 0),
                 OSError("synthetic-private-text")]
        for i, result in enumerate(cases):
            with self.subTest(case=i):
                p = self.proxy(str(i))
                h, body = self.note_pair(p)
                kwargs = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
                with patch.object(p, "_target_json", **kwargs):
                    p._check_target_props()
                self.assertFalse(p.status()["memory_freeze"]["template_ok"])
                self.assertEqual(h.chat(body), mf.encode(body))
                state = p.freeze_store.states[self.key]
                self.assertEqual(state.F, body["messages"][0]["content"])
                self.assertEqual(state.notes, ())
                self.assertEqual(p.freeze_counts["disabled:template"], 1)

    def test_template_gate_also_covers_ineligible_and_invalid_json(self):
        p = self.proxy(checked=False)
        h = Harness(p)
        bodies = [synthetic(), synthetic(), {"messages": []}, b"not json"]
        bodies[0]["stream"] = False
        bodies[1]["messages"][0]["content"] = "synthetic malformed system"
        for body in bodies:
            raw = body if isinstance(body, bytes) else mf.encode(body)
            self.assertEqual(h.chat(raw), raw)
        self.assertEqual(p.freeze_counts["disabled:template"], 4)

    def test_template_gate_blocks_saved_note_replay_after_restart(self):
        p = self.proxy()
        self.note_pair(p)
        p2 = self.proxy(checked=False)
        with patch.object(p2, "_target_json") as target, patch.object(p2, "slot_op") as slot:
            p2.warm()
        target.assert_not_called()
        slot.assert_not_called()
        self.assertIsNone(p2.current_slot_key)
        self.check_template(p2)
        with patch.object(p2, "_target_json", return_value=(200, {}, 0)) as target:
            p2.warm()
        self.assertEqual(target.call_count, 1)

    def test_template_allowlist_extensions_and_cli_validation(self):
        template = "Synthetic template extension."
        digest = hashlib.sha256(template.encode()).hexdigest()
        argv = ["--listen", "1", "--target", "2", "--alias", "synthetic",
                "--memory-freeze-template-sha256", digest.upper(),
                "--memory-freeze-template-sha256", "a" * 64]
        with patch.object(logging, "basicConfig"):
            cfg = wp.parse_args(argv)
        self.assertEqual(cfg.memory_freeze_template_sha256, (digest, "a" * 64))
        p = self.proxy(memory_freeze_template_sha256=cfg.memory_freeze_template_sha256)
        self.assertTrue(p.freeze_template_ok)  # built-in entry still allowed
        self.check_template(p, template)
        self.assertTrue(p.freeze_template_ok)
        self.assertEqual(p.freeze_template_sha256, digest)
        with patch("sys.stderr"), self.assertRaises(SystemExit) as exc:
            wp.parse_args(argv + ["--memory-freeze-template-sha256", "invalid"])
        self.assertEqual(exc.exception.code, 2)

    def test_watcher_rechecks_every_target_up_and_invalidates_down(self):
        p = self.proxy(checked=False)
        fixture = (ROOT / "probes/fixtures/qwen235-q3.jinja").read_text()
        observations = iter([True, False, True])
        checks = []
        def health():
            return next(observations)
        def props(*args):
            checks.append(args)
            return (200, {"chat_template": fixture if len(checks) == 1 else "unknown"}, 0)
        gates = []
        def stopped(_):
            gates.append(p.freeze_template_ok)
            return len(gates) == 3
        # Alternate a health poll and the normal watcher wait without sleeping.
        with patch.object(p, "check_health", side_effect=health), \
             patch.object(p, "_target_json", side_effect=props), \
             patch.object(p._stop, "wait", side_effect=stopped), \
             patch.object(wp.time, "monotonic", side_effect=[0, 1, 5, 6, 10, 11]):
            p._watch()
        self.assertEqual(gates, [True, None, False])
        self.assertEqual(checks, [("GET", "/props", None, 10)] * 2)

    def test_turn_after_target_down_rechecks_template_itself(self):
        fixture = (ROOT / "probes/fixtures/qwen235-q3.jinja").read_text()
        # A transient down (a health poll timing out mid-turn): the next turn asks
        # /props itself and keeps its notes instead of folding them back.
        p = self.proxy("blip")
        h, body = self.note_pair(p)
        p.freeze_template_ok, p.freeze_template_recheck = None, True
        with patch.object(p, "_target_json", return_value=(200, {"chat_template": fixture}, 0)) as target:
            again = h.chat(body)
        target.assert_called_once_with("GET", "/props", None, 10)
        self.assertEqual(again, h.forwarded[-2])
        self.assertEqual(len(p.freeze_store.states[self.key].notes), 1)
        self.assertTrue(p.freeze_template_ok)
        self.assertFalse(p.freeze_template_recheck)
        self.assertEqual(p.freeze_counts["disabled:template"], 0)
        # A restart onto another template: the same recheck refuses and the notes fold back.
        p2 = self.proxy("switch")
        h2, body2 = self.note_pair(p2)
        p2.freeze_template_ok, p2.freeze_template_recheck = None, True
        with patch.object(p2, "_target_json", return_value=(200, {"chat_template": "unknown synthetic template"}, 0)):
            out = h2.chat(body2)
        self.assertEqual(out, mf.encode(body2))
        self.assertEqual(p2.freeze_store.states[self.key].notes, ())
        self.assertFalse(p2.freeze_template_ok)
        self.assertEqual(p2.freeze_counts["disabled:template"], 1)

    def test_failed_unknown_tool_truncated_return_retry_keeps_pending(self):
        p = self.proxy()
        h, body = self.note_pair(p)
        body["messages"] += [
            {"role": "assistant", "tool_calls": [{"id": "synthetic-call", "function": {
                "name": "future_tool", "arguments": '{"path":"/memories/persona"}'}}]},
            {"role": "tool", "tool_call_id": "synthetic-call", "content": '{"status":"Failed","message":"'}]
        h.reply = (False, 200)
        attempted = h.chat(body)
        self.assertTrue(p.freeze_store.states[self.key].rebase_pending)
        h.reply = (True, 200)
        self.assertEqual(h.chat(body), attempted)
        self.assertTrue(p.freeze_store.states[self.key].rebase_pending)
        body["messages"].append({"role": "user", "content": "delta"})
        self.assertEqual(h.chat(body), mf.encode(body))
        self.assertEqual(p.freeze_counts["rebase:failed-edit"], 1)
