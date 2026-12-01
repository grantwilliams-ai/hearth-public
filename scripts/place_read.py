#!/usr/bin/env python3
"""Where a being's model runs and who serves it — the facts behind GET /api/place.

The phone (Hearthline) knows a being by NAME only and, before the Steward
speaks, has to say which model the being is on, whether that model is in the
house or outside it, who serves it, and — for a model in the house — whether
its server is up. Until now those facts existed only inside the turn path
(server.py's local-model look) and in the bulk /api/agents list. This module
answers them for ONE model handle from what the house already knows:

    classify(handle)     -> local or hosted BY THE HANDLE, the engine or the
                            route, and the serving provider when the house
                            can name it. For a roster llama.cpp body "local"
                            is the roster's word only; the route confirms it
                            against Letta's provider row before saying so
    local_state(handle)  -> "up" | "loading" | "not_running" | "unknown" for a
                            roster llama.cpp body, by scripts/local_body.py's
                            own looks (a connect, one GET /health)
    declared_pin(handle) -> the provider an OpenRouter row is LOCKED to in
                            docker-compose.letta.yml (HEARTH_OPENROUTER_PINS)

What "provider" means here, and its limits (said in `provider_basis`):
  - "declared_lock": an OpenRouter row with a lock DECLARED in the compose
    file. The lock is installed in the Letta container only by a recreate
    (docs/MODEL_SETTINGS.md §6); `ops/check_openrouter_pin.sh --deployed` and
    the restart smoke's `openrouter lock` line are the proof that the
    installed lock matches the declared one. This read does not run them.
  - "letta_provider": a handle whose prefix is one of Letta's direct API
    providers (anthropic/, openai/, google_ai/). The name is the provider
    Letta calls; the address behind it is not looked at.
  - None: an OpenRouter row with no lock. OpenRouter chooses the server per
    request among those the account allows, and tells only the caller of that
    request; the house keeps no record of it. `provider` is then None.

Everything uncertain is "unknown" or None — never a guess. Nothing is sent to
a model, no model is called, started or stopped, no Letta call is made here
(a caller may pass `confirm_fn`, see local_state). Stdlib plus two house
modules. Never raises.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import local_body
import orchestra_common as oc

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = REPO_ROOT / "docker-compose.letta.yml"
_PIN_READER_FILE = REPO_ROOT / "ops" / "letta_patches" / "check_openrouter_pin_body.py"

OLLAMA_PREFIX = "ollama/"
ROUTER_PREFIX = "openrouter/"
# Letta's direct API providers, by handle prefix -> the name shown.
DIRECT_PROVIDERS = {"anthropic": "Anthropic", "openai": "OpenAI",
                    "google_ai": "Google"}
# OpenRouter provider slugs -> the name shown. A slug not listed is shown as
# written, so a new lock never reads as "unknown".
PIN_LABELS = {"mistral": "Mistral", "z-ai": "Z.ai", "alibaba": "Alibaba"}
# One GET /health per address; local_body's own default is 1.5 s.
HEALTH_TIMEOUT_S = 0.8

_pin_reader: dict = {"fn": None}


def _compose_pins_fn():
    """ops/letta_patches/check_openrouter_pin_body.compose_pins — the reader
    the restart smoke uses — loaded by path (ops/ is not on the server's
    import path). None when it cannot be loaded. A load that worked is kept;
    one that failed is NOT remembered, so the next call tries again (one
    failed file open — a reader that was away at start is found later)."""
    if _pin_reader["fn"] is None:
        try:
            spec = importlib.util.spec_from_file_location(
                "_hearth_compose_pin_reader", _PIN_READER_FILE)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _pin_reader["fn"] = module.compose_pins
        except Exception:  # noqa: BLE001 — no reader: no lock is claimed
            return None
    return _pin_reader["fn"]


def declared_pins(compose_path: Path | None = None) -> dict[str, str]:
    """model -> provider slug, as DECLARED on the compose file's
    HEARTH_OPENROUTER_PINS line. Same rule as the lock itself
    (ops/letta_patches/hearth_openrouter_pin.parse_pins): lower-cased
    `model=provider` pairs; a malformed pair is dropped; a model named twice
    with two providers is dropped. {} for an unreadable file or line."""
    try:
        reader = _compose_pins_fn()
        if reader is None:
            return {}
        value = reader((compose_path or COMPOSE_FILE).read_text(encoding="utf-8"))
        pins: dict[str, str] = {}
        refused: set[str] = set()
        for entry in value.split(",") if value and value.strip() else ():
            pair = entry.strip().lower().split("=")
            if (len(pair) != 2 or not pair[0].strip()
                    or re.search(r"\s", pair[0].strip())
                    or not re.fullmatch(r"[a-z0-9][a-z0-9/-]*", pair[1].strip())):
                continue
            model, slug = (part.strip() for part in pair)
            if model in refused or (model in pins and pins[model] != slug):
                pins.pop(model, None)
                refused.add(model)
            else:
                pins[model] = slug
        return pins
    except Exception:  # noqa: BLE001
        return {}


def declared_pin(handle, compose_path: Path | None = None) -> str | None:
    """The provider slug an OpenRouter handle is locked to in the compose
    file, or None (not an OpenRouter handle, no lock, unreadable)."""
    try:
        if not (isinstance(handle, str) and handle.startswith(ROUTER_PREFIX)):
            return None
        model = handle[len(ROUTER_PREFIX):].strip().lower()
        return declared_pins(compose_path).get(model) if model else None
    except Exception:  # noqa: BLE001
        return None


def classify(handle, *, ports: dict | None = None,
             compose_path: Path | None = None) -> dict:
    """{"hosting", "engine", "route", "provider", "provider_basis"} for one
    model handle. `hosting` is "local" (a roster llama.cpp body or an Ollama
    model), "hosted" (an API handle) or "unknown" (no handle, an
    `openai-proxy/` alias the roster does not name, any other prefix).
    `ports` and `compose_path` are test seams."""
    out = {"hosting": "unknown", "engine": None, "route": None,
           "provider": None, "provider_basis": None}
    try:
        if not isinstance(handle, str) or not handle.strip():
            return out
        alias = local_body.alias_of(handle)
        if alias is not None:
            table = local_body.roster_ports() if ports is None else ports
            if table.get(alias):
                out.update(hosting="local", engine="llama.cpp")
            return out
        if handle.startswith(OLLAMA_PREFIX):
            out.update(hosting="local", engine="ollama")
            return out
        if not oc.is_api_model_handle(handle):
            return out
        out["hosting"] = "hosted"
        prefix = handle.split("/", 1)[0]
        if prefix == "openrouter":
            out["route"] = "OpenRouter"
            slug = declared_pin(handle, compose_path)
            if slug:
                out.update(provider=PIN_LABELS.get(slug, slug),
                           provider_basis="declared_lock")
        elif prefix in DIRECT_PROVIDERS:
            out.update(provider=DIRECT_PROVIDERS[prefix],
                       provider_basis="letta_provider")
        return out
    except Exception:  # noqa: BLE001
        return {"hosting": "unknown", "engine": None, "route": None,
                "provider": None, "provider_basis": None}


def local_state(handle, *, ports: dict | None = None, look_fn=None,
                local_fn=None, health_fn=None, confirm_fn=None) -> str:
    """"up" | "loading" | "not_running" | "unknown" for a roster llama.cpp
    handle; "unknown" for any other handle.

    "not_running" is local_body.not_serving's proof (every server and warm
    proxy address refused). "up" and "loading" are the server's own answer to
    one GET /health (200, or 503 "Loading model"), asked on the bridge and
    then on loopback. A timeout, any other answer, or a warm proxy that
    listens while the server port refuses is "unknown".

    `confirm_fn(handle) -> bool`, when given, is asked before ANY of the three
    definite answers: is Letta's provider for this body recorded at this
    machine's own port (local_body.provider_points_here)? Without a yes the
    answer is "unknown" — "up" included: a body re-pointed at another machine
    while this machine's server still runs is not "up here". The other
    arguments are local_body's test seams."""
    try:
        alias = local_body.alias_of(handle)
        if alias is None:
            return "unknown"
        table = local_body.roster_ports() if ports is None else ports
        port = table.get(alias)
        if not port:
            return "unknown"

        def confirmed(word: str) -> str:
            if confirm_fn is None:
                return word
            try:
                return word if confirm_fn(handle) is True else "unknown"
            except Exception:  # noqa: BLE001
                return "unknown"

        if local_body.not_serving(handle, ports=table, look_fn=look_fn,
                                  local_fn=local_fn):
            return confirmed("not_running")
        ask = health_fn or (lambda host, p: local_body.server_health(
            host, p, timeout=HEALTH_TIMEOUT_S))
        for host in (local_body.BRIDGE, "127.0.0.1"):
            answer = ask(host, port)
            if answer == "ready":
                return confirmed("up")
            if answer == "loading":
                return confirmed("loading")
            if answer == "refused":
                continue
            return "unknown"
        return "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"
