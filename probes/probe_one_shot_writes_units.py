#!/usr/bin/env python3
"""N5: run every unsafe SDK call receiver against a lost-ack transport.

Live probe modules are parsed, never imported or run. Their actual SDK method
receivers are evaluated with synthetic arguments over MockTransport. Production
caller error/rollback paths are exercised separately below. No real sockets.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import copy
import importlib
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parent / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — private defaults and live-house fence first
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "scripts", ROOT / "probes"):
    sys.path.insert(0, str(path))

import httpx  # noqa: E402
from letta_client import APIConnectionError, APIResponseValidationError, APIStatusError, Letta  # noqa: E402
from letta_dispatcher import generation_client, letta_never_reached  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

UNSAFE = {"create", "import_file", "compact", "insert", "reset", "create_async", "add_base_tools", "stream"}
RESOURCES = {"agents", "blocks", "tools", "conversations", "sources", "passages", "providers", "files", "archives"}
LIVE_TEST_SCRIPTS = ("test_teardown_leak.py",)
# The live probes that carry most of the inventory's historical call sites (the
# public copy leaves the live probes out). Only when all of them are withheld is
# the inventory floor below skipped; every call site present is still checked.
INVENTORY_LIVE_PROBES = ("probes/probe_letta_api.py", "probes/probe_af_carry_matrix.py",
                         "probes/probe_capabilities_0167.py")
INVENTORY_FLOOR = 86
# Offline tests that only drive a mock transport or a hand-made fake (no live
# house); listed by file so a NEW unsafe create anywhere else fails
# unscanned_creates.
OFFLINE_FAKE_FILES = {"probes/probe_generation_retry_policy_units.py", "probes/probe_one_shot_writes_units.py"}
results = []

# The contract depends on dispatch, not a decoder exception allowlist.
AFTER_SEND_MODES = ("malformed", "invalid-encoding", "validation", "integer-limit",
                    "nesting-limit", "value-error", "runtime-error", "overflow-error",
                    "assertion-error", "parse-connect-error", "read-error", "read-connect-error")


def failed_answer(mode):
    bodies = {"malformed": b"{", "invalid-encoding": b"\xff",
              "integer-limit": b'{"id":' + b'1' * 4400 + b'}',
              "nesting-limit": b'[' * 20000 + b'0' + b']' * 20000}
    if mode in bodies:
        return httpx.Response(200, headers={"Content-Type": "application/json"}, content=bodies[mode])
    if mode == "validation":
        return httpx.Response(200, headers={"Content-Type": "text/plain"}, content=b"synthetic invalid response")
    errors = {"value-error": ValueError, "runtime-error": RuntimeError,
              "overflow-error": OverflowError, "assertion-error": AssertionError,
              "parse-connect-error": httpx.ConnectError}
    if mode in errors:
        class RejectedAnswer(httpx.Response):
            def json(self, **kwargs):
                raise errors[mode]("synthetic answer failure")
        return RejectedAnswer(200, headers={"Content-Type": "application/json"}, content=b"{}")
    if mode in ("read-error", "read-connect-error"):
        class BrokenBody(httpx.SyncByteStream):
            def __iter__(self):
                yield b'{"id":'
                cls = httpx.ConnectError if mode == "read-connect-error" else ValueError
                raise cls("synthetic body read failure")
        return httpx.Response(200, headers={"Content-Type": "application/json"}, stream=BrokenBody())
    return None


def check(name, condition, detail=""):
    results.append(bool(condition))
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if not condition else ""))


class FastLetta(Letta):
    def _sleep_for_retry(self, **kwargs):
        pass  # exercise the installed SDK retry loop without test delays


class StrictFastLetta(FastLetta):
    def __init__(self, **kwargs):
        kwargs['_strict_response_validation'] = True
        super().__init__(**kwargs)


class LostAck:
    """Accept exactly the first write then lose its response; a resend succeeds.

    mode "drop": the answer is lost (transport error). mode "500": Letta
    answers 500 (the SDK also re-sends those). mode "refuse": Letta answers 400.
    """
    def __init__(self, mode="drop"):
        self.mode = mode
        self.writes = []
        self.reads = 0
        self.read_paths = []

    def __call__(self, request):
        if request.method == "GET":
            self.reads += 1
            self.read_paths.append(request.url.path)
            if self.reads == 1:
                raise httpx.ReadTimeout("synthetic read timeout", request=request)
            return httpx.Response(200, json={})
        self.writes.append((request.method, request.url.path))
        if len(self.writes) == 1:
            answer = failed_answer(self.mode)
            if answer is not None:
                return answer
            if self.mode == "500":
                return httpx.Response(500, json={"detail": "synthetic upstream failure"})
            if self.mode == "refuse":
                return httpx.Response(400, json={"detail": "synthetic refusal"})
            raise httpx.RemoteProtocolError("synthetic lost acknowledgement", request=request)
        return httpx.Response(200, json={})

    def client(self):
        cls = StrictFastLetta if self.mode == "validation" else FastLetta
        return cls(base_url="http://letta.hermetic", api_key="synthetic-key",
                         http_client=httpx.Client(transport=httpx.MockTransport(self)),
                         timeout=httpx.Timeout(37, connect=9),
                         _strict_response_validation=self.mode == "validation")


def sources():
    paths = [ROOT / n for n in ("server.py", "letta_dispatcher.py", "letta_proxy.py")]
    for folder in ("scripts", "transporter", "ops", "probes"):
        paths.extend(sorted((ROOT / folder).rglob("*.py")))
    paths = [p for p in paths if not p.name.startswith("test_")
             and not p.name.endswith("_units.py") and "fixtures" not in p.parts]
    # A live script named test_* still creates on a live disposable: scan it
    # (parsed only, never imported).
    paths.extend(ROOT / "scripts" / n for n in LIVE_TEST_SCRIPTS)
    return paths


def unsafe_calls(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        spelling = ast.unparse(node.func)
        if node.func.attr in UNSAFE and any(f".{r}." in spelling for r in RESOURCES):
            yield node
        elif spelling.endswith(".agents.update") and any(
                k.arg == "enable_sleeptime" and isinstance(k.value, ast.Constant) and k.value.value is True
                for k in node.keywords):
            yield node  # the call that CREATES the sleeptime group and worker


def namespace_for(tree, client):
    env = {"client": client, "c": client, "live": client,
           "generation_client": generation_client}
    # Resolve the actual import binding in the production module. Do not import
    # a live caller (some historical probes do work at module scope).
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in ("one_shot_client", "write_outcome_unknown"):
                    env[alias.asname or alias.name] = getattr(importlib.import_module(node.module), alias.name)
    return env


def synthetic_kwargs(spelling):
    if ".import_file" in spelling:
        return {"file": ("synthetic.json", b"{}", "application/json"), "append_copy_suffix": True}
    if ".agents.messages." in spelling:
        kw = {"agent_id": "synthetic-agent"}
        if spelling.endswith((".create", ".stream")):
            kw.update(messages=[{"role": "user", "content": "A functional test."}])
            if spelling.endswith(".create"):
                kw["streaming"] = True
        return kw
    if ".conversations.messages." in spelling:
        return {"conversation_id": "synthetic-thread", "messages": [{"role": "user", "content": "A functional test."}], "streaming": True}
    if ".conversations.create" in spelling:
        return {"agent_id": "synthetic-agent"}
    if ".passages.create" in spelling:
        return {"agent_id": "synthetic-agent", "text": "A functional test."}
    if ".blocks.create" in spelling:
        return {"label": "synthetic-block", "value": "A functional test."}
    if spelling.endswith(".agents.update"):
        return {"agent_id": "synthetic-agent", "enable_sleeptime": True}
    if ".agents.create" in spelling:
        return {"name": "hearth-probe-one-shot", "model": "ollama/synthetic", "embedding": "ollama/mxbai-embed-large"}
    raise AssertionError(f"uncovered mutation class: {spelling}")


def callsite_wire_tests():
    count = 0
    for path in sources():
        tree = ast.parse(path.read_text())
        for node in sorted(unsafe_calls(tree), key=lambda n: n.lineno):
            count += 1
            for mode, expected in (("drop", APIConnectionError), ("500", APIStatusError)):
                upstream = LostAck(mode)
                client = upstream.client()
                exc = None
                try:
                    receiver = eval(compile(ast.Expression(node.func), str(path), "eval"), namespace_for(tree, client))
                    result = receiver(**synthetic_kwargs(ast.unparse(node.func)))
                    if hasattr(result, "close"):
                        result.close()
                except (APIConnectionError, APIStatusError) as error:
                    exc = error
                finally:
                    client.close()
                uncertain = (exc is not None and not letta_never_reached(exc)) if mode == "drop" else True
                check(f"{path.relative_to(ROOT)}:{node.lineno}: [{mode}] exactly ONE upstream write, then the caller gets the error",
                      len(upstream.writes) == 1 and isinstance(exc, expected) and uncertain,
                      f"upstream writes={len(upstream.writes)}; error={type(exc).__name__}")
    if count < INVENTORY_FLOOR and len(osk.withheld(*INVENTORY_LIVE_PROBES)) == len(INVENTORY_LIVE_PROBES):
        osk.skip(f"the inventory floor ({INVENTORY_FLOOR} call sites) counts the house's live "
                 f"probes, left out of this copy; the {count} call sites present were each checked")
    else:
        check("inventory covers production plus historical live probes", count >= INVENTORY_FLOOR, str(count))
    # The 500 half must discriminate: the SDK's default client re-sends it.
    control = LostAck("500")
    client = control.client()
    try:
        try:
            client.conversations.create(agent_id="synthetic-agent")
        except APIStatusError:
            pass
    finally:
        client.close()
    check("control: an UNWRAPPED client re-sends a 500 (the 500 pin can fail)", len(control.writes) == 2,
          str(len(control.writes)))


_TREE_SKIP = {".venv", "archive", "node_modules", ".git", ".claude"}


def _packet_dir(name: str) -> bool:
    """gitignore `Share/` and `Shared */` — generated packets, any month's name."""
    return name == "Share" or name.startswith("Shared ")


