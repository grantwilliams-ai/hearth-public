#!/usr/bin/env python3
"""Probe — the API roster additions of 2026-10-08 (Phase 2, Stream L).

Hermetic units: no live Letta, no network, no writes outside a tempdir. The
repo's own model_options.json and ops/model_specs/overlay.json are READ for the
roster-wide fence (section J); everything else uses synthetic names.

I. The spec overlay is keyed by the MODEL part of a handle — everything after
   the provider segment, the way Letta names a handle (`<provider>/<model>`,
   letta/schemas/providers/base.py get_handle) and the way it looks a model up
   in its own spec file. An OpenRouter handle's model part keeps its vendor
   (`openrouter/deepseek/deepseek-v4.1-flash` -> `deepseek/deepseek-v4.1-flash`),
   so an OpenRouter "API twin" of a local body can never pick up that body's
   overlay entry (`deepseek-v4.1-flash`). Before the fix,
   model_swap.corrected_max_output stripped to the LAST path segment, and the
   twin silently took the llama.cpp body's 8,192 reply budget at provision and
   at every swap, instead of the 16,384 Letta gives an OpenRouter handle.

J. Roster-wide fence (real files): no two rostered handles from different
   providers share an overlay entry. That is the general form of the bug in I —
   one body's correction landing on another provider's handle.

M. Who was admitted on 2026-10-08 (real model_options.json, then mutated copies):
   the eight rows that passed the fitness gate are on the menu (GLM 5.3 via
   OpenRouter joined the first seven later that day) as whole pinned entries,
   labels included; the three kept out (the replaced 0423 DeepSeek V4 Pro, the
   Qwen3.5-27B twin that never replies after a tool, GLM 5.3 on Mistral that no
   turn can run on) are in no group — every top-level list is walked, not two
   named ones; no handle appears twice (a mislabelled copy cannot hide behind an
   honest row); and Grant's four critical rows are present exactly as they were.
   M2 proves the fence catches each drift by name.

Run:  .venv/bin/python probes/probe_api_roster_units.py
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "scripts"))

import model_swap  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


def _model_part(handle: str) -> str:
    """Everything after the provider segment (the key the overlay uses)."""
    return handle.split("/", 1)[-1]


# ---- M. who was admitted on 2026-10-08 (Stream L), and what stays out --------
# The fitness gate decides admission; this pins its outcome so a row it kept out
# cannot drift back by hand (Grok, post-landing review): the eight that passed,
# the three kept out with the reason, and Grant's four critical rows, which he
# asked to stay exactly as they are (whole entries, as they stood before and
# after the additions).
def _entry(label: str, value: str) -> dict:
    return {"label": label, "value": value}


# Whole entries, as admitted: the label is part of the record (it is what keeps
# the Steward from confusing, say, the full GLM 5.3 with the local Flash body).
ADMITTED = {e["value"]: e for e in (
    _entry("Claude Sonnet 5.5 (OpenRouter)", "openrouter/anthropic/claude-sonnet-5.5"),
    _entry("Claude Opus 5.5 (OpenRouter)", "openrouter/anthropic/claude-opus-5.5"),
    _entry("DeepSeek V4.1 Flash (OpenRouter · API twin)", "openrouter/deepseek/deepseek-v4.1-flash"),
    _entry("DeepSeek V4 Pro 0813 (OpenRouter)", "openrouter/deepseek/deepseek-v4-pro-0813"),
    _entry("DeepSeek V4 Flash 0731 (OpenRouter · API twin)", "openrouter/deepseek/deepseek-v4-flash-0731"),
    _entry("Qwen3.5-122B (OpenRouter · API twin · Alibaba only)", "openrouter/qwen/qwen3.5-122b-a10b"),
    _entry("Qwen3.5-397B (OpenRouter · API twin)", "openrouter/qwen/qwen3.5-397b-a17b"),
    # Grant chose OpenRouter for GLM 5.3 after its Mistral-key route proved
    # blocked; the strict gate passed it later on 2026-10-08 (served by Fireworks).
    _entry("GLM 5.3 full (OpenRouter · 1M · full-size twin of local GLM-5.3-Flash)",
           "openrouter/z-ai/glm-5.3"),
)}
KEPT_OUT = {
    "openrouter/deepseek/deepseek-v4-pro": "the 0423 snapshot, replaced by deepseek-v4-pro-0813",
    "openrouter/qwen/qwen3.5-27b": "never replies after a tool return (fitness gate FAIL 3/3)",
    "mistral/zai-glm-5-3": "Letta 0.16.8 always sends the OpenAI `user` field and Mistral refuses it (HTTP 422)",
}
CRITICAL = {
    "google_ai/gemini-3-flash-preview":
        {"label": "Gemini 3 Flash (preview)", "value": "google_ai/gemini-3-flash-preview"},
    "google_ai/gemini-3.1-pro-preview":
        {"label": "Gemini 3.1 Pro", "value": "google_ai/gemini-3.1-pro-preview"},
    "openai/gpt-4o-2024-11-20":
        {"label": "GPT-4o (2024-11-20)", "value": "openai/gpt-4o-2024-11-20", "standing_note": "memory"},
    "anthropic/claude-sonnet-4-6":
        {"label": "Claude Sonnet 4.6", "value": "anthropic/claude-sonnet-4-6"},
}


def _menu_rows(mo: dict) -> list:
    """(group, entry) for every dict row of EVERY top-level list in the menu —
    not two named groups, so a row added under a new group cannot hide."""
    return [(group, e) for group, items in (mo or {}).items() if isinstance(items, list)
            for e in items if isinstance(e, dict)]


def menu_admission_problems(mo: dict) -> list:
    """Every way `mo` (a model_options.json document) departs from the admission
    record above. Empty list = the menu is exactly what the gate decided.

    Checks every row of every top-level list; a handle that appears more than
    once is reported (a dict keyed by value would silently keep only one of an
    honest row and a mislabelled copy); admitted and critical rows must sit in
    api_models as their whole pinned entries, every copy of them included."""
    rows = _menu_rows(mo)
    groups_of: dict = {}
    for group, e in rows:
        if e.get("value") is not None:
            groups_of.setdefault(e.get("value"), []).append(group)
    problems = [f"duplicate menu rows for {h} ({len(gs)}: {', '.join(gs)})"
                for h, gs in groups_of.items() if len(gs) > 1]

    def _pinned(kind, pins):
        for h, want in pins.items():
            got = [e for g, e in rows if g == "api_models" and e.get("value") == h]
            if not got:
                problems.append(f"{kind} {h} is missing from api_models")
            for e in got:
                if e.get("label") != want["label"]:
                    problems.append(f"{kind} {h} label changed to {e.get('label')!r}")
                elif e != want:
                    problems.append(f"{kind} {h} entry changed")

    _pinned("admitted row", ADMITTED)
    for h, why in KEPT_OUT.items():
        if h in groups_of:
            problems.append(f"{h} is on the menu ({', '.join(groups_of[h])}) but was kept out: {why}")
    _pinned("critical row", CRITICAL)
    return problems


def main() -> int:
    # ---- I. corrected_max_output keys the overlay by the model part --------
    # Synthetic overlay: one local-body alias and one vendor-qualified key.
    with tempfile.TemporaryDirectory() as td:
        ov = Path(td) / "overlay.json"
        ov.write_text(json.dumps({"models": {
            "test-body-7b": {"max_input_tokens": 131072,
                             "max_output_tokens": 8192, "max_tokens": 8192},
            "acme/test-tuned-9b": {"max_input_tokens": 262144,
                                   "max_output_tokens": 32768, "max_tokens": 32768},
        }}), encoding="utf-8")
        with mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", ov):
            got = model_swap.corrected_max_output("openrouter/acme/test-body-7b")
            check("I1 an OpenRouter twin never takes a local alias's overlay entry",
                  got is None, f"openrouter/acme/test-body-7b -> {got} (expected None)")
            got = model_swap.corrected_max_output("openrouter/acme/test-tuned-9b")
            check("I1b a key naming the full model part (vendor included) does match",
                  got == 32768, f"openrouter/acme/test-tuned-9b -> {got}")
            got = model_swap.corrected_max_output("openai-proxy/test-body-7b")
            check("I2 the local body itself still gets its entry (openai-proxy/<alias>)",
                  got == 8192, f"openai-proxy/test-body-7b -> {got}")
            got = model_swap.corrected_max_output("openai/test-body-7b")
            check("I2b a one-segment model part matches on any provider (openai/<model>)",
                  got == 8192, f"openai/test-body-7b -> {got}")
            got = model_swap.corrected_max_output("test-body-7b")
            check("I2c a bare name (no provider) still resolves",
                  got == 8192, f"test-body-7b -> {got}")
            bad = [model_swap.corrected_max_output(h) for h in (None, "", 123, "openrouter/")]
            check("I3 malformed / empty handles -> None, never raises",
                  bad == [None, None, None, None], f"got {bad}")

    # ---- J. roster-wide: no overlay entry is shared across providers ------
    mo = json.loads((REPO / "model_options.json").read_text(encoding="utf-8"))
    overlay = json.loads((REPO / "ops" / "model_specs" / "overlay.json")
                         .read_text(encoding="utf-8")).get("models") or {}
    handles = [e["value"] for group in ("api_models", "local_models")
               for e in (mo.get(group) or [])
               if isinstance(e, dict) and isinstance(e.get("value"), str)]
    by_key: dict[str, set[str]] = {}
    for h in handles:
        if "/" in h and _model_part(h) in overlay:
            by_key.setdefault(_model_part(h), set()).add(h.split("/", 1)[0])
    shared = {k: sorted(v) for k, v in by_key.items() if len(v) > 1}
    check("J1 no overlay entry is reachable from two providers' rostered handles",
          not shared, f"shared={shared}")
    # Every rostered handle that DOES get a correction gets it from the entry
    # named by its own model part — never from a shorter suffix of it.
    wrong = []
    for h in handles:
        val = model_swap.corrected_max_output(h)
        spec = overlay.get(_model_part(h))
        want = None
        if isinstance(spec, dict):
            v = spec.get("max_output_tokens") or spec.get("max_tokens")
            want = v if isinstance(v, int) and v > 0 else None
        if val != want:
            wrong.append(f"{h}: got {val}, own entry says {want}")
    check("J2 every rostered handle's correction comes from its own model part",
          not wrong, "; ".join(wrong[:5]))

    # ---- M. who was admitted (the live menu, then mutations of it) ---------
    problems = menu_admission_problems(mo)
    check("M1 the menu holds the eight admitted and four critical rows as whole pinned entries, "
          "none of the three kept out in any group, and no duplicate rows", not problems,
          "; ".join(problems))

    def _mutated(fn):
        doc = copy.deepcopy(mo)
        fn(doc)
        return menu_admission_problems(doc)

    def _add(group, value, label="x"):
        return lambda d: d[group].append({"label": label, "value": value})

    def _drop(value):
        return lambda d: d.__setitem__(
            "api_models", [e for e in d["api_models"] if e.get("value") != value])

    def _relabel(value, label):
        def fn(d):
            for e in d["api_models"]:
                if e.get("value") == value:
                    e["label"] = label
        return fn

    def _prepend(group, value, label):
        return lambda d: d[group].insert(0, {"label": label, "value": value})

    def _new_group(name, value):
        return lambda d: d.__setitem__(name, [{"label": "x", "value": value}])

    mutations = {
        "the Qwen3.5-27B twin put back": (_add("api_models", "openrouter/qwen/qwen3.5-27b"),
                                          "openrouter/qwen/qwen3.5-27b"),
        "GLM 5.3 on Mistral put back": (_add("api_models", "mistral/zai-glm-5-3"), "mistral/zai-glm-5-3"),
        "GLM 5.3 slipped in as a local row": (_add("local_models", "mistral/zai-glm-5-3"),
                                              "mistral/zai-glm-5-3"),
        "the 0423 snapshot put back": (_add("api_models", "openrouter/deepseek/deepseek-v4-pro"),
                                       "openrouter/deepseek/deepseek-v4-pro"),
        "an admitted row dropped": (_drop("openrouter/qwen/qwen3.5-122b-a10b"),
                                    "openrouter/qwen/qwen3.5-122b-a10b"),
        "GLM 5.3 via OpenRouter dropped": (_drop("openrouter/z-ai/glm-5.3"), "openrouter/z-ai/glm-5.3"),
        "a critical row dropped": (_drop("openai/gpt-4o-2024-11-20"), "openai/gpt-4o-2024-11-20"),
        "a critical label changed": (_relabel("google_ai/gemini-3-flash-preview", "Gemini 3 Flash"),
                                     "google_ai/gemini-3-flash-preview"),
        # GLM 5.3 via Vibe, post-landing: labels of ADMITTED rows, every group,
        # and duplicate rows.
        "an admitted label changed": (_relabel("openrouter/z-ai/glm-5.3", "GLM 5.3 Flash (local twin)"),
                                      "openrouter/z-ai/glm-5.3"),
        "a kept-out handle under a new top-level group": (
            _new_group("adaptive_models", "openrouter/qwen/qwen3.5-27b"), "openrouter/qwen/qwen3.5-27b"),
        "a mislabelled duplicate of an admitted row": (
            _add("api_models", "openrouter/z-ai/glm-5.3", label="GLM 5.3 Flash (local twin)"),
            "openrouter/z-ai/glm-5.3"),
        "a mislabelled duplicate placed before a critical row": (
            _prepend("api_models", "openai/gpt-4o-2024-11-20", "GPT-4o"), "openai/gpt-4o-2024-11-20"),
    }
    missed = []
    for what, (fn, handle) in mutations.items():
        found = _mutated(fn)
        if not any(handle in p for p in found):
            missed.append(what)
    check("M2 each drift is caught and names its handle (kept-out rows back in api/local/a new "
          "group, admitted or critical rows dropped or relabelled, mislabelled duplicates)",
          not missed, f"not caught: {missed}")

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
