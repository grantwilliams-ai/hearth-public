#!/usr/bin/env python3
"""Offline unit tests for run_session's turn loop (Parts D+E) — BUG-54.

Hermetic: no live Letta, no real /mnt/vault. run_session.BEINGS_ROOT is a
tempdir and stream_turn is patched (client is never dereferenced — a
single-segment schedule takes no model-swap path). Focus: the reserved D3
handoff turn is SKIPPED when no turn ran (turns_used == 0), so a session that
could not even start (the opening turn hit a busy turn lease) does not send a
phantom handoff turn into a still-busy being. P2-S5: the session transcript
appends every assistant delta, as the dispatcher does — a delta that begins
with the text accumulated so far is new text, never a replacement.

Run:  .venv/bin/python scripts/test_run_session.py
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.append(str(HERE.parent / "probes" / "fixtures"))

import run_session as rs  # noqa: E402
import orchestra_common as oc  # noqa: E402
import letta_mock_upstream as lmu  # noqa: E402 — OCT-01: a real SDK over a scripted socket

results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail and not ok else ""))


def _run(stream_fn, being: str, tmproot: Path, turns: int = 3):
    ctx = {"agent_id": "agent-x", "session_id": "sess-1",
           "started_at": "2026-07-13T09:00:00+00:00",
           "last_updated": "2026-07-13T08:00:00+00:00"}
    schedule = [{"model": "ollama/qwen3:32b", "turns": turns}]
    (tmproot / being / "Memory").mkdir(parents=True, exist_ok=True)
    with mock.patch.object(rs, "BEINGS_ROOT", tmproot), \
            mock.patch.object(rs, "stream_turn", stream_fn):
        rs.run_session(None, ctx, being, schedule, "opening prompt", False)
    scp = tmproot / being / "Memory" / "session_control.json"
    log_path = scp.parent / "session_log_sess-1.md"
    return scp, log_path


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        # BUG-54: the opening (D1) stream_turn raises LeaseBusy -> turns_used
        # stays 0 -> D3 must NOT send a handoff turn.
        calls: list[str] = []

        def _busy(client, agent_id, content, label, being=None):
            calls.append(label)
            raise oc.LeaseBusy("held")

        scp, log_path = _run(_busy, "probe-runsess", root)
        check("BUG-54 turns_used==0 -> ONE stream_turn (opening), NO handoff send",
              len(calls) == 1, f"stream_turn calls={calls}")
        final = json.loads(scp.read_text(encoding="utf-8"))
        check("BUG-54 no-turn session ends ended_by=lease_busy, turns_used=0",
              final.get("ended_by") == "lease_busy"
              and final.get("turns_used") == 0,
              f"ended_by={final.get('ended_by')} turns_used={final.get('turns_used')}")
        check("BUG-54 the phase never flips to 'handoff' for a no-turn session",
              final.get("current_phase") != "handoff",
              f"phase={final.get('current_phase')}")
        log_txt = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        check("BUG-54 the session log records the skipped handoff honestly",
              "skipped: the session ran no turns" in log_txt,
              "log must note the no-turn handoff skip")

        # Control: a session whose OPENING turn succeeds (turns_used>=1) still
        # sends the reserved D3 handoff turn.
        calls2: list[str] = []

        def _ok_then_busy(client, agent_id, content, label, being=None):
            calls2.append(label)
            # opening succeeds; the first MIDDLE turn is busy -> loop ends with
            # turns_used==1; the handoff turn (D3) then succeeds.
            if "handoff" not in label and len(calls2) >= 2:
                raise oc.LeaseBusy("held")
            return ("some text", None)

        scp2, _ = _run(_ok_then_busy, "b2", root)
        check("BUG-54 control: turns_used>=1 STILL sends the reserved handoff turn",
              any("handoff" in c for c in calls2), f"calls={calls2}")

        # OCT-01: a Session turn POST is sent exactly ONCE. The client is a REAL
        # letta_client over a scripted transport, so the SDK's own retry loop
        # is what runs; the lease is faked so no live lease file is touched.
        def _one(mode):
            up = lmu.Upstream(mode, sentinel="SENTINEL-OCT01-SESSION")
            try:
                rs._stream_turn(up.client(), "agent-x", "one message", "oct01")
                return up, None
            except Exception as e:  # noqa: BLE001 — the error IS the observation
                return up, e

        for mode, what in ((lmu.LOST_ACK_RESET, "a lost acknowledgement"),
                           (lmu.LOST_ACK_TIMEOUT, "a read timeout before headers"),
                           (lmu.CONNECT_REFUSED, "a refused connect"),
                           (lmu.SERVER_ERROR, "a 500")):
            up, err = _one(mode)
            check(f"OCT-01 {what} is ONE Session POST, surfaced and not resent",
                  len(up.generation_posts()) == 1 and err is not None,
                  f"posts={len(up.generation_posts())} err={type(err).__name__}")

        # P2-S5: the session transcript keeps every assistant delta. Installed
        # 0.16.8 token streams are delta-only, so a delta that happens to BEGIN
        # with the text accumulated so far (chunks "T", "TS") is still new text:
        # the dispatcher appends unconditionally (letta_dispatcher.py), and the
        # runner's old prefix rule replaced it — the transcript lost "T".
        def _chunks_client(chunks):
            events = [types.SimpleNamespace(message_type="assistant_message",
                                            content=c, id="message-s5-synthetic")
                      for c in chunks]

            class _Stream:
                def __enter__(self):
                    return iter(events)

                def __exit__(self, *a):
                    return False

            msgs = types.SimpleNamespace(create=lambda **kw: _Stream())
            return types.SimpleNamespace(agents=types.SimpleNamespace(messages=msgs))

        for chunks, want, what in (
                (["T", "TS"], "TTS",
                 "a delta that starts with the accumulated text"),
                (["Hello", "Hello again"], "HelloHello again",
                 "a delta repeating the opening word"),
                (["Hel", "lo", " there"], "Hello there", "ordinary deltas (control)"),
                (["One whole step-level message."], "One whole step-level message.",
                 "one step-level chunk (control)")):
            full, _usage = rs._stream_turn(_chunks_client(chunks), "agent-x",
                                           "one message", "s5")
            check(f"P2-S5 the session transcript appends every delta — {what}",
                  full == want, f"got={full!r} want={want!r}")

        up = lmu.Upstream(lmu.LOST_ACK_RESET)
        leases: list[str] = []

        def _no_file_lease(being, holder, **kw):
            leases.append(holder)
            return contextlib.nullcontext()

        being = "oct01-sess"
        (root / being / "Memory").mkdir(parents=True, exist_ok=True)
        ctx = {"agent_id": "agent-x", "session_id": "sess-1",
               "started_at": "2026-10-03T09:00:00+00:00",
               "last_updated": "2026-10-03T08:00:00+00:00"}
        # The turn writes an OCT-02 dispatch receipt; point the turn store at
        # this tempdir so the case is hermetic on its own, not only under the
        # offline runner's HEARTH_TURN_STORE (Codex on J3, review note).
        with mock.patch.object(rs, "BEINGS_ROOT", root), \
                mock.patch.object(rs.oc, "turn_lease", _no_file_lease), \
                mock.patch.dict(os.environ,
                                {"HEARTH_TURN_STORE": str(root / "turns.sqlite3")}):
            rs.run_session(up.client(), ctx, being,
                           [{"model": "ollama/qwen3:32b", "turns": 3}],
                           "opening prompt", False)
        final3 = json.loads((root / being / "Memory" / "session_control.json")
                            .read_text(encoding="utf-8"))
        check("OCT-01 a Session whose opening acknowledgement is lost ends "
              "'error' after ONE POST (no resend, no handoff turn)",
              final3.get("ended_by") == "error"
              and final3.get("turns_used") == 0
              and len(up.generation_posts()) == 1 and leases == ["session"],
              f"ended_by={final3.get('ended_by')} "
              f"turns_used={final3.get('turns_used')} "
              f"posts={len(up.generation_posts())} leases={leases}")

    _section_post_swap()
    _section_launch_stdin()
    _section_day_running()
    _section_local_model_hold()
    _section_stop_after_end()
    _section_stop_before_b3()
    _section_previous_end_anchor()

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


# ===== P2-O2 — a Session's FULL swap runs the ONE post-swap step ==============
# OCTOBER_READINESS_REPORT "Sessions with model overrides": the full swaps in
# run_session's private two-step copy omitted the shared output correction, the
# API/local window policy and the llama.cpp card sampling. Now every FULL swap
# (preflight B4 and each segment boundary, under the "session" lease) is
# followed by model_swap.apply_post_swap_settings and records runtime.model; a
# same-handle "swap" changes nothing. Hermetic: synthetic roster files, a fake
# Letta with 0.16.8's naked-swap shape, tempdir manifest + beings roots.
S_LLAMA = "openai-proxy/j3-sess-llama"
S_API = "sapi/j3-sess-api"
S_REGISTRY = {S_LLAMA: 131072, S_API: 240000}


class _SCfg:
    def __init__(self, handle, cw, mt, temp, mrt):
        self.handle = self.model = handle
        self.context_window = cw
        self.max_tokens = mt
        self.temperature = temp
        self.max_reasoning_tokens = mrt
        self.enable_reasoner = True

    def model_dump(self):
        return {"handle": self.handle, "model": self.model,
                "context_window": self.context_window,
                "max_tokens": self.max_tokens, "temperature": self.temperature,
                "max_reasoning_tokens": self.max_reasoning_tokens,
                "enable_reasoner": self.enable_reasoner}


class _SLetta:
    """A naked update(model=) moves the handle, zeroes MRT and re-derives the
    window from the registry, max_tokens to 16384 and temperature to 1.0 (the
    0.16.8 shape); a full-dict update honours the dict. Carries a
    temporal_anchor block so preflight's B5 can run."""

    def __init__(self, handle="ollama/start"):
        from types import SimpleNamespace as NS
        self.cfg = _SCfg(handle, 32768, 4096, 0.7, 1024)
        self.naked_swaps: list[str] = []
        self.anchor = "old anchor"
        self.n_updates = 0
        self.fail_on = None          # raise on the Nth update (1-based) ...
        self.fail_exc = RuntimeError  # ... with this (a BaseException = a crash)
        outer = self

        def _retrieve(agent_id=None):
            return NS(llm_config=outer.cfg)

        def _update(agent_id=None, model=None, llm_config=None):
            outer.n_updates += 1
            if outer.fail_on is not None and outer.n_updates == outer.fail_on:
                raise outer.fail_exc(f"synthetic failure on update #{outer.n_updates}")
            if model is not None:
                outer.naked_swaps.append(model)
                outer.cfg = _SCfg(model, S_REGISTRY.get(model, 32768), 16384,
                                  1.0, 0)
            if isinstance(llm_config, dict):
                d = llm_config
                outer.cfg = _SCfg(d.get("handle"), d.get("context_window"),
                                  d.get("max_tokens"), d.get("temperature"),
                                  d.get("max_reasoning_tokens"))

        def _blk_retrieve(label, agent_id=None):
            return NS(value=outer.anchor, read_only=False)

        def _blk_update(label, agent_id=None, value=None):
            outer.anchor = value

        self.agents = NS(retrieve=_retrieve, update=_update,
                         blocks=NS(retrieve=_blk_retrieve, update=_blk_update))
        self.registry_down = False       # the model registry read raises

        def _models_list():
            if outer.registry_down:
                raise ConnectionError("synthetic registry outage")
            return [NS(handle=h, max_context_window=m)
                    for h, m in S_REGISTRY.items()]

        self.models = NS(list=_models_list)