def _under_nested_git(path: Path, root: Path) -> bool:
    """A checkout or worktree nested under root (its own .git file or directory)."""
    current = path.parent
    while current != root and root in current.parents:
        if (current / ".git").exists():
            return True
        current = current.parent
    return False


def stray_unsafe_creates(root: Path, scanned: set | None = None) -> list:
    """Unsafe creates outside the scanned production set. Packet copies and
    nested git worktrees are not production."""
    if scanned is None:
        scanned = set()
    stray = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if (rel.parts[0] in _TREE_SKIP or path in scanned or "fixtures" in path.parts
                or any(_packet_dir(part) for part in rel.parts[:-1])
                or _under_nested_git(path, root)):
            continue
        try:
            tree = ast.parse(path.read_text())
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in unsafe_calls(tree):
            stray.append(f"{rel}:{node.lineno}")
    return stray


def unscanned_creates():
    """No file outside the scanned set may hold an unsafe create."""
    stray = [s for s in stray_unsafe_creates(ROOT, set(sources()))
             if s.rsplit(":", 1)[0] not in OFFLINE_FAKE_FILES]
    check("no unsafe create lives outside the scanned files (tests and units use fakes)", not stray, ", ".join(stray))


def packet_copy_fixture():
    """A generated packet copy must not fail the guard; an ordinary new file must."""
    body = "def unused():\n    client.agents.create(name='synthetic')\n"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        packet = root / "Shared Test"
        packet.mkdir()
        (packet / "copied.py").write_text(body)
        share = root / "Share"
        share.mkdir()
        (share / "copied.py").write_text(body)
        ordinary = root / "scripts"
        ordinary.mkdir()
        (ordinary / "new_unsafe.py").write_text(body)
        worktree = root / "nested-wt"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: /tmp/synthetic-gitdir\n")
        (worktree / "copied.py").write_text(body)
        sharedkit = root / "SharedKit"
        sharedkit.mkdir()
        (sharedkit / "copied.py").write_text(body)
        clone = root / "nested-clone"
        clone.mkdir()
        (clone / ".git").mkdir()
        (clone / ".git" / "HEAD").write_text("ref: refs/heads/synthetic\n")
        (clone / "copied.py").write_text(body)
        stray = stray_unsafe_creates(root)
        packet_hits = [s for s in stray if s.startswith("Shared Test/")]
        share_hits = [s for s in stray if s.startswith("Share/")]
        ordinary_hits = [s for s in stray if s.startswith("scripts/")]
        worktree_hits = [s for s in stray if s.startswith("nested-wt/")]
        sharedkit_hits = [s for s in stray if s.startswith("SharedKit/")]
        clone_hits = [s for s in stray if s.startswith("nested-clone/")]
        check("a Shared Test/ copy holding an unsafe create does not fail the guard",
              not packet_hits, ", ".join(packet_hits))
        check("a Share/ copy holding an unsafe create does not fail the guard",
              not share_hits, ", ".join(share_hits))
        check("the same unsafe create at an ordinary path does fail the guard",
              bool(ordinary_hits), ", ".join(ordinary_hits) or "not reported")
        check("a nested git worktree is not scanned as production",
              not worktree_hits, ", ".join(worktree_hits))
        check("SharedKit/ (no space) is still scanned",
              bool(sharedkit_hits), ", ".join(sharedkit_hits) or "not reported")
        check("a nested clone with a .git directory is not scanned",
              not clone_hits, ", ".join(clone_hits))


