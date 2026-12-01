#!/usr/bin/env python3
"""Probe — llm_config.parallel_tool_calls stays True for beings (2026-10-25).

Letta 0.16.8 creates, imports and re-swaps agents with
llm_config.parallel_tool_calls False (model_settings says True, but the agent
loop reads llm_config). With it False, a model that asks for several tool
calls in one step keeps only the first, and Gemini 3.1 Pro's next step came
back with no words — his first Hearth turn (HEARTH_STATE §21). A WBC model
apply reset it again: step 1 of the two-step swap (the naked model= update)
puts it back to False, and step 2 re-applied the fresh llm_config without it.

Hermetic units (no live Letta, no network, no real /mnt/vault writes). The
fakes model exactly those facts: a naked model swap resets
parallel_tool_calls to False (and zeroes MRT); a full-dict llm_config update
honours the dict.

  S0  control: the fake reproduces the bug — with the carry switched off, a
      swap from True lands False.
  S1  model_swap: a full swap from True keeps True, and says so.
  S2  model_swap: a full swap from False keeps False (the old value is
      carried, never invented).
  S3  model_swap: a write that does not stick reads back as
      parallel_tool_calls_preserved False.
  S4  model_swap: an adaptive-only target keeps True too.
  S5  model_swap: a same-handle repair (MRT left at 0) keeps True.
  S6  model_swap: a naked swap that did not take reports False, no 2nd write.
  R1  run_session's own swap copy: a full swap from True keeps True, and the
      flag reaches the shared post-swap step.
  E1  ensure_parallel_tool_calls: False -> True in one write, read back.
  E2  ensure_parallel_tool_calls: already True -> no write.
  E3  ensure_parallel_tool_calls: a write that does not stick -> False.
  B1  provision_being: a new home is born True (local body).
  B2  provision_being: an API home is born True, set before the window write,
      and the window write keeps it.
  B3  provision_being: a failed set warns and never fails provisioning.
  M1  move-in, no target model: the arrival is True; recorded on the result.
  M2  move-in with a target model: set before the swap, and the swap keeps it.
  M3  move-in: a failed set KEEPS the arrival (verdict unchanged) and records
      why.

Run:  .venv/bin/python probes/probe_parallel_tool_calls_units.py
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "transporter"))
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO))

import model_swap  # noqa: E402
import run_session  # noqa: E402
import provisioner  # noqa: E402
import probe_lifecycle  # noqa: E402
import being_config  # noqa: E402
import probe_blocks_in_view_units as biv  # noqa: E402 — provisioner fake
import probe_transporter_target_model_units as tm  # noqa: E402 — station fixtures
import transporter_router  # noqa: E402
import station as station_mod  # noqa: E402
import tool_manager  # noqa: E402

_results: list[tuple[str, bool, str]] = []

PRO = "google_ai/gemini-3.1-pro-preview"
FLASH = "google_ai/gemini-3-flash-preview"
ADAPTIVE = "openrouter/anthropic/claude-sonnet-5.5"
LOCAL = "ollama/m-local"


def _record(case: str, ok: bool, detail: str = "") -> None:
    _results.append((case, bool(ok), detail))
    line = f"  [{'PASS' if ok else 'FAIL'}] {case}"
    if detail and not ok:
        line += f" — {detail}"
    print(line)


def _silent(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        return fn(*a, **k)


# ── S/R/E — the swap and the helper ─────────────────────────────────────────
class _Cfg:
    enable_reasoner = True      # read (only logged) by the Session's swap copy

    def __init__(self, handle, mrt=1024, ptc=True, max_tokens=None):
        self.handle = handle
        self.model = handle
        self.max_reasoning_tokens = mrt
        self.parallel_tool_calls = ptc
        self.max_tokens = max_tokens

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "max_reasoning_tokens": self.max_reasoning_tokens,
                "parallel_tool_calls": self.parallel_tool_calls,
                "max_tokens": self.max_tokens}


class _Client:
    """Letta 0.16.8's swap semantics for these two fields: a naked model=
    update sets the handle, zeroes MRT and resets parallel_tool_calls to
    False; a full-dict llm_config update honours the dict (unless told to
    drop parallel_tool_calls, a write that does not stick)."""

    def __init__(self, cfg, *, ignore_model=False, drop_ptc=False):
        self.cfg = cfg
        self.updates: list[dict] = []
        self.ignore_model = ignore_model
        self.drop_ptc = drop_ptc
        outer = self

        class _Ag:
            def retrieve(self, agent_id=None):
                return SimpleNamespace(llm_config=outer.cfg)

            def update(self, agent_id=None, model=None, llm_config=None):
                outer.updates.append({"model": model,
                                      "llm_config": dict(llm_config or {}) or None})
                if model is not None and not outer.ignore_model:
                    outer.cfg = _Cfg(model, 0, False, outer.cfg.max_tokens)
                if llm_config is not None:
                    d = llm_config
                    ptc = (outer.cfg.parallel_tool_calls if outer.drop_ptc
                           else d.get("parallel_tool_calls",
                                      outer.cfg.parallel_tool_calls))
                    outer.cfg = _Cfg(d.get("handle") or d.get("model"),
                                     d.get("max_reasoning_tokens"), ptc,
                                     d.get("max_tokens"))

        self.agents = _Ag()


def run_swap_block() -> None:
    # S0 — control: without the carry the fake reproduces the reset.
    c = _Client(_Cfg(PRO, ptc=True))
    with mock.patch.object(model_swap, "carry_parallel_tool_calls",
                           lambda before_ptc, new: None):
        model_swap.two_step_model_swap(c, "a", FLASH)
    _record("S0 control: with the carry off, a swap from True lands False "
            "(the fake reproduces 0.16.8)",
            c.cfg.handle == FLASH and c.cfg.parallel_tool_calls is False,
            f"cfg={c.cfg.model_dump()}")

    # S1 — True survives a full swap.
    c = _Client(_Cfg(PRO, ptc=True))
    r = model_swap.two_step_model_swap(c, "a", FLASH)
    _record("S1 a full swap from True keeps True and reports it preserved",
            c.cfg.handle == FLASH and c.cfg.parallel_tool_calls is True
            and r.get("parallel_tool_calls_preserved") is True
            and len(c.updates) == 2
            and c.updates[1]["llm_config"].get("parallel_tool_calls") is True,
            f"r={r} cfg={c.cfg.model_dump()}")

    # S2 — False is carried as False (the value is the being's, not invented).
    c = _Client(_Cfg(PRO, ptc=False))
    r = model_swap.two_step_model_swap(c, "a", FLASH)
    _record("S2 a full swap from False keeps False (carried, never invented)",
            c.cfg.parallel_tool_calls is False
            and r.get("parallel_tool_calls_preserved") is True,
            f"r={r} cfg={c.cfg.model_dump()}")

    # S3 — the read-back catches a write that did not stick.
    c = _Client(_Cfg(PRO, ptc=True), drop_ptc=True)
    r = model_swap.two_step_model_swap(c, "a", FLASH)
    _record("S3 a parallel_tool_calls write that does not stick reads back "
            "as not preserved",
            c.cfg.parallel_tool_calls is False
            and r.get("parallel_tool_calls_preserved") is False
            and r.get("after") == FLASH,
            f"r={r}")

    # S4 — the adaptive-only branch carries it too.
    c = _Client(_Cfg(PRO, ptc=True))
    r = model_swap.two_step_model_swap(c, "a", ADAPTIVE)
    _record("S4 an adaptive-only target keeps True (MRT 0, as before)",
            c.cfg.parallel_tool_calls is True and c.cfg.max_reasoning_tokens == 0
            and r.get("parallel_tool_calls_preserved") is True,
            f"r={r} cfg={c.cfg.model_dump()}")

    # S5 — a same-handle repair (BUG-21) writes the fresh dump: True stays.
    c = _Client(_Cfg(PRO, mrt=0, ptc=True))
    r = model_swap.two_step_model_swap(c, "a", PRO)
    _record("S5 a same-handle repair keeps True",
            len(c.updates) == 1 and c.cfg.max_reasoning_tokens
            and c.cfg.parallel_tool_calls is True
            and r.get("parallel_tool_calls_preserved") is True,
            f"r={r} updates={c.updates}")

    # S6 — a naked swap that did not take: no second write, not preserved.
    c = _Client(_Cfg(PRO, ptc=True), ignore_model=True)
    r = model_swap.two_step_model_swap(c, "a", FLASH)
    _record("S6 a naked swap that did not take: no second write, reported "
            "not preserved",
            len(c.updates) == 1 and r.get("after") == PRO
            and r.get("parallel_tool_calls_preserved") is False,
            f"r={r} updates={c.updates}")

    # R1 — the Session's own copy.
    seen: dict = {}

    def fake_post(client, agent_id, target, being, manifest=None, swap=None):
        seen["swap"] = swap
        return True

    c = _Client(_Cfg(PRO, ptc=True))
    with mock.patch.object(run_session, "_post_swap_settings", fake_post):
        _silent(run_session.two_step_model_swap, c, "a", FLASH, False)
    _record("R1 run_session's swap copy keeps True and hands the flag to the "
            "post-swap step",
            c.cfg.handle == FLASH and c.cfg.parallel_tool_calls is True
            and (seen.get("swap") or {}).get("parallel_tool_calls_preserved") is True,
            f"cfg={c.cfg.model_dump()} swap={seen.get('swap')}")

    # E1-E3 — the new-home helper.
    c = _Client(_Cfg(PRO, ptc=False))
    ok = model_swap.ensure_parallel_tool_calls(c, "a")
    _record("E1 ensure_parallel_tool_calls: False -> True in one full-dict "
            "write, other fields unchanged",
            ok is True and c.cfg.parallel_tool_calls is True
            and len(c.updates) == 1 and c.updates[0]["model"] is None
            and c.cfg.handle == PRO and c.cfg.max_reasoning_tokens == 1024,
            f"ok={ok} updates={c.updates}")
    c = _Client(_Cfg(PRO, ptc=True))
    ok = model_swap.ensure_parallel_tool_calls(c, "a")
    _record("E2 ensure_parallel_tool_calls: already True -> no write",
            ok is True and not c.updates, f"updates={c.updates}")
    c = _Client(_Cfg(PRO, ptc=False), drop_ptc=True)
    ok = model_swap.ensure_parallel_tool_calls(c, "a")
    _record("E3 ensure_parallel_tool_calls: a write that does not stick -> False",
            ok is False, f"ok={ok}")


# ── B — the provisioner ─────────────────────────────────────────────────────
class _PtcLlm(biv._Llm):
    def __init__(self, handle: str):
        super().__init__(handle)
        self.parallel_tool_calls = False    # 0.16.8's create default

    def model_dump(self) -> dict:
        d = super().model_dump()
        d["parallel_tool_calls"] = self.parallel_tool_calls
        return d


class PtcLetta(biv.FakeLetta):
    """biv.FakeLetta with parallel_tool_calls on its llm_config: born False,
    a full-dict update honours it. `fail_ptc` raises on the write that
    carries it as True onto a False config (the set itself)."""

    def __init__(self, *, fail_ptc: bool = False, **kw):
        super().__init__(**kw)
        self.fail_ptc = fail_ptc

    def _create(self, name=None, model=None, **kw):
        out = super()._create(name=name, model=model, **kw)
        self.state[out.id]["llm"] = _PtcLlm(model)
        return out

    def _update(self, agent_id=None, llm_config=None, name=None, **kw):
        s = self.state[agent_id]
        if llm_config and "parallel_tool_calls" in llm_config:
            if (self.fail_ptc and llm_config["parallel_tool_calls"]
                    and not s["llm"].parallel_tool_calls):
                raise RuntimeError("ptc write boom")
            if llm_config["parallel_tool_calls"] != s["llm"].parallel_tool_calls:
                self.calls.append(f"ptc:{llm_config['parallel_tool_calls']}")
            s["llm"].parallel_tool_calls = llm_config["parallel_tool_calls"]
        if llm_config and "context_window" in llm_config:
            self.calls.append("window")
        super()._update(agent_id=agent_id, llm_config=llm_config, name=name, **kw)

    def llm_of(self, name: str):
        return next(s["llm"] for s in self.state.values() if s["name"] == name)


def run_provision_block(tmp: Path) -> None:
    beings = tmp / "beings"
    probes = tmp / "probes"
    beings.mkdir()
    probes.mkdir()
    api = "papi/ptc-api-model"
    opts = tmp / "model_options.json"
    opts.write_text(json.dumps({
        "api_models": [{"label": "api", "value": api}],
        "local_models": [{"label": "local", "value": LOCAL}]}), encoding="utf-8")

    patches = [
        mock.patch.object(provisioner, "BEINGS_ROOT", beings),
        mock.patch.object(provisioner, "PROBES_DIR", probes),
        mock.patch.object(probe_lifecycle, "BEINGS_ROOT", beings),
        mock.patch.object(probe_lifecycle, "PROBES_DIR", probes),
        mock.patch.object(probe_lifecycle, "LOG_FILE", probes / "_lifecycle.log"),
        mock.patch.object(being_config, "BEINGS_ROOT", beings),
        mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", opts),
        mock.patch.object(model_swap, "clamp_window", lambda *a, **k: 200000),
        mock.patch.object(provisioner, "_attach_custom_group",
                          lambda *a, **k: None),
    ]
    for p in patches:
        p.start()
    try:
        c = PtcLetta()
        r = provisioner.provision_being(c, {"name": "ptc-home-b1", "model": LOCAL})
        _record("B1 provision_being: a new home is born with "
                "parallel_tool_calls True",
                r.status == "ok" and c.llm_of("ptc-home-b1").parallel_tool_calls is True,
                f"status={r.status} error={r.error} warnings={r.warnings}")

        c = PtcLetta()
        r = provisioner.provision_being(c, {"name": "ptc-home-b2", "model": api})
        calls = c.calls
        _record("B2 provision_being (API): set before the window write, and "
                "the window write keeps it",
                r.status == "ok" and c.llm_of("ptc-home-b2").parallel_tool_calls is True
                and "ptc:True" in calls and "window" in calls
                and calls.index("ptc:True") < calls.index("window")
                and c.llm_of("ptc-home-b2").context_window == 200000,
                f"status={r.status} calls={calls} warnings={r.warnings}")

        c = PtcLetta(fail_ptc=True)
        r = provisioner.provision_being(c, {"name": "ptc-home-b3", "model": LOCAL})
        _record("B3 provision_being: a failed set warns and never fails "
                "provisioning",
                r.status == "ok" and not r.rollback_performed
                and any(w == "parallel-tool-calls: set failed (RuntimeError)"
                        for w in r.warnings),
                f"status={r.status} warnings={r.warnings}")
    finally:
        for p in reversed(patches):
            p.stop()


# ── M — move-in ─────────────────────────────────────────────────────────────
class _MoveLlm(tm._Llm):
    def __init__(self, src):
        super().__init__(src.handle, src.context_window, src.max_tokens)
        self.parallel_tool_calls = False    # import_file brings the donor's

    def model_dump(self):
        d = super().model_dump()
        d["parallel_tool_calls"] = self.parallel_tool_calls
        return d


class PtcArrival(tm.MoveInMock):
    """MoveInMock with 0.16.8's swap facts for this field: a naked model=
    update sets the handle, zeroes MRT and resets parallel_tool_calls to
    False; a full-dict update honours it. `order` logs the ptc set and the
    naked swap. retrieve hands back the SAME llm object every time, so a swap
    that read the old value only after step 1 would carry False (M2)."""

    def __init__(self, af_path: Path, order: list[str], *, fail_ptc=False):
        super().__init__(af_path)
        self.llm = _MoveLlm(self.llm)
        self._order = order
        self.fail_ptc = fail_ptc
        self.agents.update = self._ptc_update
        self.agents.recompile = lambda agent_id=None, **kw: None

    def _ptc_update(self, agent_id=None, name=None, model=None,
                    llm_config=None, compaction_settings=None):
        if model is not None:
            self._order.append("swap")
            self.llm.handle = self.llm.model = model
            self.llm.max_reasoning_tokens = 0
            self.llm.parallel_tool_calls = False
        if llm_config is not None and "parallel_tool_calls" in llm_config:
            want = llm_config["parallel_tool_calls"]
            if self.fail_ptc and want and not self.llm.parallel_tool_calls:
                raise RuntimeError("ptc write boom")
            if want and not self.llm.parallel_tool_calls:
                self._order.append("ptc-on")
            self.llm.parallel_tool_calls = want
        self._update(agent_id=agent_id, name=name, llm_config=llm_config,
                     compaction_settings=compaction_settings)


def run_movein_block(tmp: Path) -> None:
    stations_root = tmp / "stations"
    beings_root = tmp / "beings"
    beings_root.mkdir(parents=True, exist_ok=True)
    holder: dict = {}
    tc = tm.make_app(holder)
    P = "/api/transporter"
    order: list[str] = []

    def fake_ensure(client, agent_id, name, ident, *, created_tool_ids=None):
        return {"status": "ok", "name": name,
                "results": [dict(r) for r in tm.GOOD_ROWS]}

    def fake_run_script(argv, *, with_stderr=False, pass_fds=()):
        s = " ".join(str(a) for a in argv)
        if "apply_capabilities" in s:
            return (0, "")
        if "export_af_snapshot" in s:
            order.append("restore-export")
            fresh = tmp / "fresh-export.af"
            fresh.write_text("{}", encoding="utf-8")
            return (0, f"output: {fresh}\n", "")
        if "snapshot_create" in s:
            return (0, "snapshot_id: snap-0001\ndirectory: dir\n"
                       "verification: ok\n", "")
        raise AssertionError(f"unexpected script call: {s}")

    def prep(being: str, *, target: str | None, fail_ptc: bool = False):
        tm.seed_station(stations_root, being)
        if target:
            r = tc.put(f"{P}/stations/{being}/target-model", json={"handle": target})
            assert r.status_code == 200, r.text
        tc.post(f"{P}/stations/{being}/emit/plan", json={})
        r = tc.post(f"{P}/stations/{being}/emit/apply",
                    json={"confirm_phrase": f"EMIT {being}"})
        assert r.status_code == 200, r.text
        tm.plant_rehearsal(stations_root / being)
        mk = PtcArrival(stations_root / being / "out" / f"{being}-warmstart.af",
                        order, fail_ptc=fail_ptc)
        holder["client"] = mk
        return mk

    def apply(being: str) -> dict:
        order.clear()
        return tc.post(f"{P}/stations/{being}/movein/apply",
                       json={"confirm_phrase": f"MOVE IN {being}"}).json()

    patches = [
        mock.patch.object(transporter_router, "STATIONS_ROOT", stations_root),
        mock.patch.object(station_mod, "STATIONS_ROOT", stations_root),
        mock.patch.object(being_config, "BEINGS_ROOT", beings_root),
        mock.patch.object(tool_manager, "ensure_standard", fake_ensure),
        mock.patch.object(provisioner, "_attach_custom_group", lambda *a, **k: None),
        mock.patch.object(transporter_router, "_run_script", fake_run_script),
        mock.patch.object(model_swap, "clamp_window", lambda *a, **k: 200000),
        mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", tm._opts_file(tmp)),
    ]
    for p in patches:
        p.start()
    try:
        mk = prep("ptc-arrival-m1", target=None)
        j = apply("ptc-arrival-m1")
        _record("M1 move-in, no target: the arrival is True, recorded on the "
                "result, verdict pass",
                mk.llm.parallel_tool_calls is True
                and j.get("parallel_tool_calls") == {"on": True, "reason": None}
                and j.get("verdict") == "pass",
                f"ptc={mk.llm.parallel_tool_calls} res={j.get('parallel_tool_calls')} "
                f"verdict={j.get('verdict')} reason={j.get('verdict_reason')}")

        mk = prep("ptc-arrival-m2", target=tm.API_HANDLE)
        j = apply("ptc-arrival-m2")
        _record("M2 move-in with a target model: set before the swap, the swap "
                "keeps it, before the restore point",
                mk.llm.handle == tm.API_HANDLE and mk.llm.parallel_tool_calls is True
                # on at 6a, reset by the naked swap, back on in its step 2
                and order == ["ptc-on", "swap", "ptc-on", "restore-export"]
                and j.get("parallel_tool_calls") == {"on": True, "reason": None}
                and (j.get("model") or {}).get("applied") is True,
                f"order={order} ptc={mk.llm.parallel_tool_calls} "
                f"model={j.get('model')} verdict={j.get('verdict_reason')}")

        mk = prep("ptc-arrival-m3", target=None, fail_ptc=True)
        j = apply("ptc-arrival-m3")
        res = j.get("parallel_tool_calls") or {}
        _record("M3 move-in: a failed set KEEPS the arrival (verdict "
                "unchanged) and records why",
                j.get("verdict") == "pass" and res.get("on") is False
                and res.get("reason") == "set-failed (RuntimeError)"
                and not mk.deleted
                and (beings_root / "ptc-arrival-m3.yaml").is_file(),
                f"verdict={j.get('verdict')} res={res} deleted={mk.deleted}")
    finally:
        for p in reversed(patches):
            p.stop()


def main() -> int:
    print("Probe — llm_config.parallel_tool_calls stays True for beings")
    run_swap_block()
    with tempfile.TemporaryDirectory() as td:
        run_provision_block(Path(td))
    with tempfile.TemporaryDirectory() as td:
        run_movein_block(Path(td))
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
