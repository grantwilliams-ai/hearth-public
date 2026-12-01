#!/usr/bin/env python3
"""Probe — SEC-002 Hands prompt + agent_id OFF process argv (hermetic units).

Locks the contract of the SEC-002 fix: a Hands launch puts NEITHER the prompt NOR
the raw agent_id on the cage->letta argv. The prompt is fed via the cage's stdin
(headless letta-code reads raw stdin single-shot), the agent_id is delivered as
LETTA_AGENT_ID via the cage's --args FD env (no --agent flag), and the SEC-001
per-run token stays off argv on the same FD.

Hermetic: no live Letta, no cage/bwrap launch. Part A exercises the hands_cage
env-payload helpers directly. Part B drives server._launch_hands with its launch
helpers + subprocess.Popen stubbed, capturing the argv / env / stdin it would use.

Run:
    python probes/probe_sec002_hands_argv_units.py

Cases:
  S01 hands_cage: _cage_env maps HEARTH_HANDS_* -> LETTA_*; the --args FD payload
      carries BOTH --setenv triples (token + agent), and the bwrap argv carries
      neither value (only `--args <fd>`)
  S02 hands_cage: str back-compat (SEC-001 single-key form) still works
  S03 launcher: the _launch_hands argv has NO -p and NO --agent, and neither the
      sentinel prompt nor the sentinel agent_id appears anywhere on argv
  S04 launcher: agent delivered via HEARTH_HANDS_AGENT_ID env; token via env; the
      prompt is written to the cage stdin (PIPE) then closed (EOF); token off argv
  S05 (N7, 2026-10-09) the agent reaches the place Letta Code READS it: the
      cage writes the run's agent as `lastAgent` into the throwaway home's
      ~/.letta/settings.json (0600), with `createDefaultAgents: false`; with no
      agent it writes only the latter. LETTA_AGENT_ID alone selects nothing in
      Letta Code 0.25.11 — the run asked the door to create an agent instead
      (probes/probe_hands_startup_harness.py runs the real client)
  S07 (N7) run() hands the agent from the env payload to that file — present in
      the home bound at /home/core while the cage runs, off the bwrap argv, and
      gone with the home when the run ends
  S06 (N7) the cage switches Letta Code's telemetry off (LETTA_CODE_TELEM=0):
      with it on, the client's own handler swallows a fatal start-up error and
      the run ends 0 with nothing on stderr; with it off the same error ends 1
      with its text in the run's stderr.log
  S08 (N7) the cage marks Letta Code's base-tool bootstrap done in the
      throwaway home (~/.letta/.bootstrapped): without the marker every run
      asked the door POST /v1/tools/add-base-tools twice (refused both times)
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import hands_cage  # noqa: E402

_results: list[tuple[str, bool, str]] = []


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, ok, detail))
    mark = "PASS" if ok else "FAIL"
    line = f"  [{mark}] {case}"
    if detail:
        line += f" — {detail}"
    print(line)


SENT_TOKEN = "tok-SENTINEL-DO-NOT-LEAK-aaaa"
SENT_AGENT = "agent-SENTINEL-bbbb-1111-2222-333333333333"
SENT_PROMPT = "SENTINEL-PROMPT: list the files in your Chamber and stop."


# ── Part A: hands_cage env-payload helpers ──
def run_cage_payload_tests() -> None:
    with mock.patch.dict(os.environ, {"HEARTH_HANDS_TOKEN": SENT_TOKEN,
                                      "HEARTH_HANDS_AGENT_ID": SENT_AGENT}):
        env = hands_cage._cage_env()
        payload = hands_cage._args_fd_payload(env)
    argv = hands_cage._build_bwrap_argv(
        args_fd=7, chamber=Path("/x/Chamber"), lattice=Path("/x/Lattice"),
        memory=Path("/x/Memory"), home=Path("/t/home"), bridge_dir=Path("/t/br"),
        cage_boot="boot", command=["letta", "--backend", "api", "--new"])

    env_ok = (env == {"LETTA_API_KEY": SENT_TOKEN, "LETTA_AGENT_ID": SENT_AGENT})
    payload_carries = (b"LETTA_API_KEY\x00" + SENT_TOKEN.encode() in payload
                       and b"LETTA_AGENT_ID\x00" + SENT_AGENT.encode() in payload)
    argv_clean = (SENT_TOKEN not in " ".join(argv)
                  and SENT_AGENT not in " ".join(argv)
                  and "--args" in argv and "7" in argv)
    _record(
        "S01 cage env: token+agent ride the --args FD payload, not argv",
        env_ok and payload_carries and argv_clean,
        f"env_ok={env_ok} payload_carries={payload_carries} argv_clean={argv_clean}",
    )

    back = hands_cage._args_fd_payload("LONE-KEY")
    _record(
        "S02 cage env: str back-compat (SEC-001 single LETTA_API_KEY form)",
        back == b"--setenv\0LETTA_API_KEY\0LONE-KEY\0",
        f"payload={back!r}",
    )

    telem_off = any(argv[i:i + 3] == ["--setenv", "LETTA_CODE_TELEM", "0"]
                    for i in range(len(argv) - 2))
    after_clearenv = (telem_off and argv.index("LETTA_CODE_TELEM")
                      > argv.index("--clearenv"))
    _record(
        "S06 cage env: Letta Code's telemetry is OFF in the cage "
        "(LETTA_CODE_TELEM=0, after --clearenv) — its handler turned a fatal "
        "start-up error into a silent exit 0",
        telem_off and after_clearenv,
        f"telem_off={telem_off} after_clearenv={after_clearenv}",
    )


# ── Part A2 (N7): the agent reaches Letta Code's own settings ──
def run_cage_settings_tests() -> None:
    detail = ""
    ok = False
    marked: list = []
    try:
        with tempfile.TemporaryDirectory() as td:
            home, bare = Path(td) / "home", Path(td) / "bare"
            home.mkdir()
            bare.mkdir()
            hands_cage._write_settings(home, Path("/x/Chamber"),
                                       Path("/x/Lattice"), SENT_AGENT)
            hands_cage._write_settings(bare, Path("/x/Chamber"),
                                       Path("/x/Lattice"), None)
            path = home / ".letta" / "settings.json"
            named = json.loads(path.read_text(encoding="utf-8"))
            mode = stat.S_IMODE(path.stat().st_mode)
            unnamed = json.loads((bare / ".letta" / "settings.json")
                                 .read_text(encoding="utf-8"))
            marked = [(h / ".letta" / ".bootstrapped").is_file()
                      for h in (home, bare)]
        # The cage's other switches (hooks off, no session context: H4R3) live
        # in the same file and are pinned in probe_hands_resource_budget_units.py;
        # this check is only about WHICH AGENT, so it ignores them.
        agent_part = lambda s: {k: s.get(k) for k in ("lastAgent", "createDefaultAgents")}
        ok = (agent_part(named) == {"lastAgent": SENT_AGENT, "createDefaultAgents": False}
              and mode == 0o600
              and agent_part(unnamed) == {"lastAgent": None, "createDefaultAgents": False})
        detail = f"named={sorted(named)} mode={oct(mode)} unnamed={unnamed}"
    except Exception as e:      # the unchanged cage has no such argument or file
        detail = f"{type(e).__name__}"
    _record("S05 cage home: settings.json names the run's agent (lastAgent) and "
            "forbids default agents; 0600; no agent -> only the latter",
            ok, detail)
    _record("S08 cage home: Letta Code's base-tool bootstrap is marked done "
            "(~/.letta/.bootstrapped), so a run never asks the door to "
            "register tools", ok and marked == [True, True],
            f"marked={marked if ok else 'not reached'}")

    seen: dict = {}

    def fake_run(argv, timeout=None, pass_fds=(), input=None):
        home = Path(argv[argv.index("/home/core") - 1])
        path = home / ".letta" / "settings.json"
        seen["settings"] = (json.loads(path.read_text(encoding="utf-8"))
                            if path.is_file() else None)
        seen["home"], seen["argv"] = home, list(argv)
        return subprocess.CompletedProcess(argv, 0)

    class _FakeForwarder:
        def __init__(self, argv, **kwargs):
            if argv[0] == "bwrap":
                fake_run(argv)

        def poll(self):
            return 0

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
        rooms = {k: Path(td) / k for k in ("Chamber", "Lattice", "Memory")}
        for room in rooms.values():
            room.mkdir()
        stack.enter_context(mock.patch.object(
            hands_cage, "resolve_rooms", lambda being: rooms))
        stack.enter_context(mock.patch.object(
            hands_cage.subprocess, "Popen", _FakeForwarder))
        resources = mock.Mock(unit=None, env=None)
        resources.argv.side_effect = lambda argv: argv
        resources.reason.return_value = None
        stack.enter_context(mock.patch.object(hands_cage.CageResources, "acquire", return_value=resources))
        stack.enter_context(mock.patch.object(hands_cage, "_disk_floor", return_value=None))
        stack.enter_context(mock.patch.object(
            hands_cage.time, "sleep", lambda s: None))
        stack.enter_context(mock.patch.dict(os.environ, {
            "HEARTH_HANDS_TOKEN": SENT_TOKEN,
            "HEARTH_HANDS_AGENT_ID": SENT_AGENT}))
        hands_cage.run("hearth-probe-sec002x", ["letta", "--backend", "api"],
                       timeout=5)
    argv_str = " ".join(seen.get("argv", []))
    wired = (seen.get("settings") or {}).get("lastAgent") == SENT_AGENT
    off_argv = SENT_AGENT not in argv_str and SENT_TOKEN not in argv_str
    gone = seen.get("home") is not None and not seen["home"].exists()
    _record("S07 run(): the caged home's settings.json names the agent from the "
            "env payload, off argv, and the home is removed after the run",
            wired and off_argv and gone,
            f"wired={wired} off_argv={off_argv} home_gone={gone} "
            f"settings={sorted(seen.get('settings') or {})}")


# ── Part B: server._launch_hands argv / env / stdin ──
class _CapStdin:
    def __init__(self) -> None:
        self.data = b""
        self.closed = False

    def write(self, b: bytes) -> int:
        self.data += b
        return len(b)

    def close(self) -> None:
        self.closed = True


def run_launcher_tests() -> None:
    import asyncio
    import server  # noqa: E402 — lazy Letta client; offline-safe import

    BEING = "hearth-probe-sec002x"
    cap: dict = {}

    def fake_popen(argv, stdout=None, stderr=None, stdin=None,
                   cwd=None, start_new_session=None, env=None):
        cap["argv"] = list(argv)
        cap["env"] = dict(env or {})
        cap["stdin_kind"] = stdin
        sin = _CapStdin()
        cap["stdin_obj"] = sin
        return _FakeProc(sin)

    async def _noop_monitor(*a, **k):
        return

    async def _drive():
        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            tmp = Path(td)
            stack.enter_context(mock.patch.object(
                server, "_hands_resolve_manifest", lambda b: ({"agent_id": SENT_AGENT}, True)))
            stack.enter_context(mock.patch.object(
                server, "_hands_eligibility", lambda cfg, isp: (True, "active")))
            stack.enter_context(mock.patch.object(
                server, "hands_enabled", lambda cfg: (True, "default")))
            stack.enter_context(mock.patch.object(server, "hands_preflight", lambda b: {}))
            stack.enter_context(mock.patch.object(server, "hands_preflight_ok", lambda pf: True))
            stack.enter_context(mock.patch.object(server, "read_hands_control", lambda b: {}))
            stack.enter_context(mock.patch.object(server, "_write_hands_record", lambda *a, **k: None))
            stack.enter_context(mock.patch.object(server, "hands_runs_dir", lambda b: tmp / b))
            stack.enter_context(mock.patch.object(server.subprocess, "Popen", fake_popen))
            stack.enter_context(mock.patch.object(server, "_hands_monitor", _noop_monitor))
            res = await server._launch_hands(BEING, direction=SENT_PROMPT, label="")
            server._hands_run_tokens.clear()
            return res

    res = asyncio.run(_drive())
    argv = cap.get("argv", [])
    env = cap.get("env", {})
    sin = cap.get("stdin_obj")
    argv_str = " ".join(argv)

    # S03 — argv has no -p / --agent / sentinels
    no_flags = ("-p" not in argv and "--agent" not in argv)
    no_sentinels = (SENT_PROMPT not in argv_str and SENT_AGENT not in argv_str)
    _record(
        "S03 launcher argv: no -p, no --agent, no prompt/agent on argv",
        res.get("ok") and no_flags and no_sentinels,
        f"ok={res.get('ok')} no_flags={no_flags} no_sentinels={no_sentinels}",
    )

    # S04 — agent+token via env (off argv); prompt via stdin (PIPE), closed
    agent_via_env = (env.get("HEARTH_HANDS_AGENT_ID") == SENT_AGENT)
    token = env.get("HEARTH_HANDS_TOKEN")
    token_via_env = bool(token) and token not in argv_str
    prompt_via_stdin = (sin is not None and SENT_PROMPT.encode() in sin.data and sin.closed)
    stdin_is_pipe = (cap.get("stdin_kind") == server.subprocess.PIPE)
    _record(
        "S04 launcher: agent+token via env off-argv; prompt via stdin (EOF)",
        agent_via_env and token_via_env and prompt_via_stdin and stdin_is_pipe,
        f"agent_via_env={agent_via_env} token_via_env={token_via_env} "
        f"prompt_via_stdin={prompt_via_stdin} stdin_is_pipe={stdin_is_pipe}",
    )


class _FakeProc:
    def __init__(self, stdin_obj):
        self.pid = os.getpid()
        self.stdin = stdin_obj

    def poll(self):
        return None

    def kill(self):
        pass

    def wait(self):
        return 0


def main() -> int:
    print("Probe — SEC-002 Hands prompt + agent_id off argv (hermetic units)")
    run_cage_payload_tests()
    run_cage_settings_tests()
    run_launcher_tests()
    passed = sum(1 for _, ok, _ in _results if ok)
    total = len(_results)
    print()
    if passed == total:
        print(f"ALL {total} CHECKS PASSED")
        return 0
    print(f"{passed}/{total} passed — {total - passed} FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
