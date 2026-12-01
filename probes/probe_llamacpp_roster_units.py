#!/usr/bin/env python3
"""Hermetic units — every llama.cpp body's repo entries agree with each other.

Admitting a Helm body to the Hearth is six hand-made entries in this repo (HEARTH_STATE
§21, "what adding a body takes", and its 2026-10-07 addition learned admitting dsv41):
the registrar's ROSTER row, the gate's ENDPOINTS row, a profile inside "aliases", an
overlay window, the rebuilt spec table, and a model_options.json menu row. Three of the
ways to get one wrong fail SILENTLY, long after the commit:

  * an alias with no overlay entry, or an overlay entry the BUILT spec table (the file
    Letta's container mounts) does not carry: Letta stamps the alias 30,000 when its
    provider is first created, and a being on it holds 17,000 instead of 118,000/249,000;
  * a profile entry outside "aliases", or none at all: model_swap.llamacpp_profile finds
    nothing, and Letta's default temperature 1.0 is sent instead of the card's;
  * a registrar key the gate does not know, or knows on another port: neither the gate
    nor the warm-wake probe can run it (their --key choices are the gate's ENDPOINTS).

And the allow-list: a handle missing from model_options.json is refused by POST
/api/agent/model, so the gate's H1 leg fails and no being can be switched onto the body.

What is NOT a failure: a registered body that is not on the menu. A failed gate is rolled
back by reverting that body's `model_options:` commit alone (one revert, by design), which
leaves its plumbing registered but unoffered; that state is reported as a WARN. The reverse
IS a failure: a menu row (an offered body) whose plumbing is incomplete.

NO Letta, NO model server, NO network, NO GPU, nothing under /mnt/vault: this reads the
repo's own files and calls the pure functions that consume them
(model_swap.llamacpp_profile, model_swap.llamacpp_target_window, the registrar's
base_url_for). The gate's ENDPOINTS literal is read from its source with ast, never
imported (importing the gate pulls in provisioner and a Letta client).

Part A holds for every registered body, and finds anything half-registered (an overlay
entry, profile or menu row whose alias has no registrar row: Kimi's M6, qwen3-32b-128k).
Part B pins the two bodies admitted on 2026-10-08 (Qwen3.5-27B, GLM-5.3-Flash) and the
one of 2026-10-09 (Qwen3.6-35B-A3B) to the values their admission packs chose. Part C pins Grant's 2026-10-08 decision that the
Qwen3.5-122B is served thinking off: its profile must move with its Helm knob. Part D
pins the forms the Steward heard (2026-10-09): each such body's profile carries the
temperature of that form and NAMES the Helm knob that makes the server serve it — for
four weeks DeepSeek V4 Flash's profile read "off (the server's default)" while
llama-server's own default made it think through the Hearth (its gate of 2026-10-09, a
PASS: 17-94 reasoning chunks on four of its ten turns). Part R
replays the intended rollback in memory — each admitted body's menu row removed, its
plumbing kept — and requires every part-A check to stay green.

Run:  .venv/bin/python probes/probe_llamacpp_roster_units.py
"""
from __future__ import annotations

import ast
import importlib.util
import json
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import model_swap  # noqa: E402  (stdlib only; reads ops/llamacpp_profiles.json on each call)

_spec = importlib.util.spec_from_file_location("reg", REPO / "ops" / "register_llamacpp_providers.py")
reg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reg)

PREFIX = model_swap.LLAMACPP_HANDLE_PREFIX   # "openai-proxy/"
results: list[tuple[str, bool]] = []

# The bodies admitted 2026-10-08 and 2026-10-09 — key, alias, port, unit, served window, a being gets, temperature,
# thinking word.
BODIES = [
    ("qwen35-27b", "qwen3.5-27b", 8138, "qwen35-27b", 262144, 249000, 0.7, "off"),
    ("glm53", "glm-5.3-flash", 8118, "glm53-flash", 131072, 118000, 1.0, "on"),
    ("qwen36a3b", "qwen3.6-35b-a3b", 8119, "qwen36-35b-a3b", 262144, 249000, 0.7, "off"),   # 2026-10-09
]