def _section_post_swap() -> None:
    import io
    import being_config
    import model_swap
    import yaml

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "mo.json").write_text(json.dumps({
            "api_models": [{"value": S_API}],
            "local_models": [{"value": S_LLAMA}]}), encoding="utf-8")
        (root / "prof.json").write_text(json.dumps({"aliases": {
            "j3-sess-llama": {"temperature": 0.6}}}), encoding="utf-8")
        (root / "ov.json").write_text(json.dumps({"models": {
            "j3-sess-llama": {"max_output_tokens": 8192}}}), encoding="utf-8")
        homes = root / "homes"
        manifests = root / "manifests"
        homes.mkdir()
        manifests.mkdir()
        being = "probe-sess-x"

        def _write_manifest():
            (manifests / f"{being}.yaml").write_text(yaml.safe_dump({
                "schema_version": 1, "status": "active", "name": being,
                "agent_id": "agent-x-synthetic",
                "capabilities": {"autonomous_sessions": True}}), encoding="utf-8")

        def _recorded():
            doc = yaml.safe_load((manifests / f"{being}.yaml")
                                 .read_text(encoding="utf-8"))
            return (doc.get("runtime") or {}).get("model")

        held = {"n": 0}
        post_rec: list[dict] = []
        real_post = model_swap.apply_post_swap_settings

        @contextlib.contextmanager
        def _rec_lease(name, holder, **kw):
            held["n"] += 1
            try:
                yield
            finally:
                held["n"] -= 1

        windows: list[tuple] = []           # (handle, window applied) per step

        def _rec_post(client, agent_id, handle, manifest=None, **kw):
            post_rec.append({"handle": handle, "being": kw.get("being"),
                             "lease_held": held["n"] > 0})
            res = real_post(client, agent_id, handle, manifest, **kw)
            windows.append((handle, res.get("context_window_after")))
            return res

        scp = homes / being / "Memory" / "session_control.json"
        scp.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.ExitStack() as stack:
            for p in (
                mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", root / "mo.json"),
                mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                                  root / "prof.json"),
                mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", root / "ov.json"),
                mock.patch.object(model_swap, "apply_post_swap_settings", _rec_post),
                mock.patch.object(being_config, "BEINGS_ROOT", manifests),
                mock.patch.object(rs, "BEINGS_ROOT", homes),
                mock.patch.object(rs, "local_model_hold", lambda *a, **k: None),
                mock.patch.object(rs.oc, "turn_lease", _rec_lease),
                mock.patch.object(rs.time, "sleep", lambda *a, **k: None),
            ):
                stack.enter_context(p)

            # (a) a full swap onto a llama.cpp body.
            _write_manifest()
            c = _SLetta()
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    rs._swap_with_failure_marker(c, "agent-x", S_LLAMA, False, scp,
                                                 being=being)
                err = None
            except TypeError as e:            # the pre-O2 signature has no being=
                err = f"TypeError: {e}"
                with contextlib.redirect_stdout(io.StringIO()):
                    rs._swap_with_failure_marker(c, "agent-x", S_LLAMA, False, scp)
            check("P2-O2 (a) a Session's full swap onto a llama.cpp body: window "
                  "131072 - 12288 = 118000, card temperature 0.6, output cap 8192",
                  c.cfg.handle == S_LLAMA and c.cfg.context_window == 118000
                  and c.cfg.temperature == 0.6 and c.cfg.max_tokens == 8192,
                  f"cw={c.cfg.context_window} temp={c.cfg.temperature} "
                  f"mt={c.cfg.max_tokens} err={err}")
            check("P2-O2 (a) runtime.model records the Session's model",
                  _recorded() == S_LLAMA, f"recorded={_recorded()} err={err}")
            log_a = out.getvalue()
            check("P2-O2 (a) the session log names the settings READ BACK after "
                  "the step (metadata only)",
                  "post-swap settings" in log_a
                  and "now window=118000 temperature=0.6 max_tokens=8192" in log_a
                  and "agent-x" not in log_a, f"log={log_a[-300:]!r}")

            # (b) a full swap onto an API body: the generous clamp.
            _write_manifest()
            c = _SLetta()
            with contextlib.redirect_stdout(io.StringIO()):
                rs.two_step_model_swap(c, "agent-x", S_API, False)
            check("P2-O2 (b) a full swap onto an API body: window min(200000, "
                  "0.75 x 240000) = 180000",
                  c.cfg.handle == S_API and c.cfg.context_window == 180000,
                  f"cw={c.cfg.context_window}")

            # (c) already on the target: the private copy's no-op stays a no-op.
            post_rec.clear()
            c = _SLetta(handle=S_LLAMA)
            c.cfg.context_window = 64000                 # a window the Steward tuned
            with contextlib.redirect_stdout(io.StringIO()):
                rs.two_step_model_swap(c, "agent-x", S_LLAMA, False)
            check("P2-O2 (c) a same-handle 'swap' runs no post-swap step and keeps a "
                  "tuned window", post_rec == [] and c.cfg.context_window == 64000,
                  f"post={post_rec} cw={c.cfg.context_window}")

            # (d) a segment boundary: the step runs under the "session" lease.
            _write_manifest()
            post_rec.clear()
            c = _SLetta(handle=S_API)
            ctx = {"agent_id": "agent-x", "session_id": "sess-o2",
                   "started_at": "2026-10-08T09:00:00+00:00",
                   "last_updated": "2026-10-08T08:00:00+00:00"}
            with mock.patch.object(rs, "stream_turn",
                                   lambda *a, **k: ("text", None)), \
                    contextlib.redirect_stdout(io.StringIO()):
                rs.run_session(c, ctx, being,
                               [{"model": S_API, "turns": 1},
                                {"model": S_LLAMA, "turns": 1}],
                               "opening prompt", False)
            check("P2-O2 (d) the segment-boundary swap runs the step under the "
                  "session lease, for this being",
                  post_rec == [{"handle": S_LLAMA, "being": being,
                                "lease_held": True}]
                  and c.cfg.context_window == 118000,
                  f"post={post_rec} cw={c.cfg.context_window}")

            # (e) preflight B4 (the initial segment) does the same.
            _write_manifest()
            post_rec.clear()
            c = _SLetta()
            with contextlib.redirect_stdout(io.StringIO()):
                rs.preflight(c, being, [{"model": S_LLAMA, "turns": 1}],
                             "opening prompt", False, session_id="sess-o2e")
            check("P2-O2 (e) preflight B4's swap runs the step under the session "
                  "lease and records the model",
                  post_rec == [{"handle": S_LLAMA, "being": being,
                                "lease_held": True}]
                  and c.cfg.context_window == 118000 and _recorded() == S_LLAMA,
                  f"post={post_rec} cw={c.cfg.context_window} rec={_recorded()}")

            # (f)/(g) the window the Steward SAVED reaches a Session (Codex on
            # J1, finding 3: the shared post-swap step is the only place it
            # can). The per-handle map is resolved by J1's real
            # model_swap.manifest_window_override (exact entry, then "*").
            def _write_manifest_cw(cw):
                doc = {"schema_version": 1, "status": "active", "name": being,
                       "agent_id": "agent-x-synthetic",
                       "capabilities": {"autonomous_sessions": True}}
                if cw is not None:
                    doc["context_window"] = cw
                (manifests / f"{being}.yaml").write_text(yaml.safe_dump(doc),
                                                         encoding="utf-8")

            def _session(c, sid):
                windows.clear()
                sched = [{"model": S_API, "turns": 1},
                         {"model": S_LLAMA, "turns": 1}]
                with mock.patch.object(rs, "stream_turn",
                                       lambda *a, **k: ("text", None)), \
                        contextlib.redirect_stdout(io.StringIO()):
                    ctx_f = rs.preflight(c, being, sched, "opening prompt", False,
                                         session_id=sid)
                    rs.run_session(c, ctx_f, being, sched, "opening prompt", False)
                return list(windows)

            # (f) saved for X; the Session goes away to the API body and back
            # to X.
            _write_manifest_cw({S_LLAMA: 64000})
            c = _SLetta(handle=S_LLAMA)
            c.cfg.context_window = 64000
            legs_f = _session(c, "sess-o2f")
            # (g) a legacy single value applies to every model.
            _write_manifest_cw(62000)
            c2 = _SLetta()
            legs_g = _session(c2, "sess-o2g")
            check("P2-O2 (f) a window saved for X survives a Session away and "
                  "back: API leg derived (180000), back on X the SAVED 64000 — "
                  "not the registry's 118000",
                  legs_f == [(S_API, 180000), (S_LLAMA, 64000)]
                  and c.cfg.context_window == 64000,
                  f"legs={legs_f} final={c.cfg.context_window}")
            check("P2-O2 (g) a legacy single-number window still applies to every "
                  "model across a Session",
                  legs_g == [(S_API, 62000), (S_LLAMA, 62000)],
                  f"legs={legs_g}")

            # (h) Codex on J3, finding 2: a swap cut short after ANY of its
            # writes — the naked handle swap (#1), the reasoning-budget restore
            # (#2), the window write (#3), the card-temperature write (#4) —
            # by an error or by a crash, is FINISHED by a retry onto the same
            # handle: window, sampling, output cap, MRT, manifest record and the
            # Session failure marker all end right. The 'settlement owed'
            # marker is in the manifest BEFORE the first swap write.
            def _pending():
                doc = yaml.safe_load((manifests / f"{being}.yaml")
                                     .read_text(encoding="utf-8"))
                return ((doc.get("runtime") or {}).get("model_pending") or {}) \
                    .get("handle")

            def _marker():
                return json.loads(scp.read_text(encoding="utf-8")) \
                    .get("model_swap_failed")

            for n in (1, 2, 3, 4):
                for kind, exc in (("error", RuntimeError),
                                  ("crash", KeyboardInterrupt)):
                    _write_manifest_cw(None)
                    rs.atomic_write_json(scp, {"session_id": "sess-o2h"})
                    c = _SLetta()
                    c.fail_on, c.fail_exc = n, exc
                    with contextlib.redirect_stdout(io.StringIO()):
                        try:
                            rs._swap_with_failure_marker(
                                c, "agent-x", S_LLAMA, False, scp,
                                expect_session_id="sess-o2h", being=being)
                        except BaseException:   # the error / the crash itself
                            pass
                    owed = _pending()
                    marker_after_fail = _marker()
                    c.fail_on = None
                    with contextlib.redirect_stdout(io.StringIO()):
                        rs._swap_with_failure_marker(
                            c, "agent-x", S_LLAMA, False, scp,
                            expect_session_id="sess-o2h", being=being)
                    final_ok = (c.cfg.handle == S_LLAMA
                                and c.cfg.context_window == 118000
                                and c.cfg.temperature == 0.6
                                and c.cfg.max_tokens == 8192
                                and (c.cfg.max_reasoning_tokens or 0) > 0
                                and _recorded() == S_LLAMA and _pending() is None
                                and _marker() is None)
                    # An ordinary failure never leaves the marker "converged":
                    # a swap error (#1/#2) sets it as before; a settings
                    # failure (#3/#4) sets it too, with stage "settings".
                    marker_ok = (kind == "crash"
                                 or (isinstance(marker_after_fail, dict)
                                     and (marker_after_fail.get("stage")
                                          == "settings") == (n >= 3)))
                    # Settled now: a further same-handle call is the healthy
                    # no-op again (no write at all).
                    n_before = c.n_updates
                    with contextlib.redirect_stdout(io.StringIO()):
                        rs._swap_with_failure_marker(
                            c, "agent-x", S_LLAMA, False, scp,
                            expect_session_id="sess-o2h", being=being)
                    check(f"P2-O2 (h) a Session swap cut short at write #{n} "
                          f"({kind}) is finished by a same-handle retry",
                          owed == S_LLAMA and marker_ok and final_ok
                          and c.n_updates == n_before,
                          f"owed={owed} marker_after_fail={marker_after_fail} "
                          f"cfg=({c.cfg.handle}, {c.cfg.context_window}, "
                          f"{c.cfg.temperature}, {c.cfg.max_tokens}, "
                          f"{c.cfg.max_reasoning_tokens}) rec={_recorded()} "
                          f"pending={_pending()} marker={_marker()} "
                          f"further_updates={c.n_updates - n_before}")

            # (i) a settlement marker that cannot be written: the swap is not
            # started — no Letta write at all — and the Session's failure
            # marker is set while the error propagates (the B4/segment error
            # paths take it from there).
            def _no_mark(*a, **k):
                raise OSError("synthetic manifest write failure")

            _write_manifest_cw(None)
            rs.atomic_write_json(scp, {"session_id": "sess-o2i"})
            c = _SLetta()
            raised = None
            with mock.patch.object(model_swap, "mark_settlement_pending",
                                   _no_mark, create=True), \
                    contextlib.redirect_stdout(io.StringIO()):
                try:
                    rs._swap_with_failure_marker(
                        c, "agent-x", S_LLAMA, False, scp,
                        expect_session_id="sess-o2i", being=being)
                except Exception as e:  # noqa: BLE001
                    raised = type(e).__name__
            check("P2-O2 (i) a settlement marker that cannot be written stops "
                  "the swap BEFORE its first write (no Letta write; the "
                  "Session's failure marker set; the error raised)",
                  raised == "OSError" and c.n_updates == 0
                  and c.cfg.handle == "ollama/start"
                  and isinstance(_marker(), dict),
                  f"raised={raised} updates={c.n_updates} "
                  f"handle={c.cfg.handle} marker={_marker()}")

            # (k)/(l) Codex's confirming pass on J3, finding 1: a PREREQUISITE
            # read that fails during the step — the model registry (k), or the
            # being's manifest while its writes still work (l) — must not count
            # as a settled window: the saved per-model window (62000) is never
            # replaced by a derived one, the settlement stays owed and the
            # Session's failure marker says so; once the read recovers, a retry
            # onto the same model applies the SAVED window and clears both.
            real_load = being_config.load

            def _load_fails(b):
                raise OSError("synthetic transient manifest read failure")

            for tag, what in (("k", "the model registry read"),
                              ("l", "the manifest read (writes still work)")):
                _write_manifest_cw({S_API: 62000})
                rs.atomic_write_json(scp, {"session_id": "sess-o2" + tag})
                c = _SLetta()
                load_patch = (mock.patch.object(being_config, "load", _load_fails)
                              if tag == "l" else contextlib.nullcontext())
                c.registry_down = (tag == "k")
                with load_patch, contextlib.redirect_stdout(io.StringIO()):
                    rs._swap_with_failure_marker(
                        c, "agent-x", S_API, False, scp,
                        expect_session_id="sess-o2" + tag, being=being)
                owed_after = _pending()
                marker_after = _marker()
                cw_after = c.cfg.context_window
                c.registry_down = False
                with contextlib.redirect_stdout(io.StringIO()):
                    rs._swap_with_failure_marker(
                        c, "agent-x", S_API, False, scp,
                        expect_session_id="sess-o2" + tag, being=being)
                check(f"P2-O2 ({tag}) {what} failing during a Session's swap "
                      "leaves the settlement OWED (never a derived window over "
                      "the saved 62000) and the failure marker set; the "
                      "same-model retry applies the saved 62000 and clears both",
                      owed_after == S_API
                      and isinstance(marker_after, dict)
                      and marker_after.get("stage") == "settings"
                      and cw_after != 180000
                      and c.cfg.context_window == 62000
                      and _pending() is None and _marker() is None
                      and _recorded() == S_API,
                      f"after-fail: owed={owed_after} marker={marker_after} "
                      f"cw={cw_after}; after-retry: cw={c.cfg.context_window} "
                      f"pending={_pending()} marker={_marker()} "
                      f"rec={_recorded()}")
            assert being_config.load is real_load

            # (m) a same-model call that cannot read the manifest cannot know
            # whether a settlement is owed: it settles nothing and leaves the
            # Session's failure marker exactly as it was (never "converged").
            _write_manifest_cw(None)
            stale = {"target": S_LLAMA, "at": "2026-10-08T00:00:00Z",
                     "stage": "settings"}
            rs.atomic_write_json(scp, {"session_id": "sess-o2m",
                                       "model_swap_failed": stale})
            c = _SLetta(handle=S_LLAMA)
            c.cfg.max_tokens = 8192            # nothing for BUG-21 to repair
            with mock.patch.object(being_config, "load", _load_fails), \
                    contextlib.redirect_stdout(io.StringIO()):
                rs._swap_with_failure_marker(
                    c, "agent-x", S_LLAMA, False, scp,
                    expect_session_id="sess-o2m", being=being)
            check("P2-O2 (m) a same-model call that cannot read the manifest "
                  "settles nothing and leaves the failure marker as it was",
                  c.n_updates == 0 and _marker() == stale,
                  f"updates={c.n_updates} marker={_marker()}")


