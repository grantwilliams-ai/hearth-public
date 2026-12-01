#!/usr/bin/env python3
"""Hermetic units — GET /api/place and scripts/place_read.py.

The phone asks, by a being's NAME, which model the being is on, whether it is
local or hosted, who serves it, and whether a local server is up — before the
Steward speaks. Pinned here:

  A  classify(): a roster llama.cpp body and an Ollama model are local; an API
     handle is hosted; an alias the roster does not name, another prefix and
     an empty handle are "unknown". A direct provider is named from the
     handle's prefix; an OpenRouter row names a provider ONLY when the compose
     file declares a lock for it, and says so in provider_basis
  B  declared_pins(): the compose line's pairs; a malformed pair, a model
     named twice with two providers, a missing line, an unreadable file and a
     non-literal value all claim nothing
  C  local_state(): "not_running" only on local_body's proof; "up" and
     "loading" only from the server's own /health; and ALL THREE only with
     the provider confirmed here — a warm proxy that listens while the
     server refuses, a timeout, and any unconfirmed answer are "unknown"
  D  the route: the answer's shape for a local body and for a hosted profile
     thread; the exact handle (a dated snapshot is not its alias); a missing
     being, a missing name and an unconfigured Primary answer EXACTLY as
     /api/primary-conversation does; no agent id or conversation id anywhere;
     a body whose provider is recorded at ANOTHER machine while this
     machine's server still answers is not local, has no machine and no
     state; the recorded model of a profile Primary is found by its key
  E  it is a read: only three Letta reads are ever made, no lock is created
     or taken, no lease function is called; `busy` follows the registry and
     a lock somebody else holds
  F  the clock: a Letta read that never comes back costs the bound and no
     more, the answer falls back to the house's record, and a second ask
     while the first read is still out starts no second read; a local look
     that never comes back is "unknown"

No Letta, no model, no socket, no vault path: every look is a seam or a fake.
"""
from __future__ import annotations

import asyncio
import inspect
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import yaml

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HERE / "fixtures"))

from hermetic_env import synthetic_env_files  # noqa: E402

# Importing server runs its .env.letta loader: serve it from the synthetic,
# exact-path fixture, so this probe neither needs nor reads the real file.
with synthetic_env_files(REPO) as _ENV_FIXTURE:
    import server  # noqa: E402 — lazy Letta client; replaced by a fake below

import being_config  # noqa: E402
import local_body  # noqa: E402
import place_read  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_fails = 0

SECRET_AGENT = "agent-SECRET-DO-NOT-LEAK-0001"
SECRET_CONV = "conv-SECRET-DO-NOT-LEAK-0002"
LOCAL = "openai-proxy/glm-5.3-flash"
PORTS = {"glm-5.3-flash": 8118}
FIELDS = {"being", "conversation_label", "model", "model_label", "model_source",
          "hosting", "engine", "route", "provider", "provider_basis", "machine",
          "model_state", "busy"}

# One loop for the whole run (scripts/test_health_timeout.py's reason: closing
# a loop waits for the worker a stalled read was left on).
_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_LOOP)


def check(label: str, cond: bool, detail: str = "") -> None:
    global _fails
    if not cond:
        _fails += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"  — {detail}" if detail and not cond else ""))


def _compose(tmp: Path, line: str | None) -> Path:
    path = tmp / f"compose_{len(list(tmp.glob('compose_*')))}.yml"
    body = "services:\n  letta:\n    environment:\n      OTHER: \"x\"\n"
    if line is not None:
        body += f"      HEARTH_OPENROUTER_PINS: {line}\n"
    path.write_text(body, encoding="utf-8")
    return path