def helper_controls():
    # This section follows the callsite tests so the red run demonstrates the
    # defect before the new helper exists.
    try:
        from letta_writes import one_shot_client
    except ImportError:
        check("shared write helper exists", False, "not implemented yet")
        return
    upstream = LostAck()
    client = upstream.client()
    try:
        write = one_shot_client(client)
        check("one-shot copy preserves pool, timeout, URL, auth; original retains two retries",
              write._client._transport is client._client._transport and write.timeout == client.timeout
              and write.base_url == client.base_url and write.api_key == client.api_key
              and write.max_retries == 0 and client.max_retries == 2)
        client.agents.retrieve("synthetic-agent")
        check("ordinary reads still retry", upstream.reads == 2)
        fake = SimpleNamespace(agents=SimpleNamespace())
        check("HTTP-free test doubles are preserved", one_shot_client(fake) is fake)
    finally:
        client.close()


def dispatch_boundary_controls():
    """Same exception class before/after dispatch; no stale state on reuse."""
    from letta_writes import one_shot_client, write_outcome_unknown
    wire = LostAck("integer-limit")
    sdk = wire.client()
    write = one_shot_client(sdk)
    try:
        try:
            write.conversations.create(agent_id="synthetic-agent")
        except Exception as exc:
            check("boundary: accepted response failure is unknown", write_outcome_unknown(exc)
                  and len(wire.writes) == 1, type(exc).__name__)
        # Reuse the copy after that unknown outcome. A build failure sends no
        # replacement and must not inherit dispatch evidence from the first call.
        for error in (ValueError("synthetic build failure"),
                      json.JSONDecodeError("synthetic build failure", "", 0),
                      RuntimeError("synthetic build failure")):
            before = len(wire.writes)
            with mock.patch.object(write, "_build_request", side_effect=error):
                try:
                    write.conversations.create(agent_id="synthetic-agent")
                except Exception as exc:
                    check(f"boundary: pre-send {type(error).__name__} is known; reused copy sends nothing",
                          exc is error and not write_outcome_unknown(exc) and len(wire.writes) == before)
        for cls in (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            before = len(wire.writes)
            with mock.patch.object(sdk._client, "send", side_effect=cls("synthetic before-send failure")):
                try:
                    write.conversations.create(agent_id="synthetic-agent")
                except Exception as exc:
                    check(f"boundary: proven pre-send {cls.__name__} is known and sends nothing",
                          not write_outcome_unknown(exc) and len(wire.writes) == before)
    finally:
        sdk.close()


def import_path_tests():
    """Exercise fresh interpreters with the real entry points' search paths.

    The Transporter can load without the repository root or scripts/ on the
    path. Its live helpers are imported lazily when a box operation needs them.
    """
    guard = f"import sys; sys.path.insert(0, {str(ROOT / 'probes' / 'fixtures')!r}); import hermetic_guard; "
    cases = {
        "Transporter standalone": (
            f"sys.path.insert(0, {str(ROOT / 'transporter')!r}); import transporter_router; "
            "transporter_router._ensure_scripts_path(); from letta_writes import one_shot_client"
        ),
        "server startup": f"sys.path.insert(0, {str(ROOT)!r}); import server",
        "scripts helpers": (
            f"sys.path.insert(0, {str(ROOT / 'scripts')!r}); "
            "import check_af_import, manage_router, provisioner, restore_proof_restore, run_session, sleeptime_manager"
        ),
        "fitness probe loaded by units": (
            f"sys.path.insert(0, {str(ROOT / 'probes')!r}); import probe_model_fitness"
        ),
    }
    for name, code in cases.items():
        proc = subprocess.run([sys.executable, "-I", "-c", guard + code],
                              cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=30)
        check(f"helper imports work through {name}", proc.returncode == 0,
              proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else str(proc.returncode))


def caller_path_tests():
    """Execute each changed production site's original except/finally bodies.

Only the prefix before dispatch is replaced with synthetic locals. This keeps
the actual caller error body (including rollback and lease release) executable
without provisioning homes, opening agent files, or running preflight services.
For callers without a handler, verify the error propagates to the owner.
"""
    sys.path.insert(0, str(ROOT / "transporter"))
    import transporter_router  # noqa: E402 — its helpers are what the copied handlers call
    for path in sources():
        if path.parts[-2] == "probes" or path.name == "letta_dispatcher.py":
            continue
        tree = ast.parse(path.read_text())
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        modes = ("drop", *AFTER_SEND_MODES, "refuse") if path.name == "manage_router.py" else ("drop",)
        for call, mode in [(c, m) for c in unsafe_calls(tree) for m in modes]:
            if "generation_client(" in ast.unparse(call.func):
                continue  # existing turn receipts have their own lost-ack tests
            upstream = LostAck(mode)
            client = upstream.client()
            af_file = Path(tempfile.mkdtemp()) / "synthetic.af"
            af_file.write_text(json.dumps({"agents": [{"name": "hearth-probe-one-shot-src"}]}))
            result = SimpleNamespace(status="not-run", rollback_performed=False)
            lease = mock.MagicMock()
            rollback = mock.Mock()
            marker = mock.Mock()
            die = mock.Mock(side_effect=SystemExit(1))
            env = namespace_for(tree, client)
            env.update({
                "dispatch_kwargs": synthetic_kwargs(ast.unparse(call.func)),
                "result": result, "_rollback": rollback, "die": die,
                "_failure_text": mock.Mock(return_value="synthetic failure"),
                "_finalize_scaffold_report": mock.Mock(), "logger": mock.Mock(),
                "name": "hearth-probe-one-shot", "being": "hearth-probe-one-shot",
                "step": "synthetic stage", "model": "ollama/synthetic", "label": "synthetic-block",
                "agent_id": "synthetic-agent", "aid": None, "block_ids": [], "tool_ids": [],
                "created_paths": [], "equip_tool_ids": [], "created_manifest": False,
                "created_home": False, "rolled_back": False, "lease_file_existed": True,
                "_lease_cm": lease, "lease_cm": lease, "step_guard": lease, "_life_lock": lease,
                "being_config": SimpleNamespace(BEINGS_ROOT=Path(tempfile.gettempdir()),
                                                mark_conversation_create_unsure=marker),
                "oc": SimpleNamespace(LeaseBusy=type("SyntheticBusy", (Exception,), {})),
                "HTTPException": HTTPException, "JSONResponse": JSONResponse,
                "APIConnectionError": APIConnectionError, "af": af_file, "af_path": af_file,
                "compact_stage": "before",   # only production's own assignment may move it
            })
            if path.name == "server.py":   # the Steward-facing sentence the handler raises
                env.update({n.targets[0].id: ast.literal_eval(n.value) for n in tree.body
                            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)
                            and n.targets[0].id.startswith("_THREAD_CREATE_")})
            if path.name == "transporter_router.py":
                env.update({n: getattr(transporter_router, n, None) for n in
                            ("_import_outcome_unknown", "_sweep_import_orphan")})
            if path.name == "check_af_import.py":
                # After a lost import answer the production handler looks for
                # the copy by name (a read) before it stops — its own helpers.
                import check_af_import as _cai
                env.update({"remove_unidentified_copy": _cai.remove_unidentified_copy,
                            "copy_left_text": _cai.copy_left_text,
                            "copy_name": _cai.af_copy_name(af_file),
                            "ids_before": set()})
            reread = mock.Mock(return_value=None)
            if path.name in ("manage_router.py", "run_session.py"):
                # Stream J (Sol HIGH 1): Add block's and the first anchor's
                # create handlers clear the Sleeptime pause their guard wrote;
                # no worker here (spec None).
                import sleeptime_manager as _sm
                env.update({"sleep_spec": None, "sleeptime_manager": _sm})
            if path.name == "sleeptime_manager.py":
                # Stream J (R04): after a lost create answer the production
                # handler re-reads Letta (never a second create) and, seeing no
                # worker, holds the setup unknown with the lost error as cause.
                import sleeptime_manager as _sm
                env.update({"hold": None, "main_id": "synthetic-agent",
                            "profile": "inbox_only", "sent": {"worker": True},
                            "_group_after_lost_answer": reread,
                            "SleeptimeSetupPending": _sm.SleeptimeSetupPending})
            statement = ast.Expr(ast.Call(copy.deepcopy(call.func), [],
                                         [ast.keyword(None, ast.Name("dispatch_kwargs", ast.Load()))]))
            body = [statement]
            if path.name == "manage_router.py" and call.func.attr == "compact":
                # Run the production line that records "the compact request has
                # gone out": the statement right before the call, not a stand-in.
                # If it is deleted or moved, the stage stays "before" and the
                # lost answer is reported as "you may re-run": a red check.
                holder = call
                while not isinstance(holder, ast.stmt):
                    holder = parents[holder]
                siblings = next(getattr(parents[holder], field) for field in ("body", "orelse", "finalbody")
                                if holder in getattr(parents[holder], field, []))
                at = siblings.index(holder)
                if at and ast.unparse(siblings[at - 1]) == "compact_stage = 'sent'":
                    body.insert(0, copy.deepcopy(siblings[at - 1]))
            parent = call
            child = call
            outermost = None
            handler_name = None   # the function the dispatch sits in
            # Preserve EVERY enclosing try (innermost first) whose body holds
            # the dispatch, with only the dispatch prefix replaced. Their
            # except/finally blocks are copied verbatim, so the production
            # handler (the sweep after a lost import answer, the rollback, the
            # lease release) is what runs.
            while parent in parents:
                child, parent = parent, parents[parent]
                if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    handler_name = parent.name
                    break
                if isinstance(parent, ast.Try) and child in parent.body:
                    wrapped = copy.deepcopy(parent)
                    wrapped.body = body
                    wrapped.orelse = []
                    body = [wrapped]
                    outermost = parent
            body.insert(0, ast.Assign([ast.Name("rolled_back", ast.Store())], ast.Constant(False)))
            function = ast.FunctionDef("exercise", ast.arguments([], [], None, [], [], None, []), body, [], None)
            module = ast.fix_missing_locations(ast.Module([function], []))
            outcome = None
            try:
                exec(compile(module, str(path), "exec"), env)
                outcome = env["exercise"]()
            except (Exception, SystemExit) as error:   # a broken handler is a red check, not a crash
                outcome = error
            finally:
                client.close()
            detail = ""
            if path.name == "provisioner.py":
                ok = result.status == "partial" and result.rollback_performed and rollback.call_count == 1
            elif path.name == "manage_router.py":
                body_json = json.loads(outcome.body) if isinstance(outcome, JSONResponse) else {}
                detail = str(body_json.get("detail", "")).lower()
                # Any exception after handoff: read first, never invite a repeat.
                ok = (isinstance(outcome, JSONResponse) and outcome.status_code == 500
                      and body_json.get("applied") is None and body_json.get("outcome") == "unknown"
                      and "could not tell" in detail and "read" in detail
                      and not any(w in detail for w in ("nothing attached", "re-run", "did not complete", "failed")))
            elif path.name == "sleeptime_manager.py" and ast.unparse(call.func).endswith(".agents.update"):
                cause = getattr(outcome, "__cause__", None)
                ok = (type(outcome).__name__ == "SleeptimeSetupPending"
                      and isinstance(cause, APIConnectionError)
                      and not letta_never_reached(cause) and reread.call_count == 1)
                detail = f"re-reads={reread.call_count}"
            elif path.name in {"check_af_import.py", "restore_proof_restore.py"}:
                ok = isinstance(outcome, SystemExit) and die.call_count == 1
            elif path.name == "transporter_router.py":
                # the import's answer was lost: the sweep ran (probe-shaped name,
                # so the candidate list was read) and the original error rose
                listed = any(p.rstrip("/") == "/v1/agents" for p in upstream.read_paths)
                ok = isinstance(outcome, APIConnectionError) and not letta_never_reached(outcome) and listed
                detail = f"sweep listed={listed}"
            elif path.name == "server.py":
                # the thread create's answer was lost: plain 502, not a clean miss
                text = str(getattr(outcome, "detail", "")).lower()
                ok = (isinstance(outcome, HTTPException) and outcome.status_code == 502
                      and "could not tell" in text and "nothing was changed" not in text
                      and marker.call_count == 0)   # recorded, so the next entry cannot blindly create
            else:
                ok = isinstance(outcome, APIConnectionError) and not letta_never_reached(outcome)
            # The move-in handler is the transporter route that holds the turn
            # lease. Named, not found by a line number: a line threshold broke
            # the day the file grew past it (2026-10-11) and asked the
            # trust-check — which takes no lease — to release one.
            if path.name == "server.py" or (path.name == "transporter_router.py" and outermost is not None and handler_name == "movein_apply"):
                ok = ok and lease.__exit__.called
            check(f"caller {path.relative_to(ROOT)}:{call.lineno}: [{mode}] existing error/rollback/release path runs after ONE accepted write",
                  ok and len(upstream.writes) == 1,
                  f"upstream writes={len(upstream.writes)}; outcome={type(outcome).__name__}; {detail}")