# ===== O3-08 — the schedule and the opening prompt arrive on stdin ============
# A segment's instructions / label / role are the Steward's private words to
# the being; --schedule put them in the process list for the whole Session.
# --launch-stdin carries the schedule and the prompt together, off argv.
def _section_launch_stdin() -> None:
    import io

    SECRET = "private-segment-note-7f3a"
    sched = [{"model": "ollama/a", "turns": 1, "label": "first",
              "instructions": SECRET},
             {"model": "ollama/b", "turns": 2, "role": "second"}]

    def _refused(fn):
        """(exit code or None, what reached stderr)."""
        err = io.StringIO()
        code = None
        with contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                fn()
            except SystemExit as e:
                code = e.code
        return code, err.getvalue()

    payload = rs.encode_launch(sched, "opening words")
    got_sched, got_prompt = rs.read_launch_stdin(io.BytesIO(payload))
    check("O3-08 (a) the schedule and the opening prompt round-trip through "
          "the stdin payload, segment notes included",
          got_sched == sched and got_prompt == "opening words",
          f"sched={got_sched} prompt={got_prompt!r}")

    cases = {
        "missing": (b"", rs.LAUNCH_MISSING),
        "not JSON": (b"{" + SECRET.encode(), rs.LAUNCH_UNREADABLE),
        "not UTF-8": (b"\xff\xfe" + SECRET.encode(), rs.LAUNCH_UNREADABLE),
        "wrong shape": (json.dumps([SECRET]).encode(), rs.LAUNCH_UNREADABLE),
        "no prompt": (json.dumps({"v": 1, "schedule": sched}).encode(),
                      rs.LAUNCH_UNREADABLE),
        "wrong version": (json.dumps({"v": 2, "schedule": sched,
                                      "prompt": "p"}).encode(),
                          rs.LAUNCH_UNREADABLE),
        "oversized": (b" " * (rs.LAUNCH_STDIN_MAX_BYTES + 1),
                      rs.LAUNCH_OVERSIZED),
        "bad segment": (rs.encode_launch(
            [{"model": "", "turns": 1, "instructions": SECRET}], "p"),
            "schedule[0].model must be a non-empty string"),
    }
    bad = []
    for name, (blob, words) in cases.items():
        code, err = _refused(lambda b=blob: rs.read_launch_stdin(io.BytesIO(b)))
        if code != 1 or words not in err or SECRET in err:
            bad.append(f"{name}: code={code} err={err!r}")
    check("O3-08 (b) a missing, unreadable, oversized or invalid payload "
          "ends the launch with fixed words that never repeat what arrived",
          not bad, "; ".join(bad))

    # The whole entry: argv carries routing only; main() hands the stdin
    # schedule and prompt to the preflight and the turn loop.
    seen = {}

    def _preflight(client, being, schedule, prompt, dry_run, session_id=None):
        seen["preflight"] = (being, schedule, prompt, session_id)
        return {"ctx": True}

    def _run_session(client, ctx, being, schedule, prompt, dry_run):
        seen["run"] = (being, schedule, prompt)

    argv = ["--being", "probe-launch", "--session-id", "sess-launch",
            "--launch-stdin", "--dry-run"]
    with mock.patch.object(rs.being_config, "load", lambda b: {"status": "ok"}), \
            mock.patch.object(rs, "capability_gate", lambda b, d: None), \
            mock.patch.object(rs, "preflight", _preflight), \
            mock.patch.object(rs, "run_session", _run_session), \
            mock.patch.object(rs.sys, "stdin",
                              types.SimpleNamespace(buffer=io.BytesIO(payload))):
        rs.main(argv)
    check("O3-08 (c) with --launch-stdin the command line carries only the "
          "being and the session id; the schedule (with its notes) and the "
          "prompt reach the Session from stdin",
          seen.get("preflight") == ("probe-launch", sched, "opening words",
                                    "sess-launch")
          and seen.get("run") == ("probe-launch", sched, "opening words")
          and not any(SECRET in a or "opening words" in a for a in argv),
          f"seen={seen}")

    mixes = [["--schedule", json.dumps(sched)], ["--prompt", "p"],
             ["--prompt-stdin"], ["--model", "ollama/a"], ["--turns", "2"]]
    bad = []
    for extra in mixes:
        with mock.patch.object(rs.sys, "stdin", types.SimpleNamespace(
                buffer=io.BytesIO(payload))):
            code, err = _refused(lambda e=extra: rs.main(
                ["--being", "probe-launch", "--launch-stdin"] + e))
        if code != 1 or SECRET in err or "--launch-stdin carries" not in err:
            bad.append(f"{extra[0]}: code={code} err={err!r}")
    check("O3-08 (d) --launch-stdin is never mixed with a schedule or prompt "
          "on the command line (refused in fixed words, nothing echoed)",
          not bad, "; ".join(bad))

    legacy = rs.validate_schedule(json.dumps(sched))
    check("O3-08 (e) --schedule still parses for a manual run (unchanged)",
          legacy == sched, f"legacy={legacy}")


