#!/usr/bin/env python3
"""Probe — BUG-21: the two-step model swap CONVERGES a prior partial swap.

Hermetic units (no live Letta, no network, no real /mnt/vault): a fake client
models Letta 0.16.7's swap behavior — a naked agents.update(model=...) sets the
handle and ZEROES max_reasoning_tokens; an update(llm_config=...) honors the
dict's embedded handle + MRT. It can be told to raise on the Nth update.

The bug: two_step_model_swap's already-on-target branch returned a no-op. So
after a swap that failed AFTER step 1 (model changed, MRT zeroed) and BEFORE
step 2 (the MRT restore), the agent sat ON the target model with its reasoning
budget disarmed (MRT=0), and a re-run never converged it. The fix: in the
already-on-target branch, when the target is not adaptive-only and MRT is
zeroed, run the step-2 restore now.

Covers model_swap.two_step_model_swap (the shared helper), the
run_session.two_step_model_swap copy, and run_session's _swap_with_failure_marker
(the durable model_swap_failed marker).

HR-008 rider (cases F/G): the corrected_max_output overlay fix ran ONLY in the
full-swap path, so a same-handle repair left a stale max_tokens (e.g. 16384 on
gpt-5.5/5.6) uncorrected. The already-on-target branch now also converges
max_tokens to the overlay's corrected max output — whatever MRT looks like —
in the same single update; an overlay-silent handle stays a true no-op.

P2-O2 (case P): model_swap.apply_post_swap_settings — the ONE post-swap step
every swapping surface shares (WBC apply, Lounge switch, an Orchestra day, a
Session). Per handle kind: API -> the generous clamp (manifest override
honoured); llama.cpp -> served window - 12,288 (may raise) + the card
temperature; other local -> reduce-only toward 32,768; the overlay's output cap
converged in the window write; runtime.model recorded only when asked; every
failure reported by TYPE, never raised. P21-P23 (Stream J1 fix round 5): a
registry that answers but cannot decide an API window — no row for the handle,
or a maximum that is not a positive int — is an undecided window
(RegistryRowMissing / RegistryWindowInvalid), the settlement left owed; a
local reduce-only no-op still settles. P24/P25 (fix rounds 8/9): the curated
list cannot be read (ModelListUnreadable), or reads but does not name the body
(ModelNotListed — only other models, or a malformed api group beside a valid
local one): no window rule is guessed, the settlement stays owed; a listed
local body keeps the local rule.

Run:  .venv/bin/python probes/probe_model_swap_units.py
"""
from __future__ import annotations

import contextlib
import io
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
sys.path.insert(0, str(REPO))

import model_swap  # noqa: E402
import run_session  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


class _Cfg:
    def __init__(self, handle, mrt, reasoner=True, max_tokens=None):
        self.handle = handle
        self.model = handle
        self.max_reasoning_tokens = mrt
        self.enable_reasoner = reasoner
        self.max_tokens = max_tokens

    def model_dump(self):
        return {"handle": self.handle, "model": self.handle,
                "max_reasoning_tokens": self.max_reasoning_tokens,
                "enable_reasoner": self.enable_reasoner,
                "max_tokens": self.max_tokens}


class _AgentObj:
    def __init__(self, cfg):
        self.llm_config = cfg


class _S:
    def __init__(self, cfg, fail_on):
        self.cfg = cfg
        self.fail_on = fail_on
        self.n_updates = 0
        self.updates: list[dict] = []
        self.ignore_model = False   # a naked swap acknowledged, not applied


class _Agents:
    def __init__(self, state: _S):
        self.state = state

    def retrieve(self, agent_id=None):
        return _AgentObj(self.state.cfg)

    def update(self, agent_id=None, model=None, llm_config=None):
        self.state.n_updates += 1
        self.state.updates.append({"model": model, "llm_config": llm_config})
        if self.state.fail_on and self.state.n_updates == self.state.fail_on:
            raise RuntimeError(f"letta boom on update #{self.state.fail_on}")
        if model is not None and not self.state.ignore_model:
            # naked model swap: set handle, ZERO MRT (0.16.7)
            self.state.cfg = _Cfg(model, 0, self.state.cfg.enable_reasoner)
        if llm_config is not None:  # honor the dict's embedded handle + MRT
            h = llm_config.get("handle") or llm_config.get("model")
            self.state.cfg = _Cfg(h, llm_config.get("max_reasoning_tokens"),
                                  llm_config.get("enable_reasoner", True),
                                  llm_config.get("max_tokens"))


class _Client:
    def __init__(self, cfg, fail_on=None):
        self.state = _S(cfg, fail_on)
        self.agents = _Agents(self.state)


def _silent(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        return fn(*a, **k)


# ---- P. P2-O2: the ONE post-swap step (model_swap.apply_post_swap_settings) --
# Synthetic roster files (model_options / llama.cpp card profiles / the spec
# overlay) in a tempdir, so the window rule, the card temperature and the output
# correction are exercised without depending on the live roster's values.
P_API = "papi/j3-api-model"
P_LLAMA = "openai-proxy/j3-llama-body"
P_OLLAMA = "ollama/j3-local"


class _PCfg:
    enable_reasoner = True      # read (only logged) by the Session's swap copy

    def __init__(self, handle, cw, mt, temp=1.0, mrt=1024):
        self.handle = handle
        self.model = handle
        self.context_window = cw
        self.max_tokens = mt
        self.temperature = temp
        self.max_reasoning_tokens = mrt

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "context_window": self.context_window,
                "max_tokens": self.max_tokens, "temperature": self.temperature,
                "max_reasoning_tokens": self.max_reasoning_tokens}


class _PClient:
    """A Letta stand-in for the post-swap step: retrieve/update on one llm_config
    (a full-dict update keeps the dict's handle) and a registry for models.list."""

    def __init__(self, cfg, registry, fail_update=False, fail_temp=None,
                 ignore_temp=False, ignore_window=False):
        self.cfg = cfg
        self.updates: list[dict] = []
        self.fail_update = fail_update
        self.fail_temp = fail_temp        # an exception class for a temperature-only write
        self.ignore_temp = ignore_temp    # a write that "succeeds" but does not stick
        self.ignore_window = ignore_window  # the same, for the window
        outer = self

        class _Ag:
            def retrieve(self, agent_id=None):
                return _AgentObj(outer.cfg)

            def update(self, agent_id=None, model=None, llm_config=None):
                outer.updates.append(dict(llm_config or {"model": model}))
                if outer.fail_update:
                    raise RuntimeError("letta boom on a settings write")
                d = llm_config or {}
                temp_change = d.get("temperature") != outer.cfg.temperature
                if temp_change and outer.fail_temp is not None:
                    raise outer.fail_temp("synthetic sampling write failure")
                temp = (outer.cfg.temperature if (temp_change and outer.ignore_temp)
                        else d.get("temperature"))
                window = (outer.cfg.context_window if outer.ignore_window
                          else d.get("context_window"))
                outer.cfg = _PCfg(d.get("handle") or d.get("model"), window,
                                  d.get("max_tokens"), temp,
                                  d.get("max_reasoning_tokens"))

        class _Models:
            def list(self):
                from types import SimpleNamespace as _NS
                if outer.registry_down:
                    raise ConnectionError("synthetic registry outage")
                return [_NS(handle=h, max_context_window=m)
                        for h, m in registry.items()]

        self.registry_down = False

        self.agents = _Ag()
        self.models = _Models()


class _RClient:
    """A Letta stand-in for the REAL two-step swap followed by the post-swap
    step (integration review I7): a naked update(model=) moves the handle,
    ZEROES the reasoning budget and re-derives the window (the registry
    maximum), max_tokens 16384, temperature 1.0 — the 0.16.8 shape; a
    full-dict update honours the dict, except that while `drop_mrt` is set the
    reasoning budget it carries is acknowledged and NOT applied."""

    def __init__(self, cfg, registry):
        self.cfg = cfg
        self.registry = registry
        self.drop_mrt = False
        self.updates: list[dict] = []
        outer = self

        class _Ag:
            def retrieve(self, agent_id=None):
                return _AgentObj(outer.cfg)

            def update(self, agent_id=None, model=None, llm_config=None):
                outer.updates.append({"model": model, "llm_config": llm_config})
                if model is not None:
                    outer.cfg = _PCfg(model, outer.registry.get(model, 32768),
                                      16384, 1.0, 0)
                if isinstance(llm_config, dict):
                    d = llm_config
                    mrt = (outer.cfg.max_reasoning_tokens if outer.drop_mrt
                           else d.get("max_reasoning_tokens"))
                    outer.cfg = _PCfg(d.get("handle"), d.get("context_window"),
                                      d.get("max_tokens"), d.get("temperature"),
                                      mrt)

        class _Models:
            def list(self):
                from types import SimpleNamespace as _NS
                return [_NS(handle=h, max_context_window=m)
                        for h, m in outer.registry.items()]

        self.agents = _Ag()
        self.models = _Models()