def lost_error(mode="drop"):
    """A real SDK error from the real client: the answer to ONE write was lost."""
    from letta_writes import one_shot_client
    upstream = LostAck(mode)
    client = upstream.client()
    try:
        one_shot_client(client).conversations.create(agent_id="synthetic-agent")
    except Exception as error:
        return error
    finally:
        client.close()
    return None


def outcome_helper_tests():
    """What the Steward-facing handlers decide from: did the write possibly land?"""
    from letta_writes import write_outcome_unknown
    lost = lost_error("drop")
    for mode in AFTER_SEND_MODES:
        error = lost_error(mode)
        check(f"accepted write with [{mode}] answer = outcome unknown", error is not None and write_outcome_unknown(error))
    check("lost answer (reset after delivery) = outcome unknown", lost is not None and write_outcome_unknown(lost))
    refused = lost_error("refuse")
    check("a status exception after handoff = outcome unknown", refused is not None and write_outcome_unknown(refused))
    server_error = lost_error("500")
    check("a 500 answer = outcome unknown", server_error is not None and write_outcome_unknown(server_error))
    never = APIConnectionError(request=httpx.Request("POST", "http://letta.hermetic/v1/x"))
    never.__cause__ = httpx.ConnectError("synthetic refusal")
    check("connection refused before any byte = outcome known",
          letta_never_reached(never) and not write_outcome_unknown(never))
    check("a non-SDK error is not claimed as a lost write", not write_outcome_unknown(ValueError("x")))

    # The import sweep: what runs after a lost import answer.
    tmp = Path(tempfile.mkdtemp())
    probe_af = tmp / "probe.af"
    probe_af.write_text(json.dumps({"agents": [{"name": "hearth-probe-arrival"}]}))
    real_af = tmp / "real.af"
    real_af.write_text(json.dumps({"agents": [{"name": "Real Arrival"}]}))
    sys.path.insert(0, str(ROOT / "transporter"))
    import transporter_router
    helper = getattr(transporter_router, "_import_outcome_unknown", None)
    if helper is None or lost is None:
        check("import outcome helper exists", False, "not implemented yet")
        return
    for step in ("move-in", "trust-check", "rehearse"):
        upstream = LostAck("drop")
        client = upstream.client()
        try:
            returned = helper(client, probe_af, step, "arrival", lost)
        except Exception as error:
            returned = error
        finally:
            client.close()
        check(f"{step}: lost import answer runs the sweep for a probe-shaped copy, then hands back the error",
              returned is None and any(p.rstrip("/") == "/v1/agents" for p in upstream.read_paths),
              f"returned={returned!r}; reads={upstream.read_paths}")
    for mode, step in ((m, s) for m in AFTER_SEND_MODES for s in ("move-in", "trust-check", "rehearse")):
        wire = LostAck(mode)
        sdk = wire.client()
        try:
            try:
                from letta_writes import one_shot_client
                one_shot_client(sdk).agents.import_file(file=("synthetic.json", b"{}", "application/json"))
            except Exception as error:
                raised = None
                try:
                    helper(sdk, real_af, step, "arrival", error)
                except HTTPException as warning:
                    raised = warning
            text = str(getattr(raised, "detail", "")).lower()
            check(f"import {step} [{mode}]: one write, unknown warning, no adoption", len(wire.writes) == 1
                  and isinstance(raised, HTTPException) and raised.status_code == 502
                  and "may already exist" in text and "do not import" in text
                  and "look" in text and not any(w in text for w in ("utf", "codec", "\\xff")),
                  f"writes={len(wire.writes)}; warning={text}")
        finally:
            sdk.close()
    upstream = LostAck("drop")
    client = upstream.client()
    try:
        helper(client, real_af, "move-in", "arrival", lost)
        raised = None
    except HTTPException as error:
        raised = error
    finally:
        client.close()
    text = str(getattr(raised, "detail", "")).lower()
    check("a real arrival's copy cannot be swept: the Steward is told it may already exist and not to import again",
          raised is not None and raised.status_code == 502 and "may already exist" in text
          and "do not import" in text and not any(w in text for w in ("/v1", "agent-", "exception")),
          f"raised={raised!r}")
    upstream = LostAck("drop")
    client = upstream.client()
    try:
        returned = helper(client, real_af, "move-in", "arrival", never)
    finally:
        client.close()
    check("connection refused before any byte: nothing to sweep, nothing claimed",
          returned is None and not upstream.read_paths, f"reads={upstream.read_paths}")


