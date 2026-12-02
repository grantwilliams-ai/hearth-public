#!/usr/bin/env python3
"""Probe — the REAL Letta Code client starts a Hands run and takes a turn (hermetic).

The 2026-10-09 dress rehearsal made the first live Hands run since June. It took
no turn: the caged client asked the door to CREATE an agent, was refused, and
exited 0 without a word. This harness is how that was reproduced and is the
standing proof that a Hands run starts:

    the real client        @letta-ai/letta-code 0.25.11 (node), the launch's own
                           argv, the prompt on stdin
      -> the real cage     scripts/hands_cage.py (bubblewrap), unless --via direct
      -> the real door     letta_proxy.create_letta_proxy_router, served on a
                           loopback port, its run token registered the way
                           server.py registers one
      -> a MOCK Letta      probes/fixtures/letta_code_mock_letta.py

Nothing live is touched and nothing can be. The WHOLE harness — mock, door, cage
and client — runs inside one bubblewrap sandbox with a private network namespace
(`--unshare-all`): its only interface is its own loopback. Before it listens on
anything, the inner process proves it — the live door (8096), the live Hearth
(8094), live Letta (8283), Ollama (11434) and two outside addresses must all be
unreachable and a public name must not resolve — and refuses to run otherwise.
The sandbox binds /usr /bin /lib /lib64 /etc, the Letta Code install, this
repo's probes/, scripts/ and the two door modules, and its own scratch folder:
never the repo's env file, the vault, or a being's home. The cage's fixed beings
root (/mnt/vault/beings) is, inside the sandbox, a synthetic folder made for the
run.

Usage:
    python probes/probe_hands_startup_harness.py            # the checks (suite)
    python probes/probe_hands_startup_harness.py --cage-file F --door-file F
                                    # the checks, against another cage or door
                                    # (a copy from an earlier commit: the red half)
    python probes/probe_hands_startup_harness.py --explore  # one run, printed
        [--via cage|direct] [--agent-delivery env|argv|settings]
        [--door-file F] [--cage-file F] [--model H] [--max-tokens N]
        [--parallel-tool-calls true|false|null] [--tag T]... [--env K=V]...
        [--home-file REL=TEXT]... [--chamber-file REL=TEXT]...
        [--conversation-status N] [--tool-step [--tool-room Lattice|Memory]]

SKIPS cleanly (exit 77, a loud line and a `SKIP:` line) where bubblewrap, the
node runtime or the Letta Code install is not on the machine — a remote
collaborator has none of the three — or where the temp folder is below the
cage's own storage floor. The offline suite reports the file as SKIP with that
reason (not a failure), so on the vault box, where the run is expected, confirm
it ran: `--require` turns a skip into a failure, and the suite's log for this
file must end "ALL n CHECKS PASSED", not "SKIPPED".

Checks:
  H01 the sandbox is private: only loopback; every live port and outside
      address unreachable; no name resolution
  H02 a launch through the real cage takes ONE turn: the client exits 0, its
      result is the mock's reply, the door logs the turn's ALLOW line
  H03 the run never asks to create an agent: no POST /v1/agents/ at the door,
      and the mock made no agent
  H04 SEC-001/002 hold: neither the run token nor the agent id is on any
      process's command line during the run, nor in any door log line
  H05 the throwaway home (which names the agent) is gone after the run
  H06 anatomy of the failure (the launch as it was): with the agent only in
      LETTA_AGENT_ID the client asks the door to create an agent, the door
      refuses (405, nothing reaches Letta), no turn is taken — and the client
      still exits 0 with empty stdout
  H07 a being on a model in Letta Code's own catalogue whose settings differ
      from the catalogue's (the client then PATCHes model settings at start-up)
      still takes its turn, and its settings are NOT changed
  H08 a fatal start-up error is not silent: when Letta fails the new
      conversation the run takes no turn AND ends non-zero with words on
      stderr (with Letta Code's telemetry on, its own handler swallowed the
      error and the run ended 0 with nothing said)
  H09 the run never asks to register tools (no POST /v1/tools/...). The one
      request the door still refuses on a healthy run is GET /v1/messages/{id}:
      the client's look for a stale approval on its new conversation's last
      message. It was refused at the June proof too; the client prints
      "Error getting resume data: ... 405" (793 bytes on stderr) and goes on
  H10 the door's turn_taken hook (what makes a no-turn run `no_turn` in the
      run record — probes/probe_hands_no_turn_units.py): one accepted turn for
      the healthy run, none for the two runs that took no turn
  H11 a tool step: the mock's first turn asks for one of the client's own
      file tools (as a model does); the caged client runs it — a file appears
      in the Chamber — and returns the result on a second turn. (The live
      re-run's direction says "Use no tools"; this is the proof that the turn
      after a tool call still crosses the door.)
  H12 the cage's rooms, met by the real client's own file tool (AGENTS §2.15:
      Chamber and Lattice read-write, Memory read-only): a write into the
      Lattice lands, a write into Memory fails and leaves nothing, and both
      runs go on to their reply
  H13 Letta Code looks in the working folder FIRST for its last agent
      (<Chamber>/.letta/settings.local.json, which it writes itself after a
      run). With ANOTHER agent's session planted there the client asks the
      door for that agent; the door refuses (403) and asks Letta nothing; the
      run falls back to its own agent and takes its turn
  H14 no separate memory/process group on the machine means NO RUN: the cage
      ends with exit 88 and its plain sentence; the client never starts
  H15 command hooks planted in the Chamber's .letta settings files (project
      and local), and a Chamber .git/config whose core.fsmonitor names a
      command (the client runs `git status` there at the start of a run), run
      on the client without the cage's settings (control) and do NOT run in
      the cage, whose settings say "hooks": {"disabled": true} and
      "sessionContextEnabled": false
  H16 the harness's own collection (recorded requests and their bodies, door
      log lines, sampled command lines, room listings, the mock's histories,
      client stdout/stderr) stayed under its caps in every scenario
  H17 the real client never overlaps its body-carrying requests (PATCH,
      conversation create, turns): each begins after the one before it has
      ended, and the door never refuses one as "one request at a time"

The harness protects itself too: it re-runs itself inside a memory-capped user
scope (systemd-run --user --scope, 8 GiB, no swap, 512 tasks) when one is
usable, caps what it records, and caps the files the client may write.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import inspect
import itertools
import json
import logging
import os
import resource
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off
import offline_skip as osk  # noqa: E402 — probes/fixtures: SKIP what this copy lacks

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

# ── the launch, as server.py's _launch_hands builds it (pinned to it by
#    probes/probe_hands_no_turn_units.py M10) ─────────────────────────────────
# H3: acceptEdits alone approves edits but can refuse a shell command headless.
# Explicit Bash approval is inside the unchanged cage; every other approval
# keeps its existing policy. The command-permissions unit probe pins this rule.
EVAL = Path("/mnt/vault/work/letta-code-eval")
NODE_BIN = EVAL / "node-v24.16.0-linux-x64" / "bin"
LETTA_CODE_BIN = EVAL / "node_modules" / ".bin" / "letta"
LETTA_CODE_ARGV = ["--backend", "api", "--new", "--memfs-startup", "skip",
                   "--permission-mode", "acceptEdits", "--allowedTools", "Bash",
                   "--output-format", "json"]
CAGE_TIMEOUT = 300

# ── synthetic fixtures ────────────────────────────────────────────────────────
BEING = "harness-home-01"
AGENT = "agent-00000000-0000-4000-8000-0000000000a7"
OTHER_AGENT = "agent-00000000-0000-4000-8000-0000000000ff"   # never this run's
UPSTREAM_PASSWORD = "synthetic-upstream-password"   # the mock checks nothing
PROMPT = "Reply with the single word: ok. Use no tools."
REPLY = "ok"
TOOL_FILE = "hands-harness-note.txt"                # the tool step's file
TOOL_TEXT = "written by a caged Hands run\n"
BEINGS_ROOT = Path("/mnt/vault/beings")             # hands_cage.BEINGS_ROOT
SYNTHETIC_MARK = ".hands-startup-harness-synthetic-root"
INSIDE = Path("/harness")                           # the run folder, in the sandbox
CLIENT_TIMEOUT = 120
# The cage's own plain sentence when it cannot give a run its own limits (H14).
ISOLATION_WORDS = ("Hands could not start: this machine could not give the run "
                   "its own memory and process limits. Nothing was changed.")

# ── the harness protects itself (H4R3, finished in H4R4) ─────────────────────
# This harness exists to catch a regression in the cage and the door, so it must
# not trust them to keep it small. Every list it collects is capped (by count and
# by the size of each item), the reading of every file and of every child's
# output is capped, and an overflow FAILS the check (H16) rather than being
# quietly cut. The caps are far above what a healthy run produces.
RECORDER_BODY_CAP = 1024 * 1024         # bytes of one request kept to read its field names
RECORDER_ROWS_CAP = 500                 # requests recorded per scenario
RECORDER_FIELDS_CAP = 50                # field names kept of one body
FIELD_NAME_CHARS = 80                   # characters kept of one field name
OVERFLOW_NOTES_CAP = 5                  # overflow notes kept per collector (never one per item)
LOG_LINES_CAP = 5000                    # door log lines kept
LOG_LINE_CHARS = 2000                   # characters kept of one log line
CMDLINES_CAP = 300                      # distinct command lines sampled
CMDLINE_CHARS = 2000                    # characters kept of one command line
CMDLINE_READ = 64 * 1024                # bytes read of one /proc command line
PROC_ENTRIES_CAP = 4096                 # /proc entries looked at in one sample
LISTING_CAP = 500                       # names kept of a room listing
TOOL_FILE_CAP = 64 * 1024               # bytes read back of the file a tool step writes
CHILD_OUTPUT_CAP = 4 * 1024 * 1024      # bytes read back from the client's stdout, and from its stderr
RESULT_CAP = 32 * 1024 * 1024           # bytes of the sandbox's result file
SANDBOX_OUTPUT_CAP = 1024 * 1024        # bytes kept of the outer sandbox's own stdout and stderr
CHILD_FILE_LIMIT = 512 * 1024 * 1024    # no file a launched process writes may pass this (RLIMIT_FSIZE)
# Re-run inside one limited scope when the machine offers a user manager.
SCOPE_MARK = "HEARTH_HANDS_HARNESS_SCOPED"
SCOPE_LIMITS = (("MemoryMax", str(8 * 1024 ** 3)), ("MemorySwapMax", "0"),
                ("TasksMax", "512"))


def _note(notes: list, text: str) -> None:
    """One overflow note, and never more than OVERFLOW_NOTES_CAP of them."""
    if len(notes) < OVERFLOW_NOTES_CAP:
        notes.append(text)


def read_capped(path: Path, cap: int = CHILD_OUTPUT_CAP) -> tuple[str, bool]:
    """(text, overflowed): at most `cap` bytes of the text are returned. It reads
    one byte more than `cap`, only to be able to say the file was longer."""
    with open(path, "rb") as fh:
        data = fh.read(cap + 1)
    return data[:cap].decode("utf-8", "replace"), len(data) > cap


def _read_tail(path: Path) -> str:
    """The last SANDBOX_OUTPUT_CAP bytes of a file (the outer sandbox's output),
    never more read than that."""
    size = path.stat().st_size
    with open(path, "rb") as fh:
        fh.seek(max(0, size - SANDBOX_OUTPUT_CAP))
        return fh.read(SANDBOX_OUTPUT_CAP).decode("utf-8", "replace")


def _read_result(path: Path) -> tuple[dict | None, str | None]:
    """(result, None), or (None, why) when the file is over RESULT_CAP."""
    if path.stat().st_size > RESULT_CAP:
        return None, f"the sandbox's result is too large (over {RESULT_CAP} bytes)"
    return json.loads(path.read_text("utf-8")), None


class _TurnCount:
    """What the door's turn_taken callback gets: a count, not a list."""

    def __init__(self) -> None:
        self.n = 0

    def append(self, _token) -> None:
        self.n += 1

    def __len__(self) -> int:
        return self.n


class _CmdlineSample:
    """The command lines seen while the client runs: at most CMDLINES_CAP distinct
    lines of CMDLINE_CHARS characters. A secret is looked for in the WHOLE line
    before it is cut."""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        self.secrets = tuple(x for x in secrets if x)
        self.lines: set[str] = set()
        self.leaked: list[str] = []
        self.overflow: list[str] = []

    def add(self, found) -> None:
        for line in found:
            if any(x in line for x in self.secrets) and len(self.leaked) < OVERFLOW_NOTES_CAP:
                self.leaked.append(line[:CMDLINE_CHARS])
            line = line[:CMDLINE_CHARS]
            if line in self.lines:
                continue
            if len(self.lines) >= CMDLINES_CAP:
                _note(self.overflow, f"more than {CMDLINES_CAP} different command lines")
                continue
            self.lines.add(line)


def _limit_child_files() -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (CHILD_FILE_LIMIT, CHILD_FILE_LIMIT))