def _reasoning_cases(td: Path) -> None:
    """Integration review I7: the two-step swap reports a reasoning budget
    that did not stick (mrt_preserved False) without raising, and the shared
    post-swap step never heard of it — window, temperature and record fine
    meant settlement_complete True and the owed marker cleared. A later day on
    the same model then saw nothing owed and did nothing, while a Session's
    own repair would still have restored 1,024: the channels no longer agreed.
    Verified reasoning is now a precondition of settlement."""
    import yaml as _yaml
    opts = td / "r-model_options.json"
    ADAPT = next(iter(model_swap.ADAPTIVE_ONLY_HANDLES))
    R_API, R_OLD = "rapi/i7-api-model", "ollama/i7-old"
    opts.write_text(json.dumps({
        "api_models": [{"value": R_API}, {"value": ADAPT}],
        "local_models": [{"value": R_OLD}]}), encoding="utf-8")
    overlay = td / "r-overlay.json"
    overlay.write_text(json.dumps({"models": {}}), encoding="utf-8")
    beings = td / "r-beings"
    beings.mkdir()
    man = beings / "i7-being.yaml"
    registry = {R_API: 240000, ADAPT: 240000}
    step = model_swap.apply_post_swap_settings

    def _fresh_manifest():
        man.write_text("schema_version: 1\nstatus: active\nname: i7-being\n",
                       encoding="utf-8")

    def _rt():
        return (_yaml.safe_load(man.read_text(encoding="utf-8")) or {}) \
            .get("runtime") or {}

    def _settle(c, handle, swap, **kw):
        try:
            return step(c, "agent-i7", handle, {}, being="i7-being",
                        manifest_root=beings, swap=swap, **kw)
        except TypeError:
            # A step that does not take the swap's result at all (the code
            # before I7): show what it does without it.
            r = step(c, "agent-i7", handle, {}, being="i7-being",
                     manifest_root=beings, **kw)
            r["_swap_result_not_accepted"] = True
            return r

    with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts), \
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", overlay):
        # S1 the review's reproduction, with the REAL swap: the being's 4,096
        # budget is to be restored on the new model; Letta acknowledges the
        # write and reads back zero.
        _fresh_manifest()
        c = _RClient(_PCfg(R_OLD, 32768, 4096, 0.7, 4096), registry)
        c.drop_mrt = True
        model_swap.mark_settlement_pending("i7-being", R_API, root=beings)
        swap = model_swap.two_step_model_swap(c, "agent-i7", R_API)
        r = _settle(c, R_API, swap)
        rt = _rt()
        check("S1 a reasoning budget that did not stick (asked 4,096, reads "
              "back 0): the swap reports mrt_preserved False and the step "
              "does NOT call the being settled — errors={'reasoning': "
              "'NotApplied'}, settlement_complete False, the marker kept",
              swap == {"before": R_OLD, "after": R_API, "mrt_preserved": False,
                       "expected_mrt": 4096,
                       "parallel_tool_calls_preserved": True}
              and r["errors"] == {"reasoning": "NotApplied"}
              and r.get("settlement_complete") is False
              and (rt.get("model_pending") or {}).get("handle") == R_API,
              f"swap={swap} r={r} runtime={rt}")
        check("S1 … while the arrival is KEPT and the parts that did settle "
              "stay settled: the being is on the model, its window is the "
              "clamp's 180,000, the model is recorded",
              c.cfg.handle == R_API and c.cfg.context_window == 180000
              and rt.get("model") == R_API
              and r.get("context_window_after") == 180000,
              f"cfg=({c.cfg.handle}, {c.cfg.context_window}) runtime={rt} r={r}")
        # S2 the retry converges: on the same model the swap's own repair
        # restores the budget (it sticks now), and the SAME step call settles
        # and clears the marker.
        c.drop_mrt = False
        swap2 = model_swap.two_step_model_swap(c, "agent-i7", R_API)
        r2 = _settle(c, R_API, swap2)
        check("S2 the same-model retry finishes it: the budget is restored "
              "(original 4,096), mrt_preserved True, settlement_complete True, the "
              "marker cleared",
              swap2.get("mrt_preserved") is True
              and c.cfg.max_reasoning_tokens == 4096 and r2["errors"] == {}
              and r2.get("settlement_complete") is True
              and "model_pending" not in _rt(),
              f"swap2={swap2} mrt={c.cfg.max_reasoning_tokens} r2={r2} "
              f"runtime={_rt()}")
        # S3 a budget that came back at ANOTHER value than the one written is
        # a failed restore too (the swap's own stricter check is honoured).
        _fresh_manifest()
        c = _RClient(_PCfg(R_API, 180000, 16384, 1.0, 1024), registry)
        r = _settle(c, R_API, {"before": R_OLD, "after": R_API,
                               "mrt_preserved": False})
        check("S3 the swap's own verdict is honoured even when the live "
              "budget is non-zero (written 4,096, read back another value): "
              "reasoning NotApplied, settlement owed",
              r["errors"] == {"reasoning": "NotApplied"}
              and r.get("settlement_complete") is False,
              f"r={r}")
        # S4 no swap result passed: the step reads the budget itself, so a
        # caller cannot skip the precondition by saying nothing.
        _fresh_manifest()
        c = _RClient(_PCfg(R_API, 180000, 16384, 1.0, 0), registry)
        try:
            r = step(c, "agent-i7", R_API, {}, being="i7-being",
                     manifest_root=beings)
        except Exception as e:  # noqa: BLE001
            r = {"errors": {"raised": type(e).__name__},
                 "settlement_complete": None}
        c2 = _RClient(_PCfg(R_API, 180000, 16384, 1.0, 1024), registry)
        r_ok = step(c2, "agent-i7", R_API, {})
        check("S4 with no swap result, the step reads the live budget: zero "
              "on a model that takes a budget is NotApplied (owed); a "
              "non-zero budget settles",
              r["errors"] == {"reasoning": "NotApplied"}
              and r.get("settlement_complete") is False
              and r_ok["errors"] == {}
              and r_ok.get("settlement_complete") is True,
              f"r={r} r_ok={r_ok}")
        # S5 an adaptive-only model: ZERO is the desired value, never a
        # failure — through the real swap (full swap and the same-model
        # no-op) and through the step's own reading.
        _fresh_manifest()
        c = _RClient(_PCfg(R_OLD, 32768, 4096, 0.7, 4096), registry)
        swap = model_swap.two_step_model_swap(c, "agent-i7", ADAPT)
        r = _settle(c, ADAPT, swap)
        noop = model_swap.two_step_model_swap(c, "agent-i7", ADAPT)
        r_noop = _settle(c, ADAPT, noop)
        r_bare = step(c, "agent-i7", ADAPT, {})
        check("S5 adaptive-only: the budget is 0 and that is SUCCESS — the "
              "full swap, the same-model no-op (mrt_preserved True) and the "
              "step's own reading all settle",
              c.cfg.max_reasoning_tokens == 0
              and swap.get("mrt_preserved") is True and r["errors"] == {}
              and r.get("settlement_complete") is True
              and noop == {"before": ADAPT, "after": ADAPT,
                           "mrt_preserved": True, "expected_mrt": 0,
                           "parallel_tool_calls_preserved": True}
              and r_noop["errors"] == {} and r_bare["errors"] == {},
              f"mrt={c.cfg.max_reasoning_tokens} swap={swap} r={r} "
              f"noop={noop} r_noop={r_noop} r_bare={r_bare}")
        # S6 … and an adaptive-only model left with an ARMED budget is not at
        # its desired state. R03: re-applying the same model now WRITES the
        # zero (it used to report False and write nothing); the step itself
        # still never writes a budget, so handed an unrepaired reading it
        # keeps the settlement owed.
        c = _RClient(_PCfg(ADAPT, 180000, 16384, 1.0, 1024), registry)
        r_bare = step(c, "agent-i7", ADAPT, {})
        n_before = len(c.updates)
        noop = model_swap.two_step_model_swap(c, "agent-i7", ADAPT)
        r = _settle(c, ADAPT, noop)
        check("S6 adaptive-only with a budget still armed (1,024): the "
              "same-model re-apply writes 0 once (mrt_preserved True), the "
              "step settles; handed no repair the step itself never writes a "
              "budget (reasoning NotApplied)",
              noop.get("mrt_preserved") is True
              and noop.get("expected_mrt") == 0
              and len(c.updates) - n_before >= 1
              and r["errors"] == {}
              and r_bare["errors"] == {"reasoning": "NotApplied"}
              and c.cfg.max_reasoning_tokens == 0,
              f"noop={noop} r={r} r_bare={r_bare} "
              f"mrt={c.cfg.max_reasoning_tokens}")

        # T the Session keeps its OWN copy of the two-step swap; it logged a
        # budget that did not stick as a WARNING and then cleared its failure
        # marker once the shared step answered. It now hands its own
        # verification to the step: the Session's marker stays set (stage
        # "settings"), the manifest marker stays owed, the arrival is kept —
        # and the next Session on the model, once the write sticks, clears both.
        import being_config as _bc
        marker_fn = run_session._swap_with_failure_marker
        scp = td / "r-session_control.json"
        run_session.atomic_write_json(scp, {"session_id": "s1"})
        _fresh_manifest()
        c = _RClient(_PCfg(R_OLD, 32768, 4096, 0.7, 4096), registry)
        c.drop_mrt = True
        with mock.patch.object(_bc, "BEINGS_ROOT", beings):
            _silent(marker_fn, c, "agent-i7", R_API, False, scp,
                    being="i7-being")
            mark1 = json.loads(scp.read_text()).get("model_swap_failed")
            rt1 = _rt()
            state1 = (c.cfg.handle, c.cfg.max_reasoning_tokens)
            c.drop_mrt = False
            _silent(marker_fn, c, "agent-i7", R_API, False, scp,
                    being="i7-being")
            mark2 = json.loads(scp.read_text()).get("model_swap_failed")
            rt2 = _rt()
        check("T1 the Session's own swap copy: a budget that did not stick "
              "is NOT a converged swap — its failure marker is set (stage "
              "'settings'), the manifest marker stays owed, the being stays "
              "on the new model",
              isinstance(mark1, dict) and mark1.get("target") == R_API
              and mark1.get("stage") == "settings"
              and (rt1.get("model_pending") or {}).get("handle") == R_API
              and state1 == (R_API, 0),
              f"marker={mark1} runtime={rt1} state={state1}")
        check("T2 the next Session on the model, once the write sticks, "
              "restores the budget and clears both markers",
              mark2 is None and "model_pending" not in rt2
              and c.cfg.max_reasoning_tokens == 4096,
              f"marker={mark2} runtime={rt2} mrt={c.cfg.max_reasoning_tokens}")