def case_classify(tmp: Path) -> None:
    print("A — local or hosted, and who serves it")
    pinned = _compose(tmp, '"z-ai/glm-5.3=mistral"')
    unpinned = _compose(tmp, '""')

    def c(handle, compose=pinned):
        return place_read.classify(handle, ports=PORTS, compose_path=compose)

    got = c(LOCAL)
    check("A1 a roster llama.cpp body is local, engine llama.cpp, no provider",
          got == {"hosting": "local", "engine": "llama.cpp", "route": None,
                  "provider": None, "provider_basis": None}, str(got))
    got = c("ollama/qwen3:32b")
    check("A2 an Ollama model is local, engine ollama",
          got["hosting"] == "local" and got["engine"] == "ollama"
          and got["provider"] is None, str(got))
    got = c("openai-proxy/not-on-the-roster")
    check("A3 an alias the roster does not name is unknown, not local",
          got["hosting"] == "unknown" and got["engine"] is None, str(got))
    for handle, name in (("anthropic/claude-sonnet-4-6", "Anthropic"),
                         ("openai/gpt-4o-2024-11-20", "OpenAI"),
                         ("google_ai/gemini-3.5-flash", "Google")):
        got = c(handle)
        check(f"A4 {handle.split('/')[0]}/ is hosted, served by {name}, "
              "named from Letta's provider",
              got == {"hosting": "hosted", "engine": None, "route": None,
                      "provider": name, "provider_basis": "letta_provider"},
              str(got))
    got = c("openrouter/z-ai/glm-5.3")
    check("A5 an OpenRouter row with a declared lock names the locked provider",
          got == {"hosting": "hosted", "engine": None, "route": "OpenRouter",
                  "provider": "Mistral", "provider_basis": "declared_lock"},
          str(got))
    got = c("openrouter/z-ai/glm-5.3", unpinned)
    check("A6 the same row with no lock names NO provider (never the model's maker)",
          got["hosting"] == "hosted" and got["route"] == "OpenRouter"
          and got["provider"] is None and got["provider_basis"] is None, str(got))
    got = c("openrouter/moonshotai/kimi-k2.6")
    check("A7 another OpenRouter row is not covered by that lock",
          got["route"] == "OpenRouter" and got["provider"] is None, str(got))
    got = place_read.classify("openrouter/z-ai/glm-5.3", ports=PORTS,
                              compose_path=_compose(tmp, '"z-ai/glm-5.3=z-ai"'))
    check("A8 a lock on Z.ai reads Z.ai; an unlisted slug reads as written",
          got["provider"] == "Z.ai"
          and place_read.classify(
              "openrouter/z-ai/glm-5.3", ports=PORTS,
              compose_path=_compose(tmp, '"z-ai/glm-5.3=some-new-host"')
          )["provider"] == "some-new-host", str(got))
    blank = {"hosting": "unknown", "engine": None, "route": None,
             "provider": None, "provider_basis": None}
    check("A9 no handle, an empty one, a non-string and an unknown prefix are unknown",
          all(c(h) == blank for h in (None, "", "   ", 7, "gpt-4o", "elsewhere/x")))


def case_pins(tmp: Path) -> None:
    print("B — the declared lock, read from the compose line")
    d = place_read.declared_pins
    check("B1 one pair", d(_compose(tmp, '"z-ai/glm-5.3=mistral"'))
          == {"z-ai/glm-5.3": "mistral"})
    check("B2 two pairs, case folded",
          d(_compose(tmp, '"Z-AI/GLM-5.3=Mistral, qwen/x=alibaba"'))
          == {"z-ai/glm-5.3": "mistral", "qwen/x": "alibaba"})
    check("B3 a model named twice with two providers claims nothing; others stand",
          d(_compose(tmp, '"a/b=mistral,a/b=z-ai,c/d=alibaba"')) == {"c/d": "alibaba"})
    check("B4 a malformed pair is dropped",
          d(_compose(tmp, '"a/b,c/d=alibaba,e/f=bad slug"')) == {"c/d": "alibaba"})
    check("B5 an empty value, a missing line and a missing file claim nothing",
          d(_compose(tmp, '""')) == {} and d(_compose(tmp, None)) == {}
          and d(tmp / "no-such-compose.yml") == {})
    check("B6 a value that is not a literal claims nothing",
          d(_compose(tmp, '"${PINS}"')) == {})
    good = _compose(tmp, '"z-ai/glm-5.3=mistral"')
    with mock.patch.dict(place_read._pin_reader, {"fn": None}), \
            mock.patch.object(place_read, "_PIN_READER_FILE", tmp / "reader-away.py"):
        away = d(good)
        with mock.patch.object(place_read, "_PIN_READER_FILE",
                               REPO / "ops" / "letta_patches" / "check_openrouter_pin_body.py"):
            back = d(good)
    check("B8 a pin reader that cannot be loaded claims nothing, and is tried "
          "again on the next call (a failure is not remembered)",
          away == {} and back == {"z-ai/glm-5.3": "mistral"}, f"{away} {back}")
    check("B7 declared_pin: only an openrouter/ handle is looked up",
          place_read.declared_pin("openrouter/z-ai/glm-5.3",
                                  _compose(tmp, '"z-ai/glm-5.3=mistral"')) == "mistral"
          and place_read.declared_pin("z-ai/glm-5.3",
                                      _compose(tmp, '"z-ai/glm-5.3=mistral"')) is None
          and place_read.declared_pin(None) is None)