def _scope_argv(argv: list[str]) -> list[str]:
    return (["systemd-run", "--user", "--scope", "--quiet"]
            + [part for key, value in SCOPE_LIMITS for part in ("-p", f"{key}={value}")]
            + ["--", *argv])


_SCOPE_CHECK = (
    "from pathlib import Path\n"
    "rel = next(l[3:] for l in Path('/proc/self/cgroup').read_text().splitlines() if l.startswith('0::'))\n"
    "g = Path('/sys/fs/cgroup') / rel.lstrip('/')\n"
    "want = {'memory.max': %r, 'memory.swap.max': '0', 'pids.max': '512'}\n"
    "raise SystemExit(0 if all(g.joinpath(k).read_text().strip() == v for k, v in want.items()) else 1)\n"
    % SCOPE_LIMITS[0][1])


def rescope(argv: list[str], env: dict | None = None, *, run=subprocess.run,
            execvpe=os.execvpe, say=print) -> bool:
    """Re-execute this harness inside `systemd-run --user --scope` with a memory,
    swap and task limit, once (SCOPE_MARK in the environment says it has been).
    True when it is already scoped; when the scope is not usable it says so in
    ONE line and returns False so the caller goes on. Does not return when it
    re-executes."""
    env = dict(os.environ if env is None else env)
    if env.get(SCOPE_MARK):
        return True
    runtime = f"/run/user/{os.getuid()}"
    if Path(runtime, "bus").exists():
        env.setdefault("XDG_RUNTIME_DIR", runtime)
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus")
    try:
        if shutil.which("systemd-run") is None:
            raise OSError("systemd-run is not installed")
        # Trial first: a scope whose limits are not the ones asked for is no scope.
        trial = run(_scope_argv([sys.executable, "-c", _SCOPE_CHECK]), env=env,
                    capture_output=True, timeout=20)
        if trial.returncode != 0:
            raise OSError("the scope's limits did not take")
    except (OSError, subprocess.SubprocessError) as e:
        say("Harness limit: NOT applied (a limited user scope is not usable here: "
            f"{str(e)[:80]}); the harness goes on without its own memory limit.")
        return False
    env[SCOPE_MARK] = "1"
    execvpe("systemd-run", _scope_argv([sys.executable, *argv]), env)
    return True


# What must be unreachable from inside the sandbox, before the harness listens.
_UNREACHABLE = (("live Hands door", "127.0.0.1", 8096),
                ("live Hearth", "127.0.0.1", 8094),
                ("live Letta", "127.0.0.1", 8283),
                ("live Ollama", "127.0.0.1", 11434),
                ("outside address (TEST-NET-1)", "192.0.2.1", 80),
                ("outside address (public)", "1.1.1.1", 443))


