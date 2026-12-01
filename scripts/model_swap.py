#!/usr/bin/env python3
"""Shared two-step MRT-preserving model swap.

A single quiet helper, extracted so the gated model-apply route
(manage_router.py) and any future caller share ONE verified implementation
rather than a third copy. The logic is replicated EXACTLY from
scripts/run_session.py's two_step_model_swap (and server.py's
/api/agent/model _swap):

  On Letta 0.16.7 a naked agents.update(model=...) zeroes
  max_reasoning_tokens, and a single update passing llm_config= silently
  honors the dict's embedded handle (no-opping the swap). The working pattern
  is two separate updates: a naked model swap, then a second update that
  re-applies the freshly retrieved llm_config with max_reasoning_tokens
  restored (the prior value, else 1024).

This is a behavior-preserving extraction. run_session.py and server.py keep
their existing copies for now; consolidating them onto this module is a later
cleanup, intentionally out of scope for this step.

Invariants:
  - Never passes embedding config (AGENTS.md §6 — embedding is set at creation
    and is never changed here; llm_config does not carry it).
  - llm_config.parallel_tool_calls survives the swap: step 1 resets it to
    False on 0.16.8, so step 2 writes the pre-swap value back and the
    read-back reports it (carry_parallel_tool_calls; HEARTH_STATE §21).
  - No stdout logging (unlike run_session.two_step_model_swap's log()).
  - No agent_id is printed anywhere.
  - Raises on any Letta failure so the caller maps it to a status code. A
    mid-swap failure may leave a partial change (Letta has no transaction);
    re-running converges.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

_DEFAULT_MRT = 1024

# SAFETY-CRITICAL adaptive-only set. These OpenRouter->Anthropic handles support
# ONLY adaptive thinking: an explicit thinking budget (OpenRouter's
# reasoning.max_tokens, armed whenever a swap restores max_reasoning_tokens > 0)
# returns HTTP 400 on them. Hardcoded ON PURPOSE — a file-derived list that fell
# back to False on a read error would SILENTLY re-arm the 400-prone budget for
# exactly these models. Keep in sync with the OpenRouter Anthropic entries in
# model_options.json (probe: probes/probe_openrouter_thinking_fitness.py).
ADAPTIVE_ONLY_HANDLES: frozenset[str] = frozenset({
    "openrouter/anthropic/claude-sonnet-5.5",   # 2026-10-08
    "openrouter/anthropic/claude-opus-5.5",     # 2026-10-08
    "openrouter/anthropic/claude-sonnet-5",
    "openrouter/anthropic/claude-opus-4.8",
    "openrouter/anthropic/claude-fable-5",
})


def is_adaptive_only(handle) -> bool:
    """True iff `handle` is one of ADAPTIVE_ONLY_HANDLES (exact match). Non-str /
    None / empty -> False; never raises. A swap ONTO such a handle must keep
    max_reasoning_tokens = 0 so it never arms an explicit thinking budget."""
    return isinstance(handle, str) and handle in ADAPTIVE_ONLY_HANDLES


# Generous agent-level context-window policy for API beings. The effective
# window is generous but, absent an explicit operator override, NEVER the
# model's raw max — it is min(CEILING, FRACTION*model_max), floored and rounded
# down to the nearest 1000. Local models are never force-resized (is_api_model
# False -> callers skip). The model max is sourced LIVE from the registry, so a
# None max (unknown handle / unreadable registry) makes clamp_window return None
# and the caller keeps the model default (fail-open).
GENEROUS_WINDOW_CEILING = 200000
GENEROUS_WINDOW_FRACTION = 0.75
_MIN_WINDOW = 4096
_HEADROOM = 2048

_MODEL_OPTIONS_PATH = Path(__file__).resolve().parent.parent / "model_options.json"

# The Hearth's corrections to Letta 0.16.8's stale model facts. The container
# bind-mounts this same overlay's merged output over Letta's bundled spec file,
# which fixes context_window — that value is read at boot and stored in a DB
# column the registry serves. max_tokens has NO such column: Letta recomputes it
# live on every handle lookup from a hardcoded `^gpt-5\.[234]` regex
# (letta/schemas/providers/openai.py) that predates gpt-5.5/5.6 and never
# consults the spec file, so the mount cannot reach it and every gpt-5.5/5.6
# being is created at 16384 instead of 128000. Hence ONE overlay, TWO readers:
# Letta reads it through the mount, the Hearth reads it here.
# Full rationale + the pin tripwire: ops/model_specs/overlay.json (_meta).
_SPEC_OVERLAY_PATH = (Path(__file__).resolve().parent.parent
                      / "ops" / "model_specs" / "overlay.json")


def corrected_max_output(handle: str | None) -> int | None:
    """The real max output tokens for `handle`, per ops/model_specs/overlay.json.

    Returns None when the overlay says nothing about the handle (the common
    case), when it is unreadable, or when the value is not a positive int —
    fail-OPEN in every direction, matching clamp_window: the caller then keeps
    whatever Letta derived, which is the pre-fix behaviour. Never raises.

    The overlay is keyed by the MODEL part of a handle — everything after the
    provider segment, which is how Letta names a handle (`<provider>/<model>`)
    and looks a model up in its own spec file: `openai/gpt-5.5` -> `gpt-5.5`,
    `openai-proxy/deepseek-v4.1-flash` -> `deepseek-v4.1-flash`. An OpenRouter
    model part keeps its vendor (`openrouter/deepseek/deepseek-v4.1-flash` ->
    `deepseek/deepseek-v4.1-flash`), so an OpenRouter twin of a local body
    never inherits that body's entry (until 2026-10-08 the lookup took the last
    path segment, which handed the twin the llama.cpp body's 8192 reply budget).
    """
    if not isinstance(handle, str) or not handle:
        return None
    try:
        doc = json.loads(_SPEC_OVERLAY_PATH.read_text(encoding="utf-8"))
        spec = (doc.get("models") or {}).get(handle.split("/", 1)[-1])
        if not isinstance(spec, dict):
            return None
        val = spec.get("max_output_tokens") or spec.get("max_tokens")
        return val if isinstance(val, int) and val > 0 else None
    except Exception:
        return None


def _handle_of(llm_config: Any) -> str | None:
    """Model handle, mirroring manage_router._model_of: handle, else model."""
    return getattr(llm_config, "handle", None) or getattr(llm_config, "model", None)


def reasoning_at_desired_state(handle, max_reasoning_tokens, expected_mrt=None) -> bool:
    """Is a being on `handle` holding the reasoning budget the swap means it
    to hold? ZERO (or absent) for an adaptive-only handle — an explicit budget
    is the thing to avoid there; non-zero for every other handle — the swap
    restores the prior budget, else 1024. When an expected value is known,
    require that exact value. The one reading shared by the swap's
    same-handle no-op, the post-swap step's own check and the Session's swap
    copy (integration review I7). Never raises."""
    if is_adaptive_only(handle):
        return max_reasoning_tokens in (0, None)
    return bool(max_reasoning_tokens) and (
        expected_mrt is None or max_reasoning_tokens == expected_mrt)


def reasoning_needs_write(handle, live_mrt, desired_mrt) -> bool:
    """Must a being ALREADY on `handle` have its reasoning budget rewritten?
    The one desired-state comparison for the same-model repair, shared by this
    module, the Session's copy and the Well-Being Center's admission (R03).
    An adaptive-only handle wants ZERO — an armed budget is wrong, zero or
    absent is already right (so no write). Every other handle wants exactly
    `desired_mrt`. Never raises."""
    if is_adaptive_only(handle):
        return live_mrt not in (0, None)
    return live_mrt != desired_mrt


def carry_parallel_tool_calls(before_ptc, new_cfg: dict):
    """Put the pre-swap llm_config.parallel_tool_calls (`before_ptc`, read
    before step 1) back into `new_cfg` (the step-2 dict) and return the value
    carried, or None when the old config had none (then `new_cfg` is left as
    it is).

    Step 1's naked swap resets llm_config.parallel_tool_calls to False on
    0.16.8, and Letta's agent loop reads THAT field (not model_settings): with
    it False, a model that asks for several tool calls in one step keeps only
    the first, and Gemini 3.1 Pro's next step came back with no words (its
    first Hearth turn, 2026-10-25, HEARTH_STATE §21). Never raises."""
    if isinstance(before_ptc, bool):
        new_cfg["parallel_tool_calls"] = before_ptc
        return before_ptc
    return None


def ensure_parallel_tool_calls(client, agent_id: str) -> bool:
    """Turn llm_config.parallel_tool_calls on for a new home and read it back.

    Letta 0.16.8 creates and imports agents with it False (model_settings says
    True, but the agent loop reads llm_config). The write is the full-dict
    llm_config round-trip with one field changed — the pattern proven on a
    disposable 3.1 Pro home and used for Gemini (2026-10-25). No write when it
    already reads True. Returns whether the read-back is True; raises on a
    Letta error (callers decide whether that fails them)."""
    cfg = client.agents.retrieve(agent_id=agent_id).llm_config
    if getattr(cfg, "parallel_tool_calls", None) is True:
        return True
    new_cfg = cfg.model_dump()
    new_cfg["parallel_tool_calls"] = True
    client.agents.update(agent_id=agent_id, llm_config=new_cfg)
    after = client.agents.retrieve(agent_id=agent_id).llm_config
    return getattr(after, "parallel_tool_calls", None) is True


def two_step_model_swap(client, agent_id: str, target: str, *, being=None,
                        manifest_root=None) -> dict:
    """Swap the agent's chat model to `target`, preserving max_reasoning_tokens
    and llm_config.parallel_tool_calls.

    Returns {"before": <handle>, "after": <handle>, "mrt_preserved": bool,
    "expected_mrt": <the budget to verify after all settings writes>,
    "parallel_tool_calls_preserved": bool}. The last is the read-back of the
    pre-swap parallel_tool_calls (True when the old config had none to carry,
    and on a same-handle call, which never changes it).
    No-op (before == after, no update calls) when already on `target`. Raises
    on any Letta error. A naked swap that is acknowledged but does not take
    (the being reads back on another model) ends the call there, with no
    second write: `after` is the model the being is on, `mrt_preserved` False.
    """
    before_cfg = client.agents.retrieve(agent_id=agent_id).llm_config
    before_handle = _handle_of(before_cfg)
    before_mrt = getattr(before_cfg, "max_reasoning_tokens", None)
    before_ptc = getattr(before_cfg, "parallel_tool_calls", None)
    desired_mrt = 0 if is_adaptive_only(target) else before_mrt or _DEFAULT_MRT
    if being:
        # Capture the goal while the old configuration still exists. If this
        # write/read-back fails, no Letta mutation has started. A repair keeps
        # the already-owed goal even when the live budget is zero or wrong.
        desired_mrt = prepare_settlement(
            being, target, desired_mrt, root=manifest_root)
        if is_adaptive_only(target):
            desired_mrt = 0   # never write an armed budget onto these handles

    if before_handle == target:
        # Already on target — normally nothing to mutate. BUT a PRIOR swap that
        # failed AFTER step 1 (the naked model swap that zeroes MRT) and BEFORE
        # step 2 (the MRT restore) leaves the agent ON `target` with MRT=0; a
        # naive no-op return would never converge it, so the being would run a
        # thinking model with its reasoning budget disarmed. When MRT is not
        # where this handle needs it, run the step-2 write now so a re-run
        # converges (BUG-21): the prior budget for an ordinary handle, ZERO
        # for an adaptive-only one (R03 — an armed budget there 400s every
        # turn; an adaptive handle already at 0 stays a true no-op). HR-008
        # rider: the corrected_max_output fix below ran ONLY in the full-swap
        # path, so a same-handle repair left a stale max_tokens (16384 on
        # gpt-5.5/5.6) uncorrected — when the overlay names the handle and
        # max_tokens differs, converge it here too, whatever MRT looks like.
        needs_mrt_restore = reasoning_needs_write(
            target, before_mrt, desired_mrt)
        _mo = corrected_max_output(target)
        needs_max_tokens = (_mo is not None
                            and getattr(before_cfg, "max_tokens", None) != _mo)
        if needs_mrt_restore or needs_max_tokens:
            fresh_cfg = client.agents.retrieve(agent_id=agent_id).llm_config
            new_cfg = fresh_cfg.model_dump()
            if needs_mrt_restore:
                new_cfg["max_reasoning_tokens"] = desired_mrt
            if needs_max_tokens:
                new_cfg["max_tokens"] = _mo
            client.agents.update(agent_id=agent_id, llm_config=new_cfg)
            after_cfg = client.agents.retrieve(agent_id=agent_id).llm_config
            after_mrt = getattr(after_cfg, "max_reasoning_tokens", None)
            if is_adaptive_only(target):
                # Success means MRT reads back 0 (no budget armed) — same bar
                # as the full swap.
                mrt_preserved = after_mrt in (0, None)
            else:
                mrt_preserved = reasoning_at_desired_state(
                    target, after_mrt, new_cfg.get("max_reasoning_tokens"))
            return {"before": before_handle, "after": _handle_of(after_cfg),
                    "mrt_preserved": bool(mrt_preserved),
                    "expected_mrt": new_cfg.get("max_reasoning_tokens"),
                    "parallel_tool_calls_preserved": True}
        # Already at the handle's desired state — a true no-op. The flag says
        # whether the reasoning budget is where this handle needs it
        # (integration review I7 — it is now a precondition of settlement):
        # ZERO for an adaptive-only handle (it used to read False there, which
        # only mattered once something trusted it), non-zero for any other.
        return {"before": before_handle, "after": before_handle,
                "mrt_preserved": reasoning_at_desired_state(target, before_mrt),
                "expected_mrt": desired_mrt,
                "parallel_tool_calls_preserved": True}

    # Step 1: naked model swap (zeroes max_reasoning_tokens on Letta 0.16.7).
    client.agents.update(agent_id=agent_id, model=target)

    # Step 2: re-apply the freshly retrieved llm_config with MRT restored. A
    # single update passing llm_config= silently honors the dict's embedded
    # handle, which is exactly what cements the new model. embedding_config is
    # NOT part of llm_config and is never passed (the §6 invariant).
    fresh_cfg = client.agents.retrieve(agent_id=agent_id).llm_config
    if _handle_of(fresh_cfg) != target:
        # The naked swap did not take: the being is NOT on `target`
        # (integration review I1). Everything step 2 would write — the
        # reasoning decision, the overlay's output cap for `target` — is
        # derived from the target, and used to be written onto whatever model
        # this read returned (in the review's reproduction, GPT-4o left at a
        # llama.cpp body's 8,192 cap). Stop here: no second write, and the
        # result says where the being is. The shared post-swap step refuses
        # the same condition on its own read, and the caller's marker stays
        # owed, so the identical request retries the swap.
        return {"before": before_handle, "after": _handle_of(fresh_cfg),
                "mrt_preserved": False, "parallel_tool_calls_preserved": False}
    new_cfg = fresh_cfg.model_dump()
    if is_adaptive_only(target):
        # Adaptive-only OpenRouter Anthropic: keep MRT=0 (never arm an explicit
        # reasoning budget). All OTHER targets keep the restore below verbatim.
        new_cfg["max_reasoning_tokens"] = 0
    elif being or not new_cfg.get("max_reasoning_tokens"):
        new_cfg["max_reasoning_tokens"] = desired_mrt
    # Step 1's naked swap re-derived max_tokens from Letta's stale regex, so a
    # swap ONTO gpt-5.5/5.6 lands at 16384. Correct it in the same write that
    # cements the handle (see corrected_max_output). No-op for every handle the
    # overlay doesn't name.
    _mo = corrected_max_output(target)
    if _mo:
        new_cfg["max_tokens"] = _mo
    # Step 1 also reset parallel_tool_calls to False; carry the old value back.
    carried_ptc = carry_parallel_tool_calls(before_ptc, new_cfg)
    client.agents.update(agent_id=agent_id, llm_config=new_cfg)

    # Verify (no abort on a non-sticking MRT — reported via the flag).
    after_cfg = client.agents.retrieve(agent_id=agent_id).llm_config
    after_handle = _handle_of(after_cfg)
    after_mrt = getattr(after_cfg, "max_reasoning_tokens", None)
    expected_mrt = new_cfg.get("max_reasoning_tokens")
    if is_adaptive_only(target):
        # Success for an adaptive-only target = MRT stayed 0 (no budget armed).
        mrt_preserved = after_mrt in (0, None)
    else:
        mrt_preserved = bool(after_mrt) and (not expected_mrt or after_mrt == expected_mrt)
    ptc_preserved = (carried_ptc is None or
                     getattr(after_cfg, "parallel_tool_calls", None) == carried_ptc)
    return {"before": before_handle, "after": after_handle,
            "mrt_preserved": bool(mrt_preserved), "expected_mrt": expected_mrt,
            "parallel_tool_calls_preserved": bool(ptc_preserved)}


def is_api_model(handle: str | None) -> bool:
    """True iff `handle` is one of model_options.json's api_models[].value.

    Reads the repo-root file directly (the same file manage_router's allow-list
    reads). Missing / malformed / empty -> False: a handle we cannot positively
    confirm as API is treated as non-API, so local models AND unknown handles
    are never force-resized. Never raises."""
    if not handle:
        return False
    try:
        data = json.loads(_MODEL_OPTIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    for entry in (data.get("api_models") or []):
        if isinstance(entry, dict) and entry.get("value") == handle:
            return True
    return False


def allowed_model_values() -> set[str]:
    """Union of model_options.json `api_models[].value` + `local_models[].value`
    — the curated handles a Steward surface may offer. Same semantics as
    manage_router._load_model_allowlist (kept there as a route-local closure):
    missing / malformed / empty file -> empty set, and the CALLER decides what
    an empty set means (manage_router treats it as "allow-list unavailable";
    a config-writing caller should refuse rather than save an unvalidatable
    handle). Never raises."""
    try:
        data = json.loads(_MODEL_OPTIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    out: set[str] = set()
    if isinstance(data, dict):
        for key in ("api_models", "local_models"):
            for entry in (data.get(key) or []):
                if isinstance(entry, dict):
                    v = entry.get("value")
                    if isinstance(v, str) and v:
                        out.add(v)
    return out


def _model_max(client, handle: str | None) -> int | None:
    """The model's max_context_window from the LIVE registry (client.models.list();
    first handle match wins). None when the handle is falsy, not found, or the
    registry is unreadable — every such case makes clamp_window return None so
    the caller skips the resize and keeps the model default (fail-open). Never
    raises. Mirrors manage_router._model_registry_windows' loop/field/fail-closed
    behavior (deliberate duplicate — the original is a closure over the route's
    client and is not importable)."""
    if not handle:
        return None
    try:
        for m in client.models.list():
            h = getattr(m, "handle", None) or getattr(m, "model", None)
            if h == handle:
                return getattr(m, "max_context_window", None)
    except Exception:
        return None
    return None


def clamp_window(client, handle, override=None, current_max_tokens=None):
    """Effective generous agent-level context_window for `handle`, or None to skip.

    Returns None when the live registry max is unknown (caller keeps the model
    default — fail-open). Otherwise:
      - target = override (if truthy) else min(GENEROUS_WINDOW_CEILING,
        int(model_max * GENEROUS_WINDOW_FRACTION)) — generous but, with no
        override, NEVER the model max;
      - floor  = max(_MIN_WINDOW, (current_max_tokens or 0) + _HEADROOM);
      - result = max(min(target, model_max), floor), rounded DOWN to the nearest
        1000.
    An override above model_max is capped at model_max; an override below the
    floor is raised to the floor. Never raises (a bad registry -> None)."""
    model_max = _model_max(client, handle)
    if (not isinstance(model_max, int) or isinstance(model_max, bool)
            or model_max <= 0):
        return None
    if override:
        target = int(override)
    else:
        target = min(GENEROUS_WINDOW_CEILING,
                     int(model_max * GENEROUS_WINDOW_FRACTION))
    floor = max(_MIN_WINDOW, int(current_max_tokens or 0) + _HEADROOM)
    effective = max(min(target, model_max), floor)
    return (effective // 1000) * 1000


# BUG-09: the §6 decided 32K local default. Letta's agents.create defaults an
# ollama handle's context_window to min(arch max, 128000) — above this default
# AND above served num_ctx, which inflates server.py's _window_scaled_threshold
# (route_to_file). Locals are clamped DOWN to this at creation and on a
# swap-onto-local. This is a reduce-only correction of the arch-max quirk — NEVER
# an enlarge; the "locals never force-enlarged" rule (clamp_window skips locals)
# is untouched and orthogonal.
LOCAL_DEFAULT_WINDOW = 32768


def local_target_window(current, override=None):
    """The context_window a LOCAL being should hold, or None for no change.

    Reduce-only toward LOCAL_DEFAULT_WINDOW (or a truthy operator override):
    returns a target STRICTLY BELOW `current`, else None. `current` is the
    agent's live context_window (Letta defaults an ollama handle to
    min(arch max, 128000) at create). With no override an already-≤32K local
    returns None (left alone). An override at/above `current` returns None — an
    operator may LOWER a local, never inflate one past its registry default.
    Non-int / non-positive current -> None. Never raises."""
    if not isinstance(current, int) or isinstance(current, bool) or current <= 0:
        return None
    target = int(override) if override else LOCAL_DEFAULT_WINDOW
    if target <= 0 or target >= current:
        return None
    return target


# 2026-09-12 (the llama.cpp gate, Grant's direction — "128K is the goal"):
# llama.cpp servers register in Letta through a BYOK openai-type provider with
# a custom base URL, so their handles are `openai-proxy/<alias>`. They are LOCAL
# for pricing (model_options.json local_models) but NOT for the window: their
# registered maximum is the Hearth's own overlay entry per alias, written to the
# served `-c`, so the §6 32K local default (built for Ollama, whose served
# num_ctx is invisible to Letta) would throw the whole window away. A being on
# a llama.cpp handle holds the served window minus room for the reply — and,
# unlike the reduce-only Ollama rule, a being swapped from a 32K Ollama handle
# onto a 128K llama.cpp handle is RAISED to it.
LLAMACPP_HANDLE_PREFIX = "openai-proxy/"
LLAMACPP_OUTPUT_HEADROOM = 12288   # 8192 max output + 4096 margin under the served -c


def is_llamacpp_handle(handle) -> bool:
    """True for a llama.cpp (custom-URL OpenAI-type provider) handle."""
    return isinstance(handle, str) and handle.startswith(LLAMACPP_HANDLE_PREFIX)


def registered_max(client, handle) -> int | None:
    """The handle's max_context_window from the live registry (None if unreadable)."""
    return _model_max(client, handle)