def case_local_state() -> None:
    print("C — is the local server up, loading or not running")
    refused = lambda host, port: "refused"  # noqa: E731
    up = lambda host, port: "up"  # noqa: E731
    here = lambda host: True  # noqa: E731

    def s(look=up, health=None, confirm=None, handle=LOCAL):
        asked: list = []

        def h(host, port):
            asked.append((host, port))
            return (health or (lambda *_: "ready"))(host, port)
        return place_read.local_state(
            handle, ports=PORTS, look_fn=look, local_fn=here, health_fn=h,
            confirm_fn=confirm), asked

    got, asked = s(look=refused, confirm=lambda h: True)
    check("C1 every address refused + provider confirmed here -> not_running, "
          "and /health is not asked", got == "not_running" and asked == [], got)
    check("C2 every address refused, provider NOT confirmed -> unknown",
          s(look=refused, confirm=lambda h: False)[0] == "unknown")
    check("C3 a confirm that raises, or answers anything but True -> unknown",
          s(look=refused, confirm=lambda h: 1 / 0)[0] == "unknown"
          and s(look=refused, confirm=lambda h: "yes")[0] == "unknown")
    got, asked = s()
    check("C4 /health 200 -> up, asked on the server port, once",
          got == "up" and asked == [(local_body.BRIDGE, 8118)], f"{got} {asked}")
    calls: list = []
    check("C5 up asks the provider once and stands only on a yes",
          s(confirm=lambda h: calls.append(h) or True)[0] == "up" and calls == [LOCAL])
    check("C5b /health 200 but the provider is NOT confirmed here -> unknown, never up",
          s(confirm=lambda h: False)[0] == "unknown"
          and s(confirm=lambda h: None)[0] == "unknown"
          and s(confirm=lambda h: 1 / 0)[0] == "unknown")
    check("C6 /health 503 Loading model + provider confirmed -> loading",
          s(health=lambda *_: "loading", confirm=lambda h: True)[0] == "loading")
    check("C7 loading, provider not confirmed -> unknown",
          s(health=lambda *_: "loading", confirm=lambda h: False)[0] == "unknown")
    got, asked = s(health=lambda host, port: "refused"
                   if host == local_body.BRIDGE else "ready")
    check("C8 the bridge refuses, loopback answers -> up (both asked)",
          got == "up" and [h for h, _ in asked] == [local_body.BRIDGE, "127.0.0.1"],
          f"{got} {asked}")
    check("C9 the warm proxy listens while the server port refuses -> unknown",
          s(look=up, health=lambda *_: "refused")[0] == "unknown")
    check("C10 a /health that cannot tell -> unknown, and loopback is not asked",
          s(health=lambda *_: "unknown") == ("unknown", [(local_body.BRIDGE, 8118)]))
    check("C11 not a roster llama.cpp handle -> unknown without a look",
          all(s(handle=h, look=lambda *_: 1 / 0)[0] == "unknown"
              for h in ("ollama/qwen3:32b", "openai/gpt-4o", None, "",
                        "openai-proxy/not-on-the-roster")))
    check("C12 a look that raises -> unknown, never an exception",
          place_read.local_state(LOCAL, ports=PORTS, look_fn=lambda *_: "up",
                                 health_fn=lambda *_: 1 / 0) == "unknown")


