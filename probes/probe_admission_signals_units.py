#!/usr/bin/env python3
"""Extract the pure H1 counter from source; no live probe imports or private text persists."""
import ast
import sys
from pathlib import Path
import unittest

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

SOURCE = Path(__file__).with_name('probe_llamacpp_gate.py')

class WarmLifecycle:
    """Actual producer main with injected synthetic services and start/stop state."""
    def __init__(self, root):
        self.root = root
        self.active = True
        self.trace = []
        self.agents = {}
        self.alias = 'qwen3.6-35b-a3b'

    def helm(self, action, key):
        self.trace.append('producer-' + action)
        self.active = action == 'start'
        return 0

    def run(self, argv):
        import argparse, json, os, signal, sys
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        source = SOURCE.with_name('probe_warm_wake_live.py')
        functions = [n for n in ast.parse(source.read_text()).body
                     if isinstance(n, ast.FunctionDef) and n.name in ('main', 'claim_warm_state')]
        def agent_list(name=None):
            return [SimpleNamespace(id='synthetic-' + nm, name=nm)
                    for nm in self.agents if name is None or name == nm]
        def provision(client, config):
            self.agents[config['name']] = True
            return SimpleNamespace(status='ok')
        def delete(name):
            self.trace.append('probe-delete')
            self.agents.pop(name, None)
            return 0
        turn = dict(assistant_chars=5, reasoning_events=0, think_leak=False, error=None,
                    first_content_s=2, hits=3, disk_exact=True)
        def seed(client, env, key, handle, pport, donor, subject, *args):
            self.agents[subject] = True
            (self.root / self.alias / 'request.json').write_text('{"synthetic":true}')
            return dict(A_recall=dict(turn), B_tool_at_depth=dict(turn), C_warm=dict(turn))
        g = SimpleNamespace(ENDPOINTS={'qwen36a3b': ('synthetic-unit', 8119)},
            HELM='synthetic-helm', unit_active=lambda unit:self.active, helm=self.helm,
            wait_health=lambda *args:0 if self.active else None,
            server_facts=lambda port:dict(alias=self.alias, n_ctx=262144),
            expected_alias=lambda key:'qwen3.6-35b-a3b', vram_used_mib=lambda:0,
            provider_find=lambda *args:None, provider_create=lambda *args:(200, 'synthetic-provider', None),
            registry_lookup=lambda *args:dict(present=True), set_window=Mock(),
            long_leg=seed, turn=lambda *args:dict(turn), probe_delete=delete,
            check_occupied=lambda *args:(False, [], []), EXIT_REFUSED=3)   # nobody home
        def scratch_path(value):
            return self.root / 'probes' if str(value) == '/mnt/vault/probes' else Path(value)
        scope = dict(argparse=argparse, json=json, os=os, signal=signal, sys=sys,
            Path=scratch_path, datetime=datetime, timezone=timezone, G=g, HOST_IP='synthetic',
            load_env=lambda:dict(LETTA_BASE_URL='synthetic', LETTA_SERVER_PASSWORD='placeholder'),
            Letta=lambda **kwargs:SimpleNamespace(agents=SimpleNamespace(list=agent_list)),
            provisioner=SimpleNamespace(BEINGS_ROOT=self.root / 'homes', provision_probe=provision),
            subprocess=SimpleNamespace(run=Mock()), time=SimpleNamespace(sleep=Mock(), time=lambda:1),
            log=lambda *args:None, wait_proxy=lambda *args:self.active,
            proxy_status=lambda *args:dict(target_up=self.active, warm_on_start=True, save=False,
                                          last_warm=dict(kind='replay', ok=True)),
            _roster_keys=lambda:{'qwen36a3b'})
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), scope)
        with patch.object(sys, 'argv', ['probe', *argv]):
            return scope['main']()

def counter():
    tree = ast.parse(SOURCE.read_text())
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'h1_signal']
    assert fns, 'H1 must collect scalar assistant/reasoning/leak/error signals'
    scope = {}
    exec(compile(ast.Module(body=fns, type_ignores=[]), str(SOURCE), 'exec'), scope)
    return scope['h1_signal']