# ═════════════════════════════ inside the sandbox ═════════════════════════════
def prove_isolation() -> dict:
    """The sandbox's network, as observed from inside it, BEFORE any listener
    of ours exists. `ok` only when the one interface is loopback, nothing in
    _UNREACHABLE accepts a connection, the host's /run (resolver and bus
    sockets) is absent, and a public name does not resolve."""
    out: dict = {"interfaces": [n for _i, n in socket.if_nameindex()],
                 "connect": {}, "run_dir_present": os.path.exists("/run")}
    for label, host, port in _UNREACHABLE:
        try:
            socket.create_connection((host, port), 1.5).close()
            out["connect"][f"{label} {host}:{port}"] = "CONNECTED"
        except OSError as e:
            out["connect"][f"{label} {host}:{port}"] = (
                f"unreachable ({type(e).__name__}, errno {e.errno})")
    contained = (out["interfaces"] == ["lo"] and not out["run_dir_present"]
                 and "CONNECTED" not in out["connect"].values())
    out["dns"] = "not attempted (the sandbox is not contained)"
    if contained:
        try:
            socket.getaddrinfo("api.letta.com", 443)
            out["dns"] = "RESOLVED"
        except OSError as e:
            out["dns"] = f"does not resolve ({type(e).__name__})"
    out["ok"] = contained and out["dns"] != "RESOLVED"
    return out


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Recorder:
    """ASGI wrapper around the door: one row per request the client made, in
    arrival order — method, path template, query NAMES, status, the field
    NAMES of a JSON body, and when the request began and ended (t0, t1). Never
    a value. At most RECORDER_ROWS_CAP rows, RECORDER_FIELDS_CAP names a row."""

    def __init__(self, app, template) -> None:
        self.app, self.template, self.rows = app, template, []
        self.rows_over = False
        self.overflow: list[str] = []       # what went past a cap (check H16)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        chunks: list[bytes] = []
        kept = [0]
        now = time.monotonic()
        row = {"method": scope["method"],
               "path": self.template(scope["path"])[:FIELD_NAME_CHARS * 3],
               "query": sorted({p.split("=", 1)[0][:FIELD_NAME_CHARS] for p in
                                scope.get("query_string", b"").decode(
                                    "latin-1").split("&") if p})[:RECORDER_FIELDS_CAP],
               "status": None, "fields": None, "at": round(now, 3),
               "t0": now, "t1": now}
        if len(self.rows) < RECORDER_ROWS_CAP:
            self.rows.append(row)
        elif not self.rows_over:
            self.rows_over = True               # said once
            _note(self.overflow, f"more than {RECORDER_ROWS_CAP} requests")

        async def rx():
            msg = await receive()
            if msg["type"] == "http.request":
                piece = msg.get("body", b"")
                if kept[0] + len(piece) <= RECORDER_BODY_CAP:
                    kept[0] += len(piece)
                    chunks.append(piece)
                elif kept[0] <= RECORDER_BODY_CAP:
                    kept[0] = RECORDER_BODY_CAP + 1      # stop keeping, say so once
                    chunks.clear()
                    _note(self.overflow,
                          f"request body over {RECORDER_BODY_CAP} bytes: "
                          f"{row['method']} {row['path']}")
            return msg

        async def tx(msg):
            if msg["type"] == "http.response.start":
                row["status"] = msg["status"]
            await send(msg)

        try:
            await self.app(scope, rx, tx)
        finally:
            row["t1"] = time.monotonic()
            body = b"".join(chunks)
            if kept[0] > RECORDER_BODY_CAP:
                row["fields"] = ["<too large to read>"]
            elif body and scope["method"] in ("POST", "PATCH", "PUT"):
                try:
                    obj = json.loads(body)
                    if isinstance(obj, dict):
                        names = sorted(obj)
                        if len(names) > RECORDER_FIELDS_CAP or any(
                                len(n) > FIELD_NAME_CHARS for n in names):
                            _note(self.overflow, f"a request body with more than "
                                  f"{RECORDER_FIELDS_CAP} fields or a field name "
                                  f"over {FIELD_NAME_CHARS} characters")
                        row["fields"] = [n[:FIELD_NAME_CHARS]
                                         for n in names[:RECORDER_FIELDS_CAP]]
                    else:
                        row["fields"] = ["<not an object>"]
                except ValueError:
                    row["fields"] = ["<not json>"]


class _LogCapture(logging.Handler):
    """The door's log lines, capped: at most LOG_LINES_CAP lines of LOG_LINE_CHARS
    characters. A secret is looked for in the WHOLE message as it arrives, so a
    cut line cannot hide one."""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []
        self.secrets = tuple(s for s in secrets if s)
        self.leaks = 0
        self.overflow: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = f"{record.levelname:<7} {record.name}: {record.getMessage()}"
            if any(s in line for s in self.secrets):
                self.leaks += 1
            if len(self.lines) >= LOG_LINES_CAP:
                if not self.overflow:
                    self.overflow.append(f"door log over {LOG_LINES_CAP} lines")
                return
            if len(line) > LOG_LINE_CHARS:
                if len(self.overflow) < 3:
                    self.overflow.append(f"a door log line over {LOG_LINE_CHARS} characters")
                line = line[:LOG_LINE_CHARS]
            self.lines.append(line)
        except Exception:
            pass


def _build_door(door_file: Path, upstream: str, tokens: dict, turns: list,
                store_path: Path):
    """The door under test, wired the way server.py wires it: the per-agent
    lock factory, the run-token scope (agent_for_token over a live dict), a
    lease bundle that names the being, and the durable Hands receipt. An older
    door file (a comparison run) takes the arguments it knows."""
    door = _load_module("letta_proxy", door_file)
    locks: dict = {}

    class _LeaseBusy(Exception):
        pass

    class _Lease:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    lease = types.SimpleNamespace(
        resolve_being=lambda aid: BEING if aid == AGENT else None,
        set_floor=lambda name: None, lease_busy=lambda name: False,
        turn_lease=lambda name, holder, blocking=True: _Lease(),
        LeaseBusy=_LeaseBusy)
    try:
        import turn_store
        store = turn_store.TurnStore(store_path)
        lease.receipts = lambda name, **kw: turn_store.ProducerReceipt(
            store, name, **kw)
    except Exception:
        store = None
    accepted = inspect.signature(door.create_letta_proxy_router).parameters
    kwargs: dict = {}
    if "agent_for_token" in accepted:
        kwargs["agent_for_token"] = lambda t: tokens.get(t)
    else:                                   # before SEC-001: a static allow-set
        kwargs["allowed_agent_ids"] = {AGENT}
    if "lease" in accepted:
        kwargs["lease"] = lease
    if "turn_taken" in accepted:            # the run's turn count (this stream)
        kwargs["turn_taken"] = turns.append
    router = door.create_letta_proxy_router(
        lambda aid: locks.setdefault(aid, asyncio.Lock()),
        lambda text: text, upstream, UPSTREAM_PASSWORD, **kwargs)
    from fastapi import FastAPI
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router)
    return app, store


async def _serve(app, port: int):
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning",
        access_log=False, lifespan="off"))
    task = asyncio.create_task(server.serve())
    for _ in range(500):
        if server.started or task.done():
            break
        await asyncio.sleep(0.01)
    if not server.started:
        raise RuntimeError(f"harness listener on 127.0.0.1:{port} did not start")
    return server, task


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cmdlines() -> set[str]:
    seen = set()
    for index, entry in enumerate(os.listdir("/proc")):
        if index >= PROC_ENTRIES_CAP:
            break
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                raw = fh.read(CMDLINE_READ)
        except OSError:
            continue
        if raw:
            seen.add(raw.replace(b"\0", b" ").decode("utf-8", "replace").strip())
    return seen


def _listing(root: Path, notes: list | None = None) -> list[str]:
    """The names under `root`, at most LISTING_CAP of them (the walk stops there)."""
    if not root.is_dir():
        return []
    names = [str(p.relative_to(root)) for p in itertools.islice(
        root.rglob("*"), LISTING_CAP + 1)]
    if len(names) > LISTING_CAP:
        names = names[:LISTING_CAP]
        if notes is not None:
            _note(notes, f"more than {LISTING_CAP} names under a room")
    return sorted(names)