def sleeptime_handler_tests():
    """What the Well-Being Center says when the sleeptime enable's answer is lost.

    The enable call is the create of the worker. The production handler copied
    from manage_router runs against real SDK errors from the real enable call.
    """
    import sleeptime_manager
    from letta_client import APITimeoutError, NotFoundError
    router_path = ROOT / "scripts" / "manage_router.py"
    tree = ast.parse(router_path.read_text())
    # Stream J: the runner also takes the being's unfinished-setup record.
    mutate = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_mutate"
                  and any(isinstance(x, ast.Try) and "runner(agent_id, hold)" in ast.unparse(x.body) for x in ast.walk(n)))
    refuse = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_refuse")
    lost_enable = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_lost_enable_answer")
    helpers = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
               and n.name in ("_setup_unknown", "_partway")]
    handler = next(x for x in ast.walk(mutate) if isinstance(x, ast.Try) and "runner(agent_id, hold)" in ast.unparse(x.body))
    enable_call = next(c for c in unsafe_calls(ast.parse((ROOT / "scripts" / "sleeptime_manager.py").read_text()))
                       if ast.unparse(c.func).endswith(".agents.update"))
    import letta_writes
    cases = []
    for mode in ("drop", "500", *AFTER_SEND_MODES, "refuse"):
        cases.append((mode, f"[{mode}]"))
    cases.append(("never", "[connection refused]"))
    cases.append(("partway", "[failed after the update returned]"))
    for mode, label in cases:
        upstream = LostAck("drop" if mode in ("never", "partway") else mode)
        client = upstream.client()
        try:
            def runner(agent_id, hold=None, _client=client, _mode=mode):
                if _mode == "never":
                    err = APIConnectionError(request=httpx.Request("POST", "http://letta.hermetic/v1/x"))
                    err.__cause__ = httpx.ConnectError("synthetic refusal")
                    raise err
                if _mode == "partway":
                    raise sleeptime_manager.SleeptimeError("sleeptime group not found after enable")
                receiver = eval(compile(ast.Expression(enable_call.func), "sleeptime_manager.py", "eval"),
                                namespace_for(ast.parse((ROOT / "scripts" / "sleeptime_manager.py").read_text()), _client))
                return receiver(agent_id="synthetic-agent", enable_sleeptime=True)
            handler_copy = copy.deepcopy(handler)
            handler_copy.body = ast.parse("eng = runner(agent_id, hold)").body
            function = ast.FunctionDef("exercise", ast.arguments([], [], None, [], [], None, []),
                                       [handler_copy, ast.Return(ast.Constant("applied"))], [], None)
            module = ast.fix_missing_locations(ast.Module([copy.deepcopy(refuse), copy.deepcopy(lost_enable),
                                                           *map(copy.deepcopy, helpers), function], []))
            env = {"runner": runner, "agent_id": "synthetic-agent", "name": "hearth-probe-one-shot",
                   # A worker create that was SENT leaves its setup record open (the
                   # engine settles it only when nothing reached a worker), so the
                   # after-send cases run with one pending; the 2026-10-11 "not
                   # paused, no worker was made" sentence is for a settled record.
                   "hold": SimpleNamespace(
                       pending=(lambda: []) if mode in ("never", "partway") else (lambda: ["sleeptime"]),
                       others=lambda: []),
                   "action_label": "apply", "JSONResponse": JSONResponse, "logger": mock.Mock(),
                   "sleeptime_manager": sleeptime_manager, "APIConnectionError": APIConnectionError,
                   "APITimeoutError": APITimeoutError,
                   "NotFoundError": NotFoundError, "write_outcome_unknown": letta_writes.write_outcome_unknown}
            exec(compile(module, str(router_path), "exec"), env)
            outcome = env["exercise"]()
        finally:
            client.close()
        body = json.loads(outcome.body) if isinstance(outcome, JSONResponse) else {}
        text = str(body.get("detail", "")).lower()
        if mode in ("drop", "500", *AFTER_SEND_MODES, "refuse"):
            ok = (body.get("applied") is None and body.get("outcome") == "unknown"
                  and "could not tell" in text and "may already exist" in text
                  and "paused" in text and "repair" in text and "never makes a second" in text
                  and "\\n" not in text and len(text) <= 200
                  and not any(w in text for w in ("cannot apply", "re-run", "converge", "failed partway", "unreachable", "utf", "codec", "\\xff")))
        elif mode == "never":
            ok = body.get("applied") is False and "cannot apply" in text
        else:
            ok = body.get("applied") is False and "re-run to converge" in text
        check(f"sleeptime enable {label}: the Steward is told the truth", ok and (len(upstream.writes) == 1 or mode in ("never", "partway")),
              f"writes={len(upstream.writes)}; body={body}")