class Signals(unittest.TestCase):
    def test_warm_standalone_stops_and_cleans(self):
        import json, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); b = WarmLifecycle(root); result = root / 'result.json'
            self.assertEqual(b.run(['--key', 'qwen36a3b', '--helm-proxy', '--state-dir', str(root),
                                    '--run-id', 'fixture', '--out', str(result)]), 0)
            self.assertFalse(b.active, 'standalone warm wake must still stop')
            self.assertEqual(b.trace.count('producer-stop'), 2)
            self.assertFalse(any((root / b.alias).iterdir()))
            self.assertEqual(b.agents, {})
            self.assertIs(json.loads(result.read_text())['X']['unit_active_after'], False)

    def test_warm_keep_server_defers_claimed_state(self):
        import json, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); b = WarmLifecycle(root); result = root / 'result.json'
            self.assertEqual(b.run(['--key', 'qwen36a3b', '--helm-proxy', '--keep-server',
                                    '--state-dir', str(root), '--run-id', 'fixture', '--out', str(result)]), 0)
            self.assertTrue(b.active, 'admission must restore provider while actual server remains up')
            self.assertEqual(b.trace.count('producer-stop'), 1)
            self.assertTrue((root / b.alias / 'request.json').exists(), 'only stopped wrapper cleans handed-off state')
            self.assertEqual(b.agents, {})
            rec = json.loads(result.read_text())
            self.assertIs(rec['warm_state_claimed'], True)
            self.assertIs(rec['X']['server_kept'], True)
            self.assertIs(rec['X']['state_cleanup_deferred'], True)

    def test_no_reply_text_in_record(self):
        fn = counter()
        rec = dict(assistant_chars=0, reasoning_events=0, think_leak=False, error=None)
        tail = fn(rec, dict(event_type='assistant_message', content='synthetic reply'), '')
        self.assertEqual(rec['assistant_chars'], 15)
        self.assertNotIn('synthetic reply', str(rec))
        fn(rec, dict(event_type='reasoning_message', content='synthetic thought'), tail)
        self.assertEqual(rec['reasoning_events'], 1)
        self.assertNotIn('synthetic thought', str(rec))
    def test_hidden_reasoning_counts_without_payload(self):
        fn = counter()
        rec = dict(assistant_chars=0, reasoning_events=0, think_leak=False, error=None)
        fn(rec, dict(event_type='hidden_reasoning_message', content='synthetic hidden payload'), '')
        self.assertEqual(rec['reasoning_events'], 1, 'hidden reasoning must fail thinking-off admission')
        self.assertNotIn('synthetic hidden payload', str(rec))

    def test_warm_wrong_alias_preserves_existing_alternate_state(self):
        # Execute only main() with synthetic dependencies; never import the live probe.
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import argparse, json, os, sys, tempfile
        source = SOURCE.with_name('probe_warm_wake_live.py')
        tree = ast.parse(source.read_text())
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                     and n.name in ('main', 'claim_warm_state')]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            alternate = root / 'qwen3.6-27b'
            alternate.mkdir()
            sentinel = alternate / 'preserve.txt'
            sentinel.write_text('synthetic existing state')
            agents = SimpleNamespace(list=Mock(return_value=[]))
            g = SimpleNamespace(ENDPOINTS={'qwen36a3b': ('synthetic-unit', 8119)},
                HELM='synthetic-helm', unit_active=Mock(return_value=True),
                helm=Mock(return_value=0), wait_health=Mock(return_value=0),
                server_facts=Mock(return_value={'alias':'qwen3.6-27b', 'n_ctx':262144}),
                expected_alias=Mock(return_value='qwen3.6-35b-a3b'),
                vram_used_mib=Mock(return_value=0), provider_find=Mock(return_value=None),
                provider_create=Mock(return_value=(400, None, None)),
                registry_lookup=Mock(return_value={}),
                check_occupied=Mock(return_value=(False, [], [])), EXIT_REFUSED=3)   # nobody home
            def scratch_path(value):
                return root / 'probes' if str(value) == '/mnt/vault/probes' else Path(value)
            scope = dict(argparse=argparse, json=json, os=os, sys=sys, Path=scratch_path,
                datetime=datetime, timezone=timezone, G=g, HOST_IP='synthetic',
                load_env=lambda:dict(LETTA_BASE_URL='synthetic', LETTA_SERVER_PASSWORD='placeholder'),
                Letta=lambda **kwargs:SimpleNamespace(agents=agents),
                provisioner=SimpleNamespace(BEINGS_ROOT=root / 'homes'),
                subprocess=SimpleNamespace(run=Mock()), time=SimpleNamespace(sleep=Mock()),
                log=lambda *args:None, wait_proxy=lambda *args:False)
            exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), scope)
            with patch.object(sys, 'argv', ['probe', '--key', 'qwen36a3b', '--helm-proxy', '--state-dir', str(root)]):
                self.assertNotEqual(scope['main'](), 0)
            self.assertTrue(sentinel.exists(), 'wrong served alias must never delete alternate warm state')
            self.assertEqual(sentinel.read_text(), 'synthetic existing state')
            g.provider_find.assert_not_called()
            g.provider_create.assert_not_called()

    def test_split_think_and_error(self):
        fn = counter(); rec = dict(assistant_chars=0, reasoning_events=0, think_leak=False, error=None)
        tail = fn(rec, dict(event_type='assistant_message', content='<thi'), '')
        fn(rec, dict(event_type='assistant_message', content='nk>'), tail)
        self.assertTrue(rec['think_leak'])
        fn(rec, dict(event_type='error', content='private synthetic error'), '')
        self.assertEqual(rec['error'], 'stream error')
        self.assertNotIn('private synthetic error', str(rec))
    def test_other_events_do_not_count_as_reply(self):
        fn = counter(); rec = dict(assistant_chars=0, reasoning_events=0, think_leak=False, error=None)
        for kind in ['tool_call_message', 'tool_return_message', 'unknown_future', 'turn_result']:
            fn(rec, dict(event_type=kind, content='synthetic'), '')
        self.assertEqual(rec['assistant_chars'], 0)
    def test_cumulative_content_counts_deltas_once(self):
        fn = counter(); rec = dict(assistant_chars=0, reasoning_events=0, think_leak=False, error=None)
        tail = fn(rec, dict(event_type='assistant_message', content='ab', delta='ab'), '')
        fn(rec, dict(event_type='assistant_message', content='abcd', delta='cd'), tail)
        self.assertEqual(rec['assistant_chars'], 4, 'Hearth accumulated content must not inflate character count')
    def test_producers_bind_run_identity(self):
        for name in ['probe_llamacpp_gate.py', 'probe_warm_wake_live.py']:
            text = SOURCE.with_name(name).read_text()
            self.assertIn('ap.add_argument("--run-id"', text)
            self.assertIn('"run_id": args.run_id', text)

if __name__ == '__main__':
    unittest.main(verbosity=2)