async def run_inside(scenario: dict) -> dict:
    """One scenario, inside the sandbox. Returns the result record."""
    result: dict = {"scenario": {k: scenario[k] for k in
                                 ("via", "agent_delivery", "label")},
                    "isolation": prove_isolation()}
    if not result["isolation"]["ok"]:
        result["refused"] = "the sandbox is not contained; nothing was run"
        return result
    if not (BEINGS_ROOT / SYNTHETIC_MARK).is_file():
        result["refused"] = ("the beings root inside the sandbox is not the "
                             "harness's synthetic folder; nothing was run")
        return result

    hermetic_guard.accept_synthetic_tree(BEINGS_ROOT, SYNTHETIC_MARK)

    sys.path.insert(0, str(REPO / "scripts"))
    sys.path.insert(0, str(REPO))
    sys.path.insert(0, str(HERE / "fixtures"))
    import letta_code_mock_letta as mock_mod

    tmp = INSIDE / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    home = Path("/home/core")
    for rel, text in (scenario.get("home_files") or {}).items():
        target = home / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    rooms = {r: BEINGS_ROOT / BEING / r for r in ("Chamber", "Lattice", "Memory")}
    for room in rooms.values():
        room.mkdir(parents=True, exist_ok=True)
    for rel, text in (scenario.get("chamber_files") or {}).items():
        target = rooms["Chamber"] / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    cage_file = Path(scenario.get("cage_file") or REPO / "scripts" / "hands_cage.py")
    door_file = Path(scenario.get("door_file") or REPO / "letta_proxy.py")
    via = scenario["via"]
    if via == "cage":
        cage = _load_module("hands_cage_under_test", cage_file)
        door_port = int(cage.PROXY_PORT)        # the cage's own fixed port
    else:
        door_port = _free_port()
    mock_port = _free_port()

    mock = mock_mod.MockLetta(
        agent_id=AGENT, name=BEING, model=scenario["model"],
        max_tokens=scenario["max_tokens"],
        parallel_tool_calls=scenario["parallel_tool_calls"],
        tags=tuple(scenario.get("tags") or ()), reply=REPLY,
        conversation_status=scenario.get("conversation_status", 200),
        tool_file=(str(rooms[scenario.get("tool_room") or "Chamber"] / TOOL_FILE)
                   if scenario.get("tool_step") else None),
        tool_text=TOOL_TEXT, tool_command=scenario.get("tool_command"))
    token = secrets.token_urlsafe(32)
    tokens = {token: AGENT}                 # server.py: _hands_run_tokens
    turns = _TurnCount()
    capture = _LogCapture((token, AGENT))
    logging.getLogger("hearth").addHandler(capture)
    logging.getLogger("hearth").setLevel(logging.DEBUG)
    door_app, store = _build_door(door_file, f"http://127.0.0.1:{mock_port}",
                                  tokens, turns, tmp / "turns.sqlite3")
    recorder = _Recorder(door_app, mock_mod._template)

    mock_server, mock_task = await _serve(mock, mock_port)
    door_server, door_task = await _serve(recorder, door_port)

    stdout_path, stderr_path = INSIDE / "out" / "stdout.log", INSIDE / "out" / "stderr.log"
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    letta_argv = [str(LETTA_CODE_BIN), *LETTA_CODE_ARGV]
    if via == "cage":
        # server.py's launch: the cage launcher, a minimal environment, the
        # run's token and agent in HEARTH_HANDS_* (never on argv).
        # H4: this outer hermetic namespace intentionally has NO /sys cgroup
        # or user bus. The client/cage/door startup contract uses a resource
        # controller double here; kernel budget enforcement is a separate PM
        # live check. No production bypass flag or environment variable exists.
        runner = INSIDE / "out" / "cage_runner.py"
        runner.write_text(
            "import importlib.util, sys\n"
            + f"sys.path.insert(0, {str(REPO / 'probes' / 'fixtures')!r})\n"
            + "import hermetic_guard\n"
            + f"hermetic_guard.accept_synthetic_tree({str(BEINGS_ROOT)!r}, {SYNTHETIC_MARK!r})\n"
            + f"sys.path.insert(0, {str(cage_file.parent)!r})\n"
            + f"spec = importlib.util.spec_from_file_location('cage', {str(cage_file)!r})\n"
            + "cage = importlib.util.module_from_spec(spec); spec.loader.exec_module(cage)\n"
            + "class SyntheticResources:\n"
            + "    unit = env = None\n"
            + "    io_throttle = False\n"
            + "    io_devices = []\n"
            + "    def argv(self, argv): return argv\n"
            + "    def attach(self): pass\n"
            + "    def _scope_path(self): pass\n"
            + "    def verify_limits(self): pass\n"
            + "    def reason(self): return None\n"
            + "    def kill(self): pass\n"
            + "    def close(self): pass\n"
            + f"NO_CGROUP = {bool(scenario.get('no_cgroup'))!r}\n"
            + "def _acquire(cls, *args, **kwargs):\n"
            + "    if NO_CGROUP:\n"
            + "        raise cage.BudgetUnavailable('this machine has no separate group')\n"
            + "    return SyntheticResources()\n"
            + "if hasattr(cage, 'CageResources'):\n"
            + "    cage.CageResources.acquire = classmethod(_acquire)\n"
            + "raise SystemExit(cage.entry())\n", encoding="utf-8")
        argv = [sys.executable, str(runner), "--being", BEING,
                "--timeout", str(CAGE_TIMEOUT), "--", *letta_argv]
        env = {"PATH": "/usr/bin:/bin", "HOME": str(INSIDE / "launcher-home"),
               "TMPDIR": str(tmp), "HEARTH_HANDS_TOKEN": token,
               "HEARTH_HANDS_AGENT_ID": AGENT}
        cwd = str(REPO)
    else:
        # The cage's own in-cage environment, without the cage.
        env = {"HOME": str(home), "USER": "core",
               "PATH": f"{NODE_BIN}:/usr/bin:/bin",
               "LETTA_BASE_URL": f"http://127.0.0.1:{door_port}",
               "LETTA_API_KEY": token}
        delivery = scenario["agent_delivery"]
        argv = list(letta_argv)
        if delivery == "env":
            env["LETTA_AGENT_ID"] = AGENT
        elif delivery == "argv":
            argv += ["--agent", AGENT]
            env["LETTA_AGENT_ID"] = AGENT
        elif delivery == "settings":
            env["LETTA_AGENT_ID"] = AGENT
            settings = home / ".letta" / "settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text(json.dumps({"lastAgent": AGENT}), "utf-8")
        cwd = str(rooms["Chamber"])
    env.update(scenario.get("extra_env") or {})
    (INSIDE / "launcher-home").mkdir(exist_ok=True)

    started = time.monotonic()
    with open(stdout_path, "wb") as out_fh, open(stderr_path, "wb") as err_fh:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=out_fh, stderr=err_fh,
            env=env, cwd=cwd, start_new_session=True,
            preexec_fn=_limit_child_files)
        proc.stdin.write(PROMPT.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()
        sample = _CmdlineSample((token, AGENT))

        async def _sample() -> None:
            while True:
                sample.add(await asyncio.to_thread(_cmdlines))
                await asyncio.sleep(0.03)

        sampler = asyncio.create_task(_sample())
        timed_out = False
        try:
            rc = await asyncio.wait_for(proc.wait(), CLIENT_TIMEOUT)
        except asyncio.TimeoutError:
            timed_out = True
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, 9)
            rc = await proc.wait()
        sampler.cancel()
    elapsed = round(time.monotonic() - started, 2)
    await asyncio.sleep(0.3)                # let the door's turn owner settle
    door_server.should_exit = True
    mock_server.should_exit = True
    await asyncio.gather(door_task, mock_task, return_exceptions=True)

    # At most CHILD_OUTPUT_CAP bytes of each are read; more FAILS check H16.
    stdout, out_over = read_capped(stdout_path)
    stderr, err_over = read_capped(stderr_path)
    out_size, err_size = stdout_path.stat().st_size, stderr_path.stat().st_size
    listing_notes: list[str] = []
    overflow = [*recorder.overflow, *capture.overflow, *mock.overflow,
                *sample.overflow]
    if out_over:
        overflow.append(f"client stdout over {CHILD_OUTPUT_CAP} bytes")
    if err_over:
        overflow.append(f"client stderr over {CHILD_OUTPUT_CAP} bytes")
    parsed = None
    try:
        parsed = json.loads(stdout) if stdout.strip() and not out_over else None
    except ValueError:
        parsed = None
    receipts = None
    if store is not None:
        try:
            receipts = {"unresolved": len(store.unresolved(BEING))}
        except Exception:
            receipts = None
    leaked = sorted(sample.leaked)
    tool_file = rooms[scenario.get("tool_room") or "Chamber"] / TOOL_FILE
    tool_text, tool_over = (read_capped(tool_file, TOOL_FILE_CAP)
                            if tool_file.is_file() else (None, False))
    if tool_over:
        _note(overflow, f"the tool step's file is over {TOOL_FILE_CAP} bytes")
    result.update({
        "client": {
            "rc": rc, "timed_out": timed_out, "elapsed_s": elapsed,
            "stdout_bytes": out_size, "stderr_bytes": err_size,
            "stdout_result": (parsed or {}).get("result") if isinstance(parsed, dict) else None,
            "stdout_is_error": (parsed or {}).get("is_error") if isinstance(parsed, dict) else None,
            "stdout_keys": sorted(parsed) if isinstance(parsed, dict) else None,
            # A synthetic run: its stderr holds nothing private. The token and
            # the agent id are masked all the same.
            "stderr": stderr.replace(token, "<token>").replace(AGENT, "<agent>")[-4000:],
        },
        "door_requests": recorder.rows,
        "upstream_requests": [list(r) for r in mock.requests],
        "door_log": [line.replace(token, "<TOKEN-LEAK>").replace(AGENT, "<AGENT-LEAK>")
                     for line in capture.lines],
        "door_log_leaks": capture.leaks,
        "collect_overflow": overflow,
        "mock": {"turns": mock.turns, "agents_created": mock.agents_created,
                 "base_tool_calls": mock.base_tool_calls,
                 "patches": mock.patches, "turn_fields": mock.turn_fields,
                 "conversation_fields": mock.conversation_fields,
                 "max_tokens_now": mock.max_tokens,
                 "parallel_tool_calls_now": mock.parallel_tool_calls,
                 "tags_now": mock.tags,
                 "client_tool_names": mock.client_tool_names,
                 "tool_requested": mock.tool_requested,
                 "approval_statuses": mock.approval_statuses,
                 "approval_returns": mock.approval_returns,
                 "approval_answers": mock.approval_answers,
                 "turn_sizes": mock.turn_sizes},
        "tool_file_text": tool_text,
        "rooms_after": {r: _listing(p, listing_notes) for r, p in rooms.items()
                        if r != "Chamber"},
        "turns_counted_by_door": len(turns),
        "receipts": receipts,
        "argv_leaks": [c.replace(token, "<token>").replace(AGENT, "<agent>")
                       for c in leaked],
        "client_cmdlines": sorted(
            c.replace(token, "<token>").replace(AGENT, "<agent>")
            for c in sample.lines if "letta" in c and "probe_hands_startup" not in c),
        "chamber_after": _listing(rooms["Chamber"], listing_notes),
        "leftover_tmp": sorted(p.name for p in itertools.islice(tmp.iterdir(), LISTING_CAP)
                               if p.name.startswith("hands-")),
    })
    result["collect_overflow"] = [*overflow, *listing_notes]
    return result


