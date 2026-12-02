#!/usr/bin/env python3
"""H4: resource boundaries, disk accounting and fail-closed launch; no services."""
from __future__ import annotations
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
sys.path.append(str(Path(__file__).resolve().parents[1] / 'probes' / 'fixtures'))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import hands_cage as cage

class BudgetTests(unittest.TestCase):
    def test_cage_creates_user_namespace_before_disabling_nested_namespaces(self):
        argv = cage._build_bwrap_argv(7, *(Path('/synthetic') / k for k in
               ('Chamber', 'Lattice', 'Memory', 'home', 'bridge')), 'exec "$@"', ['true'])
        # --unshare-all is best effort for user namespaces. --disable-userns
        # requires an explicit --unshare-user even in a nested startup harness.
        self.assertIn('--unshare-user', argv)
        self.assertLess(argv.index('--unshare-user'), argv.index('--disable-userns'))

    def test_boot_pins_hard_limits_and_private_mask(self):
        boot = cage._resource_boot()
        for part in ('umask 077', 'ulimit -v 33554432','ulimit -t 180',
                     'ulimit -n 256', 'ulimit -f 262144', 'ulimit -c 0'):
            self.assertIn(part + ' || exit 1;', boot)
        self.assertNotIn('ulimit -u', boot, 'shared uid must never get a task rlimit')
        for name, value in {'ADDRESS_SPACE_KIB': 33554432, 'CPU_SECONDS': 180,
                'OPEN_FILES': 256, 'FILE_SIZE_LIMIT_KIB': 262144,
                'MEMORY_BYTES': 2147483648, 'TASKS_MAX': 64,
                'DISK_BYTES': 536870912, 'DISK_FILES': 4096,
                'FREE_BYTES': 21474836480, 'FREE_INODES': 262144,
                'IO_WRITE_BPS': 67108864,
                'CHECK_INTERVAL': 0.25}.items():
            self.assertEqual(getattr(cage, name), value, name)
        argv = cage._build_bwrap_argv(7, *(Path('/synthetic') / k for k in
               ('Chamber', 'Lattice', 'Memory', 'home', 'bridge')), 'exec "$@"', ['true'])
        self.assertIn(boot, argv[argv.index('bash') + 2], 'caller cannot drop boot limits')
        self.assertIn('--disable-userns', argv)
        self.assertIn('--size', argv)
        self.assertEqual(argv[argv.index('--size') + 1], '67108864')

    def test_disk_growth_counts_new_entries_and_growth_without_delete_credit(self):
        with tempfile.TemporaryDirectory() as td:
            room = Path(td)
            (room / 'old').write_bytes(b'a' * 100)
            budget = cage.RoomBudget([room], byte_limit=100, file_limit=2)
            (room / 'old').unlink()
            (room / 'new').write_bytes(b'b' * 101)
            self.assertEqual(budget.reason(), 'disk_bytes')
            (room / 'new').unlink()
            budget.byte_limit = 100000
            (room / 'a').mkdir()
            (room / 'a' / 'b').touch()
            (room / 'link').symlink_to('/never/follow')
            self.assertEqual(budget.reason(), 'disk_files')

    def test_disk_scans_refuse_unmeasurable_room_and_do_not_follow_links(self):
        with tempfile.TemporaryDirectory() as td:
            room = Path(td)
            (room / 'link').symlink_to('/never/follow')
            self.assertIsNone(cage.RoomBudget([room]).reason())
            with mock.patch.object(cage.os, 'scandir', side_effect=PermissionError):
                self.assertEqual(cage.RoomBudget([room]).reason(), 'disk_unreadable')

    def test_free_space_and_inode_floors(self):
        floor = mock.Mock(f_bavail=100, f_frsize=4096, f_favail=100000)
        with mock.patch.object(cage.os, 'statvfs', return_value=floor):
            self.assertEqual(cage._disk_floor([Path('/synthetic')]), 'disk_space')
            floor.f_bavail = 10**9
            floor.f_favail = 9
            self.assertEqual(cage._disk_floor([Path('/synthetic')]), 'disk_inodes')
            floor.f_favail = 10**6
            self.assertIsNone(cage._disk_floor([Path('/synthetic')]))

    def test_delegated_cgroup_pins_aggregate_limits_and_attach_before_exec(self):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td)
            for name, value in {'cgroup.controllers': 'cpu memory pids',
                'cgroup.subtree_control': 'cpu memory pids', 'cgroup.procs': ''}.items():
                (parent / name).write_text(value)
            with mock.patch.object(cage, '_delegated_parent', return_value=parent):
                resources = cage.CageResources.delegated()
            group = resources.path
            for name, value in {'memory.max': str(2 * 1024**3), 'memory.swap.max': '0',
                'memory.oom.group': '1', 'pids.max': '64', 'cpu.max': '100000 100000'}.items():
                self.assertEqual((group / name).read_text(), value)
            resources.attach()
            self.assertEqual((group / 'cgroup.procs').read_text(), str(os.getpid()))
            resources.kill()
            self.assertEqual((group / 'cgroup.kill').read_text(), '1')

    def test_no_safe_task_isolation_refuses_before_child_launch(self):
        with mock.patch.object(cage.CageResources, 'delegated', side_effect=OSError), \
             mock.patch.object(cage.CageResources, 'user_scope', side_effect=OSError):
            with self.assertRaises(cage.BudgetUnavailable):
                cage.CageResources.acquire()

    def test_monitor_stops_all_tasks_and_reports_disk_budget(self):
        resources = mock.Mock()
        resources.reason.return_value = None
        proc = mock.Mock()
        proc.poll.return_value = None
        budget = mock.Mock()
        budget.reason.return_value = 'disk_files'
        result = cage._monitor(proc, resources, budget, timeout=300)
        self.assertEqual(result, cage.BUDGET_EXIT_CODES['disk_files'])
        resources.kill.assert_called_once()
        proc.wait.assert_called_once()

    def test_user_scope_command_pins_all_aggregate_properties(self):
        resources = cage.CageResources(unit='synthetic.scope')
        argv = resources.argv(['bwrap'])
        for value in ('--property=MemoryMax=2147483648', '--property=MemorySwapMax=0',
                      '--property=MemoryOOMGroup=yes', '--property=TasksMax=64', '--property=CPUQuota=100%'):
            self.assertIn(value, argv)
        self.assertEqual(argv[-2:], ['--', 'bwrap'])

    def test_scope_availability_probe_checks_actual_kernel_limits(self):
        with (mock.patch.object(cage.Path, 'exists', return_value=True),
              mock.patch.object(cage.shutil, 'which', return_value='/synthetic/systemd-run'),
              mock.patch.object(cage.subprocess, 'run', return_value=mock.Mock(returncode=0)) as launch):
            cage.CageResources.user_scope()
        probe = launch.call_args_list[1].args[0]
        self.assertIn('-c', probe)
        script = probe[probe.index('-c') + 1]
        for value in ('/proc/self/cgroup', '/sys/fs/cgroup', 'memory.max', '2147483648',
                      'memory.swap.max', 'memory.oom.group', 'pids.max', '64',
                      'cpu.max', '100000 100000'):
            self.assertIn(value, script)
        self.assertIn('raise SystemExit', script)

    def test_memory_tasks_and_total_cpu_events_end_the_run(self):
        with tempfile.TemporaryDirectory() as td:
            group = Path(td)
            resources = cage.CageResources(path=group)
            for reason, file, value in (('memory', 'memory.events', 'max 1'),
                                      ('tasks', 'pids.events', 'max 1'),
                                      ('cpu', 'cpu.stat', 'usage_usec 180000001')):
                for name, text in {'memory.events': 'max 0', 'pids.events': 'max 0',
                                   'cpu.stat': 'usage_usec 0'}.items():
                    (group / name).write_text(text)
                (group / file).write_text(value)
                self.assertEqual(resources.reason(), reason)

    def test_kernel_hard_limits_and_private_file_creation(self):
        import json
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            code = ('import resource,os,json; '
                    'open("private-file","w").close(); '
                    'print(json.dumps([resource.getrlimit(k) for k in '
                    '(resource.RLIMIT_AS,resource.RLIMIT_CPU,resource.RLIMIT_NOFILE,resource.RLIMIT_FSIZE)])); '
                    'print(oct(os.stat("private-file").st_mode & 0o777))')
            result = subprocess.run(['bash', '-c', cage._resource_boot() + 'exec "$@"',
                'check', sys.executable, '-c', code], cwd=td, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = result.stdout.splitlines()
            self.assertEqual(json.loads(rows[0]), [[34359738368]*2, [180]*2, [256]*2, [268435456]*2])
            self.assertEqual(rows[1], '0o600')

    def test_pre_run_floor_starts_no_command_or_bridge(self):
        with tempfile.TemporaryDirectory() as td:
            rooms = {name: Path(td) / name for name in ('Chamber', 'Lattice', 'Memory')}
            for path in rooms.values():
                path.mkdir()
            with mock.patch.object(cage.CageResources, 'acquire', return_value=mock.Mock()), \
                 mock.patch.object(cage, 'resolve_rooms', return_value=rooms), \
                 mock.patch.object(cage, '_disk_floor', return_value='disk_space'), \
                 mock.patch.object(cage.subprocess, 'Popen') as launch:
                result = cage.run('synthetic-home', ['true'])
                self.assertEqual(result.returncode, cage.BUDGET_EXIT_CODES['disk_space'])
                launch.assert_not_called()

    def test_completion_note_uses_fixed_budget_reason_without_output(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import server
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.object(server.being_config, 'resolve_within', return_value=root):
                relative = server._write_hands_inbox_note('synthetic-home', 'synthetic-run', {
                    'status': 'error', 'turns': 1, 'return_code': 83,
                    'termination_reason': 'disk_bytes', 'stderr': 'private-sentinel'})
            text = (root / Path(relative).name).read_text()
            self.assertIn('storage growth budget', text)
            self.assertNotIn('private-sentinel', text)

    def test_normal_exit_after_scope_collection_is_not_a_budget_refusal(self):
        resources = mock.Mock()
        resources.reason.return_value = 'limits_unconfirmed'
        budget = mock.Mock(paths=[])
        budget.reason.return_value = None
        proc = mock.Mock()
        proc.poll.return_value = 0
        self.assertEqual(cage._monitor(proc, resources, budget, 300), 0)
        resources.kill.assert_not_called()

    def test_stop_is_not_swallowed_by_resource_fallback(self):
        with (mock.patch.object(cage.CageResources, 'user_scope', side_effect=cage.CageStopped),
              mock.patch.object(cage.CageResources, 'delegated') as fallback):
            with self.assertRaises(cage.CageStopped):
                cage.CageResources.acquire()
            fallback.assert_not_called()

    def test_host_bridge_child_gets_the_same_hard_limits_before_exec(self):
        resources = mock.Mock()
        with mock.patch.object(cage.resource, 'setrlimit') as limit:
            cage._child_setup(resources)
        resources.attach.assert_called_once()
        self.assertEqual(limit.call_args_list, [mock.call(key, (value, value)) for key, value in (
            (cage.resource.RLIMIT_AS, 34359738368), (cage.resource.RLIMIT_CPU, 180),
            (cage.resource.RLIMIT_NOFILE, 256), (cage.resource.RLIMIT_FSIZE, 268435456),
            (cage.resource.RLIMIT_CORE, 0))])

    def test_address_space_limit_leaves_room_for_node(self):
        # Measured 2026-10-10 with the real Letta Code client (Node 24) in the real
        # cage: the client starts at 18 GiB and fails to connect at 17 GiB (V8 reserves
        # address space; it is not memory). The limit must stay above that floor.
        self.assertGreaterEqual(cage.ADDRESS_SPACE_KIB, 18 * 1024 * 1024)

    # ── round three: no per-run limit means the run does not start ──
    ISOLATION_WORDS = ('Hands could not start: this machine could not give the run its own '
                       'memory and process limits. Nothing was changed.')

    @staticmethod
    def _client(*extra):
        # The launch as server.py builds it, shell allowance and all.
        return ['/synthetic/node_modules/.bin/letta', '--backend', 'api', '--new',
                '--permission-mode', 'acceptEdits', '--allowedTools', 'Bash', *extra,
                '--output-format', 'json']

    def _run_without_cgroup(self, command):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as td:
            rooms = {name: Path(td) / name for name in ('Chamber', 'Lattice', 'Memory')}
            for path in rooms.values():
                path.mkdir()
            err = io.StringIO()
            with mock.patch.object(cage.CageResources, 'acquire', side_effect=cage.BudgetUnavailable), \
                 mock.patch.object(cage, 'resolve_rooms', return_value=rooms) as made_rooms, \
                 mock.patch.object(cage, '_disk_floor', return_value=None), \
                 mock.patch.object(cage, '_monitor', return_value=0) as monitor, \
                 mock.patch.object(cage.time, 'sleep', lambda s: None), \
                 mock.patch.object(cage.subprocess, 'Popen') as launch, \
                 contextlib.redirect_stderr(err):
                result = cage.run('synthetic-home', command, extra_env={'LETTA_API_KEY': 'synthetic'})
            return result, launch, monitor, made_rooms, err.getvalue()

    def test_no_backend_means_no_run_not_even_a_run_without_shell(self):
        for command in (self._client(), ['bash', '-c', 'true'], self._client('--yolo'),
                        [self._client()[0], '--permission-mode', 'plan']):
            result, launch, monitor, made_rooms, said = self._run_without_cgroup(command)
            self.assertEqual(result.returncode, cage.BUDGET_EXIT_CODES['isolation'], command)
            launch.assert_not_called()      # no client, no cage, and so no host bridge
            monitor.assert_not_called()
            made_rooms.assert_not_called()  # nothing was made in the being's home

    def test_the_fallback_is_gone_from_the_cage(self):
        for name in ('NoCgroup', '_without_shell', 'SHELL_OFF_NOTE', 'SHELL_TOOLS', 'SAFE_PERMISSION_MODES'):
            self.assertFalse(hasattr(cage, name), name)

    def test_the_isolation_words_are_one_true_plain_statement(self):
        self.assertEqual(cage.BUDGET_NOTES['isolation'], self.ISOLATION_WORDS)

    # ── round four: a stop AFTER a process started is a different, true sentence ──
    STOPPED_WORDS = ("Hands was stopped because this machine could not confirm the run's memory "
                     "and process limits. Files it had already changed stay as they are.")

    def test_a_stop_after_a_process_started_has_its_own_code_and_words(self):
        self.assertEqual(cage.BUDGET_EXIT_CODES['isolation'], 88, 'nothing was started: unchanged')
        code = cage.BUDGET_EXIT_CODES['limits_unconfirmed']
        self.assertNotIn(code, [c for k, c in cage.BUDGET_EXIT_CODES.items() if k != 'limits_unconfirmed'])
        self.assertEqual(cage.BUDGET_NOTES['limits_unconfirmed'], self.STOPPED_WORDS)
        self.assertEqual(cage.BUDGET_NOTES['isolation'], self.ISOLATION_WORDS)
        for claim in ('could not start', 'Nothing was changed'):
            self.assertNotIn(claim, cage.BUDGET_NOTES['limits_unconfirmed'])

    def test_the_cage_says_the_true_sentence_for_each_of_the_two_exits(self):
        import contextlib
        import io
        for reason, words in (('isolation', self.ISOLATION_WORDS), ('limits_unconfirmed', self.STOPPED_WORDS)):
            err = io.StringIO()
            done = cage.subprocess.CompletedProcess(['x'], cage.BUDGET_EXIT_CODES[reason])
            with mock.patch.object(cage, 'run', return_value=done), \
                 mock.patch.object(cage.sys, 'argv', ['hands_cage.py', '--being', 'synthetic-home', '--', 'true']), \
                 mock.patch.object(cage.signal, 'signal'), \
                 contextlib.redirect_stderr(err):
                rc = cage.main()
            self.assertEqual(rc, cage.BUDGET_EXIT_CODES[reason])
            self.assertEqual(err.getvalue().strip(), words)

    def test_limit_files_that_cannot_be_read_while_the_run_goes_on_stop_it_with_the_new_reason(self):
        with tempfile.TemporaryDirectory() as td:
            resources = cage.CageResources(path=Path(td))          # a group whose files are not there
            self.assertEqual(resources.reason(), 'limits_unconfirmed')
        resources = mock.Mock()
        resources.reason.return_value = 'limits_unconfirmed'
        budget = mock.Mock(paths=[])
        budget.reason.return_value = None
        proc = mock.Mock()
        proc.poll.return_value = None                              # the client is still running
        with mock.patch.object(cage.time, 'sleep', lambda s: None):
            rc = cage._monitor(proc, resources, budget, 300)
        self.assertEqual(rc, cage.BUDGET_EXIT_CODES['limits_unconfirmed'])
        resources.kill.assert_called_once()

    def test_the_inbox_note_for_a_stop_after_start_keeps_the_partial_work_guidance(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import server
        for record in ({'status': 'no_turn', 'turns': 0}, {'status': 'error', 'turns': 1},
                       {'status': 'error', 'turns': None}):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                with mock.patch.object(server.being_config, 'resolve_within', return_value=root):
                    relative = server._write_hands_inbox_note('synthetic-home', 'synthetic-run', {
                        **record, 'return_code': 91, 'termination_reason': 'limits_unconfirmed'})
                text = (root / Path(relative).name).read_text()
            with self.subTest(record=record):
                self.assertIn(self.STOPPED_WORDS, text)
                self.assertIn('partial work', text)
                for claim in ('could not start', 'Nothing was changed'):
                    self.assertNotIn(claim, text)
        # the other exit keeps its note: nothing started, nothing to look for
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.object(server.being_config, 'resolve_within', return_value=root):
                relative = server._write_hands_inbox_note('synthetic-home', 'synthetic-run', {
                    'status': 'no_turn', 'turns': 0, 'return_code': 88, 'termination_reason': 'isolation'})
            text = (root / Path(relative).name).read_text()
        self.assertIn(self.ISOLATION_WORDS, text)
        self.assertNotIn('partial work', text)

    def test_the_run_record_names_the_reason_from_the_exit_code(self):
        self.assertEqual(next(k for k, c in cage.BUDGET_EXIT_CODES.items()
                              if c == cage.BUDGET_EXIT_CODES['limits_unconfirmed']), 'limits_unconfirmed')

    def test_the_technical_sheet_keeps_the_two_exits_apart(self):
        if osk.withheld('archive/reference/Hearth_Technical_Fact_Sheet.md'):
            self.skipTest('the technical-sheet check reads archive/reference/'
                          'Hearth_Technical_Fact_Sheet.md, left out of this copy')
        sheet = (Path(__file__).resolve().parents[1] / 'archive' / 'reference'
                 / 'Hearth_Technical_Fact_Sheet.md').read_text(encoding='utf-8')
        self.assertIn('exits 88 before it starts a client', sheet)
        self.assertIn('exit 91', sheet)
        self.assertIn(self.STOPPED_WORDS, sheet)

    def test_the_being_is_told_so_in_its_inbox_note(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import server
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.object(server.being_config, 'resolve_within', return_value=root):
                relative = server._write_hands_inbox_note('synthetic-home', 'synthetic-run', {
                    'status': 'no_turn', 'turns': 0, 'return_code': 88,
                    'termination_reason': 'isolation'})
            text = (root / Path(relative).name).read_text()
        self.assertIn(self.ISOLATION_WORDS, text)
        self.assertIn('# Your Hands session did not run', text)
        # one sentence, not that one after a paragraph that sends the being to look for partial work
        self.assertNotIn('partial work', text)
        self.assertNotIn('startup files', text)
        self.assertNotIn('switched off', text)

    def test_the_run_record_has_no_shell_flag_and_the_note_no_shell_sentence(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import server
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'stderr.log'
            log.write_text('Shell commands are switched off for this run: this machine cannot give '
                           'commands their own memory and process limit.\n')
            self.assertEqual(server._hands_cage_flags(log), {}, 'a line no one writes any more is not read')
            root = Path(td)
            with mock.patch.object(server.being_config, 'resolve_within', return_value=root):
                relative = server._write_hands_inbox_note('synthetic-home', 'run-flag', {
                    'status': 'exited', 'turns': 1, 'return_code': 0, 'shell_disabled': True})
            self.assertNotIn('switched off', (root / Path(relative).name).read_text())

    # ── round three: the client's command hooks are off inside the cage, always ──
    def _settings(self, agent_id):
        import json
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cage._write_settings(home, Path('/synthetic/Chamber'), Path('/synthetic/Lattice'), agent_id)
            return (json.loads((home / '.letta' / 'settings.json').read_text()),
                    oct((home / '.letta' / 'settings.json').stat().st_mode & 0o777))

    def test_the_cage_home_settings_switch_the_clients_command_hooks_off(self):
        for agent_id in ('agent-synthetic', None):
            written, mode = self._settings(agent_id)
            self.assertEqual(written.get('hooks'), {'disabled': True}, agent_id)
            self.assertIs(written.get('createDefaultAgents'), False)
            self.assertEqual(written.get('lastAgent'), agent_id)
            self.assertEqual(mode, '0o600')

    def test_the_cage_home_settings_stop_the_clients_start_of_run_git_question(self):
        # `git status` in the Chamber runs whatever .git/config's core.fsmonitor
        # names (harness H15 showed it): the client must not ask.
        for agent_id in ('agent-synthetic', None):
            written, _mode = self._settings(agent_id)
            self.assertIs(written.get('sessionContextEnabled'), False, agent_id)

    def test_ending_a_run_also_ends_the_cage_process_itself(self):
        # If the group kill does not end the cage process, the stop must still reach it.
        resources = mock.Mock()
        resources.reason.return_value = None
        proc = mock.Mock()
        proc.poll.return_value = None
        budget = mock.Mock()
        budget.reason.return_value = 'disk_bytes'
        cage._monitor(proc, resources, budget, timeout=300)
        proc.kill.assert_called_once()

    # ── round two: the real group's limits are re-read; rlimits on both backends ──
    LIMITS = {'memory.max': str(2 * 1024**3), 'memory.swap.max': '0',
              'pids.max': '64', 'cpu.max': '100000 100000'}

    def _run_with(self, resources):
        with tempfile.TemporaryDirectory() as td:
            rooms = {name: Path(td) / name for name in ('Chamber', 'Lattice', 'Memory')}
            for path in rooms.values():
                path.mkdir()
            with mock.patch.object(cage.CageResources, 'acquire', return_value=resources), \
                 mock.patch.object(cage, 'resolve_rooms', return_value=rooms), \
                 mock.patch.object(cage, '_disk_floor', return_value=None), \
                 mock.patch.object(cage, '_monitor', return_value=0) as monitor, \
                 mock.patch.object(cage.time, 'sleep', lambda s: None), \
                 mock.patch.object(resources, 'close'), \
                 mock.patch.object(cage.subprocess, 'Popen') as launch:
                result = cage.run('synthetic-home', ['true'], extra_env={'LETTA_API_KEY': 'synthetic'})
            return result, launch, monitor

    def _group(self, td, **override):
        group = Path(td)
        for name, value in {**self.LIMITS, **override}.items():
            (group / name).write_text(value + '\n')
        return group

    def test_a_group_whose_limit_files_are_not_the_numbers_asked_for_ends_the_run(self):
        for wrong in self.LIMITS:
            with tempfile.TemporaryDirectory() as td:
                group = self._group(td, **{wrong: 'max'})
                result, launch, monitor = self._run_with(cage.CageResources(path=group))
                self.assertEqual(result.returncode, cage.BUDGET_EXIT_CODES['limits_unconfirmed'], wrong)
                self.assertEqual(launch.call_count, 1, 'only the cage was started; no host bridge')
                monitor.assert_not_called()
                self.assertEqual((group / 'cgroup.kill').read_text(), '1', 'the cage was ended')

    def test_a_group_with_the_right_limit_files_goes_on_to_the_bridge_and_monitor(self):
        with tempfile.TemporaryDirectory() as td:
            result, launch, monitor = self._run_with(cage.CageResources(path=self._group(td)))
            self.assertEqual(result.returncode, 0)
            self.assertEqual(launch.call_count, 2)
            monitor.assert_called_once()

    def test_user_scope_limits_are_re_read_from_the_real_scope_too(self):
        with tempfile.TemporaryDirectory() as td:
            resources = cage.CageResources(unit='synthetic.scope')
            resources.path = self._group(td, **{'pids.max': 'max'})   # what _scope_path() finds
            with mock.patch.object(resources, '_scope_path'), \
                 mock.patch.object(resources, 'kill'):
                result, launch, monitor = self._run_with(resources)
            self.assertEqual(result.returncode, cage.BUDGET_EXIT_CODES['limits_unconfirmed'])
            self.assertEqual(launch.call_count, 1)

    def test_both_backends_apply_the_parent_set_limits_to_the_cage_process(self):
        with tempfile.TemporaryDirectory() as td:
            group = self._group(td)
            scope = cage.CageResources(unit='synthetic.scope')
            scope.path = group
            for resources, joins in ((cage.CageResources(path=group), True), (scope, False)):
                resources.attach = mock.Mock()
                with mock.patch.object(resources, '_scope_path'), \
                     mock.patch.object(resources, 'kill'):
                    result, launch, monitor = self._run_with(resources)
                first = launch.call_args_list[0].kwargs
                self.assertIsNotNone(first.get('preexec_fn'), 'the cage process gets the limits on both backends')
                with mock.patch.object(cage.resource, 'setrlimit') as limit:
                    first['preexec_fn']()
                self.assertEqual(limit.call_count, 5)
                self.assertEqual(resources.attach.called, joins,
                                 'only a delegated group is joined by the process itself')

    # ── round two: disk floor and the write speed throttle ──
    def test_free_space_floor_is_20_gib_and_inode_floor_is_262144(self):
        self.assertEqual(cage.FREE_BYTES, 20 * 1024**3)
        self.assertEqual(cage.FREE_INODES, 262144)
        floor = mock.Mock(f_bavail=(20 * 1024**3 - 1) // 4096, f_frsize=4096, f_favail=10**9)
        with mock.patch.object(cage.os, 'statvfs', return_value=floor):
            self.assertEqual(cage._disk_floor([Path('/synthetic')]), 'disk_space')
            floor.f_bavail = 20 * 1024**3 // 4096
            self.assertIsNone(cage._disk_floor([Path('/synthetic')]))
            floor.f_favail = 262143
            self.assertEqual(cage._disk_floor([Path('/synthetic')]), 'disk_inodes')

    def test_whole_disk_is_found_behind_a_partition(self):
        with tempfile.TemporaryDirectory() as td:
            sysfs = Path(td) / 'dev-block'
            disk = Path(td) / 'devices' / 'nvme0n1'
            part = disk / 'nvme0n1p1'
            part.mkdir(parents=True)
            (disk / 'dev').write_text('259:0\n')
            (part / 'dev').write_text('259:1\n')
            (part / 'partition').write_text('1\n')
            sysfs.mkdir()
            (sysfs / '259:1').symlink_to(part)
            (sysfs / '259:0').symlink_to(disk)
            self.assertEqual(cage._whole_disk_number((259, 1), sysfs), '259:0')
            self.assertEqual(cage._whole_disk_number((259, 0), sysfs), '259:0')
            self.assertIsNone(cage._whole_disk_number((0, 55), sysfs), 'no such device: the throttle is simply off')

    def test_io_devices_are_those_behind_the_rooms_without_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            a, b = Path(td) / 'Chamber', Path(td) / 'missing' / 'Lattice'
            a.mkdir()
            with mock.patch.object(cage, '_whole_disk_number', return_value='259:0') as find:
                self.assertEqual(cage._io_devices([a, b]), ['259:0'])
            self.assertEqual(find.call_count, 2, 'a room not made yet is looked up through its nearest parent')

    def _parent(self, td, controllers='cpu memory pids io'):
        parent = Path(td)
        for name, value in {'cgroup.controllers': controllers,
                'cgroup.subtree_control': 'cpu memory pids', 'cgroup.procs': ''}.items():
            (parent / name).write_text(value)
        return parent

    def test_delegated_group_throttles_writes_to_the_devices_when_it_can(self):
        with tempfile.TemporaryDirectory() as td:
            real, writes = cage.Path.write_text, []

            def record(path, text, *a, **k):
                if path.name == 'io.max':
                    writes.append(text)
                return real(path, text, *a, **k)
            with mock.patch.object(cage, '_delegated_parent', return_value=self._parent(td)), \
                 mock.patch.object(cage.Path, 'write_text', record):
                resources = cage.CageResources.delegated(io_devices=['259:0', '259:16'])
            self.assertTrue(resources.io_throttle)
            self.assertEqual(writes, ['259:0 wbps=67108864', '259:16 wbps=67108864'],
                             'one device per write, as the kernel reads it')
            self.assertEqual((Path(td) / 'cgroup.subtree_control').read_text(), '+io',
                             'the io controller is handed down to the group')

    def test_delegated_group_still_starts_when_the_write_throttle_cannot_be_set(self):
        with tempfile.TemporaryDirectory() as td:
            parent = self._parent(td, controllers='cpu memory pids')       # no io controller
            with mock.patch.object(cage, '_delegated_parent', return_value=parent):
                resources = cage.CageResources.delegated(io_devices=['259:0'])
            self.assertFalse(resources.io_throttle)
            self.assertEqual((resources.path / 'memory.max').read_text(), str(2 * 1024**3))
        with tempfile.TemporaryDirectory() as td:
            parent = self._parent(td)
            real = cage.Path.write_text

            def refuse_io(path, text, *a, **k):
                if path.name == 'io.max':
                    raise OSError('no such device')
                return real(path, text, *a, **k)
            with mock.patch.object(cage, '_delegated_parent', return_value=parent), \
                 mock.patch.object(cage.Path, 'write_text', refuse_io):
                resources = cage.CageResources.delegated(io_devices=['259:0'])
            self.assertFalse(resources.io_throttle)
            self.assertEqual((resources.path / 'pids.max').read_text(), '64')
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(cage, '_delegated_parent', return_value=self._parent(td)):
                resources = cage.CageResources.delegated(io_devices=[])    # device not found
            self.assertFalse(resources.io_throttle)

    def test_user_scope_command_carries_the_write_bandwidth_property_when_throttled(self):
        resources = cage.CageResources(unit='synthetic.scope', io_devices=['259:0'])
        self.assertTrue(resources.io_throttle)
        self.assertIn('--property=IOWriteBandwidthMax=/dev/block/259:0 67108864', resources.argv(['bwrap']))
        plain = cage.CageResources(unit='synthetic.scope')
        self.assertFalse(plain.io_throttle)
        self.assertFalse([a for a in plain.argv(['bwrap']) if 'IOWrite' in a])

    def test_user_scope_drops_the_throttle_when_a_scope_with_it_does_not_check_out(self):
        for second_probe, expect in ((0, ['259:0']), (1, [])):
            answers = [mock.Mock(returncode=0), mock.Mock(returncode=0), mock.Mock(returncode=second_probe)]
            with (mock.patch.object(cage.Path, 'exists', return_value=True),
                  mock.patch.object(cage.shutil, 'which', return_value='/synthetic/systemd-run'),
                  mock.patch.object(cage.subprocess, 'run', side_effect=answers) as launch):
                resources = cage.CageResources.user_scope(io_devices=['259:0'])
            self.assertEqual(resources.io_devices, expect)
            self.assertEqual(resources.io_throttle, bool(expect))
            script = launch.call_args_list[2].args[0][-1]
            for part in ('io.max', 'wbps=67108864', '259:0'):
                self.assertIn(part, script)

    def test_a_run_without_the_write_throttle_says_so_in_one_plain_line(self):
        import contextlib
        import io
        self.assertEqual(cage.THROTTLE_OFF_NOTE,
            'Write speed is not limited for this run on this machine, so a very fast write '
            'can go further past the storage budget before the run is stopped.')
        with tempfile.TemporaryDirectory() as td:
            group = self._group(td)
            for throttled in (False, True):
                resources = cage.CageResources(path=group)
                resources.io_throttle = throttled
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self._run_with(resources)
                self.assertEqual(cage.THROTTLE_OFF_NOTE in err.getvalue(), not throttled)

    # ── the cage's one remaining note on the run log, read back as a record flag ──
    def test_the_monitor_reads_the_write_speed_note_from_the_top_of_the_run_log(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import server
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / 'stderr.log'
            log.write_text(cage.THROTTLE_OFF_NOTE + '\nclient words\n')
            self.assertEqual(server._hands_cage_flags(log), {'write_limit_off': True})
            log.write_text('client words\n' + 'x' * 5000 + cage.THROTTLE_OFF_NOTE + '\n')
            self.assertEqual(server._hands_cage_flags(log), {})
            self.assertEqual(server._hands_cage_flags(Path(td) / 'missing.log'), {})

    def test_the_monitor_puts_the_write_speed_flag_in_the_run_record(self):
        import asyncio
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import server

        class Proc:
            def wait(self):
                return 0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out, err = root / 'stdout.log', root / 'stderr.log'
            out.write_text('')
            err.write_text(cage.THROTTLE_OFF_NOTE + '\n')
            written = {}
            record = {'run_id': 'r', 'being': 'synthetic-home', 'status': 'running'}
            with mock.patch.object(server, '_write_hands_record', lambda b, rid, rec: written.update(rec)), \
                 mock.patch.object(server, '_write_hands_inbox_note', lambda b, rid, rec: None):
                asyncio.run(server._hands_monitor('synthetic-home', 'r', Proc(), out, err, record, None))
            self.assertIs(written.get('write_limit_off'), True)
            self.assertNotIn('shell_disabled', written)


def _load_harness():
    """The startup harness as a module. HEARTH_HARNESS_UNDER_TEST names another
    copy of it (an older one, to show these tests red)."""
    import importlib.util
    path = os.environ.get('HEARTH_HARNESS_UNDER_TEST') or str(
        Path(__file__).resolve().parent / 'probe_hands_startup_harness.py')
    spec = importlib.util.spec_from_file_location('harness_under_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HarnessProtectsItselfTests(unittest.TestCase):
    """H4R3: the startup harness is a tool that runs the real client and the real
    door; it must not trust them to keep it small."""

    def setUp(self):
        self.h = _load_harness()

    def test_a_child_output_file_is_read_up_to_its_cap_and_no_further(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'out.log'
            path.write_bytes(b'x' * 25)
            self.assertEqual(self.h.read_capped(path, 10), ('x' * 10, True))
            self.assertEqual(self.h.read_capped(path, 25), ('x' * 25, False))
            self.assertEqual(self.h.read_capped(path, 30), ('x' * 25, False))

    def test_the_door_log_is_capped_in_lines_and_characters_and_overflow_is_said(self):
        import logging
        with mock.patch.object(self.h, 'LOG_LINES_CAP', 3), mock.patch.object(self.h, 'LOG_LINE_CHARS', 20):
            capture = self.h._LogCapture(('SECRET',))
            for text in ('one', 'two', 'a' * 50 + 'SECRET', 'four', 'five'):
                capture.emit(logging.LogRecord('hearth', logging.INFO, __file__, 1, text, None, None))
        self.assertEqual(len(capture.lines), 3)
        self.assertTrue(all(len(line) <= 20 + 20 for line in capture.lines))
        self.assertLessEqual(max(len(l.split(': ', 1)[1]) for l in capture.lines), 20)
        self.assertTrue(capture.overflow, 'a cut must be reported so the check fails')
        # the secret sat past the cut of its line: still counted
        self.assertEqual(capture.leaks, 1)

    def test_a_request_body_over_the_cap_is_not_kept_and_is_reported(self):
        import asyncio
        seen = {}

        async def app(scope, receive, send):
            total = 0
            while True:
                msg = await receive()
                total += len(msg.get('body', b''))
                if not msg.get('more_body'):
                    break
            seen['total'] = total
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})

        pieces = [{'type': 'http.request', 'body': b'y' * 400, 'more_body': True}] * 4 + [
            {'type': 'http.request', 'body': b'', 'more_body': False}]

        async def receive():
            return pieces.pop(0)

        async def send(_msg):
            return None

        with mock.patch.object(self.h, 'RECORDER_BODY_CAP', 1000):
            recorder = self.h._Recorder(app, lambda p: p)
            asyncio.run(recorder({'type': 'http', 'method': 'POST', 'path': '/v1/x',
                                  'query_string': b''}, receive, send))
        self.assertEqual(seen['total'], 1600, 'the door still gets every byte')
        self.assertTrue(recorder.overflow)
        self.assertEqual(recorder.rows[0]['fields'], ['<too large to read>'])

    def test_a_body_under_the_cap_still_gives_its_field_names(self):
        import asyncio

        async def app(scope, receive, send):
            await receive()
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})

        msgs = [{'type': 'http.request', 'body': b'{"b": 1, "a": 2}', 'more_body': False}]

        async def receive():
            return msgs.pop(0)

        async def send(_msg):
            return None

        recorder = self.h._Recorder(app, lambda p: p)
        asyncio.run(recorder({'type': 'http', 'method': 'POST', 'path': '/v1/x',
                              'query_string': b''}, receive, send))
        self.assertEqual(recorder.rows[0]['fields'], ['a', 'b'])
        self.assertEqual(recorder.overflow, [])

    def test_rescope_does_nothing_twice(self):
        run, execvpe, say = mock.Mock(), mock.Mock(), mock.Mock()
        self.assertTrue(self.h.rescope(['h.py'], {self.h.SCOPE_MARK: '1'},
                                       run=run, execvpe=execvpe, say=say))
        run.assert_not_called(); execvpe.assert_not_called(); say.assert_not_called()

    def test_rescope_with_no_usable_scope_says_so_in_one_line_and_goes_on(self):
        for trial in (mock.Mock(returncode=1), FileNotFoundError('systemd-run')):
            run, execvpe, say = mock.Mock(), mock.Mock(), mock.Mock()
            if isinstance(trial, Exception):
                run.side_effect = trial
            else:
                run.return_value = trial
            with mock.patch.object(self.h.shutil, 'which', return_value='/usr/bin/systemd-run'):
                self.assertFalse(self.h.rescope(['h.py'], {}, run=run, execvpe=execvpe, say=say))
            execvpe.assert_not_called()
            say.assert_called_once()
            line = say.call_args.args[0]
            self.assertNotIn('\n', line)
            self.assertIn('NOT applied', line)

    def test_rescope_re_runs_the_harness_once_inside_a_limited_scope(self):
        run, execvpe, say = mock.Mock(return_value=mock.Mock(returncode=0)), mock.Mock(), mock.Mock()
        with mock.patch.object(self.h.shutil, 'which', return_value='/usr/bin/systemd-run'):
            self.h.rescope(['/x/harness.py', '--require'], {'PATH': '/usr/bin'},
                           run=run, execvpe=execvpe, say=say)
        execvpe.assert_called_once()
        name, argv, env = execvpe.call_args.args
        self.assertEqual(name, 'systemd-run')
        for part in ('--user', '--scope', 'MemoryMax=%d' % (8 * 1024 ** 3),
                     'MemorySwapMax=0', 'TasksMax=512', '/x/harness.py', '--require'):
            self.assertIn(part, argv)
        self.assertEqual(env[self.h.SCOPE_MARK], '1', 'the second start must not scope again')
        say.assert_not_called()

    # ── H4R4 (Codex confirm 4, M2): the collectors the first round left open ──
    def _drive(self, recorder, count, body=b'{"a": 1}', method='POST'):
        import asyncio

        async def run():
            for i in range(count):
                msgs = [{'type': 'http.request', 'body': body, 'more_body': False}]

                async def receive():
                    return msgs.pop(0)

                async def send(_msg):
                    return None
                await recorder({'type': 'http', 'method': method, 'path': f'/v1/x/{i}',
                                'query_string': b''}, receive, send)
        asyncio.run(run())

    def _answering_app(self):
        async def app(scope, receive, send):
            await receive()
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b''})
        return app

    def test_the_recorder_keeps_at_most_its_cap_of_rows_and_says_so_once(self):
        with mock.patch.object(self.h, 'RECORDER_ROWS_CAP', 5):
            recorder = self.h._Recorder(self._answering_app(), lambda p: p)
            self._drive(recorder, 40)
        self.assertEqual(len(recorder.rows), 5)
        self.assertEqual(len(recorder.overflow), 1, 'one note, not one per request')
        self.assertIn('requests', recorder.overflow[0])

    def test_oversized_bodies_do_not_add_a_note_each(self):
        with mock.patch.object(self.h, 'RECORDER_BODY_CAP', 10):
            recorder = self.h._Recorder(self._answering_app(), lambda p: p)
            self._drive(recorder, 60, body=b'y' * 50)
        self.assertTrue(recorder.overflow)
        self.assertLessEqual(len(recorder.overflow), self.h.OVERFLOW_NOTES_CAP)

    def test_the_field_names_of_one_body_are_capped_in_number_and_length(self):
        body = json.dumps({('k' * 500) + str(i): 1 for i in range(400)}).encode()
        recorder = self.h._Recorder(self._answering_app(), lambda p: p)
        self._drive(recorder, 1, body=body)
        fields = recorder.rows[0]['fields']
        self.assertLessEqual(len(fields), self.h.RECORDER_FIELDS_CAP + 1)
        self.assertTrue(all(len(name) <= self.h.FIELD_NAME_CHARS + 20 for name in fields))
        self.assertTrue(recorder.overflow, 'a cut list of names fails the check, it is not silent')

    def test_each_request_row_carries_when_it_began_and_when_it_ended(self):
        recorder = self.h._Recorder(self._answering_app(), lambda p: p)
        self._drive(recorder, 2)
        for row in recorder.rows:
            self.assertLessEqual(row['t0'], row['t1'])
        self.assertLessEqual(recorder.rows[0]['t1'], recorder.rows[1]['t0'])

    def test_sampled_command_lines_are_capped_in_number_and_length_and_a_secret_is_still_found(self):
        with mock.patch.object(self.h, 'CMDLINES_CAP', 4), mock.patch.object(self.h, 'CMDLINE_CHARS', 30):
            sample = self.h._CmdlineSample(('SECRET',))
            sample.add({f'prog {i}' for i in range(20)})
            sample.add({'x' * 100 + ' SECRET'})
        self.assertLessEqual(len(sample.lines), 4)
        self.assertTrue(all(len(line) <= 30 for line in sample.lines))
        self.assertEqual(len(sample.leaked), 1, 'the secret sat past the cut: still counted')
        self.assertTrue(sample.overflow)
        self.assertLessEqual(len(sample.overflow), self.h.OVERFLOW_NOTES_CAP)

    def test_a_listing_stops_at_its_cap_and_says_so(self):
        with tempfile.TemporaryDirectory() as td:
            for i in range(9):
                (Path(td) / f'f{i}').write_text('x')
            notes = []
            with mock.patch.object(self.h, 'LISTING_CAP', 3):
                got = self.h._listing(Path(td), notes)
                small = self.h._listing(Path(td) / 'nothing-here', notes)
            self.assertEqual(len(got), 3)
            self.assertEqual(small, [])
            self.assertEqual(len(notes), 1)
            notes2 = []
            self.assertEqual(len(self.h._listing(Path(td), notes2)), 9)
            self.assertEqual(notes2, [])

    def test_the_sandbox_result_and_the_outer_capture_are_read_with_a_cap(self):
        with tempfile.TemporaryDirectory() as td:
            result = Path(td) / 'result.json'
            result.write_text(json.dumps({'ok': True}))
            self.assertEqual(self.h._read_result(result), ({'ok': True}, None))
            with mock.patch.object(self.h, 'RESULT_CAP', 5):
                value, why = self.h._read_result(result)
            self.assertIsNone(value)
            self.assertIn('too large', why)
            err = Path(td) / 'err.log'
            err.write_bytes(b'e' * 50)
            with mock.patch.object(self.h, 'SANDBOX_OUTPUT_CAP', 10):
                text = self.h._read_tail(err)
            self.assertLessEqual(len(text), 10)

    def test_the_turn_count_is_a_count_not_a_list(self):
        turns = self.h._TurnCount()
        for _ in range(100000):
            turns.append('token')
        self.assertEqual(len(turns), 100000)
        self.assertNotIsInstance(turns, list, 'nothing is kept per turn')

    def test_the_mock_letta_reads_a_body_up_to_its_cap_and_keeps_every_history_bounded(self):
        import asyncio
        import letta_code_mock_letta as mock_mod

        async def post(m, path, pieces):
            queue = list(pieces)

            async def receive():
                piece = queue.pop(0)
                return {'type': 'http.request', 'body': piece, 'more_body': bool(queue)}
            sent = []

            async def send(msg):
                sent.append(msg)
            await m({'type': 'http', 'method': 'POST', 'path': path,
                     'query_string': b'', 'headers': []}, receive, send)
            return sent
        seen = []
        m = mock_mod.MockLetta(agent_id='agent-synthetic')
        real_answer = m._answer
        m._answer = lambda method, path, query, body, host: (seen.append(len(body)) or real_answer(method, path, query, body, host))
        with mock.patch.object(mock_mod, 'BODY_CAP', 100):
            asyncio.run(post(m, '/v1/tools/add-base-tools', [b'z' * 60] * 5))
        self.assertLessEqual(seen[0], 100, 'the mock does not keep what is past its cap')
        self.assertTrue(m.overflow)
        with mock.patch.object(mock_mod, 'HISTORY_CAP', 7):
            m2 = mock_mod.MockLetta(agent_id='agent-synthetic')
            for _ in range(50):
                asyncio.run(post(m2, '/v1/conversations/', [b'{}']))
            self.assertLessEqual(len(m2.requests), 7)
            self.assertLessEqual(len(m2.conversation_fields), 7)
            self.assertLessEqual(len(m2.conversations), 7)
            self.assertTrue(m2.overflow)
            self.assertLessEqual(len(m2.overflow), 5)

    def test_the_client_cannot_write_a_file_past_the_childs_limit(self):
        import subprocess
        self.assertLessEqual(self.h.CHILD_FILE_LIMIT, 2 * 1024 ** 3)
        seen = subprocess.run(
            [sys.executable, '-c', 'import resource; print(resource.getrlimit(resource.RLIMIT_FSIZE)[0])'],
            preexec_fn=self.h._limit_child_files, capture_output=True, text=True, timeout=30)
        self.assertEqual(int(seen.stdout), self.h.CHILD_FILE_LIMIT)


if __name__ == '__main__':
    sys.exit(osk.unittest_main())
