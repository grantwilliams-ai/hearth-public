#!/usr/bin/env python3
"""Probe — BUG-57 / BUG-58: session + export secrets OFF subprocess argv.

Locks the contract that the Hearth never puts a being's agent_id or a session's
opening prompt on a subprocess argv (world-readable /proc/<pid>/cmdline — the
channel SEC-002 closed for Hands), and that /api/session/start refuses a session
whose schedule would only die at the runner's argv parse.

Hermetic: no live Letta, no real /mnt/vault, subprocess.Popen stubbed.

  A. export_chat_history.resolve_agent_id resolves the id INTERNALLY — from
     --agent-id, else beings/<being>.yaml, else (probe names only) the probe
     file; a real being with neither dies. (So the routes need not pass it.)
     HR-011: the YAML leg takes the TOP-LEVEL agent_id only — a nested one
     (e.g. under runtime:) never shadows it; a corrupt/non-mapping manifest
     dies rather than falling through to the probe file.
  B. run_session --prompt-stdin reads the opening prompt from stdin (never argv);
     with neither --prompt nor --prompt-stdin it dies.
  C. /api/session/start (Popen stub): the sentinel prompt is absent from argv,
     --prompt-stdin is present, and the prompt is written to the child's stdin.
  D. /api/session/start validation (BUG-58): a non-str / empty model -> 400
     BEFORE any launch; a '-'-prefixed prompt is accepted (stdin isn't argv).
  E. /api/export (Popen stub) + chat_history_export_apply carry no --agent-id.
  F. P2-S7: /api/export answers the export's FILE NAME and the room it landed in
     — never an absolute host path, not even inside the output tail — and runs
     under the being's turn lease (non-blocking: 409 while another surface
     holds it or a turn is unresolved, with the profile routes' words).
  G. P2-S7 fix round 1 (Codex M1): a request cancelled while its export is
     still running (a shutdown, a deadline) releases NOTHING early — the turn
     lease and the in-flight mark stay held until the export itself has ended.
  W. Closure audit 2026-10-09 ("WBC chat export lease"): the Well-Being
     Center's own "Export chat history" route (manage_router) runs under the
     being's turn lease too — taken non-blocking by the export's worker
     (holder "wbc-export"), handed down to the script (--lease-fd + pass_fds,
     the descriptor of the lease file itself) and held until the script is
     gone; 409 in plain words while another surface holds the being or a turn
     is unresolved, and the export never runs; lease and in-flight mark are
     let go after success, a failed script, a timeout and a failed launch; a
     lease that cannot be entered refuses (never a leaseless export); a
     lease-less construction still exports. The driven argv carries no
     --agent-id and the answer no host path.
  X. The same route, cancelled mid-export: the turn lease and the in-flight
     mark stay held until the export itself has ended, a second export
     meanwhile is refused ("already running") and starts no second script,
     and both are let go afterwards; an export that FAILS after its request
     is gone still lets go of both and leaves one bounded line (its type,
     never its text). (W3 pins that the export runs on its own thread.)

Run:  .venv/bin/python probes/probe_session_export_argv_units.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE / "fixtures"))

from hermetic_env import synthetic_env_files  # noqa: E402

import export_chat_history as ech  # noqa: E402
import run_session as rs  # noqa: E402
import being_config  # noqa: E402

# Importing server runs its .env.letta loader: serve it from the synthetic,
# exact-path fixture, so this probe neither needs nor reads the real file.
with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


SENT_PROMPT = "SENTINEL-PROMPT-do-not-put-on-argv"
SENT_INSTR = "SENTINEL-INSTRUCTIONS-do-not-put-on-argv"   # O3-08
SENT_AGENT = "agent-SENTINEL-do-not-put-on-argv"
SENT_NESTED = "agent-NESTED-SENTINEL-must-never-resolve"
SENT_QUOTED = "agent-QUOTED-SENTINEL-strip-me"


# ── A. export_chat_history.resolve_agent_id resolves internally ───────────────
def test_a() -> None:
    with tempfile.TemporaryDirectory() as td:
        beings = Path(td) / "beings"
        beings.mkdir(parents=True, exist_ok=True)
        (beings / "real-being.yaml").write_text(
            f"schema_version: 1\nstatus: prepared_home\nagent_id: {SENT_AGENT}\n",
            encoding="utf-8")
        probe_file = Path(td) / "probe_agent_id.txt"
        probe_file.write_text("agent-from-probe-file\n", encoding="utf-8")
        with mock.patch.object(ech, "BEINGS_ROOT", beings), \
                mock.patch.object(ech, "PROBE_ID_FILE", probe_file):
            check("A --agent-id equal to the manifest's is accepted",
                  ech.resolve_agent_id(SENT_AGENT, "real-being") == SENT_AGENT)
            check("A --agent-id wins when the being has no manifest",
                  ech.resolve_agent_id("agent-cli", "no-manifest-being")
                  == "agent-cli")
            try:
                with mock.patch.object(sys, "stderr", io.StringIO()):
                    ech.resolve_agent_id("agent-cli", "real-being")
                refused = False
            except SystemExit:
                refused = True
            check("A --agent-id that disagrees with the manifest is refused (K-S3)",
                  refused)
            check("A being-YAML agent_id resolved with NO --agent-id",
                  ech.resolve_agent_id(None, "real-being") == SENT_AGENT)
            check("A hearth-probe-* name falls back to the probe file",
                  ech.resolve_agent_id(None, "hearth-probe-x")
                  == "agent-from-probe-file")
            try:
                with mock.patch.object(sys, "stderr", io.StringIO()):
                    ech.resolve_agent_id(None, "ghost-being")
                died = False
            except SystemExit:
                died = True
            check("A real being with no --agent-id and no YAML DIES (no stale id)",
                  died, "must refuse rather than guess an agent id")

            # ── HR-011: only the TOP-LEVEL agent_id resolves; a corrupt ──────
            # manifest fails closed (never the probe-file fallthrough).
            (beings / "nested-first.yaml").write_text(
                "schema_version: 1\n"
                "runtime:\n"
                f"  agent_id: {SENT_NESTED}\n"
                "status: prepared_home\n"
                f"agent_id: {SENT_AGENT}\n", encoding="utf-8")
            (beings / "nested-only.yaml").write_text(
                "schema_version: 1\n"
                "status: prepared_home\n"
                "runtime:\n"
                f"  agent_id: {SENT_NESTED}\n", encoding="utf-8")
            (beings / "nested-after.yaml").write_text(
                "schema_version: 1\n"
                f"agent_id: {SENT_AGENT}\n"
                "runtime:\n"
                f"  agent_id: {SENT_NESTED}\n", encoding="utf-8")
            (beings / "hearth-probe-badyaml.yaml").write_text(
                'agent_id: [unclosed\nnext: "who\n', encoding="utf-8")
            (beings / "hearth-probe-listdoc.yaml").write_text(
                "- one\n- two\n", encoding="utf-8")
            (beings / "quoted-id.yaml").write_text(
                "schema_version: 1\n"
                f'agent_id: "  {SENT_QUOTED}  "\n', encoding="utf-8")

            def _dies(being: str) -> bool:
                try:
                    ech.resolve_agent_id(None, being)
                    return False
                except SystemExit:
                    return True

            stdout_cap = io.StringIO()
            with mock.patch.object(sys, "stdout", stdout_cap), \
                    mock.patch.object(sys, "stderr", io.StringIO()):
                got_nested_first = ech.resolve_agent_id(None, "nested-first")
                nested_only_died = _dies("nested-only")
                got_nested_after = ech.resolve_agent_id(None, "nested-after")
                malformed_died = _dies("hearth-probe-badyaml")
                listdoc_died = _dies("hearth-probe-listdoc")
                got_quoted = ech.resolve_agent_id(None, "quoted-id")
            check("A HR-011 nested agent_id BEFORE top-level: top-level wins",
                  got_nested_first == SENT_AGENT,
                  "the nested (runtime:) id shadowed the top-level one")
            check("A HR-011 ONLY a nested agent_id, real-being name -> DIES",
                  nested_only_died,
                  "a depth-blind parse resolved a nested id instead of dying")
            check("A HR-011 nested agent_id AFTER top-level: top-level wins",
                  got_nested_after == SENT_AGENT,
                  "the nested (runtime:) id shadowed the top-level one")
            check("A HR-011 malformed YAML -> DIES (no probe-file fallthrough)",
                  malformed_died,
                  "a corrupt manifest must fail closed, not resolve anything")
            check("A HR-011 non-mapping YAML doc -> DIES (no probe-file "
                  "fallthrough)", listdoc_died,
                  "a non-mapping manifest must fail closed, not resolve anything")
            check("A HR-011 quoted top-level agent_id is stripped",
                  got_quoted == SENT_QUOTED,
                  "quoted value must strip to the bare id")
            check("A HR-011 resolve path printed no sentinel id on stdout",
                  SENT_AGENT not in stdout_cap.getvalue()
                  and SENT_NESTED not in stdout_cap.getvalue()
                  and SENT_QUOTED not in stdout_cap.getvalue(),
                  "agent ids must not reach stdout (AGENTS.md §2.1)")


# ── B. run_session --prompt-stdin reads the prompt from stdin ─────────────────
def test_b() -> None:
    captured: dict = {}

    def _fake_preflight(client, being, schedule, prompt, dry_run,
                        session_id=None):
        captured["prompt"] = prompt
        captured["session_id"] = session_id  # GPT-NEW-004: threaded from argv
        return {"agent_id": "a", "session_id": session_id or "s",
                "started_at": "t", "last_updated": "u"}

    argv = ["--being", "probe-runsess",
            "--schedule", '[{"model":"m","turns":1}]', "--prompt-stdin"]
    with mock.patch.object(rs, "preflight", _fake_preflight), \
            mock.patch.object(rs, "run_session", lambda *a, **k: None), \
            mock.patch.object(rs, "make_client", lambda: None), \
            mock.patch.object(rs, "capability_gate", lambda *a, **k: None), \
            mock.patch.object(being_config, "load",
                              lambda b: {"status": "active", "agent_id": "a"}), \
            mock.patch.object(sys, "stdin", io.StringIO(SENT_PROMPT)):
        rs.main(argv)
    check("B run_session --prompt-stdin feeds the stdin prompt to preflight",
          captured.get("prompt") == SENT_PROMPT,
          f"prompt={captured.get('prompt')!r}")

    # neither --prompt nor --prompt-stdin -> die
    with mock.patch.object(sys, "stderr", io.StringIO()):
        try:
            rs.main(["--being", "x", "--schedule", '[{"model":"m","turns":1}]'])
            died = False
        except SystemExit:
            died = True
    check("B neither --prompt nor --prompt-stdin -> dies", died)


# ── server-route harness (no lifespan: TestClient without a context manager) ──
class _FakeStdin:
    def __init__(self):
        self.buf = b""
        self.closed = False

    def write(self, b):
        self.buf += b
        return len(b)

    def close(self):
        self.closed = True


class _FakeProc:
    def __init__(self, argv, stdin_mode):
        self.argv = argv
        self.pid = 4242
        self.stdin = _FakeStdin() if stdin_mode == subprocess.PIPE else None

    def poll(self):
        return None


def _server_route(method: str, path: str, body: dict, cap: dict):
    def _fake_popen(argv, stdout=None, stderr=None, stdin=None,
                    start_new_session=None, **kw):
        p = _FakeProc(list(argv), stdin)
        cap["argv"] = list(argv)
        cap["proc"] = p
        return p

    def _fake_run(argv, **kw):
        cap["argv"] = list(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with tempfile.TemporaryDirectory() as td:
        beings = Path(td) / "beings"
        (beings / "anya" / "Memory").mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {        # P2-O5's store read: a tmp store
                "HEARTH_TURN_STORE": str(Path(td) / "state" / "turns.sqlite3")}), \
                mock.patch.object(being_config, "BEINGS_ROOT", beings), \
                mock.patch.object(
                    being_config, "load",
                    lambda b: {"status": "active", "agent_id": SENT_AGENT}), \
                mock.patch.object(being_config, "capability",
                                  lambda b, cap_, default=False: True), \
                mock.patch.object(server.oc, "lease_busy", lambda b: False), \
                mock.patch.object(server.oc, "turn_lease",     # P2-S7: export
                                  lambda *a, **k: contextlib.nullcontext()), \
                mock.patch.object(server, "_session_schedule_hold",
                                  lambda *a, **k: None), \
                mock.patch.object(server.subprocess, "Popen", _fake_popen), \
                mock.patch.object(server.subprocess, "run", _fake_run):
            client = TestClient(server.app)   # no `with` -> no lifespan startup
            return client.request(method, path, json=body)


# ── C. /api/session/start feeds the prompt on stdin, not argv ────────────────
def test_c() -> None:
    cap: dict = {}
    body = {"being": "anya",
            "schedule": [{"model": "ollama/qwen3:32b", "turns": 2,
                          "instructions": SENT_INSTR}],
            "opening_prompt": SENT_PROMPT}
    resp = _server_route("POST", "/api/session/start", body, cap)
    argv = cap.get("argv", [])
    argv_str = " ".join(argv)
    proc = cap.get("proc")
    stdin_bytes = proc.stdin.buf if (proc and proc.stdin) else b""
    check("C session/start launches the runner (200)", resp.status_code == 200,
          f"status={resp.status_code} body={resp.text[:150]}")
    check("C the sentinel prompt is ABSENT from argv",
          SENT_PROMPT not in argv_str, f"argv={argv}")
    check("C --launch-stdin is on argv; --prompt / --prompt-stdin / "
          "--schedule are not (O3-08)",
          "--launch-stdin" in argv and "--prompt" not in argv
          and "--prompt-stdin" not in argv and "--schedule" not in argv,
          f"argv={argv}")
    check("C no private instruction text rides argv (O3-08)",
          SENT_INSTR not in argv_str and "instructions" not in argv_str,
          f"argv={argv}")
    check("C the prompt is written to the child's stdin (then closed)",
          SENT_PROMPT.encode() in stdin_bytes
          and (proc.stdin.closed if proc and proc.stdin else False),
          f"stdin={stdin_bytes[:60]!r}")
    import io
    import run_session
    try:
        got_sched, got_prompt = run_session.read_launch_stdin(
            io.BytesIO(stdin_bytes))
    except SystemExit:
        got_sched, got_prompt = None, None
    check("C what was written is exactly what the runner's --launch-stdin "
          "reads back: the schedule with its instructions, and the prompt",
          got_prompt == SENT_PROMPT and isinstance(got_sched, list)
          and len(got_sched) == 1
          and got_sched[0].get("instructions") == SENT_INSTR,
          f"sched={got_sched!r}"[:160])

    # O3-08: a payload the runner would refuse is refused by the route (400),
    # not answered "ok" for a Session that never starts.
    cap2: dict = {}
    big = dict(body, opening_prompt="x" * (1048576 + 10))
    resp2 = _server_route("POST", "/api/session/start", big, cap2)
    check("C an over-large schedule + prompt is a plain 400 and nothing is "
          "launched (O3-08)",
          resp2.status_code == 400 and "argv" not in cap2
          and "too large" in resp2.text,
          f"status={resp2.status_code} body={resp2.text[:120]}")


# ── D. /api/session/start validation (BUG-58) ────────────────────────────────
def test_d() -> None:
    for bad, label in (
        ({"model": 123, "turns": 2}, "non-str model"),
        ({"model": "  ", "turns": 2}, "empty/blank model"),
        ({"model": "m", "turns": True}, "bool turns"),
    ):
        cap: dict = {}
        resp = _server_route("POST", "/api/session/start",
                             {"being": "anya", "schedule": [bad],
                              "opening_prompt": "hi"}, cap)
        check(f"D session/start refuses {label} -> 400, no launch",
              resp.status_code == 400 and "argv" not in cap,
              f"status={resp.status_code} launched={'argv' in cap}")

    # a '-'-prefixed prompt is now harmless (stdin, not argv) -> accepted.
    cap2: dict = {}
    resp = _server_route("POST", "/api/session/start",
                         {"being": "anya",
                          "schedule": [{"model": "m", "turns": 1}],
                          "opening_prompt": "--force -rf danger"}, cap2)
    check("D a '-'-prefixed opening_prompt is accepted (fed on stdin) -> 200",
          resp.status_code == 200
          and "--force -rf danger" not in " ".join(cap2.get("argv", [])),
          f"status={resp.status_code}")


# ── E. /api/export + chat_history_export_apply carry no --agent-id ───────────
def test_e() -> None:
    cap: dict = {}
    body = {"mode": "full", "write_policy": "snapshot"}
    _server_route("POST", "/api/export/anya", body, cap)
    argv = cap.get("argv", [])
    # (the route may 500 on the stubbed export's missing output file — irrelevant
    # to the argv contract, which is all this asserts.)
    check("E /api/export invokes the export script and passes NO --agent-id",
          argv and "export_chat_history.py" in " ".join(argv)
          and "--agent-id" not in argv and SENT_AGENT not in " ".join(argv),
          f"argv={argv}")

    # chat_history_export_apply (manage_router) — source contract: its export
    # subprocess argv carries no --agent-id (driving it needs the snapshot gate).
    mr_src = (REPO / "scripts" / "manage_router.py").read_text(encoding="utf-8")
    run_idx = mr_src.find('"--being", name,')
    argv_region = mr_src[run_idx: run_idx + 200] if run_idx >= 0 else ""
    check("E chat_history_export_apply export argv carries no --agent-id",
          run_idx >= 0 and "--all" in argv_region
          and "--agent-id" not in argv_region,
          f"argv_region={argv_region[:120]!r}")


# ── F. P2-S7: the export answers a file name + room, under the turn lease ────
def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _export_world(hold: str | None = None, long_tail: bool = False):
    """POST /api/export/anya (full) through the REAL turn lease (a tmp lease
    dir) and a tmp turn store. The export script is a stub that writes the
    archive and prints what the real script prints — the absolute archive
    path included. hold="lease": another surface holds the being's lease;
    hold="unresolved": an earlier turn of the being was left unresolved.
    long_tail: the output is long enough that the route's 1500-char tail cut
    lands in the MIDDLE of the first printed path."""
    import turn_lease
    from turn_store import TurnStore
    seen: dict = {}
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings = tmp / "beings"
        mem = beings / "anya" / "Memory"
        mem.mkdir(parents=True)
        store_path = tmp / "state" / "turns.sqlite3"
        if hold == "unresolved":
            store = TurnStore(store_path, stale_after_s=900)
            store.claim("anya", "implicit", "t-crashed", "h-crashed")
            store.mark_dispatched("anya", "implicit", "t-crashed",
                                  owner_pid=_dead_pid())

        def _fake_run(argv, **kw):
            seen["ran"] = True
            seen["lease_held_during"] = turn_lease.lease_busy("anya")
            target = mem.resolve() / argv[argv.index("--output") + 1]
            target.write_text("# archive\n", encoding="utf-8")
            out = (f"being:      'anya'\ntarget:     {target}\n\n[3] atomic write\n"
                   f"    wrote 10 bytes to {target}\n\nDone.\n")
            if long_tail:
                # The cut lands inside the tmp root's own name, so a trim made
                # before the room swap would leave "<half a dir>/beings/anya/…".
                tail = f"\n\n[3] atomic write\n    wrote 10 bytes to {target}\n\nDone.\n"
                cut = len(str(tmp.resolve())) // 2
                pad = 1500 + cut - len(str(target)) - len(tail)
                out = ("x" * 3000 + f"\ntarget:     {target}" + "y" * max(pad, 0)
                       + tail)
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", beings),
                    (being_config, "load",
                     lambda b: {"status": "active", "agent_id": SENT_AGENT}),
                    (server.oc, "turn_lease", turn_lease.turn_lease),
                    (turn_lease, "LEASES_DIR", tmp / "leases"),
                    (server.subprocess, "run", _fake_run)):
                st.enter_context(mock.patch.object(target, name, value))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            client = TestClient(server.app, raise_server_exceptions=False)
            if hold == "lease":
                with turn_lease.turn_lease("anya", "lounge"):
                    r = client.post("/api/export/anya", json={"mode": "full"})
            else:
                r = client.post("/api/export/anya", json={"mode": "full"})
            seen["free_after"] = not turn_lease.lease_busy("anya")
            seen["root"] = str(tmp)
    return r, seen


def test_f() -> None:
    r, seen = _export_world()
    try:
        data = r.json()
    except ValueError:
        data = {}
    name = "anya_Archive_FULL.md"
    check("F P2-S7 the export answers the file NAME and its room, never a host path",
          r.status_code == 200 and data.get("file_name") == name
          and data.get("room") == "Memory"
          and data.get("file_path") == f"Memory/{name}",
          f"status={r.status_code} body={r.text[:200]}")
    check("F P2-S7 no absolute host path anywhere in the answer (the output tail "
          "names the room instead)",
          seen["root"] not in r.text and "/mnt/" not in r.text
          and f"Memory/{name}" in str(data.get("stdout_tail", "")),
          f"tail={str(data.get('stdout_tail', ''))[-160:]!r}")
    check("F P2-S7 the export runs UNDER the being's turn lease, released after",
          seen.get("lease_held_during") is True and seen.get("free_after") is True,
          f"seen={ {k: v for k, v in seen.items() if k != 'root'} }")
    r, seen = _export_world(long_tail=True)
    tail = str((r.json() if r.status_code == 200 else {}).get("stdout_tail", ""))
    check("F P2-S7 a tail cut in the middle of the printed path leaves no "
          "fragment of the host path",
          r.status_code == 200 and len(tail) == 1500
          and Path(seen["root"]).name not in r.text
          and "beings/anya" not in r.text,
          f"status={r.status_code} head={tail[:80]!r}")

    for hold, words in (("lease", "being is busy; try again"),
                        ("unresolved", "being is recovering its previous answer "
                                       "after an interruption; nothing was changed")):
        r, seen = _export_world(hold=hold)
        try:
            detail = r.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        check(f"F P2-S7 export while {hold}: 409 with the profile routes' words, "
              "and the export never ran",
              r.status_code == 409 and detail == words and not seen.get("ran"),
              f"status={r.status_code} detail={detail!r} ran={seen.get('ran')}")


# ── G. P2-S7 fix round 1: cancelling the request never releases the export ───
def test_g() -> None:
    import asyncio
    import threading
    import turn_lease
    gate, started, ended = threading.Event(), threading.Event(), threading.Event()

    def _blocking_export(argv, cwd, timeout, pass_fds=()):   # fix round 2: + pass_fds
        started.set()                       # the export script is "running"
        gate.wait(15)
        ended.set()
        return 0, "Done.\n", ""

    async def scenario(tmp: Path) -> dict:
        out: dict = {}
        req = server.ExportRequest(mode="full")
        task = asyncio.create_task(server.export_chat_history("anya", req))
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        out["started"] = started.is_set()
        task.cancel()
        try:
            await task
            out["cancelled"] = False
        except asyncio.CancelledError:
            out["cancelled"] = True
        await asyncio.sleep(0.05)
        # The request is gone; the export is still running.
        out["lease_held"] = turn_lease.lease_busy("anya")
        try:
            with turn_lease.turn_lease("anya", "lounge"):
                out["second_acquired"] = True
        except turn_lease.LeaseBusy:
            out["second_acquired"] = False
        out["in_flight"] = "anya" in server._exports_in_flight
        try:
            await server.export_chat_history("anya", server.ExportRequest(mode="full"))
            out["second_export"] = "ran"
        except server.HTTPException as e:
            out["second_export"] = f"{e.status_code} {e.detail}"
        out["ended_before_gate"] = ended.is_set()
        gate.set()                          # the export ends
        for _ in range(500):
            if (not turn_lease.lease_busy("anya")
                    and "anya" not in server._exports_in_flight):
                break
            await asyncio.sleep(0.01)
        out["released_after_end"] = (not turn_lease.lease_busy("anya")
                                     and "anya" not in server._exports_in_flight)
        return out

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "beings" / "anya" / "Memory").mkdir(parents=True)
        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", tmp / "beings"),
                    (being_config, "load",
                     lambda b: {"status": "active", "agent_id": SENT_AGENT}),
                    (server.oc, "turn_lease", turn_lease.turn_lease),
                    (turn_lease, "LEASES_DIR", tmp / "leases"),
                    (server, "_run_export", _blocking_export)):
                st.enter_context(mock.patch.object(target, name, value))
            st.enter_context(mock.patch.dict(os.environ, {
                "HEARTH_TURN_STORE": str(tmp / "state" / "turns.sqlite3")}))
            try:
                out = asyncio.run(scenario(tmp))
            finally:
                gate.set()
    check("G P2-S7 fix: the request is cancelled while its export runs",
          out.get("started") and out.get("cancelled")
          and not out.get("ended_before_gate"), f"out={out}")
    check("G P2-S7 fix: after the cancel the turn lease is STILL held — a second "
          "acquisition is refused — and the in-flight mark is still set",
          out.get("lease_held") is True and out.get("second_acquired") is False
          and out.get("in_flight") is True, f"out={out}")
    check("G P2-S7 fix: a second export meanwhile meets 'export already running'",
          out.get("second_export") == "409 export already running for anya",
          f"second_export={out.get('second_export')!r}")
    check("G P2-S7 fix: both are let go once the export itself has ended",
          out.get("released_after_end") is True, f"out={out}")


# ── W. the WBC "Export chat history" route runs under the being's turn lease ──
WBC_ROUTE = "/api/manage/agents/anya/chat-history-export/apply"
WBC_BUSY = ("cannot export while anya is active (mid-turn, in a session, held by "
            "Orchestra, or mid Hands turn) — try again in a moment")
WBC_UNRESOLVED = ("cannot export while anya is paused after an interruption — "
                  "nothing was exported. This usually clears within a few minutes. "
                  "If it is still here after five minutes, send anya a message "
                  "in the Lounge to see what to do.")
WBC_RUNNING = "a chat-history export is already running for this being"


class _WbcLetta:
    """The manage router's Letta client: only the route's reachability read."""

    class _Agents:
        def retrieve(self, agent_id=None):
            return object()

    def __init__(self):
        self.agents = self._Agents()


@contextlib.contextmanager
def _wbc_world(*, lease="real", unresolved=False):
    """A manage router over a tmp home ("anya") with the REAL turn lease (a tmp
    lease dir) and a tmp turn store. lease="real": the bundle server.py
    injects, over the real lease functions; lease=None: a lease-less
    construction; any other value is used as the bundle. unresolved: an
    earlier turn of the being was left unresolved. Yields (app, router, tmp)."""
    import types
    import manage_router
    import turn_lease
    from fastapi import FastAPI
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings = tmp / "beings"
        (beings / "anya" / "Memory").mkdir(parents=True)
        store_path = tmp / "state" / "turns.sqlite3"
        if unresolved:
            from turn_store import TurnStore
            store = TurnStore(store_path, stale_after_s=900)
            store.claim("anya", "implicit", "t-crashed", "h-crashed")
            store.mark_dispatched("anya", "implicit", "t-crashed",
                                  owner_pid=_dead_pid())
        bundle = lease
        if lease == "real":
            bundle = types.SimpleNamespace(lease_busy=turn_lease.lease_busy,
                                           turn_lease=turn_lease.turn_lease,
                                           LeaseBusy=turn_lease.LeaseBusy)
        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", beings),
                    (being_config, "load",
                     lambda b: {"status": "active", "agent_id": SENT_AGENT}),
                    (turn_lease, "LEASES_DIR", tmp / "leases"),
                    (manage_router.render_orientation, "refresh_continuity",
                     lambda name: None)):
                st.enter_context(mock.patch.object(target, name, value))
            st.enter_context(mock.patch.dict(os.environ,
                                             {"HEARTH_TURN_STORE": str(store_path)}))
            router = manage_router.create_manage_router(
                client=_WbcLetta(), get_lock=None, lease=bundle,
                beings_root=beings, probes_root=tmp / "probes",
                backups_root=tmp / "backups")
            app = FastAPI()
            app.include_router(router, prefix="/api/manage")
            yield app, router, tmp


def _wbc_script(seen: dict, tmp: Path, *, rc: int = 0, error=None,
                started=None, gate=None, ended=None):
    """The export script as subprocess.run sees it: records what it was given
    and what held while it ran, then (unless told to fail) writes the archive
    and prints what the real script prints — the absolute path included."""
    import turn_lease

    def _run(argv, **kw):
        import threading
        seen["ran"] = seen.get("ran", 0) + 1
        seen["argv"] = list(argv)
        seen["pass_fds"] = tuple(kw.get("pass_fds") or ())
        seen["thread"] = threading.current_thread().name
        seen["lease_held_during"] = turn_lease.lease_busy("anya")
        lease_file = tmp / "leases" / "anya.lease"
        try:
            seen["holder"] = json.loads(lease_file.read_text() or "{}").get("holder")
        except (OSError, ValueError):
            seen["holder"] = None
        fd = None
        if "--lease-fd" in argv:
            fd = int(argv[argv.index("--lease-fd") + 1])
        try:
            st_fd, st_path = os.fstat(fd), os.stat(lease_file)
            seen["fd_is_lease"] = (fd in seen["pass_fds"] and (
                st_fd.st_dev, st_fd.st_ino) == (st_path.st_dev, st_path.st_ino))
        except (OSError, TypeError):
            seen["fd_is_lease"] = False
        if started is not None:
            started.set()
        if gate is not None:
            gate.wait(15)                  # a safety net: the case always sets it
        if ended is not None:
            ended.set()
        if error is not None:
            raise error
        target = tmp / "beings" / "anya" / "Memory" / argv[argv.index("--output") + 1]
        if rc == 0:
            target.write_text("# archive\n", encoding="utf-8")
        out = (f"being:      'anya'\ntarget:     {target}\n\n"
               f"[1] fetch messages from Letta\n    3 message(s) in range\n"
               f"    wrote 10 bytes to {target}\n\nDone.\n")
        return subprocess.CompletedProcess(
            argv, rc, stdout=out if rc == 0 else "",
            stderr="" if rc == 0 else "error: no messages found in range\n")
    return _run


def _wbc_post(*, hold: str | None = None, lease="real", **script):
    """POST the WBC export once. hold="lease": another surface holds the
    being's lease meanwhile; hold="unresolved": an earlier turn is unresolved.
    Returns (response, what the script saw, what was held afterwards)."""
    import manage_router
    import turn_lease
    seen: dict = {}
    with _wbc_world(lease=lease, unresolved=(hold == "unresolved")) as (app, _r, tmp):
        with mock.patch.object(manage_router.subprocess, "run",
                               _wbc_script(seen, tmp, **script)):
            client = TestClient(app, raise_server_exceptions=False)
            if hold == "lease":
                with turn_lease.turn_lease("anya", "lounge"):
                    r = client.post(WBC_ROUTE)
                    seen["foreign_hold_kept"] = turn_lease.lease_busy("anya")
            else:
                r = client.post(WBC_ROUTE)
        after = {"lease_free": not turn_lease.lease_busy("anya"),
                 "mark_clear": "anya" not in manage_router._chat_exports_in_flight,
                 "root": str(tmp)}
    return r, seen, after


def _body(r) -> dict:
    try:
        data = r.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def test_w() -> None:
    r, seen, after = _wbc_post()
    data = _body(r)
    argv = seen.get("argv", [])
    check("W1 the WBC export runs UNDER the being's turn lease (holder "
          "\"wbc-export\") and answers 201 with the archive's basename",
          r.status_code == 201 and data.get("status") == "ok"
          and str(data.get("archive_basename", "")).startswith("anya_Archive_FULL_")
          and data.get("message_count") == 3
          and seen.get("lease_held_during") is True
          and seen.get("holder") == "wbc-export",
          f"status={r.status_code} held={seen.get('lease_held_during')} "
          f"holder={seen.get('holder')!r} body={r.text[:160]}")
    check("W2 the held lease is handed DOWN to the script: --lease-fd names a "
          "descriptor passed in pass_fds, and it is the lease file itself",
          "--lease-fd" in argv and seen.get("fd_is_lease") is True,
          f"argv={argv[2:]} pass_fds={seen.get('pass_fds')} "
          f"fd_is_lease={seen.get('fd_is_lease')}")
    check("W3 afterwards the lease is free and the in-flight mark is cleared; "
          "the export ran on its OWN thread (never queued in the shared pool)",
          after["lease_free"] and after["mark_clear"]
          and seen.get("thread") == "hearth-chat-history-export",
          f"after={after} thread={seen.get('thread')!r}")
    check("W4 the driven argv carries no --agent-id (and no agent id), and the "
          "answer no host path and no agent id",
          bool(argv) and "export_chat_history.py" in " ".join(argv)
          and "--agent-id" not in argv and SENT_AGENT not in " ".join(argv)
          and after["root"] not in r.text and SENT_AGENT not in r.text,
          f"argv={argv[2:]} body={r.text[:160]}")

    for hold, words in (("lease", WBC_BUSY), ("unresolved", WBC_UNRESOLVED)):
        r, seen, after = _wbc_post(hold=hold)
        data = _body(r)
        check(f"W5 WBC export while {hold}: 409 in plain words (the sentence in "
              "`error`, which the page shows, and in `detail`), nothing "
              "exported, and the export script never ran",
              r.status_code == 409 and data.get("error") == words
              and data.get("detail") == words and data.get("status") == "refused"
              and data.get("exported") is False and not seen.get("ran")
              and after["mark_clear"]
              and (seen.get("foreign_hold_kept") is True if hold == "lease"
                   else after["lease_free"]),
              f"status={r.status_code} body={r.text[:200]} ran={seen.get('ran')} "
              f"after={after}")

    for what, script, status in (
            ("the script fails (exit 1)", {"rc": 1}, 422),
            ("the script times out",
             {"error": subprocess.TimeoutExpired(["export"], 600)}, 504),
            ("the script cannot be launched",
             {"error": FileNotFoundError("no such interpreter")}, 500)):
        r, seen, after = _wbc_post(**script)
        check(f"W6 when {what}: {status}, and the lease and the in-flight mark "
              "are let go all the same (it did run under the lease)",
              r.status_code == status and seen.get("lease_held_during") is True
              and after["lease_free"] and after["mark_clear"]
              and after["root"] not in r.text,
              f"status={r.status_code} held={seen.get('lease_held_during')} "
              f"after={after} body={r.text[:120]}")

    import types
    import turn_lease

    def _broken_lease(*a, **k):
        raise OSError("harness: lease infrastructure fault")

    broken = types.SimpleNamespace(lease_busy=lambda name: False,
                                   turn_lease=_broken_lease,
                                   LeaseBusy=turn_lease.LeaseBusy)
    r, seen, after = _wbc_post(lease=broken)
    check("W7 a lease that cannot be entered REFUSES the export (500, fixed "
          "words) — never a leaseless export; the in-flight mark is cleared",
          r.status_code == 500
          and _body(r).get("error") == "could not start chat-history export"
          and not seen.get("ran") and after["mark_clear"],
          f"status={r.status_code} body={r.text[:160]} ran={seen.get('ran')}")

    r, seen, after = _wbc_post(lease=None)
    check("W8 control: a lease-less construction still exports (201), with "
          "nothing to hand down",
          r.status_code == 201 and seen.get("ran") == 1
          and "--lease-fd" not in seen.get("argv", [])
          and seen.get("pass_fds") == () and after["mark_clear"],
          f"status={r.status_code} argv={seen.get('argv', [])[2:]}")


# ── X. the WBC export, cancelled mid-export, releases nothing early ──────────
def test_x() -> None:
    import asyncio
    import threading
    import manage_router
    import turn_lease
    gate, started, ended = threading.Event(), threading.Event(), threading.Event()
    seen: dict = {}

    async def scenario(router) -> dict:
        out: dict = {}
        endpoint = next(r.endpoint for r in router.routes
                        if getattr(r, "path", "").endswith(
                            "/chat-history-export/apply"))
        task = asyncio.create_task(endpoint("anya"))
        for _ in range(500):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        out["started"] = started.is_set()
        task.cancel()
        try:
            await task
            out["cancelled"] = False
        except asyncio.CancelledError:
            out["cancelled"] = True
        await asyncio.sleep(0.05)
        # The request is gone; the export is still running.
        out["lease_held"] = turn_lease.lease_busy("anya")
        try:
            with turn_lease.turn_lease("anya", "lounge"):
                out["second_acquired"] = True
        except turn_lease.LeaseBusy:
            out["second_acquired"] = False
        out["in_flight"] = "anya" in manage_router._chat_exports_in_flight
        # A second export meanwhile. (Unchanged, it is admitted and starts a
        # second script, which waits on the same gate: hence the bounded wait.)
        second = asyncio.create_task(endpoint("anya"))
        done, _pending = await asyncio.wait({second}, timeout=1.0)
        if done:
            try:
                resp = second.result()
                out["second_export"] = (resp.status_code,
                                        json.loads(resp.body).get("error"))
            except server.HTTPException as e:
                out["second_export"] = (e.status_code, e.detail)
        else:
            out["second_export"] = "admitted: a second export is running"
        out["scripts_started"] = seen.get("ran", 0)
        out["ended_before_gate"] = ended.is_set()
        gate.set()                          # the export ends
        if not done:
            with contextlib.suppress(BaseException):
                await second
        for _ in range(500):
            if (not turn_lease.lease_busy("anya")
                    and "anya" not in manage_router._chat_exports_in_flight):
                break
            await asyncio.sleep(0.01)
        out["released_after_end"] = (
            not turn_lease.lease_busy("anya")
            and "anya" not in manage_router._chat_exports_in_flight)
        return out

    with _wbc_world() as (_app, router, tmp):
        with mock.patch.object(manage_router.subprocess, "run",
                               _wbc_script(seen, tmp, started=started,
                                           gate=gate, ended=ended)):
            try:
                out = asyncio.run(scenario(router))
            finally:
                gate.set()
    check("X1 the WBC export's request is cancelled while its export runs",
          out.get("started") and out.get("cancelled")
          and not out.get("ended_before_gate"), f"out={out}")
    check("X2 after the cancel the turn lease is STILL held — a second "
          "acquisition is refused — and the in-flight mark is still set",
          out.get("lease_held") is True and out.get("second_acquired") is False
          and out.get("in_flight") is True, f"out={out}")
    check("X3 a second export meanwhile is refused 'already running' (in "
          "`error`, the words the page shows) and starts no second script",
          out.get("second_export") == (409, WBC_RUNNING)
          and out.get("scripts_started") == 1,
          f"second_export={out.get('second_export')!r} "
          f"scripts_started={out.get('scripts_started')}")
    check("X4 both are let go once the export itself has ended",
          out.get("released_after_end") is True, f"out={out}")

    # X5 — an export that FAILS after its request is gone is still on record.
    import logging
    sentinel = "SENTINEL-X5-private-failure-words"
    gate5, started5 = threading.Event(), threading.Event()
    seen5: dict = {}
    lines: list[tuple[int, str]] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            lines.append((record.levelno, record.getMessage()))

    async def abandoned(router) -> dict:
        res: dict = {}
        endpoint = next(r.endpoint for r in router.routes
                        if getattr(r, "path", "").endswith(
                            "/chat-history-export/apply"))
        task = asyncio.create_task(endpoint("anya"))
        for _ in range(500):
            if started5.is_set():
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        res["held_after_cancel"] = turn_lease.lease_busy("anya")
        gate5.set()                         # the script now fails
        for _ in range(500):
            if (not turn_lease.lease_busy("anya")
                    and "anya" not in manage_router._chat_exports_in_flight):
                break
            await asyncio.sleep(0.01)
        res["released"] = (not turn_lease.lease_busy("anya")
                           and "anya" not in manage_router._chat_exports_in_flight)
        await asyncio.sleep(0.05)           # the job's result reaches the loop
        return res

    cap, lg = _Capture(level=logging.DEBUG), logging.getLogger("hearth.manage")
    old_level = lg.level
    lg.addHandler(cap)
    lg.setLevel(logging.DEBUG)
    try:
        with _wbc_world() as (_app, router, tmp):
            with mock.patch.object(manage_router.subprocess, "run",
                                   _wbc_script(seen5, tmp, started=started5,
                                               gate=gate5,
                                               error=OSError(sentinel))):
                try:
                    res = asyncio.run(abandoned(router))
                finally:
                    gate5.set()
    finally:
        lg.removeHandler(cap)
        lg.setLevel(old_level)
    errors = [m for lvl, m in lines if lvl >= logging.ERROR]
    check("X5 an export that FAILS after its request is gone still lets go of "
          "the lease and the mark, and leaves ONE bounded line naming its type "
          "— never its text",
          res.get("held_after_cancel") is True and res.get("released") is True
          and len(errors) == 1 and "type=OSError" in errors[0]
          and "stage=chat-history-export" in errors[0]
          and not any(sentinel in m for _lvl, m in lines),
          f"res={res} errors={errors!r}")


def main() -> int:
    check("H server was imported against the synthetic .env.letta (the real "
          "file never read)", _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked,
          f"served={_ENV_FIXTURE.served} blocked={_ENV_FIXTURE.blocked}")
    for fn in (test_a, test_b, test_c, test_d, test_e, test_f, test_g,
               test_w, test_x):
        try:
            fn()
        except (Exception, SystemExit) as e:  # a crash/exit IS a failure; go on
            check(f"{fn.__name__} raised {type(e).__name__}", False, str(e)[:120])
    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