def _post_swap_cases(td: Path) -> None:
    opts = td / "model_options.json"
    opts.write_text(json.dumps({
        "api_models": [{"label": "API", "value": P_API}],
        "local_models": [{"label": "Llama", "value": P_LLAMA},
                         {"label": "Ollama", "value": P_OLLAMA}]}), encoding="utf-8")
    profiles = td / "llamacpp_profiles.json"
    profiles.write_text(json.dumps({"aliases": {
        "j3-llama-body": {"temperature": 0.6}}}), encoding="utf-8")
    overlay = td / "overlay.json"
    overlay.write_text(json.dumps({"models": {
        "j3-llama-body": {"max_output_tokens": 8192}}}), encoding="utf-8")
    beings = td / "beings"
    beings.mkdir()
    (beings / "j3-being.yaml").write_text(
        "schema_version: 1\nstatus: active\nname: j3-being\nkeep_me: 7\n",
        encoding="utf-8")
    registry = {P_API: 240000, P_LLAMA: 131072}

    helper = getattr(model_swap, "apply_post_swap_settings", None)
    if helper is None:
        check("P0 model_swap.apply_post_swap_settings exists (the ONE post-swap "
              "step)", False, "AttributeError: no apply_post_swap_settings")
        return

    with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts), \
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH", profiles), \
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", overlay):
        # P1 API: the generous clamp — min(200000, 0.75 x registry max).
        c = _PClient(_PCfg(P_API, 240000, 4096), registry)
        r = helper(c, "agent-p", P_API, {})
        check("P1 API handle -> clamp window min(200000, 0.75 x 240000) = 180000; "
              "temperature untouched; one write",
              r["window_rule"] == "api" and r["context_window_after"] == 180000
              and c.cfg.context_window == 180000 and c.cfg.temperature == 1.0
              and r["temperature_after"] is None and len(c.updates) == 1
              and r["changed"] == ["context_window"],
              f"r={r} updates={len(c.updates)}")
        # P2 API + the manifest override.
        c = _PClient(_PCfg(P_API, 240000, 4096), registry)
        r = helper(c, "agent-p", P_API, {"context_window": 62000})
        check("P2 API handle honours the manifest context_window override",
              r["context_window_after"] == 62000 and c.cfg.context_window == 62000,
              f"r={r}")
        # P3 llama.cpp: served - 12,288 (rounded down), the card temperature, and
        # the overlay's output cap where the swap left Letta's default.
        c = _PClient(_PCfg(P_LLAMA, 131072, 16384), registry)
        r = helper(c, "agent-p", P_LLAMA, {})
        check("P3 llama.cpp handle -> window 131072 - 12288 = 118000, card "
              "temperature 0.6, max_tokens corrected 16384 -> 8192",
              r["window_rule"] == "llamacpp"
              and r["context_window_after"] == 118000
              and c.cfg.context_window == 118000
              and r["temperature_after"] == 0.6 and c.cfg.temperature == 0.6
              and r["max_tokens_after"] == 8192 and c.cfg.max_tokens == 8192
              and set(r["changed"]) == {"context_window", "max_tokens",
                                        "temperature"},
              f"r={r} cfg=({c.cfg.context_window}, {c.cfg.max_tokens}, "
              f"{c.cfg.temperature})")
        check("P3 the window and the output cap ride ONE write (then the "
              "temperature its own)",
              len(c.updates) == 2 and c.updates[0].get("context_window") == 118000
              and c.updates[0].get("max_tokens") == 8192
              and c.updates[1].get("temperature") == 0.6,
              f"updates={c.updates}")
        # P4 llama.cpp RAISES an Ollama-sized window (a SET, not reduce-only).
        c = _PClient(_PCfg(P_LLAMA, 32768, 8192), registry)
        r = helper(c, "agent-p", P_LLAMA, {})
        check("P4 llama.cpp handle raises a 32,768 window to 118,000",
              c.cfg.context_window == 118000 and r["context_window_after"] == 118000,
              f"r={r}")
        # P5 ollama: reduce-only toward 32,768 (or a lower override); never up.
        c = _PClient(_PCfg(P_OLLAMA, 128000, 8192), registry)
        r = helper(c, "agent-p", P_OLLAMA, {})
        c2 = _PClient(_PCfg(P_OLLAMA, 16000, 8192), registry)
        r2 = helper(c2, "agent-p", P_OLLAMA, {})
        c3 = _PClient(_PCfg(P_OLLAMA, 128000, 8192), registry)
        r3 = helper(c3, "agent-p", P_OLLAMA, {"context_window": 20000})
        check("P5 ollama handle: 128000 -> 32768; 16000 left alone (no write); "
              "a lower override wins; no temperature write",
              r["window_rule"] == "local" and c.cfg.context_window == 32768
              and r2["context_window_after"] is None and c2.updates == []
              and c3.cfg.context_window == 20000
              and r["temperature_after"] is None,
              f"r={r} r2={r2} r3={r3}")
        # P6 the manifest record (being=...): runtime.model, other keys kept.
        c = _PClient(_PCfg(P_API, 240000, 4096), registry)
        r = helper(c, "agent-p", P_API, {}, being="j3-being", manifest_root=beings)
        import yaml as _yaml
        doc = _yaml.safe_load((beings / "j3-being.yaml").read_text(encoding="utf-8"))
        check("P6 being= records runtime.model additively (other keys kept)",
              r["manifest_recorded"] is True and "runtime.model" in r["changed"]
              and (doc.get("runtime") or {}).get("model") == P_API
              and doc.get("keep_me") == 7 and doc.get("status") == "active",
              f"r={r} doc={doc}")
        # P7 a record that cannot be written is reported, never raised.
        c = _PClient(_PCfg(P_API, 240000, 4096), registry)
        r = helper(c, "agent-p", P_API, {}, being="j3-missing",
                   manifest_root=beings)
        check("P7 a failed record -> manifest_recorded False + the error TYPE "
              "(never raised, never the text)",
              r["manifest_recorded"] is False
              and r["errors"].get("manifest") == "FileNotFoundError",
              f"r={r}")
        # P8 a failing settings write is reported; the profile step still runs.
        c = _PClient(_PCfg(P_LLAMA, 131072, 16384), registry, fail_update=True)
        r = helper(c, "agent-p", P_LLAMA, {})
        check("P8 a failing window write -> errors['window'] = 'RuntimeError', "
              "returns; the temperature write was still attempted",
              r["errors"].get("window") == "RuntimeError"
              and r["context_window_after"] is None
              and any("temperature" in u and u.get("temperature") == 0.6
                      for u in c.updates[1:]),
              f"r={r} updates={c.updates}")
        # P9 no being -> no manifest I/O at all.
        before = (beings / "j3-being.yaml").read_bytes()
        c = _PClient(_PCfg(P_OLLAMA, 128000, 8192), registry)
        r = helper(c, "agent-p", P_OLLAMA, {})
        check("P9 without being= the manifest is not touched (record None)",
              r["manifest_recorded"] is None
              and (beings / "j3-being.yaml").read_bytes() == before,
              f"r={r}")
        # P10 never raises, even on a client that is not one.
        try:
            r = helper(None, "agent-p", P_LLAMA, None)
            ok10 = isinstance(r, dict) and "window" in r["errors"]
        except Exception as e:  # noqa: BLE001
            ok10, r = False, f"raised {type(e).__name__}"
        check("P10 a broken client never raises (errors reported)", ok10, f"r={r}")

        # P11 the window remembered for the handle the step lands on is
        # resolved by Stream J1's manifest_window_override (the real one, now
        # on main): the exact per-model entry wins; else the "*" fallback;
        # a map with neither means "derive" for this model. A spy pins that
        # the step asks J1's resolver, for this handle, every time.
        seen: list = []
        real_resolver = model_swap.manifest_window_override

        def _spy(manifest, handle):
            seen.append(handle)
            return real_resolver(manifest, handle)

        p11 = {}
        with mock.patch.object(model_swap, "manifest_window_override", _spy):
            for tag, cw in (("exact", {P_API: 50000, "*": 60000}),
                            ("fallback", {P_LLAMA: 64000, "*": 60000}),
                            ("other-model-only", {P_LLAMA: 64000})):
                c = _PClient(_PCfg(P_API, 240000, 4096), registry)
                r = helper(c, "agent-p", P_API, {"context_window": cw})
                p11[tag] = (r["context_window_after"], dict(r["errors"]))
        check("P11 the remembered window is resolved by J1's "
              "manifest_window_override for the handle landed on: exact entry "
              "50000; else the '*' fallback 60000; a map naming only another "
              "model -> derived 180000",
              p11 == {"exact": (50000, {}), "fallback": (60000, {}),
                      "other-model-only": (180000, {})}
              and seen == [P_API] * 3, f"p11={p11} seen={seen}")

        # P12/P13 (Codex on J3, finding 3): the card temperature is a settled
        # part of the step — a failed or non-sticking write is reported as a
        # TYPE-only errors['temperature'], never as an error-free result.
        c = _PClient(_PCfg(P_LLAMA, 131072, 16384), registry,
                     fail_temp=ConnectionError)
        r = helper(c, "agent-p", P_LLAMA, {})
        check("P12 a profile-only failure (the window landed, the temperature "
              "write raised) -> errors={'temperature': 'ConnectionError'}, not "
              "reported as set",
              r["errors"] == {"temperature": "ConnectionError"}
              and r["temperature_after"] is None
              and "temperature" not in r["changed"]
              and c.cfg.context_window == 118000 and c.cfg.temperature == 1.0,
              f"r={r} temp={c.cfg.temperature}")
        c = _PClient(_PCfg(P_LLAMA, 131072, 16384), registry, ignore_temp=True)
        r = helper(c, "agent-p", P_LLAMA, {})
        check("P13 a temperature write that 'succeeds' but does not stick (read "
              "back 1.0) -> errors={'temperature': 'NotApplied'}, not reported "
              "as set",
              r["errors"] == {"temperature": "NotApplied"}
              and r["temperature_after"] is None
              and "temperature" not in r["changed"] and c.cfg.temperature == 1.0,
              f"r={r} temp={c.cfg.temperature}")
        c = _PClient(_PCfg(P_LLAMA, 131072, 16384), registry)
        r = helper(c, "agent-p", P_LLAMA, {})
        check("P14 a verified temperature write is reported as set (0.6, read "
              "back), with no error",
              r["temperature_after"] == 0.6 and r["errors"] == {}
              and "temperature" in r["changed"], f"r={r}")

        # P15-P18 (Codex on J3, finding 2): the settlement-owed marker. A swap
        # writes runtime.model_pending BEFORE its first write; the step clears
        # it — in the record's own locked write — only when every part settled.
        def _doc():
            return _yaml.safe_load((beings / "j3-being.yaml")
                                   .read_text(encoding="utf-8"))

        c = _PClient(_PCfg(P_LLAMA, 131072, 16384), registry,
                     fail_temp=ConnectionError)
        r = helper(c, "agent-p", P_LLAMA, {}, being="j3-being",
                   manifest_root=beings)
        doc = _doc()
        rt = doc.get("runtime") or {}
        owed = rt.get("model_pending") or {}
        check("P15 a part that fails leaves the settlement OWED: runtime.model "
              "recorded, runtime.model_pending names the handle (with since), "
              "settlement_complete False, other keys kept",
              r.get("settlement_complete") is False and rt.get("model") == P_LLAMA
              and owed.get("handle") == P_LLAMA and bool(owed.get("since"))
              and doc.get("keep_me") == 7, f"r={r} runtime={rt}")
        c = _PClient(_PCfg(P_LLAMA, 118000, 8192, temp=1.0), registry)
        r = helper(c, "agent-p", P_LLAMA, {}, being="j3-being",
                   manifest_root=beings)
        rt = _doc().get("runtime") or {}
        check("P16 a later complete settlement clears runtime.model_pending in "
              "the same record (settlement_complete True)",
              r.get("settlement_complete") is True and "model_pending" not in rt
              and rt.get("model") == P_LLAMA and c.cfg.temperature == 0.6,
              f"r={r} runtime={rt}")
        mark = getattr(model_swap, "mark_settlement_pending", None)
        pend = getattr(model_swap, "pending_settlement", None)
        if mark is None or pend is None:
            check("P17 mark_settlement_pending / pending_settlement exist", False,
                  "AttributeError")
        else:
            mark("j3-being", P_API, root=beings)
            first = (_doc().get("runtime") or {}).get("model_pending")
            mark("j3-being", P_API, root=beings)
            second = (_doc().get("runtime") or {}).get("model_pending")
            check("P17 mark_settlement_pending writes {handle, since}; a re-mark "
                  "for the same handle keeps the first since; "
                  "pending_settlement reads it (junk -> None)",
                  isinstance(first, dict) and first.get("handle") == P_API
                  and first == second and pend(_doc()) == P_API
                  and pend(None) is None
                  and pend({"runtime": {"model_pending": "x"}}) is None
                  and pend({"runtime": []}) is None
                  and _doc().get("keep_me") == 7,
                  f"first={first} second={second}")
        c = _PClient(_PCfg(P_LLAMA, 131072, 8192, temp=0.6), registry,
                     ignore_window=True)
        r = helper(c, "agent-p", P_LLAMA, {})
        check("P18 a window write that 'succeeds' but does not stick (read back "
              "131072) -> errors={'window': 'NotApplied'}, settlement not "
              "complete",
              r["errors"] == {"window": "NotApplied"}
              and r.get("settlement_complete") is False
              and c.cfg.context_window == 131072, f"r={r}")

        # P19/P20 (Codex's confirming pass on J3, finding 1): a PREREQUISITE
        # that cannot be read is not a settled window. The registry read
        # failing (P19), or the caller unable to read the being's manifest
        # (P20, manifest_unavailable=True), means the window for this body
        # cannot be decided: no window is written (never a derived window over
        # a saved one, never a shrink from the current value), the failure is
        # named, the settlement stays owed (the marker is kept by the record) —
        # while the parts that do not depend on it still settle.
        for p_handle, start_cw in ((P_API, 240000), (P_LLAMA, 118000)):
            c = _PClient(_PCfg(p_handle, start_cw, 8192, temp=0.6), registry)
            c.registry_down = True
            r = helper(c, "agent-p", p_handle, {"context_window": 62000},
                       being="j3-being", manifest_root=beings)
            rt = _doc().get("runtime") or {}
            check(f"P19 {p_handle}: the registry read failing -> "
                  "errors={'window': 'RegistryUnavailable'}, no window write "
                  f"(stays {start_cw}), settlement owed (marker kept)",
                  r["errors"] == {"window": "RegistryUnavailable"}
                  and r.get("settlement_complete") is False
                  and c.cfg.context_window == start_cw
                  and r["context_window_after"] is None
                  and (rt.get("model_pending") or {}).get("handle") == p_handle,
                  f"r={r} cw={c.cfg.context_window} runtime={rt}")
        c = _PClient(_PCfg(P_LLAMA, 131072, 16384, temp=1.0), registry)
        try:
            r = helper(c, "agent-p", P_LLAMA, {}, being="j3-being",
                       manifest_root=beings, manifest_unavailable=True)
        except TypeError as e:          # a helper without the parameter
            r = {"errors": {"raised": f"TypeError: {e}"}}
        rt = _doc().get("runtime") or {}
        check("P20 the caller could not read the manifest "
              "(manifest_unavailable) -> errors={'window': "
              "'ManifestUnavailable'}, no window decided (stays 131072); the "
              "output cap and the card temperature still settle; settlement "
              "owed",
              r["errors"] == {"window": "ManifestUnavailable"}
              and r.get("settlement_complete") is False
              and c.cfg.context_window == 131072 and c.cfg.max_tokens == 8192
              and c.cfg.temperature == 0.6
              and (rt.get("model_pending") or {}).get("handle") == P_LLAMA,
              f"r={r} cfg=({c.cfg.context_window}, {c.cfg.max_tokens}, "
              f"{c.cfg.temperature}) runtime={rt}")

        # P21/P22 (Stream J1 fix round 5, Codex's confirming pass 4 on J1,
        # finding 1): a registry that ANSWERS but cannot decide an API body's
        # window — no row for the handle (P21), or a row whose maximum is
        # absent or not a positive int (P22) — is an unresolved window too,
        # never a settled one. clamp_window keeps its fail-open None for its
        # other callers; the settlement step names the case, writes no window
        # (the saved 110,000 is not applied, and none is invented) and keeps
        # the settlement owed.
        for tag, reg, why in (
                ("P21 no row for the handle", {P_LLAMA: 131072},
                 "RegistryRowMissing"),
                ("P22 a row whose maximum is 0", {P_API: 0},
                 "RegistryWindowInvalid"),
                ("P22 a row whose maximum is absent", {P_API: None},
                 "RegistryWindowInvalid")):
            c = _PClient(_PCfg(P_API, 240000, 4096), reg)
            r = helper(c, "agent-p", P_API, {"context_window": {P_API: 110000}},
                       being="j3-being", manifest_root=beings)
            rt = _doc().get("runtime") or {}
            check(f"{tag}: the registry answered but cannot decide the API "
                  f"window -> errors={{'window': '{why}'}}, no window write "
                  "(stays 240000), settlement owed (marker kept)",
                  r["errors"] == {"window": why}
                  and r.get("settlement_complete") is False
                  and c.cfg.context_window == 240000
                  and r["context_window_after"] is None and c.updates == []
                  and (rt.get("model_pending") or {}).get("handle") == P_API,
                  f"r={r} cw={c.cfg.context_window} updates={c.updates} "
                  f"runtime={rt}")
        # P23 — and the fix stays in the API branch: an Ollama body's
        # reduce-only no-op (already at 16,000, no override) reads no
        # registry row and still settles, whatever the registry lists.
        c = _PClient(_PCfg(P_OLLAMA, 16000, 8192), {})
        r = helper(c, "agent-p", P_OLLAMA, {}, being="j3-being",
                   manifest_root=beings)
        rt = _doc().get("runtime") or {}
        check("P23 a legitimate reduce-only local no-op still settles with an "
              "empty registry (no window write, no error, marker cleared)",
              r["errors"] == {} and r.get("settlement_complete") is True
              and c.updates == [] and c.cfg.context_window == 16000
              and "model_pending" not in rt,
              f"r={r} updates={c.updates} runtime={rt}")

    # P24 (Stream J1 fix round 8, Codex's confirming pass 7 on J1): the curated
    # list (model_options.json) cannot be read. is_api_model's own contract
    # answers False then — which made the step settle an API body under the
    # LOCAL rule (128,000 -> 32,768 with no override; a saved 110,000 over
    # 96,000 declined as reduce-only) and clear the marker. The step now reads
    # the kind once and, when the list cannot tell, decides no window: errors
    # {'window': 'ModelListUnreadable'}, window_rule 'unknown', no window
    # write, settlement owed with the marker kept. A llama.cpp body is known
    # by its handle alone and still settles.
    missing_opts = td / "no-such-model-options.json"
    with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", missing_opts), \
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH", profiles), \
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", overlay):
        for tag, start_cw, manifest in (
                ("no override", 128000, {}),
                ("a saved 110,000 over 96,000", 96000,
                 {"context_window": {P_API: 110000}})):
            c = _PClient(_PCfg(P_API, start_cw, 4096), registry)
            r = helper(c, "agent-p", P_API, manifest, being="j3-being",
                       manifest_root=beings)
            rt = _doc().get("runtime") or {}
            check(f"P24 the model list unreadable, an API body ({tag}): no "
                  "window rule guessed — errors={'window': "
                  "'ModelListUnreadable'}, window_rule 'unknown', no window "
                  f"write (stays {start_cw}), settlement owed (marker kept)",
                  r["errors"] == {"window": "ModelListUnreadable"}
                  and r.get("window_rule") == "unknown"
                  and r.get("settlement_complete") is False
                  and c.updates == [] and c.cfg.context_window == start_cw
                  and (rt.get("model_pending") or {}).get("handle") == P_API,
                  f"r={r} cw={c.cfg.context_window} updates={c.updates} "
                  f"runtime={rt}")
        c = _PClient(_PCfg(P_LLAMA, 131072, 8192, temp=0.6), registry)
        r = helper(c, "agent-p", P_LLAMA, {}, being="j3-being",
                   manifest_root=beings)
        check("P24 the model list unreadable, a llama.cpp body (known by its "
              "handle): the window still settles at 131072 - 12288 = 118000",
              r["window_rule"] == "llamacpp" and r["errors"] == {}
              and r.get("settlement_complete") is True
              and c.cfg.context_window == 118000, f"r={r}")

    # P25 (Stream J1 fix round 9, Codex's confirming pass 8 on J1): a list that
    # READS but does not name this body — an incomplete edit or restoration
    # naming only other models, or a malformed api_models group beside a valid
    # local group — is not a positive classification either. "local" needs
    # the handle itself in the list; otherwise the window rule is not chosen:
    # errors {'window': 'ModelNotListed'}, window_rule 'unknown', no window
    # write, the settlement owed with the marker kept. A body the list DOES
    # name keeps its group.
    unrelated = td / "unrelated-only.json"
    unrelated.write_text(json.dumps({
        "api_models": [],
        "local_models": [{"value": "ollama/review-local"}]}), encoding="utf-8")
    bad_api = td / "malformed-api-group.json"
    bad_api.write_text(json.dumps({
        "api_models": "not-a-list",
        "local_models": [{"value": "ollama/review-local"}]}), encoding="utf-8")
    for roster_tag, roster in (("only other models", unrelated),
                               ("a malformed api group", bad_api)):
        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", roster), \
                mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                                  profiles), \
                mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", overlay):
            for tag, start_cw, manifest in (
                    ("no override", 128000, {}),
                    ("a saved 110,000 over 96,000", 96000,
                     {"context_window": {P_API: 110000}})):
                c = _PClient(_PCfg(P_API, start_cw, 4096), registry)
                r = helper(c, "agent-p", P_API, manifest, being="j3-being",
                           manifest_root=beings)
                rt = _doc().get("runtime") or {}
                check(f"P25 a readable list naming {roster_tag}, not this API "
                      f"body ({tag}): errors={{'window': 'ModelNotListed'}}, "
                      "window_rule 'unknown', no window write (stays "
                      f"{start_cw}), settlement owed (marker kept)",
                      r["errors"] == {"window": "ModelNotListed"}
                      and r.get("window_rule") == "unknown"
                      and r.get("settlement_complete") is False
                      and c.updates == [] and c.cfg.context_window == start_cw
                      and (rt.get("model_pending") or {}).get("handle")
                      == P_API,
                      f"r={r} cw={c.cfg.context_window} updates={c.updates} "
                      f"runtime={rt}")
            # The body the list does name keeps the local rule.
            c = _PClient(_PCfg("ollama/review-local", 16000, 8192), {})
            r = helper(c, "agent-p", "ollama/review-local", {})
            check(f"P25 a readable list naming {roster_tag}: the LISTED local "
                  "body still takes the local rule and settles (16000 left "
                  "alone, no error)",
                  r.get("window_rule") == "local" and r["errors"] == {}
                  and r.get("settlement_complete") is True
                  and c.updates == [], f"r={r}")

    # P26-P29 (pre-move-in close-out, integration review I3): a llama.cpp
    # body's window comes ONLY from its registered maximum (the served -c).
    # The API branch already told "no row" and "an unusable maximum" from a
    # decided window; the llama.cpp branch fell back to the being's CURRENT
    # window — which, on a settlement retried after a later part failed, is
    # the already-settled 249,000, so the 12,288 reply headroom came off
    # twice (236,000) and the marker was cleared — and a zero maximum settled
    # with no resize at all (a raw 262,144, no reply headroom, certified).
    LC = "openai-proxy/j3-llama-body"
    with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts), \
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH", profiles), \
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", overlay):
        # P26 the review's reproduction: settled at 249,000, a marker left by
        # a later part that failed, and the retry meets a registry that
        # answers WITHOUT a row for the handle.
        model_swap.mark_settlement_pending("j3-being", LC, root=beings)
        c = _PClient(_PCfg(LC, 249000, 8192, temp=0.6), {P_API: 240000})
        r = helper(c, "agent-p", LC, {}, being="j3-being", manifest_root=beings)
        rt = _doc().get("runtime") or {}
        check("P26 llama.cpp, the registry answers without a row for the "
              "handle: errors={'window': 'RegistryRowMissing'}, NO window "
              "write (249,000 stays — never 236,000, the headroom taken "
              "twice), settlement owed (marker kept)",
              r["errors"] == {"window": "RegistryRowMissing"}
              and r.get("settlement_complete") is False
              and c.cfg.context_window == 249000 and c.updates == []
              and r["context_window_after"] is None
              and (rt.get("model_pending") or {}).get("handle") == LC,
              f"r={r} cw={c.cfg.context_window} updates={c.updates} "
              f"runtime={rt}")
        # P27 a row whose maximum cannot be a served window: zero, negative,
        # absent, a bool. The naked swap's raw 262,144 must not be certified.
        for tag, bad_max in (("0", 0), ("negative", -4096), ("absent", None),
                             ("a bool", True)):
            c = _PClient(_PCfg(LC, 262144, 8192, temp=0.6), {LC: bad_max})
            r = helper(c, "agent-p", LC, {}, being="j3-being",
                       manifest_root=beings)
            rt = _doc().get("runtime") or {}
            check(f"P27 llama.cpp, a row whose maximum is {tag}: errors="
                  "{'window': 'RegistryWindowInvalid'}, no window write "
                  "(262,144 stays, NOT certified), settlement owed (marker "
                  "kept)",
                  r["errors"] == {"window": "RegistryWindowInvalid"}
                  and r.get("settlement_complete") is False
                  and c.cfg.context_window == 262144 and c.updates == []
                  and (rt.get("model_pending") or {}).get("handle") == LC,
                  f"r={r} cw={c.cfg.context_window} updates={c.updates} "
                  f"runtime={rt}")
        # P28 a positive maximum too small to hold the reply headroom gives
        # the rule nothing to write either: undecided, never "settled".
        c = _PClient(_PCfg(LC, 16000, 8192, temp=0.6), {LC: 16000})
        r = helper(c, "agent-p", LC, {}, being="j3-being", manifest_root=beings)
        check("P28 llama.cpp, a registered maximum under the reply headroom "
              "(16,000): RegistryWindowInvalid, no window write, settlement "
              "owed",
              r["errors"] == {"window": "RegistryWindowInvalid"}
              and r.get("settlement_complete") is False and c.updates == [],
              f"r={r} updates={c.updates}")
        # P29 the parts that do not depend on the window still settle (the
        # P20 rule): the output cap and the card temperature are written and
        # read back while the window stays undecided and the marker owed.
        c = _PClient(_PCfg(LC, 249000, 16384, temp=1.0), {})
        r = helper(c, "agent-p", LC, {}, being="j3-being", manifest_root=beings)
        rt = _doc().get("runtime") or {}
        check("P29 llama.cpp, no registry row: the output cap (8192) and the "
              "card temperature (0.6) still settle; the window stays 249,000 "
              "and owed",
              r["errors"] == {"window": "RegistryRowMissing"}
              and c.cfg.context_window == 249000 and c.cfg.max_tokens == 8192
              and c.cfg.temperature == 0.6
              and r.get("settlement_complete") is False
              and (rt.get("model_pending") or {}).get("handle") == LC,
              f"r={r} cfg=({c.cfg.context_window}, {c.cfg.max_tokens}, "
              f"{c.cfg.temperature}) runtime={rt}")
        # P30 once the registry lists the body again, the SAME retry settles:
        # the window is already the rule's 249,000 (no write), the marker is
        # cleared. And a healthy first settle from the raw 262,144 still works.
        c = _PClient(_PCfg(LC, 249000, 8192, temp=0.6), {LC: 262144})
        r = helper(c, "agent-p", LC, {}, being="j3-being", manifest_root=beings)
        rt = _doc().get("runtime") or {}
        c2 = _PClient(_PCfg(LC, 262144, 8192, temp=0.6), {LC: 262144})
        r2 = helper(c2, "agent-p", LC, {})
        check("P30 llama.cpp, the row is back: the retry settles at 249,000 "
              "with no write and clears the marker; a first settle from the "
              "raw 262,144 writes 249,000",
              r["errors"] == {} and r.get("settlement_complete") is True
              and c.updates == [] and c.cfg.context_window == 249000
              and "model_pending" not in rt
              and r2["errors"] == {} and c2.cfg.context_window == 249000
              and r2["context_window_after"] == 249000,
              f"r={r} updates={c.updates} runtime={rt} r2={r2}")
        # P31 the creation-time fallback stays where it belongs: at CREATE the
        # agent's window IS the registry value Letta just wrote, so
        # local_window_target (provisioning's caller) still derives from it
        # when the registry cannot say.
        c = _PClient(_PCfg(LC, 131072, 8192), {})
        check("P31 local_window_target (the creation-time helper) keeps its "
              "fallback to the current window: 131,072 -> 118,000 with no "
              "registry row",
              model_swap.local_window_target(c, LC, 131072) == 118000,
              f"got={model_swap.local_window_target(c, LC, 131072)}")

    # P32-P35 (integration review I1, second half): the step settles ONLY the
    # handle the being is actually on. It used to take whatever configuration
    # it retrieved and write the REQUESTED handle's window, output cap and
    # manifest record onto it — so a settlement that lost its lease to another
    # caller left that caller's GPT-4o at the llama.cpp body's 249,000 window
    # with the manifest naming the wrong model and no marker. Now a live handle
    # that is not the requested one is a refusal: nothing is written, nothing
    # is recorded, and whatever marker is owed stays exactly as it is.
    with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts), \
            mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH", profiles), \
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", overlay):
        both = {P_API: 128000, LC: 262144}
        man = beings / "j3-being.yaml"
        # P32 the review's end state: another caller has fully settled the
        # being on the API model (110,000 window, 16,384 cap; the manifest
        # names it; nothing owed). A late settlement for the llama.cpp body
        # must change nothing at all.
        man.write_text("schema_version: 1\nstatus: active\nname: j3-being\n"
                       f"keep_me: 7\nruntime:\n  model: {P_API}\n",
                       encoding="utf-8")
        before = man.read_bytes()
        c = _PClient(_PCfg(P_API, 110000, 16384, temp=1.0), both)
        r = helper(c, "agent-p", LC, {}, being="j3-being", manifest_root=beings)
        check("P32 the being is on ANOTHER model than the one asked to settle: "
              "errors={'handle': 'HandleMismatch'}, no Letta write (110,000 / "
              "16,384 / 1.0 stand — never 249,000 / 8,192), the manifest "
              "byte-unchanged (it still names the model the being is on)",
              r["errors"] == {"handle": "HandleMismatch"}
              and r.get("settlement_complete") is False and c.updates == []
              and (c.cfg.context_window, c.cfg.max_tokens, c.cfg.temperature)
              == (110000, 16384, 1.0)
              and man.read_bytes() == before and r["changed"] == []
              and r["manifest_recorded"] is False,
              f"r={r} updates={c.updates} cfg=({c.cfg.context_window}, "
              f"{c.cfg.max_tokens}, {c.cfg.temperature}) "
              f"manifest_changed={man.read_bytes() != before}")
        # P33 the swap did not take (the being is still on its old model) and
        # the marker written before the swap names the requested handle: the
        # refusal leaves that marker OWED, so the same request retries.
        model_swap.mark_settlement_pending("j3-being", LC, root=beings)
        owed_before = (_doc().get("runtime") or {}).get("model_pending")
        c = _PClient(_PCfg(P_OLLAMA, 32768, 8192), both)
        r = helper(c, "agent-p", LC, {}, being="j3-being", manifest_root=beings)
        rt = _doc().get("runtime") or {}
        check("P33 the refusal leaves the settlement OWED: the marker for the "
              "requested handle is untouched, runtime.model still names the "
              "model the being is on, nothing written",
              r["errors"] == {"handle": "HandleMismatch"}
              and rt.get("model_pending") == owed_before
              and (owed_before or {}).get("handle") == LC
              and rt.get("model") == P_API and c.updates == []
              and c.cfg.context_window == 32768,
              f"r={r} runtime={rt} updates={c.updates}")
        # P34 a configuration that names no model at all is not "on the handle".
        c = _PClient(_PCfg(None, 262144, 8192), both)
        r = helper(c, "agent-p", LC, {})
        check("P34 a live configuration with no handle is a mismatch too "
              "(nothing written; without being= the record stays not-asked)",
              r["errors"] == {"handle": "HandleMismatch"} and c.updates == []
              and r["manifest_recorded"] is None, f"r={r}")
        # P35 the reading is the swap's own (handle, else model): a being whose
        # configuration carries the handle only as `model` still settles.
        cfg = _PCfg(LC, 262144, 8192, temp=0.6)
        cfg.handle = None
        c = _PClient(cfg, both)
        r = helper(c, "agent-p", LC, {})
        check("P35 the live handle is read the way the swap reads it (handle, "
              "else model): a matching `model` settles (262,144 -> 249,000)",
              "handle" not in r["errors"]
              and r["context_window_after"] == 249000, f"r={r}")

        # P36-P38: the swap's OWN read-back is evidence of where the being is,
        # and the step is handed it (`swap`). It honoured the reasoning half of
        # that result and ignored the handle half — so when the swap had not
        # taken AND the step's own read then failed, it fell through to its
        # "could not read" path and recorded the requested model in the
        # manifest for a being that was not on it.
        def _unreadable(*_a, **_k):
            raise ConnectionError("synthetic read outage")

        not_taken = {"before": P_OLLAMA, "after": P_OLLAMA,
                     "mrt_preserved": False}
        # P36 the double fault. The manifest is as P33 left it: it names the
        # API model, with a settlement owed for the llama.cpp body.
        before = man.read_bytes()
        c = _PClient(_PCfg(P_OLLAMA, 32768, 8192), both)
        c.agents.retrieve = _unreadable
        r = helper(c, "agent-p", LC, {}, being="j3-being", manifest_root=beings,
                   swap=not_taken)
        check("P36 the swap says the being is NOT on the handle and the step's "
              "own read fails: still the refusal — errors={'handle': "
              "'HandleMismatch'}, no write, the manifest byte-unchanged (the "
              "requested model is never recorded for a being that is not on it)",
              r["errors"] == {"handle": "HandleMismatch"} and c.updates == []
              and r["manifest_recorded"] is False and r["changed"] == []
              and r.get("settlement_complete") is False
              and man.read_bytes() == before,
              f"r={r} updates={c.updates} "
              f"manifest_changed={man.read_bytes() != before}")
        # P37 conflicting evidence — the swap's read-back says another model,
        # the step's own read says the handle: either one saying "not on it" is
        # a refusal (the identical request retries and settles).
        before = man.read_bytes()
        c = _PClient(_PCfg(LC, 262144, 8192, temp=0.6), both)
        r = helper(c, "agent-p", LC, {}, being="j3-being", manifest_root=beings,
                   swap=not_taken)
        check("P37 the swap's read-back says another model while the step's "
              "own read says the handle: refused on the swap's word — nothing "
              "written (262,144 / 0.6 stand), nothing recorded",
              r["errors"] == {"handle": "HandleMismatch"} and c.updates == []
              and (c.cfg.context_window, c.cfg.temperature) == (262144, 0.6)
              and man.read_bytes() == before,
              f"r={r} updates={c.updates} "
              f"manifest_changed={man.read_bytes() != before}")
        # P38 the existing truthful behaviour is kept: a swap that DID take
        # (its read-back names the handle) followed by a step that cannot read
        # the being is not a mismatch — the failure is named by type, the
        # model the swap verified is recorded, and the settlement stays owed.
        c = _PClient(_PCfg(LC, 262144, 8192, temp=0.6), both)
        c.agents.retrieve = _unreadable
        r = helper(c, "agent-p", LC, {}, being="j3-being", manifest_root=beings,
                   swap={"before": P_OLLAMA, "after": LC, "mrt_preserved": True})
        rt = _doc().get("runtime") or {}
        check("P38 a swap that took, then a step that cannot read the being: "
              "not a mismatch — the window failure is named by type, the "
              "verified model is recorded, the marker stays owed",
              "handle" not in r["errors"]
              and r["errors"].get("window") == "ConnectionError"
              and r.get("settlement_complete") is False and c.updates == []
              and rt.get("model") == LC
              and (rt.get("model_pending") or {}).get("handle") == LC,
              f"r={r} runtime={rt}")


