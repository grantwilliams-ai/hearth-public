#!/usr/bin/env python3
"""Offline unit tests for the inner-step cap + token-budget wind-down.

NO Letta, NO real beings/ writes — and, with TWO deliberate READ-ONLY
exceptions, no real /mnt/vault: a FakeClient stands in for the Letta
streaming API (recording every messages.create kwarg), and every orchestra
control-plane path (ledger/leases/halt/...) is redirected to a tempdir.

The two exceptions, disclosed rather than pretended away [HR-013]:
  * the REAL_BEINGS containment assert (a safety check that test paths never
    landed under the live tree);
  * B4 reads the DEPLOYED price table at oc.PRICES_PATH — a money fence must
    read what the running system reads, never a stub (an unpriced handle
    means estimate_cost 0.0 and the daily cost ceiling can never fire). On a
    machine WITHOUT /mnt/vault/orchestra a B4 failure therefore means
    "deployment parity absent here", not a source regression.

Run:
    .venv/bin/python scripts/test_orchestra_caps.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.append(str(Path(__file__).resolve().parents[1] / "probes" / "fixtures"))
import hermetic_guard  # noqa: E402,F401 — first: private store, live house fenced off

HERE = Path(__file__).resolve().parent  # scripts/
sys.path.insert(0, str(HERE))

import orchestra_common as oc      # noqa: E402
import turn_lease                  # noqa: E402  (lease module owns LEASES_DIR)
import runtime_world as world      # noqa: E402
import day_runtime as dr           # noqa: E402
import being_config                # noqa: E402

REAL_BEINGS = Path("/mnt/vault/beings")
# B4 audits the REAL price table (read-only, like REAL_BEINGS above). Captured at
# import, BEFORE _redirect_orchestra repoints oc.PRICES_PATH at a tempdir: a money
# fence must read what the running system reads, never a stub.
LIVE_PRICES_PATH = oc.PRICES_PATH
# The hermetic guard refuses every read in the live house; this one file is the
# disclosed exception [HR-013] and is named to it (reading only — never a write).
hermetic_guard.allow_live_read(LIVE_PRICES_PATH)
results: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ── a FakeClient that records every create() kwarg and scripts the stream ────-
class FakeStream:
    def __init__(self, events):
        self._events = events

    def __enter__(self):
        return iter(self._events)

    def __exit__(self, *exc):
        return False


class _Messages:
    def __init__(self, parent):
        self.parent = parent

    def create(self, **kwargs):
        self.parent.create_calls.append(kwargs)
        return FakeStream(self.parent._events_for_turn())


class _Agents:
    def __init__(self, parent):
        self.parent = parent
        self.messages = _Messages(parent)

    def retrieve(self, agent_id=None):
        return NS(llm_config=NS(handle=self.parent.model,
                                model=self.parent.model,
                                max_reasoning_tokens=1024))

    def update(self, **kwargs):
        return None


class FakeClient:
    """Records messages.create kwargs; each turn emits a usage_statistics event
    with `tokens_per_turn` total tokens, plus any scripted tool calls for that
    turn index (default: none — the model never ends, so the runner must)."""
    def __init__(self, model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=0,
                 tool_calls_by_turn=None, step_count=None, emit_usage=True):
        self.model = model
        self.tokens_per_turn = tokens_per_turn
        self.tool_calls_by_turn = tool_calls_by_turn or {}
        self.step_count = step_count
        self.emit_usage = emit_usage      # False -> stream carries no usage_statistics
        self.create_calls: list[dict] = []
        self._turn = 0
        self.agents = _Agents(self)

    def _events_for_turn(self):
        idx = self._turn
        self._turn += 1
        events = []
        for (name, args_json) in self.tool_calls_by_turn.get(idx, []):
            events.append(NS(message_type="tool_call_message",
                             tool_call=NS(name=name, arguments=args_json,
                                          tool_call_id=f"call_{idx}")))
        # A real Letta turn ends with the run's own stop event (then usage).
        # OCT-02: only that event settles the turn's dispatch receipt; a stream
        # that just ends leaves the being refused until the run is reconciled.
        events.append(NS(message_type="stop_reason", stop_reason="end_turn"))
        if self.emit_usage:
            half = self.tokens_per_turn // 2
            events.append(NS(message_type="usage_statistics",
                             prompt_tokens=half,
                             completion_tokens=self.tokens_per_turn - half,
                             total_tokens=self.tokens_per_turn,
                             step_count=self.step_count))
        return events


def _redirect_orchestra(tmp: Path) -> None:
    """Point every control-plane path at a tempdir so the test is hermetic."""
    oc.ORCHESTRA_ROOT = tmp
    oc.LEDGER_DIR = tmp / "ledger"
    oc.LEASES_DIR = tmp / "leases"
    # The lease functions read turn_lease.LEASES_DIR (the lease module owns it
    # now); redirect it too so the flock stays inside the tempdir (hermetic).
    turn_lease.LEASES_DIR = tmp / "leases"
    oc.FLOOR_DIR = tmp / "floor"
    oc.PAUSES_DIR = tmp / "pauses"
    oc.COMMANDS_DIR = tmp / "commands"
    oc.PROCESSED_DIR = tmp / "commands" / "processed"
    # The warnings ledger (INN-01) reads $HEARTH_WARNINGS_DIR LAZILY and does NOT
    # derive from oc.ORCHESTRA_ROOT — so redirect it here too, in the ONE place
    # that redirects the control plane (GPT-NEW-017 principle). Without this a
    # day_usage_absent / publish_status note fired inside run_day would land in the
    # live /mnt/vault/orchestra/warnings tree (the source of the 12 synthetic
    # `probe_wd` counts, 2026-07-15). note() self-creates the dir; the offline-suite
    # wrapper still sets this globally as a backstop.
    os.environ["HEARTH_WARNINGS_DIR"] = str(tmp / "warnings")
    oc.HALT_PATH = tmp / "HALT"
    oc.PRICES_PATH = tmp / "prices.json"
    oc.STATE_PATH = tmp / "state.json"
    oc.PROGRAM_PATH = tmp / "program.json"
    oc.ensure_dirs()


def _stub_being(agent_id="agent-fake", archived=False, cap=True) -> dict:
    saved = {"load": being_config.load,
             "capability": being_config.capability,
             "agent_id_for": being_config.agent_id_for}
    being_config.load = lambda b: {"agent_id": agent_id,
                                   "status": "archived" if archived else "active"}
    being_config.capability = lambda b, name, default=False: cap
    being_config.agent_id_for = lambda b: agent_id
    return saved


def _restore_being(saved: dict) -> None:
    being_config.load = saved["load"]
    being_config.capability = saved["capability"]
    being_config.agent_id_for = saved["agent_id_for"]


def main() -> int:
    # ===== A. schema validation accepts/réjects the new fields =====
    good = {"schema_version": 2, "timezone": "UTC", "armed": False,
            "days": {"hearth-probe-x": {"enabled": True, "wake": "09:00",
                                        "model": "ollama/qwen3-vl:30b-a3b-instruct",
                                        "inner_step_cap": 6,
                                        "daily_token_budget": 600000}}}
    check("A validate_program: new fields valid → []",
          oc.validate_program(good) == [], str(oc.validate_program(good)))

    bad = {"schema_version": 2, "days": {"hearth-probe-y": {
        "model": "ollama/qwen3-vl:30b-a3b-instruct",
        "inner_step_cap": 0,            # not positive
        "daily_token_budget": -5}}}     # not positive
    be = oc.validate_program(bad)
    check("A validate_program: bad cap/budget → errors",
          any("inner_step_cap" in e for e in be)
          and any("daily_token_budget" in e for e in be), f"{be}")

    null_budget = {"schema_version": 2, "days": {"hearth-probe-z": {
        "model": "ollama/qwen3-vl:30b-a3b-instruct", "daily_token_budget": None}}}
    check("A validate_program: token budget null allowed → []",
          oc.validate_program(null_budget) == [],
          str(oc.validate_program(null_budget)))

    # BUG-13: NaN / Infinity / negative cost ceiling must be rejected — they
    # would persist (json.dump allows NaN), permanently disarm the hard-$ brake
    # (every comparison against NaN is False), and 500 GET /state|/program.
    for _bad_ceiling in (float("nan"), float("inf"), float("-inf"), -1.0):
        _p = {"schema_version": 2, "days": {"hearth-probe-c": {
            "model": "ollama/qwen3-vl:30b-a3b-instruct", "daily_cost_ceiling_usd": _bad_ceiling}}}
        _e = oc.validate_program(_p)
        check(f"A validate_program: cost ceiling {_bad_ceiling!r} rejected (BUG-13)",
              any("daily_cost_ceiling_usd" in e for e in _e), f"{_bad_ceiling!r} -> {_e}")
    _ok_ceiling = {"schema_version": 2, "days": {"hearth-probe-c2": {
        "model": "ollama/qwen3-vl:30b-a3b-instruct", "daily_cost_ceiling_usd": 2.5}}}
    check("A validate_program: finite non-negative ceiling allowed (BUG-13)",
          oc.validate_program(_ok_ceiling) == [], str(oc.validate_program(_ok_ceiling)))

    # P3-num: an integer too large for a float is valid JSON (10**400 is 401
    # digits), and math.isfinite raises OverflowError on it instead of
    # answering — out of _is_number, out of validate_program, and so out of
    # the day-plan save as a 500. It is not a usable ceiling: refused with the
    # field's own sentence, like NaN. A bool is not a number either (True
    # would read as $1).
    def _is_num(v):
        try:
            return oc._is_number(v)
        except Exception as ex:  # noqa: BLE001 — the regression raised here
            return f"raised {type(ex).__name__}"

    _not_numbers = {"10**400": 10 ** 400, "-(10**400)": -(10 ** 400),
                    "10**309 (just past a float)": 10 ** 309,
                    "True": True, "False": False, "nan": float("nan"),
                    "inf": float("inf"), "-inf": float("-inf"),
                    "'5'": "5", "None": None, "[5]": [5]}
    _got = {k: _is_num(v) for k, v in _not_numbers.items()}
    check("A _is_number: an integer past the float range, a bool, NaN and "
          "±inf are not numbers — answered False, never raised (P3-num)",
          all(v is False for v in _got.values()),
          f"{ {k: v for k, v in _got.items() if v is not False} }")
    _numbers = {"0": 0, "5": 5, "2.5": 2.5, "-1": -1, "10**300": 10 ** 300,
                "1e308": 1e308}
    _got = {k: _is_num(v) for k, v in _numbers.items()}
    check("A _is_number: finite ints and floats still are (the largest float "
          "an int fits included)",
          all(v is True for v in _got.values()),
          f"{ {k: v for k, v in _got.items() if v is not True} }")
    for _label, _huge in (("10**400", 10 ** 400), ("-(10**400)", -(10 ** 400)),
                          ("True", True)):
        _p = {"schema_version": 2, "days": {"hearth-probe-c3": {
            "model": "ollama/qwen3-vl:30b-a3b-instruct", "daily_cost_ceiling_usd": _huge}}}
        try:
            _e, _raised = oc.validate_program(_p), None
        except Exception as ex:  # noqa: BLE001 — the regression raised here
            _e, _raised = [], type(ex).__name__
        check(f"A validate_program: cost ceiling {_label} is refused with the "
              "field's own error, never raised (P3-num)",
              _raised is None
              and _e == ["hearth-probe-c3: daily_cost_ceiling_usd must be a "
                         "finite number or null"],
              f"raised={_raised} errors={_e}")

    # BUG-66: an over-max daily_turn_cap is rejected at save/arm (a runaway guard,
    # like inner_step_cap's MAX).
    _bigcap = {"schema_version": 2, "days": {"hearth-probe-tc": {
        "model": "ollama/qwen3-vl:30b-a3b-instruct", "daily_turn_cap": 10**9}}}
    check("A validate_program: over-max daily_turn_cap rejected (BUG-66)",
          any("daily_turn_cap" in e for e in oc.validate_program(_bigcap)),
          str(oc.validate_program(_bigcap)))

    # ===== B. _day_from_json maps the new keys (and defaults) =====
    import json
    d = dr._day_from_json(json.dumps({"model": "m", "daily_turn_cap": 12,
                                      "inner_step_cap": 4,
                                      "daily_token_budget": 999}))
    check("B _day_from_json maps inner_step_cap + token_budget",
          d["inner_step_cap"] == 4 and d["token_budget"] == 999, str(d))
    d2 = dr._day_from_json(json.dumps({"model": "m"}))
    check("B _day_from_json defaults inner_step_cap, token_budget None",
          d2["inner_step_cap"] == dr.DEFAULT_INNER_STEP_CAP
          and d2["token_budget"] is None, str(d2))

    # ===== B2. clamp-at-consumption (oc.clamp_inner_step_cap) =====
    # validate_program only guards PUT /program; a hand-edited program.json or
    # a raw CLI flag reaches run_day unvalidated — the clamp is the brake's
    # last line of defense.
    check("B2 clamp: over-max value clamps to MAX_INNER_STEP_CAP",
          oc.clamp_inner_step_cap(6000) == oc.MAX_INNER_STEP_CAP,
          f"6000→{oc.clamp_inner_step_cap(6000)}")
    check("B2 clamp: zero and negative clamp to 1",
          oc.clamp_inner_step_cap(0) == 1 and oc.clamp_inner_step_cap(-3) == 1,
          f"0→{oc.clamp_inner_step_cap(0)} -3→{oc.clamp_inner_step_cap(-3)}")
    check("B2 clamp: garbage / None / bool fall back to the default",
          oc.clamp_inner_step_cap("abc") == oc.DEFAULT_INNER_STEP_CAP
          and oc.clamp_inner_step_cap(None) == oc.DEFAULT_INNER_STEP_CAP
          and oc.clamp_inner_step_cap(True) == oc.DEFAULT_INNER_STEP_CAP,
          "abc/None/True all → default")
    check("B2 clamp: in-range value passes through unchanged",
          oc.clamp_inner_step_cap(6) == 6 and oc.clamp_inner_step_cap("12") == 12,
          f"6→{oc.clamp_inner_step_cap(6)} '12'→{oc.clamp_inner_step_cap('12')}")
    # BUG-66: daily_turn_cap gets the same clamp-at-consumption backstop.
    check("B2 clamp_daily_turn_cap: over-max clamps to MAX_DAILY_TURN_CAP (BUG-66)",
          oc.clamp_daily_turn_cap(10**9) == oc.MAX_DAILY_TURN_CAP,
          f"1e9→{oc.clamp_daily_turn_cap(10**9)}")
    check("B2 clamp_daily_turn_cap: garbage/None/bool → default; in-range passes (BUG-66)",
          oc.clamp_daily_turn_cap("abc") == oc.DEFAULT_DAILY_TURN_CAP
          and oc.clamp_daily_turn_cap(None) == oc.DEFAULT_DAILY_TURN_CAP
          and oc.clamp_daily_turn_cap(True) == oc.DEFAULT_DAILY_TURN_CAP
          and oc.clamp_daily_turn_cap(50) == 50,
          "abc/None/True→default; 50→50")

    # ===== B3. BUG-67 — ADAPTIVE_ONLY_HANDLES stays in sync with
    # model_options.json. A 4th OpenRouter Anthropic handle added to the roster
    # without updating the (deliberately hardcoded) frozenset would silently
    # re-arm the 400-prone explicit MRT budget on swap-onto. Green today by
    # construction; a regression guard that goes red on drift. =====
    import json as _json
    import model_swap
    _mo = _json.loads((HERE.parent / "model_options.json").read_text(encoding="utf-8"))
    _values = [entry["value"]
               for group in _mo.values() if isinstance(group, list)
               for entry in group
               if isinstance(entry, dict) and isinstance(entry.get("value"), str)]
    _anthropic = {v for v in _values if v.startswith("openrouter/anthropic/")}
    _missing = _anthropic - model_swap.ADAPTIVE_ONLY_HANDLES
    check("B3 every openrouter/anthropic model_options handle is adaptive-only (BUG-67)",
          bool(_anthropic) and not _missing,
          f"found={sorted(_anthropic)} missing={sorted(_missing)}")

    # ===== B4. Every rostered API model must be priced. estimate_cost returns
    # 0.0 for an unknown handle (orchestra_common.estimate_cost), so an unpriced
    # roster handle makes the ledger record $0 for every turn and the hard
    # ">= ceiling" money brake (GPT-NEW-012) can NEVER fire — an autonomous day
    # on that model runs money-unbounded. Only a soft warning existed before this
    # fence, and it fires only when that being's day sets a ceiling at all.
    # Audits the LIVE table (LIVE_PRICES_PATH), captured at import before
    # _redirect_orchestra points PRICES_PATH at a tempdir. =====
    _api = [entry["value"]
            for entry in _mo.get("api_models", [])
            if isinstance(entry, dict) and isinstance(entry.get("value"), str)]
    if LIVE_PRICES_PATH.exists():
        _pt = _json.loads(LIVE_PRICES_PATH.read_text(encoding="utf-8"))
        _unpriced = [h for h in _api if h not in _pt]
        check("B4 every api_models handle is priced (else the $ ceiling cannot fire)",
              bool(_api) and not _unpriced, f"unpriced={_unpriced}")
        # Locals are free by convention (PRICES.md caveat a). A priced ollama/*
        # handle would invent cost for a free model and could trip a ceiling on it.
        _locals = [entry["value"]
                   for entry in _mo.get("local_models", [])
                   if isinstance(entry, dict) and isinstance(entry.get("value"), str)]
        _priced_local = [h for h in _locals if h in _pt]
        check("B4 no local (ollama/*) handle carries a price",
              not _priced_local, f"priced_local={_priced_local}")
        # B13 (reverse fence): the price table must carry NO row for a handle
        # that is NOT a rostered api_models handle. A leftover row (a de-rostered
        # model whose price lingered) would let estimate_cost invent a cost for
        # something a being can no longer select, and is the tell of a
        # roster/price drift the forward fence alone cannot catch. Together the
        # two directions pin api_models == the priced set exactly. Same live read
        # as B4 above (LIVE_PRICES_PATH) — no stub, the money fence.
        _orphan_prices = [h for h in _pt if h not in _api]
        check("B4 no price row exists without a rostered api handle (reverse fence)",
              not _orphan_prices, f"orphan price rows={_orphan_prices}")
    else:
        check("B4 every api_models handle is priced (else the $ ceiling cannot fire)",
              False, f"live price table absent at {LIVE_PRICES_PATH} — "
                     "every handle would estimate $0 and no ceiling could fire")

    # ===== C. stream_turn passes max_steps into messages.create =====
    fc = FakeClient(tokens_per_turn=10, step_count=3)
    _t, usage, _calls = dr.stream_turn(fc, "agent-fake", "hi", max_steps=6)
    sent = fc.create_calls[-1]
    check("C stream_turn sends max_steps=6", sent.get("max_steps") == 6,
          f"kwargs.max_steps={sent.get('max_steps')}")
    check("C stream_turn keeps streaming=True, stream_tokens=True",
          sent.get("streaming") is True and sent.get("stream_tokens") is True,
          str({k: sent.get(k) for k in ("streaming", "stream_tokens")}))

    # max_steps omitted → NOT sent (server default applies)
    fc2 = FakeClient(tokens_per_turn=10)
    dr.stream_turn(fc2, "agent-fake", "hi")
    check("C stream_turn omits max_steps when None",
          "max_steps" not in fc2.create_calls[-1],
          str(list(fc2.create_calls[-1].keys())))

    # ===== D. consume_stream captures step_count =====
    ev = [NS(message_type="usage_statistics", prompt_tokens=4,
             completion_tokens=6, total_tokens=10, step_count=5)]
    _txt, u, _c = dr.consume_stream(ev)
    check("D consume_stream captures step_count", u.get("step_count") == 5,
          f"usage={u}")

    # ===== E. render_winddown is plain + actionable =====
    card = world.render_winddown("Chamber", 2)
    check("E render_winddown mentions wind-down + end_day + place",
          "Evening" in card and "end_day" in card and "Chamber" in card,
          card.replace("\n", " ")[:80])

    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "beings"
        ctl = Path(td) / "orchestra"
        _redirect_orchestra(ctl)

        # ===== A2. P3-num on the Steward's surface: the day-plan save. An
        # integer ceiling past the float range used to escape validate_program
        # as an OverflowError — a 500 from PUT /program. It is a 400 carrying
        # the field's own error, and nothing is written. The control plane is
        # the tempdir (just above), so this request could not reach the live
        # program even if the save went through. =====
        from fastapi import FastAPI as _FastAPI
        from fastapi.testclient import TestClient as _TestClient
        import orchestra_router as _orr
        _app = _FastAPI()
        _app.include_router(_orr.create_orchestra_router(),
                            prefix="/api/orchestra")
        _resp = _TestClient(_app, raise_server_exceptions=False).put(
            "/api/orchestra/program", json={"program": {
                "schema_version": 2, "days": {"hearth-probe-c4": {
                    "model": "ollama/qwen3-vl:30b-a3b-instruct",
                    "daily_cost_ceiling_usd": 10 ** 400}}}})
        try:
            _body = _resp.json()
        except ValueError:
            _body = {}
        check("A2 PUT /program: an integer cost ceiling past the float range "
              "answers 400 with the field's error — never 500 — and saves "
              "nothing (P3-num)",
              _resp.status_code == 400 and _body.get("ok") is False
              and _body.get("errors") == [
                  "hearth-probe-c4: daily_cost_ceiling_usd must be a finite "
                  "number or null"]
              and not oc.PROGRAM_PATH.exists(),
              f"status={_resp.status_code} errors={_body.get('errors')} "
              f"saved={oc.PROGRAM_PATH.exists()}")

        # ===== F. run_day inner-step cap on EVERY model call =====
        saved = _stub_being()
        try:
            fc = FakeClient(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=0,
                            tool_calls_by_turn={1: [("end_day", '{"note":"bye"}')]})
            res = dr.run_day(fc, "probe_cap",
                             {"model": None, "turn_cap": 50, "cost_ceiling": None,
                              "inner_step_cap": 6, "token_budget": None},
                             "2026-06-14", beings_root=root)
            caps = [c.get("max_steps") for c in fc.create_calls]
            check("F run_day: every model call carries max_steps=6",
                  len(caps) >= 3 and all(c == 6 for c in caps),
                  f"n_calls={len(caps)} caps={set(caps)}")
            check("F run_day: being end_day → ended_by_being + wrap ran",
                  res["ended_by"] == "ended_by_being"
                  and any(c for c in fc.create_calls),  # wrap steps recorded too
                  f"ended_by={res['ended_by']} calls={len(fc.create_calls)}")
            # arrival(1) + ~2 loop turns + 7 wrap steps → comfortably > 7
            check("F run_day: wrap executed (>=7 trailing calls)",
                  len(fc.create_calls) >= 1 + 1 + 7,
                  f"total create calls={len(fc.create_calls)}")
        finally:
            _restore_being(saved)

        # ===== F2. run_day clamps a disarming inner_step_cap at consumption =====
        # A hand-edited program.json carrying inner_step_cap: 6000 must NOT
        # reach Letta as max_steps=6000 — every call clamps to MAX (50).
        saved = _stub_being()
        try:
            fc = FakeClient(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=0,
                            tool_calls_by_turn={1: [("end_day", '{"note":"x"}')]})
            dr.run_day(fc, "probe_clamp",
                       {"model": None, "turn_cap": 50, "cost_ceiling": None,
                        "inner_step_cap": 6000, "token_budget": None},
                       "2026-06-14", beings_root=root)
            caps = {c.get("max_steps") for c in fc.create_calls}
            check("F2 run_day: inner_step_cap 6000 → every call max_steps=MAX",
                  caps == {oc.MAX_INNER_STEP_CAP}, f"caps={caps}")
        finally:
            _restore_being(saved)

        # ===== F3. conductor state shows the ENFORCED cap, not the raw value =====
        import conductor as cd
        oc.atomic_write_json(oc.PROGRAM_PATH, {
            "schema_version": 2, "timezone": "UTC", "armed": False,
            "days": {"hearth-probe-clampview": {
                "enabled": True, "model": "ollama/qwen3-vl:30b-a3b-instruct",
                "inner_step_cap": 6000}}})
        st = cd._assemble_state({"beings": {}})
        shown = oc.read_json(oc.STATE_PATH).get("beings", {}) \
            .get("hearth-probe-clampview", {}).get("inner_step_cap")
        check("F3 conductor state: hand-edited 6000 displays as the clamped MAX",
              shown == oc.MAX_INNER_STEP_CAP, f"shown={shown}")

        # ===== G. token-budget wind-down ends the day gracefully =====
        saved = _stub_being()
        try:
            # 50k tokens/turn, budget 120k → threshold 102k. Model never ends.
            fc = FakeClient(model="ollama/qwen3-vl:30b-a3b-instruct", tokens_per_turn=50000,
                            tool_calls_by_turn={})
            res = dr.run_day(fc, "probe_wd",
                             {"model": None, "turn_cap": 50, "cost_ceiling": None,
                              "inner_step_cap": 6, "token_budget": 120000},
                             "2026-06-14", beings_root=root)
            check("G run_day: token budget → ended_by=token_budget",
                  res["ended_by"] == "token_budget",
                  f"ended_by={res['ended_by']} turns={res['turns']}")
            # The day ended on its own without the turn cap (turns < 50).
            check("G run_day: ended well before the turn cap",
                  res["turns"] < 50, f"turns={res['turns']}")
            # Archive written (graceful end runs the wrap + archive_then_prune).
            arc = world.archive_dir("probe_wd", beings_root=root)
            archived = list(arc.glob("2026-06-14__run-*.md")) if arc.exists() else []
            check("G run_day: graceful end archived the daybook",
                  len(archived) == 1, f"archives={[p.name for p in archived]}")
        finally:
            _restore_being(saved)

        # ===== H. hard cost ceiling still trips mid-day =====
        saved = _stub_being()
        try:
            oc.PRICES_PATH = ctl / "prices.json"
            oc.atomic_write_json(oc.PRICES_PATH, {
                "anthropic/claude-sonnet-4-6": {"in_per_1k": 0.003,
                                                "out_per_1k": 0.015}})
            # ~$0.18/turn at 20k tokens; ceiling $0.10 → trips after arrival.
            fc = FakeClient(model="anthropic/claude-sonnet-4-6",
                            tokens_per_turn=20000, tool_calls_by_turn={})
            res = dr.run_day(fc, "probe_cost",
                             {"model": None, "turn_cap": 50, "cost_ceiling": 0.10,
                              "inner_step_cap": 6, "token_budget": None},
                             "2026-06-14", beings_root=root)
            check("H run_day: cost ceiling → ended_by=cost_ceiling",
                  res["ended_by"] == "cost_ceiling",
                  f"ended_by={res['ended_by']} turns={res['turns']}")
        finally:
            _restore_being(saved)

        # ===== I. BUG-14: session_control.json RMW is serialized by a lock =====
        import threading
        import contextlib as _ctx
        import run_session as _rs
        import orchestra_router as _or
        import register_stop_session_tool as _rss
        import file_lock as _fl

        being14 = "probe_lock14"
        mem14 = root / being14 / "Memory"
        mem14.mkdir(parents=True, exist_ok=True)
        scp14 = mem14 / "session_control.json"

        # I-1: the file_lock primitive serializes concurrent RMW — no lost update.
        oc.atomic_write_json(scp14, {"counter": 0})

        def _bump():
            for _ in range(200):
                with _fl.locked_file(scp14):
                    d = oc.read_json(scp14)
                    d["counter"] = int(d.get("counter", 0)) + 1
                    oc.atomic_write_json(scp14, d)
        _ts = [threading.Thread(target=_bump) for _ in range(2)]
        for _t in _ts:
            _t.start()
        for _t in _ts:
            _t.join()
        _final = oc.read_json(scp14).get("counter")
        check("I-1 file_lock: 2 threads × 200 RMW increments lose nothing (=400)",
              _final == 400, f"counter={_final}")

        # I-2: every host session_control writer takes the RMW lock (recorder).
        entered: list[str] = []
        _orig_lf = _fl.locked_file

        @_ctx.contextmanager
        def _rec(target, **kw):
            entered.append(str(target))
            with _orig_lf(target, **kw) as a:
                yield a
        saved_broot = oc.BEINGS_ROOT
        _fl.locked_file = _rec
        try:
            oc.BEINGS_ROOT = root
            for label, fn in (
                ("_publish_status",
                 lambda: dr._publish_status(being14, root, current_phase="active")),
                ("merge_session_control",
                 lambda: _rs.merge_session_control(scp14, {"current_phase": "x"})),
                ("write_turn_state",
                 lambda: _rs.write_turn_state(scp14, 1, 5, "m", 0,
                                              {"role": "r", "label": "l"})),
                ("conductor._graceful_stop_being",
                 lambda: cd._graceful_stop_being(being14)),
                ("orchestra_router._request_stop_direct",
                 lambda: _or._request_stop_direct(being14)),
            ):
                entered.clear()
                fn()
                check(f"I-2 {label} takes the session_control RMW lock",
                      any(scp14.name in e for e in entered), f"entered={entered}")
        finally:
            _fl.locked_file = _orig_lf
            oc.BEINGS_ROOT = saved_broot

        # I-3: the being's stop_session TOOL source flocks the sibling dotfile.
        src14 = _rss.render_source(_rss.stop_session, being="wave-f-lock",
                                   being_ident="wave_f_lock")
        check("I-3 stop_session tool source guards its RMW with an fcntl flock",
              "fcntl.flock" in src14 and "LOCK_EX" in src14 and ".lock" in src14,
              "the tool must take the SAME sibling-dotfile lock as the host")

        # I-4: the server stop route runs its RMW under file_lock (import-free scan).
        srv_txt = (HERE.parent / "server.py").read_text(encoding="utf-8")
        check("I-4 server session_stop routes through the locked RMW helper",
              "_stop_session_control_rmw" in srv_txt
              and "file_lock.locked_file(path, strict=True)" in srv_txt
              and "asyncio.to_thread(_stop_session_control_rmw" in srv_txt,
              "server stop must merge under the RMW lock (fail-closed), off the loop")

        # I-5: a real 2-thread interleave of _publish_status loses NO field —
        # including a stop_requested set mid-stream (the BUG-14 failure).
        oc.atomic_write_json(scp14, {})

        def _writer(prefix, include_stop=False):
            for i in range(150):
                f = {f"{prefix}{i}": i}
                if include_stop and i == 75:
                    f["stop_requested"] = True
                dr._publish_status(being14, root, **f)
        _ta = threading.Thread(target=_writer, args=("a",))
        _tb = threading.Thread(target=_writer, args=("b", True))
        _ta.start()
        _tb.start()
        _ta.join()
        _tb.join()
        _got = oc.read_json(scp14)
        _want = [f"a{i}" for i in range(150)] + [f"b{i}" for i in range(150)]
        _missing = [k for k in _want if k not in _got]
        check("I-5 interleaved _publish_status loses NO field (300 survive)",
              not _missing, f"missing {len(_missing)}: {_missing[:5]}")
        check("I-5 the mid-stream stop_requested survives the race (BUG-14)",
              _got.get("stop_requested") is True,
              f"stop_requested={_got.get('stop_requested')}")

        # containment: nothing leaked into the real beings tree
        leaked = [b for b in ("probe_cap", "probe_wd", "probe_cost")
                  if (REAL_BEINGS / b).exists()]
        check("containment: nothing under real /mnt/vault/beings/",
              not leaked, f"leaked={leaked}")

    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 60)
    print(f"RESULT: {passed}/{len(results)} checks passed")
    print("=" * 60)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