# ===== O3-09 — no Session while the being's autonomous day is running =========
# A day frees the turn lease between turns, so a Session could start beside
# it: two drivers on one being, and the start reset a Stop just pressed for
# the day. The runner now refuses while the day's durable claim names a live
# day runner — before anything is written — and re-checks under the lock.
def _section_day_running() -> None:
    import io
    import being_config
    import model_swap
    import yaml

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "mo.json").write_text(json.dumps({
            "api_models": [], "local_models": [{"value": S_LLAMA}]}),
            encoding="utf-8")
        (root / "prof.json").write_text(json.dumps({"aliases": {}}),
                                        encoding="utf-8")
        (root / "ov.json").write_text(json.dumps({"models": {}}),
                                      encoding="utf-8")
        homes, manifests, proc = root / "homes", root / "manifests", root / "proc"
        for d in (homes, manifests, proc):
            d.mkdir()
        being = "probe-sess-day"
        (manifests / f"{being}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "name": being,
            "agent_id": "agent-day-synthetic",
            "capabilities": {"autonomous_sessions": True}}), encoding="utf-8")
        scp = homes / being / "Memory" / "session_control.json"
        scp.parent.mkdir(parents=True, exist_ok=True)

        def _proc(pid: int, *args: str) -> None:
            (proc / str(pid)).mkdir(exist_ok=True)
            (proc / str(pid) / "cmdline").write_bytes(
                b"\0".join(a.encode() for a in args) + b"\0")

        DAY, OTHER, REUSED, EQ = 4101, 4102, 4103, 4104
        _proc(DAY, "/usr/bin/python3", "/repo/scripts/day_runtime.py",
              "--being", being, "--date", "2026-10-11")
        _proc(OTHER, "/usr/bin/python3", "/repo/scripts/day_runtime.py",
              "--being", "probe-sess-other")
        _proc(REUSED, "/usr/bin/sleep", "600")
        _proc(EQ, "/usr/bin/python3", "/repo/scripts/day_runtime.py",
              f"--being={being}")

        @contextlib.contextmanager
        def _lease(name, holder, **kw):
            yield

        def _stop_file(pid, **extra) -> bytes:
            doc = {"day_run_pid": pid,
                   "day_claim_created_at": "2026-10-11T09:00:00Z",
                   "stop_requested": True,
                   "stop_requested_at": "2026-10-11T12:00:00Z",
                   "stop_requested_by": "console", **extra}
            scp.write_text(json.dumps(doc, indent=2), encoding="utf-8")
            return scp.read_bytes()

        def _start(c, session_id=None):
            """(exit code or None, stderr) of one preflight."""
            err = io.StringIO()
            code = None
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(err):
                try:
                    rs.preflight(c, being, [{"model": S_LLAMA, "turns": 1}],
                                 "opening prompt", False, session_id=session_id)
                except SystemExit as e:
                    code = e.code
            return code, err.getvalue()

        with contextlib.ExitStack() as stack:
            for p in (
                mock.patch.object(model_swap, "_MODEL_OPTIONS_PATH", root / "mo.json"),
                mock.patch.object(model_swap, "_LLAMACPP_PROFILES_PATH",
                                  root / "prof.json"),
                mock.patch.object(model_swap, "_SPEC_OVERLAY_PATH", root / "ov.json"),
                mock.patch.object(being_config, "BEINGS_ROOT", manifests),
                mock.patch.object(rs, "BEINGS_ROOT", homes),
                mock.patch.object(rs, "local_model_hold", lambda *a, **k: None),
                mock.patch.object(rs.oc, "_PROC_ROOT", proc),
                mock.patch.object(rs.oc, "turn_lease", _lease),
                mock.patch.object(rs.time, "sleep", lambda *a, **k: None),
            ):
                stack.enter_context(p)

            live = rs.day_claim_live
            table = {
                "this being's day runner": (live({"day_run_pid": DAY}, being), True),
                "--being=name form": (live({"day_run_pid": EQ}, being), True),
                "process gone": (live({"day_run_pid": 4999}, being), False),
                "number reused by something else":
                    (live({"day_run_pid": REUSED}, being), False),
                "another being's day runner":
                    (live({"day_run_pid": OTHER}, being), False),
                "no claim": (live({}, being), False),
                "claim is true": (live({"day_run_pid": True}, being), False),
                "claim is text": (live({"day_run_pid": "4101"}, being), False),
                "claim is negative": (live({"day_run_pid": -1}, being), False),
                "not a mapping": (live(None, being), False),
            }
            wrong = [k for k, (got, want) in table.items() if got is not want]
            check("O3-09 (a) a day counts as running only when its claim names "
                  "a live day runner for THIS being", not wrong, f"wrong={wrong}")

            # (b) a manual start while the day runs, a Stop pending for the day.
            before = _stop_file(DAY)
            c = _SLetta()
            code, err = _start(c)
            check("O3-09 (b) a Session started by hand while the day runs is "
                  "refused in plain words before anything is written or "
                  "swapped; the Stop pending for the day is untouched",
                  code == 1 and "autonomous day is running" in err
                  and "Stop the day from the Orchestra" in err
                  and scp.read_bytes() == before and c.n_updates == 0,
                  f"code={code} updates={c.n_updates} err={err!r} "
                  f"same={scp.read_bytes() == before}")

            # (c) the same for a start the Hearth launched (it carries an id).
            before = _stop_file(DAY, session_id="sess-o9c")
            c = _SLetta()
            code, err = _start(c, session_id="sess-o9c")
            check("O3-09 (c) a Session the Hearth launched is refused the same "
                  "way: no model swap, the file left as it was",
                  code == 1 and "autonomous day is running" in err
                  and scp.read_bytes() == before and c.n_updates == 0,
                  f"code={code} updates={c.n_updates} err={err!r}")

            # (d) the day begins between the first look and the write: the
            # check under the lock still refuses, and nothing is reset.
            before = _stop_file(DAY)
            looks = {"n": 0}

            def _late(data, b):
                looks["n"] += 1
                return looks["n"] > 1 and live(data, b)

            c = _SLetta()
            with mock.patch.object(rs, "day_claim_live", _late):
                code, err = _start(c)
            check("O3-09 (d) a day that begins between the first look and the "
                  "write is caught under the lock: refused, the Stop not reset",
                  code == 1 and "[B3]" in err
                  and "autonomous day is running" in err
                  and scp.read_bytes() == before and c.n_updates == 0
                  and looks["n"] >= 2,
                  f"code={code} looks={looks['n']} err={err!r}")

            wrote = rs.merge_session_control(
                scp, {"stop_requested": False}, refuse_if=lambda cur: True)
            check("O3-09 (d) a refused merge writes nothing and says so",
                  wrote is False and scp.read_bytes() == before, f"wrote={wrote}")

            # (e) control: the day is over (its process is gone); the stale
            # Stop it left is cleared by the start, as the header contract says.
            _stop_file(4999)
            c = _SLetta()
            code, err = _start(c)
            after = json.loads(scp.read_text(encoding="utf-8"))
            check("O3-09 (e) control: with no day running the Session starts, "
                  "and a stale Stop from an ended day is cleared as before",
                  code is None and after.get("stop_requested") is False
                  and after.get("started_by") == "run_session.py"
                  and c.cfg.handle == S_LLAMA,
                  f"code={code} err={err!r} stop={after.get('stop_requested')}")


def _check_launch_clears_end_note() -> None:
    """A new Session's launch fields clear the previous end_note. The
    runner only clears it at its first write; a runner that dies before
    that must not leave the old sentence under the new Session."""
    text = (HERE.parent / "server.py").read_text(encoding="utf-8")
    start = text.find("    launch_fields = {")
    end = text.find("\n    }", start)
    block = text[start:end] if start >= 0 and end > start else ""
    check("a new Session launch clears end_note",
          '"end_note": None' in block and '"session_id"' in block
          and '"stop_reason"' in block,
          "end_note is not cleared in launch_fields")