class FakeLetta:
    """Stands where server.client is; records every call made on it."""

    def __init__(self, model=LOCAL, pinned=None, providers=None):
        self.calls: list[str] = []
        self.model = model
        self.pinned = pinned
        self.providers = providers if providers is not None else [
            {"name": "llamacpp-glm53",
             "base_url": "http://host.docker.internal:8118/v1"}]
        self.agents = NS(retrieve=self._agent)
        self.conversations = NS(retrieve=self._conversation)

    def _agent(self, agent_id=None, **_):
        self.calls.append("agents.retrieve")
        return NS(model_dump=lambda mode="json": {
            "id": agent_id, "llm_config": {"handle": self.model, "model": "x"}})

    def _conversation(self, conversation_id, **_):
        self.calls.append("conversations.retrieve")
        return NS(id=conversation_id, model=self.pinned)

    def get(self, path, **_):
        self.calls.append(f"get:{path}")
        return self.providers

    def __getattr__(self, name):          # anything else is a call we never make
        self.calls.append(f"UNEXPECTED:{name}")
        raise AttributeError(name)


def _manifests(root: Path) -> None:
    docs = {
        "place-local-01": {
            "schema_version": 1, "agent_id": SECRET_AGENT,
            "runtime": {"model": LOCAL},
            "primary_conversation": {"mode": "implicit"}},
        "place-hosted-01": {
            "schema_version": 1, "agent_id": SECRET_AGENT + "-b",
            "runtime": {"model": "openai/gpt-4o"},
            "primary_conversation": {"mode": "profile", "profile_key": "main"},
            "conversation_profiles": [
                {"key": "main", "label": "Main room",
                 "model": "openrouter/z-ai/glm-5.3",
                 "conversation_id": SECRET_CONV}]},
        "place-dated-01": {
            "schema_version": 1, "agent_id": SECRET_AGENT + "-c",
            "runtime": {"model": "openai/gpt-4o-2024-11-20"},
            "primary_conversation": {"mode": "implicit"}},
        "place-twin-01": {
            "schema_version": 1, "agent_id": SECRET_AGENT + "-e",
            "runtime": {"model": "openai/gpt-4o"},
            "primary_conversation": {"mode": "profile", "profile_key": "main"},
            "conversation_profiles": [
                {"key": "other", "label": "Main room", "model": "openai/gpt-4.1",
                 "conversation_id": SECRET_CONV + "-x"},
                {"key": "main", "label": "Main room",
                 "model": "anthropic/claude-sonnet-4-6",
                 "conversation_id": SECRET_CONV + "-y"}]},
        "place-unconfigured-01": {"schema_version": 1, "agent_id": "internal-d"},
        "place-norecord-01": {
            "schema_version": 1,
            "primary_conversation": {"mode": "implicit"}},
    }
    for name, data in docs.items():
        (root / f"{name}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def _ask(name: str) -> dict:
    return _LOOP.run_until_complete(server.place(being=name))


def case_route(tmp: Path) -> None:
    print("D — the route's answer")
    http = TestClient(server.app)
    fake = FakeLetta()
    with mock.patch.object(server, "client", fake), \
            mock.patch.object(local_body, "look", lambda host, port: "up"), \
            mock.patch.object(local_body, "server_health",
                              lambda host, port, timeout=None: "ready"):
        r = http.get("/api/place", params={"being": "place-local-01"})
    body = r.json() if r.status_code == 200 else {}
    check("D1 a local body: 200 and exactly the documented fields",
          r.status_code == 200 and set(body) == FIELDS, f"{r.status_code} {sorted(body)}")
    check("D2 a local body, server up: the exact handle, the menu's label, "
          "local, Desktop, up, not busy",
          body.get("model") == LOCAL and body.get("model_source") == "letta"
          and isinstance(body.get("model_label"), str)
          and body["model_label"].startswith("GLM-5.3-Flash")
          and body.get("hosting") == "local" and body.get("engine") == "llama.cpp"
          and body.get("machine") == "Desktop" and body.get("model_state") == "up"
          and body.get("provider") is None and body.get("busy") is False
          and body.get("conversation_label") == "Primary Conversation", str(body))
    check("D3 no agent id anywhere in the answer", SECRET_AGENT not in r.text)
    check("D2b ...and that rests on Letta's provider row, read once",
          fake.calls == ["agents.retrieve", "get:/v1/providers/"], str(fake.calls))

    for why, rows in (
            ("recorded at another machine",
             [{"name": "llamacpp-glm53", "base_url": "http://10.0.0.9:8118/v1"}]),
            ("not in Letta's list", [])):
        fake = FakeLetta(providers=rows)
        with mock.patch.object(server, "client", fake), \
                mock.patch.object(local_body, "look", lambda host, port: "up"), \
                mock.patch.object(local_body, "server_health",
                                  lambda host, port, timeout=None: "ready"):
            moved = http.get("/api/place", params={"being": "place-local-01"}).json()
        check(f"D11 this machine's server answers but the body's provider is {why}: "
              "NOT local, no machine, no state — the exact handle still shown",
              moved.get("hosting") == "unknown" and moved.get("machine") is None
              and moved.get("model_state") == "unknown" and moved.get("model") == LOCAL
              and moved.get("engine") == "llama.cpp" and "Desktop" not in str(moved),
              str(moved))

    class NoProviders(FakeLetta):
        def get(self, path, **_):
            self.calls.append(f"get:{path}")
            raise RuntimeError("provider list is away")

    with mock.patch.object(server, "client", NoProviders()), \
            mock.patch.object(local_body, "look", lambda host, port: "up"), \
            mock.patch.object(local_body, "server_health",
                              lambda host, port, timeout=None: "ready"):
        blind = http.get("/api/place", params={"being": "place-local-01"}).json()
    check("D12 a provider list that cannot be read: unknown where, never Desktop",
          blind.get("hosting") == "unknown" and blind.get("machine") is None
          and blind.get("model_state") == "unknown", str(blind))

    def away(agent_id, conversation_id):
        raise RuntimeError("letta is away")

    with mock.patch.object(server, "client", FakeLetta()), \
            mock.patch.object(server, "_turn_model_handle", away):
        twin = http.get("/api/place", params={"being": "place-twin-01"}).json()
    check("D13 two profiles share a label: the recorded model is the one under "
          "the Primary's KEY, not the first with that label",
          twin.get("model") == "anthropic/claude-sonnet-4-6"
          and twin.get("model_source") == "record"
          and twin.get("conversation_label") == "Main room", str(twin))

    fake = FakeLetta(model="openai/gpt-4o", pinned="openrouter/z-ai/glm-5.3")
    with mock.patch.object(server, "client", fake), \
            mock.patch.object(place_read, "COMPOSE_FILE",
                              _compose(tmp, '"z-ai/glm-5.3=mistral"')):
        r = http.get("/api/place", params={"being": "place-hosted-01"})
    body = r.json() if r.status_code == 200 else {}
    check("D4 a profile Primary on a locked OpenRouter row: the THREAD's model, "
          "hosted, OpenRouter, Mistral by the declared lock, n/a, no machine",
          body.get("model") == "openrouter/z-ai/glm-5.3"
          and body.get("conversation_label") == "Main room"
          and body.get("hosting") == "hosted" and body.get("route") == "OpenRouter"
          and body.get("provider") == "Mistral"
          and body.get("provider_basis") == "declared_lock"
          and body.get("machine") is None and body.get("model_state") == "n/a"
          and body.get("engine") is None, str(body))
    check("D5 no conversation id and no agent id in that answer",
          SECRET_CONV not in r.text and SECRET_AGENT not in r.text)
    with mock.patch.object(server, "client", fake), \
            mock.patch.object(place_read, "COMPOSE_FILE", _compose(tmp, '""')):
        body = http.get("/api/place", params={"being": "place-hosted-01"}).json()
    check("D6 the same row with no lock declared: provider null, route OpenRouter",
          body.get("provider") is None and body.get("route") == "OpenRouter"
          and body.get("hosting") == "hosted", str(body))

    with mock.patch.object(server, "client",
                           FakeLetta(model="openai/gpt-4o-2024-11-20")):
        dated = http.get("/api/place", params={"being": "place-dated-01"}).json()
    with mock.patch.object(server, "client", FakeLetta(model="openai/gpt-4o")):
        alias = http.get("/api/place", params={"being": "place-dated-01"}).json()
    check("D7 a dated snapshot and the plain alias are told apart, by handle "
          "and by label; Letta's model wins over a record that fell behind",
          dated.get("model") == "openai/gpt-4o-2024-11-20"
          and alias.get("model") == "openai/gpt-4o"
          and dated.get("model_label") != alias.get("model_label")
          and dated.get("provider") == "OpenAI" and alias.get("model_source") == "letta",
          f"{dated} {alias}")

    with mock.patch.object(server, "client", FakeLetta(model="vendor-x/unlisted")):
        body = http.get("/api/place", params={"being": "place-dated-01"}).json()
    check("D8 a handle the house cannot place: unknown, no label, no machine",
          body.get("model") == "vendor-x/unlisted" and body.get("hosting") == "unknown"
          and body.get("model_label") is None and body.get("model_state") == "unknown"
          and body.get("machine") is None and body.get("provider") is None, str(body))

    fake = FakeLetta()
    with mock.patch.object(server, "client", fake):
        body = http.get("/api/place", params={"being": "place-norecord-01"}).json()
    check("D9 no agent id and no recorded model: model null, unknown, and Letta "
          "is not asked", body.get("model") is None and body.get("model_source") is None
          and body.get("hosting") == "unknown" and body.get("model_state") == "unknown"
          and fake.calls == [], f"{body} {fake.calls}")

    for label, params in (("no name", {}), ("a blank name", {"being": "  "}),
                          ("a being that does not exist", {"being": "place-absent-01"}),
                          ("a name that is not a being name", {"being": "../x"}),
                          ("no Primary Conversation", {"being": "place-unconfigured-01"})):
        with mock.patch.object(server, "client", FakeLetta()):
            mine = http.get("/api/place", params=params)
            sibling = http.get("/api/primary-conversation", params=params)
        check(f"D10 {label}: the same status and body as /api/primary-conversation "
              f"({sibling.status_code})",
              mine.status_code == sibling.status_code and mine.status_code >= 400
              and mine.json() == sibling.json(),
              f"{mine.status_code} {mine.text} vs {sibling.status_code} {sibling.text}")


def case_read_only() -> None:
    print("E — a read: no lock, no lease, no write")
    fake = FakeLetta()
    touched: list[str] = []
    locks_before = dict(server._agent_locks)

    def never(name):
        def f(*a, **k):
            touched.append(name)
            raise AssertionError(name)
        return f

    with mock.patch.object(server, "client", fake), \
            mock.patch.object(server, "_get_lock", never("_get_lock")), \
            mock.patch.object(server.turn_lease_mod, "turn_lease", never("turn_lease")), \
            mock.patch.object(server.turn_lease_mod, "lease_busy", never("lease_busy")), \
            mock.patch.object(server, "_turn_store", never("_turn_store")), \
            mock.patch.object(local_body, "look", lambda host, port: "refused"), \
            mock.patch.object(local_body, "is_local", lambda host: True):
        down = _ask("place-local-01")
    check("E1 every address refused + provider recorded here -> not_running",
          down["model_state"] == "not_running" and down["hosting"] == "local", str(down))
    check("E2 the only Letta calls are the agent read and the provider list",
          fake.calls == ["agents.retrieve", "get:/v1/providers/"], str(fake.calls))
    check("E3 no lock made or taken, no lease asked, no turn store opened",
          touched == [] and server._agent_locks == locks_before, str(touched))
    src = inspect.getsource(server.place) + inspect.getsource(server._place_bounded)
    check("E4 the route's own source names no lock or lease taker",
          not any(word in src for word in (
              "_get_lock(", "turn_lease", "lease_busy", ".acquire(", "_turn_store(")))

    with mock.patch.object(server, "client", FakeLetta(providers=[
            {"name": "llamacpp-glm53", "base_url": "http://10.0.0.9:8118/v1"}])), \
            mock.patch.object(local_body, "look", lambda host, port: "refused"), \
            mock.patch.object(local_body, "is_local", lambda host: True):
        elsewhere = _ask("place-local-01")
    check("E5 a provider recorded at another machine -> unknown, never not_running, "
          "and not called local",
          elsewhere["model_state"] == "unknown" and elsewhere["hosting"] == "unknown"
          and elsewhere["machine"] is None, str(elsewhere))

    up = {"look": lambda host, port: "up",
          "server_health": lambda host, port, timeout=None: "ready"}
    server.turn_registry.begin("place-local-01", "probe")
    try:
        with mock.patch.object(server, "client", FakeLetta()), \
                mock.patch.multiple(local_body, **up):
            busy = _ask("place-local-01")
    finally:
        server.turn_registry.end("place-local-01")
    check("E6 a turn in the registry -> busy true", busy["busy"] is True, str(busy))

    held = asyncio.Lock()
    _LOOP.run_until_complete(held.acquire())
    try:
        with mock.patch.object(server, "client", FakeLetta()), \
                mock.patch.multiple(local_body, **up), \
                mock.patch.dict(server._agent_locks, {SECRET_AGENT: held}):
            locked = _ask("place-local-01")
            still_held = held.locked()
    finally:
        held.release()
    check("E7 a lock somebody else holds -> busy true, and it is still theirs",
          locked["busy"] is True and still_held, str(locked))


def case_clock() -> None:
    print("F — the clock")
    check("F0 the shipped bounds: Letta read 1.5 s, local look 1.0 s",
          server._PLACE_LETTA_READ_S == 1.5 and server._PLACE_LOCAL_LOOK_S == 1.0)
    release = threading.Event()
    started: list[float] = []

    def stalled(agent_id, conversation_id):
        started.append(time.monotonic())
        release.wait(20)
        return "openai/never-returned"

    try:
        with mock.patch.object(server, "client", FakeLetta()), \
                mock.patch.object(server, "_turn_model_handle", stalled), \
                mock.patch.object(local_body, "look", lambda host, port: "up"), \
                mock.patch.object(local_body, "server_health",
                                  lambda host, port, timeout=None: "ready"):
            t0 = time.monotonic()
            first = _ask("place-local-01")
            took = time.monotonic() - t0
            t1 = time.monotonic()
            second = _ask("place-local-01")
            took_second = time.monotonic() - t1
        check("F1 a Letta read that never comes back: answered within the bound",
              1.4 <= took < 2.3, f"{took:.2f}s")
        check("F2 ...from the house's record, and it says so",
              first["model"] == LOCAL and first["model_source"] == "record"
              and first["model_state"] == "up", str(first))
        check("F3 a second ask while that read is still out starts no second read "
              "and answers at once",
              len(started) == 1 and took_second < 0.5
              and second["model_source"] == "record",
              f"reads={len(started)} {took_second:.2f}s")
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while server._place_reads_out and time.monotonic() < deadline:
        time.sleep(0.02)
    check("F4 once the read comes back the next ask reads again",
          not server._place_reads_out)

    release = threading.Event()

    def slow_look(host, port):
        release.wait(20)
        return "up"

    try:
        with mock.patch.object(server, "client", FakeLetta()), \
                mock.patch.object(local_body, "look", slow_look):
            t0 = time.monotonic()
            got = _ask("place-local-01")
            took = time.monotonic() - t0
        check("F5 a local look that never comes back: unknown (state, where and "
              "machine), within its bound",
              got["model_state"] == "unknown" and got["model"] == LOCAL
              and got["hosting"] == "unknown" and got["machine"] is None
              and 0.9 <= took < 1.8, f"{took:.2f}s {got}")
    finally:
        release.set()

    def broken(agent_id, conversation_id):
        raise RuntimeError("letta is away")

    with mock.patch.object(server, "client", FakeLetta()), \
            mock.patch.object(server, "_turn_model_handle", broken), \
            mock.patch.object(local_body, "look", lambda host, port: "up"), \
            mock.patch.object(local_body, "server_health",
                              lambda host, port, timeout=None: "ready"):
        got = _ask("place-local-01")
    check("F6 a Letta read that raises is not an error: the record answers",
          got["model"] == LOCAL and got["model_source"] == "record", str(got))


def main() -> int:
    print("GET /api/place and scripts/place_read.py — hermetic units")
    check("00 server was imported against the synthetic .env.letta",
          _ENV_FIXTURE.served >= 1 and not _ENV_FIXTURE.blocked,
          f"served={_ENV_FIXTURE.served} blocked={_ENV_FIXTURE.blocked}")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        beings = tmp / "beings"
        beings.mkdir()
        _manifests(beings)
        case_classify(tmp)
        case_pins(tmp)
        case_local_state()
        with mock.patch.object(being_config, "BEINGS_ROOT", beings), \
                mock.patch.object(local_body, "roster_ports", lambda path=None: dict(PORTS)), \
                mock.patch.object(local_body, "roster_table",
                                  lambda path=None: {"glm-5.3-flash": ("glm53", 8118)}):
            case_route(tmp)
            case_read_only()
            case_clock()
    time.sleep(0.1)
    print(f"\n{'ALL CHECKS PASSED' if not _fails else f'{_fails} CHECK(S) FAILED'}")
    return 1 if _fails else 0


if __name__ == "__main__":
    sys.exit(main())