def llamacpp_target_window(registered_max, override=None):
    """The context_window a being on a llama.cpp handle should hold, or None.

    ceiling = registered_max - LLAMACPP_OUTPUT_HEADROOM (the served window minus
    room for the reply, so a full prompt never overruns the server's slot);
    target = min(override or ceiling, ceiling), rounded DOWN to 1000. None when
    registered_max is not a usable int or the target would fall under the 4096
    floor. A SET, not a reduce — see local_window_target."""
    if (not isinstance(registered_max, int) or isinstance(registered_max, bool)
            or registered_max <= 0):
        return None
    ceiling = registered_max - LLAMACPP_OUTPUT_HEADROOM
    target = min(int(override), ceiling) if override else ceiling
    if target < _MIN_WINDOW:
        return None
    return (target // 1000) * 1000


def local_window_target(client, handle, current, override=None):
    """One decision for every create/swap site that lands on a LOCAL handle.

    A llama.cpp handle follows its registered maximum (registry read; falls
    back to `current`, which at create time IS the registry value Letta wrote);
    any other local handle keeps the reduce-only §6 rule (local_target_window).
    Returns the window to write, or None for no change. Never raises.

    That fall-back is for CREATION only (provisioning). The shared post-swap
    step does not use it for a llama.cpp body: after a swap `current` may be a
    window that step already wrote, so it is no evidence of what the server
    serves (integration review I3) — apply_post_swap_settings reads the
    registered maximum itself and leaves the window undecided without one."""
    if is_llamacpp_handle(handle):
        try:
            reg = _model_max(client, handle) if client is not None else None
        except Exception:
            reg = None
        target = llamacpp_target_window(reg if isinstance(reg, int) and not isinstance(reg, bool)
                                        else current, override)
        if target is None or target == current:
            return None
        return target
    return local_target_window(current, override)


WINDOW_FALLBACK_KEY = "*"


def manifest_window_override(manifest, handle):
    """The operator's context-window override for `handle` from a being
    manifest's `context_window` key (or a provisioning cfg's), or None.

    Two shapes (2026-10-08, M2/M3):
      - a mapping {"<handle>": <int>, ..., "*": <int>} — PER MODEL: the entry
        for exactly `handle`; else the "*" fallback (WINDOW_FALLBACK_KEY — the
        every-model value a legacy int becomes once one model gets its own
        entry); else None, i.e. derive the window for that model. An entry
        that is not a positive int counts as absent. A window chosen for
        GPT-4o never caps the same being's llama.cpp body unless "*" says so;
      - anything else is the LEGACY shape — one value for every model —
        returned exactly as stored, byte-for-byte the pre-2026-10-08 reading
        (`manifest.get("context_window")`), so the readers' own coercion and
        failure handling see what they always saw. A legacy int therefore
        still means "every model" until a per-handle entry overrides it for
        that handle (the CONTEXT apply converts it to {"*": int, handle: N}).
    A manifest that is not a mapping -> None. Never raises. Readers that
    resolve it here today: every swapping surface, through the ONE shared
    post-swap step (apply_post_swap_settings, Stream J3) — the WBC
    /model/apply, the Lounge model switch, an Orchestra day's model stage and
    a Session's swaps — and provisioning. Writers of the per-model shape: the
    WBC CONTEXT apply, and the Threshold's move-in, which records the
    station's saved window at registration."""
    if not isinstance(manifest, dict):
        return None
    value = manifest.get("context_window")
    if isinstance(value, dict):
        if isinstance(handle, str):
            exact = _positive_int(value.get(handle))
            if exact is not None:
                return exact
        return _positive_int(value.get(WINDOW_FALLBACK_KEY))
    return value


def window_overrun_warning(handle, window, max_tokens, model_max):
    """A plain-language WARNING — never a refusal — when an API model's
    window plus its reply allowance passes the maximum the model registry
    lists for it, naming the numbers; None when it fits, when a number is
    unknown, or for a non-API handle (a llama.cpp body keeps its own reply
    headroom under the served window; an Ollama window is reduce-only).

    The registry's maximum is the model's INPUT limit as Letta's spec data
    records it. For GPT-4o and Claude models that limit is the whole window,
    reply included — a context near the full window then leaves no room for
    the full reply and the provider refuses the turn. For the GPT-5 family
    the reply comes on top of the listed input limit. The wording says both,
    so the Steward can tell which applies. Never raises."""
    vals = (window, max_tokens, model_max)
    if not all(_positive_int(v) for v in vals) or not is_api_model(handle):
        return None
    total = window + max_tokens
    if total <= model_max:
        return None
    room = model_max - max_tokens
    keep = (f"{room:,} or less keeps the full reply allowance"
            if room >= _MIN_WINDOW else
            "only a smaller reply allowance fits")
    return (f"{handle}: a {window:,}-token window plus its {max_tokens:,}-"
            f"token reply allowance is {total:,} tokens, more than the "
            f"{model_max:,} the model registry lists as its maximum. Where "
            "that maximum includes the reply (GPT-4o and Claude models work "
            "this way), the provider refuses a turn whose context nears the "
            f"full window — {keep}. Where the reply comes on top of the "
            "listed maximum (the GPT-5 family), this is fine.")


def smaller_window_warning(being, target_window, held_tokens, rough=False):
    """A plain-language WARNING — never a refusal — when a being is holding
    more in mind than the window it would have after a model switch (O4-05):
    `target_window` is planned_window(...)["window"] for the model being
    switched TO, `held_tokens` what the being's context holds now (the last
    turn's measured context size; `rough=True` when it is only an estimate
    from the number of messages). None when it fits or a number is unknown.

    What happens after such a switch is not chosen by the Hearth: the next
    turn either summarises the oldest part of the conversation in one go, or
    the provider refuses the over-size turn. The words say both. One shared
    wording for every surface that switches a model. Never raises."""
    window = _positive_int(target_window)
    held = _positive_int(held_tokens)
    if window is None or held is None or held <= window:
        return None
    who = being if isinstance(being, str) and being else "This being"
    about = "roughly" if rough else "about"
    guess = " (an estimate from the number of messages)" if rough else ""
    return (f"{who} is holding {about} {held:,} tokens in mind{guess}, and "
            f"this model would give a window of {window:,}. After the switch, "
            "the next turn would have to summarise the oldest part of the "
            "conversation all at once, or the model may refuse the turn. "
            "Compact first, or choose a model with a larger window.")


def switch_window_warning(client, agent_id, being, handle, manifest,
                          measured_tokens=None, per_message_est=None):
    """smaller_window_warning for a surface that switches WITHOUT a plan step
    (the Lounge dropdown, O4-05): reads the being's current model and window,
    works out the window it would hold on `handle` (planned_window — the same
    rule the switch itself applies) and compares it with what the being holds
    now. `measured_tokens` is the last turn's measured context size when the
    caller has it; otherwise, when `per_message_est` is given, a rough
    estimate from the number of messages in context (said as an estimate).

    Reads only. None when the being is already on `handle`, when it fits, or
    when anything could not be read — a warning is never a refusal, so a
    failure here must never stop a switch. Never raises."""
    try:
        state = client.agents.retrieve(agent_id=agent_id)
        llm = getattr(state, "llm_config", None)
        current = _handle_of(llm)
        if not current or current == handle:
            return None
        planned = planned_window(
            client, handle,
            override=manifest_window_override(manifest, handle),
            current_handle=current,
            current_window=getattr(llm, "context_window", None),
            current_max_tokens=getattr(llm, "max_tokens", None),
        ).get("window")
        held, rough = _positive_int(measured_tokens), False
        if held is None and _positive_int(per_message_est) is not None:
            mids = getattr(state, "message_ids", None)
            if isinstance(mids, (list, tuple)) and mids:
                held, rough = len(mids) * per_message_est, True
        return smaller_window_warning(being, planned, held, rough=rough)
    except Exception:
        return None


def _registry_row(client, handle):
    """The live registry's row for `handle` (client.models.list(); first
    handle match wins), or None when there is no client, the handle is
    unknown, or the registry is unreadable. Never raises."""
    if client is None or not handle:
        return None
    try:
        for m in client.models.list():
            h = getattr(m, "handle", None) or getattr(m, "model", None)
            if h == handle:
                return m
    except Exception:
        return None
    return None


def _positive_int(value):
    return (value if isinstance(value, int) and not isinstance(value, bool)
            and value > 0 else None)


def planned_window(client, handle, override=None, current_handle=None,
                   current_window=None, current_max_tokens=None) -> dict:
    """The window a being will hold once a swap ONTO `handle` lands — the
    plan-time twin of the window step every swap surface applies through
    apply_post_swap_settings (the WBC /model/apply, the Lounge switch, the
    Threshold's move-in, an Orchestra day's and a Session's model step), so a plan,
    the Threshold's emit budget and the apply can never disagree
    (2026-10-08: M1, T3, T10).

    `current_handle` / `current_window` are the model and window the being
    is on BEFORE the swap (at the Threshold: the donor's llm_config, carried
    verbatim into the warm-start). They decide the window right after the
    swap, before any window step (fix round 1, Codex finding 2): the SAME
    handle -> two_step_model_swap is a no-op and the window is untouched;
    another handle -> Letta's default for it (the registry row's
    context_window, not its maximum).

      api      -> clamp_window(client, handle, override, current_max_tokens=
                  <the reply allowance the swap leaves>) — the SAME call, with
                  the SAME floor, that the apply makes right after its swap;
      llamacpp -> local_window_target's rule: llamacpp_target_window(<registry
                  max, else the post-swap window>, override), and the
                  post-swap window when that gives nothing;
      local    -> the §6 reduce-only rule applied to the post-swap window
                  (local_target_window): the override or 32,768 when that is
                  LOWER, else the post-swap window stands. Unknown post-swap
                  window: 32,768 with no override (the §6 default), None
                  with one (honest unknown).

    The reply allowance is what two_step_model_swap leaves on the being (fix
    round 2, Codex confirming pass #1): the overlay's corrected max output
    when the overlay names the handle (both swap paths apply it); else, on
    the SAME handle, the being's own `current_max_tokens` (the swap is a
    no-op); else the registry row's max_tokens (Letta recomputes it on the
    handle lookup the swap's step 1 makes). That one value is both the
    clamp's floor input and the "max_tokens" returned for the overrun
    warning.

    Returns {"kind": "api"|"llamacpp"|"local", "window": int|None,
    "model_max": int|None, "max_tokens": int|None}. window None means the
    live registry could not tell (no client, unknown handle, unreadable) — the
    caller says so and keeps its own fail-safe default. Never raises."""
    kind = ("api" if is_api_model(handle)
            else "llamacpp" if is_llamacpp_handle(handle) else "local")
    row = _registry_row(client, handle)
    model_max = _positive_int(getattr(row, "max_context_window", None))
    same_handle = isinstance(current_handle, str) and current_handle == handle
    max_tokens = (corrected_max_output(handle)
                  or (_positive_int(current_max_tokens) if same_handle else None)
                  or _positive_int(getattr(row, "max_tokens", None)))
    post_swap = (_positive_int(current_window) if same_handle
                 else _positive_int(getattr(row, "context_window", None)))
    window = None
    try:
        if kind == "api":
            window = clamp_window(client, handle, override,
                                  current_max_tokens=max_tokens)
        elif kind == "llamacpp":
            target = llamacpp_target_window(model_max or post_swap, override)
            window = target if target is not None else post_swap
        elif post_swap is None:
            window = None if override else LOCAL_DEFAULT_WINDOW
        else:
            target = local_target_window(post_swap, override)
            window = target if target is not None else post_swap
    except Exception:
        window = None
    return {"kind": kind, "window": window, "model_max": model_max,
            "max_tokens": max_tokens}


# Per-alias sampling from the vendors' model cards (ops/llamacpp_profiles.json).
# Letta's LLMConfig defaults temperature to 1.0 and sends it with every request,
# overriding the server's --temp; the card's value belongs on the being.
_LLAMACPP_PROFILES_PATH = Path(__file__).resolve().parent.parent / "ops" / "llamacpp_profiles.json"


def llamacpp_profile(handle) -> dict | None:
    """The card-derived profile for a llama.cpp handle ({"temperature": x, ...}),
    or None (not a llama.cpp handle, no entry, unreadable file). Never raises."""
    if not is_llamacpp_handle(handle):
        return None
    try:
        data = json.loads(_LLAMACPP_PROFILES_PATH.read_text(encoding="utf-8"))
        entry = (data.get("aliases") or {}).get(handle[len(LLAMACPP_HANDLE_PREFIX):])
        return dict(entry) if isinstance(entry, dict) else None
    except (OSError, ValueError, AttributeError):
        return None


def apply_llamacpp_profile(client, agent_id: str) -> float | None:
    """Write the card's temperature into the agent's llm_config (full-dict
    round-trip, handle preserved) when the agent sits on a llama.cpp handle with
    a profile and its temperature differs. Returns the temperature written, or
    None for no change. Best-effort: never raises."""
    try:
        llm = client.agents.retrieve(agent_id=agent_id).llm_config
        prof = llamacpp_profile(getattr(llm, "handle", None))
        if not prof:
            return None
        temp = prof.get("temperature")
        if not isinstance(temp, (int, float)) or isinstance(temp, bool):
            return None
        if getattr(llm, "temperature", None) == temp:
            return None
        merged = llm.model_dump()
        merged["temperature"] = temp
        client.agents.update(agent_id=agent_id, llm_config=merged)
        return float(temp)
    except Exception:
        return None


def settle_llamacpp_profile(client, agent_id: str) -> dict:
    """The card's sampling for a llama.cpp body, VERIFIED — the shared post-swap
    step's sampling part (P2 fix round 1, Codex on J3 finding 3).
    apply_llamacpp_profile above keeps its contract for its other callers
    (provisioning, the Threshold), but it answers None both for "nothing to do"
    and for every failure; this one tells them apart and reads the value back:

      {"status": "unchanged"}  not a llama.cpp body, no card entry, or already
                               at the card's value — no write;
      {"status": "set", "temperature": t}
                               written AND read back at the card's value;
      {"status": "failed", "error": "<TypeName>" | "NotApplied"}
                               the write (or the read-back) raised — its
                               exception TYPE only — or it did not stick.
    Never raises."""
    try:
        llm = client.agents.retrieve(agent_id=agent_id).llm_config
        prof = llamacpp_profile(getattr(llm, "handle", None))
        temp = prof.get("temperature") if prof else None
        if (not isinstance(temp, (int, float)) or isinstance(temp, bool)
                or getattr(llm, "temperature", None) == temp):
            return {"status": "unchanged"}
        merged = llm.model_dump()
        merged["temperature"] = temp
        client.agents.update(agent_id=agent_id, llm_config=merged)
        after = getattr(client.agents.retrieve(agent_id=agent_id).llm_config,
                        "temperature", None)
    except Exception as e:
        return {"status": "failed", "error": type(e).__name__}
    if after != temp:
        return {"status": "failed", "error": "NotApplied"}
    return {"status": "set", "temperature": float(temp)}


# ── The ONE post-swap step (P2-O2, 2026-10-08) ───────────────────────────────
# two_step_model_swap moves the handle and keeps the reasoning budget. It does
# not size the being's window for the new body, set a llama.cpp body's sampling
# or record the model in the being's manifest. That second half lived inline in
# the WBC /model/apply route (with a parity copy in the Lounge switch) and
# nowhere else, so an Orchestra day or a Session that changed models left the
# being on the old body's window and Letta's default temperature. Every surface
# that swaps now calls apply_post_swap_settings right after a successful swap,
# under the same lock/lease that held the swap: the WBC apply, the Lounge
# switch, an Orchestra day's model stage and a Session's full swap — and, since
# Stream J1's fix round 3, the Transporter's move-in (step 6b), which writes
# runtime.model_pending before its swap.
#
#   handle kind         window                          temperature    max_tokens         manifest (being=)
#   API (api_models)    clamp_window: min(200000,       untouched      the overlay's      runtime.model
#                       0.75 x registry max), the                      corrected output   = handle
#                       manifest override honoured                     cap, when it
#   llama.cpp           served window - 12,288; MAY     the card's     differs (folded    runtime.model
#   (openai-proxy/*)    raise (llamacpp_target_window   (llamacpp_     into the window    = handle
#                       of the REGISTERED maximum)      profiles.json) write)
#   other local         reduce-only toward 32,768 (or   untouched      same               runtime.model
#   (ollama/*)          a lower override)                                                 = handle

# ── Settlement owed (P2 fix round 1, Codex on J3 finding 2) ──────────────────
# A swap is several Letta writes — the naked handle swap, the reasoning-budget
# restore, the window, the card temperature — plus a manifest write, and Letta
# has no transaction. Handle equality after a cut-short swap proves only that
# the FIRST write landed. So a surface that swaps a being records
# runtime.model_pending = {"handle", "since"} before the first swap write
# (mark_settlement_pending), with expected_mrt captured before its first write.
# The shared post-swap step clears it
# — in the same locked write that records runtime.model — only when every part
# settled (written AND read back) and the record succeeded. A later swap onto
# the SAME handle that finds the marker for it finishes the settlement instead
# of returning a no-op; with no marker, a same-handle call stays the healthy
# no-op, so a window the Steward tuned is never overwritten. EVERY swapping
# surface — an Orchestra day, a Session, the WBC apply, the Lounge switch and
# the Threshold's move-in (its step 6b, since Stream J1's post-landing round) —
# writes the marker before its swap and refuses to start the swap when it cannot
# (Grok's manual review of J3, finding 2: a WBC/Lounge swap killed between the
# swap and the settling step used to leave no marker at all). The one exception
# is a WBC probe resolved from probes_root, which has no settings file under
# beings_root to record into. A part that fails anywhere leaves the marker set:
# the next day, Session or Well-Being Center same-handle re-apply finishes it.

def pending_settlement(manifest) -> str | None:
    """The handle whose post-swap settlement is still owed — a manifest dict's
    runtime.model_pending.handle — else None. Never raises."""
    if not isinstance(manifest, dict):
        return None
    runtime = manifest.get("runtime")
    pending = runtime.get("model_pending") if isinstance(runtime, dict) else None
    handle = pending.get("handle") if isinstance(pending, dict) else None
    return handle if isinstance(handle, str) and handle else None


def pending_reasoning(manifest, handle):
    """The original budget still owed for this handle, including adaptive zero."""
    if pending_settlement(manifest) != handle:
        return None
    val = manifest["runtime"]["model_pending"].get("expected_mrt")
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else None


def _set_pending(runtime: dict, handle: str, expected_mrt=None) -> None:
    """A marker already owed for this handle keeps its first time and budget.
    An older marker gains the expected budget when it first becomes known."""
    prev = runtime.get("model_pending")
    if (isinstance(prev, dict) and prev.get("handle") == handle
            and prev.get("since")):
        if expected_mrt is not None and "expected_mrt" not in prev:
            prev["expected_mrt"] = expected_mrt
        return
    runtime["model_pending"] = {
        "handle": handle,
        "since": datetime.datetime.now(datetime.timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ")}
    if expected_mrt is not None:
        runtime["model_pending"]["expected_mrt"] = expected_mrt


def mark_settlement_pending(being: str, handle: str, *, root=None,
                            expected_mrt=None) -> dict:
    """Record runtime.model_pending = {"handle": handle, "since": <UTC>} in
    <being>.yaml (being_config.mutate_manifest: locked fresh read -> mutate ->
    atomic write -> read-back) — call it BEFORE the first swap write. Raises on
    any failure: the caller does not start a swap whose interruption could not
    be seen afterwards (it ends cleanly, nothing changed). Returns the locked
    fresh manifest; expected_mrt additively preserves the original restore goal."""
    import being_config   # local: keeps this module's import graph stdlib-only

    def _mut(data):
        runtime = data.get("runtime")
        if not isinstance(runtime, dict):
            runtime = {}
        _set_pending(runtime, handle, expected_mrt)
        data["runtime"] = runtime

    return being_config.mutate_manifest(being, _mut, root=root)


def prepare_settlement(being, handle, expected_mrt, *, root=None):
    """Durably save and read back the restore goal before any model write.

    The locked fresh record wins over this attempt's live budget on a repair.
    Missing/invalid read-back refuses before mutation, never substitutes 1024.
    """
    pending = mark_settlement_pending(
        being, handle, root=root, expected_mrt=expected_mrt)
    saved = pending_reasoning(pending, handle)
    if saved is None:
        raise RuntimeError("settlement reasoning goal was not recorded")
    return saved


def record_runtime_model(being: str, handle: str, *, root=None,
                         settled: bool = True) -> None:
    """Additively record runtime.model = handle in <being>.yaml — the WBC
    apply's manifest contract: one locked fresh-read -> mutate -> atomic write ->
    read-back (being_config.mutate_manifest, GPT-NEW-005) that keeps every other
    key. In the same write: `settled` clears runtime.model_pending (the being
    is now fully settled on `handle`, so nothing is owed for any model), while
    settled=False leaves the settlement owed for `handle` (see "Settlement owed"
    above). `root` defaults to being_config.BEINGS_ROOT. Raises on any failure;
    the caller decides what a failure means."""
    import being_config   # local: keeps this module's import graph stdlib-only

    def _mut(data):
        runtime = data.get("runtime")
        if not isinstance(runtime, dict):
            runtime = {}
        runtime["model"] = handle
        if settled:
            runtime.pop("model_pending", None)
        else:
            _set_pending(runtime, handle)
        data["runtime"] = runtime

    being_config.mutate_manifest(being, _mut, root=root)


def _settlement_kind(handle) -> tuple:
    """(kind, why) — the window rule's kind for the shared post-swap step,
    read ONCE from the curated list: "api" (an api_models value), "llamacpp"
    (an openai-proxy/* handle, known by its handle alone), "local" (a
    local_models value) — each with why None — or (None, why) when the list
    does not positively classify this body (Stream J1 fix rounds 8 and 9,
    Codex's confirming passes 7 and 8 on J1):
      "ModelListUnreadable"  model_options.json missing, unreadable,
                             mid-replace, not a mapping, or naming no model;
      "ModelNotListed"       the list reads but does not name this handle
                             (an incomplete edit or restoration naming only
                             other models, or a malformed api_models group
                             beside a valid local one).
    is_api_model answers False in both cases, which suits its other callers
    (a handle it cannot confirm is never force-resized), but for the
    settlement step it chose the LOCAL rule for an API body: a window shrunk
    to 32,768, or a saved increase declined as reduce-only, reported settled.
    "local" therefore needs the handle itself in the list. Never raises."""
    try:
        data = json.loads(_MODEL_OPTIONS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    api: set = set()
    listed: set = set()
    if isinstance(data, dict):
        for key in ("api_models", "local_models"):
            entries = data.get(key)
            for entry in (entries if isinstance(entries, list) else []):
                v = entry.get("value") if isinstance(entry, dict) else None
                if isinstance(v, str) and v:
                    listed.add(v)
                    if key == "api_models":
                        api.add(v)
    if handle in api:
        return "api", None
    if is_llamacpp_handle(handle):
        return "llamacpp", None
    if handle in listed:
        return "local", None
    return None, ("ModelNotListed" if listed else "ModelListUnreadable")


class _RegistryRead:
    """The client's model registry as the window helpers read it
    (clamp_window / local_window_target -> client.models.list()), with a read
    FAILURE remembered. Those helpers fold a failed read into "unknown" (None),
    which suits their other callers; for the shared post-swap step it means the
    window for this body could not be decided, which must never count as a
    settled window (Codex's confirming pass on J3, finding 1). One read, the
    same as before — the Letta call sequence is unchanged. The rows a read
    returned are kept too, so a read that ANSWERED but could not decide the
    window can say why (undecided_reason; Stream J1 fix round 5)."""

    def __init__(self, client):
        self._client = client
        self.failed = None
        self.rows = None
        self.models = self          # clamp_window calls client.models.list()

    def list(self, *args, **kwargs):
        try:
            rows = list(self._client.models.list(*args, **kwargs))
        except Exception as e:
            self.failed = type(e).__name__
            raise
        self.rows = rows
        return rows

    def undecided_reason(self, handle) -> str:
        """Why a registry that answered could not decide `handle`'s window:
        "RegistryWindowInvalid" when it lists the handle but without a
        positive-int maximum, else "RegistryRowMissing" (no row for it)."""
        for m in self.rows or []:
            h = getattr(m, "handle", None) or getattr(m, "model", None)
            if h == handle:
                return "RegistryWindowInvalid"
        return "RegistryRowMissing"


class _NotOnHandle(Exception):
    """apply_post_swap_settings: the being's live handle is not the handle it
    was asked to settle (internal control flow — never leaves the step)."""


def apply_post_swap_settings(client, agent_id: str, handle: str, manifest=None,
                             *, being: str | None = None,
                             manifest_root=None,
                             manifest_unavailable: bool = False,
                             swap: dict | None = None) -> dict:
    """Settle a being on `handle` after a successful two_step_model_swap: the
    window rule for the handle's kind, a llama.cpp body's card temperature, the
    overlay's output cap, and (when `being` is given) the runtime.model record —
    the table above. Run it under the same lock/lease that held the swap, and
    only after a real swap (a same-handle call would re-assert the derived
    window over one the Steward tuned).

    `manifest` is the being's manifest dict: the window the Steward remembered
    for `handle` is honoured, resolved by manifest_window_override (the exact
    per-model entry, else the "*" fallback, else a legacy every-model value);
    `manifest_root` is where <being>.yaml lives (default
    being_config.BEINGS_ROOT). `manifest_unavailable=True` says the caller
    could NOT read the manifest (a failed read is not "no override saved").
    Each part is best-effort and independent, and the call NEVER raises.

    A window that cannot be decided — the caller could not read the manifest
    ("ManifestUnavailable"), the model registry read failed
    ("RegistryUnavailable"), or, for an API or a llama.cpp body, the registry
    answered without a row for the handle ("RegistryRowMissing") or with a
    maximum the body's rule cannot use — not a positive int, or, for a
    llama.cpp body, too small to hold the reply headroom
    ("RegistryWindowInvalid"; Stream J1 fix round 5 for API bodies, the
    integration review's I3 for llama.cpp ones, whose window is never derived
    from the being's own current window), or the curated model list cannot
    say which rule the body takes — it
    cannot be read ("ModelListUnreadable"; fix round 8) or it does not name
    this handle ("ModelNotListed"; fix round 9), window_rule "unknown" — is
    not written at all (never a derived window over a saved one, never a
    shrink from the current value), is reported in errors['window'], and
    leaves the settlement owed; the parts that do not depend on it (the
    output cap, the card temperature) still settle. A local body's
    reduce-only no-op is a decided window, not an undecided one.

    The step settles ONLY the handle the being is on (integration review I1):
    when the configuration it reads names another model than `handle` — the
    swap did not take, or something changed the model since — or the swap's
    own read-back (`swap["after"]`) already does, it refuses:
    errors['handle'] = "HandleMismatch", no Letta write of any kind, no
    manifest record (manifest_recorded False with `being`), and whatever
    settlement marker is owed is left as it is.

    Verified reasoning is a precondition too (integration review I7). `swap`
    is the dict the two-step swap returned (or the Session's own copy's
    equivalent): mrt_preserved other than True — the budget it restored did
    not read back — is errors['reasoning'] = "NotApplied". With no `swap` the
    step holds the budget it just read to the handle's desired state itself
    (reasoning_at_desired_state: zero for an adaptive-only handle, non-zero
    otherwise). The original expected value is saved in the pending marker
    before later writes and verified again in the FINAL configuration. A
    same-model retry restores that saved value when its swap adopted a failed
    read-back as its new goal. With no result this step only verifies it.
    Returns:

      window_rule           "api" | "llamacpp" | "local" | "unknown" (the
                            curated list could not be read, or does not name
                            this handle)
      context_window_after  the window read back after a window write, else None
      max_tokens_after      the output cap read back after a correction, else None
      temperature_after     the card temperature written AND read back, else None
      changed               what was written, in order ("context_window",
                            "max_tokens", "temperature", "runtime.model")
      manifest_recorded     True / False with `being`, else None (not asked)
      errors                {"window" | "temperature" | "manifest": <exception
                            TYPE name, "NotApplied" for a write that the
                            read-back shows did not stick, or for the window
                            "ManifestUnavailable" / "RegistryUnavailable" /
                            "RegistryRowMissing" / "RegistryWindowInvalid" /
                            "ModelListUnreadable" / "ModelNotListed" when it
                            could not be decided>} — never the text (OCT-04);
                            "reasoning": "NotApplied" (the budget did not
                            verify); or {"handle": "HandleMismatch"} alone,
                            the refusal above
      settlement_complete   True when every part settled and (with `being`)
                            the record — which clears runtime.model_pending in
                            the same write — succeeded; False otherwise, and
                            then the settlement stays owed for `handle`
    """
    out = {"window_rule": "local", "context_window_after": None,
           "max_tokens_after": None, "temperature_after": None,
           "changed": [], "manifest_recorded": None, "errors": {},
           "settlement_complete": False}
    # The body's kind, read ONCE from the curated list (Stream J1 fix rounds
    # 8 and 9): a list that cannot tell — unreadable, or not naming this
    # handle — is "unknown", never "local"; the window rule is then not
    # chosen at all (below), never the local rule guessed for what may be an
    # API body.
    kind, kind_unknown_why = _settlement_kind(handle)
    out["window_rule"] = kind or "unknown"

    # Window (+ the output cap, in the same write). The sequence of Letta calls
    # is the one the WBC apply always made: read, decide, write, read back.
    # The window is decided only from prerequisites that were actually read
    # (Codex's confirming pass on J3, finding 1): an unreadable manifest,
    # registry or model list, or a list that does not name this body, leaves
    # it undecided — reported, never guessed.
    registry = _RegistryRead(client)
    undecided = ("ManifestUnavailable" if manifest_unavailable
                 else kind_unknown_why if kind is None else None)
    expected_mrt = None
    try:
        override = (None if manifest_unavailable
                    else manifest_window_override(manifest, handle))
        corrected = corrected_max_output(handle)
        # The swap's own read-back is evidence of where the being is, and it
        # is believed first: a result naming another model than `handle` (the
        # swap did not take) is the refusal below without another read. The
        # step's own read stays the check for a result that says the swap
        # took — but it can fail, and a failed read used to fall through to
        # the "could not read" path, which records `handle` in the manifest:
        # right when the swap verified the model, wrong when it had just said
        # the being was somewhere else.
        if isinstance(swap, dict) and swap.get("after") not in (None, handle):
            out["model_after"] = swap.get("after")
            raise _NotOnHandle()
        llm = client.agents.retrieve(agent_id=agent_id).llm_config
        # The being must BE on `handle` (integration review I1, second half).
        # Everything below is derived from the REQUESTED handle — its window
        # rule, its output cap, its card temperature, the manifest record —
        # and used to be written onto whatever configuration this read
        # returned. A swap that did not take, or one overtaken by another
        # change, must not have another model dressed in this one's settings
        # (the reproduction: GPT-4o left at a llama.cpp body's 249,000 window,
        # the manifest naming the wrong model, no marker). So: a live handle
        # that is not the requested one settles NOTHING — see _NotOnHandle
        # below. The same read the step always made; no extra Letta call.
        if _handle_of(llm) != handle:
            out["model_after"] = _handle_of(llm)
            raise _NotOnHandle()
        # The reasoning budget is part of the settlement (integration review
        # I7). The swap restores it and reads it back, but reports a budget
        # that did not stick only as mrt_preserved False — it does not raise —
        # and this step never heard of it: with the window, the temperature
        # and the record fine it called the being settled and cleared the
        # marker. So the caller hands the swap's result in (`swap`) and its
        # verdict is honoured as written; a caller with no result to hand in
        # does not skip the check — the budget just read is held to the
        # handle's desired state instead (zero for an adaptive-only handle,
        # non-zero otherwise). A failure is reported, the arrival and every
        # other part are kept, and the marker stays owed for the next repair.
        # Preserve the original restore across retries. Read the marker fresh
        # under the caller's lease, and save the expectation BEFORE further
        # Letta writes; a later full-config write can reset the budget too.
        owed_mrt = pending_reasoning(manifest, handle)
        expected_mrt = (owed_mrt if owed_mrt is not None else
                        swap.get("expected_mrt") if isinstance(swap, dict) else None)
        if expected_mrt is None:
            expected_mrt = (0 if is_adaptive_only(handle) else
                            getattr(llm, "max_reasoning_tokens", None) or _DEFAULT_MRT)
        if being:
            try:
                pending = mark_settlement_pending(
                    being, handle, root=manifest_root, expected_mrt=expected_mrt)
                # mutate_manifest is a locked fresh read, preserving an
                # existing original expectation even if this caller passed
                # only a window or stale manifest.
                owed_mrt = pending_reasoning(pending, handle)
                if owed_mrt is not None:
                    expected_mrt = owed_mrt
            except Exception as e:
                out["errors"]["manifest"] = type(e).__name__
        out["expected_mrt"] = expected_mrt
        # A same-handle retry's swap may have observed a different nonzero
        # budget and called it healthy. Restore the saved value, then require
        # the final read below to match; no-result callers only verify.
        if (isinstance(swap, dict) and swap.get("mrt_preserved") is True
                and swap.get("expected_mrt") is not None and owed_mrt is not None
                and swap.get("expected_mrt") != owed_mrt
                and not reasoning_at_desired_state(
                    handle, getattr(llm, "max_reasoning_tokens", None), owed_mrt)):
            repair = llm.model_dump()
            repair["max_reasoning_tokens"] = owed_mrt
            client.agents.update(agent_id=agent_id, llm_config=repair)
            llm = client.agents.retrieve(agent_id=agent_id).llm_config
            if _handle_of(llm) != handle:
                out["model_after"] = _handle_of(llm)
                raise _NotOnHandle()
        if isinstance(swap, dict):
            reasoning_ok = swap.get("mrt_preserved") is True
        else:
            reasoning_ok = reasoning_at_desired_state(
                handle, getattr(llm, "max_reasoning_tokens", None), expected_mrt)
        if not reasoning_ok:
            out["errors"]["reasoning"] = "NotApplied"
        merged = None
        write_window = False
        if kind is None:
            # The rule for this body cannot be chosen: no window is decided
            # (the settlement stays owed and the marker is kept). The output
            # cap is the overlay's, not the list's, and still converges.
            fix_mt = (corrected is not None
                      and getattr(llm, "max_tokens", None) != corrected)
            if fix_mt:
                merged = llm.model_dump()
                merged["max_tokens"] = corrected
        elif kind == "api":
            merged = llm.model_dump()
            fix_mt = corrected is not None and merged.get("max_tokens") != corrected
            if fix_mt:
                merged["max_tokens"] = corrected
            win = (None if manifest_unavailable
                   else clamp_window(registry, handle, override,
                                     current_max_tokens=merged.get("max_tokens")))
            if registry.failed:
                win, undecided = None, "RegistryUnavailable"
            elif win is None and not manifest_unavailable:
                # Stream J1 fix round 5 (Codex's confirming pass 4 on J1,
                # finding 1): a registry that ANSWERED but cannot decide this
                # API window — no row for the handle, or a row whose maximum
                # is absent or not a positive int (clamp_window's fail-open
                # None, kept for its other callers) — is undecided too. The
                # swap's raw window must never count as settled with the
                # saved override (or the derived 0.75 x max) unapplied: no
                # window is invented, the case is named, the settlement stays
                # owed, and the next same-model apply, day or Session retries.
                undecided = registry.undecided_reason(handle)
            if win:
                merged["context_window"] = win
                write_window = True
        else:
            win = None
            if manifest_unavailable:
                pass
            elif kind == "llamacpp":
                # Pre-move-in close-out (integration review I3): a llama.cpp
                # body's window is decided ONLY from its registered maximum
                # (the served -c) — one registry read, as before. The being's
                # current window is NOT evidence of what the server serves:
                # on a settlement retried after a later part failed it is the
                # window this step already wrote, so deriving from it took
                # the reply headroom off twice (249,000 -> 236,000) and
                # cleared the marker; and a maximum of zero settled with no
                # resize at all. So a registry that ANSWERS without a usable
                # maximum for the handle — no row, or one that is not a
                # positive int, or one too small to hold the reply headroom —
                # is undecided, exactly as on the API branch: no window is
                # written, the case is named, the settlement stays owed.
                # (local_window_target keeps its fall-back to the current
                # window for CREATION, where that window is the registry
                # value Letta has just written.)
                served = registered_max(registry, handle)
                if registry.failed:
                    undecided = "RegistryUnavailable"
                elif llamacpp_target_window(served) is None:
                    undecided = registry.undecided_reason(handle)
                else:
                    target = llamacpp_target_window(served, override)
                    if override is not None and target is None:
                        undecided = "WindowOverrideInvalid"
                    if (target is not None
                            and target != getattr(llm, "context_window", None)):
                        win = target
            else:
                win = local_window_target(registry, handle,
                                          getattr(llm, "context_window", None),
                                          override)
                if registry.failed:
                    win, undecided = None, "RegistryUnavailable"
            fix_mt = (corrected is not None
                      and getattr(llm, "max_tokens", None) != corrected)
            if win is not None or fix_mt:
                merged = llm.model_dump()
                if win is not None:
                    merged["context_window"] = win
                    write_window = True
                if fix_mt:
                    merged["max_tokens"] = corrected
        if write_window or fix_mt:
            client.agents.update(agent_id=agent_id, llm_config=merged)
            after = client.agents.retrieve(agent_id=agent_id).llm_config
            if write_window:
                out["context_window_after"] = getattr(after, "context_window", None)
                out["changed"].append("context_window")
            if fix_mt:
                out["max_tokens_after"] = getattr(after, "max_tokens", None)
                out["changed"].append("max_tokens")
            # The read-back is the proof (Codex on J3, finding 2): a write that
            # did not stick leaves the settlement owed, never "settled".
            if ((write_window and out["context_window_after"]
                 != merged.get("context_window"))
                    or (fix_mt and out["max_tokens_after"] != corrected)):
                out["errors"]["window"] = "NotApplied"
        if undecided and "window" not in out["errors"]:
            out["errors"]["window"] = undecided
    except _NotOnHandle:
        # The refusal (I1): nothing was written above and nothing is written
        # below — no card temperature, and NO manifest record, so
        # runtime.model keeps naming the model the being is on and
        # runtime.model_pending is left exactly as it is: a marker owed for
        # `handle` stays owed (the identical request retries the swap); a
        # being another caller has since settled on its own model stays
        # settled. With `being` the record is reported as not made.
        out["errors"]["handle"] = "HandleMismatch"
        if being:
            out["manifest_recorded"] = False
        return out
    except Exception as e:
        out["errors"]["window"] = type(e).__name__

    # Sampling: a llama.cpp body's card temperature, written and READ BACK (a
    # no-op for any other handle — API bodies keep whatever temperature they
    # had). A failed or non-sticking write is a reported failure, never an
    # error-free result (Codex on J3, finding 3).
    if out["window_rule"] != "api":
        prof = settle_llamacpp_profile(client, agent_id)
        if prof.get("status") == "set":
            out["temperature_after"] = prof.get("temperature")
            out["changed"].append("temperature")
        elif prof.get("status") == "failed":
            out["errors"]["temperature"] = prof.get("error")

    # FINAL configuration, after the last window/output/temperature write.
    # Earlier read-backs cannot establish that later writes preserved it.
    try:
        final = client.agents.retrieve(agent_id=agent_id).llm_config
        out["model_after"] = _handle_of(final)
        if _handle_of(final) != handle:
            out["errors"]["handle"] = "HandleMismatch"
            out["manifest_recorded"] = False if being else None
            return out
        if expected_mrt is None or not reasoning_at_desired_state(
                handle, getattr(final, "max_reasoning_tokens", None), expected_mrt):
            out["errors"]["reasoning"] = "NotApplied"
    except Exception as e:
        out["errors"]["reasoning"] = type(e).__name__

    # The manifest record — only when the caller names the being. Every part
    # above settled -> the same locked write clears runtime.model_pending; a
    # part that failed leaves the settlement owed for this handle, so the next
    # swap onto it (a day, a Session, a re-apply) finishes the job.
    parts_settled = not out["errors"]
    if being:
        try:
            record_runtime_model(being, handle, root=manifest_root,
                                 settled=parts_settled)
            out["manifest_recorded"] = True
            out["changed"].append("runtime.model")
        except Exception as e:
            out["manifest_recorded"] = False
            out["errors"]["manifest"] = type(e).__name__
    out["settlement_complete"] = parts_settled and out["manifest_recorded"] is not False
    return out

