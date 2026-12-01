#!/usr/bin/env python3
"""Probe — a Hands run that took no turn is a FAILED run, and says so (hermetic).

The 2026-10-09 rehearsal's Hands run took no turn and was recorded
`status: "exited", return_code: 0` — an ordinary finished run. The Hands door
holds each run's own token and sees every turn, so it knows: it now tells the
launcher each time Letta ACCEPTS a turn for a run (a 2xx stream opens), and a run
that ends with none is recorded `no_turn`, whatever its return code. The being's
completion note says plainly that Hands did not run, and the Well-Being Center's
Hands card shows it.

No live Letta, no network, no cage launch, nothing written under the vault:
Part A drives letta_proxy's real router over a faked upstream; Part B drives
server's monitor, launch, note and status code with their I/O seams patched to
a temp folder.

Part A — the door's `turn_taken` hook
  T01 a run-scoped turn Letta accepts (200, the stream opens) -> the hook is
      called ONCE, with that run's own token
  T02 the hook is NOT called when no turn was taken: a refused turn body (400),
      another agent's conversation (403), Letta's error answer (500), a failed
      connect (502), a held lease (409), no bearer (403) — nor for a caller that
      is not a run: the Steward override and a static allow-set caller
  T03 a hook that raises never breaks the turn; the door still works with no
      hook (the default)
  T04 each accepted turn counts: two turns -> two calls
  T05 a request cancelled while its POST is in flight cannot hide an accepted
      turn: the owner counts it and drains it; an error answer still counts zero
Part B — the run record, the note, the surfaces
  M01 token known, ZERO turns, return code 0 -> status `no_turn`, turns 0, the
      return code and byte counts kept; the note says Hands did not run
  M02 one accepted turn, return code 0 -> `exited`, turns 1; the clean note
  M03 a non-zero return code: with a turn -> `error`; with no turn -> `no_turn`
      (return code kept)
  M04 no token (the count is UNKNOWN) -> the old mapping, turns null — never a
      false `no_turn`
  M05 the no-turn log line carries lengths only: neither stderr's text nor the
      agent id is in any log line; the run's count and token are dropped at the end
  M06 _launch_hands registers the count with the token (0) before the spawn,
      and its leak-proof finally drops both when the launch fails
  M07 the door is wired to that count: server passes turn_taken=_hands_turn_taken;
      an unknown token is ignored (never stored)
  M08 /api/hands/status last_run carries status `no_turn` and turns
  M09 the Well-Being Center route (.../hands/state) last_run carries them too,
      and the Hands card renders a plain "did not run" line and the turn count
  M10 the start-up harness launches with the launch's own argv
      (probes/probe_hands_startup_harness.py LETTA_CODE_ARGV == server's)
  M11 the being's own Hands page says the note can say Hands did not run
  M12 a zero accepted-turn count does not promise an untouched Chamber:
      startup can write local client files, and a lost answer proves no absence
  M13 real monitor/owner lifecycle: late headers and lost answers remain unknown,
      late acceptance survives authorization revocation, and accounting cleans up
  M14 revocation while reading the request body refuses dispatch before admission
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sys
import tempfile
import types
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
from wire_answer import send_plain, turn_post  # noqa: E402

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE))

import httpx  # noqa: E402
import letta_proxy  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_results: list[tuple[str, bool]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


# ═══════════════════════ Part A — the door's hook ═══════════════════════════
AGENT = "agent-noturn-aaaa-1111-2222-333333333333"
AGENT_B = "agent-noturn-bbbb-1111-2222-333333333333"
TOKEN, TOKEN_B = "tok-noturn-run-a", "tok-noturn-run-b"
STEWARD_PW = "steward-pw-noturn-DO-NOT-LEAK"
CONVERSATIONS = {"conv-noturn-a": AGENT, "conv-noturn-b": AGENT_B}
BODY = json.dumps({"messages": [{"role": "user", "content": "hi"}],
                   "streaming": True, "stream_tokens": True}).encode()
SSE = (b'data: {"message_type":"assistant_message","id":"message-1",'
       b'"run_id":"run-00000000-0000-4000-8000-000000000001","content":"ok"}\n\n'
       b'data: {"message_type":"stop_reason","stop_reason":"end_turn"}\n\n'
       b'data: [DONE]\n\n')


class _Stream:
    def __init__(self, status: int) -> None:
        self.status_code = status

    async def aiter_raw(self):
        yield SSE if self.status_code == 200 else b'{"detail":"upstream"}'

    async def aclose(self) -> None:
        pass


def _upstream(*, status: int = 200, connect_error: bool = False):
    sent = {"n": 0}

    class _AC:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None, **kw):
            cid = url.rstrip("/").rsplit("/", 1)[-1]
            aid = CONVERSATIONS.get(cid)
            return types.SimpleNamespace(
                status_code=200 if aid else 404,
                json=lambda: {"id": cid, "agent_id": aid})

        def build_request(self, method, url, content=None, headers=None):
            return types.SimpleNamespace(
                method=method, url=url, content=content, headers=headers)

        async def send(self, req, stream=False):
            if not turn_post(req):
                return await send_plain(self, req)
            sent["n"] += 1
            if connect_error:
                raise httpx.ConnectError("refused")
            return _Stream(status)

        async def aclose(self):
            pass

    return _AC, sent


class _BusyLease:
    class LeaseBusy(Exception):
        pass

    def resolve_being(self, aid):
        return "noturn-being" if aid == AGENT else None

    def set_floor(self, name):
        pass

    def lease_busy(self, name):
        return True

    def turn_lease(self, name, holder, *, blocking=True):
        raise self.LeaseBusy()


def _door(hook, *, lease=None, allowed=None, with_hook: bool = True):
    """The real router; None when this door takes no turn_taken hook at all
    (the unchanged code)."""
    locks: dict = {}
    kwargs = {"agent_for_token": lambda t: {TOKEN: AGENT, TOKEN_B: AGENT_B}.get(t),
              "lease": lease, "allowed_agent_ids": allowed}
    if with_hook:
        kwargs["turn_taken"] = hook
    try:
        router = letta_proxy.create_letta_proxy_router(
            lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
            "http://up.invalid", STEWARD_PW, **kwargs)
    except TypeError:
        return None
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _turn(client, ac, *, cid="conv-noturn-a", bearer=TOKEN, body=BODY):
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", ac):
        return client.post(f"/v1/conversations/{cid}/messages", content=body,
                           headers=headers)


def run_door_tests() -> None:
    calls: list = []
    client = _door(calls.append)
    if client is None:
        for name in ("T01 an accepted run-scoped turn calls the hook once with "
                     "the run's own token",
                     "T02 the hook is not called when no turn was taken, nor "
                     "for a caller that is not a run",
                     "T03 a raising hook never breaks the turn; no hook is the "
                     "default",
                     "T04 two accepted turns -> two calls"):
            check(name, False, "the door takes no turn_taken hook")
        return

    ac, sent = _upstream()
    r = _turn(client, ac)
    check("T01 an accepted run-scoped turn calls the hook once with the run's "
          "own token",
          r.status_code == 200 and "[DONE]" in r.text and calls == [TOKEN]
          and sent["n"] == 1,
          f"status={r.status_code} calls={len(calls)} sent={sent['n']}")

    wrong = []
    for what, kwargs, door_kwargs, upstream_kwargs, want in (
            ("a refused turn body",
             {"body": json.dumps({"messages": [], "override_model": "x"}).encode()},
             {}, {}, 400),
            ("another agent's conversation", {"cid": "conv-noturn-b"}, {}, {}, 403),
            ("Letta's error answer", {}, {}, {"status": 500}, 500),
            ("a failed connect", {}, {}, {"connect_error": True}, 502),
            ("a held lease", {}, {"lease": _BusyLease()}, {}, 409),
            ("no bearer", {"bearer": ""}, {}, {}, 403),
            ("the Steward override", {"bearer": STEWARD_PW}, {}, {}, 200),
            ("a static allow-set caller", {"bearer": "not-a-run-token"},
             {"allowed": {AGENT}}, {}, 200)):
        seen: list = []
        c = _door(seen.append, **door_kwargs)
        ac, _sent = _upstream(**upstream_kwargs)
        r = _turn(c, ac, **kwargs)
        if r.status_code != want or seen:
            wrong.append(f"{what}:{r.status_code}/calls={len(seen)}")
    check("T02 the hook is not called when no turn was taken, nor for a caller "
          "that is not a run", not wrong, f"wrong={wrong}")

    def boom(token):
        raise RuntimeError("hook failure")

    ac, _sent = _upstream()
    try:
        r_boom = _turn(_door(boom), ac)
        boom_ok = r_boom.status_code == 200 and "[DONE]" in r_boom.text
        boom_said = str(r_boom.status_code)
    except Exception as e:          # the hook's exception reached the turn
        boom_ok, boom_said = False, f"raised {type(e).__name__}"
    ac, _sent = _upstream()
    r_none = _turn(_door(None, with_hook=False), ac)
    check("T03 a raising hook never breaks the turn; no hook is the default",
          boom_ok and r_none.status_code == 200 and "[DONE]" in r_none.text,
          f"raising={boom_said} none={r_none.status_code}")

    calls.clear()
    for _ in range(2):
        ac, _sent = _upstream()
        _turn(client, ac)
    check("T04 two accepted turns -> two calls", calls == [TOKEN, TOKEN],
          f"calls={len(calls)}")


# ═══════════════ Part B — the record, the note, the surfaces ════════════════
async def run_cancelled_turn_test() -> None:
    """Cancel the actual handler while its independent owner is sending.
    Neither the client handler nor its cancelled result future owns the turn."""
    from starlette.requests import Request

    wrong = []
    for status in (200, 500):
        started, answer = asyncio.Event(), asyncio.Event()
        calls, drained = [], []
        locks = {}
        base_ac, _ = _upstream(status=status)

        class Stream(_Stream):
            async def aiter_raw(self):
                drained.append(True)
                async for chunk in super().aiter_raw():
                    yield chunk

        class AC(base_ac):
            async def send(self, req, stream=False):
                if not turn_post(req):
                    return await super().send(req, stream=stream)
                started.set()
                await answer.wait()
                return Stream(status)

        router = letta_proxy.create_letta_proxy_router(
            lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
            "http://up.invalid", STEWARD_PW,
            agent_for_token=lambda t: AGENT if t == TOKEN else None,
            turn_taken=calls.append)
        endpoint = next(r.endpoint for r in router.routes
                        if r.path == "/v1/conversations/{cid}/messages")

        async def receive():
            return {"type": "http.request", "body": BODY, "more_body": False}

        request = Request({"type": "http", "method": "POST", "scheme": "http",
                           "path": "/v1/conversations/conv-noturn-a/messages",
                           "query_string": b"", "server": ("unit.invalid", 80),
                           "headers": [(b"authorization", f"Bearer {TOKEN}".encode())]},
                          receive)
        with mock.patch.object(letta_proxy.httpx, "AsyncClient", AC):
            before = asyncio.all_tasks()
            handler = asyncio.create_task(endpoint("conv-noturn-a", request))
            try:
                await asyncio.wait_for(started.wait(), 2)
                owners = [t for t in asyncio.all_tasks() - before
                          if t is not handler and not t.done()]
                handler.cancel()
                await asyncio.gather(handler, return_exceptions=True)
                answer.set()
                results = await asyncio.wait_for(
                    asyncio.gather(*owners, return_exceptions=True), 2)
            finally:
                answer.set()
                if not handler.done():
                    handler.cancel()
                await asyncio.gather(handler, return_exceptions=True)
        expected = [TOKEN] if status == 200 else []
        if not (calls == expected and drained == [True]
                and results == [None] and not locks[AGENT].locked()):
            wrong.append(f"HTTP {status}: calls={len(calls)} drained={len(drained)} "
                         f"owner_errors={[type(x).__name__ for x in results if x is not None]} "
                         f"lock_free={not locks[AGENT].locked()}")
    check("T05 a cancelled in-flight request cannot hide an accepted turn or "
          "stop its owner's drain; an error answer still counts zero",
          not wrong, "; ".join(wrong))


BEING = "noturn-check-01"
RUN_AGENT = "agent-noturn-cccc-1111-2222-333333333333"
STDERR_SENTINEL = "SENTINEL-noturn-stderr-text-never-logged"
CLEAN_NOTE = "Your Hands session completed"
NO_RUN_NOTE = "did not run"


class _Proc:
    def __init__(self, rc: int) -> None:
        self.rc, self.pid = rc, os.getpid()

    def wait(self, timeout=None):
        return self.rc


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


async def _monitor(server, being_config, root: Path, *, rc: int,
                   token: str | None, turns: int | None) -> dict:
    """One _hands_monitor run over temp files. `turns`: how many turns the door
    accepts for the run (None = the run was never registered for counting)."""
    run_id = "20261009T180000Z-0a0b0c0d"
    out, err = root / "stdout.log", root / "stderr.log"
    out.write_text("", encoding="utf-8")
    err.write_text(STDERR_SENTINEL + "\n", encoding="utf-8")
    written: dict = {}
    record = {"run_id": run_id, "being": BEING, "label": "", "status": "running",
              "started_at": "2026-10-09T18:00:00+00:00", "ended_at": None,
              "pid": os.getpid(), "proc_starttime": 1, "return_code": None,
              "stdout_bytes": 0, "stderr_bytes": 0, "direction_length": 4}
    counts = getattr(server, "_hands_run_turns", None)
    if token:
        server._hands_run_tokens[token] = RUN_AGENT
        if counts is not None and turns is not None:
            counts[token] = 0
            for _ in range(turns):
                server._hands_turn_taken(token)
    cap = _Capture()
    lg = logging.getLogger("hearth")
    lg.addHandler(cap)
    try:
        with mock.patch.object(being_config, "BEINGS_ROOT", root / "beings"), \
                mock.patch.object(server, "_write_hands_record",
                                  lambda b, rid, rec: written.update(rec)):
            await server._hands_monitor(BEING, run_id, _Proc(rc), out, err,
                                        record, token)
    finally:
        lg.removeHandler(cap)
    note = root / "beings" / BEING / "Memory" / "inbox" / f"hands_{run_id}.md"
    return {"record": written,
            "note": note.read_text(encoding="utf-8") if note.is_file() else "",
            "log": cap.lines,
            "token_left": bool(token) and token in server._hands_run_tokens,
            "count_left": bool(token) and counts is not None and token in counts}


async def run_monitor_owner_tests(server, being_config) -> None:
    """Real monitor + real proxy owner, with process exit crossing POST headers.
    Private files and mocked transport only; no server lifecycle is started."""
    from starlette.requests import Request

    wrong = []
    for case in ("after-monitor", "during-note", "lost-answer", "upstream-error",
                 "accepted-before-exit", "refused", "connect-failed"):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            started, answer = asyncio.Event(), asyncio.Event()
            locks, written, accepted, drained = {}, {}, [], []
            server._hands_run_tokens[TOKEN] = AGENT
            server._hands_run_turns[TOKEN] = 0
            base_ac, _ = _upstream()

            class Stream(_Stream):
                async def aiter_raw(self):
                    drained.append(True)
                    async for chunk in super().aiter_raw():
                        yield chunk

            class AC(base_ac):
                async def send(self, req, stream=False):
                    if not turn_post(req):
                        return await super().send(req, stream=stream)
                    started.set()
                    await answer.wait()
                    if case == "lost-answer":
                        raise httpx.ReadTimeout("synthetic lost answer")
                    if case == "connect-failed":
                        raise httpx.ConnectError("synthetic never connected")
                    return Stream(403 if case == "refused" else
                                  500 if case == "upstream-error" else 200)

            def taken(token):
                server._hands_turn_taken(token)
                accepted.append(server._hands_run_turns.get(token))

            kwargs = dict(agent_for_token=server._hands_run_tokens.get,
                          turn_taken=taken)
            if "turn_outcome" in inspect.signature(letta_proxy.create_letta_proxy_router).parameters:
                kwargs["turn_outcome"] = server._hands_turn_outcome
            router = letta_proxy.create_letta_proxy_router(
                lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
                "http://up.invalid", STEWARD_PW, **kwargs)
            endpoint = next(r.endpoint for r in router.routes
                            if r.path == "/v1/conversations/{cid}/messages")

            async def receive():
                return {"type": "http.request", "body": BODY, "more_body": False}

            request = Request({"type": "http", "method": "POST", "scheme": "http",
                               "path": "/v1/conversations/conv-noturn-a/messages",
                               "query_string": b"", "server": ("unit.invalid", 80),
                               "headers": [(b"authorization", f"Bearer {TOKEN}".encode())]}, receive)
            out, err = root / "stdout.log", root / "stderr.log"
            out.write_text("")
            err.write_text(STDERR_SENTINEL)
            record = {"run_id": "monitor-owner-check", "status": "running"}

            # The real note still writes private fixture files. Deterministically
            # release the POST inside the note's to_thread await for the second race.
            async def thread(fn, *args, **kw):
                if fn is server._write_hands_inbox_note:
                    if TOKEN in server._hands_run_tokens:
                        wrong.append(f"{case}: authorization retained during note")
                    if case == "during-note":
                        answer.set()
                        await asyncio.gather(*owners)
                return fn(*args, **kw)

            with mock.patch.object(letta_proxy.httpx, "AsyncClient", AC), \
                    mock.patch.object(being_config, "BEINGS_ROOT", root / "beings"), \
                    mock.patch.object(server, "_write_hands_record",
                                      lambda b, rid, rec: written.update(rec)), \
                    mock.patch.object(asyncio, "to_thread", thread):
                before = asyncio.all_tasks()
                handler = asyncio.create_task(endpoint("conv-noturn-a", request))
                await asyncio.wait_for(started.wait(), 2)
                owners = [t for t in asyncio.all_tasks() - before
                          if t is not handler and not t.done()]
                handler.cancel()
                await asyncio.gather(handler, return_exceptions=True)
                if case in ("lost-answer", "upstream-error", "accepted-before-exit",
                            "refused", "connect-failed"):
                    answer.set()
                    await asyncio.gather(*owners)
                await server._hands_monitor(BEING, "monitor-owner-check", _Proc(0),
                                            out, err, record, TOKEN)
                answer.set()
                results = await asyncio.gather(*owners, return_exceptions=True)

            note = (root / "beings" / BEING / "Memory" / "inbox" /
                    "hands_monitor-owner-check.md").read_text()
            definite_zero = case in ("refused", "connect-failed")
            known_acceptance = case == "accepted-before-exit"
            expected_status = "no_turn" if definite_zero else "exited" if known_acceptance else "error"
            expected_turns = 0 if definite_zero else 1 if known_acceptance else None
            counts_left = TOKEN in server._hands_run_turns
            pending_left = TOKEN in getattr(server, "_hands_run_pending", {})
            unknown_left = TOKEN in getattr(server, "_hands_run_unknown", set())
            good = (written.get("status") == expected_status
                    and written.get("turns") == expected_turns
                    and not locks[AGENT].locked() and results == [None]
                    and not counts_left and not pending_left and not unknown_left
                    and TOKEN not in server._hands_run_tokens)
            if not definite_zero and not known_acceptance:
                good = good and "could not be confirmed" in note and NO_RUN_NOTE not in note
            if case in ("after-monitor", "during-note"):
                good = good and accepted == [1] and drained == [True]
            if not good:
                wrong.append(f"{case}: status={written.get('status')} turns={written.get('turns')} "
                             f"accepted={accepted} drained={len(drained)} "
                             f"left={counts_left}/{pending_left}/{unknown_left} "
                             f"unknown_note={'could not be confirmed' in note}")
    check("M13 monitor exit before headers or during note persistence stays unknown; "
          "late acceptance counts after revocation; lost answers stay unknown; "
          "refused or never-connected requests prove zero", not wrong, "; ".join(wrong))


async def run_expired_preflight_test(server) -> None:
    """Body reading may yield after the initial authorization check."""
    from starlette.requests import Request

    locks = {}
    server._hands_run_tokens[TOKEN] = AGENT
    ac, sent = _upstream()
    router = letta_proxy.create_letta_proxy_router(
        lambda aid: locks.setdefault(aid, asyncio.Lock()), lambda s: s,
        "http://up.invalid", STEWARD_PW,
        agent_for_token=server._hands_run_tokens.get)
    endpoint = next(r.endpoint for r in router.routes
                    if r.path == "/v1/conversations/{cid}/messages")

    async def receive():
        server._hands_run_tokens.pop(TOKEN, None)
        return {"type": "http.request", "body": BODY, "more_body": False}

    request = Request({"type": "http", "method": "POST", "scheme": "http",
                       "path": "/v1/conversations/conv-noturn-a/messages",
                       "query_string": b"", "server": ("unit.invalid", 80),
                       "headers": [(b"authorization", f"Bearer {TOKEN}".encode())]}, receive)
    with mock.patch.object(letta_proxy.httpx, "AsyncClient", ac):
        response = await endpoint("conv-noturn-a", request)
        if hasattr(response, "body_iterator"):
            async for _chunk in response.body_iterator:
                pass
    check("M14 authorization revoked during body reading cannot create an uncounted owner",
          response.status_code == 403 and sent["n"] == 0,
          f"status={response.status_code} dispatched={sent['n']}")


async def run_server_tests() -> None:
    import server  # noqa: E402 — lazy Letta client; offline-safe import
    import being_config  # noqa: E402
    import manage_router  # noqa: E402

    await run_monitor_owner_tests(server, being_config)
    await run_expired_preflight_test(server)

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "beings" / BEING / "Memory").mkdir(parents=True)

        none = await _monitor(server, being_config, root, rc=0, token="tok-m01",
                              turns=0)
        rec = none["record"]
        check("M01 zero turns, return code 0 -> status no_turn (turns 0, the "
              "return code and byte counts kept); the note says Hands did not run",
              rec.get("status") == "no_turn" and rec.get("turns") == 0
              and rec.get("return_code") == 0
              and rec.get("stderr_bytes") == len(STDERR_SENTINEL) + 1
              and NO_RUN_NOTE in none["note"] and CLEAN_NOTE not in none["note"],
              f"status={rec.get('status')} turns={rec.get('turns')} "
              f"rc={rec.get('return_code')} note_says_no_run="
              f"{NO_RUN_NOTE in none['note']} note_says_completed="
              f"{CLEAN_NOTE in none['note']}")

        one = await _monitor(server, being_config, root, rc=0, token="tok-m02",
                             turns=1)
        rec = one["record"]
        check("M02 one accepted turn, return code 0 -> exited, turns 1; the "
              "clean note",
              rec.get("status") == "exited" and rec.get("turns") == 1
              and CLEAN_NOTE in one["note"] and NO_RUN_NOTE not in one["note"],
              f"status={rec.get('status')} turns={rec.get('turns')}")

        failed = await _monitor(server, being_config, root, rc=1,
                                token="tok-m03a", turns=2)
        dead = await _monitor(server, being_config, root, rc=1,
                              token="tok-m03b", turns=0)
        check("M03 a non-zero return code: with a turn -> error; with no turn "
              "-> no_turn, the return code kept",
              failed["record"].get("status") == "error"
              and failed["record"].get("turns") == 2
              and dead["record"].get("status") == "no_turn"
              and dead["record"].get("return_code") == 1
              and NO_RUN_NOTE in dead["note"],
              f"with_turn={failed['record'].get('status')}/"
              f"{failed['record'].get('turns')} "
              f"no_turn={dead['record'].get('status')}/"
              f"{dead['record'].get('return_code')}")

        unknown_ok = await _monitor(server, being_config, root, rc=0, token=None,
                                    turns=None)
        unknown_bad = await _monitor(server, being_config, root, rc=3,
                                     token=None, turns=None)
        unregistered = await _monitor(server, being_config, root, rc=0,
                                      token="tok-m04", turns=None)
        check("M04 the count unknown (no token, or a run never registered) -> "
              "exited / error as before, turns null — never a false no_turn",
              unknown_ok["record"].get("status") == "exited"
              and unknown_bad["record"].get("status") == "error"
              and unregistered["record"].get("status") == "exited"
              and "turns" in unknown_ok["record"]
              and unknown_ok["record"].get("turns") is None
              and unregistered["record"].get("turns") is None
              and CLEAN_NOTE in unknown_ok["note"],
              f"ok={unknown_ok['record'].get('status')} "
              f"bad={unknown_bad['record'].get('status')} "
              f"unregistered={unregistered['record'].get('status')} "
              f"turns_key={'turns' in unknown_ok['record']}")

        said = [ln for ln in none["log"] if "no turn" in ln.lower()]
        leaked = [ln for r in (none, one, failed, dead) for ln in r["log"]
                  if STDERR_SENTINEL in ln or RUN_AGENT in ln or "tok-m0" in ln]
        check("M05 the no-turn log line carries lengths only (no stderr text, "
              "no agent id, no token); the run's count and token are dropped",
              len(said) == 1 and "stderr_bytes=" in said[0] and not leaked
              and not any(r["token_left"] or r["count_left"]
                          for r in (none, one, failed, dead)),
              f"lines={len(said)} leaked={len(leaked)} "
              f"left={[(r['token_left'], r['count_left']) for r in (none, one)]}")

        # M06 — the launch registers the count beside the token, and its
        # leak-proof finally drops both when the launch fails.
        counts = getattr(server, "_hands_run_turns", None)
        seen: dict = {}

        class _Stdin:
            def write(self, b):
                return len(b)

            def close(self):
                pass

        class _Launched:
            pid = os.getpid()
            stdin = _Stdin()

            def poll(self):
                return None

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        def popen(argv, **kwargs):
            token = (kwargs.get("env") or {}).get("HEARTH_HANDS_TOKEN")
            seen["argv"] = list(argv)
            seen["count_at_spawn"] = (counts.get(token) if counts is not None
                                      else "no count kept")
            return _Launched()

        async def noop_monitor(*a, **k):
            return

        def patches(stack, write_fn):
            # The operator now checks the cross-process lease before spawning.
            # This fixture has no day and must never probe the live lease folder.
            stack.enter_context(mock.patch.object(server.oc, "lease_busy", lambda b: False))
            for name, value in (
                    ("_hands_resolve_manifest",
                     lambda b: ({"agent_id": RUN_AGENT}, True)),
                    ("_hands_eligibility", lambda cfg, isp: (True, "active")),
                    ("hands_enabled", lambda cfg: (True, "default")),
                    ("hands_preflight", lambda b: {}),
                    ("hands_preflight_ok", lambda pf: True),
                    ("read_hands_control", lambda b: {}),
                    ("_write_hands_record", write_fn),
                    ("hands_runs_dir", lambda b: root / "runs" / b),
                    ("_hands_monitor", noop_monitor)):
                stack.enter_context(mock.patch.object(server, name, value))
            stack.enter_context(mock.patch.object(
                server.subprocess, "Popen", popen))

        server._hands_run_tokens.clear()
        if counts is not None:
            counts.clear()
        with ExitStack() as stack:
            patches(stack, lambda b, rid, rec: None)
            res = await server._launch_hands(BEING, direction="go", label="")
        registered = (counts is not None and len(counts) == 1
                      and set(counts) == set(server._hands_run_tokens))
        server._hands_run_tokens.clear()
        if counts is not None:
            counts.clear()

        def failing_write(b, rid, rec):
            raise ValueError("forced post-spawn failure")

        raised = False
        with ExitStack() as stack:
            patches(stack, failing_write)
            try:
                await server._launch_hands(BEING, direction="go", label="")
            except ValueError:
                raised = True
        check("M06 the launch registers the run's count (0) with its token "
              "before the spawn, and a failed launch drops both",
              bool(res.get("ok")) and seen.get("count_at_spawn") == 0
              and registered and raised and counts is not None and not counts
              and not server._hands_run_tokens,
              f"ok={res.get('ok')} count_at_spawn={seen.get('count_at_spawn')!r} "
              f"registered={registered} raised={raised} "
              f"left={len(counts) if counts is not None else 'n/a'}")

        # M07 — the wiring, and an unknown token.
        source = (REPO / "server.py").read_text(encoding="utf-8")
        wired = "turn_taken=_hands_turn_taken" in source
        ignored = False
        if counts is not None:
            counts.clear()
            server._hands_turn_taken("tok-never-registered")
            ignored = not counts
        check("M07 server wires the door's hook to the run counts "
              "(turn_taken=_hands_turn_taken); an unknown token is ignored, "
              "never stored", wired and ignored,
              f"wired={wired} unknown_ignored={ignored}")

        # M08 — /api/hands/status.
        control = {"run_id": "20261009T180000Z-0a0b0c0d", "label": "",
                   "status": "no_turn", "started_at": "2026-10-09T18:00:00+00:00",
                   "ended_at": "2026-10-09T18:00:03+00:00", "return_code": 0,
                   "stdout_bytes": 0, "stderr_bytes": 240, "turns": 0}
        with ExitStack() as stack:
            for name, value in (
                    ("_hands_resolve_manifest",
                     lambda b: ({"agent_id": RUN_AGENT}, True)),
                    ("_hands_eligibility", lambda cfg, isp: (True, "active")),
                    ("hands_enabled", lambda cfg: (True, "default")),
                    ("hands_preflight", lambda b: {}),
                    ("hands_preflight_ok", lambda pf: True),
                    ("read_hands_control", lambda b: dict(control)),
                    ("hands_active_from_control", lambda c: False),
                    ("hands_is_stale", lambda c: False)):
                stack.enter_context(mock.patch.object(server, name, value))
            status = await server.hands_status(BEING)
        last = status.get("last_run") or {}
        check("M08 /api/hands/status last_run carries status no_turn and turns 0",
              last.get("status") == "no_turn" and last.get("turns") == 0
              and RUN_AGENT not in json.dumps(status),
              f"status={last.get('status')} turns={last.get('turns')!r}")

        # M09 — the Well-Being Center route and its card.
        probes_root = root / "probes"
        probes_root.mkdir()
        (probes_root / f"{BEING}.yaml").write_text(
            f"name: {BEING}\nagent_id: {RUN_AGENT}\nstatus: live\n", "utf-8")
        hands = root / "beings" / BEING / "Hands"
        hands.mkdir(parents=True)
        (hands / "hands_control.json").write_text(json.dumps(control), "utf-8")

        def no_scaffold(name):
            raise FileNotFoundError(name)

        with mock.patch.object(manage_router.being_config, "load", no_scaffold), \
                mock.patch.object(manage_router, "_hands_proxy_reachable",
                                  lambda *a, **k: True):
            app = FastAPI()
            app.include_router(manage_router.create_manage_router(
                client=None, beings_root=root / "beings",
                probes_root=probes_root), prefix="/api/manage")
            r = TestClient(app).get(f"/api/manage/agents/{BEING}/hands/state")
        state_last = (r.json().get("last_run") or {}) if r.status_code == 200 else {}
        card = (REPO / "being-manager.html").read_text(encoding="utf-8")
        check("M09 the Well-Being Center's hands/state last_run carries "
              "no_turn and turns, and its Hands card renders a plain "
              "'did not run' line and the turn count",
              r.status_code == 200 and state_last.get("status") == "no_turn"
              and state_last.get("turns") == 0 and RUN_AGENT not in r.text
              and "lr.status === 'no_turn'" in card
              and "Hands did not run" in card and "lr.turns" in card,
              f"http={r.status_code} status={state_last.get('status')} "
              f"turns={state_last.get('turns')!r} "
              f"card={'Hands did not run' in card}")

        # M10 — the harness launches what the Hearth launches.
        import probe_hands_startup_harness as harness
        argv = seen.get("argv", [])
        tail = argv[argv.index("--") + 1:] if "--" in argv else []
        check("M10 the start-up harness uses the launch's own argv and timeout",
              tail == [str(harness.LETTA_CODE_BIN), *harness.LETTA_CODE_ARGV]
              and str(harness.CAGE_TIMEOUT) == argv[argv.index("--timeout") + 1]
              and server.HANDS_LETTA_CODE_BIN == harness.LETTA_CODE_BIN,
              f"server_tail={tail} harness={harness.LETTA_CODE_ARGV}")

        page = (REPO / "orientation" / "templates" / "05_hands.md").read_text(
            encoding="utf-8")
        check("M11 the being's own Hands page says the note can say Hands did "
              "not run", "did not run" in page,
              "orientation/templates/05_hands.md does not say it")
        claims = ("made nothing", "changed nothing", "made and changed nothing",
                  "nothing new to look for")
        check("M12 no_turn notes and orientation do not promise that no files "
              "changed; the note directs the being to check its Chamber",
              not any(c in none["note"] or c in page for c in claims)
              and "Check your Chamber" in none["note"],
              f"untouched_claim={any(c in none['note'] or c in page for c in claims)} "
              f"check_chamber={'Check your Chamber' in none['note']}")


def main() -> int:
    print("Probe — a Hands run that took no turn is recorded as no_turn "
          "(hermetic units)")
    run_door_tests()
    asyncio.run(run_cancelled_turn_test())
    asyncio.run(run_server_tests())
    passed = sum(1 for _n, ok in _results if ok)
    print()
    if passed == len(_results):
        print(f"ALL {passed} CHECKS PASSED")
        return 0
    print(f"{passed}/{len(_results)} passed — {len(_results) - passed} FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