def no_id_import_tests():
    """An import that comes back with no agent id may still have made a copy."""
    sys.path.insert(0, str(ROOT / "transporter"))
    import transporter_router
    tmp = Path(tempfile.mkdtemp())
    real_af = tmp / "real.af"
    real_af.write_text(json.dumps({"agents": [{"name": "Real Arrival"}]}))
    probe_af = tmp / "probe.af"
    probe_af.write_text(json.dumps({"agents": [{"name": "hearth-probe-arrival"}]}))

    def no_id_client():
        def answer(request):
            return httpx.Response(200, json={} if request.method == "POST" else [])
        return FastLetta(base_url="http://letta.hermetic", api_key="synthetic-key",
                         http_client=httpx.Client(transport=httpx.MockTransport(answer)))

    for af, name, expect_502 in ((real_af, "arrival", True), (probe_af, "hearth-probe-arrival", False)):
        client = no_id_client()
        try:
            transporter_router._import_af(client, af, name, being="arrival")
            raised = None
        except HTTPException as error:
            raised = error
        finally:
            client.close()
        text = str(getattr(raised, "detail", "")).lower()
        kind = "a name the sweep refuses to delete" if expect_502 else "a probe-shaped name the sweep cleared"
        want = ((raised is not None and raised.status_code == 502 and "may already exist" in text and "do not import" in text)
                if expect_502 else (raised is not None and raised.status_code == 422))
        check(f"import with no agent id, {kind}: " + ("502, a copy may remain, do not import again" if expect_502 else "stays 422"),
              want, f"raised={raised!r}")
    # The two route sites share the same helper: none may call the sweep alone.
    src = (ROOT / "transporter" / "transporter_router.py").read_text()
    tree = ast.parse(src)
    owners = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and ast.unparse(node.func) == "_sweep_import_orphan":
                    owners.setdefault(node.lineno, fn.name)
    allowed = {"_import_outcome_unknown", "_import_returned_no_id"}
    stray = sorted(f"{fn}:{ln}" for ln, fn in owners.items() if fn not in allowed)
    check("every empty-id branch goes through the one helper that reads the sweep's answer", not stray, ", ".join(stray))


def profile_enter_tests():
    """No matching/adoption after any uncertain create, including interruption."""
    import being_config
    import server
    import turn_lease

    class Interrupted(BaseException):
        pass

    def run(mode, *, listed=None, retired=False, competing=False, marker_fails=False):
        tmp = Path(tempfile.mkdtemp())
        manifest = tmp / "hearth-probe-enter.yaml"
        profiles = [{"label": "Study", "conversation_id": None, "model": "synthetic/m"}]
        if competing:
            profiles.append({"label": "Other", "conversation_id": None, "conversation_create_unsure": True})
        being_config.atomic_write_yaml(manifest, {
            "schema_version": 1, "agent_id": "agent-synthetic", "conversation_profiles": profiles,
            "retired_conversations": [{"label": "Old", "conversation_id": "conv-retired"}] if retired else []})
        wire = SimpleNamespace(posts=0, lists=0, pending_at_dispatch=False)
        def answer(request):
            if request.method == "POST":
                wire.posts += 1
                wire.pending_at_dispatch = being_config.conversation_create_unsure("hearth-probe-enter", "Study")
                # Production uses the permissive SDK client. It constructs the
                # response even when a truthy id is unusable by the reader.
                unusable_ids = {"whitespace-id": " \t ", "numeric-id": 123,
                                "object-id": {"synthetic": "value"}}
                if mode in unusable_ids:
                    return httpx.Response(200, json={"id": unusable_ids[mode]})
                if wire.posts == 1:
                    if mode == "interrupt":
                        raise Interrupted()
                    if mode == "drop":
                        raise httpx.RemoteProtocolError("synthetic lost acknowledgement", request=request)
                    failed = failed_answer(mode)
                    if failed is not None:
                        return failed
                    if mode == "noid":
                        return httpx.Response(200, json={})
                    if mode == "refuse":
                        return httpx.Response(400, json={"detail": "synthetic refusal"})
                return httpx.Response(200, json={"id": "conv-fresh", "agent_id": "agent-synthetic"})
            wire.lists += 1
            return httpx.Response(200, json=[{"id": i, "agent_id": "agent-synthetic"} for i in (listed or [])])
        cls = StrictFastLetta if mode == "validation" else FastLetta
        sdk = cls(base_url="http://letta.hermetic", api_key="synthetic-key",
                        http_client=httpx.Client(transport=httpx.MockTransport(answer)))
        outcomes = []
        with contextlib.ExitStack() as stack:
            for target, attr, value in ((being_config, "BEINGS_ROOT", tmp), (server, "client", sdk),
                                        (turn_lease, "LEASES_DIR", tmp / "leases"),
                                        (server.oc, "turn_lease", turn_lease.turn_lease),
                                        (server.conversation_history, "list_visible_messages", lambda *a, **k: [])):
                stack.enter_context(mock.patch.object(target, attr, value))
            if marker_fails:
                stack.enter_context(mock.patch.object(being_config, "mark_conversation_create_unsure", side_effect=OSError("synthetic write failure")))
            for _ in range(2):
                try:
                    outcomes.append(server._profile_enter_job("hearth-probe-enter", "Study", "agent-synthetic"))
                except BaseException as error:
                    outcomes.append(error)
        entry = being_config._load_from(manifest)["conversation_profiles"][0]
        sdk.close()
        return wire, outcomes, entry

    for mode in ("drop", "noid", *AFTER_SEND_MODES, "refuse", "whitespace-id", "numeric-id", "object-id", "interrupt"):
        wire, out, entry = run(mode, listed=["conv-orphan"])
        check(f"profile [{mode}]: marker is durable BEFORE the single write", wire.pending_at_dispatch, f"posts={wire.posts}")
        check(f"profile [{mode}]: next entry makes no second create and adopts nothing", wire.posts == 1
              and wire.lists == 0 and not entry.get("conversation_id") and entry.get("conversation_create_unsure") is True,
              f"posts={wire.posts}, lists={wire.lists}, pointer={entry.get('conversation_id')}")
        for idx in ((1,) if mode == "interrupt" else (0, 1)):
            text = str(getattr(out[idx], "detail", "")).lower()
            check(f"profile [{mode}] entry {idx + 1}: says unknown and re-open the being", isinstance(out[idx], HTTPException)
                  and out[idx].status_code == 502 and "could not tell" in text and "re-open the being" in text
                  and not any(w in text for w in ("conv-", "utf", "codec", "\\xff")),
                  f"outcome={type(out[idx]).__name__}; detail={text}")
    wire, out, entry = run("valid-id")
    check("profile [valid-id]: usable string persists, clears marker, and next entry reuses it",
          wire.posts == 1 and wire.lists == 0 and out == [(True, []), (False, [])]
          and entry.get("conversation_id") == "conv-fresh" and not entry.get("conversation_create_unsure"),
          f"posts={wire.posts}; outcomes={out}")
    for kind, kwargs in (("retired", {"listed": ["conv-retired"], "retired": True}),
                         ("competing uncertain profile", {"listed": ["conv-other"], "competing": True})):
        wire, out, entry = run("drop", **kwargs)
        check(f"profile with {kind}: no adoption, no second create", wire.posts == 1 and wire.lists == 0
              and isinstance(out[1], HTTPException) and not entry.get("conversation_id"), repr(out[1]))
    wire, out, entry = run("drop", marker_fails=True)
    check("profile: marker persistence failure prevents dispatch", wire.posts == 0, f"posts={wire.posts}")