def _check_end_banner(page: str) -> None:
    """The ended banner names the early stop, the segment, the gate
    sentence, and that the Session can be started again."""
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        check("C1 the end banner is exercised under node", False, "no node")
        return
    script = []
    keep = False
    for line in page.splitlines():
        if line.strip() == "<script>":
            keep = True
            continue
        if line.strip() == "</script>":
            break
        if keep:
            script.append(line)
    harness = r"""
function _el() {
  var e = { className: '', textContent: '', hidden: true, disabled: false,
            value: '', style: {} };
  e.classList = {
    add: function () {}, remove: function () {},
    contains: function () { return false; }
  };
  e.addEventListener = function () {};
  e.appendChild = function () { return e; };
  return e;
}
var _els = {};
globalThis.document = {
  querySelector: function (sel) {
    if (!_els[sel]) _els[sel] = _el();
    return _els[sel];
  },
  querySelectorAll: function () { return []; },
  createElement: _el,
  addEventListener: function () {},
  body: _el(),
};
globalThis.window = globalThis;
globalThis.fetch = function () { return new Promise(function () {}); };
globalThis.setTimeout = function () { return 0; };
globalThis.setInterval = function () { return 0; };
globalThis.clearTimeout = function () {};
globalThis.clearInterval = function () {};
"""
    call = r"""
currentBeing = 'probe-sess-me';
var gate = "cedar's day is running on another local model (ollama/x). Stop that day from the Orchestra.";
renderStatus({ being: 'probe-sess-me', running: false, current_phase: 'ended',
               ended_by: 'local_model_held', end_note: gate,
               current_segment_index: 0, current_turn: 1, turn_budget: 4 });
var mid = {
  banner: document.querySelector('#stop-banner').textContent,
  hidden: document.querySelector('#stop-banner').hidden,
  line: document.querySelector('#status-line').textContent,
};
renderStatus({ being: 'probe-sess-me', running: false, current_phase: 'ended',
               ended_by: 'local_model_held', end_note: gate,
               current_segment_index: null, current_turn: null, turn_budget: 4 });
var early = document.querySelector('#stop-banner').textContent;
function endedLine(extra) {
  var row = { being: 'probe-sess-me', running: false, current_phase: 'ended',
              current_turn: 3, turn_budget: 4 };
  Object.keys(extra).forEach(function (k) { row[k] = extra[k]; });
  renderStatus(row);
  return document.querySelector('#status-line').textContent;
}
var who = {
  steward: endedLine({ ended_by: 'steward' }),
  resident: endedLine({ ended_by: 'resident' }),
  budget: endedLine({ ended_by: 'turn_budget' }),
  busy: endedLine({ ended_by: 'lease_busy' }),
  error: endedLine({ ended_by: 'error' }),
  missing: endedLine({}),
  old: endedLine({ ended_by: 'mystery_code' }),
  legacy: endedLine({ ended_by: 'resident', stop_requested_by: 'steward' }),
  named: endedLine({ ended_by: 'resident', stop_requested_by: 'probe-sess-me' }),
  before: endedLine({ ended_by: 'resident', stop_requested_by: 'steward',
    stop_requested_at: '2026-10-11T12:00:00+00:00',
    ended_at: '2026-10-11T12:05:00+00:00' }),
  after: endedLine({ ended_by: 'resident', stop_requested_by: 'steward',
    stop_requested_at: '2026-10-11T12:10:00+00:00',
    ended_at: '2026-10-11T12:05:00+00:00' }),
};
currentBeing = 'steward';
who.namedSteward = endedLine({ being: 'steward', ended_by: 'resident',
  stop_requested_by: 'steward',
  stop_requested_at: '2026-10-11T12:00:00+00:00',
  ended_at: '2026-10-11T12:05:00+00:00' });
currentBeing = 'probe-sess-me';
console.log(JSON.stringify({ mid: mid, early: early, who: who }));
"""
    src = harness + "\n" + "\n".join(script) + "\n" + call
    proc = subprocess.run([node, "--input-type=module", "-e", src],
                          capture_output=True, text=True, timeout=30)
    # The page script is not a module; run it as a script file instead.
    if proc.returncode != 0:
        path = Path("/tmp/opencode/session_banner.js")
        path.write_text(harness + "\n" + "\n".join(script) + "\n" + call,
                        encoding="utf-8")
        proc = subprocess.run([node, str(path)], capture_output=True,
                              text=True, timeout=30)
    line = ""
    for row in (proc.stdout or "").splitlines():
        if row.startswith("{"):
            line = row
    try:
        data = json.loads(line) if line else None
    except json.JSONDecodeError:
        data = None
    banner = (data or {}).get("mid", {}).get("banner") or ""
    early = (data or {}).get("early") or ""
    status = (data or {}).get("mid", {}).get("line") or ""
    check("C1 the end banner says the Session ended early, before which "
          "segment, why, and that it can be started again",
          proc.returncode == 0 and data is not None
          and "This Session ended early, before segment 2." in banner
          and "cedar's day is running" in banner
          and "Stop that day from the Orchestra" in banner
          and "It can be started again once the other one is stopped."
              in banner
          and (data or {}).get("mid", {}).get("hidden") is False
          and "before segment 1." in early
          and "ended early" in status
          and "local_model_held" not in status,
          f"rc={proc.returncode} banner={banner!r} early={early!r} "
          f"line={status!r} err={(proc.stderr or '')[:400]}")
    who = (data or {}).get("who") or {}
    check("C1 each ending is a plain sentence, and a record without the "
          "field still renders",
          who.get("steward") == "Session ended · 3 turns (stopped by the Steward)"
          and who.get("resident") == "Session ended · 3 turns (stopped by the resident)"
          and who.get("budget") == "Session ended · 3 turns (finished its turns)"
          and who.get("busy") == "Session ended · 3 turns (could not take its turn)"
          and who.get("error") == "Session ended · 3 turns (stopped on an error)"
          and who.get("missing") == "Session ended · 3 turns"
          and who.get("old") == "Session ended · 3 turns"
          and "mystery_code" not in (who.get("old") or "")
          and who.get("legacy") == "Session ended · 3 turns (stopped by the resident)"
          and who.get("named") == "Session ended · 3 turns (stopped by the resident)"
          and who.get("before") == "Session ended · 3 turns (stopped by the Steward)"
          and who.get("after") == "Session ended · 3 turns (stopped by the resident)"
          and who.get("namedSteward") == "Session ended · 3 turns (stopped by the resident)"
          and "steward" not in (who.get("steward") or "").split("Steward")[0],
          f"who={who!r}")