# The forms the Steward heard (2026-10-09) — alias, the temperature of that form, the Helm knob (NAME=value, in the
# body's knob file under /mnt/vault/models/gguf/) that makes the server default to it. The installed Letta request
# mapping still needs read-back: profiles describe knobs, while live form checks establish the actual turn behavior.
TESTED_FORMS = [
    ("deepseek-v4-flash", 1.0, "DSV4_THINK=off"),
    ("deepseek-v4-flash-2box", 1.0, "DSV4S_THINK=off"),
    ("qwen3.6-27b", 0.7, "Q36_THINK=off"),
    ("qwen3.6-35b-a3b", 0.7, "Q36A3B_THINK=off"),
]

# Bodies that must NOT be on the menu (alias, why). Their registrar / overlay / profile entries are kept on purpose.
KEPT_OFF_MENU = [
    ("mistral-small-4", "its template refuses the Hearth's own notes; Grant, 2026-09-29: keep Mistral out"),
    ("qwen3.6-35b-a3b", "not admitted yet: its knob pack is not installed and its gates are owed"),
]

def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok)))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok or not detail else f"   <- {detail}"))


def guarded(name: str, fn) -> None:
    """Run one check; a missing entry is a FAIL with its exception type, never a crash."""
    try:
        ok, detail = fn()
    except Exception as exc:  # noqa: BLE001 — a KeyError here IS the finding
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    check(name, ok, detail)


def load_json(rel: str):
    return json.loads((REPO / rel).read_text(encoding="utf-8"))