def repeat_create_tests():
    """Sleeptime must read absence before creating another worker."""
    import sleeptime_manager as sm
    # Exercise the real sleeper until its write boundary; block/fence work is
    # stubbed, while the installed SDK wire accepts and loses the enable reply.
    for state in ("present", "absent", "unreadable"):
        wire = LostAck("malformed")
        sdk = wire.client()
        reads = []
        def group(main_id, retries=5, *, strict=False):
            reads.append(strict)
            if state == "unreadable":
                raise sm.SleeptimeError("synthetic read failure")
            return {"id": "synthetic-group", "agent_ids": [main_id, "synthetic-worker"]} if state == "present" else None
        with mock.patch.object(sm, "_agent_sleeptime_group", group), \
             mock.patch.object(sm, "_owned_sleeptime_group", lambda main_id: group(main_id, strict=True)), \
             mock.patch.object(sm, "_ensure_block_on_main", return_value="synthetic-block"), \
             mock.patch.object(sm, "WORKER_RUNS_SEEN_LIVE", True), \
             mock.patch.object(sm, "_main_blocks_by_label", side_effect=RuntimeError("synthetic stop after worker boundary")), \
             mock.patch.object(sm, "_teardown_then_raise", side_effect=sm.SleeptimeError("synthetic boundary stop")), \
             mock.patch.object(sm, "_rest", side_effect=AssertionError("REST must stay stubbed")):
            try:
                sm.enable_sleeptime(sdk, "synthetic-agent", "inbox_only",
                                    ack_local_worker=True)
            except Exception:
                pass
        sdk.close()
        check(f"sleeptime next apply [{state}]: read first; create only on proven absence",
              bool(reads) and reads[0] is True and len(wire.writes) == (1 if state == "absent" else 0),
              f"reads={reads}, writes={len(wire.writes)}")


def import_contract_tests():
    """One-shot imports preserve the existing no-ID sweep and ID control."""
    sys.path.insert(0, str(ROOT / "transporter"))
    import transporter_router as tr
    for state in ("probe-base", "probe-copy", "real-name", "has-id"):
        tmp = Path(tempfile.mkdtemp())
        af = tmp / "synthetic.af"
        name = "disposable-oneshot" if state == "real-name" else "hearth-probe-oneshot"
        af.write_text(json.dumps({"agents": [{"name": name}]}))
        orphan_name = name + ("_copy" if state == "probe-copy" else "")
        imports, reads, deletes = [], [], []
        def answer(request):
            if request.method == "POST":
                imports.append(request.url.path)
                return httpx.Response(200, json={"agent_ids": ["synthetic-import"] if state == "has-id" else []})
            if request.method == "DELETE":
                deletes.append(request.url.path)
                return httpx.Response(200, json={})
            candidate = request.url.params.get("name")
            if candidate:
                reads.append(candidate)
                if state == "has-id":
                    raise AssertionError("ID-carrying imports must not list candidates")
                return httpx.Response(200, json=[{"id": "synthetic-orphan", "name": candidate}]
                                      if candidate == orphan_name and 'after' not in request.url.params else [])
            return httpx.Response(200, json=[])  # orphan block list
        sdk = FastLetta(base_url="http://letta.hermetic", api_key="synthetic-key",
                        http_client=httpx.Client(transport=httpx.MockTransport(answer)))
        outcome = None
        try:
            outcome = tr._import_af(sdk, af, name)
        except Exception as error:
            outcome = error
        finally:
            sdk.close()
        if state.startswith("probe-"):
            ok = (isinstance(outcome, HTTPException) and outcome.status_code == 422
                  and set(reads) == {name, name + "_copy"}
                  and deletes == ["/v1/agents/synthetic-orphan"])
        elif state == "real-name":
            text = str(getattr(outcome, "detail", "")).lower()
            ok = (isinstance(outcome, HTTPException) and outcome.status_code == 502
                  and "may already exist" in text and "do not import" in text
                  and not reads and not deletes)
        else:
            ok = outcome == "synthetic-import" and not reads and not deletes
        check(f"import contract [{state}]: one import; existing no-ID cleanup or ID-only success",
              ok and len(imports) == 1,
              f"imports={len(imports)}, reads={reads}, deletes={deletes}, outcome={outcome!r}")

    tree = ast.parse((ROOT / "transporter" / "transporter_router.py").read_text())
    prechecks = [node.lineno for node in ast.walk(tree)
                 if isinstance(node, ast.Call) and ast.unparse(node.func) == "_check_import_absent"]
    check("all three Transporter import sites preserve the existing no-pre-read contract",
          not prechecks, f"unexpected pre-read lines={prechecks}")