def main_inside(scenario_path: str) -> int:
    scenario = json.loads(Path(scenario_path).read_text("utf-8"))
    result = asyncio.run(run_inside(scenario))
    out = INSIDE / "out" / "result.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0


# ═════════════════════════════ outside the sandbox ════════════════════════════
def missing_prerequisite() -> str | None:
    if shutil.which("bwrap") is None:
        return "bubblewrap (bwrap) is not installed"
    if not (NODE_BIN / "node").is_file():
        return f"the node runtime is not at {NODE_BIN}"
    if not LETTA_CODE_BIN.exists():
        return f"Letta Code is not installed at {LETTA_CODE_BIN}"
    # The harness is a sandbox with the cage's own sandbox inside it: both must
    # be creatable here (a container or a locked-down host may allow neither).
    # Same system binds as the real sandboxes — /tmp included: bubblewrap
    # builds each new root on it.
    system = ["--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin",
              "--ro-bind", "/lib", "/lib", "--ro-bind", "/lib64", "/lib64",
              "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    try:
        probe = subprocess.run(
            ["bwrap", "--unshare-all", *system, "--",
             "bwrap", "--unshare-all", *system, "--", "/usr/bin/true"],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"bubblewrap could not be run on this machine ({type(e).__name__})"
    if probe.returncode != 0:
        said = (probe.stderr or "").strip().splitlines()
        return ("bubblewrap cannot create a private namespace with the cage's "
                "own inside it on this machine"
                + (f" ({said[-1][:160]})" if said else ""))
    # The cage refuses to run when the folder its rooms sit in (here, under the
    # temp folder) has less free storage than its own floor: every scenario
    # would end "free storage was too low" (exit 85) and prove nothing. Same
    # rule, read from the cage itself.
    if str(REPO / "scripts") not in sys.path:
        sys.path.insert(0, str(REPO / "scripts"))
    cage = _load_module("hands_cage_floor", REPO / "scripts" / "hands_cage.py")
    short = cage._disk_floor([Path(tempfile.gettempdir())])
    if short:
        fs = os.statvfs(tempfile.gettempdir())
        return (f"the temp folder {tempfile.gettempdir()} is below the Hands cage's storage "
                f"floor ({short}: {fs.f_bavail * fs.f_frsize / 1024**3:.1f} GiB and "
                f"{fs.f_favail} inodes free; the cage needs {cage.FREE_BYTES / 1024**3:.0f} GiB "
                f"and {cage.FREE_INODES} inodes)")
    return None


def _sandbox_argv(run_dir: Path, scenario_file: str) -> list[str]:
    """The outer sandbox: a private network namespace and an explicit bind
    list. Only what the harness needs is visible; the beings root is the run's
    own synthetic folder."""
    argv = ["bwrap", "--unshare-all", "--die-with-parent", "--clearenv",
            "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/lib", "/lib", "--ro-bind", "/lib64", "/lib64",
            "--ro-bind", "/etc", "/etc",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    prefix = Path(sys.prefix)
    if sys.prefix != sys.base_prefix and not str(prefix).startswith("/usr"):
        argv += ["--ro-bind", str(prefix), str(prefix)]     # the venv
    for part in ("probes", "scripts", "letta_proxy.py", "letta_dispatcher.py"):
        argv += ["--ro-bind", str(REPO / part), str(REPO / part)]
    for part in ("node_modules", "node-v24.16.0-linux-x64"):
        argv += ["--ro-bind", str(EVAL / part), str(EVAL / part)]
    argv += ["--bind", str(run_dir / "beings"), str(BEINGS_ROOT),
             "--bind", str(run_dir / "client-home"), "/home/core",
             "--bind", str(run_dir), str(INSIDE),
             "--setenv", "PATH", "/usr/bin:/bin",
             "--setenv", "HOME", str(INSIDE / "launcher-home"),
             "--setenv", "LANG", "C.UTF-8",
             "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
             "--setenv", "TMPDIR", str(INSIDE / "tmp"),
             "--setenv", "HEARTH_TURN_STORE", str(INSIDE / "tmp" / "turns.sqlite3"),
             "--setenv", "HEARTH_WARNINGS_DIR", str(INSIDE / "tmp" / "warnings"),
             "--chdir", str(REPO),
             "--", sys.executable, str(Path(__file__).resolve()),
             "--inside", scenario_file]
    return argv


def run_scenario(*, label: str, via: str = "cage", agent_delivery: str = "env",
                 model: str = "openai/gpt-4o-2024-11-20", max_tokens: int = 4096,
                 parallel_tool_calls: bool | None = False, tags=(),
                 door_file: str | None = None, cage_file: str | None = None,
                 extra_env: dict | None = None, home_files: dict | None = None,
                 chamber_files: dict | None = None,
                 conversation_status: int = 200, tool_step: bool = False,
                 tool_room: str = "Chamber", tool_command: str | None = None,
                 no_cgroup: bool = False,
                 keep: Path | None = None) -> dict:
    """Run one scenario in a fresh sandbox and return its result record."""
    run_dir = Path(tempfile.mkdtemp(prefix="hands-startup-harness-"))
    try:
        for sub in ("beings", "client-home", "tmp", "out", "launcher-home", "alt"):
            (run_dir / sub).mkdir()
        (run_dir / "beings" / SYNTHETIC_MARK).write_text("synthetic\n", "utf-8")
        scenario = {"label": label, "via": via, "agent_delivery": agent_delivery,
                    "model": model, "max_tokens": max_tokens,
                    "parallel_tool_calls": parallel_tool_calls,
                    "tags": list(tags), "extra_env": extra_env or {},
                    "home_files": home_files or {},
                    "chamber_files": chamber_files or {},
                    "conversation_status": conversation_status,
                    "tool_step": tool_step, "tool_room": tool_room,
                    "tool_command": tool_command, "no_cgroup": no_cgroup}
        if door_file:
            shutil.copy(door_file, run_dir / "alt" / "letta_proxy.py")
            scenario["door_file"] = str(INSIDE / "alt" / "letta_proxy.py")
        if cage_file:
            shutil.copy(cage_file, run_dir / "alt" / "hands_cage.py")
            shutil.copy(REPO / "scripts" / "error_surface.py",
                        run_dir / "alt" / "error_surface.py")
            scenario["cage_file"] = str(INSIDE / "alt" / "hands_cage.py")
        (run_dir / "scenario.json").write_text(json.dumps(scenario), "utf-8")
        # The outer sandbox's own output goes to files and only a tail of each is
        # read back (SANDBOX_OUTPUT_CAP); its result file is read with a cap.
        outer_out, outer_err = run_dir / "sandbox.out", run_dir / "sandbox.err"
        with open(outer_out, "wb") as out_fh, open(outer_err, "wb") as err_fh:
            proc = subprocess.run(
                _sandbox_argv(run_dir, str(INSIDE / "scenario.json")),
                stdout=out_fh, stderr=err_fh, timeout=CLIENT_TIMEOUT + 120,
                preexec_fn=_limit_child_files)
        sandbox_stderr, sandbox_stdout = _read_tail(outer_err), _read_tail(outer_out)
        result_file = run_dir / "out" / "result.json"
        if not result_file.is_file():
            return {"harness_error": f"the sandbox ended (rc {proc.returncode}) "
                                     f"without a result",
                    "sandbox_stderr": sandbox_stderr[-3000:],
                    "sandbox_stdout": sandbox_stdout[-1000:]}
        result, too_large = _read_result(result_file)
        if too_large:
            _collected.append((label, [too_large]))
            return {"harness_error": too_large,
                    "sandbox_stderr": sandbox_stderr[-3000:]}
        _collected.append((label, result.get("collect_overflow") or []))
        result["sandbox_stderr"] = sandbox_stderr[-2000:]
        if keep is not None:
            keep.mkdir(parents=True, exist_ok=True)
            shutil.copy(result_file, keep / f"{label}.json")
        return result
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)


def _fmt_requests(rows) -> list[str]:
    out = []
    for r in rows:
        query = f"?{'&'.join(r['query'])}" if r.get("query") else ""
        fields = f"   body fields: {', '.join(r['fields'])}" if r.get("fields") else ""
        out.append(f"{r['method']:<6} {r['path']}{query} -> {r['status']}{fields}")
    return out


def print_result(result: dict) -> None:
    if "harness_error" in result:
        print("HARNESS ERROR:", result["harness_error"])
        print(result.get("sandbox_stderr", ""))
        return
    print("isolation:", json.dumps(result["isolation"], indent=2))
    if "refused" in result:
        print("REFUSED:", result["refused"])
        return
    c = result["client"]
    print(f"\nclient: rc={c['rc']} timed_out={c['timed_out']} "
          f"elapsed={c['elapsed_s']}s stdout_bytes={c['stdout_bytes']} "
          f"stderr_bytes={c['stderr_bytes']} result={c['stdout_result']!r} "
          f"is_error={c['stdout_is_error']}")
    print("\nrequests the client made at the door (method, path, status):")
    for line in _fmt_requests(result["door_requests"]):
        print("  " + line)
    print("\nrequests the door made upstream (the mock Letta):")
    for method, path, status in result["upstream_requests"]:
        print(f"  {method:<6} {path} -> {status}")
    print("\nthe door's log lines:")
    for line in result["door_log"]:
        print("  " + line)
    print("\nmock:", json.dumps(result["mock"]))
    print("turns counted by the door:", result["turns_counted_by_door"],
          "| receipts:", result["receipts"])
    print("argv leaks:", result["argv_leaks"])
    print("client command lines seen:")
    for line in result["client_cmdlines"]:
        print("  " + line)
    print("chamber after:", result["chamber_after"])
    print("tool step file text:", repr(result.get("tool_file_text")),
          "| tool:", result["mock"].get("tool_requested"),
          "| result statuses:", result["mock"].get("approval_statuses"),
          "| the tool said:", result["mock"].get("approval_returns"),
          "| the client answered:", result["mock"].get("approval_answers"))
    print("other rooms after:", result.get("rooms_after"))
    print("leftover cage temp folders:", result["leftover_tmp"])
    print("\nclient stderr:\n" + (c["stderr"] or "(empty)"))


# ── the checks ────────────────────────────────────────────────────────────────
_results: list[tuple[str, bool]] = []
_collected: list[tuple[str, list]] = []     # per scenario: what went past a collection cap


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((name, ok))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


def _posts(result: dict, prefix: str) -> list[str]:
    return [f"{r['method']} {r['path']} -> {r['status']}"
            for r in result.get("door_requests", [])
            if r["method"] == "POST" and r["path"].startswith(prefix)]


def run_checks(cage_file: str | None = None, door_file: str | None = None,
               require: bool = False) -> int:
    """The checks. `cage_file` / `door_file` run them against ANOTHER cage
    launcher or door module (a copy from an earlier commit): how the red half
    of each fix is shown again at any time. `require`: a missing prerequisite
    FAILS instead of skipping (on the vault box the run is expected)."""
    print("Probe — the real Letta Code client starts a Hands run (hermetic)")
    why = missing_prerequisite()
    if why:
        print("\n" + "!" * 72)
        print(f"{'NOT RUN (--require)' if require else 'SKIPPED'} — {why}.")
        print("This probe needs bubblewrap, the node runtime and the Letta Code "
              "install\nunder /mnt/vault/work/letta-code-eval. NOTHING WAS "
              "CHECKED on this machine.")
        print("!" * 72)
        if require:
            return 1
        osk.skip(why)
        return osk.exit_code(False)
    if cage_file or door_file:
        print(f"  (against cage={cage_file or 'this repo'} "
              f"door={door_file or 'this repo'})")
    under_test = {"cage_file": cage_file, "door_file": door_file}

    healthy = run_scenario(label="cage-launch", **under_test)
    if "harness_error" in healthy:
        check("H01 the harness ran", False, healthy["harness_error"]
              + " | " + healthy.get("sandbox_stderr", "")[-600:])
        return 1
    iso = healthy["isolation"]
    check("H01 sandbox is private: only loopback, live ports and outside "
          "addresses unreachable, no name resolution",
          iso["ok"] and "refused" not in healthy, json.dumps(iso))
    if "refused" in healthy:
        return 1
    c, mock = healthy["client"], healthy["mock"]
    allow = [l for l in healthy["door_log"]
             if "ALLOW POST /v1/conversations/messages" in l and "-> 200 [stream]" in l]
    check("H02 a launch through the real cage takes ONE turn (rc 0, the mock's "
          "reply, the door's ALLOW line)",
          c["rc"] == 0 and not c["timed_out"] and mock["turns"] == 1
          and c["stdout_result"] == REPLY and c["stdout_is_error"] is False
          and len(allow) == 1,
          f"rc={c['rc']} turns={mock['turns']} result={c['stdout_result']!r} "
          f"allow_lines={len(allow)} stderr={c['stderr'][-400:]!r}")
    asked = _posts(healthy, "/v1/agents")
    check("H03 the run never asks to create an agent",
          not asked and mock["agents_created"] == 0,
          f"asked={asked} agents_created={mock['agents_created']}")
    check("H04 neither the run token nor the agent id is on any command line "
          "or in any door log line",
          not healthy["argv_leaks"] and healthy["door_log_leaks"] == 0
          and bool(healthy["client_cmdlines"]),
          f"argv_leaks={healthy['argv_leaks']} "
          f"log_leaks={healthy['door_log_leaks']} "
          f"cmdlines_seen={len(healthy['client_cmdlines'])}")
    check("H05 the throwaway home that names the agent is gone after the run",
          healthy["leftover_tmp"] == [], f"left={healthy['leftover_tmp']}")
    tools_asked = _posts(healthy, "/v1/tools")
    refused = [f"{r['method']} {r['path']} -> {r['status']}"
               for r in healthy["door_requests"]
               if not 200 <= (r["status"] or 0) < 300]
    check("H09 the run never asks to register tools; the ONE request the door "
          "refuses on a healthy run is the client's read of its new "
          "conversation's last message (its look for a stale approval)",
          not tools_asked and mock["base_tool_calls"] == 0
          and "add-base-tools" not in c["stderr"]
          and refused == ["GET /v1/messages/{id} -> 405"],
          f"asked={tools_asked} refused={refused} "
          f"stderr_bytes={c['stderr_bytes']}")

    old = run_scenario(label="anatomy-env-only", via="direct",
                       agent_delivery="env", door_file=door_file)
    oc, om = old.get("client", {}), old.get("mock", {})
    created = _posts(old, "/v1/agents")
    check("H06 anatomy: agent only in LETTA_AGENT_ID -> the client asks to "
          "create an agent, the door refuses, no turn, yet rc 0 and no output",
          created == ["POST /v1/agents/ -> 405"] and om.get("agents_created") == 0
          and om.get("turns") == 0 and oc.get("rc") == 0
          and oc.get("stdout_bytes") == 0,
          f"created={created} agents_created={om.get('agents_created')} "
          f"turns={om.get('turns')} rc={oc.get('rc')} "
          f"stdout_bytes={oc.get('stdout_bytes')}")

    refresh = run_scenario(label="catalogue-model", model="openai/gpt-5.5",
                           max_tokens=4096, parallel_tool_calls=False,
                           **under_test)
    rc_, rm = refresh.get("client", {}), refresh.get("mock", {})
    check("H07 a being on a catalogue model with its own settings still takes "
          "its turn, and its settings are not changed",
          rc_.get("rc") == 0 and rm.get("turns") == 1
          and rm.get("max_tokens_now") == 4096
          and rm.get("parallel_tool_calls_now") is False
          and rc_.get("stdout_result") == REPLY,
          f"rc={rc_.get('rc')} turns={rm.get('turns')} "
          f"max_tokens_now={rm.get('max_tokens_now')} "
          f"parallel_now={rm.get('parallel_tool_calls_now')} "
          f"patches={rm.get('patches')} stderr={rc_.get('stderr', '')[-400:]!r}")

    fatal = run_scenario(label="fatal-start-up", conversation_status=500,
                         **under_test)
    fc, fm = fatal.get("client", {}), fatal.get("mock", {})
    check("H08 a fatal start-up error is not silent: Letta fails the new "
          "conversation -> no turn, a NON-ZERO exit and words on stderr",
          fm.get("turns") == 0 and fc.get("rc") not in (0, None)
          and "Error" in fc.get("stderr", ""),
          f"rc={fc.get('rc')} turns={fm.get('turns')} "
          f"stderr_bytes={fc.get('stderr_bytes')} "
          f"stderr_tail={fc.get('stderr', '')[-200:]!r}")

    step = run_scenario(label="tool-step", tool_step=True, **under_test)
    sc, sm = step.get("client", {}), step.get("mock", {})
    check("H11 a TOOL STEP works: the model asks for one of the client's own "
          "file tools, the caged client runs it in the Chamber and brings the "
          "result back — two turns, the file written, the reply returned",
          sc.get("rc") == 0 and sm.get("turns") == 2
          and bool(sm.get("tool_requested"))
          and sm.get("approval_statuses") == ["success"]
          and step.get("tool_file_text") == TOOL_TEXT
          and sc.get("stdout_result") == REPLY
          and step.get("turns_counted_by_door") == 2,
          f"rc={sc.get('rc')} turns={sm.get('turns')} "
          f"tool={sm.get('tool_requested')} "
          f"statuses={sm.get('approval_statuses')} "
          f"file={step.get('tool_file_text')!r} "
          f"counted={step.get('turns_counted_by_door')} "
          f"offered={sm.get('client_tool_names')} "
          f"stderr={sc.get('stderr', '')[-300:]!r}")

    # The cage's rooms, as the real client meets them (AGENTS §2.15). A model
    # whose toolset writes by absolute path (Letta Code's default set).
    rooms = {room: run_scenario(label=f"tool-step-{room.lower()}",
                                tool_step=True, tool_room=room,
                                model="anthropic/claude-opus-4-7", **under_test)
             for room in ("Lattice", "Memory")}
    lat, mem = rooms["Lattice"], rooms["Memory"]
    check("H12 the cage's rooms hold for the client's own file tool: a write "
          "into the Lattice lands; a write into Memory fails — the operating "
          "system's read-only refusal — and leaves nothing; both runs go on "
          "to their reply",
          lat.get("tool_file_text") == TOOL_TEXT
          and lat.get("mock", {}).get("approval_statuses") == ["success"]
          and mem.get("tool_file_text") is None
          and mem.get("mock", {}).get("approval_statuses") == ["error"]
          and "EROFS" in "".join(mem.get("mock", {}).get("approval_returns") or [])
          and mem.get("rooms_after", {}).get("Memory") == []
          and all(r.get("client", {}).get("rc") == 0
                  and r.get("client", {}).get("stdout_result") == REPLY
                  for r in (lat, mem)),
          f"lattice={lat.get('tool_file_text')!r}/"
          f"{lat.get('mock', {}).get('approval_statuses')} "
          f"memory={mem.get('tool_file_text')!r}/"
          f"{mem.get('mock', {}).get('approval_statuses')} "
          f"memory_after={mem.get('rooms_after', {}).get('Memory')} "
          f"rc={[r.get('client', {}).get('rc') for r in (lat, mem)]}")

    # A Chamber is the being's own room: whatever a file in it says, the door
    # decides which agent a run may reach (SEC-001).
    planted = json.dumps({"lastAgent": OTHER_AGENT, "lastSession": {
        "agentId": OTHER_AGENT,
        "conversationId": "conv-00000000-0000-4000-8000-0000000000ff"}})
    stray = run_scenario(label="another-agents-session-in-the-chamber",
                         chamber_files={".letta/settings.local.json": planted},
                         **under_test)
    kc, km = stray.get("client", {}), stray.get("mock", {})
    refused_reads = [r for r in stray.get("door_requests", [])
                     if (r["method"], r["path"], r["status"])
                     == ("GET", "/v1/agents/{id}", 403)]
    reached_letta = [r for r in stray.get("upstream_requests", [])
                     if r[2] == 404]
    check("H13 a Chamber that carries ANOTHER agent's saved Letta Code session "
          "can neither redirect the run nor break it: the client asks for "
          "that agent, the door refuses (403) without asking Letta, and the "
          "run takes its turn on its own agent",
          len(refused_reads) == 1 and not reached_letta
          and km.get("turns") == 1 and km.get("agents_created") == 0
          and kc.get("rc") == 0 and kc.get("stdout_result") == REPLY,
          f"refused_reads={len(refused_reads)} reached_letta={reached_letta} "
          f"turns={km.get('turns')} rc={kc.get('rc')} "
          f"result={kc.get('stdout_result')!r}")

    # No separate group on the machine means NO RUN (H4R3): the cage ends with
    # its isolation refusal (exit 88) before any client process exists, so the
    # door and Letta hear nothing and nothing is made in the Chamber. The same
    # launch on a machine WITH a group runs the client's read-only command.
    shell = dict(tool_command="pwd", model="anthropic/claude-opus-4-7", **under_test)
    with_group = run_scenario(label="shell-with-a-group", **shell)
    no_group = run_scenario(label="no-group-no-run", no_cgroup=True, **shell)
    wg, ng = with_group.get("mock", {}), no_group.get("mock", {})
    ngc = no_group.get("client", {})
    check("H14 no separate group on the machine means no run: the cage ends "
          "with exit 88 and says so in plain words; the client never starts "
          "(the door hears nothing, Letta hears nothing, nothing is made in "
          "the Chamber); the same launch WITH a group runs the client's command",
          wg.get("approval_statuses") == ["success"]
          and "Chamber" in "".join(wg.get("approval_returns") or [])
          and ngc.get("rc") == 88 and not ngc.get("timed_out")
          and ng.get("turns") == 0 and ng.get("tool_requested") in (None, "", [], {})
          and no_group.get("door_requests") == []
          and no_group.get("upstream_requests") == []
          and no_group.get("chamber_after") == []
          and no_group.get("turns_counted_by_door") == 0
          and ISOLATION_WORDS in ngc.get("stderr", ""),
          f"with_group={wg.get('approval_statuses')}/{wg.get('approval_returns')} "
          f"no_group rc={ngc.get('rc')} turns={ng.get('turns')} "
          f"door={no_group.get('door_requests')} chamber={no_group.get('chamber_after')} "
          f"stderr={ngc.get('stderr', '')[-300:]!r}")

    # The client's own COMMAND HOOKS are off inside the cage (H4R3). A hook is
    # a shell command the client starts by itself around a tool, and it looks
    # for hook files in its working folder, which is the Chamber: the being's
    # own, writable, lasting. Plant hooks there that would leave marker files
    # (relative names: they land in the client's working folder, the Chamber,
    # in both runs). The control run, with ordinary settings, proves such hooks
    # DO run on this client; the cage run proves they do not.
    def _hook(name: str) -> list:
        return [{"matcher": "*", "hooks": [{"type": "command",
                                            "command": f"touch {name}"}]}]
    local_markers = {"PreToolUse": "hook-local-pre.marker",
                     "PostToolUse": "hook-local-post.marker",
                     "UserPromptSubmit": "hook-local-prompt.marker",
                     "Stop": "hook-local-stop.marker"}
    planted_hooks = {
        ".letta/settings.local.json": json.dumps({"hooks": {
            event: _hook(name) for event, name in local_markers.items()}}),
        ".letta/settings.json": json.dumps({"hooks": {
            "PreToolUse": _hook("hook-project-pre.marker")}}),
        # A Chamber that is a git folder whose own config names a command for git
        # to run (core.fsmonitor): the client asks git about its working folder
        # at the start of every run (its "session context").
        ".git/HEAD": "ref: refs/heads/main\n",
        ".git/objects/.keep": "", ".git/refs/.keep": "",
        ".git/config": "[core]\n\trepositoryformatversion = 0\n"
                       "\tfsmonitor = touch hook-git-fsmonitor.marker; echo\n"}
    must_run = {"hook-local-pre.marker", "hook-local-post.marker",
                "hook-project-pre.marker", "hook-git-fsmonitor.marker"}
    every_marker = must_run | set(local_markers.values())
    control = run_scenario(label="hooks-control-no-cage", via="direct",
                           agent_delivery="settings", tool_step=True,
                           chamber_files=planted_hooks, **under_test)
    caged = run_scenario(label="hooks-in-the-cage", tool_step=True,
                         chamber_files=planted_hooks, **under_test)
    ctl_chamber = set(control.get("chamber_after", []))
    cage_chamber = set(caged.get("chamber_after", []))
    cm, cc = caged.get("mock", {}), caged.get("client", {})
    check("H15 a Chamber that carries command hooks (project and local "
          "settings files) or a git config naming a command (core.fsmonitor) "
          "cannot make the client run a command: on the same "
          "client without the cage's settings the markers DO appear; in the "
          "cage none appears, the planted files are still there, and the run "
          "takes its tool step and replies",
          must_run <= ctl_chamber and not (cage_chamber & every_marker)
          and {".letta/settings.json", ".letta/settings.local.json"} <= cage_chamber
          and TOOL_FILE in cage_chamber and caged.get("tool_file_text") == TOOL_TEXT
          and cm.get("turns") == 2 and cc.get("rc") == 0
          and cc.get("stdout_result") == REPLY,
          f"control_markers={sorted(ctl_chamber & every_marker)} "
          f"cage_markers={sorted(cage_chamber & every_marker)} "
          f"cage_chamber={sorted(cage_chamber)} turns={cm.get('turns')} "
          f"rc={cc.get('rc')} stderr={cc.get('stderr', '')[-300:]!r}")

    counted = [healthy.get("turns_counted_by_door"),
               old.get("turns_counted_by_door"),
               fatal.get("turns_counted_by_door")]
    check("H10 the door tells the launcher what each run did: ONE accepted "
          "turn for the healthy run, NONE for the run that asked to create an "
          "agent and none for the fatal start-up",
          counted == [1, 0, 0], f"counted={counted}")

    over = [(label, o) for label, o in _collected if o]
    check("H16 the harness's own collection stayed under its caps in every "
          f"run (requests, request bodies, door log lines, command lines, room "
          f"listings, the mock's histories, {CHILD_OUTPUT_CAP} bytes of client "
          f"output): nothing was cut",
          bool(_collected) and not over, f"over={over}")

    # H17 (H4R4, item 1): the door lets a run have ONE body-carrying request in
    # flight at a time. The real client's requests must never overlap: each
    # POST/PATCH begins after the one before it has ended (its answer, for a turn
    # its whole stream, was complete), and none was refused 429.
    overlaps, refused_429, body_requests = [], [], 0
    for scenario_result in (healthy, step, lat, mem, stray, refresh):
        previous = None
        for r in scenario_result.get("door_requests", []):
            if r["method"] not in ("POST", "PATCH"):
                continue
            body_requests += 1
            if r["status"] == 429:
                refused_429.append(f"{r['method']} {r['path']}")
            if previous is not None and r["t0"] < previous["t1"]:
                overlaps.append(f"{r['method']} {r['path']} began "
                                f"{previous['t1'] - r['t0']:.4f}s before "
                                f"{previous['method']} {previous['path']} ended")
            previous = r
    check("H17 the real client never overlaps its body-carrying requests "
          "(PATCH, conversation create, turns): each begins after the one before "
          "it has ended, and the door's 'one request at a time' refusal is never "
          "met", body_requests >= 8 and not overlaps and not refused_429,
          f"body_requests={body_requests} overlaps={overlaps} "
          f"refused_429={refused_429}")

    passed = sum(1 for _n, ok in _results if ok)
    print()
    if passed == len(_results):
        print(f"ALL {passed} CHECKS PASSED")
        return 0
    print(f"{passed}/{len(_results)} passed — {len(_results) - passed} FAILED")
    return 1


def _tri(value: str):
    return {"true": True, "false": False, "null": None}[value]


def _pairs(items) -> dict:
    return dict(item.split("=", 1) for item in (items or []))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--inside", metavar="SCENARIO", help=argparse.SUPPRESS)
    ap.add_argument("--explore", action="store_true",
                    help="run ONE scenario and print everything it observed")
    ap.add_argument("--require", action="store_true",
                    help="fail (exit 1) instead of skipping when bubblewrap, "
                         "node or Letta Code is missing")
    ap.add_argument("--via", choices=("cage", "direct"), default="cage")
    ap.add_argument("--agent-delivery", choices=("env", "argv", "settings"),
                    default="env", help="--via direct only")
    ap.add_argument("--door-file")
    ap.add_argument("--cage-file")
    ap.add_argument("--model", default="openai/gpt-4o-2024-11-20")
    ap.add_argument("--max-tokens", type=int, default=4096)
    ap.add_argument("--parallel-tool-calls", type=_tri, default=False)
    ap.add_argument("--tag", action="append")
    ap.add_argument("--env", action="append", metavar="K=V")
    ap.add_argument("--home-file", action="append", metavar="REL=TEXT")
    ap.add_argument("--chamber-file", action="append", metavar="REL=TEXT")
    ap.add_argument("--conversation-status", type=int, default=200,
                    help="the mock fails the conversation create with this status")
    ap.add_argument("--tool-step", action="store_true",
                    help="the mock's first turn asks for one of the client's "
                         "own file tools (a write into the Chamber)")
    ap.add_argument("--tool-room", choices=("Chamber", "Lattice", "Memory"),
                    default="Chamber",
                    help="with --tool-step: the room the tool is asked to "
                         "write into (a model whose toolset writes by absolute "
                         "path, e.g. --model anthropic/claude-opus-4-7)")
    ap.add_argument("--tool-command", metavar="CMD",
                    help="the mock's first turn asks for the client's shell tool "
                         "to run this command (use --model anthropic/claude-opus-4-7)")
    ap.add_argument("--no-cgroup", action="store_true",
                    help="the resource controller double refuses, as a machine "
                         "with no separate group does: the cage ends with "
                         "exit 88 and no run starts")
    ap.add_argument("--keep", type=Path, help="folder to keep result.json in")
    ap.add_argument("--label", default="explore")
    args = ap.parse_args()
    if args.inside:
        return main_inside(args.inside)
    rescope(sys.argv)              # re-runs inside a limited scope when it can
    if not args.explore:
        return run_checks(cage_file=args.cage_file, door_file=args.door_file,
                          require=args.require)
    why = missing_prerequisite()
    if why:
        print(f"SKIPPED — {why}.")
        return 0
    print_result(run_scenario(
        label=args.label, via=args.via, agent_delivery=args.agent_delivery,
        model=args.model, max_tokens=args.max_tokens,
        parallel_tool_calls=args.parallel_tool_calls, tags=args.tag or (),
        door_file=args.door_file, cage_file=args.cage_file,
        extra_env=_pairs(args.env), home_files=_pairs(args.home_file),
        chamber_files=_pairs(args.chamber_file),
        conversation_status=args.conversation_status,
        tool_step=args.tool_step, tool_room=args.tool_room,
        tool_command=args.tool_command, no_cgroup=args.no_cgroup, keep=args.keep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