def gate_endpoints() -> dict:
    """The gate's ENDPOINTS literal, from its source; never imported."""
    tree = ast.parse((REPO / "probes" / "probe_llamacpp_gate.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "ENDPOINTS" for t in node.targets):
            return ast.literal_eval(node.value)
    raise LookupError("no ENDPOINTS literal in probes/probe_llamacpp_gate.py")


def positive_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def roster_checks(roster, endpoints, overlay, built, profiles, menu):
    """Every part-A invariant over one snapshot of the six files. Pure (no I/O), so part R
    can replay a rollback state through it. Returns ([(name, ok, detail)], [warning])."""
    checks: list[tuple[str, bool, str]] = []
    warnings: list[str] = []

    def add(name: str, ok, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    aliases = [a for a, _ in roster.values()]
    ports = [p for _, p in roster.values()]
    key_of = {a: k for k, (a, _) in roster.items()}
    add("A0 one registrar row per alias and per port (one provider name per alias, forever)",
        len(set(aliases)) == len(aliases) and len(set(ports)) == len(ports),
        f"aliases={sorted(a for a in aliases if aliases.count(a) > 1)} "
        f"ports={sorted(p for p in ports if ports.count(p) > 1)}")
    bad = [k for k, (_, port) in roster.items() if k not in endpoints or endpoints[k][1] != port]
    add("A1 every registrar key is a gate key on the same port", not bad, f"{bad}")
    bad = [a for a in aliases if not (isinstance(overlay.get(a), dict) and all(
        positive_int(overlay[a].get(f)) for f in ("max_input_tokens", "max_output_tokens", "max_tokens")))]
    add("A2 every alias has an overlay window (positive input / output / max_tokens)", not bad, f"{bad}")
    bad = [a for a in aliases if a in overlay and built.get(a) != overlay[a]]
    add("A3 the built spec table carries every alias's overlay entry exactly "
        "(else Letta stamps 30,000 at provider create)", not bad, f"stale or missing: {bad}")
    offered = sorted(v[len(PREFIX):] for v in menu if isinstance(v, str) and v.startswith(PREFIX))
    incomplete = []
    for a in offered:
        k = key_of.get(a)
        missing = [what for what, ok in (
            ("registrar row", k is not None),
            ("gate key on its port", k is not None and k in endpoints and endpoints[k][1] == roster[k][1]),
            ("overlay window", isinstance(overlay.get(a), dict)),
            ("built spec row", a in overlay and built.get(a) == overlay[a]),
        ) if not ok]
        if missing:
            incomplete.append(f"{a}: no {', '.join(missing)}")
    add("A4 every offered openai-proxy menu row has its plumbing (registrar row, gate key, overlay, built table)",
        not incomplete, f"{incomplete}")
    unoffered = sorted(a for a in aliases if PREFIX + a not in menu)
    if unoffered:
        warnings.append(f"registered but not offered on the menu (allowed: a failed gate's menu revert): {unoffered}")
    bad = [a for a in aliases if a in overlay
           and model_swap.llamacpp_target_window(overlay[a].get("max_input_tokens")) is None]
    add("A5 every declared window leaves a being a usable window (served - 12,288)", not bad, f"{bad}")
    top = sorted(k for k in profiles if not k.startswith("_"))
    bad = [a for a, e in (profiles.get("aliases") or {}).items()
           if not (isinstance(e, dict) and isinstance(e.get("temperature"), (int, float))
                   and not isinstance(e.get("temperature"), bool))]
    add("A6 profiles: every entry sits inside \"aliases\" and carries a numeric temperature",
        top == ["aliases"] and not bad, f"top-level={top} no-temperature={bad}")
    registered = set(aliases)
    half = sorted(
        {a for a, v in overlay.items()
         if isinstance(v, dict) and "llama.cpp" in str(v.get("_hearth_note", "")) and a not in registered}
        | {a for a in (profiles.get("aliases") or {}) if a not in registered}
        | {a for a in offered if a not in registered})
    add("A7 nothing half-registered (Kimi M6): every llama.cpp overlay entry, profile and openai-proxy "
        "menu row names a registrar alias", not half, f"{half}")
    no_profile = sorted(set(aliases) - set(profiles.get("aliases") or {}))
    add("A8 every registrar alias has a sampling profile (else Letta's default 1.0 replaces the card's temperature)",
        not no_profile, f"{no_profile}")
    return checks, warnings


def main() -> int:
    roster = reg.ROSTER
    endpoints = gate_endpoints()
    overlay = load_json("ops/model_specs/overlay.json")["models"]
    built = load_json("ops/model_specs/model_prices_and_context_window.json")
    profiles = load_json("ops/llamacpp_profiles.json")
    options = load_json("model_options.json")
    menu = {e.get("value"): e for e in options.get("local_models", []) if isinstance(e, dict)}

    print(f"A. every registered body ({len(roster)} registrar rows)")
    checks_a, warns_a = roster_checks(roster, endpoints, overlay, built, profiles, menu)
    for name, ok, detail in checks_a:
        check(name, ok, detail)
    for w in warns_a:
        print(f"  WARN  {w}")

    print("B. the bodies admitted 2026-10-08 and 2026-10-09")
    for key, alias, port, unit, served, gets, temp, think in BODIES:
        handle = PREFIX + alias
        guarded(f"B {key}: registrar row {key!r} -> ({alias!r}, {port})",
                lambda: (roster[key] == (alias, port), f"{roster.get(key)}"))
        guarded(f"B {key}: gate key {key!r} -> unit {unit!r}, port {port}",
                lambda: (endpoints[key] == (unit, port), f"{endpoints.get(key)}"))
        guarded(f"B {key}: provider base_url is the warm proxy :{port + 10000} (the start script's PORT+10000)",
                lambda: (reg.base_url_for(key, False) == f"http://host.docker.internal:{port + 10000}/v1",
                         reg.base_url_for(key, False)))
        guarded(f"B {key}: provider name, handle and direct endpoint match the admission contract",
                lambda: (reg.provider_name(key) == f"llamacpp-{key}"
                         and reg.handle_for(key) == handle
                         and reg.base_url_for(key, True) == f"http://host.docker.internal:{port}/v1",
                         "provider metadata drift"))
        guarded(f"B {key}: overlay declares {served} (output 8192) and the built table carries it",
                lambda: (overlay[alias]["max_input_tokens"] == served
                         and overlay[alias]["max_output_tokens"] == overlay[alias]["max_tokens"] == 8192
                         and built.get(alias) == overlay[alias],
                         f"overlay={overlay.get(alias, {}).get('max_input_tokens')} built={'yes' if alias in built else 'no'}"))
        guarded(f"B {key}: declares OpenAI chat completions and tool calling",
                lambda: (overlay[alias].get("litellm_provider") == "openai"
                         and overlay[alias].get("mode") == "chat"
                         and overlay[alias].get("supported_endpoints") == ["/v1/chat/completions"]
                         and overlay[alias].get("supports_function_calling") is True,
                         "endpoint/provider/tool contract drift"))
        guarded(f"B {key}: a being on {handle} holds {gets:,}",
                lambda: (model_swap.llamacpp_target_window(overlay[alias]["max_input_tokens"]) == gets,
                         f"{model_swap.llamacpp_target_window(overlay[alias]['max_input_tokens'])}"))
        guarded(f"B {key}: model_swap.llamacpp_profile({handle!r}) -> temperature {temp}, thinking {think}",
                lambda: ((model_swap.llamacpp_profile(handle) or {}).get("temperature") == temp
                         and str((model_swap.llamacpp_profile(handle) or {}).get("thinking", "")).startswith(think),
                         f"{model_swap.llamacpp_profile(handle)}"))
        guarded(f"B {key}: the profile cites its card (_meta.sources)",
                lambda: (bool(str(profiles["_meta"]["sources"].get(alias, "")).strip()), "no source line"))
        # Offered or deliberately unoffered: an unoffered body (its menu row reverted after a failed gate) is part A's
        # WARN, not a failure. Not the standing_note mark either: probes/probe_standing_note_units.py pins every mark
        # against what the live notes file actually sends, so a body's mark lands with its notes, at move-in.
        guarded(f"B {key}: menu row {handle}, if offered, carries a label",
                lambda: (handle not in menu or bool(str(menu[handle].get("label", "")).strip()),
                         f"{menu.get(handle)}"))

    print("C. the Qwen3.5-122B is served thinking off (Grant, 2026-10-08)")
    q122 = PREFIX + "qwen3.5-122b"
    guarded(f"C qwen122: model_swap.llamacpp_profile({q122!r}) -> temperature 0.7, thinking off "
            "(the card's non-thinking temperature; it goes with the knob Q122_THINK=off)",
            lambda: ((model_swap.llamacpp_profile(q122) or {}).get("temperature") == 0.7
                     and str((model_swap.llamacpp_profile(q122) or {}).get("thinking", "")).startswith("off"),
                     f"{model_swap.llamacpp_profile(q122)}"))
    guarded("C qwen122: its declared window stays 262144 (a being gets 249,000)",
            lambda: (overlay["qwen3.5-122b"]["max_input_tokens"] == 262144
                     and model_swap.llamacpp_target_window(262144) == 249000,
                     f"{overlay.get('qwen3.5-122b', {}).get('max_input_tokens')}"))

    print("D. the tested forms (2026-10-09): served thinking off, and the profile names the knob that makes it so")
    for alias, temp, knob in TESTED_FORMS:
        handle = PREFIX + alias
        guarded(f"D {alias}: model_swap.llamacpp_profile({handle!r}) -> temperature {temp}, thinking off, "
                f"naming the Helm knob {knob}",
                lambda: ((model_swap.llamacpp_profile(handle) or {}).get("temperature") == temp
                         and str((model_swap.llamacpp_profile(handle) or {}).get("thinking", "")).startswith("off")
                         and knob in str((model_swap.llamacpp_profile(handle) or {}).get("thinking", "")),
                         f"{model_swap.llamacpp_profile(handle)}"))

    print("R. the intended rollback — one body's menu row reverted, its plumbing kept")
    for key, alias, *_ in BODIES:
        rolled = {v: e for v, e in menu.items() if v != PREFIX + alias}
        checks_r, warns_r = roster_checks(roster, endpoints, overlay, built, profiles, rolled)
        failed = [n.split()[0] for n, ok, _ in checks_r if not ok]
        check(f"R {key}: with only its menu row reverted every part-A check stays green, and it is reported unoffered",
              not failed and any(alias in w for w in warns_r), f"failed={failed} warnings={warns_r}")

    print("M. bodies kept off the menu on purpose — their plumbing stays, so offering one later is one menu row")
    for alias, why in KEPT_OFF_MENU:
        check(f"M {alias}: not offered on the menu ({why}), still registered with an overlay window and a profile",
              PREFIX + alias not in menu and alias in [a for a, _ in roster.values()]
              and isinstance(overlay.get(alias), dict) and alias in (profiles.get("aliases") or {}),
              f"on the menu: {PREFIX + alias in menu}")

    passed = sum(1 for _, ok in results if ok)
    print("\n" + "=" * 66)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 66)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