def lounge_unknown_tests():
    """Execute the actual enterProfile error branch in Node with a tiny DOM fake."""
    html = (ROOT / "index.html").read_text()
    fn = html[html.index("    async function enterProfile(label)"):html.index("    elCProfile.addEventListener('change'")]
    code = """
const elTranscript = {innerHTML: '', replaceChildren(n) {this.innerHTML = ''; this.child = n;}};
const elLoadEarlier = {classList: {add() {}}};
let noMoreHistory, oldestMessageDate, selectedAgentId = 'hearth-probe-enter';
let historyGen = 0, loadEarlierBusy = false, loadEarlierOwner = 0;
function bumpHistoryGen() { historyGen += 1; return historyGen; }
function resetEarlierButton(gen) {
  noMoreHistory = false; oldestMessageDate = null;
  loadEarlierBusy = false; loadEarlierOwner = gen;
  elLoadEarlier.disabled = false;
  elLoadEarlier.textContent = 'Load earlier';
  elLoadEarlier.classList.add('hidden');
}
function selectedAgent() {return {name: selectedAgentId};}
const document = {createElement() {return {className: '', textContent: '', style: {}};}};
""" + fn + """
(async () => {
  for (const detail of ['We could not tell whether this thread was started. Re-open the being before trying again.',
                        'We could not tell whether an earlier try started this thread. Re-open the being before trying again.']) {
    global.fetch = async () => ({status: 502, ok: false, json: async () => ({detail})});
    elTranscript.child = null;
    await enterProfile('Study');
    if (elTranscript.child?.textContent !== detail) throw Error('unknown explanation hidden');
    if (elTranscript.child.style.color !== 'var(--ink)') throw Error('warning is faint');
  }
  global.fetch = async () => ({status: 500, ok: false, json: async () => ({detail: 'unsafe synthetic detail'})});
  await enterProfile('Study');
  if (!elTranscript.innerHTML.includes('Could not load this conversation.')) throw Error('unsafe generic error');
})().catch(e => {console.error(e.message); process.exitCode = 1;});
"""
    proc = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=15)
    check("Lounge: first and repeated unknown errors show safe detail as legible text; unrelated error stays generic",
          proc.returncode == 0, proc.stderr.strip())

    # A 409 on entry: the ordinary busy answer keeps the page's own line; a
    # being paused by an interrupted turn or an unfinished change shows the
    # server's sentence (waiting "a moment" need not clear it).
    head = code[:code.index("(async () => {")]
    busy_code = "let cue = null; function setCue(t) { cue = t; }\n" \
        "const elCProfile = {value: ''}; let activeProfileLabel = null;\n" + head + """
(async () => {
  global.fetch = async () => ({status: 409, ok: false, json: async () => ({detail: 'being is busy; try again'})});
  await enterProfile('Study');
  if (cue !== 'This being is busy — try the conversation again in a moment.') throw Error('busy cue: ' + cue);
  if (elTranscript.child?.textContent !== 'Busy — try again in a moment.') throw Error('busy line');
  const recovering = 'being is recovering its previous answer after an interruption; nothing was changed';
  global.fetch = async () => ({status: 409, ok: false, json: async () => ({detail: recovering})});
  await enterProfile('Study');
  const shown = 'Being is recovering its previous answer after an interruption; nothing was changed.';
  if (cue !== shown) throw Error('recovering cue: ' + cue);
  if (elTranscript.child?.textContent !== shown) throw Error('recovering line');
  global.fetch = async () => ({status: 409, ok: false, json: async () => ({detail: 'anya is paused: a Sleeptime setup did not finish. Nothing was changed.'})});
  await enterProfile('Study');
  if (cue !== 'Anya is paused: a Sleeptime setup did not finish. Nothing was changed.') throw Error('hold cue: ' + cue);
  global.fetch = async () => ({status: 409, ok: false, json: async () => { throw Error('not json'); }});
  await enterProfile('Study');
  if (cue !== 'This being is busy — try the conversation again in a moment.') throw Error('unreadable 409 cue: ' + cue);
  // the Steward moved to another being while the refusal was being read
  global.fetch = async () => ({status: 409, ok: false, json: async () => { selectedAgentId = 'someone-else'; return {detail: recovering}; }});
  cue = 'untouched';
  await enterProfile('Study');
  if (cue !== 'untouched') throw Error('a refusal for the being no longer on screen was shown');
})().catch(e => {console.error(e.message); process.exitCode = 1;});
"""
    proc = subprocess.run(["node", "-e", busy_code], capture_output=True, text=True, timeout=15)
    check("Lounge: a refused profile entry shows the busy line when busy, and the "
          "server's own sentence when the being is paused by an interrupted turn "
          "or an unfinished change; never on another being's screen",
          proc.returncode == 0, proc.stderr.strip())


def import_timeout_tests():
    """The import call, and only it, carries a 600s read timeout."""
    from letta_writes import IMPORT_READ_S, import_read_timeout
    timeout = import_read_timeout()
    check("the import read timeout is 600s and does not lengthen connect or write",
          timeout.read == IMPORT_READ_S and timeout.connect == 5.0
          and timeout.write == 60.0 and timeout.pool == 60.0,
          repr(timeout))

    posted = {}

    def answer(request):
        if request.method == "POST":
            posted["timeout"] = (request.extensions.get("timeout") or {}).get("read")
            return httpx.Response(200, json={"agent_ids": ["synthetic-import"]})
        return httpx.Response(200, json=[])

    sys.path.insert(0, str(ROOT / "transporter"))
    import transporter_router as tr
    sdk = FastLetta(base_url="http://letta.hermetic", api_key="synthetic-key",
                    http_client=httpx.Client(transport=httpx.MockTransport(answer)))
    tmp = Path(tempfile.mkdtemp())
    af = tmp / "synthetic.af"
    af.write_text("{}", encoding="utf-8")
    try:
        tr._import_af(sdk, af, "hearth-probe-timeout")
    except Exception:
        pass
    finally:
        sdk.close()
    check("the arrival import POST carries the 600s read",
          posted.get("timeout") == IMPORT_READ_S, repr(posted))

    missing = []
    found = []
    for rel in ("transporter/transporter_router.py", "scripts/check_af_import.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_file"):
                continue
            found.append(f"{rel}:{node.lineno}")
            names = [kw.arg for kw in node.keywords]
            if "timeout" not in names:
                missing.append(f"{rel}:{node.lineno}")
    check("every arrival import_file call carries the long read timeout",
          len(found) == 4 and missing == [],
          f"found={found} missing={missing}")


def main():
    dispatch_boundary_controls()
    import_path_tests()
    callsite_wire_tests()
    unscanned_creates()
    packet_copy_fixture()
    caller_path_tests()
    sleeptime_handler_tests()
    no_id_import_tests()
    profile_enter_tests()
    lounge_unknown_tests()
    repeat_create_tests()
    import_contract_tests()
    import_timeout_tests()
    helper_controls()
    try:
        outcome_helper_tests()
    except ImportError as error:
        check("write outcome helper exists", False, str(error))
    print(f"PASS {sum(results)} / FAIL {len(results) - sum(results)}")
    return osk.exit_code(not all(results))


if __name__ == "__main__":
    raise SystemExit(main())