def _section_local_model_hold() -> None:
    """A later segment must not swap onto a local body another being's
    Session is already on. End cleanly, do not swap, and leave the sentence
    where the Sessions page reads it."""
    import io
    import being_config
    import conductor
    import yaml

    print("\n-- one local model: a Session does not swap under another --")
    other_body = "openai-proxy/j3-sess-other"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        beings = root / "beings"
        homes = root / "homes"
        proc = root / "proc"
        for d in (beings, homes, proc):
            d.mkdir()
        me, other = "probe-sess-me", "probe-sess-other"
        for name in (me, other):
            (beings / f"{name}.yaml").write_text(yaml.safe_dump({
                "schema_version": 1, "status": "active", "name": name,
                "agent_id": "agent-" + name,
                "capabilities": {"autonomous_sessions": True}}),
                encoding="utf-8")
            (homes / name / "Memory").mkdir(parents=True)
        spid = 5151
        (proc / str(spid)).mkdir()
        (proc / str(spid) / "cmdline").write_bytes(
            b"\0".join([b"python3", b"/x/scripts/run_session.py",
                        b"--being", other.encode()]) + b"\0")
        (homes / other / "Memory" / "session_control.json").write_text(
            json.dumps({"session_pid": spid, "current_model": S_LLAMA}),
            encoding="utf-8")
        (root / "program.json").write_text(
            json.dumps({"schema_version": 2, "days": {}}), encoding="utf-8")
        swaps: list = []

        def _swap(*a, **k):
            swaps.append(a[2] if len(a) > 2 else k.get("target_model"))

        ctx = {"agent_id": "agent-x", "session_id": "sess-hold",
               "started_at": "2026-10-11T09:00:00+00:00",
               "last_updated": "2026-10-11T08:00:00+00:00"}
        sched = [{"model": S_API, "turns": 1},
                 {"model": other_body, "turns": 1}]
        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", beings),
                    (conductor.oc, "BEINGS_ROOT", homes),
                    (conductor.oc, "PROGRAM_PATH", root / "program.json"),
                    (conductor.oc, "LEASES_DIR", root / "leases"),
                    (conductor.oc, "_PROC_ROOT", proc),
                    (rs, "BEINGS_ROOT", homes),
                    (rs, "stream_turn", lambda *a, **k: ("text", None)),
                    (rs, "_swap_with_failure_marker", _swap),
                    (rs.time, "sleep", lambda *a, **k: None)):
                st.enter_context(mock.patch.object(target, name, value))
            with contextlib.redirect_stdout(io.StringIO()):
                rs.run_session(object(), ctx, me, sched, "opening prompt", False)
            scp = homes / me / "Memory" / "session_control.json"
            final = json.loads(scp.read_text(encoding="utf-8"))
            note = final.get("end_note") or ""
            check("C1 a later segment does not swap onto a different local "
                  "body while another Session is live, and the Sessions page "
                  "can read who and where to stop",
                  swaps == [] and final.get("ended_by") == "local_model_held"
                  and other in note and "Sessions page" in note
                  and "Stop" in note and final.get("turns_used") == 1,
                  f"swaps={swaps} ended={final.get('ended_by')} "
                  f"turns={final.get('turns_used')} note={note!r}")
            same = rs.local_model_hold(me, S_LLAMA)
            api = rs.local_model_hold(me, S_API)
            check("C1 the same local body is allowed, and an API model is "
                  "never held",
                  same is None and api is None, f"same={same!r} api={api!r}")

        # A same-model boundary takes no look. A turn-in-flight hold is
        # waited out; one that clears lets the swap go on; one that does
        # not ends the Session with the sentence. A day hold still ends
        # at the first sight of it.
        def _run_boundary(sched, conflict, *, on_record=None, hold_fn=None):
            looks = {"n": 0}
            slept: list = []
            swaps_here: list = []

            def _look(being, day):
                looks["n"] += 1
                return conflict(looks["n"]) if conflict else None

            def _swap(*a, **k):
                swaps_here.append(a[2] if len(a) > 2 else k.get("target_model"))

            def _sleep(seconds):
                slept.append(seconds)

            @contextlib.contextmanager
            def _lease(*_a, **_k):
                yield

            manifest = {
                "schema_version": 1, "status": "active", "name": me,
                "agent_id": "agent-" + me,
                "capabilities": {"autonomous_sessions": True},
            }
            if on_record:
                manifest["runtime"] = {"model": on_record}
            (beings / f"{me}.yaml").write_text(
                yaml.safe_dump(manifest), encoding="utf-8")
            scp_me = homes / me / "Memory" / "session_control.json"
            if scp_me.is_file():
                scp_me.unlink()
            with contextlib.ExitStack() as st:
                patches = [
                    (being_config, "BEINGS_ROOT", beings),
                    (conductor.oc, "BEINGS_ROOT", homes),
                    (conductor.oc, "PROGRAM_PATH", root / "program.json"),
                    (conductor.oc, "LEASES_DIR", root / "leases"),
                    (conductor.oc, "_PROC_ROOT", proc),
                    (rs, "BEINGS_ROOT", homes),
                    (rs, "stream_turn", lambda *a, **k: ("text", None)),
                    (rs, "_swap_with_failure_marker", _swap),
                    (rs.oc, "turn_lease", _lease),
                    (rs.time, "sleep", _sleep),
                    (conductor, "_local_model_conflict", _look),
                ]
                if hold_fn is not None:
                    patches.append((rs, "local_model_hold", hold_fn))
                for target, name, value in patches:
                    st.enter_context(mock.patch.object(target, name, value))
                with contextlib.redirect_stdout(io.StringIO()):
                    rs.run_session(object(), ctx, me, sched, "opening prompt",
                                   False)
            final_here = json.loads(scp_me.read_text(encoding="utf-8"))
            return final_here, swaps_here, looks["n"], slept

        same_sched = [{"model": S_LLAMA, "turns": 1},
                      {"model": S_LLAMA, "turns": 1}]
        hold_calls = {"n": 0}

        def _counting_hold(*a, **k):
            hold_calls["n"] += 1
            return "should not have looked"

        final_same, swaps_same, _, _ = _run_boundary(
            same_sched, None, on_record=S_LLAMA, hold_fn=_counting_hold)
        # run_session starts after preflight, so this is the boundary swap
        # only. The being is already on that model; the look must not run.
        check("C1 a same-model boundary takes no look",
              hold_calls["n"] == 0 and swaps_same == [S_LLAMA]
              and final_same.get("turns_used") == 2
              and final_same.get("ended_by") == "turn_budget",
              f"looks={hold_calls['n']} swaps={swaps_same} "
              f"ended={final_same.get('ended_by')} "
              f"turns={final_same.get('turns_used')}")
        hold_calls["n"] = 0
        pf_swaps: list = []

        def _pf_swap(*a, **k):
            pf_swaps.append(a[2] if len(a) > 2 else None)

        @contextlib.contextmanager
        def _lease(*_a, **_k):
            yield

        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", beings),
                    (rs, "BEINGS_ROOT", homes),
                    (rs, "_swap_with_failure_marker", _pf_swap),
                    (rs, "local_model_hold", _counting_hold),
                    (rs.oc, "turn_lease", _lease)):
                st.enter_context(mock.patch.object(target, name, value))
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    rs.preflight(object(), me, same_sched, "opening prompt",
                                 False)
            except BaseException:
                pass
        check("C1 preflight takes no look when the being is already on "
              "the first segment's model",
              hold_calls["n"] == 0 and pf_swaps == [S_LLAMA],
              f"looks={hold_calls['n']} swaps={pf_swaps}")

        # Preflight look: the first segment is a different local body, and
        # the hook refuses it. No swap, no turn, and the record does not
        # claim a model the being was never moved to.
        home_model = "ollama/home-body"
        scp_me = homes / me / "Memory" / "session_control.json"
        if scp_me.is_file():
            scp_me.unlink()
        (beings / f"{me}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "name": me,
            "agent_id": "agent-" + me,
            "capabilities": {"autonomous_sessions": True},
            "runtime": {"model": home_model},
        }), encoding="utf-8")
        pf_hold_swaps: list = []
        sentence = (f"{other}'s day is running on another local model "
                    f"({other_body}). Stop that day from the Orchestra.")

        def _refuse_initial(being, model):
            if model == other_body:
                return sentence
            return None

        def _pf_hold_swap(*a, **k):
            pf_hold_swaps.append(a[2] if len(a) > 2 else None)

        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", beings),
                    (rs, "BEINGS_ROOT", homes),
                    (rs, "stream_turn", lambda *a, **k: ("text", None)),
                    (rs, "_swap_with_failure_marker", _pf_hold_swap),
                    (rs, "local_model_hold", _refuse_initial),
                    (rs.oc, "turn_lease", _lease),
                    (rs.time, "sleep", lambda *a, **k: None)):
                st.enter_context(mock.patch.object(target, name, value))
            with contextlib.redirect_stdout(io.StringIO()):
                held_sched = [{"model": other_body, "turns": 1}]
                held_ctx = rs.preflight(
                    object(), me, held_sched, "opening prompt", False,
                    session_id="sess-preflight-hold")
                rs.run_session(object(), held_ctx, me, held_sched,
                               "opening prompt", False)
        scp_me = homes / me / "Memory" / "session_control.json"
        final_pf = json.loads(scp_me.read_text(encoding="utf-8"))
        check("C1 the runner's preflight look refuses a different local "
              "body before any swap or turn, and does not record a model "
              "the being was never moved to",
              pf_hold_swaps == []
              and final_pf.get("ended_by") == "local_model_held"
              and final_pf.get("turns_used") == 0
              and final_pf.get("end_note") == sentence
              and final_pf.get("model") == home_model
              and final_pf.get("current_model") == home_model
              and final_pf.get("model") != other_body,
              f"swaps={pf_hold_swaps} ended={final_pf.get('ended_by')} "
              f"turns={final_pf.get('turns_used')} "
              f"model={final_pf.get('model')!r} "
              f"current={final_pf.get('current_model')!r} "
              f"note={final_pf.get('end_note')!r}")

        def _opening_stop(who):
            def _hold(_being, _model):
                rec = json.loads(scp_me.read_text(encoding="utf-8"))
                rec["stop_requested"] = True
                rec["stop_requested_by"] = who
                scp_me.write_text(json.dumps(rec), encoding="utf-8")
                return sentence
            swaps_here: list = []

            def _swap(*a, **k):
                swaps_here.append(a[2] if len(a) > 2 else None)

            with contextlib.ExitStack() as st:
                for target, name, value in (
                        (being_config, "BEINGS_ROOT", beings),
                        (rs, "BEINGS_ROOT", homes),
                        (rs, "stream_turn", lambda *a, **k: ("text", None)),
                        (rs, "_swap_with_failure_marker", _swap),
                        (rs, "local_model_hold", _hold),
                        (rs.oc, "turn_lease", _lease),
                        (rs.time, "sleep", lambda *a, **k: None)):
                    st.enter_context(mock.patch.object(target, name, value))
                with contextlib.redirect_stdout(io.StringIO()):
                    held_sched = [{"model": other_body, "turns": 1}]
                    held_ctx = rs.preflight(
                        object(), me, held_sched, "opening prompt", False,
                        session_id="sess-preflight-" + who)
                    rs.run_session(object(), held_ctx, me, held_sched,
                                   "opening prompt", False)
            return (json.loads(scp_me.read_text(encoding="utf-8")),
                    swaps_here)

        final_open_steward, swaps_open_steward = _opening_stop("steward")
        check("C1 a Stop by the Steward during the opening hold decides "
              "the label: no swap, no turn, not the hold",
              swaps_open_steward == []
              and final_open_steward.get("ended_by") == "steward"
              and final_open_steward.get("ended_by") != "local_model_held"
              and final_open_steward.get("turns_used") == 0
              and final_open_steward.get("model") == home_model
              and not final_open_steward.get("end_note"),
              f"swaps={swaps_open_steward} "
              f"ended={final_open_steward.get('ended_by')} "
              f"turns={final_open_steward.get('turns_used')} "
              f"model={final_open_steward.get('model')!r} "
              f"note={final_open_steward.get('end_note')!r}")
        final_open_resident, swaps_open_resident = _opening_stop(me)
        check("C1 a Stop by the resident during the opening hold decides "
              "the label the same way",
              swaps_open_resident == []
              and final_open_resident.get("ended_by") == "resident"
              and final_open_resident.get("turns_used") == 0,
              f"swaps={swaps_open_resident} "
              f"ended={final_open_resident.get('ended_by')} "
              f"turns={final_open_resident.get('turns_used')}")

        # The other turn ends, so the opening look returns clear — after
        # Stop was already recorded. That must still end the Session, with
        # no swap and no turn. A client that can finish the anchor patch
        # is here so a missed check is a failed assertion, not a crash.
        class _Anchor:
            def __init__(self):
                self.value = "old"
                self.read_only = False

            def retrieve(self, *_a, **_k):
                return self

            def update(self, *_a, value=None, **_k):
                self.value = value
                return self

        class _ClearClient:
            def __init__(self):
                self.agents = types.SimpleNamespace(blocks=_Anchor())

        def _cleared_stop(who, *, fail=False):
            if scp_me.is_file():
                scp_me.unlink()
            turns_here: list = []

            def _hold(_being, _model):
                rec = json.loads(scp_me.read_text(encoding="utf-8"))
                rec["stop_requested"] = True
                rec["stop_requested_by"] = who
                scp_me.write_text(json.dumps(rec), encoding="utf-8")
                if fail:
                    raise RuntimeError("opening look failed")
                return None

            swaps_here: list = []

            def _swap(*a, **k):
                swaps_here.append(a[2] if len(a) > 2 else None)

            def _turn(*a, **k):
                turns_here.append(a)
                return ("text", None)

            with contextlib.ExitStack() as st:
                for target, name, value in (
                        (being_config, "BEINGS_ROOT", beings),
                        (rs, "BEINGS_ROOT", homes),
                        (rs, "stream_turn", _turn),
                        (rs, "_swap_with_failure_marker", _swap),
                        (rs, "local_model_hold", _hold),
                        (rs.oc, "turn_lease", _lease),
                        (rs.time, "sleep", lambda *a, **k: None)):
                    st.enter_context(mock.patch.object(target, name, value))
                with contextlib.redirect_stdout(io.StringIO()):
                    held_sched = [{"model": other_body, "turns": 1}]
                    held_ctx = rs.preflight(
                        _ClearClient(), me, held_sched, "opening prompt",
                        False, session_id="sess-cleared-" + who)
                    rs.run_session(_ClearClient(), held_ctx, me, held_sched,
                                   "opening prompt", False)
            return (json.loads(scp_me.read_text(encoding="utf-8")),
                    swaps_here, turns_here)

        for who, label in (("steward", "Steward"), (me, "resident")):
            final_clear_stop, swaps_clear_stop, turns_clear_stop = (
                _cleared_stop(who))
            expect = "steward" if who == "steward" else "resident"
            check(f"C1 a Stop by the {label} during the opening wait still "
                  "wins when that wait clears: no swap, no turn",
                  swaps_clear_stop == [] and turns_clear_stop == []
                  and final_clear_stop.get("ended_by") == expect
                  and final_clear_stop.get("ended_by") != "error"
                  and final_clear_stop.get("turns_used") == 0
                  and final_clear_stop.get("model") == home_model
                  and not final_clear_stop.get("end_note"),
                  f"swaps={swaps_clear_stop} turns={len(turns_clear_stop)} "
                  f"ended={final_clear_stop.get('ended_by')} "
                  f"used={final_clear_stop.get('turns_used')} "
                  f"model={final_clear_stop.get('model')!r} "
                  f"note={final_clear_stop.get('end_note')!r}")

        final_fail_stop, swaps_fail_stop, turns_fail_stop = _cleared_stop(
            "steward", fail=True)
        check("C1 an opening look that fails after a recorded Stop ends as "
              "the Steward's stop, not an error",
              swaps_fail_stop == [] and turns_fail_stop == []
              and final_fail_stop.get("ended_by") == "steward"
              and final_fail_stop.get("turns_used") == 0,
              f"swaps={swaps_fail_stop} "
              f"ended={final_fail_stop.get('ended_by')} "
              f"used={final_fail_stop.get('turns_used')}")

        # The opening turn itself fails after Stop was recorded during it.
        if scp_me.is_file():
            scp_me.unlink()
        (beings / f"{me}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "name": me,
            "agent_id": "agent-" + me,
            "capabilities": {"autonomous_sessions": True},
            "runtime": {"model": home_model},
        }), encoding="utf-8")

        def _turn_then_stop(*_a, **_k):
            rec = json.loads(scp_me.read_text(encoding="utf-8"))
            rec["stop_requested"] = True
            rec["stop_requested_by"] = me
            scp_me.write_text(json.dumps(rec), encoding="utf-8")
            raise RuntimeError("opening turn failed")

        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", beings),
                    (rs, "BEINGS_ROOT", homes),
                    (rs, "stream_turn", _turn_then_stop),
                    (rs, "_swap_with_failure_marker", lambda *_a, **_k: None),
                    (rs, "local_model_hold", lambda *_a, **_k: None),
                    (rs.oc, "turn_lease", _lease),
                    (rs.time, "sleep", lambda *a, **k: None)):
                st.enter_context(mock.patch.object(target, name, value))
            with contextlib.redirect_stdout(io.StringIO()):
                same = [{"model": home_model, "turns": 1}]
                ctx_err = rs.preflight(
                    _ClearClient(), me, same, "opening prompt", False,
                    session_id="sess-open-error")
                rs.run_session(_ClearClient(), ctx_err, me, same,
                               "opening prompt", False)
        final_err = json.loads(scp_me.read_text(encoding="utf-8"))
        check("C1 an opening turn that fails after a recorded Stop is the "
              "resident's stop, not an error",
              final_err.get("ended_by") == "resident"
              and final_err.get("ended_by") != "error"
              and final_err.get("turns_used") == 0,
              f"ended={final_err.get('ended_by')} "
              f"used={final_err.get('turns_used')}")

        diff_sched = [{"model": S_LLAMA, "turns": 1},
                      {"model": other_body, "turns": 1}]

        def _clears(n):
            if n < 3:
                return {"other": other, "model": "openai-proxy/z", "how": "turn"}
            return None

        final_clear, swaps_clear, n_clear, slept_clear = _run_boundary(
            diff_sched, _clears, on_record=S_LLAMA)
        check("C1 a turn hold that clears is waited out, then the swap "
              "goes on — the Session does not end at the first sight of it",
              n_clear >= 2 and other_body in swaps_clear
              and final_clear.get("ended_by") == "turn_budget"
              and final_clear.get("turns_used") == 2
              and any(s >= 20 for s in slept_clear),
              f"looks={n_clear} swaps={swaps_clear} "
              f"ended={final_clear.get('ended_by')} "
              f"turns={final_clear.get('turns_used')} slept={slept_clear}")

        # A Stop pressed while the runner waits on another being's turn is
        # honoured before the swap and the turn it would lead to (Kimi's
        # confirm review, finding 1).
        def _clears_after_stop(n):
            if n < 3:
                if n == 2:
                    scp_stop = homes / me / "Memory" / "session_control.json"
                    rec = json.loads(scp_stop.read_text(encoding="utf-8"))
                    rec["stop_requested"] = True
                    scp_stop.write_text(json.dumps(rec), encoding="utf-8")
                return {"other": other, "model": "openai-proxy/z", "how": "turn"}
            return None

        final_stop, swaps_stop, _n_stop, _slept_stop = _run_boundary(
            diff_sched, _clears_after_stop, on_record=S_LLAMA)
        check("C1 a Stop pressed during the wait ends the Session before "
              "the swap and before another turn",
              other_body not in swaps_stop
              and final_stop.get("ended_by") == "resident"
              and final_stop.get("turns_used") == 1,
              f"swaps={swaps_stop} ended={final_stop.get('ended_by')} "
              f"turns={final_stop.get('turns_used')}")

        def _hold_and_steward(n):
            if n == 1:
                scp_both = homes / me / "Memory" / "session_control.json"
                rec = json.loads(scp_both.read_text(encoding="utf-8"))
                rec["stop_requested"] = True
                rec["stop_requested_by"] = "steward"
                scp_both.write_text(json.dumps(rec), encoding="utf-8")
            return {"other": other, "model": "openai-proxy/z", "how": "turn"}

        final_both, swaps_both, n_both, _slept_both = _run_boundary(
            diff_sched, _hold_and_steward, on_record=S_LLAMA)
        check("C1 a Stop by the Steward during the wait decides the label "
              "even when a hold also fires",
              n_both >= 1 and other_body not in swaps_both
              and final_both.get("ended_by") == "steward"
              and final_both.get("ended_by") != "local_model_held"
              and final_both.get("turns_used") == 1,
              f"looks={n_both} swaps={swaps_both} "
              f"ended={final_both.get('ended_by')} "
              f"turns={final_both.get('turns_used')}")

        who_path = homes / me / "Memory" / "who.json"
        who_path.write_text(json.dumps({
            "stop_requested": True, "stop_requested_by": me}), encoding="utf-8")
        missing = homes / me / "Memory" / "missing.json"
        missing.write_text("{}", encoding="utf-8")
        check("C1 a stop by the resident stays resident, and a record "
              "without the field does too",
              rs.ended_by_for_stop(who_path) == "resident"
              and rs.ended_by_for_stop(missing) == "resident"
              and rs.ended_by_for_stop(homes / "no-such.json") == "resident",
              f"named={rs.ended_by_for_stop(who_path)} "
              f"missing={rs.ended_by_for_stop(missing)}")

        def _never(_n):
            return {"other": other, "model": "openai-proxy/z", "how": "turn"}

        final_never, swaps_never, n_never, slept_never = _run_boundary(
            diff_sched, _never, on_record=S_LLAMA)
        note_never = final_never.get("end_note") or ""
        check("C1 a turn hold that never clears ends the Session with the "
              "sentence, after more than one look",
              n_never >= 2 and n_never <= rs._TURN_HOLD_TRIES
              and other_body not in swaps_never
              and final_never.get("ended_by") == "local_model_held"
              and other in note_never and "mid-turn" in note_never
              and any(s >= 20 for s in slept_never),
              f"looks={n_never} swaps={swaps_never} "
              f"ended={final_never.get('ended_by')} note={note_never!r} "
              f"slept={slept_never}")

        def _day(_n):
            return {"other": other, "model": "openai-proxy/z", "how": "day"}

        final_day, swaps_day, n_day, slept_day = _run_boundary(
            diff_sched, _day, on_record=S_LLAMA)
        check("C1 a live day on a different local body still ends the "
              "Session at the first sight of it",
              n_day == 1 and other_body not in swaps_day
              and final_day.get("ended_by") == "local_model_held"
              and not any(s >= 20 for s in slept_day),
              f"looks={n_day} swaps={swaps_day} "
              f"ended={final_day.get('ended_by')} slept={slept_day}")

        page = (HERE.parent / "hearth-sessions.html").read_text(encoding="utf-8")
        check("C1 the Sessions page shows that sentence when the Session "
              "has ended",
              "s.end_note" in page and "phase === 'ended'" in page
              and "This Session ended early, before segment " in page
              and "It can be started again once the other one is stopped."
                  in page
              and "local_model_held: 'ended early'" in page,
              "end banner wording missing")
        _check_end_banner(page)
        _check_launch_clears_end_note()