def _fix_round_cases(td: Path) -> None:
    """N2-1/N2-4/G-L4: final-state proof and a retry's original budget."""
    import yaml
    import being_config
    opts = td / "fix-options.json"
    opts.write_text(json.dumps({"api_models": [{"value": P_API}],
                               "local_models": [{"value": P_LLAMA}]}))
    overlay = td / "fix-overlay.json"
    overlay.write_text(json.dumps({"models": {}}))
    man = td / "fix-check.yaml"
    registry = {P_API: 240000, P_LLAMA: 131072}
    with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts), \
            mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", overlay), \
            mock.patch.object(being_config, "BEINGS_ROOT", td):
        for stage in ("window", "temperature"):
            man.write_text("schema_version: 1\nstatus: active\nname: fix-check\n")
            target = P_API if stage == "window" else P_LLAMA
            c = _RClient(_PCfg("ollama/old", 32768, 4096, 1.0, 4096), registry)
            model_swap.mark_settlement_pending("fix-check", target)
            swap = model_swap.two_step_model_swap(c, "synthetic-agent", target)
            orig = c.agents.update
            def reset_after_write(**kw):
                orig(**kw)
                c.cfg.max_reasoning_tokens = 0
            with mock.patch.object(c.agents, "update", reset_after_write), \
                    mock.patch.object(model_swap, "settle_llamacpp_profile",
                                      lambda *a: reset_after_write(
                                          llm_config={**c.cfg.model_dump(), "temperature": 0.6})
                                      or {"status": "set", "temperature": 0.6}
                                      if stage == "temperature" else {"status": "noop"}):
                r = model_swap.apply_post_swap_settings(
                    c, "synthetic-agent", target, {}, being="fix-check", swap=swap)
            doc = yaml.safe_load(man.read_text())
            check(f"F1 final {stage} write resets reasoning: settlement stays owed at 4096",
                  r["errors"].get("reasoning") == "NotApplied"
                  and not r["settlement_complete"]
                  and doc["runtime"]["model_pending"].get("expected_mrt") == 4096,
                  f"r={r} runtime={doc.get('runtime')}")

        man.write_text("schema_version: 1\nstatus: active\nname: fix-check\n")
        c = _RClient(_PCfg("ollama/old", 32768, 4096, 1.0, 4096), registry)
        orig = c.agents.update
        def wrong_nonzero(**kw):
            orig(**kw)
            if kw.get("llm_config") is not None:
                c.cfg.max_reasoning_tokens = 2048
        model_swap.mark_settlement_pending("fix-check", P_API)
        with mock.patch.object(c.agents, "update", wrong_nonzero):
            swap = model_swap.two_step_model_swap(c, "synthetic-agent", P_API)
            model_swap.apply_post_swap_settings(c, "synthetic-agent", P_API, {},
                                               being="fix-check", swap=swap)
            owed = yaml.safe_load(man.read_text())
            swap2 = model_swap.two_step_model_swap(c, "synthetic-agent", P_API)
            r = model_swap.apply_post_swap_settings(c, "synthetic-agent", P_API,
                                                   owed, being="fix-check", swap=swap2)
        check("F2 wrong nonzero retry cannot redefine 4096 as 2048",
              not r["settlement_complete"] and r["errors"].get("reasoning") == "NotApplied"
              and yaml.safe_load(man.read_text())["runtime"]["model_pending"].get("expected_mrt") == 4096,
              f"r={r} runtime={yaml.safe_load(man.read_text()).get('runtime')}")
        r = model_swap.apply_post_swap_settings(c, "synthetic-agent", P_API,
                                               owed, being="fix-check")
        check("F3 no-swap result verifies the owed exact value",
              r["errors"].get("reasoning") == "NotApplied" and not r["settlement_complete"],
              f"r={r}")
        swap3 = model_swap.two_step_model_swap(c, "synthetic-agent", P_API)
        r = model_swap.apply_post_swap_settings(c, "synthetic-agent", P_API,
                                               owed, being="fix-check", swap=swap3)
        check("F4 healthy repair restores original 4096 and clears marker",
              c.cfg.max_reasoning_tokens == 4096 and r["settlement_complete"]
              and "model_pending" not in yaml.safe_load(man.read_text())["runtime"],
              f"r={r} mrt={c.cfg.max_reasoning_tokens}")
        c = _PClient(_PCfg(P_LLAMA, 131072, 8192), registry)
        r = model_swap.apply_post_swap_settings(c, "synthetic-agent", P_LLAMA,
                                               {"context_window": {P_LLAMA: 1000}})
        check("F5 unusable llama.cpp override is undecided and stays owed",
              r["errors"].get("window") == "WindowOverrideInvalid"
              and not r["settlement_complete"] and c.cfg.context_window == 131072,
              f"r={r}")
        for target in (P_API, next(iter(model_swap.ADAPTIVE_ONLY_HANDLES))):
            c = _Client(_Cfg("ollama/old", 4096, max_tokens=16384))
            c.state.ignore_model = True
            r = _silent(run_session.two_step_model_swap, c, "synthetic-agent", target, False)
            check(f"F6 Session mismatch to {target}: one attempted update, old config untouched",
                  c.state.n_updates == 1 and c.state.cfg.max_reasoning_tokens == 4096
                  and c.state.cfg.max_tokens == 16384 and r is False,
                  f"updates={c.state.n_updates} mrt={c.state.cfg.max_reasoning_tokens} r={r}")


