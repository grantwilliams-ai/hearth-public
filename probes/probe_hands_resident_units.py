#!/usr/bin/env python3
"""Hermetic Hands resident regressions: synthetic rooms, no network or live API."""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
import hands_cage
import server
import being_config
import register_hands_tool
import turn_registry
import letta_proxy
import httpx
from fastapi import FastAPI
sys.path.insert(0, str(REPO / "probes"))
import probe_hands_no_turn_units as door_fixture
import probe_hands_startup_harness as startup_harness


class CageInstallTests(unittest.TestCase):
    def test_startup_harness_also_hides_install_leftovers(self):
        with tempfile.TemporaryDirectory() as td:
            install = Path(td) / "install"
            with mock.patch.object(startup_harness, "EVAL", install):
                argv = startup_harness._sandbox_argv(Path(td), "scenario.json")
            sources = {argv[i + 1] for i, arg in enumerate(argv) if arg in ("--bind", "--ro-bind")}
            exposed = {p for p in sources if Path(p) == install or install in Path(p).parents}
            self.assertEqual(exposed, {str(install / n) for n in hands_cage.INSTALL_READ_SUBPATHS},
                             "the startup harness must not expose install leftovers either")

    def test_install_binds_only_explicit_runtime_subpaths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            install = root / "install"
            for name in ("node_modules", "node-v24.16.0-linux-x64", "unexpected-new-entry"):
                (install / name).mkdir(parents=True)
            with mock.patch.object(hands_cage, "EVAL", install):
                argv = hands_cage._build_bwrap_argv(
                    7, root / "Chamber", root / "Lattice", root / "Memory",
                    root / "home", root / "bridge", "exec \"$@\"", ["true"])
            binds = [(argv[i + 1], argv[i + 2]) for i, arg in enumerate(argv)
                     if arg in ("--bind", "--ro-bind")]
            exposed = [(s, d) for s, d in binds
                       if Path(s) == install or install in Path(s).parents]
            allowed = {str(install / n) for n in
                       ("node_modules", "node-v24.16.0-linux-x64")}
            self.assertEqual({s for s, _ in exposed}, allowed,
                             "the install root must not be bound; only allow-listed subpaths")
            self.assertTrue(all(s == d for s, d in exposed))
            self.assertNotIn(str(install / "unexpected-new-entry"), argv)

    def test_cage_boot_sets_inherited_hard_file_limit(self):
        root = Path('/synthetic')
        argv = hands_cage._build_bwrap_argv(
            7, root / 'Chamber', root / 'Lattice', root / 'Memory',
            root / 'home', root / 'bridge', 'exec "$@"', ['true'])
        boot = argv[argv.index('bash') + 2]
        self.assertIn('ulimit -f 262144 || exit 1;', boot,
                      "cage boot must cap each file at 256 MiB before any child starts")
        prefix = hands_cage._resource_boot() + 'exec "$@"'
        result = subprocess.run(["bash", "-c", prefix, "limit-check", sys.executable, "-c",
            "import resource; print(resource.getrlimit(resource.RLIMIT_FSIZE))"],
            capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "(268435456, 268435456)")

    def test_private_run_logs_even_with_open_umask(self):
        self.assertTrue(callable(getattr(server, "_open_hands_run_log", None)),
                        "run logs must be opened with mode 0600")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "stdout.log"
            old = os.umask(0)
            try:
                with server._open_hands_run_log(path) as fh:
                    fh.write("synthetic text")
            finally:
                os.umask(old)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_steward_card_explains_enable_and_stop(self):
        text = (REPO / "being-manager.html").read_text()
        self.assertTrue("Enabling Hands allows commands in the Chamber for up to about five minutes; it can read Memory and cannot reach the network." in text)
        self.assertTrue("A turn already sent may still be finishing." in text)

    def test_stop_keeps_native_confirmation(self):
        text = (REPO / "being-manager.html").read_text()
        stop = text.split("stopBtn.onclick =", 1)[1].split("actions.appendChild(stopBtn)", 1)[0]
        self.assertTrue("window.confirm(" in stop, "operational Stop uses the native confirmation tier")

    def test_restart_card_gives_plain_outcome(self):
        text = (REPO / "being-manager.html").read_text()
        self.assertTrue("Hands ended without a completion record. The home found this after starting again. A turn already sent may still be finishing." in text,
                        "the interrupted card must explain the outcome in words")


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Exercise the watcher I/O directly; thread scheduling is not under test.
        async def inline(func, *args, **kwargs):
            return func(*args, **kwargs)
        threads = mock.patch.object(asyncio, "to_thread", inline)
        threads.start()
        self.addCleanup(threads.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.being = "queue-test-01"
        self.queue = self.root / self.being / "Hands" / ".queue"
        self.queue.mkdir(parents=True)
        patcher = mock.patch.object(being_config, "BEINGS_ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.request = self.queue / "20261010T000000Z-1234abcd.request.json"
        self.request.write_text(json.dumps({"requested_at": "synthetic time",
                                           "direction": "PRIVATE-DIRECTION", "label": "test"}))

    def note(self):
        p = self.root / self.being / "Memory/inbox/hands_20261010T000000Z-1234abcd.md"
        return p.read_text() if p.exists() else ""

    async def test_each_permanent_rejection_leaves_own_plain_note(self):
        cases = {"disabled": "Hands is switched off",
                 "ineligible": "not available for your home",
                 "preflight_failed": "startup checks did not pass",
                 "run_dir_failed": "could not prepare its files",
                 "run_logs_failed": "could not prepare its files",
                 "launch_failed": "could not start",
                 "unknown": "could not find your home",
                 "no_agent_id": "could not find your connection",
                 "direction_too_long": "request was too long",
                 "label_too_long": "request was too long"}
        for error, sentence in cases.items():
            with self.subTest(error=error):
                if not self.request.exists():
                    self.request.write_text('{"direction":"PRIVATE-DIRECTION"}')
                with mock.patch.object(server.oc, "lease_busy", return_value=False), \
                     mock.patch.object(server, "_launch_hands", new=mock.AsyncMock(
                         return_value={"ok": False, "error": error})):
                    await server._hands_watch_being(self.being, self.queue)
                self.assertIn(sentence, self.note(), "permanent drop must tell the being why")
                self.assertNotIn("PRIVATE-DIRECTION", self.note())
                self.assertFalse(self.request.exists())

    async def test_request_expiry_writes_note(self):
        old = time.time() - server.HANDS_REQUEST_TTL - 10
        os.utime(self.request, (old, old))
        with mock.patch.object(server.oc, "lease_busy", return_value=False), \
             mock.patch.object(server, "_launch_hands", new=mock.AsyncMock()) as launch:
            await server._hands_watch_being(self.being, self.queue)
        self.assertIn("request expired before a session could start", self.note())
        launch.assert_not_awaited()

    async def test_expired_request_is_not_launched_if_note_delivery_fails(self):
        old = time.time() - server.HANDS_REQUEST_TTL - 10
        os.utime(self.request, (old, old))
        with mock.patch.object(server.oc, "lease_busy", return_value=False), \
             mock.patch.object(server, "_write_hands_inbox_note", return_value=None), \
             mock.patch.object(server, "_launch_hands", new=mock.AsyncMock(return_value={"ok": True})) as launch:
            await server._hands_watch_being(self.being, self.queue)
        launch.assert_not_awaited()
        self.assertFalse(self.request.exists(), "an expired request is no longer launchable")
        self.assertTrue(self.request.with_name(self.request.name.replace(".request.json", ".expired.json")).exists(),
                        "its end stays on record so the note is retried")

    async def test_expired_request_is_not_launched_if_removal_fails(self):
        old = time.time() - server.HANDS_REQUEST_TTL - 10
        os.utime(self.request, (old, old))
        original_unlink = Path.unlink
        def unlink(path, *args, **kwargs):
            if path == self.request:
                raise PermissionError("synthetic refusal")
            return original_unlink(path, *args, **kwargs)
        with mock.patch.object(server.oc, "lease_busy", return_value=False), \
             mock.patch.object(Path, "unlink", unlink), \
             mock.patch.object(server, "_launch_hands", new=mock.AsyncMock(return_value={"ok": True})) as launch:
            await server._hands_watch_being(self.being, self.queue)
        launch.assert_not_awaited()
        self.assertIn("request expired before a session could start", self.note())

    def age_request(self):
        old = time.time() - server.HANDS_REQUEST_TTL - 10
        os.utime(self.request, (old, old))

    def queue_names(self):
        return sorted(p.name for p in self.queue.iterdir())

    async def tick(self, busy=False, **launch):
        with mock.patch.object(server.oc, "lease_busy", return_value=busy), \
             mock.patch.object(server, "_launch_hands", new=mock.AsyncMock(
                 return_value=launch or {"ok": True})) as mocked:
            await server._hands_watch_being(self.being, self.queue)
        return mocked

    async def test_expired_request_never_runs_again_after_unlink_failure(self):
        # H2 fix round, finding 1: each tick below is a fresh call and all state
        # is on disk, so the sequence is the same across a Hearth restart.
        self.age_request()
        original_unlink = Path.unlink
        def unlink(path, *args, **kwargs):
            if path.name.startswith("20261010T000000Z-1234abcd"):
                raise PermissionError("synthetic refusal")
            return original_unlink(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", unlink):
            first = await self.tick()
        self.assertIn("No session is coming from this request", self.note())
        first.assert_not_awaited()
        await self.tick(busy=True)
        later = await self.tick()
        later.assert_not_awaited()
        self.assertEqual([n for n in self.queue_names() if n.endswith(".request.json")], [],
                         "an expired request must never be launchable again")
        await self.tick()
        self.assertEqual(self.queue_names(), [], "the finished request is cleared once removal works")

    async def test_expired_request_is_never_runnable_when_note_fails_then_recovers(self):
        self.age_request()
        with mock.patch.object(server, "_write_hands_inbox_note", return_value=None):
            first = await self.tick()
        first.assert_not_awaited()
        await self.tick(busy=True)
        with mock.patch.object(server, "_write_hands_inbox_note", return_value=None):
            second = await self.tick()
        second.assert_not_awaited()
        third = await self.tick()
        third.assert_not_awaited()
        self.assertIn("No session is coming from this request", self.note(),
                      "the note is delivered once delivery works again")
        self.assertEqual(self.queue_names(), [])

    async def test_no_final_refusal_if_expiry_cannot_be_recorded(self):
        self.age_request()
        original_rename = Path.rename
        def rename(path, target):
            if path == self.request:
                raise PermissionError("synthetic refusal")
            return original_rename(path, target)
        with mock.patch.object(Path, "rename", rename):
            first = await self.tick()
        first.assert_not_awaited()
        self.assertEqual(self.note(), "", "no final refusal may be published without a terminal record")
        self.assertTrue(self.request.exists())

    async def test_aged_request_with_malformed_label_is_consumed_with_fixed_note(self):
        self.request.write_text('{"direction":"","label":{"bad":"shape"}}')
        self.age_request()
        for _ in range(2):
            launch = await self.tick()
            launch.assert_not_awaited()
        self.assertEqual(self.queue_names(), [], "a malformed aged request must not stay queued")
        self.assertIn("No session is coming from this request", self.note())
        self.assertNotIn("bad", self.note())

    async def test_aged_request_with_oversized_label_gets_bounded_note(self):
        self.request.write_text(json.dumps({"requested_at": "x" * 5000,
            "label": "LABEL" * 1000 + "\n- Ended: forged", "direction": ""}))
        self.age_request()
        await self.tick()
        self.assertEqual(self.queue_names(), [])
        text = self.note()
        self.assertLess(len(text), 1200)
        label_line = [l for l in text.splitlines() if l.startswith("- Label:")][0]
        self.assertLessEqual(len(label_line), len("- Label: ") + server.HANDS_LABEL_MAX)
        self.assertEqual(len([l for l in text.splitlines() if l.startswith("- Ended:")]), 1)

    async def test_oversized_request_file_is_not_parsed(self):
        self.request.write_text('{"label":"' + "a" * (server.HANDS_REQUEST_READ_MAX + 10) + '"}')
        with mock.patch.object(server.json, "loads", side_effect=AssertionError("parsed")):
            launch = await self.tick()
        launch.assert_not_awaited()
        self.assertIn("request could not be read", self.note())

    async def test_busy_lease_preserves_old_request_and_its_wait(self):
        old = time.time() - server.HANDS_REQUEST_TTL - 10
        os.utime(self.request, (old, old))
        with mock.patch.object(server.oc, "lease_busy", return_value=True):
            await server._hands_watch_being(self.being, self.queue)
        self.assertTrue(self.request.exists(), "a busy lease must not age out a request")
        with mock.patch.object(server.oc, "lease_busy", return_value=False), \
             mock.patch.object(server, "_launch_hands", new=mock.AsyncMock(
                 return_value={"ok": True})) as launch:
            await server._hands_watch_being(self.being, self.queue)
        launch.assert_awaited_once()

    async def test_corrupt_request_gets_note(self):
        self.request.write_text("{")
        with mock.patch.object(server.oc, "lease_busy", return_value=False):
            await server._hands_watch_being(self.being, self.queue)
        self.assertIn("request could not be read", self.note())

    async def test_failed_note_write_retains_request_for_retry(self):
        with mock.patch.object(server.oc, "lease_busy", return_value=False), \
             mock.patch.object(server, "_write_hands_inbox_note", return_value=None), \
             mock.patch.object(server, "_launch_hands", new=mock.AsyncMock(
                 return_value={"ok": False, "error": "disabled"})):
            await server._hands_watch_being(self.being, self.queue)
        self.assertTrue(self.request.exists(), "do not silently drop a request when its note fails")

    async def test_tool_off_sentence_and_failure_are_honest(self):
        source = inspect.getsource(register_hands_tool.request_hands)
        source = source.replace("/mnt/vault/beings", str(self.root)).replace("__BEING__", self.being)
        scope = {}
        exec(source, scope)
        (self.root / (self.being + ".yaml")).write_text("hands:\n  enabled: false\n")
        result = scope["request_hands"]()
        self.assertEqual(result, "Hands has not been switched on yet. Nothing will launch. Say so to the Steward.")

    async def test_tool_failure_has_no_exception_text(self):
        source = inspect.getsource(register_hands_tool.request_hands)
        source = source.replace("/mnt/vault/beings", str(self.root)).replace("__BEING__", self.being)
        scope = {}
        exec(source, scope)
        self.request.unlink()
        (self.root / (self.being + ".yaml")).write_text("hands: {}\n")
        with mock.patch("os.makedirs", side_effect=OSError("PRIVATE-PATH")):
            result = scope["request_hands"]()
        self.assertEqual(result, "Your Hands request could not be queued. No session is coming from this request. You can try again or tell the Steward.")

    async def test_restart_repairs_dead_identity_without_signalling(self):
        self.assertTrue(callable(getattr(server, "_hands_recover_interrupted", None)),
                        "startup must recover active records with a dead run identity")
        run_id = "20261010T000000Z-7654abcd"
        control = self.root / self.being / "Hands/hands_control.json"
        rec = {"run_id": run_id, "being": self.being, "status": "running",
               "pid": 987654, "proc_starttime": 1, "started_at": "synthetic time"}
        control.write_text(json.dumps(rec))
        with mock.patch.object(server, "_hands_proc_is_ours", return_value=False), \
             mock.patch.object(server, "hands_runs_dir", side_effect=lambda n, r=None: self.root / n / "Hands/runs"), \
             mock.patch.object(server, "hands_control_path", side_effect=lambda n, r=None: self.root / n / "Hands/hands_control.json"), \
             mock.patch.object(server.os, "killpg") as signal:
            await server._hands_recover_interrupted(self.root)
            await server._hands_recover_interrupted(self.root)
        self.assertEqual(server.read_hands_control(self.being, self.root)["status"], "interrupted")
        self.assertEqual(json.loads(control.read_text())["status"], "running",
                         "recovery writes only the per-run outcome")
        note = self.root / self.being / f"Memory/inbox/hands_{run_id}.md"
        self.assertIn("ended without a completion record", note.read_text())
        signal.assert_not_called()

    async def test_restart_skips_folders_that_are_not_homes(self):
        # Shared folders and archives under the beings root are not homes: the
        # startup pass must not look at them (it logged an ERROR line for each).
        for name in ("_shared", "_Archive", "shared"):
            (self.root / name).mkdir(exist_ok=True)
        seen = []

        async def fake(_root, being):
            seen.append(being)
        with mock.patch.object(server, "_hands_recover_being", side_effect=fake):
            await server._hands_recover_interrupted(self.root)
        self.assertIn(self.being, seen)
        self.assertFalse({"_shared", "_Archive", "shared"} & set(seen), seen)

    def patch_run_paths(self):
        return (mock.patch.object(server, "hands_runs_dir", side_effect=lambda n, r=None: self.root / n / "Hands/runs"),
                mock.patch.object(server, "hands_control_path", side_effect=lambda n, r=None: self.root / n / "Hands/hands_control.json"))

    async def test_note_retry_cannot_replace_concurrently_published_run_or_hide_stop(self):
        old_id = "20261010T000000Z-7654abcd"
        new_id = "20261010T010000Z-aaaa1111"
        old = {"run_id": old_id, "being": self.being,
               "status": "interrupted", "note_pending": True}
        newer = {"run_id": new_id, "being": self.being, "status": "running",
                 "pid": 987655, "proc_starttime": 2}
        entered, resume = asyncio.Event(), asyncio.Event()

        async def pause_completion_write(func, *args, **kwargs):
            # Pause AFTER the old implementation's pointer comparison, at its
            # write await. Also works with a run-only writer (no pointer read).
            record = args[-1] if args else None
            if (func in (server._write_hands_record, server._atomic_write_json)
                    and isinstance(record, dict)
                    and record.get("run_id") == old_id
                    and record.get("note_pending") is False):
                entered.set()
                await resume.wait()
            return func(*args, **kwargs)

        paths = self.patch_run_paths()
        with paths[0], paths[1]:
            server._write_hands_record(self.being, old_id, old)
            with mock.patch.object(asyncio, "to_thread", pause_completion_write):
                retry = asyncio.create_task(server._hands_deliver_pending_notes(self.root, self.being))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    async with server._get_launch_lock(self.being):
                        server._write_hands_record(self.being, new_id, newer)
                    resume.set()
                    await asyncio.wait_for(retry, 2)
                finally:
                    resume.set()
                    if not retry.done():
                        retry.cancel()
                    await asyncio.gather(retry, return_exceptions=True)
            control = self.root / self.being / "Hands/hands_control.json"
            self.assertEqual(json.loads(control.read_text())["run_id"], new_id,
                             "old note completion must not replace a newer active pointer")
            with mock.patch.object(server, "read_hands_control", side_effect=lambda n: json.loads(control.read_text())), \
                 mock.patch.object(server, "_hands_proc_is_ours", return_value=True), \
                 mock.patch.object(server, "pid_leads_own_group", return_value=True), \
                 mock.patch.object(server.os, "killpg") as signal:
                stopped = await server.hands_stop(self.being)
            self.assertEqual(stopped["run_id"], new_id, "Stop must still target the newer run")
            signal.assert_called_once_with(newer["pid"], server.signal.SIGTERM)

    async def test_failed_restart_note_survives_a_later_run(self):
        run_id = "20261010T000000Z-7654abcd"
        control = self.root / self.being / "Hands/hands_control.json"
        control.write_text(json.dumps({"run_id": run_id, "being": self.being, "status": "running",
                                       "pid": 987654, "proc_starttime": 1, "started_at": "synthetic time"}))
        note = self.root / self.being / f"Memory/inbox/hands_{run_id}.md"
        paths = self.patch_run_paths()
        with paths[0], paths[1], mock.patch.object(server, "_hands_proc_is_ours", return_value=False), \
             mock.patch.object(server.os, "killpg") as signal:
            with mock.patch.object(server, "_write_hands_inbox_note", return_value=None):
                await server._hands_recover_interrupted(self.root)
            self.assertFalse(note.exists())
            # A later run replaces the control pointer.
            server._write_hands_record(self.being, "20261010T010000Z-aaaa1111",
                {"run_id": "20261010T010000Z-aaaa1111", "being": self.being, "status": "exited",
                 "return_code": 0, "started_at": "later", "ended_at": "later"})
            await server._hands_recover_interrupted(self.root)
            await server._hands_deliver_pending_notes(self.root, self.being)
            await server._hands_deliver_pending_notes(self.root, self.being)
        self.assertIn("ended without a completion record", note.read_text())
        self.assertEqual(json.loads(control.read_text())["run_id"], "20261010T010000Z-aaaa1111",
                         "the later run keeps the control pointer")
        old = json.loads((self.root / self.being / f"Hands/runs/{run_id}/status.json").read_text())
        self.assertEqual(old["status"], "interrupted")
        self.assertFalse(old.get("note_pending"))
        self.assertEqual(len(list((self.root / self.being / "Memory/inbox").glob("hands_*.md"))), 1)
        signal.assert_not_called()

    async def test_failed_interrupted_status_survives_later_run(self):
        old_id = "20261010T000000Z-7654abcd"
        later_id = "20261010T010000Z-aaaa1111"
        old = {"run_id": old_id, "being": self.being, "status": "running",
               "pid": 987654, "proc_starttime": 1}
        old_status = self.root / self.being / f"Hands/runs/{old_id}/status.json"
        note = self.root / self.being / f"Memory/inbox/hands_{old_id}.md"
        write = server._atomic_write_json
        failed = []
        def fail_first_status(path, record):
            if path == old_status and not failed:
                failed.append(True)
                raise PermissionError("synthetic write failure")
            return write(path, record)
        paths = self.patch_run_paths()
        with paths[0], paths[1], mock.patch.object(server, "_hands_proc_is_ours", return_value=False), \
             mock.patch.object(server.os, "killpg") as signal:
            server._write_hands_record(self.being, old_id, old)
            with mock.patch.object(server, "_atomic_write_json", side_effect=fail_first_status):
                await server._hands_recover_interrupted(self.root)
            self.assertEqual(failed, [True], "the first interrupted status write really failed")
            self.assertEqual(json.loads(old_status.read_text())["status"], "running")
            self.assertFalse(note.exists(), "no note before a durable interrupted outcome")
            later = {"run_id": later_id, "being": self.being, "status": "exited"}
            server._write_hands_record(self.being, later_id, later)
            await server._hands_recover_interrupted(self.root)
            await server._hands_deliver_pending_notes(self.root, self.being)
            await server._hands_recover_interrupted(self.root)
        self.assertEqual(json.loads(old_status.read_text())["status"], "interrupted",
                         "a failed interrupted write must stay discoverable after pointer replacement")
        self.assertIn("ended without a completion record", note.read_text())
        self.assertEqual(json.loads((self.root / self.being / "Hands/hands_control.json").read_text()), later)
        self.assertEqual(len(list(note.parent.glob("hands_*.md"))), 1)
        signal.assert_not_called()

    async def watcher_once(self):
        # One real periodic watcher tick, including homes with no queue.
        ticks = []
        async def one_tick(_seconds):
            if ticks:
                raise asyncio.CancelledError
            ticks.append(True)
        with mock.patch.object(server, "_hands_note_scan_at", {}), \
             mock.patch.object(asyncio, "sleep", one_tick):
            with self.assertRaises(asyncio.CancelledError):
                await server.hands_request_watcher(self.root)

    async def test_watcher_recovers_failed_status_without_restart_or_queue(self):
        old_id = "20261010T000000Z-7654abcd"
        old = {"run_id": old_id, "being": self.being, "status": "starting",
               "pid": 987654, "proc_starttime": 1}
        note = self.root / self.being / f"Memory/inbox/hands_{old_id}.md"
        paths = self.patch_run_paths()
        self.request.unlink()
        self.queue.rmdir()
        with paths[0], paths[1], mock.patch.object(server, "_hands_proc_is_ours", return_value=False), \
             mock.patch.object(server.os, "killpg") as signal:
            server._write_hands_record(self.being, old_id, old)
            with mock.patch.object(server, "_atomic_write_json", side_effect=PermissionError("synthetic refusal")):
                await server._hands_recover_interrupted(self.root)
            newer = {"run_id": "20261010T010000Z-aaaa1111", "being": self.being, "status": "exited"}
            server._write_hands_record(self.being, newer["run_id"], newer)
            await self.watcher_once()
            await self.watcher_once()
        self.assertTrue(note.exists(), "the periodic watcher must retry failed interrupted writes without a queue")
        self.assertEqual(json.loads((self.root / self.being / "Hands/hands_control.json").read_text()), newer,
                         "background recovery must never rewrite the latest pointer")
        signal.assert_not_called()

    async def test_recovery_checks_and_preserves_live_per_run_identity(self):
        old_id = "20261010T000000Z-7654abcd"
        live = {"run_id": old_id, "being": self.being, "status": "running",
                "pid": 987654, "proc_starttime": 1}
        paths = self.patch_run_paths()
        with paths[0], paths[1]:
            server._write_hands_record(self.being, old_id, live)
            server._write_hands_record(self.being, "20261010T010000Z-aaaa1111",
                                      {"run_id": "20261010T010000Z-aaaa1111", "status": "exited"})
            with mock.patch.object(server, "_hands_proc_is_ours", return_value=True) as identity, \
                 mock.patch.object(server, "_write_hands_inbox_note") as note, \
                 mock.patch.object(server.os, "killpg") as signal:
                await server._hands_recover_interrupted(self.root)
                identity.assert_called_once_with(live["pid"], live["proc_starttime"], self.being)
                note.assert_not_called()
                signal.assert_not_called()
        self.assertEqual(json.loads((self.root / self.being / f"Hands/runs/{old_id}/status.json").read_text()), live)

    async def test_watcher_preserves_dead_run_while_its_monitor_owns_completion(self):
        run_id = "20261010T000000Z-7654abcd"
        active = {"run_id": run_id, "being": self.being, "status": "running",
                  "pid": 987654, "proc_starttime": 1}
        self.assertTrue(hasattr(server, "_hands_monitored_runs"),
                        "recovery must track run-specific monitor ownership")
        self.request.unlink()
        self.queue.rmdir()
        paths = self.patch_run_paths()
        with paths[0], paths[1], mock.patch.object(server, "_hands_monitored_runs", {(self.being, run_id)}), \
             mock.patch.object(server, "_hands_proc_is_ours", return_value=False), \
             mock.patch.object(server, "_write_hands_inbox_note") as note:
            server._write_hands_record(self.being, run_id, active)
            await self.watcher_once()
            self.assertEqual(json.loads((self.root / self.being / f"Hands/runs/{run_id}/status.json").read_text()), active)
            note.assert_not_called()
        # Monitor completion/failure releases ownership; a later tick can recover.
        with paths[0], paths[1], mock.patch.object(server, "_hands_proc_is_ours", return_value=False):
            await self.watcher_once()
        self.assertTrue((self.root / self.being / f"Memory/inbox/hands_{run_id}.md").exists())

    async def test_recovery_preserves_monitor_completion_after_discovery(self):
        run_id = "20261010T000000Z-7654abcd"
        active = {"run_id": run_id, "being": self.being, "status": "running",
                  "pid": 987654, "proc_starttime": 1, "started_at": "synthetic time"}
        status = self.root / self.being / f"Hands/runs/{run_id}/status.json"
        note = self.root / self.being / f"Memory/inbox/hands_{run_id}.md"
        stdout, stderr = self.root / "stdout", self.root / "stderr"
        stdout.write_text("synthetic output")
        stderr.write_text("synthetic error")
        proc = mock.Mock()
        proc.wait.return_value = 0
        monitor_waiting, finish_monitor = asyncio.Event(), asyncio.Event()
        discovery_paused, finish_discovery = asyncio.Event(), asyncio.Event()
        discovered = []

        async def interleaved_io(func, *args, **kwargs):
            if func == proc.wait:
                monitor_waiting.set()
                await finish_monitor.wait()
            elif func == server.read_hands_control:
                discovery_paused.set()
                await finish_discovery.wait()
            result = func(*args, **kwargs)
            if func == server._hands_read_request and args[0] == status:
                discovered.append(result.copy())
            return result

        paths = self.patch_run_paths()
        with paths[0], paths[1], mock.patch.object(asyncio, "to_thread", interleaved_io), \
             mock.patch.object(server, "_hands_monitored_runs", set()), \
             mock.patch.object(server, "_hands_proc_is_ours", return_value=False), \
             mock.patch.object(server.os, "killpg") as signal:
            server._write_hands_record(self.being, run_id, active)
            monitor = asyncio.create_task(server._hands_monitor(
                self.being, run_id, proc, stdout, stderr, active))
            recovery = None
            try:
                await asyncio.wait_for(monitor_waiting.wait(), 2)
                recovery = asyncio.create_task(server._hands_recover_being(self.root, self.being))
                await asyncio.wait_for(discovery_paused.wait(), 2)
                self.assertEqual(discovered, [active], "recovery has read the stale running record")
                finish_monitor.set()
                await asyncio.wait_for(monitor, 2)
                completed = json.loads(status.read_text())
                completion_note = note.read_bytes()
                self.assertEqual(completed["status"], "exited")
                self.assertEqual(completed["return_code"], 0)
                self.assertEqual(completed["stdout_bytes"], stdout.stat().st_size)
                self.assertEqual(completed["stderr_bytes"], stderr.stat().st_size)
                self.assertIn(b"Your Hands session completed.", completion_note)
                self.assertNotIn((self.being, run_id), server._hands_monitored_runs)
                finish_discovery.set()
                await asyncio.wait_for(recovery, 2)
                self.assertEqual(json.loads(status.read_text()), completed,
                                 "recovery must preserve the monitor's persisted terminal record")
                self.assertEqual(note.read_bytes(), completion_note,
                                 "recovery must preserve the monitor's completion note")
                signal.assert_not_called()
            finally:
                finish_monitor.set()
                finish_discovery.set()
                tasks = [task for task in (monitor, recovery) if task is not None]
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_monitor_owns_run_until_its_terminal_record_is_written(self):
        self.assertTrue(hasattr(server, "_hands_monitored_runs"),
                        "the monitor must own recovery exclusion until terminal persistence")
        run_id = "20261010T000000Z-7654abcd"
        entered, resume = asyncio.Event(), asyncio.Event()
        proc = mock.Mock()
        proc.wait.return_value = 0
        async def pause_wait(func, *args, **kwargs):
            if func == proc.wait:
                entered.set()
                await resume.wait()
            return func(*args, **kwargs)
        paths = self.patch_run_paths()
        with paths[0], paths[1], mock.patch.object(asyncio, "to_thread", pause_wait):
            monitor = asyncio.create_task(server._hands_monitor(
                self.being, run_id, proc, self.root / "stdout", self.root / "stderr",
                {"run_id": run_id, "being": self.being, "status": "running"}))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertIn((self.being, run_id), server._hands_monitored_runs)
                resume.set()
                await asyncio.wait_for(monitor, 2)
            finally:
                resume.set()
                if not monitor.done():
                    monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
        self.assertNotIn((self.being, run_id), server._hands_monitored_runs)
        self.assertEqual(json.loads((self.root / self.being / f"Hands/runs/{run_id}/status.json").read_text())["status"], "exited")

    async def test_control_reader_uses_pointed_run_outcome_without_republishing_pointer(self):
        run_id = "20261010T000000Z-7654abcd"
        control = self.root / self.being / "Hands/hands_control.json"
        original = {"run_id": run_id, "being": self.being, "status": "running"}
        control.write_text(json.dumps(original))
        status = control.parent / f"runs/{run_id}/status.json"
        status.parent.mkdir(parents=True)
        recovered = {**original, "status": "interrupted", "note_pending": False}
        status.write_text(json.dumps(recovered))
        self.assertEqual(server.read_hands_control(self.being, self.root), recovered,
                         "the card must read the outcome from the pointed run's own record")
        self.assertEqual(json.loads(control.read_text()), original, "the shared pointer stays untouched")

    async def test_watcher_retries_pending_restart_note(self):
        run_id = "20261010T000000Z-7654abcd"
        control = self.root / self.being / "Hands/hands_control.json"
        control.write_text(json.dumps({"run_id": run_id, "being": self.being, "status": "starting",
                                       "pid": 987654, "proc_starttime": 1}))
        note = self.root / self.being / f"Memory/inbox/hands_{run_id}.md"
        paths = self.patch_run_paths()
        with paths[0], paths[1], mock.patch.object(server, "_hands_proc_is_ours", return_value=False):
            with mock.patch.object(server, "_write_hands_inbox_note", return_value=None):
                await server._hands_recover_interrupted(self.root)
            self.assertFalse(note.exists())
            self.assertNotEqual(server.read_hands_control(self.being, self.root)["status"], "starting",
                                "the interrupted outcome is recorded before any note is tried")
            await server._hands_deliver_pending_notes(self.root, self.being)
        self.assertTrue(note.exists())

    async def test_restart_preserves_verified_live_identity(self):
        self.assertTrue(callable(getattr(server, "_hands_recover_interrupted", None)),
                        "startup must recover active records with a dead run identity")
        control = self.root / self.being / "Hands/hands_control.json"
        control.write_text(json.dumps({"run_id": "20261010T000000Z-7654abcd", "status": "starting",
                                       "being": self.being, "pid": 987654, "proc_starttime": 1}))
        with mock.patch.object(server, "_hands_proc_is_ours", return_value=True), \
             mock.patch.object(server, "_write_hands_record") as write, \
             mock.patch.object(server.os, "killpg") as signal:
            await server._hands_recover_interrupted(self.root)
        write.assert_not_called()
        signal.assert_not_called()

    async def test_operator_start_refuses_cross_process_busy_lease(self):
        cfg = {"agent_id": "synthetic-agent", "status": "active"}
        with mock.patch.object(server, "_hands_resolve_manifest", return_value=(cfg, False)), \
             mock.patch.object(server, "hands_preflight", return_value={}), \
             mock.patch.object(server, "hands_preflight_ok", return_value=True), \
             mock.patch.object(server, "read_hands_control", return_value={}), \
             mock.patch.object(server, "_get_lock", return_value=asyncio.Lock()), \
             mock.patch.object(server.oc, "lease_busy", return_value=True), \
             mock.patch.object(server.subprocess, "Popen", side_effect=OSError("synthetic spawn refusal")), \
             mock.patch.object(server, "_write_hands_record"), \
             mock.patch.object(server, "hands_runs_dir", return_value=self.root / "not-created"):
            result = await server._launch_hands(self.being)
        self.assertEqual(result.get("error"), "agent_busy", "Start must refuse a busy cross-process lease")
        self.assertFalse((self.root / "not-created").exists())

    async def test_proxy_registers_hands_until_lease_release(self):
        name = self.being
        seen = []
        locks = {}
        class Lease:
            class LeaseBusy(Exception):
                pass
            def resolve_being(self, aid):
                return name
            def set_floor(self, name):
                pass
            def lease_busy(self, name):
                return False
            def turn_lease(self, name, holder, **kwargs):
                class CM:
                    def __enter__(self):
                        pass
                    def __exit__(self, *args):
                        seen.append(("release", turn_registry.snapshot()))
                return CM()
        ac, _ = door_fixture._upstream()
        original_send = ac.send
        async def send(client, req, **kw):
            if door_fixture.turn_post(req):
                seen.append(("dispatch", turn_registry.snapshot()))
            return await original_send(client, req, **kw)
        ac.send = send
        app = FastAPI()
        app.include_router(letta_proxy.create_letta_proxy_router(
            lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
            "http://up.invalid", "synthetic-password", lease=Lease(),
            agent_for_token=lambda token: door_fixture.AGENT))
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", ac):
            # Keep the ASGI transport client real while mocking only upstream.
            transport = httpx.ASGITransport(app=app)
            client = self.real_httpx_client(transport=transport, base_url="http://test.invalid")
            async with client:
                response = await client.post("/v1/conversations/conv-noturn-a/messages",
                    content=door_fixture.BODY, headers={"Authorization": "Bearer synthetic-token",
                                                        "Content-Type": "application/json"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen[0][1].get(name, {}).get("holder"), "hands",
                         "the stream owner must register a Hands turn")
        self.assertNotIn(name, seen[-1][1], "registry ends in the lease-release finally")
        self.assertNotIn(name, turn_registry.snapshot())

    real_httpx_client = httpx.AsyncClient


if __name__ == "__main__":
    unittest.main()