def _section_stop_after_end() -> None:
    """A Stop after the Session has ended must not rewrite the record.
    The route's success answer is still {"ok": True} — that is what it
    returns today when there is nothing further to do."""
    import being_config
    import server
    from fastapi.testclient import TestClient

    print("\n-- a Stop after the end leaves the record alone --")
    being = "probe-sess-ended"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home = root / being
        mem = home / "Memory"
        mem.mkdir(parents=True)
        scp = mem / "session_control.json"
        record = {
            "session_id": "sess-ended",
            "being": being,
            "ended_at": "2026-10-11T12:05:00+00:00",
            "ended_by": "resident",
            "stop_requested": False,
            "stop_requested_by": None,
            "stop_requested_at": None,
        }
        scp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        before = scp.read_bytes()
        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
                mock.patch.object(server.being_config, "BEINGS_ROOT", root):
            client = TestClient(server.app, raise_server_exceptions=False)
            late = client.post("/api/session/stop", json={
                "being": being, "requested_by": "steward",
                "reason": "stale page"})
        after = scp.read_bytes()
        check("C1 a Stop after the Session has ended leaves the record "
              "byte-identical and answers as a stop with nothing to do",
              late.status_code == 200 and late.json() == {"ok": True}
              and after == before,
              f"status={late.status_code} body={late.text[:200]} "
              f"same={after == before}")
        live = {
            "session_id": "sess-live",
            "being": being,
            "ended_at": None,
            "ended_by": None,
            "stop_requested": False,
        }
        scp.write_text(json.dumps(live), encoding="utf-8")
        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
                mock.patch.object(server.being_config, "BEINGS_ROOT", root):
            client = TestClient(server.app, raise_server_exceptions=False)
            still = client.post("/api/session/stop", json={
                "being": being, "requested_by": "steward", "reason": "now"})
        written = json.loads(scp.read_text(encoding="utf-8"))
        check("C1 a Stop while the Session has not ended is still recorded",
              still.status_code == 200 and still.json() == {"ok": True}
              and written.get("stop_requested") is True
              and written.get("stop_requested_by") == "steward",
              f"status={still.status_code} written={written}")


def _section_stop_before_b3() -> None:
    """A previous Session has ended. Start publishes the new one, and a
    Stop pressed before the runner's first write must be kept. The runner
    then ends at its first Stop check, as that requester."""
    import io
    import yaml
    import being_config
    import server
    from fastapi.testclient import TestClient

    print("\n-- a Stop pressed right after Start is kept --")
    being = "probe-sess-gap"
    model = "ollama/qwen3:32b"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        home = root / being
        mem = home / "Memory"
        mem.mkdir(parents=True)
        (root / f"{being}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "name": being,
            "agent_id": "agent-" + being,
            "capabilities": {"autonomous_sessions": True},
            "runtime": {"model": model},
        }), encoding="utf-8")
        scp = mem / "session_control.json"
        scp.write_text(json.dumps({
            "session_id": "sess-ended",
            "being": being,
            "ended_at": "2026-10-11T12:05:00+00:00",
            "ended_by": "resident",
            "end_note": "the previous one",
            "stop_requested": False,
            "stop_requested_by": None,
            "stop_requested_at": None,
        }) + "\n", encoding="utf-8")

        class _Stdin:
            def write(self, data):
                return len(data)

            def close(self):
                return None

        class _Proc:
            pid = 424242
            stdin = _Stdin()

        swaps: list = []
        turns: list = []

        def _swap(*a, **k):
            swaps.append(a[2] if len(a) > 2 else None)

        def _turn(*a, **k):
            turns.append(a)
            return ("text", None)

        @contextlib.contextmanager
        def _lease(*_a, **_k):
            yield

        class _Anchor:
            value = "old"
            read_only = False

            def retrieve(self, *_a, **_k):
                return self

            def update(self, *_a, value=None, **_k):
                self.value = value
                return self

        client_letta = types.SimpleNamespace(
            agents=types.SimpleNamespace(blocks=_Anchor()))

        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
                mock.patch.object(server.being_config, "BEINGS_ROOT", root), \
                mock.patch.object(server.subprocess, "Popen",
                                  lambda *a, **k: _Proc()), \
                mock.patch.object(server.oc, "lease_busy", lambda _b: False), \
                mock.patch.object(server, "_turn_unresolved_now",
                                  lambda _b: False), \
                mock.patch.object(server, "_session_schedule_hold",
                                  lambda *a, **k: None), \
                mock.patch.object(server, "_session_model_down_words",
                                  lambda *_a, **_k: None), \
                mock.patch.object(server, "_session_model_loading_words",
                                  lambda *_a, **_k: None):
            http = TestClient(server.app, raise_server_exceptions=False)
            started = http.post("/api/session/start", json={
                "being": being,
                "schedule": [{"model": model, "turns": 1}],
                "opening_prompt": "opening prompt",
            })
        published = json.loads(scp.read_text(encoding="utf-8"))
        check("C1 Start of a previously ended Session clears the end, "
              "under the same publication",
              started.status_code == 200 and started.json().get("ok") is True
              and published.get("ended_at") is None
              and published.get("ended_by") is None
              and published.get("end_note") is None
              and published.get("session_id")
              and published.get("session_id") != "sess-ended"
              and published.get("stop_requested") is False,
              f"status={started.status_code} body={started.text[:200]} "
              f"ended_at={published.get('ended_at')!r}")
        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
                mock.patch.object(server.being_config, "BEINGS_ROOT", root):
            http = TestClient(server.app, raise_server_exceptions=False)
            stopped = http.post("/api/session/stop", json={
                "being": being, "requested_by": "steward",
                "reason": "right after start"})
        after_stop = json.loads(scp.read_text(encoding="utf-8"))
        check("C1 a Stop pressed before the runner's first write is recorded",
              stopped.status_code == 200 and stopped.json() == {"ok": True}
              and after_stop.get("stop_requested") is True
              and after_stop.get("stop_requested_by") == "steward"
              and after_stop.get("ended_at") is None,
              f"status={stopped.status_code} body={stopped.text[:200]} "
              f"record={after_stop}")
        sid = after_stop.get("session_id")
        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", root),
                    (rs, "BEINGS_ROOT", root),
                    (rs, "stream_turn", _turn),
                    (rs, "_swap_with_failure_marker", _swap),
                    (rs, "local_model_hold", lambda *_a, **_k: None),
                    (rs.oc, "turn_lease", _lease),
                    (rs.time, "sleep", lambda *_a, **_k: None)):
                st.enter_context(mock.patch.object(target, name, value))
            with contextlib.redirect_stdout(io.StringIO()):
                ctx = rs.preflight(
                    client_letta, being, [{"model": model, "turns": 1}],
                    "opening prompt", False, session_id=sid)
                rs.run_session(
                    client_letta, ctx, being, [{"model": model, "turns": 1}],
                    "opening prompt", False)
        final = json.loads(scp.read_text(encoding="utf-8"))
        check("C1 the runner ends at its first Stop check, as the requester",
              swaps == [] and turns == []
              and final.get("ended_by") == "steward"
              and final.get("turns_used") == 0
              and final.get("stop_requested_by") == "steward",
              f"swaps={swaps} turns={len(turns)} "
              f"ended={final.get('ended_by')} used={final.get('turns_used')} "
              f"by={final.get('stop_requested_by')!r}")