def main() -> int:
    OLD, NEW = "ollama/qwen3:32b", "ollama/mistral-small:24b"
    ADAPT = next(iter(model_swap.ADAPTIVE_ONLY_HANDLES))

    # ---- A. model_swap helper: call-1 raises on step 2, call-2 converges ----
    c = _Client(_Cfg(OLD, 1024), fail_on=2)  # fail on the 2nd update (step 2)
    raised = False
    try:
        _silent(model_swap.two_step_model_swap, c, "agent-x", NEW)
    except Exception:
        raised = True
    check("A call-1 raises when step 2 fails mid-swap", raised)
    check("A after call-1 the agent is ON target with MRT zeroed (partial state)",
          c.state.cfg.handle == NEW and c.state.cfg.max_reasoning_tokens == 0,
          f"handle={c.state.cfg.handle} mrt={c.state.cfg.max_reasoning_tokens}")

    c.state.fail_on = None  # step 2 no longer fails
    n_before = c.state.n_updates
    res = _silent(model_swap.two_step_model_swap, c, "agent-x", NEW)
    check("A call-2 (already-on-target, MRT=0) issues a restore update",
          c.state.n_updates > n_before, f"updates={c.state.n_updates}")
    check("A call-2 converges — MRT restored > 0",
          c.state.cfg.max_reasoning_tokens > 0 and res["mrt_preserved"] is True,
          f"mrt={c.state.cfg.max_reasoning_tokens} res={res}")

    # ---- B. adaptive-only already-on-target with MRT 0 -> NO restore ----
    c2 = _Client(_Cfg(ADAPT, 0))
    n0 = c2.state.n_updates
    _silent(model_swap.two_step_model_swap, c2, "agent-y", ADAPT)
    check("B adaptive-only on-target keeps MRT=0 (never arms a reasoning budget)",
          c2.state.cfg.max_reasoning_tokens == 0 and c2.state.n_updates == n0,
          f"mrt={c2.state.cfg.max_reasoning_tokens} updates={c2.state.n_updates}")

    # ---- C. normal already-on-target with MRT>0 -> true no-op ----
    c3 = _Client(_Cfg(OLD, 2048))
    n0 = c3.state.n_updates
    res3 = _silent(model_swap.two_step_model_swap, c3, "agent-z", OLD)
    check("C already-on-target with MRT>0 is a true no-op (no update issued)",
          c3.state.n_updates == n0 and res3["mrt_preserved"] is True,
          f"updates={c3.state.n_updates} res={res3}")

    # ---- D. run_session copy converges the same way ----
    c4 = _Client(_Cfg(NEW, 0))  # already on target, MRT zeroed
    n0 = c4.state.n_updates
    _silent(run_session.two_step_model_swap, c4, "agent-r", NEW, False)
    check("D run_session.two_step_model_swap converges a zeroed MRT on target",
          c4.state.cfg.max_reasoning_tokens > 0 and c4.state.n_updates > n0,
          f"mrt={c4.state.cfg.max_reasoning_tokens} updates={c4.state.n_updates}")

    # ---- F. HR-008 rider: on-target repair converges a stale max_tokens ----
    _overlay = mock.patch.object(model_swap, "corrected_max_output",
                                 lambda h: 128000 if h == NEW else None)
    # F1: healthy MRT but max_tokens differs from the overlay's corrected max
    #     output -> ONE update correcting max_tokens; MRT untouched.
    c5 = _Client(_Cfg(NEW, 2048, max_tokens=16384))
    n0 = c5.state.n_updates
    with _overlay:
        res5 = _silent(model_swap.two_step_model_swap, c5, "agent-f", NEW)
    check("F1 on-target stale max_tokens -> corrected in one update, MRT kept",
          c5.state.n_updates == n0 + 1
          and c5.state.cfg.max_tokens == 128000
          and c5.state.cfg.max_reasoning_tokens == 2048
          and res5["mrt_preserved"] is True,
          f"updates={c5.state.n_updates} max_tokens={c5.state.cfg.max_tokens} "
          f"mrt={c5.state.cfg.max_reasoning_tokens} res={res5}")
    # F2: partial swap (MRT=0) AND stale max_tokens -> one update converges both.
    c6 = _Client(_Cfg(NEW, 0, max_tokens=16384))
    n0 = c6.state.n_updates
    with _overlay:
        res6 = _silent(model_swap.two_step_model_swap, c6, "agent-g", NEW)
    check("F2 partial swap + stale max_tokens -> one update converges both",
          c6.state.n_updates == n0 + 1
          and c6.state.cfg.max_tokens == 128000
          and c6.state.cfg.max_reasoning_tokens == 1024
          and res6["mrt_preserved"] is True,
          f"updates={c6.state.n_updates} max_tokens={c6.state.cfg.max_tokens} "
          f"mrt={c6.state.cfg.max_reasoning_tokens} res={res6}")
    # F3: overlay-silent handle + healthy MRT stays a TRUE no-op.
    c7 = _Client(_Cfg(NEW, 2048, max_tokens=16384))
    n0 = c7.state.n_updates
    res7 = _silent(model_swap.two_step_model_swap, c7, "agent-h", NEW)
    check("F3 overlay-silent handle stays a true no-op (no update issued)",
          c7.state.n_updates == n0 and c7.state.cfg.max_tokens == 16384
          and res7["mrt_preserved"] is True,
          f"updates={c7.state.n_updates} max_tokens={c7.state.cfg.max_tokens}")

    # ---- J. R03: re-applying the same adaptive-only model clears a budget ----
    # An adaptive-only handle must hold ZERO; an armed budget (a hand edit in
    # the runtime settings, a handle adopted before it was known to be
    # adaptive) 400s every turn. The same-model repair used to skip these
    # handles, so it wrote nothing and left the budget armed. One desired-state
    # comparison now serves ordinary and adaptive handles alike.
    j1 = _Client(_Cfg(ADAPT, 1024))
    res_j1 = _silent(model_swap.two_step_model_swap, j1, "agent-j1", ADAPT)
    check("J1 adaptive-only on-target holding 1,024: ONE write, reads back 0, "
          "mrt_preserved True, expected 0",
          j1.state.n_updates == 1 and j1.state.cfg.max_reasoning_tokens == 0
          and res_j1 == {"before": ADAPT, "after": ADAPT,
                         "mrt_preserved": True, "expected_mrt": 0,
                         "parallel_tool_calls_preserved": True},
          f"updates={j1.state.n_updates} "
          f"mrt={j1.state.cfg.max_reasoning_tokens} res={res_j1}")
    j1b = _silent(model_swap.two_step_model_swap, j1, "agent-j1", ADAPT)
    check("J1 … and re-applying again is a true no-op (no further write)",
          j1.state.n_updates == 1 and j1b["mrt_preserved"] is True,
          f"updates={j1.state.n_updates} res={j1b}")
    for label, held in (("0", 0), ("absent", None)):
        jz = _Client(_Cfg(ADAPT, held))
        res_jz = _silent(model_swap.two_step_model_swap, jz, "agent-jz", ADAPT)
        check(f"J2 adaptive-only on-target with the budget already {label}: "
              "no write at all, reported as at its desired state",
              jz.state.n_updates == 0 and res_jz["mrt_preserved"] is True,
              f"updates={jz.state.n_updates} res={res_jz}")
    j3 = _Client(_Cfg(ADAPT, 1024, max_tokens=16384))
    with mock.patch.object(model_swap, "corrected_max_output",
                           lambda h: 64000 if h == ADAPT else None):
        res_j3 = _silent(model_swap.two_step_model_swap, j3, "agent-j3", ADAPT)
    check("J3 adaptive-only holding 1,024 AND a stale output cap: one write "
          "converges both (budget 0, cap corrected)",
          j3.state.n_updates == 1 and j3.state.cfg.max_reasoning_tokens == 0
          and j3.state.cfg.max_tokens == 64000
          and res_j3["mrt_preserved"] is True,
          f"updates={j3.state.n_updates} cfg={j3.state.cfg.model_dump()} "
          f"res={res_j3}")
    j4 = _Client(_Cfg(ADAPT, 1024))
    n0 = j4.state.n_updates
    _silent(run_session.two_step_model_swap, j4, "agent-j4", ADAPT, False)
    check("J4 the Session's copy: adaptive-only holding 1,024 -> one write, "
          "reads back 0",
          j4.state.n_updates == n0 + 1 and j4.state.cfg.max_reasoning_tokens == 0,
          f"updates={j4.state.n_updates - n0} "
          f"mrt={j4.state.cfg.max_reasoning_tokens}")
    j5 = _Client(_Cfg(ADAPT, 0))
    _silent(run_session.two_step_model_swap, j5, "agent-j5", ADAPT, False)
    check("J4 the Session's copy: adaptive-only already 0 -> no write",
          j5.state.n_updates == 0, f"updates={j5.state.n_updates}")
    # A stale marker that carried a non-zero goal for an adaptive handle must
    # never be written onto it: the repair writes 0 whatever the goal says.
    j6 = _Client(_Cfg(ADAPT, 1024))
    with mock.patch.object(model_swap, "prepare_settlement",
                           lambda *a, **k: 2048):
        _silent(model_swap.two_step_model_swap, j6, "agent-j6", ADAPT,
                being="j-being")
    check("J5 even with an owed goal of 2,048 recorded for an adaptive-only "
          "handle, the repair writes 0 — never arms a budget",
          j6.state.cfg.max_reasoning_tokens == 0
          and all((u["llm_config"] or {}).get("max_reasoning_tokens") == 0
                  for u in j6.state.updates),
          f"updates={j6.state.updates}")
    # The no-op return reads the budget WITHOUT the expected value; is a
    # non-adaptive being holding a wrong non-zero budget ever reported fine
    # there? No: the no-op is reached only once before == desired, so a wrong
    # budget (live 500, owed goal 2048) is written, not reported.
    j7 = _Client(_Cfg(NEW, 500))
    with mock.patch.object(model_swap, "prepare_settlement",
                           lambda *a, **k: 2048):
        res_j7 = _silent(model_swap.two_step_model_swap, j7, "agent-j7", NEW,
                         being="j-being")
    check("J6 non-adaptive holding a wrong non-zero budget (live 500, owed "
          "2,048): repaired with one write to 2,048, never reported fine "
          "without it",
          j7.state.n_updates == 1 and j7.state.cfg.max_reasoning_tokens == 2048
          and res_j7["mrt_preserved"] is True
          and res_j7["expected_mrt"] == 2048,
          f"updates={j7.state.n_updates} res={res_j7}")
    j8 = _Client(_Cfg(NEW, 500))
    res_j8 = _silent(model_swap.two_step_model_swap, j8, "agent-j8", NEW)
    check("J6 … and with no owed goal, a live 500 is its own desired value: "
          "no write, reported fine",
          j8.state.n_updates == 0 and res_j8["mrt_preserved"] is True
          and res_j8["expected_mrt"] == 500, f"res={res_j8}")

    # ---- Q. a naked swap that did NOT take (integration review I1) ----------
    # Letta acknowledges update(model=...) but the being is still on its old
    # model. Step 2 used to go on regardless and write the TARGET's corrected
    # output cap (and its reasoning decision) onto that other model — one of
    # the damaged fields in the review's reproduction (GPT-4o at an 8,192
    # cap). Now the swap stops at its own read-back: no second write, and the
    # result says where the being is.
    cq = _Client(_Cfg(OLD, 2048, max_tokens=16384))
    cq.state.ignore_model = True
    with _overlay:                       # the overlay names NEW's cap: 128000
        resq = _silent(model_swap.two_step_model_swap, cq, "agent-q", NEW)
    check("Q1 a swap that did not take writes NOTHING more: one update (the "
          "naked attempt), the old model's cap and budget untouched",
          cq.state.n_updates == 1 and cq.state.updates[0]["model"] == NEW
          and cq.state.cfg.handle == OLD and cq.state.cfg.max_tokens == 16384
          and cq.state.cfg.max_reasoning_tokens == 2048,
          f"updates={cq.state.updates} cfg=({cq.state.cfg.handle}, "
          f"{cq.state.cfg.max_tokens}, {cq.state.cfg.max_reasoning_tokens})")
    check("Q2 … and reports it: after is the model the being is ON, "
          "mrt_preserved False (nothing was verified on the target)",
          resq == {"before": OLD, "after": OLD, "mrt_preserved": False,
                   "parallel_tool_calls_preserved": False},
          f"res={resq}")

    # ---- G. run_session copy mirrors the max_tokens rider ----
    c8 = _Client(_Cfg(NEW, 2048, max_tokens=16384))
    n0 = c8.state.n_updates
    with _overlay:
        _silent(run_session.two_step_model_swap, c8, "agent-i", NEW, False)
    check("G run_session copy corrects a stale max_tokens on-target",
          c8.state.n_updates == n0 + 1
          and c8.state.cfg.max_tokens == 128000
          and c8.state.cfg.max_reasoning_tokens == 2048,
          f"updates={c8.state.n_updates} max_tokens={c8.state.cfg.max_tokens} "
          f"mrt={c8.state.cfg.max_reasoning_tokens}")

    # ---- E. run_session marker: failure writes it, clean swap clears it ----
    marker_fn = getattr(run_session, "_swap_with_failure_marker", None)
    with tempfile.TemporaryDirectory() as td:
        scp = Path(td) / "session_control.json"
        run_session.atomic_write_json(scp, {"session_id": "s1"})
        if marker_fn is None:
            check("E a mid-swap failure raises AND persists model_swap_failed",
                  False, "no _swap_with_failure_marker")
            check("E a subsequent clean swap clears the marker", False,
                  "no _swap_with_failure_marker")
        else:
            cf = _Client(_Cfg(OLD, 1024), fail_on=2)
            failed = False
            try:
                _silent(marker_fn, cf, "agent-m", NEW, False, scp)
            except Exception:
                failed = True
            after = json.loads(scp.read_text())
            check("E a mid-swap failure raises AND persists model_swap_failed",
                  failed and isinstance(after.get("model_swap_failed"), dict)
                  and after.get("session_id") == "s1",
                  f"failed={failed} marker={after.get('model_swap_failed')}")
            cf.state.fail_on = None  # the retry converges cleanly
            _silent(marker_fn, cf, "agent-m", NEW, False, scp)
            after2 = json.loads(scp.read_text())
            check("E a subsequent clean swap clears the marker",
                  after2.get("model_swap_failed") is None,
                  f"marker={after2.get('model_swap_failed')}")

    # ---- R. the Session's own two-step copy: a swap that did not take --------
    # (integration review I1.) The Session keeps a private copy of the swap
    # but shares the post-swap step, and that step now refuses a being that is
    # not on the requested model — so the Session's durable failure marker
    # stays set (stage "settings") instead of being cleared as "converged".
    with tempfile.TemporaryDirectory() as td:
        scp = Path(td) / "session_control.json"
        run_session.atomic_write_json(scp, {"session_id": "s1"})
        roster = Path(td) / "model_options.json"
        roster.write_text(json.dumps({
            "api_models": [], "local_models": [{"value": NEW}]}),
            encoding="utf-8")
        cr = _Client(_Cfg(OLD, 1024))
        cr.state.ignore_model = True
        if marker_fn is None:
            check("R a Session swap that did not take keeps its failure marker",
                  False, "no _swap_with_failure_marker")
        else:
            with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", roster):
                _silent(marker_fn, cr, "agent-r", NEW, False, scp)
            after_r = json.loads(scp.read_text())
            mark_r = after_r.get("model_swap_failed")
            check("R a Session swap that did not take is NOT 'converged': the "
                  "failure marker is set (stage 'settings', the target named), "
                  "the being still on its old model",
                  isinstance(mark_r, dict) and mark_r.get("target") == NEW
                  and mark_r.get("stage") == "settings"
                  and cr.state.cfg.handle == OLD,
                  f"marker={mark_r} handle={cr.state.cfg.handle}")

    # ---- H. allowed_model_values (the shared curated-handle reader) --------
    # Semantics mirror manage_router._load_model_allowlist: union of BOTH
    # arrays' .value strings; missing/malformed/empty -> empty set (caller
    # decides policy). is_api_model stays api_models-only.
    with tempfile.TemporaryDirectory() as td:
        opts = Path(td) / "model_options.json"
        opts.write_text(json.dumps({
            "api_models": [
                {"label": "Sonnet", "value": "anthropic/claude-sonnet-4-6"},
                {"label": "junk-no-value"},
                {"label": "junk-nonstr", "value": 7},
            ],
            "local_models": [
                {"label": "Mistral", "value": "ollama/mistral-small:24b"},
            ],
        }), encoding="utf-8")
        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts):
            vals = model_swap.allowed_model_values()
            check("H1 allowed_model_values is the api+local union, junk skipped",
                  vals == {"anthropic/claude-sonnet-4-6",
                           "ollama/mistral-small:24b"},
                  f"vals={sorted(vals)}")
            check("H2 is_api_model consistency: local handle allowed, not API",
                  model_swap.is_api_model("anthropic/claude-sonnet-4-6")
                  and not model_swap.is_api_model("ollama/mistral-small:24b")
                  and "ollama/mistral-small:24b" in vals)
        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH",
                               Path(td) / "absent.json"):
            check("H3 missing file -> empty set (never raises)",
                  model_swap.allowed_model_values() == set())
        bad = Path(td) / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", bad):
            check("H4 malformed file -> empty set (never raises)",
                  model_swap.allowed_model_values() == set())

    # ---- O4-05. smaller_window_warning — more in mind than the target holds ----
    sw = model_swap.smaller_window_warning
    w = sw("alpha-test-01", 110_000, 170_000)
    check("W1 170,000 held, 110,000 window -> a plain warning naming the being and "
          "both numbers, and what to do",
          isinstance(w, str) and "alpha-test-01" in w and "170,000" in w
          and "110,000" in w and "about" in w and "estimate" not in w
          and "Compact first" in w and "\n" not in w, f"{w!r}")
    w = sw("alpha-test-01", 110_000, 170_000, rough=True)
    check("W2 a rough number is said as one",
          isinstance(w, str) and "roughly 170,000" in w and "estimate" in w, f"{w!r}")
    check("W3 it fits (under, or exactly the window) -> None",
          sw("a", 110_000, 109_999) is None and sw("a", 110_000, 110_000) is None)
    check("W4 an unknown number -> None, never a guess, never a raise",
          all(sw("a", win, held) is None for win, held in (
              (None, 170_000), (110_000, None), (0, 5), (110_000, 0),
              ("110000", 170_000), (110_000, "170000"), (True, 5), (-1, 5))))
    check("W5 no name -> still a sentence",
          (sw(None, 10, 20) or "").startswith("This being is holding"))

    # ---- O4-05 (Lounge half). switch_window_warning — the same warning for a
    # surface with no plan step: reads the being, plans the window, compares.
    from types import SimpleNamespace as _WNS

    class _WClient:
        def __init__(self, handle, window, mids=(), broken=False):
            self.reads = 0
            self.writes = 0
            outer = self

            def _retrieve(agent_id=None):
                outer.reads += 1
                if broken:
                    raise ConnectionError("letta down")
                return _WNS(llm_config=_WNS(handle=handle, model=handle,
                                            context_window=window,
                                            max_tokens=2048),
                            message_ids=list(mids))

            def _update(**kw):
                outer.writes += 1

            self.agents = _WNS(retrieve=_retrieve, update=_update)
            self.models = _WNS(list=lambda: [
                _WNS(handle="ollama/tiny-ctx:latest", model="ollama/tiny-ctx:latest",
                     max_context_window=8_192, context_window=8_192,
                     max_tokens=2_048)])

    sww = model_swap.switch_window_warning
    TINY, BIG = "ollama/tiny-ctx:latest", "ollama/big-ctx:latest"
    wc = _WClient(BIG, 32_768)
    w = sww(wc, "agent-x", "alpha-test-01", TINY, {}, measured_tokens=20_000)
    check("W6 a switch onto a smaller window with a measured 20,000 held -> the "
          "shared warning, both numbers, no write",
          isinstance(w, str) and "alpha-test-01" in w and "about 20,000" in w
          and "8,192" in w and wc.writes == 0, f"{w!r}")
    check("W7 it fits -> None",
          sww(_WClient(BIG, 32_768), "agent-x", "a", TINY, {},
              measured_tokens=8_000) is None)
    w = sww(_WClient(BIG, 32_768, mids=["m"] * 100), "agent-x", "a", TINY, {},
            measured_tokens=None, per_message_est=160)
    check("W8 no measured size: a rough estimate from the message count, said "
          "as an estimate", isinstance(w, str) and "roughly 16,000" in w
          and "estimate" in w, f"{w!r}")
    check("W9 no measured size and no estimate asked for -> None",
          sww(_WClient(BIG, 32_768, mids=["m"] * 100), "agent-x", "a", TINY, {},
              measured_tokens=None) is None)
    check("W10 already on that model -> None (a repair never warns)",
          sww(_WClient(TINY, 8_192), "agent-x", "a", TINY, {},
              measured_tokens=20_000) is None)
    check("W11 the being cannot be read -> None, never a raise",
          sww(_WClient(BIG, 32_768, broken=True), "agent-x", "a", TINY, {},
              measured_tokens=20_000) is None
          and sww(None, "agent-x", "a", TINY, None, measured_tokens=20_000) is None)

    # ---- I. planned_window — the plan-time twin of the swap's window step ----
    # (2026-10-08, M1/T3/T10.) The Threshold's emit budget and move-in plan
    # read it; it must give exactly what the apply will write after the swap.
    from types import SimpleNamespace as _NS

    class _Reg:
        def __init__(self, rows, broken=False):
            self.broken = broken
            self.models = _NS(list=self._list)
            self.rows = rows

        def _list(self):
            if self.broken:
                raise ConnectionError("registry down")
            # (max, max_tokens[, default]) — the default is the window Letta
            # gives a being swapped onto the handle (the row's context_window).
            return [_NS(handle=h, model=h, max_context_window=r[0],
                        context_window=(r[2] if len(r) > 2 else r[0]),
                        max_tokens=r[1])
                    for h, r in self.rows.items()]

    GPT4O, SMALL = "openai/gpt-4o-2024-11-20", "openai/small-window-model"
    LCPP, OLL = "openai-proxy/qwen3.5-27b", "ollama/tiny-ctx:latest"
    reg = _Reg({GPT4O: (128_000, 16_384), SMALL: (20_000, 16_384),
                LCPP: (262_144, 8_192), OLL: (8_192, 2_048),
                "openai/gpt-5.5": (272_000, 16_384)})
    with tempfile.TemporaryDirectory() as td:
        opts = Path(td) / "model_options.json"
        opts.write_text(json.dumps({
            "api_models": [{"value": GPT4O}, {"value": SMALL},
                           {"value": "openai/gpt-5.5"}],
            "local_models": [{"value": LCPP}, {"value": OLL},
                             {"value": "ollama/mistral-small:24b"}],
        }), encoding="utf-8")
        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts):
            pw = model_swap.planned_window
            g = pw(reg, GPT4O)
            check("I1 api: GPT-4o -> clamp 96,000 with its registry max + "
                  "reply allowance",
                  g == {"kind": "api", "window": 96_000,
                        "model_max": 128_000, "max_tokens": 16_384}, f"{g}")
            s = pw(reg, SMALL)
            check("I2 api: the apply's reply-allowance floor binds in the "
                  "plan too (T10) -> 18,000, not 15,000",
                  s["window"] == 18_000
                  and s["window"] == model_swap.clamp_window(
                      reg, SMALL, current_max_tokens=16_384), f"{s}")
            o = pw(reg, "openai/gpt-5.5")
            check("I3 the overlay's corrected max output is the reply "
                  "allowance (what the swap leaves), not the registry's",
                  o["max_tokens"] == 128_000, f"{o}")
            ll = pw(reg, LCPP)
            check("I4 llamacpp: served 262,144 - 12,288 -> 249,000",
                  ll["kind"] == "llamacpp" and ll["window"] == 249_000, f"{ll}")
            lo = pw(reg, "ollama/mistral-small:24b")
            sm = pw(reg, OLL)
            check("I5 local: the 32,768 default (unknown row), never above "
                  "the handle's registry max (8,192)",
                  lo["kind"] == "local" and lo["window"] == 32_768
                  and sm["window"] == 8_192, f"lo={lo} sm={sm}")
            dead = [pw(None, GPT4O), pw(_Reg({}, broken=True), GPT4O),
                    pw(_Reg({}, broken=True), LCPP)]
            check("I6 no client / unreadable registry -> window None "
                  "(honest unknown), never raises",
                  all(d["window"] is None for d in dead)
                  and dead[0]["kind"] == "api" and dead[2]["kind"] == "llamacpp",
                  f"{dead}")

            # Fix round 1 (Codex finding 2): the plan must predict a LOCAL
            # arrival exactly as move-in applies it — from the model and
            # window the arrival starts on (the donor's): a same-handle swap is
            # a no-op that keeps the current window, Ollama windows are
            # reduce-only, and another Ollama handle starts at Letta's default
            # for it (the registry row's context_window), not its arch max.
            MIS, OLL2 = "ollama/mistral-small:24b", "ollama/qwen3:32b"
            reg2 = _Reg({MIS: (128_000, 8_192), OLL2: (128_000, 8_192, 40_960),
                         LCPP: (262_144, 8_192)})
            with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts):
                def got(*a, **k):
                    try:
                        return pw(*a, **k)["window"]
                    except TypeError as e:
                        return f"TypeError: {e}"
                same_up = got(reg2, MIS, 65_536, current_handle=MIS,
                              current_window=32_768)
                same_down = got(reg2, MIS, 24_000, current_handle=MIS,
                                current_window=32_768)
                other = got(reg2, OLL2, None, current_handle=MIS,
                            current_window=32_768)
                other_up = got(reg2, OLL2, 65_536, current_handle=MIS,
                               current_window=32_768)
                lc_same = got(_Reg({}, broken=True), LCPP, None,
                              current_handle=LCPP, current_window=131_072)
            check("I7 same Ollama handle, saved 65,536 over the donor's 32,768 "
                  "-> 32,768 (the swap is a no-op; Ollama is reduce-only)",
                  same_up == 32_768, f"got={same_up}")
            check("I8 same Ollama handle, saved 24,000 -> 24,000 (lowered)",
                  same_down == 24_000, f"got={same_down}")
            check("I9 another Ollama handle starts at ITS default (40,960), "
                  "then the reduce-only rule: none -> 32,768, saved 65,536 -> "
                  "40,960 (never the 128,000 arch max)",
                  other == 32_768 and other_up == 40_960,
                  f"other={other} other_up={other_up}")
            check("I10 llama.cpp, same handle, registry unreadable -> from the "
                  "current window (131,072 -> 118,000), as the apply falls back",
                  lc_same == 118_000, f"got={lc_same}")

            # Fix round 2 (Codex confirming pass #1): the API reply allowance
            # is the one the swap LEAVES — the overlay's correction when it
            # names the handle; else the donor's own on the same handle (the
            # swap is a no-op); else the registry's — and that one value
            # feeds both the clamp's floor and the overrun warning.
            with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts):
                def got2(*a, **k):
                    try:
                        r_ = pw(*a, **k)
                        return (r_["window"], r_["max_tokens"])
                    except TypeError as e:
                        return f"TypeError: {e}"
                same_api = got2(reg, GPT4O, 8_192, current_handle=GPT4O,
                                current_window=96_000,
                                current_max_tokens=4_096)
                other_api = got2(reg, GPT4O, 8_192,
                                 current_handle="ollama/mistral-small:24b",
                                 current_window=32_768,
                                 current_max_tokens=4_096)
                overlay_same = got2(reg, "openai/gpt-5.5", None,
                                    current_handle="openai/gpt-5.5",
                                    current_window=200_000,
                                    current_max_tokens=16_384)
            check("I11 same API handle keeps the donor's 4,096 allowance: "
                  "saved 8,192 -> 8,000 (floor 6,144), not 18,000",
                  same_api == (8_000, 4_096), f"got={same_api}")
            check("I12 another handle takes the registry's 16,384: floor "
                  "18,432 -> 18,000",
                  other_api == (18_000, 16_384), f"got={other_api}")
            check("I13 an overlay correction wins even on the same handle "
                  "(gpt-5.5 -> 128,000)",
                  isinstance(overlay_same, tuple)
                  and overlay_same[1] == 128_000, f"got={overlay_same}")

    # ---- J. manifest_window_override — per-handle overrides (M2/M3) ---------
    # (2026-10-08.) The manifest's context_window key: the LEGACY int applies
    # to every handle, byte-for-byte as the readers always passed it; the new
    # mapping {"<handle>": int} applies per model, so a window chosen for
    # GPT-4o never caps the same being's llama.cpp body.
    mwo = getattr(model_swap, "manifest_window_override", None)
    if mwo is None:
        check("J0 model_swap.manifest_window_override exists", False,
              "missing — the per-handle resolver is not built")
    else:
        legacy_str = "96000"
        check("J1 absent key / empty / non-mapping manifest -> None",
              mwo({}, GPT4O) is None and mwo(None, GPT4O) is None
              and mwo(["context_window"], GPT4O) is None
              and mwo({"context_window": None}, GPT4O) is None)
        check("J2 legacy int: the SAME value for every handle (byte-for-byte)",
              mwo({"context_window": 110_000}, GPT4O) == 110_000
              and mwo({"context_window": 110_000}, LCPP) == 110_000
              and mwo({"context_window": legacy_str}, LCPP) is legacy_str)
        cmap = {"context_window": {GPT4O: 110_000, LCPP: 200_000}}
        check("J3 mapping: the entry for exactly this handle; another -> None",
              mwo(cmap, GPT4O) == 110_000 and mwo(cmap, LCPP) == 200_000
              and mwo(cmap, OLL) is None)
        junk = {"context_window": {GPT4O: True, LCPP: 0, OLL: -5,
                                   SMALL: "110000", "x/y": 1.5}}
        check("J4 junk mapping entries (bool, 0, negative, text, float) -> "
              "None (derive), never raises",
              all(mwo(junk, h) is None
                  for h in (GPT4O, LCPP, OLL, SMALL, "x/y")))
        check("J5 a mapping with no usable handle -> None",
              mwo(cmap, None) is None and mwo(cmap, 7) is None)
        # Fix round 1 (Codex finding 5): the documented "*" fallback — the
        # legacy every-model value kept beside per-model entries. Resolution:
        # exact handle -> "*" -> None.
        fb = {"context_window": {"*": 62_000, GPT4O: 110_000, LCPP: 0}}
        check("J6 '*' fallback: the exact entry wins; any other model (and a "
              "junk exact entry) gets the '*' value",
              mwo(fb, GPT4O) == 110_000 and mwo(fb, OLL) == 62_000
              and mwo(fb, LCPP) == 62_000 and mwo(fb, None) == 62_000)
        check("J7 a junk '*' value is ignored -> None (derive)",
              mwo({"context_window": {"*": "62000", GPT4O: 110_000}}, OLL)
              is None
              and mwo({"context_window": {"*": True}}, OLL) is None)

    # ---- K. window_overrun_warning — window + reply past the model max ------
    wow = getattr(model_swap, "window_overrun_warning", None)
    with tempfile.TemporaryDirectory() as td:
        opts = Path(td) / "model_options.json"
        opts.write_text(json.dumps({
            "api_models": [{"value": GPT4O}],
            "local_models": [{"value": LCPP}]}), encoding="utf-8")
        with mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts):
            if wow is None:
                check("K0 model_swap.window_overrun_warning exists", False,
                      "missing — no plan-time overrun warning")
            else:
                w = wow(GPT4O, 118_000, 16_384, 128_000) or ""
                check("K1 GPT-4o at 118,000: a warning naming every number "
                      "and the 111,616 that keeps the full reply",
                      all(s in w for s in ("118,000", "16,384", "134,384",
                                           "128,000", "111,616")), w)
                check("K2 GPT-4o at 110,000 fits (126,384) -> no warning",
                      wow(GPT4O, 110_000, 16_384, 128_000) is None)
                check("K3 not an API handle -> no warning (llama.cpp keeps "
                      "its own headroom)",
                      wow(LCPP, 260_000, 16_384, 262_144) is None)
                check("K4 an unknown number -> no warning, never raises",
                      wow(GPT4O, None, 16_384, 128_000) is None
                      and wow(GPT4O, 118_000, None, 128_000) is None
                      and wow(GPT4O, 118_000, 16_384, None) is None
                      and wow(GPT4O, True, 16_384, 128_000) is None)

    # ---- P. the ONE post-swap step (P2-O2) ----------------------------------
    with tempfile.TemporaryDirectory() as td:
        _post_swap_cases(Path(td))

    # ---- S/T. verified reasoning is a precondition of settlement (I7) -------
    with tempfile.TemporaryDirectory() as td:
        _reasoning_cases(Path(td))

    with tempfile.TemporaryDirectory() as td:
        _fix_round_cases(Path(td))

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