def _section_previous_end_anchor() -> None:
    """A Start after a finished Session must name that end in the anchor.
    The launch still clears the end marks. A first Session still says there
    was none."""
    import datetime as dt
    import io
    import yaml
    import being_config
    import server
    from fastapi.testclient import TestClient

    print("\n-- a Start keeps when the last Session ended --")
    model = "ollama/qwen3:32b"
    prev = "2026-10-10T12:00:00+00:00"
    frozen = dt.datetime(2026, 10, 11, 15, 30, tzinfo=dt.timezone.utc)
    elapsed = "1 day 3 hours 30 minutes"

    class _Stdin:
        def write(self, data):
            return len(data)

        def close(self):
            return None

    class _Proc:
        pid = 424242
        stdin = _Stdin()

    class _Anchor:
        def __init__(self):
            self.value = "old"
            self.read_only = False

        def retrieve(self, *_a, **_k):
            return self

        def update(self, *_a, value=None, **_k):
            self.value = value
            return self

    @contextlib.contextmanager
    def _lease(*_a, **_k):
        yield

    def _home(root, being, record):
        mem = root / being / "Memory"
        mem.mkdir(parents=True)
        (root / f"{being}.yaml").write_text(yaml.safe_dump({
            "schema_version": 1, "status": "active", "name": being,
            "agent_id": "agent-" + being,
            "capabilities": {"autonomous_sessions": True},
            "runtime": {"model": model},
        }), encoding="utf-8")
        scp = mem / "session_control.json"
        if record is not None:
            scp.write_text(json.dumps(record) + "\n", encoding="utf-8")
        return scp

    def _start(root, being):
        with mock.patch.object(being_config, "BEINGS_ROOT", root), \
                mock.patch.object(server.being_config, "BEINGS_ROOT", root), \
                mock.patch.object(server.subprocess, "Popen",
                                  lambda *a, **k: _Proc()), \
                mock.patch.object(server.oc, "lease_busy", lambda _b: False), \
                mock.patch.object(server, "_turn_unresolved_now",
                                  lambda _b: False), \
                mock.patch.object(server, "_session_schedule_hold",
                                  lambda *a, **k: None), \
                mock.patch.object(server, "_session_model_down_words",
                                  lambda *_a, **_k: None), \
                mock.patch.object(server, "_session_model_loading_words",
                                  lambda *_a, **_k: None):
            http = TestClient(server.app, raise_server_exceptions=False)
            started = http.post("/api/session/start", json={
                "being": being,
                "schedule": [{"model": model, "turns": 1}],
                "opening_prompt": "opening prompt",
            })
        return started

    def _through_b5(root, being, sid, anchor, between=None):
        client = types.SimpleNamespace(
            agents=types.SimpleNamespace(blocks=anchor))
        pending = [between] if between is not None else []

        def _on_record(_b):
            # Runs once, after the runner has read the record (B2) and
            # before it writes its own state (B3).
            if pending:
                pending.pop()()
            return model
        with contextlib.ExitStack() as st:
            for target, name, value in (
                    (being_config, "BEINGS_ROOT", root),
                    (rs, "BEINGS_ROOT", root),
                    (rs, "_model_on_record", _on_record),
                    (rs, "_swap_with_failure_marker", lambda *a, **k: None),
                    (rs, "local_model_hold", lambda *_a, **_k: None),
                    (rs.oc, "turn_lease", _lease),
                    (rs, "utc_now", lambda: frozen),
                    (rs.time, "sleep", lambda *_a, **_k: None)):
                st.enter_context(mock.patch.object(target, name, value))
            with contextlib.redirect_stdout(io.StringIO()):
                rs.preflight(
                    client, being, [{"model": model, "turns": 1}],
                    "opening prompt", False, session_id=sid)
        return anchor.value or ""

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        being = "probe-sess-anchor"
        scp = _home(root, being, {
            "session_id": "sess-ended",
            "being": being,
            "ended_at": prev,
            "ended_by": "resident",
            "end_note": "the previous one",
            "stop_requested": False,
        })
        started = _start(root, being)
        try:
            published = json.loads(scp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            published = {}
        check("C1 Start of a finished Session keeps the previous end in its "
              "own field and still clears the end marks",
              started.status_code == 200 and started.json().get("ok") is True
              and published.get("previous_ended_at") == prev
              and published.get("ended_at") is None
              and published.get("ended_by") is None
              and published.get("end_note") is None,
              f"status={started.status_code} body={started.text[:200]} "
              f"previous={published.get('previous_ended_at')!r} "
              f"ended_at={published.get('ended_at')!r}")
        anchor = _Anchor()
        text = _through_b5(root, being, published.get("session_id"), anchor)
        lines = text.splitlines()
        check("C1 the anchor names the previous end and the elapsed span",
              f"Last session ended: {prev}" in lines
              and f"Elapsed since last session: {elapsed}" in lines
              and "no previous session" not in text
              and "first session" not in text,
              f"anchor={text!r}")

        first = "probe-sess-first"
        scp_first = _home(root, first, None)
        started_first = _start(root, first)
        try:
            published_first = json.loads(scp_first.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            published_first = {}
        anchor_first = _Anchor()
        text_first = _through_b5(
            root, first, published_first.get("session_id"), anchor_first)
        check("C1 a first Session still says there was no previous one",
              started_first.status_code == 200
              and published_first.get("previous_ended_at") in (None,)
              and published_first.get("ended_at") is None
              and "Last session ended: no previous session" in text_first
              and "Elapsed since last session: first session" in text_first,
              f"status={started_first.status_code} "
              f"previous={published_first.get('previous_ended_at')!r} "
              f"anchor={text_first!r}")

        # The runner is started before the launch is published. If it reads
        # the record first, that record is still the last Session's own:
        # its ended_at is the latest end, and its previous_ended_at is the
        # end before that. The launch is published before the runner writes.
        early = "probe-sess-early"
        older = "2026-10-09T08:00:00+00:00"
        before = {
            "session_id": "sess-ended",
            "being": early,
            "previous_ended_at": older,
            "ended_at": prev,
            "ended_by": "resident",
            "end_note": "the previous one",
            "stop_requested": False,
        }
        scp_early = _home(root, early, before)
        started_early = _start(root, early)
        published_text = scp_early.read_text(encoding="utf-8")
        try:
            published_early = json.loads(published_text)
        except json.JSONDecodeError:
            published_early = {}
        scp_early.write_text(json.dumps(before) + "\n", encoding="utf-8")
        anchor_early = _Anchor()
        text_early = _through_b5(
            root, early, published_early.get("session_id"), anchor_early,
            between=lambda: scp_early.write_text(
                published_text, encoding="utf-8"))
        lines_early = text_early.splitlines()
        check("C1 a runner that reads before its launch is published still "
              "names the latest end, not the one before it",
              started_early.status_code == 200
              and published_early.get("previous_ended_at") == prev
              and f"Last session ended: {prev}" in lines_early
              and f"Elapsed since last session: {elapsed}" in lines_early
              and older not in text_early,
              f"status={started_early.status_code} "
              f"previous={published_early.get('previous_ended_at')!r} "
              f"anchor={text_early!r}")

        # A Start whose runner stopped before writing anything: the launch
        # was published (end marks cleared, the last end kept), and nothing
        # else was written. The next Start must still name that last end,
        # whether its runner reads after the new launch is published or
        # before it.
        dead_record = {
            "session_id": "sess-never-ran",
            "being": "",
            "previous_ended_at": prev,
            "ended_at": None,
            "ended_by": None,
            "end_note": None,
            "stop_requested": False,
        }
        dead = "probe-sess-dead"
        scp_dead = _home(root, dead, dict(dead_record, being=dead))
        started_dead = _start(root, dead)
        try:
            published_dead = json.loads(scp_dead.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            published_dead = {}
        anchor_dead = _Anchor()
        text_dead = _through_b5(
            root, dead, published_dead.get("session_id"), anchor_dead)
        check("C1 a Start after one whose runner never wrote keeps the "
              "last known end",
              started_dead.status_code == 200
              and published_dead.get("previous_ended_at") == prev
              and f"Last session ended: {prev}" in text_dead.splitlines()
              and "no previous session" not in text_dead,
              f"status={started_dead.status_code} "
              f"previous={published_dead.get('previous_ended_at')!r} "
              f"anchor={text_dead!r}")

        dead_early = "probe-sess-dead-early"
        before_dead = dict(dead_record, being=dead_early)
        scp_de = _home(root, dead_early, before_dead)
        started_de = _start(root, dead_early)
        published_de_text = scp_de.read_text(encoding="utf-8")
        try:
            published_de = json.loads(published_de_text)
        except json.JSONDecodeError:
            published_de = {}
        scp_de.write_text(json.dumps(before_dead) + "\n", encoding="utf-8")
        anchor_de = _Anchor()
        text_de = _through_b5(
            root, dead_early, published_de.get("session_id"), anchor_de,
            between=lambda: scp_de.write_text(
                published_de_text, encoding="utf-8"))
        check("C1 the same, when the runner reads before its launch is "
              "published",
              started_de.status_code == 200
              and f"Last session ended: {prev}" in text_de.splitlines()
              and "no previous session" not in text_de,
              f"status={started_de.status_code} anchor={text_de!r}")


if __name__ == "__main__":
    raise SystemExit(main())
